"""Regression for the reading view without changing a signed result."""
from copy import deepcopy
from decimal import Decimal

from backend.services import s3_v11_report as report
from backend.services.s3_v11 import research


def test_versioned_report_preserves_case_status_and_uses_extended_tsla_attribution():
    basis = {
        symbol: {"scope": "TEST", "cases": {k: {"annualized_return": "-0.35134729"}
                                             for k in report.CASES}}
        for symbol in report.model.SYMS
    }
    result = research.result(basis)
    original = deepcopy(result)
    view = report.render(result, result)
    rows = report.attribution(result, report.reference())
    tsla = rows["TSLA"]
    assert tsla["scope"] == "BOUNDED_EXTENDED"
    assert tsla["v1_0_core"]["base"] == "-0.35134729"
    assert tsla["v1_0"]["base"] == "-0.34707694"
    expected = (Decimal(str(tsla["m"]["base"])) - Decimal(tsla["v1_0"]["base"])) * 100
    assert Decimal(tsla["base_delta_pp"]) == expected
    assert format(expected, ".2f") == "-0.06"
    for excerpt in ("TSLA旧主营独列", "N/F（融资失败）", "未校准（限定经济范围）", "UNKNOWN",
                    "1.103351354bn", "23.648646m", "Class A", "Class C", "四类参考价格",
                    "782.8亿美元", "15.74亿美元", "810 条路径", "Y6再投资"):
        assert excerpt in view
    assert all(f"## {symbol}:US" in view for symbol in report.model.SYMS)
    assert "bundle.json" not in view
    assert result == original


def test_cash_reconciliation_and_settlement_labels_keep_signed_scopes():
    aapl = report.model.route("AAPL", "cautious")
    assert tuple(map(report.number, report.closing_cash_bridge(aapl))) == (
        "448.02", "35.00", "413.02"
    )
    for channel in ("M", "E"):
        terminal, proxy, wealth = report.settlement_row(aapl, channel)
        assert terminal == report.number(aapl[channel]["terminal"])
        assert proxy == "5.40"
        assert wealth == report.number(aapl[channel]["wealth"])

    goog = report.model.route("GOOG", "cautious")
    assert report.closing_cash_bridge(goog) is None
    assert set(report.settlement_row(goog, "M")) == {"N/F（融资失败）"}
    tsla = report.model.route("TSLA")
    assert report.closing_cash_bridge(tsla) is None
    assert set(report.settlement_row(tsla, "E")) == {"未校准（限定经济范围）"}
    ant = report.model.route("ANT")
    closing, reserve, excess = report.closing_cash_bridge(ant)
    assert ant["adapter_details"]["cash"] == closing
    assert excess == closing - reserve
