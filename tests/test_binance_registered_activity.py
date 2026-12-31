"""Native activity contract; all records here are synthetic."""
from decimal import Decimal
from hashlib import sha256
from base64 import b64encode
import json
from types import SimpleNamespace as N

import pytest

from backend.services.portfolio_history import registered_activity as act


def page(events):
    raw = json.dumps(events).encode()
    return dict(path="/fapi/v1/income", body_b64=b64encode(raw).decode(),
                status=200, sha256=sha256(raw).hexdigest(), observed_at="2025-02-02T23:00:00+00:00")


def history():
    start, stop = "2025-02-01T15:00:00+00:00", "2025-02-02T15:35:00+00:00"
    def leg(when, amount):
        return dict(ms=act._ms(when), observed_at=when, wallet=amount)
    def point(when, amount):
        return dict(um_observation=dict(observed_at=when, wallet_balance=amount, equity=amount,
                                        positions_open=False, unrealized_pnl="0"))
    first, last = leg(start, "100"), leg(stop, "101")
    fill = dict(asset="USDT", incomeType="REALIZED_PNL", time=first["ms"]+1, tranId=21, tradeId="a", income="1.50")
    fee = dict(fill, incomeType="COMMISSION", income="-0.50")
    raw = dict(marks=[first, last], params=dict(startTime=first["ms"]+1, endTime=last["ms"], limit=1000),
               receipts=[page([fill, fee])])
    return raw, point(start, "100"), point(stop, "101"), fill, fee


def test_postings_are_deduplicated_by_kind_and_native_id_and_never_by_minute():
    record, a, b, f, fee = history()
    income = act._cash(record, a, b)
    assert income["COMMISSION"] == Decimal("-0.5") and sum(income.values()) == 1


@pytest.mark.parametrize("issue", ["truncated", "transfer", "mismatch", "offset", "duplicate",
                                   "clock", "currency", "other_position", "blank_trade", "hash"])
def test_incomplete_or_inconsistent_cash_never_closes(issue):
    record, a, b, fill, fee = history()
    if issue == "truncated":
        record["params"]["limit"] -= 1
    if issue == "transfer":
        fill["incomeType"] = "TRANSFER"
    if issue == "mismatch":
        fee["income"] = "-0.25"
    if issue == "offset":
        record["params"]["startTime"] -= 1
    if issue == "clock":
        fill["time"] = record["marks"][0]["ms"]
    if issue == "currency":
        fill["asset"] = "USDC"
    if issue == "other_position":
        b["um_observation"]["positions_open"] = True
    if issue == "blank_trade":
        fee["tradeId"] = ""
    record["receipts"] = [page([fill, fee] * (2 if issue == "duplicate" else 1))]
    if issue == "hash":
        record["receipts"][0]["sha256"] = "0"*64
    with pytest.raises(ValueError):
        act._cash(record, a, b)


def test_funding_transfer_requires_a_unique_paid_order_and_zero_dust():
    leg = dict(status="CONFIRMED", asset="USDC", type="MAIN_FUNDING", tranId=7, timestamp=2, amount="1.7")
    order = dict(createTime=3, orderId=10, quoteId="x", orderStatus="SUCCESS", walletType="FUNDING",
                 fromAsset="USDC", toAsset="USDT", fromAmount="1.7", toAmount="1.8")
    doc = dict(movement=[dict(rows=[leg],total=1)], conversion=dict(list=[order], moreData=False))
    path = {"MAIN_FUNDING": [leg]}
    assert act._convert(doc, path, "USDC", 1, 4) == (leg, order)
    for route, case in [({"MAIN_FUNDING": [leg,leg]}, doc), (path, dict(doc, conversion=dict(
            list=[dict(order, fromAmount="1.69999999")], moreData=False)))]:
        with pytest.raises(ValueError):
            act._convert(case, route, "USDC", 1, 4)


def test_absent_or_unsigned_packet_never_confers_eligibility(tmp_path):
    assert act.read_registered_activity(tmp_path, N(), {}, {}) is None
    path = tmp_path/"binance-registered-activity-v1.json"
    path.write_text('{}')
    path.chmod(0o600)
    assert act.read_registered_activity(tmp_path, N(), {}, {}) is None


def test_hard_scope_before_loading_any_sidecar(monkeypatch, tmp_path):
    monkeypatch.setattr(act, "_read", lambda *_: pytest.fail("No new authority from an unbound endpoint"))
    assert act.read_registered_activity(tmp_path, N(), {}, {}) is None
