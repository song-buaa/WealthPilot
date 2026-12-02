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


def test_asset_view_and_wealth_consumers_select_focused_backend_and_mcp_checks():
    assert select(["app/asset_views.py", "app/fx_service.py", "backend/api/wealth.py"]) == (
        {"tests/test_u1_asset_views.py", "tests/test_cnh_fx.py", "tests/test_wealth_service.py", "tests/test_u1_api.py"},
        False, True, False, False,
    )


def test_known_api_and_etf_changes_do_not_require_full_backend_or_web():
    assert select(["backend/api/allocation.py", "backend/services/instruments/etf_refresh.py"]) == (
        {"tests/test_allocation_snapshot_errors.py", "tests/test_etf_refresh.py"},
        False, False, False, False,
    )


def test_shared_sqlite_and_unknown_paths_keep_full_backend_fallback():
    assert select(["app/shared_sqlite.py"])[1:] == (True, True, False, False)
    assert select(["backend/main.py"])[1] is True
    assert select(["backend/services/unclassified.py"])[1] is True
