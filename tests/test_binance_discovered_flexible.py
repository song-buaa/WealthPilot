"""Offline owner, endpoint and native quantity checks for a newly held product."""
from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.services.broker_sync.binance.client import (
    BinanceReadonlyClient, Configuration, EARN_PREFIX, receipt_candidate,
)
from backend.services.broker_sync.binance.earn import _page, receipt_assets
from backend.services.broker_sync.binance.flexible_evidence import _bridge, _legs
from backend.services.broker_sync.binance.sync_service import BinanceSyncService

NOW = 1800000000000
CFG = Configuration("42", "fake", "fake")


def inventory():
    return dict(uid=42, accountType="SPOT", balances=[
        dict(asset=code, free=str(qty), locked="0")
        for code, qty in (("LDUSDC", 1), ("LDXY7", 1), ("LDXYZ", 0), ("ETH", 3))
    ])


def test_candidate_is_bound_to_verified_account_not_a_permanent_transport_exception():
    scope = inventory()
    reader = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000,
        transport=lambda path, query, headers: (200, {}, json.dumps(
            scope if path.endswith("/account") else {"total":0,"rows":[]}).encode()))
    reader.offset_ms = 0
    assert receipt_assets(scope) == {"USDC", "XY7"}
    assert receipt_candidate("LDXY7") == "XY7"
    for code in (None, "ETH", "LD", "LDX/", "LDLDX", "LDé"):
        assert receipt_candidate(code) is None
    with pytest.raises(ValueError):
        _page(reader, "position", {}, asset="USDC")
    reader.get("/api/v3/account", {"omitZeroBalances": "false"})
    for token in ("USDC","XY7"):
        assert _page(reader, "position", {}, asset=token)["status"] == "OBSERVED_EMPTY"
    for unrelated in ("ETH","XYZ","LDXY7"):
        with pytest.raises(ValueError):
            reader.get(EARN_PREFIX+"position", {"asset":unrelated, "current":1, "size":100})
    with pytest.raises(ValueError):
        reader.get(EARN_PREFIX+"personalLeftQuota", {"productId":"XY7XYZ"})
    scope["uid"] = 43
    with pytest.raises(ValueError, match="UID_MISMATCH"):
        reader.get("/api/v3/account")
    assert not reader.held_flexible_candidates


def product(asset):
    identity = dict(asset=asset, productId="provider-code-72")

    def page(*rows):
        return dict(status="OBSERVED" if rows else "OBSERVED_EMPTY",
                    total=len(rows), rows=list(rows), observed_at=datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat(),
                    page_sha256=["b"*64])

    return dict(scope=asset+"_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY",
                history_window_ms={"startTime":NOW-86400000, "endTime":NOW},
                endpoints={
                    "list": page(dict(identity, canRedeem=True)),
                    "position": page(dict(identity, totalAmount="11.15", canRedeem=True, collateralAmount="0",
                                          cumulativeRealTimeRewards=".15", cumulativeTotalRewards=".18",
                                          cumulativeBonusRewards=".03")),
                    "history/subscriptionRecord": page(dict(identity, time=NOW-60000, purchaseId=1, amount="12",
                                                        sourceAccount="SPOT", status="SUCCESS")),
                    "history/redemptionRecord": page(dict(identity, time=NOW-30000, redeemId=1, amount="1",
                                                        destAccount="SPOT", status="PAID")),
                    "history/rewardsRecord": page(dict(identity,time=NOW-20000,rewards=".15",type="REALTIME"),
                                                    dict(identity,time=NOW-20000,rewards=".03",type="BONUS"))})


@pytest.mark.parametrize("asset", ["BTC", "USDT", "USDC", "XY7"])
def test_authority_is_the_native_position_and_product_not_the_ld_quantity_or_naming_suffix(asset):
    obs = product(asset)
    events, _ = _bridge(obs, asset, NOW-70000, NOW)
    assert _legs(events, 0, NOW) == dict(subscribed=12, redeemed=1,
                                       rewards_paid=Decimal(".15"), bonus_paid=Decimal(".03"))
    assert _legs(events,0,NOW-60000)["subscribed"] == 0


