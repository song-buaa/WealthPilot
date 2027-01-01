"""Offline S2 public witness: quiet top five vs a genuine sequence break."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.s2_market_guard import Continuity, read_frame, subscribe_depth


T = 1_800_000_000_000
SYMBOL = "KASUSDT"


def packet(at, prev, version, bids=True, asks=True):
    return dict(e="depthUpdate", E=at, T=at, s=SYMBOL, U=prev+1, pu=prev, u=version,
                b=[["1", "6"]] if bids else [], a=[["2", "7"]] if asks else [])


def push(stream, kind, event, now=None):
    route, data = read_frame("public", dict(stream="kasusdt@" + kind + "@100ms", data=event))
    stream.accept(route, data, event["T"], event["T"] if now is None else now)


def snapshot(at, prev, version):
    return dict(packet(at, prev, version),
                b=[[str(20-i), "2"] for i in range(5)],
                a=[[str(21+i), "3"] for i in range(5)])


def outer(at, prev, version):
    return dict(packet(at, prev, version), b=[["12","1"]], a=[["29","1"]])


def sample():
    feed = SimpleNamespace(normalize_depth=lambda x: (
        "KAS", dict(previous=x["pu"], version=x["u"], at=x["T"], asks=x["a"], bids=x["b"])))
    stream = Continuity({"KAS"}, feed)
    stream.trades["KAS"] = (90, 92)
    stream.trade_at["KAS"] = T
    stream.marks["KAS"] = T
    return stream


def test_public_subscription_preserves_original_topics():
    socket = Mock()
    subscribe_depth(socket, {"KAS", "BTC"})
    socket.send.assert_called_once()
    assert json.loads(socket.send.call_args.args[0]) == {
        "id": 1, "method": "SUBSCRIBE", "params": ["btcusdt@depth@100ms", "kasusdt@depth@100ms"]}
    with pytest.raises(ValueError):
        read_frame("public", {"stream": "btcusdt@depth@100ms", "data": packet(T, 5, 6)})
    with pytest.raises(ValueError):
        read_frame("public", {"stream": "kasusdt@depth20@100ms", "data": packet(T, 5, 6)})
    assert read_frame("market", {"data": {"e": "aggTrade"}}) == ("market", {"e": "aggTrade"})


def test_quiet_top_five_still_requires_current_depth_for_same_contract():
    prior = sample()
    push(prior, "depth5", snapshot(T, 9, 10))
    prior.marks["KAS"] = T+5532
    with pytest.raises(ValueError, match="route lost"):
        prior.report(T+5532)
    current = sample()
    push(current, "depth5", snapshot(T, 9, 10))
    assert current.report(T)["per_asset"]["KAS"]["since"] == T
    for i in range(1, 71):
        at = T + i*800
        current.marks["KAS"] = at
        push(current, "depth", outer(at, 9+i, 10+i))
        assert current.report(at)["per_asset"]["KAS"]["since"] == T
    # Partial snapshots link to their own predecessor, never to a delta ID.
    push(current, "depth5", snapshot(at+1, 10, 81))
    assert current.books["KAS"] == 81
    with pytest.raises(ValueError, match="book gap"):
        push(current, "depth5", snapshot(at+2, 80, 82))


@pytest.mark.parametrize("side", ["bids", "asks"])
def test_change_to_one_visible_side_cannot_certify_unchanged_snapshot(side):
    stream = sample()
    push(stream, "depth5", snapshot(T, 9, 10))
    push(stream, "depth", dict(packet(T+4600, 10, 13, **{side: False}), **({"b": [["20","4"]]} if side=="asks" else {"a": [["21","3"]]})))
    stream.marks["KAS"] = T+5001
    with pytest.raises(ValueError, match="route lost"):
        stream.report(T+5001)


def test_no_cross_session_warmth_or_unanchored_deltas():
    stream = sample()
    push(stream, "depth", packet(T, 6, 8))
    assert stream.report(T)["per_asset"]["KAS"]["since"] is None
    push(stream, "depth5", snapshot(T+1, 9, 10))
    push(stream, "depth", outer(T+2, 8, 11))
    assert stream.report(T+2)["per_asset"]["KAS"]["since"] == T+2
    fresh = sample()
    push(fresh, "depth5", snapshot(T, 9, 10))
    push(fresh, "depth", outer(T+4000, 13, 15))
    fresh.marks["KAS"] = T+5001
    with pytest.raises(ValueError, match="route lost"):
        fresh.report(T+5001)


@pytest.mark.parametrize("prev,version,dt,latency", [
    (13, 15, 3, 0), (12, 12, 3, 0), (12, 14, 0, 0), (12, 14, 3, 2001)])
def test_true_delta_break_never_extends_freshness(prev, version, dt, latency):
    stream = sample()
    push(stream, "depth5", snapshot(T, 9, 10))
    push(stream, "depth", outer(T+1, 10, 12))
    with pytest.raises(ValueError):
        push(stream, "depth", packet(T+dt, prev, version), T+dt+latency)
    assert stream.depth_times["KAS"] == T+1


def test_mark_loss_still_blocks_and_no_trade_inference():
    stream = sample()
    push(stream, "depth5", snapshot(T, 9, 10))
    push(stream, "depth", outer(T+4000, 10, 12))
    with pytest.raises(ValueError, match="route lost"):
        stream.report(T+5001)
    stream.trades.clear()
    stream.marks["KAS"] = T+5001
    push(stream, "depth5", snapshot(T+5001, 10, 13))
    receipt = stream.report(T+5001)
    assert receipt["per_asset"]["KAS"]["since"] is None and receipt["per_asset"]["KAS"]["trade"] is None


def test_six_consecutive_deep_edits_while_top_five_unchanged():
    stream = sample()
    push(stream, "depth5", snapshot(T, 9, 10))
    for i in range(6):
        edit = outer(T + (i+1)*800, 10+i, 11+i)
        edit["a"] = []
        push(stream, "depth", edit)
    stream.marks["KAS"] = T+5276
    assert stream.report(T+5276)["per_asset"]["KAS"]["depth"] == T+4800
    assert stream.books["KAS"] == 10
    stream.marks["KAS"] = T+9801
    with pytest.raises(ValueError, match="route lost"):
        stream.report(T+9801)


@pytest.mark.parametrize("side,price", [("b","16"),("b","21"),("a","25"),("a","20")])
def test_delete_or_insert_touching_five_needs_new_snapshot(side, price):
    stream = sample()
    push(stream, "depth5", snapshot(T, 9, 10))
    push(stream, "depth", dict(outer(T+700, 10, 11), **{side:[[price,"0"]]}))
    push(stream, "depth", outer(T+4800, 11, 12))
    stream.marks["KAS"] = T+5001
    with pytest.raises(ValueError, match="route lost"):
        stream.report(T+5001)
    push(stream, "depth5", snapshot(T+5002, 10, 12))
    push(stream, "depth", outer(T+6000, 12, 13))
    assert stream.depth_times["KAS"] == T+6000


def test_no_empty_witness_or_partial_anchor():
    stream = sample()
    push(stream, "depth5", packet(T, 9, 10))
    push(stream, "depth", outer(T+4000, 10, 11))
    assert stream.depth_times["KAS"] == T
    with pytest.raises(ValueError, match="empty delta"):
        push(stream, "depth", packet(T+4100, 11, 12, False, False))


def test_proof_cannot_resurrect_expired_anchor():
    stream=sample()
    push(stream,"depth5",snapshot(T,9,10))
    push(stream,"depth",outer(T+5001,10,11))
    assert "KAS" not in stream.boundaries and "KAS" not in stream.depth_times
    assert "KAS" not in stream.trade_at
    push(stream,"depth",outer(T+5100,11,12))
    assert "KAS" not in stream.depth_times
