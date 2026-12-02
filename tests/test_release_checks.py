from scripts.release_checks import select


def test_docs_skip_runtime_checks():
    assert select(["README.md", "docs/PROJECT_GOVERNANCE.md"]) == (set(), False, False, False, False)


def test_market_and_mcp_checks_do_not_include_the_browser():
    assert select(["backend/market_data/example.py", "pocs/chatgpt_skills/server.py"]) == (
        {"tests/test_market_quote.py", "tests/test_public_market_kline.py"}, False, True, False, False
    )


def test_web_trade_boundaries_and_unclassified_runtime_get_coverage():
    assert select(["backend/services/action/order_manager.py"])[1:] == (False, False, True, True)
    assert select(["frontend/src/App.tsx"])[1:] == (False, False, True, False)
    assert select(["skills/active/method.md"])[1] is True
    assert select([], full=True)[1] is True
