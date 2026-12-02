"""Offline acceptance for the signed execution-timing context and its consumers."""
import asyncio
import hashlib

from backend.services.investment_policy import execution_timing, runtime
from pocs.chatgpt_skills.analysis import AnalysisResult, analyze
from pocs.chatgpt_skills.position_jobs import report_projection
from tests.test_policy_integration import active  # noqa: F401


def test_one_signed_method_exposes_the_approved_scenarios_and_formulas(tmp_path, monkeypatch):
    source = execution_timing.ASSET.read_bytes()
    method = execution_timing.reference()
    assert hashlib.sha256(source).hexdigest() == method["source_sha256"]
    assert method["method_id"] == "investment_execution_timing.v1.1"
    assert method["version"] == "1.1"
    assert method["status"] == "PO_APPROVED" and method["execution_authorized"] is False
    for requirement in (
        "按原计划执行", "从尚未执行的建仓预算中扣除", "市场贪婪不单独产生减仓需求",
        "不因短期情绪改变战略目标", "官网、合理范围内的搜索和转载核查均没有可用观察时",
        "TR_(t-251)", "TR_asset,t-20", "R20(asset) - R20(SPY)", "SPY 对自身的相对强弱标为不适用",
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
    assert "执行时机参考 v1.1" in timing["conclusion"]
    assert "未取得情绪或合格总回报证据" in timing["conclusion"]
    assert timing["evidence"] == plain["evidence"] and timing["status"] == "partial"
    assert not timing["execution_authorized"] and not timing["order_created"]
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
        delivered = report_projection(result.model_copy(update={"scope": {"execution_timing_method": historical}}))
        assert delivered.scope["execution_timing_method"] == historical
        assert method["method_id"] == "investment_execution_timing.v1.1"
        assert delivered.conclusion == original.conclusion
        assert delivered.execution_authorized is False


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
    v11 = execution_timing.ASSET.read_text()

    def chapter(text, start, stop):
        return text[text.index(start):text.index(stop)]

    assert chapter(v1, "## 二、", "## 三、") == chapter(v11, "## 二、", "## 三、")
    assert chapter(v1, "## 五、", "## 六、") == chapter(v11, "## 五、", "## 六、")
    assert [line for line in v1.splitlines() if line.startswith(("`DD252_t", "`R20(asset)", "`RS20("))] == [
        line for line in v11.splitlines() if line.startswith(("`DD252_t", "`R20(asset)", "`RS20("))
    ]


def test_v11_contract_explains_controlled_evidence_outcomes():
    method = execution_timing.reference()
    assert method["authority"] == "ANALYSIS_REFERENCE"
    guidance = method["guidance"]
    for requirement in (
        "OFFICIAL_VERIFIED", "官网受限", "主动寻找最新 CNN 指数", "未获交叉确认",
        "DIRECTION_ONLY", "方向存在实质冲突时保留不确定性",
        "官网、合理范围内的搜索和转载核查均没有可用观察时", "NOT_QUERIED",
    ):
        assert requirement in guidance
    workflow = method["evidence_workflow"]
    for requirement in (
        "proactively request applicable missing DD252 and RS20", "252 completed, qualified asset closes", "count=300",
        "21 completed, qualified closes", "Reuse the asset DD252 tail", "share one SPY series", "one qualified market observation",
        "both start/end and a sufficient count", "complete_range_verified=false alone does not prove",
        "preserve UNKNOWN for strict results",
        "Skip these lookups for pure quotes, holdings",
    ):
        assert requirement in workflow


def test_unapproved_method_cannot_enter_analysis_prompt(monkeypatch):
    unapproved = {**execution_timing.reference(), "status": "PENDING_PO_APPROVAL"}
    monkeypatch.setattr(execution_timing, "reference", lambda: unapproved)
    with execution_timing.bind_reference(True):
        assert execution_timing.prompt_text() == ""
