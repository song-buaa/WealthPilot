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
    assert method["method_id"] == "investment_execution_timing.v1"
    assert method["status"] == "PO_APPROVED" and method["execution_authorized"] is False
    for requirement in (
        "按原计划执行", "从尚未执行的建仓预算中扣除", "市场贪婪不单独产生减仓需求",
        "不因短期情绪改变战略目标", "网页无法访问或数据无法核验时，标为不可用",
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
        delivered = report_projection(result.model_copy(update={"scope": {"execution_timing_method": method}}))
        assert delivered.scope["execution_timing_method"] == method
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