@pytest.mark.parametrize("route,changes", [
    ("list", {"productId": "conflicting-code"}),
    ("position", {"asset":"OTHER"}),
    ("position", {"canRedeem": False}),
    ("position", {"collateralAmount":".01"}),
    ("position", {"totalAmount":"11.18"}),
    ("history/redemptionRecord", {"destAccount":"FUNDING"}),
    ("history/subscriptionRecord", {"sourceAccount":"FUTURES"}),
    ("history/rewardsRecord", {"type":"UNKNOWN"}),
    ("history/rewardsRecord", {"time": NOW+1}),
])
def test_unsupported_product_conflicts_are_not_zeroes(route, changes):
    obs = product("XY7")
    obs["endpoints"][route]["rows"][0].update(changes)
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW)


def test_cron_product_errors_are_isolated_and_rate_limits_stop_remaining_requests(monkeypatch):
    from backend.services.broker_sync.binance import earn
    collector = Mock(side_effect=[ValueError("BINANCE_EARN_PAGE_CONFLICT"), product("XY7"),
                                  ValueError("BINANCE_RATE_LIMITED")])
    monkeypatch.setattr(earn, "collect_product", collector)
    service = BinanceSyncService(CFG, client=SimpleNamespace(retry_after=60))
    service.market_data_limited = False
    service.extra_quotes_remaining = 2
    service.metadata = {"usdt_flexible_observation": {"qualification": "OBSERVATION_ONLY"}}
    balances = {"LD"+coin: (1, 0) for coin in ("BTC","XY7","XY8","XY9")}
    balances["XY7"] = (1,0)
    service._collect_held_products(balances)
    assert collector.call_count == 3
    assert service.metadata["btc_flexible_observation"]["qualification"] == "UNKNOWN"
    assert service.metadata["xy7_flexible_observation"] == product("XY7")
    for asset in ("xy8","xy9"):
        assert service.metadata[asset+"_flexible_observation"]["rate_limited"] is True


def test_an_account_subscription_for_another_product_is_not_the_underlying_or_zero_funding():
    obs = product("XY7")
    page = obs["endpoints"]["history/subscriptionRecord"]
    first = page["rows"][0]
    other = dict(first, productId="separate-native-product", purchaseId=3,
                 amount="900", time=NOW-70000)
    page["rows"].append(other)
    page["total"] += 1
    events, _ = _bridge(obs, "XY7", NOW-80000, NOW)
    values = _legs(events, 0, NOW)
    assert values["other_product_debit"] == 900 and values["subscribed"] == 12
    other.update(sourceAccount="FUNDING")
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-80000, NOW)


def test_bounded_accrual_after_last_event_is_never_an_earlier_clock():
    obs = product("XY7")
    obs["endpoints"]["position"]["rows"][0].update(totalAmount="11.16",
        cumulativeRealTimeRewards=".16", cumulativeTotalRewards=".19")
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW)
    events, _, remainder = _bridge(obs, "XY7", NOW-70000, NOW, with_residual=True)
    assert remainder == Decimal(".01") and _legs(events, 0, NOW)["rewards_paid"] == Decimal(".15")
    obs["endpoints"]["history/rewardsRecord"]["rows"][0]["rewards"] = ".17"
    with pytest.raises(ValueError):
        _bridge(obs, "XY7", NOW-70000, NOW, with_residual=True)


def test_market_permission_cannot_be_inherited_without_a_bound_position_or_for_a_different_day():
    seen = []
    def source(path, query, headers):
        seen.append(path)
        if path == "/api/v3/account":
            return 200, {}, json.dumps(inventory()).encode()
        if path == EARN_PREFIX+"position":
            return 200, {}, json.dumps(dict(total=1,rows=[dict(asset="XY7",productId="code")])).encode()
        return 200, {}, b"[]"
    client = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000, transport=source)
    client.offset_ms = 0
    client.get("/api/v3/account")
    end = (NOW+28800000)//86400000*86400000-28800000-1
    quote = dict(symbol="XY7USDT", interval="1m", limit=1, startTime=end-59999,endTime=end)
    with pytest.raises(ValueError):
        client.get("/api/v3/klines",quote)
    _page(client, "position", {}, asset="XY7")
    assert client.get("/api/v3/klines",quote)==[]
    for change in (dict(interval="1M"), dict(limit=2),dict(startTime=end-120000),
                   dict(symbol="USDCUSDT"),dict(startTime=end-59998,endTime=end+1)):
        with pytest.raises(ValueError):
            client.get("/api/v3/klines",{**quote, **change})
    assert len(seen)==3


