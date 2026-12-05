"""Offline acceptance for the signed execution-timing context and its consumers."""
import asyncio
import hashlib
from pathlib import Path

import pytest

from backend.services.investment_policy import execution_timing, runtime
from pocs.chatgpt_skills.analysis import AnalysisResult, analyze
from pocs.chatgpt_skills.position_jobs import report_projection
from tests.test_policy_integration import active  # noqa: F401


def test_one_signed_method_exposes_the_approved_scenarios_and_formulas(tmp_path, monkeypatch):
    source = execution_timing.ASSET.read_bytes()
    method = execution_timing.reference()
    assert hashlib.sha256(source).hexdigest() == method["source_sha256"]
    assert method["method_id"] == "investment_execution_timing.v2.0"
    assert method["version"] == "2.0"
    assert method["status"] == "PO_APPROVED" and method["execution_authorized"] is False
    for requirement in (
        "按原计划推进", "从尚未执行的建仓预算扣除", "贪婪不独立产生减仓需求",
        "不以短期情绪或事件定价改变战略权重", "官网及合理范围内的搜索、转载均未取得可用观察时",
        "TR_(t-251)", "TR_asset,t-20", "R20(asset) - R20(SPY)", "SPY 对自身的相对强弱不适用",
    ):
        assert requirement in method["guidance"]
    assert method["market_inputs"] == "NOT_QUERIED_BY_METHOD"
    with execution_timing.bind_reference(True):
        assert method["method_id"] in execution_timing.prompt_text()
    assert execution_timing.prompt_text() == ""
    invalid = tmp_path / "substituted.md"
    invalid.write_bytes(source + b"\n")
    monkeypatch.setattr(execution_timing, "ASSET", invalid)
    execution_timing._sections.cache_clear()
    try:
        unverified = execution_timing.reference()
        assert unverified["status"] == "UNAVAILABLE" and "guidance" not in unverified
    finally:
        execution_timing._sections.cache_clear()


def test_portfolio_estimate_delivers_the_method_without_research_or_qualification(active, monkeypatch):
    from backend.services import allocation_service
    from pocs.chatgpt_skills import analysis

    monkeypatch.setattr(allocation_service, "read_allocation_estimate",
                        lambda *args, **kwargs: {"observed_subtotal_cny": "120", "issues": ["DENOMINATOR_UNVERIFIED"]})

    async def no_research(*args, **kwargs):
        raise AssertionError("the portfolio estimate must not call PEER or a model")

    monkeypatch.setattr(analysis, "_analyze_owned", no_research)
    before = active[0].path.read_bytes()
    req = {"question": "测试：已低配 ETF 的新增资金执行节奏"}
    plain = asyncio.run(analyze(None, 7, "review_portfolio", req, synthetic=True))
    timing = asyncio.run(analyze(None, 7, "review_portfolio", {**req, "execution_timing": True}, synthetic=True))
    assert plain["scope"]["policy_reference"] == timing["scope"]["policy_reference"]
    assert "execution_timing_method" not in plain["scope"]
    assert timing["scope"]["execution_timing_method"] == execution_timing.reference()
    assert "执行时机参考 v2.0" in timing["conclusion"]
    assert "未取得情绪或合格总回报证据" in timing["conclusion"]
    assert timing["evidence"] == plain["evidence"] and timing["status"] == "partial"
    assert not timing["execution_authorized"] and not timing["order_created"]
    macro = asyncio.run(analyze(None, 7, "review_portfolio", {
        "question": "FOMC 对组合和短期固收的风险", "evidence_focus": "macro_risk",
    }, synthetic=True))
    assert macro["scope"]["execution_timing_method"] == execution_timing.reference("macro_risk")
    assert "CME FedWatch" in macro["scope"]["execution_timing_method"]["evidence_workflow"]
    assert "执行时机参考" not in macro["conclusion"]
    assert macro["evidence"] == plain["evidence"] and not macro["execution_authorized"]
    assert active[0].path.read_bytes() == before


def test_async_reader_retains_only_the_original_run_method_and_never_backfills_history():
    result = AnalysisResult(synthetic=True, scenario="analyze_position", status="partial",
                            issues=[], queried_at="2026-12-01", conclusion="Original conclusion")
    original = report_projection(result)
    assert "execution_timing_method" not in original.scope
    with execution_timing.bind_reference(True) as method:
        assert report_projection(result) == original
        historical = {"method_id": "investment_execution_timing.v1", "version": "1.0",
                      "source_sha256": "0a804df71a22ac21a383bbcb1f7831d46da11092bab41785abb17084f1c58961", "status": "PO_APPROVED"}
        v11 = {**historical, "method_id": "investment_execution_timing.v1.1", "version": "1.1",
               "source_sha256": "389c73721244116ce53792d85edb6ea790db191aa7a7f88f8a8e91bbe3d1a0d1"}
        for saved in (historical, v11):
            delivered = report_projection(result.model_copy(update={"scope": {"execution_timing_method": saved}}))
            assert delivered.scope["execution_timing_method"] == saved
            assert delivered.conclusion == original.conclusion
            assert delivered.execution_authorized is False
        assert method["method_id"] == "investment_execution_timing.v2.0"


