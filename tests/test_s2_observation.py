"""Closed host with a private upstream fixture. No venue calls."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.services.action import s2_observation as obs
from backend.services.action import s2_signal_input as frozen
from backend.services.action.s2_astar import HOUR

D = HOUR * 500000


def save(path, obj):
    path.write_text(json.dumps(obj))
    path.chmod(0o600)


@pytest.fixture
def feed(tmp_path, monkeypatch):
    folder, hourly = tmp_path / "s2", tmp_path / "hourly"
    for d in (hourly, folder, tmp_path / "state"):
        d.mkdir(mode=0o700)
    monkeypatch.setattr(obs, "SOURCE", tmp_path)
    monkeypatch.setattr(obs, "FOLDER", folder)
    detector = SimpleNamespace(validate=Mock())
    now = [D+65_000]

    def advance(_):
        now[0] = D+max(121_000, now[0]-D+1000)

    for asset in obs.SCOPE:
        save(hourly / f"{asset}.hours.json", [{"t": D-2*HOUR}])
        save(hourly / f"{asset}-{D}.delta.json", dict(
            observed=datetime.fromtimestamp((D+120_000)/1000, timezone.utc).isoformat(),
            rows=[], sha256="b"*64))
    save(tmp_path / "state/live-health.json", dict(
        observed=datetime.fromtimestamp((D+185_000)/1000, timezone.utc).isoformat(),
        storage_ok=True, live_route=["public","market"], hard_fault=True))
    monkeypatch.setattr(obs, "milliseconds", lambda: now[0])
    monkeypatch.setattr(frozen, "observe_live_prefix", Mock(return_value=None))

    def capture():
        return obs.capture(folder, hourly, detector, decision=D, clock=obs.milliseconds, sleep=advance)
    return capture, now, folder, hourly


def test_raw_hour_reaches_reader_but_fault_persists(feed, caplog):
    capture, now, folder, hourly = feed
    result = capture()
    assert set(result["observations"]) == obs.SCOPE
    assert frozen.observe_live_prefix.call_count == 21
    now[0] = D+185_000
    assert obs.inspect_hour() == "NO_SETUP"
    assert "STREAM_UNQUALIFIED" in caplog.text
    now[0] = D+240_000
    assert obs.inspect_hour() == "SOURCE_UNKNOWN"


@pytest.mark.parametrize("which", ["late", "missing", "prefix", "receipt", "naive", "future", "permissions", "link"])
def test_incomplete_or_ambiguous_hour_never_publishes(feed, which):
    capture, now, folder, hourly = feed
    path = hourly / f"BTC-{D}.delta.json"
    if which == "late":
        now[0] = D+120_000
    elif which == "missing":
        path.unlink()
    elif which == "prefix":
        save(hourly/"BTC.hours.json", [{"t":D-HOUR}])
    elif which == "receipt":
        path.write_bytes(b"{")
    elif which == "naive":
        save(path, {"observed":"2026-12-29T12:00:00"})
    elif which == "future":
        save(path, {"observed":datetime.fromtimestamp((D+175_000)/1000, timezone.utc).isoformat()})
    elif which == "permissions":
        path.chmod(0o644)
    elif which == "link":
        path.rename(hourly/"old")
        path.symlink_to(hourly/"old")
    with pytest.raises(ValueError):
        capture()
    assert list(folder.iterdir()) == []
    now[0] = D+182_000
    assert obs.inspect_hour() == "SOURCE_UNKNOWN"


def test_partial_is_not_zero_candidates(feed):
    capture, now, folder, hourly = feed
    result = capture()
    result["observations"].pop("BTC")
    save(folder / f"{D}.json", result | {"content_sha256":frozen.fingerprint(result)})
    now[0] = D+183_000
    assert obs.inspect_hour() == "SOURCE_UNKNOWN"


def test_bind_only_readers_and_clean_worker(feed, monkeypatch):
    _, now, folder, hourly = feed
    launched = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(obs.subprocess, "run", launched)
    scheduler = Mock()
    obs.register_observation(scheduler)
    assert [c.args[0] for c in scheduler.add_job.call_args_list]==[obs.produce,obs.inspect_hour]
    assert [c.kwargs["minute"] for c in scheduler.add_job.call_args_list]==[1,3]
    obs.produce()
    assert set(launched.call_args.kwargs["env"])=={"PATH","LANG"}
    assert launched.call_args.args[0][1:4]==["-I","-B","-c"]
    now[0]=D+121000
    obs.produce()
    launched.assert_called_once()


def test_private_worker_refuses_changed_detector(feed, monkeypatch):
    import sys
    from types import SimpleNamespace
    _, _, folder, source = feed
    monkeypatch.setitem(sys.modules, "talib", SimpleNamespace(__version__="0.7.0"))
    save(source.parent / "strategy.py", "raise AssertionError()")
    with pytest.raises(ValueError, match="METHOD_CHANGED"):
        obs.load_detector()


def test_failure_and_timeout_are_redacted(feed, monkeypatch, caplog):
    _, _, folder, source = feed
    monkeypatch.setattr(obs.subprocess, "run", Mock(side_effect=obs.subprocess.TimeoutExpired("sensitive_path",1)))
    obs.produce()
    assert "PUBLICATION_UNKNOWN" in caplog.text and "sensitive_path" not in caplog.text


def warm(now):
    return dict(observed=datetime.fromtimestamp(now/1000, timezone.utc).isoformat(),
                live_route=["market", "public"], hard_fault=False, storage_ok=True,
                armed=True, trade=21, mark=21, depth=21, rewarm=[], healthy_since=now-60000,
                failures={"funding": 8})


@pytest.mark.parametrize("change", [
    {"armed":False}, {"hard_fault": True}, {"rewarm": ["XMR"]}, {"trade": 18}, {"mark": 20}, {"depth": 19},
    {"healthy_since":D+125001}, {"healthy_since":False}, {"storage_ok":False},
    {"observed":"2026-01-01"}, {"live_route":["market"]}, {"live_route":None}, {"observed":False},
])
def test_host_never_returns_a_tradeable_blank_on_bad_stream(feed, change):
    capture, now, folder, _ = feed
    capture()
    now[0] = D+185000
    save(folder.parent/"state/live-health.json", warm(now[0]) | change)
    with pytest.raises((ValueError,TypeError)):
        obs.read_current_hour(D,now[0])


def test_actual_reader_uses_full_hour_no_replay(feed):
    capture, now, folder, _ = feed
    capture()
    now[0]=D+185000
    save(folder.parent/"state/live-health.json", warm(now[0]))
    assert obs.read_current_hour(D, now[0])==[]
    now[0]+=16000
    with pytest.raises(ValueError):
        obs.read_current_hour(D, now[0])
    with pytest.raises(ValueError):
        obs.read_current_hour(D-HOUR, now[0])


@pytest.mark.parametrize("reason",["source","stream","case","ok"])
def test_host_readers_remain_off_and_log_denial(feed, monkeypatch, caplog, reason):
    import logging
    from backend.services.action import s2_host, s2_runtime
    from backend.services.action.s2_astar import METHOD, MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
    capture, now, folder, _ = feed
    if reason!="source":
        capture()
    now[0]=D+185000
    if reason!="stream":
        save(folder.parent/"state/live-health.json", warm(now[0]))
    owner=SimpleNamespace(state=SimpleNamespace())
    authority=Mock(return_value=None)
    if reason=="ok":
        authority.return_value=dict(cap_usdt="105",enabled=True,portfolio_id=1,account="private-test-only",method=METHOD,
            policy_ref="a"*64,authorization_ref="b"*64,approved_at=D,expires_at=D+240000,
            funding_mode=MANUAL_PREFUND,source=MANUAL_PREFUND_SOURCE,operations=list(ORDER_OPERATIONS))
    monkeypatch.setattr(s2_runtime,'read_authority',authority)
    monkeypatch.setenv("BINANCE_UID","private-test-only")
    monkeypatch.setattr(s2_host,'assemble_runtime',Mock(side_effect=AssertionError("no writer")))
    observer=s2_host.bind_observation(owner,1)
    assert not hasattr(owner.state,"s2_private_runtime")
    with pytest.raises(ValueError):
        owner.state.s2_observation_readers.authority_read([1, 'other'], now[0])
    with caplog.at_level(logging.INFO):
        observer()
    assert "private-test-only" not in caplog.text
    assert "b"*64 not in caplog.text
    if reason in {"source","stream"}:
        authority.assert_not_called()
        assert 'READER_BOUND' not in caplog.text
        assert ('QUALIFIED_INPUT_UNAVAILABLE' if reason=='source' else "CONNECTION_UNQUALIFIED") in caplog.text
    else:
        authority.assert_called_once()
        assert ("CASE_READ_ONLY" if reason=="ok" else "CASE_UNQUALIFIED") in caplog.text
        assert "execution=OFF" in caplog.text and "HOST_BINDING_UNAVAILABLE" not in caplog.text
    assert not hasattr(owner.state,"s2_private_runtime")


@pytest.mark.parametrize("defect",["hole","truncated","stale","mixed","future","digest",None])
def test_paper_stopped_only_current_full_natural_receipt_qualifies(feed,monkeypatch,defect):
    """Two closed hours from the original observer. No back-dating or new client."""
    from backend.services.action.s2_runtime import archived_delta
    from backend.services.action.spot_sizing import fingerprint
    capture,now,folder,hourly=feed
    class Contract:
        digest = staticmethod(fingerprint)

        @staticmethod
        def validate(rows,n):
            assert n==len(rows)==721
            assert all(y["t"]-x["t"]==HOUR for x,y in zip(rows,rows[1:]))

        @staticmethod
        def hour_bars(minutes):
            return [{"t":v[0]} for v in minutes[::60]]

    ticks=[]
    def real_gate(detector, prior, receipt, *, asset, decision, clock):
        after=archived_delta(Contract,prior,receipt,decision=decision,now=clock())
        ticks.append((decision,after[-1]["t"]))
    monkeypatch.setattr(frozen,"observe_live_prefix",real_gate)
    for asset in obs.SCOPE:
        window=25 if asset=="BTC" and defect=="stale" else 2
        prefix=[dict(t=D-i*HOUR) for i in range(721+window,window,-1)]
        save(hourly/f"{asset}.hours.json",prefix)
        last=[[j,1,1,1,1,1,j+59999] for j in range(D-2*HOUR,D,60000)]
        if asset=="BTC":
            if defect=="hole":last[34]=last[33]
            if defect=="truncated":last=last[60:]
            if defect=="mixed":last[-1][-1]+=1
            if defect=="future":last[-1][0]=D
        save(hourly/f"{asset}-{D}.delta.json",dict(rows=last,sha256=("0"*64 if asset=="BTC" and defect=="digest" else fingerprint(last)),
             observed=datetime.fromtimestamp((D+120_000)/1000, timezone.utc).isoformat()))
    if defect:
        with pytest.raises(ValueError):capture()
        assert not list(folder.iterdir())
    else:
        result=capture()
        assert len(ticks)==21 and set(ticks)=={(D,D-HOUR)}
        assert result["decision"]==D
        assert [f.name for f in folder.glob("*.json")]==[f"{D}.json"]
        assert not (folder/f"{D-HOUR}.json").exists()
