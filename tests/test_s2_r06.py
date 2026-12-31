"""Original scheduler observer, local journal and private renderer only."""
import json
from types import SimpleNamespace

import pytest

from tests.test_s2_entry_recovery import factory, NOW, OWNER, plan
from backend.services.action.s2_execution import claim, ledger
from backend.services.action.s2_heartbeat import Heartbeat
from backend.services.action.s2_observation import HOUR
from backend.services.action import s2_telegram as tg
from backend.services.action.s2_astar import POOL
from backend.services.action.brokers.binance_s2_execution import ALGO, S2NativeExecution
from backend.services.action.s2_entry_recovery import NativeReadError


@pytest.mark.parametrize("reason,category", [
    (FileNotFoundError(), "NO_RECEIPT"), (ValueError("S2_OBSERVER_NOT_WARM"), "STREAM_AT_READ"),
    (ValueError("S2_SIGNAL_COVERAGE_UNKNOWN"), "RECEIPT"), (ValueError("private"), "UNVERIFIED"),
])
def test_same_window_never_replays_or_invents_an_empty_scan(tmp_path, factory, reason, category):
    window = NOW//HOUR*HOUR
    at = window+181000
    calls = []
    def observe(t, checked):
        calls.append((t, checked))
        if len(calls)==1:
            raise reason
        return []
    def run():
        monitor = Heartbeat(factory, OWNER, lambda:at, root=tmp_path, market=lambda _:None, scan=observe)
        monitor.completed("NO_QUALIFIED_ENTRY")
        return json.loads((tmp_path/"s2-health.json").read_bytes())
    state = run()
    assert state["scan_failure"]["reason"] == category
    assert state["last_scan_completed_at"] is None and "private" not in str(state)
    at += 10000
    recovered = run()
    assert recovered["scan_failure"] is None and recovered["last_scan_window"] == window
    assert recovered["scan"] == "NO_SETUP"
    run()
    at = window+240000
    run()
    assert calls == [(window,window+181000),(window,window+191000)]


def test_protection_wins_over_short_open_and_redacts():
    asset = sorted(POOL)[0]
    codes = {"PROTECTION_UNKNOWN", "ENTRY_UNRESOLVED", "SHORT_OPEN_"+asset}
    view = tg.context({"incidents":dict.fromkeys(codes, {}), "pending_stops":[asset,"private"]})
    text = tg.summarize({key:[dict(stage="OPEN",at=NOW,view=view)] for key in codes},NOW,False)
    assert asset in text and "止损" in text and "未确认" in text and "立即" in text
    assert "private" not in text and "未下单" not in text and "不会重发" in text


@pytest.mark.parametrize("error,category", [(-1021,"CLOCK"), (-1111,"PRECISION"), (-99999,"UNKNOWN")])
def test_unknown_protection_is_not_retryable(error,category,caplog):
    calls = []
    def fake(*args):
        calls.append(args[1])
        return 400,{},json.dumps({"code":error,"msg":"secret-error"})
    native=S2NativeExecution(SimpleNamespace(https_connect_port=443,api_key="demo",api_secret="demo"),lambda:NOW,transport=fake)
    with pytest.raises(NativeReadError):
        native._request("POST",ALGO,{},authorize=lambda:True)
    assert calls == ["POST"] and "secret-error" not in caplog.text
    assert "PROTECTION_SUBMISSION_"+category in caplog.text
    with pytest.raises(ValueError):
        native._request("POST",ALGO,{},authorize=lambda:False)
    assert calls == ["POST"] and "LOCAL_VETO" in caplog.text

def test_filled_short_and_unknown_stop_survive_restart_without_replay(factory, tmp_path):
    intent = plan()
    asset = intent["asset"]
    leg = intent | {"remaining_short": intent["quantity"], "sequence":1}
    row = claim(factory, OWNER, leg, "STOP", now=NOW, recheck=lambda: True)
    for when in [NOW+10000, NOW+20000]:
        monitor = Heartbeat(factory, OWNER, lambda:when, root=tmp_path,
                            market=lambda _:None, scan=lambda *_:[])
        monitor.confirmed_position(asset)
        monitor.completed("QUERY_ONLY_ALERT")
        data = json.loads((tmp_path/"s2-health.json").read_bytes())
        assert data["pending_stops"] == [asset]
        assert {"PROTECTION_UNKNOWN","SHORT_OPEN_"+asset} <= set(data["active_faults"])
        assert data["admission"] == "阻断"
        assert claim(factory,OWNER,leg,"STOP",now=when,recheck=lambda:True) is None
        with factory() as session:
            assert list(ledger(session, OWNER).values()) == [row]