def test_existing_wallet_archive_resumes_for_held_and_verified_flexible_product():
    from backend.services.broker_sync.binance.sync_service import _wallet_archive_eligible
    meta = dict(source="binance_spot_account",complete=False,
                history_query=dict(terminal_page=True,pages_scanned=1,status="completed_empty"),
                unvalued_assets=[dict(asset="LDXY7",reason_code="EARN_RECEIPT_REFERENCE_ONLY")])
    assert not _wallet_archive_eligible(meta)
    meta["xy7_flexible_observation"] = product("XY7")
    assert _wallet_archive_eligible(meta)
    meta["xy7_flexible_observation"]["endpoints"]["list"]["rows"][0]["productId"]="drift"
    assert not _wallet_archive_eligible(meta)


def test_native_credit_get_needs_same_session_holding_signed_and_separate_successful_spot_leg():
    from backend.services.broker_sync.binance.client import HELD_CREDIT_PATH
    from backend.services.broker_sync.binance.earn import collect_product
    import urllib.parse

    config = inventory()
    observation = product("XY7")
    row = observation["endpoints"]["history/subscriptionRecord"]["rows"][0]
    row.update(productId="separate", time=NOW-80000)
    requests = []
    def provider(path, query, headers):
        requests.append(path)
        if path == "/api/v3/account":
            result = config
        elif path == HELD_CREDIT_PATH:
            values = urllib.parse.parse_qs(query)
            assert values["asset"] == ["XY7"] and values["startTime"] == [str(NOW-80000)]
            assert values["limit"] == ["500"] and "signature" in values
            result = {"total":0, "rows":[]}
        else:
            page = observation["endpoints"][path[len(EARN_PREFIX):]]
            result = dict(total=len(page["rows"]), rows=page["rows"])
        return 200,{},json.dumps(result).encode()
    api = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000, transport=provider)
    api.offset_ms = 0
    args = dict(asset="XY7", startTime=NOW-80000, endTime=NOW, limit=500)
    for stage in (0,1,2):
        if stage == 1:
            api.get("/api/v3/account")
        if stage == 2:
            _page(api, "position", {}, asset="XY7")
        with pytest.raises(ValueError):
            api.get(HELD_CREDIT_PATH,args)
    witness = dict(scope="USDT_FLEXIBLE_ONLY", qualification="OBSERVATION_ONLY")
    packet = collect_product(api, witness, "XY7")
    assert packet["spot_credits"]["status"] == "TERMINAL"
    assert requests.count(HELD_CREDIT_PATH) == 1
    with pytest.raises(ValueError):
        api.get(HELD_CREDIT_PATH,args)
    for bad in (dict(asset="USDC"),dict(endTime=NOW+1),dict(startTime=NOW-80001),
                dict(current=1),dict(limit=1)):
        with pytest.raises(ValueError):
            api.get(HELD_CREDIT_PATH,{**args,**bad})
    assert requests.count(HELD_CREDIT_PATH) == 1


def held_activity():
    from backend.services.broker_sync.binance.earn import credit_observation
    from backend.services.broker_sync.binance.flexible_evidence import _utc
    observed = product("XY7")
    observed["endpoints"]["history/subscriptionRecord"]["rows"][0]["type"] = "AUTO"
    cutoff = NOW-80000
    leg = dict(time=_utc(cutoff), quantity="1000", principal="UNKNOWN")
    sample = dict(divTime=NOW-61000, enInfo="Savings Trial Fund", amount="12", asset="XY7",
                  tranId=1, id=13, direction=1)
    observed["spot_credits"] = credit_observation(dict(total=1,rows=[sample]),
        dict(asset="XY7",startTime=cutoff,endTime=NOW))
    observed["spot_credits"]["observed_at"] = _utc(NOW+1000)
    result = dict(evidence_refs=[], limits=[], activity={"XY7":{}}, other_product_legs={"XY7":[leg]})
    return observed, result, sample


def test_native_inbound_credit_is_exposed_once_with_its_true_clock_and_auto_is_internal():
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, row = held_activity()
    _spot_credits(result,packet,"XY7",NOW-70000,NOW)
    activity = result["activity"]["XY7"]
    assert activity["spot_dividends_paid"] == "12" and len(activity["spot_dividend_legs"]) == 1
    item, = activity["spot_dividend_legs"]
    assert not item["principal"] and not item["additional_inventory"] and item["time"] < item["auto_subscribed_at"]


@pytest.mark.parametrize("change", [dict(direction=0),dict(enInfo="Other"),dict(divTime=NOW+1),
                                    dict(asset="ABC"),dict(amount="13"),dict(tranId="")])
