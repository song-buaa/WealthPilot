from pathlib import Path
import runpy


select = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/release_checks.py"))["select"]


def test_docs_skip_runtime_checks():
    assert select(["README.md", "docs/PROJECT_GOVERNANCE.md", "pocs/poc03_mac_mini/README.md"]) == (set(), False, False, False, False)


def test_market_and_mcp_checks_do_not_include_the_browser():
    assert select(["backend/services/market_data/quote_service.py", "pocs/chatgpt_skills/server.py"]) == (
        {"tests/test_market_quote.py", "tests/test_public_market_kline.py"}, False, True, False, False
    )


def test_web_trade_boundaries_and_unclassified_runtime_get_coverage():
    assert select(["backend/services/action/order_manager.py"])[1:] == (False, False, True, True)
    assert select(["frontend/src/App.tsx"])[1:] == (False, False, True, False)
    assert select(["frontend/src/components/ConfirmOrderDialog.tsx"])[1:] == (False, False, True, True)
    assert select(["backend/api/consumption_mcp.py"])[1:] == (False, True, False, False)
    assert select(["skills/active/method.md"])[1] is True
    assert select(["docs/PATTERN_EVIDENCE_V1_REVIEW_GOVERNANCE_ACCEPTANCE.md"])[0] == {
        "tests/technical_patterns"
    }
    assert select([], full=True)[1] is True
