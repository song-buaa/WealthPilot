"""
v3.0 决策服务 - PEER 4 Agent 协作链路。

核心入口：run_chat_stream_v3()
由 decision_service.run_chat_stream() 委托调用。
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import AsyncGenerator, Optional

from backend.agents import (
    get_planning_agent,
    get_executing_agent,
    get_expressing_agent,
    get_reviewing_agent,
)
from backend.agents.contracts import AgentTaskStatus
from backend.services.technical_patterns.decision_integration import (
    DecisionPatternEvidenceCollector,
    DecisionPatternEvidenceSnapshot,
    PatternDecisionTarget,
    PatternInvocationScope,
    resolve_pattern_invocation_scope,
    serialize_pattern_evidence_snapshot,
    target_from_execution_output,
)
from app.llm_observation import current, post_model_stage
from backend.services.trade_intent.models import StructuredTradeIntent
from backend.services.trade_intent.parser import parse_trade_intent

logger = logging.getLogger(__name__)

_PATTERN_SIDECAR_TIMEOUT_SECONDS = 30.0


def _final_analysis_view(view):
    """Refresh source age on the same view without upgrading an original veto."""
    if view and view.get("captured_at"):
        from app.asset_views import public_view
        original_allowed = view.get("data_quality", {}).get("can_propose_rebalance", False)
        view = public_view(view)
        view["data_quality"]["can_propose_rebalance"] &= original_allowed
    return view


def _sse(event_type: str, data: dict) -> str:
    """SSE 事件格式化（同 v2.6）。"""
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _trade_intent_metadata(intent: StructuredTradeIntent | None) -> dict | None:
    return _assistant_metadata(intent, None)


def _assistant_metadata(
    intent: StructuredTradeIntent | None,
    pattern_evidence: dict | None,
) -> dict | None:
    """Merge independent metadata owners without replacing either value."""

    metadata: dict = {}
    if intent is not None:
        metadata["trade_intent"] = intent.model_dump(mode="json")
    if pattern_evidence is not None:
        metadata["pattern_evidence"] = pattern_evidence
    return metadata or None


async def _collect_decision_pattern_evidence(
    invocation_scope: PatternInvocationScope,
    targets: tuple[PatternDecisionTarget, ...],
) -> tuple[DecisionPatternEvidenceSnapshot | None, dict | None]:
    """Run the optional sidecar with a second, Decision-level fail-open guard."""

    if invocation_scope is PatternInvocationScope.NONE:
        return None, None
    try:
        collector = DecisionPatternEvidenceCollector()
        snapshot = await asyncio.wait_for(
            asyncio.to_thread(collector.collect, invocation_scope, targets),
            timeout=_PATTERN_SIDECAR_TIMEOUT_SECONDS,
        )
        return snapshot, serialize_pattern_evidence_snapshot(snapshot)
    except Exception as exc:  # noqa: BLE001 - Pattern must never block Decision
        logger.warning(
            "[v3] Pattern evidence sidecar failed: %s", type(exc).__name__
        )
        return None, None


def _trade_intent_event(
    intent: StructuredTradeIntent | None,
    message_id: int | None,
) -> str | None:
    if intent is None:
        return None
    return _sse("trade_intent", {
        "intent": intent.model_dump(mode="json"),
        "message_id": message_id,
    })


async def run_chat_stream_v3(*args, **kwargs):
    """Collect content-free metadata around the unchanged original PEER stream."""
    from app.llm_observation import AnalysisObservation, bind_run
    from backend.services import decision_service
    from backend.services.investment_policy.runtime import current as policy_current, bind as bind_policy
    from backend.services.investment_policy.parser import PolicyError
    pid = args[2] if len(args)>2 else kwargs.get('portfolio_id',1)
    policy_session = policy_current(pid)
    if policy_session.mode=='POLICY_ACTIVE':
        policy_session.attach_asset_view(kwargs.get('analysis_context'))
    import os
    guarded = policy_session.mode != 'LEGACY' or bool(os.environ.get('WEALTHPILOT_POLICY_DB_PATH'))
    allow_unavailable = policy_session.mode == "UNAVAILABLE" and not kwargs.get("analysis_only", False)
    pending, buffered = [], []
    final_policy_text = None
    callback = kwargs.get('result_callback')
    if guarded and callback:
        kwargs['result_callback'] = lambda *values: pending.append(values)
    conversation = args[1] if len(args) > 1 else kwargs.get("conversation_id")
    trace = current() or AnalysisObservation()
    owner = current() is None
    failed = False
    stream = _run_chat_stream_v3(*args, **kwargs)
    try:
        while True:
            # Context tokens cannot span a yield: callers may interleave streams
            # or close them from a different task after disconnect.
            with bind_run(trace), bind_policy(policy_session):
                if allow_unavailable:
                    policy_session.ensure_current(allow_unavailable=True)
                else:
                    policy_session.ensure_current()
                try:
                    event = await anext(stream)
                except StopAsyncIteration:
                    break
            kind = event.splitlines()[0].removeprefix("event: ")
            if kind=='policy_final_text':
                final_policy_text=json.loads(event.splitlines()[1].removeprefix('data: '))['text']
                continue
            if kind in {"done", "error"}:
                failed |= kind == "error"
                data = json.loads(event.splitlines()[1].removeprefix("data: "))
                metadata = trace.snapshot(("failed" if failed else "completed") if owner else None)
                data["llm_observation"] = metadata
                for result in decision_service._DECISION_STORE.get(conversation, {}).values():
                    if getattr(result, "_analysis_run_id", None) == trace.analysis_run_id:
                        result._llm_observation = metadata
                key = f"{conversation}:{data.get('decision_id')}"
                if key in decision_service._ALLOC_EXPLAIN_STORE:
                    decision_service._ALLOC_EXPLAIN_STORE[key]["llm_observation"] = metadata
                event = _sse(kind, data)
            if guarded:
                buffered.append(event)
            else:
                yield event
        if guarded:
            if allow_unavailable:
                policy_session.ensure_current(allow_unavailable=True)
            else:
                policy_session.ensure_current()
            if callback:
                for values in pending:
                    with post_model_stage('result_callback', values[2]):
                        callback(*values)
            emitted=False
            for event in buffered:
                kind=event.splitlines()[0].removeprefix('event: ')
                if policy_session.mode=='POLICY_ACTIVE' and kind=='text':
                    continue
                if policy_session.mode=='POLICY_ACTIVE' and kind=='done' and not emitted:
                    yield _sse('text',{'delta':final_policy_text or '当前证据不足，无法形成可核验的政策判断；不提供精确操作数量。'})
                    emitted=True
                yield event
    except PolicyError as exc:
        failed = True
        yield _sse('error', {'error':str(exc), 'policy_status':'UNAVAILABLE', 'execution_authorized':False})
    finally:
        with bind_run(trace), bind_policy(policy_session):
            await stream.aclose()
        if owner:
            trace.snapshot("cancelled" if not trace.closed else None)


async def _run_chat_stream_v3(
    user_input: str,
    conversation_id: str,
    portfolio_id: int = 1,
    conversation_history: Optional[list[dict]] = None,
    *,
    result_callback=None,
    stage_callback=None,
    analysis_only: bool = False,
    analysis_context: dict | None = None,
    analysis_options: dict | None = None,
) -> AsyncGenerator[str, None]:
    """
    v3.0 决策流：4 Agent 协作。

    Planning → Executing → Expressing(流式) → Reviewing → done
    """
    from backend.services.investment_policy.parser import PolicyError
    from backend.services.investment_policy.runtime import current as policy_current

    decision_id = f"decision_{uuid.uuid4().hex[:12]}"
    trade_intent_input = user_input

    try:
        # ── Stage 0: 加载对话历史 ──
        if conversation_history is None:
            try:
                from backend.services.decision_service import get_conversation_history
                conversation_history = await asyncio.to_thread(
                    get_conversation_history, conversation_id,
                )
            except Exception as e:
                logger.warning(f"[v3] Stage 0 加载 history 失败: {e}")
                conversation_history = []

        # ── Stage 0.5a: 恢复 intent_engine 上下文（重启/切换会话后）──
        try:
            from backend.services.decision_service import restore_conversation_context
            await asyncio.to_thread(restore_conversation_context, conversation_id)
        except Exception as e:
            logger.warning(f"[v3] Stage 0.5a restore_conversation_context 失败: {e}")

        # ── Stage 0.5b: 加载 all_positions + 多轮澄清解析（v2.6 兼容）──
        all_positions = []
        try:
            from app.utils.position_aggregator import aggregate_investment_positions
            all_positions, _ = await asyncio.to_thread(
                aggregate_investment_positions, portfolio_id,
            )
        except Exception as e:
            logger.warning(f"[v3] Stage 0.5 加载 all_positions 失败: {e}")

        # 多轮澄清解析
        # 注意：澄清解析只对个股消歧有意义（上一轮 clarify 让用户选标的，本轮匹配结果）。
        # 组合级意图（AssetAllocation 等）不需要标的消歧，但此处无法提前知道意图，
        # 所以仍然执行解析。后续 PlanningAgent 的路由守门会确保组合级意图不被误路由。
        clarification_resolved = False
        try:
            from backend.services.decision_service import _try_resolve_clarification

            resolved_input = await asyncio.to_thread(
                _try_resolve_clarification,
                conversation_id, user_input, all_positions,
            )

            if resolved_input:
                logger.info(
                    f"[v3] Stage 0.5: 澄清解析命中 - "
                    f"'{user_input}' → '{resolved_input[:60]}...'"
                )
                user_input = resolved_input
                clarification_resolved = True
        except Exception as e:
            logger.warning(f"[v3] Stage 0.5 澄清解析异常: {e}")

        # ── Stage 1: PlanningAgent ──
        yield _sse("stage", {"stage": "intent", "label": "意图识别中..."})

        planning = get_planning_agent()
        async def analysis_trade_intent():
            # Analysis does not need a second, parallel trade-parameter LLM call.
            if analysis_only or policy_current(portfolio_id).mode == "UNAVAILABLE":
                return None
            return await asyncio.to_thread(parse_trade_intent, trade_intent_input, conversation_history)

        plan_out, trade_intent = await asyncio.gather(
            asyncio.to_thread(
                planning.run,
                user_input, conversation_id, portfolio_id, conversation_history,
                all_positions,
            ),
            analysis_trade_intent(),
        )

        if plan_out.status == AgentTaskStatus.FAILED:
            error_msg = plan_out.error or "意图识别失败"
            yield _sse("error", {
                "code": "planning_failed",
                "message": error_msg,
            })
            # 保存对话历史（即使失败也记录）
            try:
                from backend.services.decision_service import save_conversation_turn
                await asyncio.to_thread(
                    save_conversation_turn, conversation_id, user_input, f"[系统错误] {error_msg}",
                    "PlanningFailed", None,
                )
            except Exception as e:
                logger.warning(f"[v3] planning_failed save_conversation_turn 失败: {e}")
            return

        if analysis_only and analysis_options and analysis_options.get("single_position_research"):
            from backend.agents.planning_agent import align_explicit_single_research
            align_explicit_single_research(plan_out, analysis_options.get("requested_symbol"),
                                           analysis_options.get("research_question", ""))

        if plan_out.route != "general" and policy_current(portfolio_id).mode == "UNAVAILABLE":
            raise PolicyError("POLICY_CONTEXT_UNAVAILABLE")

        rationale = plan_out.rationale
        if (analysis_only and (analysis_options or {}).get("enable_l1_research_v2")
                and plan_out.route == "position_single"):
            rationale = "单标研究路由已识别。持仓和政策以服务端证据为准。"

        # yield intent 事件（兼容 v2.6 协议）
        intent = plan_out.intent or {}
        if isinstance(intent, dict):
            yield _sse("intent", {
                "primary_intent": intent.get("primary_intent", ""),
                "asset": intent.get("asset"),
                "action": None,
                "confidence": intent.get("confidence", 0),
                "needs_clarification": plan_out.needs_clarification,
                "planner_route": plan_out.route,
                "planner_rationale": rationale,
            })
        else:
            yield _sse("intent", {
                "primary_intent": "",
                "asset": None,
                "action": None,
                "confidence": 0,
                "needs_clarification": plan_out.needs_clarification,
                "planner_route": plan_out.route,
                "planner_rationale": rationale,
            })

        # ── 特殊路由直通 ──
        if plan_out.route == "low_confidence":
            # 用 IntentRecognizer 的 clarify_question（对齐 v2 行为）
            clarify_text = (
                plan_out.clarify_question
                or "您能描述一下您想分析哪个标的，以及想做什么操作（买入、卖出、还是持有判断）吗？"
            )
            yield _sse("text", {"delta": clarify_text})
            # 保存对话历史
            try:
                from backend.services.decision_service import save_conversation_turn
                assistant_message_id = await asyncio.to_thread(
                    save_conversation_turn, conversation_id, user_input, clarify_text,
                    "LowConfidence", None,
                    assistant_metadata=_trade_intent_metadata(trade_intent),
                )
            except Exception as e:
                logger.warning(f"[v3] low_confidence save_conversation_turn 失败: {e}")
                assistant_message_id = None
            trade_event = _trade_intent_event(trade_intent, assistant_message_id)
            if trade_event:
                yield trade_event
            yield _sse("done", {
                "decision_id": None,
                "conclusion_level": None,
                "conclusion_label": None,
            })
            return

        if plan_out.route == "clarify":
            async for event in _handle_clarify(
                plan_out, decision_id, user_input, conversation_id, portfolio_id,
                trade_intent,
            ):
                yield event
            return

        # ── position_multi 路由：循环分发（对齐 v2 _stream_multi_asset）──
        if plan_out.route == "position_multi" and plan_out.multi_assets:
            async for event in _handle_position_multi(
                plan_out, plan_out.multi_assets, user_input,
                conversation_id, portfolio_id, decision_id,
                trade_intent,
                analysis_context=analysis_context,
                analysis_options=analysis_options,
            ):
                yield event
            return

        # ── Stage 2: ExecutingAgent ──
        yield _sse("stage", {"stage": "loading", "label": "加载数据..."})

        executing = get_executing_agent()
        exec_out = await asyncio.to_thread(
            executing.run, plan_out, user_input,
        )

        if exec_out.status == AgentTaskStatus.FAILED:
            yield _sse("error", {
                "code": "execution_failed",
                "message": exec_out.error or "数据加载失败",
            })
            return

        if exec_out.aborted:
            if exec_out.abort_chat_answer:
                from backend.agents.expressing_agent import _emit_text_chunks
                async for chunk in _emit_text_chunks(exec_out.abort_chat_answer):
                    yield _sse("text", {"delta": chunk})
            # R2 修复：ABORT 也保存对话历史
            try:
                from backend.services.decision_service import save_conversation_turn
                abort_text = exec_out.abort_chat_answer or exec_out.abort_reason or ""
                intent_dict = plan_out.intent if isinstance(plan_out.intent, dict) else {}
                assistant_message_id = await asyncio.to_thread(
                    save_conversation_turn, conversation_id, user_input, abort_text,
                    intent_dict.get("primary_intent", "Unknown"),
                    intent_dict.get("asset"),
                    assistant_metadata=_trade_intent_metadata(trade_intent),
                )
            except Exception as e:
                logger.warning(f"[v3] ABORT save_conversation_turn 失败: {e}")
                assistant_message_id = None
            trade_event = _trade_intent_event(trade_intent, assistant_message_id)
            if trade_event:
                yield trade_event
            yield _sse("done", {
                "decision_id": decision_id,
                "conclusion_level": "aborted",
                "conclusion_label": "分析中断",
            })
            return

        # D3 修复：补发 rules/signals stage 事件（对齐 v2 视觉粒度）
        if getattr(exec_out, "rule_result", None):
            yield _sse("stage", {"stage": "rules", "label": "规则校验完成"})
        if getattr(exec_out, "signal_result", None):
            yield _sse("stage", {"stage": "signals", "label": "信号分析完成"})

        # R-M7 修复：用 target_position.name 回写 intent.asset（对齐 v2 _payload_to_intent_result）
        # 场景: 基金代码 "004928" → 产品全名 "易方达稳鑫30天滚动持有短债A"
        try:
            if (exec_out.loaded_data
                    and exec_out.loaded_data.target_position
                    and isinstance(plan_out.intent, dict)):
                target_name = getattr(exec_out.loaded_data.target_position, "name", None)
                if target_name:
                    plan_out.intent["asset"] = target_name
        except Exception as e:
            logger.warning(f"[v3] R-M7 asset 回写失败: {e}")

        # Optional Pattern Evidence sidecar.  The existing Decision path has
        # already resolved the target; Pattern cannot resolve or fan out here.
        pattern_evidence_metadata = None
        target = target_from_execution_output(exec_out)
        targets = (target,) if target is not None else ()
        invocation_scope = resolve_pattern_invocation_scope(
            route=plan_out.route,
            user_input=user_input,
            targets=targets,
            trade_intent=trade_intent,
            aborted=exec_out.aborted,
            requested_symbol_count=1,
        )
        snapshot, pattern_evidence_metadata = (
            await _collect_decision_pattern_evidence(invocation_scope, targets)
        )
        exec_out.pattern_evidence = snapshot

        if plan_out.route == "position_single":
            from backend.services.position_analysis import prepare
            # The MCP adapter appends evidence and policy context to user_input.
            # Intent must use the user's original question, not those internal
            # instructions (which can mention buying or exiting).
            analysis_options=dict(analysis_options or {},
                research_question=(analysis_options or {}).get('research_question') or user_input,
                research_history=conversation_history or [])
            exec_out.position_evidence = prepare(plan_out,exec_out,asset_view=analysis_context,options=analysis_options)
            exec_out.invoked_skills.append("wp-assess-position-evidence")
        elif plan_out.route == "portfolio":
            from backend.services.position_analysis import prepare_portfolio
            exec_out.portfolio_evidence = prepare_portfolio(plan_out,exec_out)

        if analysis_only and (analysis_options or {}).get("single_position_research") and plan_out.route == "position_single":
            exec_out.analysis_mode = "l1_research"
            exec_out.enable_l1_research_v2 = analysis_options.get("enable_l1_research_v2") is True
            exec_out.research_question = (analysis_options or {}).get("research_question") or user_input
            exec_out.research_history = (analysis_options or {}).get("research_history") or []

        # Internal memory receipt only. No model text, persistence or extra work.
        if stage_callback is not None and plan_out.route == "position_single":
            stage_callback(plan_out, exec_out)

        # Execution SKIPPED (general/clarify) → 直接到 Expressing
        # ── Stage 3: ExpressingAgent（流式）──
        yield _sse("stage", {"stage": "reasoning", "label": "AI 推理中..."})

        if stage_callback is not None and plan_out.route == "position_single":
            stage_callback(plan_out, exec_out, stage="expressing_started")
        expressing = get_expressing_agent()
        guarded_portfolio = (plan_out.route == "portfolio" and isinstance(plan_out.intent, dict)
                             and plan_out.intent.get("primary_intent") in {"PortfolioReview", "AssetAllocation"})
        # 澄清解析成功后清空 history，让 LLM 用首轮结构化格式输出（对齐 v2.6 L457）
        effective_history = [] if clarification_resolved else conversation_history
        async for chunk in expressing.run_streaming(
            plan_out, exec_out, user_input, effective_history,
        ):
            if not exec_out.position_evidence and not guarded_portfolio:
                yield _sse("text", {"delta": chunk})

        expr_out = expressing.last_output

        if expr_out is None or expr_out.status == AgentTaskStatus.FAILED:
            if stage_callback is not None and plan_out.route == "position_single":
                stage_callback(plan_out, exec_out, stage="expressing_failed")
            yield _sse("error", {
                "code": "expression_failed",
                "message": (expr_out.error if expr_out else None) or "LLM 推理失败",
            })
            return

        if stage_callback is not None and not (expr_out.mode=='fallback' or getattr(expr_out.llm_result,'is_fallback',False)):
            stage_callback(plan_out, exec_out, stage='expressing_complete')

        # ── Stage 4: ReviewingAgent ──
        reviewing = get_reviewing_agent()
        review_out = await asyncio.to_thread(
            reviewing.run, plan_out, exec_out, expr_out, user_input,
        )

        if stage_callback is not None:
            stage_callback(plan_out, exec_out, stage='reviewing_complete')

        research_run = getattr(expr_out, 'research_v2', None)
        if research_run is not None and (review_out.action != 'pass' or not review_out.hard_validation_passed):
            research_run.surviving_keys = set()

        if review_out.action == "retry":
            yield _sse("validator_warning", {
                "message": f"输出质量待优化（评分 {review_out.score:.2f}）",
                "failed_rules": review_out.failed_rules,
            })

        if exec_out.position_evidence:
            from backend.services.position_analysis import prepare
            from backend.services.market_data.output_policy import enforce
            from backend.agents.expressing_agent import _emit_text_chunks
            final_view=analysis_context
            final_view = _final_analysis_view(final_view)
            # Review/model latency cannot rejuvenate source clocks or view TTL.
            with post_model_stage('post_review_requalification', expr_out):
                exec_out.position_evidence=prepare(plan_out,exec_out,asset_view=final_view,options=analysis_options)
                enforce(expr_out,exec_out.position_evidence,compact_incomplete=exec_out.analysis_mode=="l1_research")
            # Async L1 consumes the final qualified result, not this discarded
            # display stream. Web/portfolio presentation keeps its original pacing.
            if not (analysis_only and exec_out.analysis_mode == "l1_research"):
                async for chunk in _emit_text_chunks(expr_out.chat_answer):
                    yield _sse("text", {"delta":chunk})

        if guarded_portfolio:
            from backend.services.market_data.output_policy import enforce_portfolio
            from backend.agents.expressing_agent import _emit_text_chunks
            final_view = analysis_context
            final_view = _final_analysis_view(final_view)
            from backend.services.position_analysis import prepare_portfolio
            exec_out.portfolio_evidence=prepare_portfolio(plan_out,exec_out)
            enforce_portfolio(expr_out, asset_view=final_view or {"portfolio_id":plan_out.portfolio_id},
                options=analysis_options, loaded=exec_out.loaded_data,evidence_assessments=exec_out.portfolio_evidence)
            async for chunk in _emit_text_chunks(expr_out.chat_answer):
                yield _sse("text", {"delta": chunk})

        # Optional in-process result adapter; Web SSE behavior stays unchanged.
        from backend.services.investment_policy.consumers import finalize_output
        with post_model_stage('peer_active_finalization', expr_out):
            if plan_out.route != 'general':
                finalize_output(plan_out, exec_out, expr_out)
        if policy_current(portfolio_id).mode=='POLICY_ACTIVE':
            yield _sse('policy_final_text',{'text':expr_out.chat_answer})
        elif analysis_only and exec_out.analysis_mode == 'l1_research':
            # LEGACY has no ACTIVE wrapper to emit final_policy_text. Deliver
            # exactly one final, evidence-qualified frame after all owner gates.
            yield _sse('text', {'delta': expr_out.chat_answer})
        if result_callback is not None:
            with post_model_stage('result_receipt', expr_out):
                result_callback(plan_out, exec_out, expr_out, review_out)

        # ── Stage 5: 写入 store + 保存对话历史 + done 事件 ──
        assistant_message_id = await _write_stores_v3(
            conversation_id, decision_id, plan_out, exec_out, expr_out,
            user_input=user_input,
            trade_intent=trade_intent,
            pattern_evidence_metadata=pattern_evidence_metadata,
            analysis_context=analysis_context, analysis_options=analysis_options,
        )
        trade_event = _trade_intent_event(trade_intent, assistant_message_id)
        if trade_event:
            yield trade_event
        done_payload = _build_done_payload(
            plan_out,
            expr_out,
            review_out,
            decision_id,
            pattern_evidence_metadata=pattern_evidence_metadata,
        )
        yield _sse("done", done_payload)

    except PolicyError:
        raise
    except Exception as e:
        logger.exception(f"[v3] run_chat_stream_v3 异常: {e}")
        yield _sse("error", {"code": "internal_error", "message": str(e)})


async def _handle_clarify(
    plan_out,
    decision_id: str,
    user_input: str,
    conversation_id: str,
    portfolio_id: int,
    trade_intent: StructuredTradeIntent | None = None,
) -> AsyncGenerator[str, None]:
    """
    Clarify 路由：完整移植 v2.6 的候选清单交互（M1.1）。

    流程：
    1. 加载持仓数据（aggregate_investment_positions）
    2. 调 _get_candidate_positions 筛 top 3 候选
    3. yield candidates SSE 事件
    4. 调 _build_clarification_reply 生成澄清文本
    5. 写入 _CLARIFICATION_CTX（让用户下一轮点选/输入能关联回原始问题）
    6. save_conversation_turn 持久化
    7. yield text + done 事件
    """
    from app.utils.position_aggregator import aggregate_investment_positions
    from backend.services.decision_service import (
        _get_candidate_positions,
        _build_candidates_payload,
        _build_clarification_reply,
        _CLARIFICATION_CTX,
        save_conversation_turn,
    )

    # 1. 加载所有持仓
    try:
        all_positions, _ = await asyncio.to_thread(
            aggregate_investment_positions, portfolio_id,
        )
    except Exception as e:
        logger.warning(f"[v3] clarify 加载持仓失败: {e}")
        all_positions = []

    # 2. 筛候选
    candidates, feature_type = _get_candidate_positions(user_input, all_positions)

    # 3. yield candidates SSE 事件
    if candidates:
        cand_payload = _build_candidates_payload(candidates, feature_type)
        yield _sse("candidates", {"items": cand_payload})

    # 4. 生成澄清回复文本
    reply = _build_clarification_reply(user_input, candidates, feature_type)

    # 5. 写入澄清上下文（关键！多轮澄清依赖这个）
    _CLARIFICATION_CTX[conversation_id] = {
        "original_question": user_input,
        "candidates": [p.name for p in candidates],
        "pending_clarification": True,
    }

    # 6. 持久化对话（best effort）
    try:
        assistant_message_id = await asyncio.to_thread(
            save_conversation_turn,
            conversation_id, user_input, reply, "PositionDecision", None,
            assistant_metadata=_trade_intent_metadata(trade_intent),
        )
    except Exception as e:
        logger.debug(f"[v3] save_conversation_turn 失败（可忽略）: {e}")
        assistant_message_id = None

    # 7. yield text + done
    yield _sse("text", {"delta": reply})
    trade_event = _trade_intent_event(trade_intent, assistant_message_id)
    if trade_event:
        yield trade_event
    yield _sse("done", {
        "decision_id": None,
        "conclusion_level": None,
        "conclusion_label": None,
    })


async def _handle_position_multi(
    plan_out,
    multi_assets: list[str],
    user_input: str,
    conversation_id: str,
    portfolio_id: int,
    decision_id: str,
    trade_intent: StructuredTradeIntent | None = None,
    *,
    analysis_context: dict | None = None,
    analysis_options: dict | None = None,
) -> AsyncGenerator[str, None]:
    """
    Position multi 路由：循环分析多个标的，拼接结果。
    对齐 v2.6 _stream_multi_asset 行为。
    """
    from copy import copy
    from decision_engine.decision_flow import DecisionResult, FlowStage
    from decision_engine.types import IntentResult
    from backend.services.decision_service import (
        _DECISION_STORE, save_conversation_turn,
    )
    from backend.agents.expressing_agent import _emit_text_chunks

    yield _sse("stage", {"stage": "loading", "label": f"分析 {len(multi_assets)} 个标的..."})

    executing = get_executing_agent()
    expressing = get_expressing_agent()

    results: list[tuple[str, DecisionResult | None]] = []
    execution_rows: list[tuple[str, object, object | None]] = []
    intent_base = plan_out.intent if isinstance(plan_out.intent, dict) else {}

    # First resolve every requested symbol through the existing execution path.
    # This two-phase shape prevents a partial Pattern fan-out when a later
    # compare leg aborts or cannot be resolved.
    for asset_name in multi_assets:
        yield _sse("stage", {"stage": "loading", "label": f"加载 {asset_name} 数据..."})

        # 构造单标 PlanningOutput（强制 PositionDecision 让 ExpressingAgent 走 reason 路径）
        single_plan = copy(plan_out)
        single_plan.route = "position_single"
        single_plan.intent = dict(
            intent_base, asset=asset_name, multi_assets=[],
            primary_intent="PositionDecision",
        )

        try:
            exec_out = await asyncio.to_thread(executing.run, single_plan, user_input)
            if exec_out.status == AgentTaskStatus.FAILED:
                execution_rows.append((asset_name, single_plan, None))
            else:
                execution_rows.append((asset_name, single_plan, exec_out))
        except Exception as e:
            logger.warning(f"[v3] position_multi 分析 {asset_name} 失败: {e}")
            execution_rows.append((asset_name, single_plan, None))

    successful_rows = tuple(
        row
        for row in execution_rows
        if row[2] is not None and not getattr(row[2], "aborted", False)
    )
    resolved_pairs = tuple(
        (row, target_from_execution_output(row[2]))
        for row in successful_rows
    )
    targets = tuple(
        target for _, target in resolved_pairs if target is not None
    )
    compare_aborted = (
        len(successful_rows) != len(multi_assets)
        or len(targets) != len(multi_assets)
    )
    invocation_scope = resolve_pattern_invocation_scope(
        route="position_multi",
        user_input=user_input,
        targets=targets,
        trade_intent=trade_intent,
        aborted=compare_aborted,
        requested_symbol_count=len(multi_assets),
    )
    snapshot, pattern_evidence_metadata = (
        await _collect_decision_pattern_evidence(invocation_scope, targets)
    )
    for _, _, exec_out in successful_rows:
        exec_out.pattern_evidence = snapshot

    # Pattern collection is complete before any per-symbol AI expression.
    for asset_name, single_plan, exec_out in execution_rows:
        if exec_out is None:
            results.append((asset_name, None))
            continue
        if exec_out.aborted:
            dr = DecisionResult(
                decision_id=f"{decision_id}_{asset_name}",
                stage=FlowStage.ABORTED,
                intent=IntentResult(
                    asset=asset_name,
                    action_type=intent_base.get("action_type", "持有评估"),
                    time_horizon="未知", trigger=None, confidence_score=0.9,
                ),
            )
            dr.aborted_reason = (
                exec_out.abort_chat_answer
                or exec_out.abort_reason
                or "分析中断"
            )
            results.append((asset_name, dr))
            continue

        yield _sse(
            "stage",
            {"stage": "reasoning", "label": f"分析 {asset_name} 中..."},
        )
        try:
            from backend.services.position_analysis import prepare
            exec_out.position_evidence = prepare(
                single_plan, exec_out, asset_view=analysis_context,
                options=analysis_options,
            )
            exec_out.invoked_skills.append("wp-assess-position-evidence")
            async for _ in expressing.run_streaming(
                single_plan, exec_out, user_input, [],
            ):
                pass
            expr_out = expressing.last_output
            llm_result = getattr(expr_out, "llm_result", None) if expr_out else None
            dr = DecisionResult(
                decision_id=f"{decision_id}_{asset_name}",
                stage=FlowStage.DONE,
                intent=IntentResult(
                    asset=asset_name,
                    action_type=intent_base.get("action_type", "持有评估"),
                    time_horizon="未知", trigger=None, confidence_score=0.9,
                ),
                data=getattr(exec_out, "loaded_data", None),
                pre_check=getattr(exec_out, "pre_check_result", None),
                rules=getattr(exec_out, "rule_result", None),
                signals=getattr(exec_out, "signal_result", None),
                llm=llm_result,
            )
            results.append((asset_name, dr))
        except Exception as e:
            logger.warning(f"[v3] position_multi 表达 {asset_name} 失败: {e}")
            results.append((asset_name, None))

    # Requalify every leg after ALL model latency, against the same frozen view.
    # An unrestricted comparison model must not reintroduce prices/quantities
    # removed by the single-position policy. Compose only the gated reports.
    from backend.services.position_analysis import prepare
    from backend.services.market_data.output_policy import enforce
    final_view = analysis_context
    final_view = _final_analysis_view(final_view)
    row_by_name = {name: (single_plan, executed)
                   for name, single_plan, executed in execution_rows}
    valid_results = []
    reports = []
    qualifications = []
    for name, result in results:
        single_plan, executed = row_by_name[name]
        if result is None or executed is None or executed.aborted or result.llm is None:
            reports.append(f"**{name}**\n\n本标的分析不可用，请补齐证据后单独复核。")
            continue
        executed.position_evidence = prepare(
            single_plan, executed, asset_view=final_view, options=analysis_options,
        )
        # Reuse the original result object and policy without another model call.
        from backend.agents.contracts import ExpressionOutput
        final_output = ExpressionOutput(
            llm_result=result.llm,
            structured_payload=result.llm.structured_result,
        )
        enforce(final_output, executed.position_evidence)
        from backend.services.investment_policy.consumers import finalize_output
        finalize_output(single_plan, executed, final_output)
        result.llm = final_output.llm_result
        reports.append(f"**{name}**\n\n{final_output.chat_answer}")
        qualifications.append(dict(asset=name,
            qualification=executed.position_evidence["qualification"],
            snapshot_id=executed.position_evidence["snapshot_id"]))
        valid_results.append((name, result))
        from backend.services.market_data.evidence import safe_market
        result._position_evidence = executed.position_evidence
        result._market_data = safe_market(executed.market_data, executed.position_evidence)
        result._analysis_run_id = current().analysis_run_id if current() else None
        _DECISION_STORE.setdefault(conversation_id, {})[result.decision_id] = result
        from backend.services.explain_policy import remember
        remember(conversation_id, result.decision_id, portfolio_id=portfolio_id,
            assessments=[executed.position_evidence], projected=final_output.structured_payload,
            asset_view=final_view, options=analysis_options)
    answer = "\n\n---\n\n".join(reports) if reports else "未能成功分析任何标的，建议您逐个标的单独询问。"
    from backend.services.investment_policy.runtime import current as policy_current
    if policy_current(portfolio_id).mode=='POLICY_ACTIVE':
        yield _sse('policy_final_text',{'text':answer})

    # 流式发送
    async for chunk in _emit_text_chunks(answer):
        yield _sse("text", {"delta": chunk})

    # 保存对话历史
    try:
        assistant_message_id = await asyncio.to_thread(
            save_conversation_turn,
            conversation_id, user_input, answer,
            "PositionDecision", ", ".join(multi_assets),
            assistant_metadata=_assistant_metadata(
                trade_intent,
                pattern_evidence_metadata,
            ),
        )
    except Exception as e:
        logger.warning(f"[v3] position_multi save_conversation_turn 失败: {e}")
        assistant_message_id = None

    # done 事件
    trade_event = _trade_intent_event(trade_intent, assistant_message_id)
    if trade_event:
        yield trade_event
    last_did = valid_results[-1][1].decision_id if valid_results else None
    done_payload = {
        "decision_id": last_did,
        "conclusion_level": "multi_asset",
        "conclusion_label": f"已分析 {len(valid_results)} 个标的",
        "position_qualifications": qualifications,
        "actionable": False,
    }
    if pattern_evidence_metadata is not None:
        done_payload["pattern_evidence"] = pattern_evidence_metadata
    yield _sse("done", done_payload)


async def _write_stores_v3(
    conversation_id: str,
    decision_id: str,
    plan_out,
    exec_out,
    expr_out,
    user_input: str = "",
    trade_intent: StructuredTradeIntent | None = None,
    pattern_evidence_metadata: dict | None = None,
    analysis_context: dict | None = None,
    analysis_options: dict | None = None,
) -> int | None:
    """
    v3 决策完成后写入 _DECISION_STORE / _ALLOC_EXPLAIN_STORE / _PRIMARY_INTENT_CACHE
    + save_conversation_turn（R2 修复）。
    """
    try:
        from decision_engine.decision_flow import DecisionResult, FlowStage
        from decision_engine.types import IntentResult
        from backend.services.decision_service import (
            _DECISION_STORE, _PRIMARY_INTENT_CACHE, _ALLOC_EXPLAIN_STORE,
            _calc_asset_breakdown, save_conversation_turn,
        )

        intent_dict = plan_out.intent if isinstance(plan_out.intent, dict) else {}
        primary_intent = intent_dict.get("primary_intent", "")

        # _PRIMARY_INTENT_CACHE（D2 顺手修）
        _PRIMARY_INTENT_CACHE[conversation_id] = primary_intent

        route = plan_out.route

        # ── PositionDecision → _DECISION_STORE ──
        if route in ("position_single", "position_multi"):
            intent_obj = IntentResult(
                asset=intent_dict.get("asset", ""),
                action_type=intent_dict.get("action_type") or "持有评估",
                time_horizon="未知",
                trigger=None,
                confidence_score=intent_dict.get("confidence", 0.9),
            )
            dr = DecisionResult(
                decision_id=decision_id,
                stage=FlowStage.DONE,
                intent=intent_obj,
                data=getattr(exec_out, "loaded_data", None),
                pre_check=getattr(exec_out, "pre_check_result", None),
                rules=getattr(exec_out, "rule_result", None),
                signals=getattr(exec_out, "signal_result", None),
                llm=getattr(expr_out, "llm_result", None) if expr_out else None,
            )
            # Explain uses the same gated snapshot evidence as the final response.
            dr._position_evidence = getattr(exec_out, "position_evidence", {})
            dr._market_data = getattr(exec_out, "market_data", None)
            if dr._position_evidence:
                from backend.services.market_data.evidence import safe_market
                dr._market_data = safe_market(dr._market_data, dr._position_evidence)
            dr._analysis_run_id = current().analysis_run_id if current() else None
            _DECISION_STORE.setdefault(conversation_id, {})[decision_id] = dr

        # ── Portfolio 类 → _ALLOC_EXPLAIN_STORE ──
        elif route == "portfolio" and expr_out:
            loaded = getattr(exec_out, "loaded_data", None)
            generic_llm = getattr(expr_out, "llm_result", None)
            portfolio_result = expr_out.structured_payload or {}

            asset_breakdown = None
            if loaded and loaded.positions:
                try:
                    asset_breakdown = _calc_asset_breakdown(loaded.positions)
                except Exception:
                    pass

            _intent_config = {
                "PortfolioReview": "portfolio_review",
                "AssetAllocation": "asset_allocation",
                "PerformanceAnalysis": "performance_analysis",
            }
            intent_type_key = _intent_config.get(primary_intent, "portfolio_review")

            explain_data = {
                "decision_id": decision_id,
                "stage": "done",
                "was_aborted": False,
                "aborted_reason": None,
                "intent": {
                    "primary_intent": primary_intent,
                    "asset": None,
                    "action": portfolio_result.get("conclusion_type") or intent_type_key,
                    "time_context": None,
                    "confidence": intent_dict.get("confidence", 0.9),
                    "intent_type": intent_type_key,
                    "is_inherited": False,
                },
                "data": {
                    "total_assets": loaded.total_assets if loaded else None,
                    "asset_breakdown": asset_breakdown,
                    "position_count": len(loaded.positions) if loaded else 0,
                    "research": list(loaded.research) if loaded and loaded.research else [],
                    "retrieved_principles": [
                        {
                            "content": c.content,
                            "source_type": c.source_type,
                            "source_channel": getattr(c, "source_channel", "local_principles"),
                            "parent_doc_path": c.parent_doc_path,
                            "date": getattr(c, "date", None),
                            "semantic_score": round(c.semantic_score, 3),
                        }
                        for c in (getattr(loaded, "retrieved_principles", None) or [])
                    ] if loaded else [],
                    "retrieved_research_views": [
                        {
                            "content": c.content,
                            "source_type": c.source_type,
                            "source_channel": getattr(c, "source_channel", "local_rag"),
                            "parent_doc_path": c.parent_doc_path,
                            "date": getattr(c, "date", None),
                            "semantic_score": round(c.semantic_score, 3),
                        }
                        for c in (getattr(loaded, "retrieved_research_views", None) or [])
                    ] if loaded else [],
                },
                "rules": None,
                "signals": None,
                "pre_check": None,
                "llm": {"reasoning": portfolio_result.get("key_findings", [])}
                       if generic_llm and not getattr(generic_llm, "is_fallback", False)
                       else None,
                "generic_llm": {
                    "chat_answer": getattr(generic_llm, "chat_answer", "") if generic_llm else "",
                    "is_fallback": getattr(generic_llm, "is_fallback", False) if generic_llm else False,
                    "error": getattr(generic_llm, "error", None) if generic_llm else None,
                },
                "portfolioResult": portfolio_result,
            }
            _ALLOC_EXPLAIN_STORE[f"{conversation_id}:{decision_id}"] = explain_data

        if expr_out and (getattr(exec_out, "position_evidence", {}) or
                (route == "portfolio" and primary_intent in {"PortfolioReview", "AssetAllocation"})):
            from backend.services.explain_policy import remember
            assessment = getattr(exec_out, "position_evidence", {})
            remember(conversation_id, decision_id, portfolio_id=plan_out.portfolio_id,
                assessments=[assessment] if assessment else getattr(exec_out, "portfolio_evidence", []),
                projected=expr_out.structured_payload or {}, asset_view=analysis_context,
                options=analysis_options)

        # ── R2 修复：保存对话历史 ──
        chat_answer = getattr(expr_out, "chat_answer", "") if expr_out else ""
        if not chat_answer:
            chat_answer = "(无回复内容)"
        asset = intent_dict.get("asset") if intent_dict else None
        try:
            assistant_message_id = await asyncio.to_thread(
                save_conversation_turn,
                conversation_id, user_input, chat_answer,
                primary_intent, asset,
                assistant_metadata=_assistant_metadata(
                    trade_intent,
                    pattern_evidence_metadata,
                ),
            )
        except Exception as e:
            logger.warning(f"[v3] save_conversation_turn 失败: {e}")
            assistant_message_id = None

        return assistant_message_id

    except Exception as e:
        logger.warning(f"[v3] store 写入失败（不阻断主流程）: {e}")
        return None


def _build_done_payload(
    plan_out,
    expr_out,
    review_out,
    decision_id: str,
    *,
    pattern_evidence_metadata: dict | None = None,
) -> dict:
    """构造 done 事件 payload（兼容 v2.6 结构）。"""
    validator_payload = {
        "passed": review_out.passed,
        "action": review_out.action,
        "failures": [
            {"rule": r, "message": m, "severity": "hard"}
            for r, m in zip(review_out.failed_rules, review_out.failure_messages)
        ],
    }

    intent = plan_out.intent or {}
    primary_intent = intent.get("primary_intent", "") if isinstance(intent, dict) else ""

    # v3.2 actionable 字段（所有路由共用）
    actionable_fields = {
        "actionable": getattr(expr_out, "actionable", False),
        "actionable_hint": getattr(expr_out, "actionable_hint", None),
    }

    # PositionDecision
    if plan_out.route in ("position_single", "position_multi"):
        from decision_engine.llm_engine import LLMResult
        llm_result = expr_out.llm_result

        if isinstance(llm_result, LLMResult):
            payload = {
                "decision_id": decision_id,
                "conclusion_level": llm_result.decision,
                "conclusion_label": llm_result.decision_cn,
                "mode": expr_out.mode,
                "decisionResult": expr_out.structured_payload,
                "rawText": expr_out.raw_text,
                "validator": validator_payload,
                **actionable_fields,
            }
            if pattern_evidence_metadata is not None:
                payload["pattern_evidence"] = pattern_evidence_metadata
            return payload
        payload = {
            "decision_id": decision_id,
            "conclusion_level": "HOLD",
            "conclusion_label": "观望",
            "mode": "fallback",
            "decisionResult": None,
            "rawText": expr_out.raw_text,
            "validator": validator_payload,
            **actionable_fields,
        }
        if pattern_evidence_metadata is not None:
            payload["pattern_evidence"] = pattern_evidence_metadata
        return payload

    # Portfolio 类
    if plan_out.route == "portfolio":
        label_map = {
            "PortfolioReview": ("portfolio_review", "组合全面评估", "portfolioResult"),
            "AssetAllocation": ("asset_allocation", "资产配置分析", "allocationResult"),
            "PerformanceAnalysis": ("performance_analysis", "收益表现分析", "performanceResult"),
        }
        level, label, result_key = label_map.get(
            primary_intent, ("portfolio_unknown", primary_intent, "portfolioResult")
        )
        payload = {
            "decision_id": decision_id,
            "conclusion_level": level,
            "conclusion_label": label,
            result_key: expr_out.structured_payload,
            "validator": validator_payload,
            **actionable_fields,
        }
        return payload

    # General chat
    return {
        "decision_id": None,
        "conclusion_level": "general_chat",
        "conclusion_label": "普通对话",
        **actionable_fields,
    }


def run_company_pool_research(request, **operator_context):
    """Explicit public research Skill entry; no position/portfolio or model run.

    Operator context is supplied by the isolated Worker, not external request
    fields. The existing S3 engine owns all calculations and frozen artifacts.
    """
    from backend.skills import invoke_skill
    return invoke_skill('wp-compare-quality-valuation', request=request, **operator_context)
