"""Synthetic Flex positions matching verified public listing identifiers."""
from datetime import date
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from backend.services.portfolio_history.weekly_returns import contributions, flex_lots

IB01 = dict(symbol="IB01", conid="354802220", isin="IE00BGSF1X88", listingExchange="LSEETF")
CBU3 = dict(symbol="CSBGU3", conid="79000224", isin="IE00B3VWN179", listingExchange="EBS")


def lots(root, *rows, day=date(2026, 12, 18), mapping=None):
    tree = ET.fromstring('<FlexQueryResponse><FlexStatements><FlexStatement accountId="fixture">'
                         '<OpenPositions/></FlexStatement></FlexStatements></FlexQueryResponse>')
    tree.find(".//FlexStatement").set("toDate", day.isoformat())
    for row in rows:
        values = dict(currency="USD", assetCategory="STK", subCategory="ETF", position="2",
                      markPrice="10", reportDate=day.strftime("%Y%m%d"))
        ET.SubElement(tree.find(".//OpenPositions"), "OpenPosition", {**values, **row})
    data = ET.tostring(tree)
    digest = sha256(data).hexdigest()
    folder = root.resolve() / "data" / "ibkr-flex-private"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (digest + ".xml")
    path.write_bytes(data)
    path.chmod(0o600)
    book = SimpleNamespace(daily=[SimpleNamespace(day=day, sha=digest)])
    return flex_lots(root.resolve() / "config", day, "fixture", book, mapping or {})[0]


def test_treasury_history_uses_trade_keys_and_verified_dates(tmp_path):
    first = lots(tmp_path, IB01, CBU3)
    last = lots(tmp_path, dict(IB01, markPrice="11"), dict(CBU3, symbol="CBU3", markPrice="11"))
    assert set(first) == set(last) == {"IB01:LSE", "CBU3:LSE"}
    parts = contributions(first, last, [], [], Decimal(1), Decimal(1))
    assert [(p[0], p[1], p[4]) for p in parts] == [
        ("CBU3:LSE", "FIXED_INCOME", 2), ("IB01:LSE", "FIXED_INCOME", 2)]
    with pytest.raises(ValueError, match="LISTING_COLLISION"):
        lots(tmp_path, CBU3, dict(CBU3, symbol="CBU3"))


@pytest.mark.parametrize("changes", [
    {"isin": IB01["isin"]}, {"conid": IB01["conid"]}, {"isin": ""},
    {"symbol": "IB01"}, {"listingExchange": "NASDAQ"}, {"subCategory": "COMMON"},
    {"assetCategory": "OPT"}, {"reportDate": "20261219"},
])
def test_conflict_never_uses_cached_class(tmp_path, changes):
    row = dict(CBU3, **changes)
    mapping = {(row["conid"], "CSBGU3:EBS", "USD"): "FIXED_INCOME"}
    assert next(iter(lots(tmp_path, row, mapping=mapping).values())).category == "UNKNOWN"


def test_no_early_classification_or_unqualified_listing(tmp_path):
    for day, expected in [(17, "UNKNOWN"), (18, "FIXED_INCOME")]:
        rows = lots(tmp_path, IB01, CBU3, day=date(2026, 8, day))
        assert len(rows) == 2 and {r.category for r in rows.values()} == {expected}
    assert not lots(tmp_path, dict(IB01, currency="GBP"), dict(CBU3, conid=""))