def test_native_credits_refuse_wrong_scope_or_unpaired_event_even_with_a_valid_page_digest(change):
    from backend.services.broker_sync.binance.earn import credit_observation
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, row = held_activity()
    raw = dict(total=1,rows=[dict(row,**change)])
    from backend.services.broker_sync.binance.flexible_evidence import _utc
    with pytest.raises(ValueError):
        packet["spot_credits"] = credit_observation(raw,dict(asset="XY7",startTime=NOW-80000,endTime=NOW))
        packet["spot_credits"]["observed_at"] = _utc(NOW+1000)
        _spot_credits(result,packet,"XY7",NOW-70000,NOW)
    assert not result["activity"]["XY7"]


def test_empty_day_needs_signed_owner_contiguous_end_and_terminal_certificate(tmp_path):
    from datetime import date, timedelta
    from hashlib import sha256
    from base64 import b64encode
    from backend.services.broker_sync.binance.flexible_evidence import _closed_left_window, _ms
    import copy
    first = date(2027, 1, 9)
    stamp = _ms(first+timedelta(days=1))
    stamp_iso = datetime.fromtimestamp(stamp/1000, timezone.utc).isoformat()
    endpoints, raw = {}, []

    def proof(path, value):
        body = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        digest = sha256(body).hexdigest()
        raw.append(dict(path=path,status=200,body_b64=b64encode(body).decode(),
                        sha256=digest,observed_at=stamp_iso))
        return digest

    proof("/api/v3/time", {"serverTime":stamp+2000})
    for route in ("history/rewardsRecord", "history/subscriptionRecord", "history/redemptionRecord"):
        fingerprint = proof(EARN_PREFIX+route,{"rows":[],"total":0})
        endpoints[route] = dict(status="OBSERVED_EMPTY",total=0,rows=[],page_sha256=[fingerprint])
    book = SimpleNamespace(owner_digest="a"*64,portfolio_id=42,account_ref="opaque")
    anchor = {"history_window_ms":{"startTime":stamp}}
    data = dict(scope="BOUND_MISSING_TERMINAL_DAY_ONLY", same_owner=True, asset="XX",
                owner=book.owner_digest, source_sha256="b"*64, receipts=raw, endpoints=endpoints,
                history_window_ms={"startTime":stamp-86400000,"endTime":stamp-1})
    path = tmp_path/("binance-flexible-coverage-"+book.owner_digest+"-XX-"+first.isoformat()+".json")

    def store(value):
        payload = json.dumps(value).encode()
        packet = dict(scope="OWNER_BOUND_EARN_WINDOW_EXTENSION_V1",asset="XX",owner=book.owner_digest,
                      account_ref=book.account_ref,portfolio_id=book.portfolio_id,
                      linked=dict(envelope_b64=b64encode(payload).decode(),sha256=sha256(payload).hexdigest()))
        body = json.dumps(packet)
        path.write_text(json.dumps(dict(payload=body,sha256=sha256(body.encode()).hexdigest())))
        path.chmod(0o600)

    def read(digest="b"*64):
        return _closed_left_window(tmp_path,book,"XX",first,anchor,digest)

    assert read() is None
    store(data)
    assert read()
    with pytest.raises(ValueError):
        read("c"*64)
    for broken in ("clock","terminal","bytes","owner"):
        update = copy.deepcopy(data)
        if broken == "clock":
            update["history_window_ms"]["endTime"] -= 1
        if broken == "terminal":
            update["endpoints"]["history/rewardsRecord"]["total"] = 1
        if broken == "bytes":
            update["receipts"][2]["sha256"] = "0"*64
        if broken == "owner":
            update["owner"] = "someone-else"
        store(update)
        with pytest.raises(ValueError):
            read()


def test_linked_payout_read_is_not_a_recurring_blanket_authority():
    from backend.services.broker_sync.binance.client import HELD_CREDIT_PATH

    current = [NOW]
    anchor = inventory()
    data = product("XY7")
    row = data["endpoints"]["history/subscriptionRecord"]["rows"][0]
    row.update(productId="other",time=NOW-10)
    def signed(path, query, headers):
        if path == "/api/v3/account":
            return 200,{},json.dumps(anchor).encode()
        assert path != HELD_CREDIT_PATH
        rows = data["endpoints"][path[len(EARN_PREFIX):]]["rows"]
        return 200,{},json.dumps(dict(total=len(rows),rows=rows)).encode()
    reader = BinanceReadonlyClient(CFG,clock=lambda:current[0]/1000,transport=signed)
    reader.offset_ms = 0
    def fetch(route):
        _page(reader,route,{"startTime":current[0]-30*86400000+1,
              "endTime":current[0]} if route.startswith("history/") else {},asset="XY7")
    reader.get("/api/v3/account")
    fetch("position")
    fetch("history/subscriptionRecord")
    assert not reader._linked_payouts
    fetch("list")
    fetch("position")
    fetch("history/subscriptionRecord")
    assert reader._linked_payouts
    current[0] += 7*86400000
    fetch("history/subscriptionRecord")
    assert not reader._linked_payouts


