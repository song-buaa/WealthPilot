"""No venue, dispatch or timers. One 21-asset feed, two independent failure domains."""
import json
from types import SimpleNamespace

import pytest

from backend.services.action import s2_observation as obs
from backend.services.action.s2_manual_host import _with_entry_feed
from scripts.s2_market_guard import Continuity
from tests.test_s2_entry_recovery import factory, OWNER

NOW = 500_000 * obs.HOUR + 123_000


@pytest.fixture
def tape(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(obs, "FOLDER", tmp_path)
    channel = tmp_path / "live-market.json"
    feed = SimpleNamespace(normalize_depth=lambda r: (r["asset"], r),
                           normalize_trade=lambda r: (r["asset"], r["seq"], r),
                           normalize_mark=lambda r: (r["asset"], r))
    trace = Continuity(obs.SCOPE, feed)

    def dump(receipt):
        channel.write_text(json.dumps(receipt))
        channel.chmod(0o600)

    def step(ms, skip=None):
        at = NOW+ms
        for asset in sorted(obs.SCOPE):
            for kind, route in (("aggTrade", "market"),("markPriceUpdate", "market"),("depthUpdate", "public")):
                if skip == (asset, kind) or (asset,kind) in (skip or ()):
                    continue
                seq = trace.trades.get(asset, (0, 0))[0]+1
                prev = trace.books.get(asset, 0)
                trace.accept(route, dict(asset=asset,e=kind,E=at,at=at,time=at,seq=seq,first=seq,last=seq,
                                         version=prev+1,previous=prev,bids=[1],asks=[2]), at, at)
        result = trace.report(at)
        dump(result)
        return result

    for ms in range(0, 60_001, 5000):
        step(ms)
    assert obs.check_stream(NOW+60000) == {}
    return step, dump, trace


@pytest.mark.parametrize("kind,cause", [("depthUpdate","DEPTH_IDLE"), ("markPriceUpdate","MARK_IDLE")])
def test_silent_asset_never_blocks_other_candidates_and_warms_from_scratch(tape, monkeypatch, kind, cause):
    step, _, trace = tape
    step(65_000, ("KAS", kind))
    assert obs.check_stream(NOW+65_000) == {}
    step(65_001, [("KAS", kind),("KAS","aggTrade")])
    assert obs.check_stream(NOW+65_001) == {"KAS":cause}
    assert "KAS" not in trace.since
    seen = []
    plans = [SimpleNamespace(asset=x) for x in ("KAS","ETH","XLM")]
    monkeypatch.setattr(obs, "read_frozen_input",
                        lambda *args, require_full: seen.append(require_full) or plans)
    monkeypatch.setattr(obs, "milliseconds",lambda: NOW+65_001)
    assert obs.read_current_hour(NOW//obs.HOUR*obs.HOUR,NOW+65_001)==plans[1:]
    assert seen == [True]
    assert obs._hour_evidence(NOW//obs.HOUR*obs.HOUR,NOW+65_001,None)[0] == plans
    plans[:] = plans[:1]
    with pytest.raises(ValueError,match="NOT_WARM"):
        obs.read_current_hour(NOW//obs.HOUR*obs.HOUR,NOW+65_001)
    step(66_000, ("KAS","aggTrade"))
    assert "KAS" not in trace.since
    for t in range(67_000,127_000,5000):
        step(t)
    assert obs.check_stream(NOW+122_000)=={"KAS":"WARMING"}
    step(126_999)
    assert obs.check_stream(NOW+126_999)=={"KAS":"WARMING"}
    step(127_000)
    assert obs.check_stream(NOW+127_000)=={}
    assert set(trace.since.values()) == {NOW, NOW+67000}


def test_reference_loss_rejects_every_opening(tape):
    step,_,_=tape
    step(64_000, ("BTC","depthUpdate"))
    step(65_002, ("BTC","depthUpdate"))
    with pytest.raises(ValueError):
        obs.check_stream(NOW+65_002)


def test_bad_proof_and_arrival_after_scan_cannot_authorize(tape):
    step, dump, trace = tape
    valid=step(61_000)
    for mutation in [dict(assets=[]),dict(hard_fault=True),dict(version=3),dict(storage_ok=False),
                     dict(live_route=["market"]),dict(per_asset={}),dict(armed=False),
                     dict(per_asset=valid["per_asset"] | {"KAS":None})]:
        dump(valid|mutation)
        with pytest.raises(ValueError):
            obs.check_stream(NOW+61_000)
    dump(valid)
    with pytest.raises(ValueError):
        obs.check_stream(NOW+66_001)
    # A resumption between reports still breaks that symbol's warm interval.
    trace.accept("public",dict(e="depthUpdate",E=NOW+66_002,at=NOW+66_002,asset="KAS",
        bids=[1],asks=[2],version=15,previous=14), NOW+66_002,NOW+66_002)
    assert "KAS" not in trace.since
    with pytest.raises(ValueError,match="gap"):
        trace.accept("public",dict(e="depthUpdate",E=NOW+66_003,at=NOW+66_003,asset="KAS",
            bids=[1],asks=[2],version=17,previous=16),NOW+66_003,NOW+66_003)


def test_last_moment_veto_never_disables_stop_take_cancel_exit(tape,monkeypatch):
    step,_,_=tape
    check=_with_entry_feed(lambda *_: True, obs)
    monkeypatch.setattr(obs,"milliseconds",lambda:NOW+60_000)
    assert check([],{"asset":"KAS"},"ENTRY",NOW+60_000)
    step(64_000,("KAS","depthUpdate"))
    step(65_100,("KAS","depthUpdate"))
    monkeypatch.setattr(obs,"milliseconds",lambda:NOW+65_100)
    assert not check([],{"asset":"KAS"},"ENTRY",NOW+65_100)
    assert check([],{"asset":"XLM"},"ENTRY",NOW+65_100)
    assert not _with_entry_feed(lambda *_:False,obs)([],{"asset":"XLM"},"ENTRY",NOW+65_100)
    step(69_000,("BTC","depthUpdate"))
    step(71_001,("BTC","depthUpdate"))
    monkeypatch.setattr(obs,"milliseconds",lambda:NOW+71_001)
    assert not check([],{"asset":"XLM"},"ENTRY",NOW+71_001)
    for action in ("STOP","TAKE","CANCEL_ENTRY","CANCEL_PROTECTION","EXIT"):
        assert check([],{"asset":"KAS"},action,NOW+71_001)
        assert not _with_entry_feed(lambda *_:False,obs)([],{"asset":"KAS"},action,NOW+71_001)


def test_never_upgrade_stale_single_asset_or_legacy_receipt(tape):
    step, dump, _ = tape
    qualified = step(63_000, ("KAS", "depthUpdate"))
    assert obs.check_stream(NOW+65_001) == {"KAS":"STALE"}
    for change in (dict(depth=True),dict(mark=None),dict(since=NOW+63_001),dict(cause="other")):
        dump(qualified|dict(per_asset=qualified["per_asset"]|{"KAS":qualified["per_asset"]["KAS"]|change}))
        with pytest.raises(ValueError):
            obs.check_stream(NOW+63_000)
    # A generation-one producer remains all-or-nothing during a serial release.
    old={k:v for k,v in qualified.items() if k!="per_asset"}
    old.update(version=1,depth=21,mark=21,trade=21,healthy_since=NOW,rewarm=[])
    dump(old)
    obs.check_stream(NOW+63_000)
    dump(old|dict(depth=20,rewarm=["KAS"]))
    with pytest.raises(ValueError):
        obs.check_stream(NOW+63_000)


def test_all_symbols_lost_resets_both_routes(tape):
    _,_,trace=tape
    with pytest.raises(ValueError,match="route lost"):
        trace.report(NOW+65_001)
    assert not trace.since


def test_operator_can_distinguish_blocked_signal_from_an_empty_scan(tape, monkeypatch, tmp_path, factory):
    from backend.services.action.s2_heartbeat import Heartbeat

    step, _, _ = tape
    step(65_000, ("KAS","depthUpdate"))
    step(65_100, ("KAS","depthUpdate"))
    at = NOW + 65_100
    monkeypatch.setattr(obs, "milliseconds", lambda: at)
    monkeypatch.setattr(obs, "read_frozen_input", lambda *a, **kw:[SimpleNamespace(asset="KAS")])
    Heartbeat(factory,OWNER,lambda:at,root=tmp_path).completed("S2_SOURCE_OR_LEDGER_UNAVAILABLE")
    pulse=json.loads((tmp_path/"s2-health.json").read_bytes())
    assert pulse["last_scan_excluded"] == ["KAS"]
    assert pulse["market_exclusions"] == {"KAS":"DEPTH_IDLE"}
    assert pulse["scan"]=="CANDIDATE" and pulse["candidates"]==1
    assert "STREAM_UNQUALIFIED" not in pulse["active_faults"]


def test_global_clock_loss_and_no_eligible_altcoin_fail_closed(tape):
    step,dump,_=tape
    valid=step(61_000)
    block={k:row|dict(since=None) for k,row in valid["per_asset"].items() if k!="BTC"}
    dump(valid | dict(per_asset=valid["per_asset"]|block))
    with pytest.raises(ValueError):
        obs.check_stream(NOW+61_000)
    dump(valid)
    with pytest.raises(ValueError):
        obs.check_stream(NOW+61_000,read_clock=lambda:NOW+60_999)