def test_current_peer_policy_reference_stays_separate(active):
    policy = runtime.peer_context(7)
    with execution_timing.bind_reference(True):
        projected = runtime.peer_context(7)
        method = projected.pop("execution_timing_method")
        assert projected["policy_reference"] == policy["policy_reference"]
        assert projected["rules"] == policy["rules"]
        assert method == execution_timing.reference()
        assert method["method_id"] in runtime.prompt(7)
    assert "execution_timing_method" not in runtime.peer_context(7)


def test_v11_preserves_v10_bytes_signed_principles_formulas_and_research():
    previous = execution_timing.ASSET.with_name("investment_execution_timing.v1.md").read_bytes()
    assert hashlib.sha256(previous).hexdigest() == "0a804df71a22ac21a383bbcb1f7831d46da11092bab41785abb17084f1c58961"
    v1 = previous.decode("utf-8")
    previous_v11 = execution_timing.ASSET.with_name("investment_execution_timing.v1.1.md").read_bytes()
    assert hashlib.sha256(previous_v11).hexdigest() == "389c73721244116ce53792d85edb6ea790db191aa7a7f88f8a8e91bbe3d1a0d1"
    v11 = previous_v11.decode("utf-8")

    def chapter(text, start, stop):
        return text[text.index(start):text.index(stop)]

    assert chapter(v1, "## 二、", "## 三、") == chapter(v11, "## 二、", "## 三、")
    assert chapter(v1, "## 五、", "## 六、") == chapter(v11, "## 五、", "## 六、")
    assert [line for line in v1.splitlines() if line.startswith(("`DD252_t", "`R20(asset)", "`RS20("))] == [
        line for line in v11.splitlines() if line.startswith(("`DD252_t", "`R20(asset)", "`RS20("))
    ]


def test_active_contract_explains_controlled_evidence_outcomes():
    method = execution_timing.reference()
    assert method["authority"] == "ANALYSIS_REFERENCE"
    guidance = method["guidance"]
    for requirement in (
        "OFFICIAL_VERIFIED", "官网受限", "主动寻找有明确 CNN 来源", "未获交叉确认",
        "DIRECTION_ONLY", "实质方向冲突不能解决",
        "官网及合理范围内的搜索、转载均未取得可用观察时", "NOT_QUERIED",
    ):
        assert requirement in guidance
    workflow = method["evidence_workflow"]
    for requirement in (
        "proactively request applicable missing DD252 and RS20", "252 completed, qualified asset closes", "count=300",
        "21 completed, qualified closes", "Reuse the asset DD252 tail", "share one SPY series", "one qualified market observation",
        "both start/end and a sufficient count", "complete_range_verified=false alone does not prove",
        "preserve UNKNOWN for strict results",
        "Skip auxiliary lookups for pure quotes",
    ):
        assert requirement in workflow


def test_unapproved_method_cannot_enter_analysis_prompt(monkeypatch):
    unapproved = {**execution_timing.reference(), "status": "PENDING_PO_APPROVAL"}
    monkeypatch.setattr(execution_timing, "reference", lambda: unapproved)
    with execution_timing.bind_reference(True):
        assert execution_timing.prompt_text() == ""


def test_signature_retains_the_approved_professional_chapters():
    original = (Path(__file__).resolve().parents[1] / "docs/archive"
                / "WealthPilot_Investment_Decision_Evidence_v2.0_DRAFT.md").read_bytes()
    assert hashlib.sha256(original).hexdigest() == "83788cb9604f685e117fb956663d35c1e2b33d9a889bd8e4409d53999340f9dd"
    signed = execution_timing.ASSET.read_bytes()
    first, sixth, seventh = [f"## {chapter}、".encode() for chapter in ("一", "六", "七")]
    assert signed[signed.index(first):signed.index(sixth)] == original[original.index(first):original.index(sixth)]
    assert signed[signed.index(seventh):] == original[original.index(seventh):]


@pytest.mark.parametrize(("focus", "required"), [("event_risk", "Polymarket"), ("macro_risk", "CME FedWatch")])
def test_single_position_consumes_focus_without_execution_or_job_changes(focus, required, active, monkeypatch):
    from pocs.chatgpt_skills import analysis

    request = analysis.AnalysisRequest(question="研究当前重大风险", evidence_focus=focus)
    legacy = analysis.AnalysisRequest(question=request.question)
    assert "evidence_focus" not in legacy.wire_payload()
    assert request.wire_payload()["evidence_focus"] == focus
    assert "execution_timing" not in request.wire_payload()

    async def owned(*args, **kwargs):
        prompt = execution_timing.prompt_text()
        assert required in prompt and "CNN/DD252/RS20" not in prompt
        assert len(prompt.encode()) < 1800
        return AnalysisResult(synthetic=True, scenario="analyze_position", status="unavailable",
                              issues=[], queried_at="2026-12-05", conclusion="Isolated").model_dump(mode="json")

    monkeypatch.setattr(analysis, "_analyze_owned", owned)
    result = asyncio.run(analyze(None, 7, "analyze_position", request.wire_payload(), synthetic=True))
    assert result["scope"]["execution_timing_method"] == execution_timing.reference(focus)
    assert not result["execution_authorized"] and not result["order_created"]
    assert not execution_timing.prompt_text()