def flexible_delivery(packet, rows):
    from backend.services.broker_sync.binance.earn import credit_observation
    from backend.services.broker_sync.binance.flexible_evidence import _utc
    packet["spot_credits"] = credit_observation(
        dict(total=len(rows), rows=rows), dict(asset="XY7", startTime=NOW-80000, endTime=NOW))
    packet["spot_credits"]["observed_at"] = _utc(NOW+1000)


def test_signed_bonus_delivery_is_proof_not_an_extra_increase_or_an_internal_subscription_reward():
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, row = held_activity()
    bonus = packet["endpoints"]["history/rewardsRecord"]["rows"][1]
    incoming = dict(row, enInfo="Flexible", amount=bonus["rewards"], tranId=3, divTime=NOW-15000)
    subscribed = packet["endpoints"]["history/subscriptionRecord"]["rows"]
    subscribed.append(dict(subscribed[0], purchaseId=5, time=NOW-11000, amount=bonus["rewards"]))
    flexible_delivery(packet, [incoming, row])
    result["activity"]["XY7"]["bonus_paid"] = bonus["rewards"]
    _spot_credits(result, packet, "XY7", NOW-70000, NOW)
    activity = result["activity"]["XY7"]
    assert activity["spot_dividends_paid"] == "12" and len(activity["spot_dividend_legs"]) == 1
    proof, = activity["spot_bonus_corroboration"]
    assert proof["bonus_at"] < proof["time"] < proof["auto_subscribed_at"]
    assert Decimal(proof["quantity"]) == Decimal(activity["bonus_paid"]) and not proof["additional_inventory"]
    assert "SPOT_FLEXIBLE_CREDIT_ALREADY_IN_BONUS" in result["limits"]
    assert result["evidence_refs"] == [packet["spot_credits"]["page_sha256"]]


@pytest.mark.parametrize("change", [
    {"type": "REALTIME"}, {"time": NOW-1000}, {"asset": "ETH"},
    {"productId": "different"}, {"rewards": "12.01"}, {"duplicate": True},
    {"replayed": True}, {"unproven_auto": True}, {"duplicate_auto": True},
])
def test_flexible_source_label_cannot_override_missing_or_conflicting_proofs(change):
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, row = held_activity()
    pages = packet["endpoints"]
    reward = pages["history/rewardsRecord"]["rows"][1]
    reward.update(time=NOW-69000, rewards="12")
    reward.update({k: v for k, v in change.items() if k in reward})
    if change.get("duplicate"):
        pages["history/rewardsRecord"]["rows"].append(dict(reward, time=NOW-68000))
    subscribed = pages["history/subscriptionRecord"]["rows"]
    if change.get("unproven_auto"):
        subscribed[0]["type"] = "MANUAL"
    if change.get("duplicate_auto"):
        subscribed.append(dict(subscribed[0], purchaseId=2, time=NOW-58000))
    incoming = dict(row, enInfo="Flexible")
    flexible_delivery(packet, [incoming, dict(incoming, tranId=8, divTime=NOW-62000)]
                      if change.get("replayed") else [incoming])
    with pytest.raises(ValueError):
        _spot_credits(result, packet, "XY7", NOW-70000, NOW)
    assert not result["activity"]["XY7"]


@pytest.mark.parametrize("change", [dict(), dict(type="MANUAL"), dict(sourceAccount="FUNDING"),
                                    dict(status="FAILED"), dict(productId="other"), dict(time=NOW-86400000),
                                    dict(asset="ETH"), dict(amount=0)])
def test_renewal_needs_fresh_auto_into_current_verified_product_and_recent_separate_scope(change):
    from backend.services.broker_sync.binance.client import HELD_CREDIT_PATH

    packet = product("XY7")
    current, = packet["endpoints"]["history/subscriptionRecord"]["rows"]
    current.update(type="AUTO")
    past = dict(current, purchaseId=22, productId="different", time=NOW-8*86400000)
    calls = []

    def signed(route, query, headers):
        calls.append(route)
        if route == "/api/v3/account":
            raw = inventory()
        elif route == HELD_CREDIT_PATH:
            raw = dict(total=0, rows=[])
        else:
            sample = packet["endpoints"][route[len(EARN_PREFIX):]]
            raw = dict(total=sample["total"], rows=sample["rows"])
        return 200, {}, json.dumps(raw).encode()

    api = BinanceReadonlyClient(CFG, clock=lambda: NOW/1000, transport=signed)
    api.offset_ms = 0
    api.get("/api/v3/account")
    _page(api, "list", {}, asset="XY7")
    _page(api, "position", {}, asset="XY7")
    params = dict(asset="XY7", startTime=NOW-30*86400000+1, endTime=NOW, current=1, size=100)
    scope = dict(asset="XY7", startTime=NOW-7*86400000+1, endTime=NOW, limit=500)
    api._bind_held_payout(params, dict(total=1, rows=[current]))
    assert not api._linked_payouts
    api._bind_held_payout(params, dict(total=2, rows=[past, dict(current, **change)]))
    if not change:
        assert api.get(HELD_CREDIT_PATH, scope) == dict(total=0, rows=[])
    with pytest.raises(ValueError):
        api.get(HELD_CREDIT_PATH, scope)
    assert calls.count(HELD_CREDIT_PATH) == int(not change)


def _mixed_credit_page():
    packet, result, trial = held_activity()
    pages = packet["endpoints"]
    reward = pages["history/rewardsRecord"]["rows"][1]
    native = dict(trial, enInfo="Flexible", tranId=2, divTime=NOW-11000, amount=reward["rewards"])
    rows = pages["history/subscriptionRecord"]["rows"]
    rows[0].update(time=NOW-7000, amount="12.03")
    flexible_delivery(packet, [native, trial])
    return packet, result, trial, native


def test_one_auto_can_sweep_two_distinct_distributions_without_doubling_the_flexible_bonus():
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, trial, native = _mixed_credit_page()
    _spot_credits(result, packet, "XY7", NOW-70000, NOW)
    observations = result["activity"]["XY7"]
    distribution, = observations["spot_dividend_legs"]
    bonus, = observations["spot_bonus_corroboration"]
    assert distribution["auto_subscribed_at"] == bonus["auto_subscribed_at"]
    assert distribution["reference"] != bonus["reference"]
    assert observations["spot_dividends_paid"] == trial["amount"]
    assert Decimal(bonus["quantity"]) == Decimal(native["amount"]) and not bonus["additional_inventory"]


def test_shared_sweep_across_cutoffs_proves_only_the_in_window_distribution():
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, trial, native = _mixed_credit_page()
    _spot_credits(result, packet, "XY7", NOW-70000, native["divTime"])
    assert result["activity"]["XY7"]["spot_dividends_paid"] == trial["amount"]
    assert "spot_bonus_corroboration" not in result["activity"]["XY7"]
    packet, other, *_ = _mixed_credit_page()
    _spot_credits(other, packet, "XY7", native["divTime"], NOW)
    assert "spot_dividends_paid" not in other["activity"]["XY7"]
    assert len(other["activity"]["XY7"]["spot_bonus_corroboration"]) == 1


@pytest.mark.parametrize("change", ["amount", "clock", "duplicate", "product", "wallet", "status", "unknown"])
def test_auto_batch_cannot_close_on_conflicting_legs_or_a_profitable_residual(change):
    from backend.services.broker_sync.binance.flexible_evidence import _spot_credits
    packet, result, trial, native = _mixed_credit_page()
    rows = packet["endpoints"]["history/subscriptionRecord"]["rows"]
    if change == "unknown":
        flexible_delivery(packet, [native, dict(trial, enInfo="unproven")])
    elif change == "duplicate":
        rows.append(dict(rows[0], purchaseId=7, time=NOW-3000))
    else:
        fields = {"amount": dict(amount="12.03000001"), "clock": dict(time=native["divTime"]),
                  "product": dict(productId="unknown"), "wallet": dict(sourceAccount="FUNDING"),
                  "status": dict(status="FAILED")}
        rows[0].update(**fields[change])
    with pytest.raises(ValueError):
        _spot_credits(result, packet, "XY7", NOW-70000, NOW)
    assert not result["activity"]["XY7"]
