"""Offline S2 same-cut history. No endpoint, runtime binding or wallet writes."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest

from backend.services.action.s2_native_source import _history
from backend.services.portfolio_history.spot_wallet_archive import _routes, collect_interval


def test_same_terminal_pages_parallel_only_across_routes():
    routes = list(_routes())
    first_wave = Barrier(6, timeout=3)
    lock = Lock()
    seen = []
    identity = dict(uid=7, accountType="SPOT", canTrade=True)
    bounds = dict(startTime=100, endTime=499)

    def response(path, params):
        if path == "/api/v3/account":
            return identity
        if "type" in params:
            if params["type"] == "MAIN_UMFUTURE":
                batch = range(100) if params["current"] == 1 else [100]
                return dict(total=101, rows=[{"tranId":i} for i in batch])
            return {"total":0}
        return [{}]*1000 if path.endswith("/hisrec") and params["offset"] == 0 else []

    def get(path, params):
        with lock:
            seen.append((path, params))
            seq = len(seen)
        if 2 <= seq <= 7:
            first_wave.wait()
        return response(path, params)

    client = SimpleNamespace(get=get, attempts=1, retry_after=None)
    with ThreadPoolExecutor(max_workers=11) as pool:
        pages = _history(client, "7", 100, 500, lambda: 500, pool)
    assert seen[0][0] == "/api/v3/account"
    assert list(pages) == [k for k, _, _ in routes]
    assert pages == collect_interval(SimpleNamespace(get=response), 100, 500)
    assert Counter(p for p, _ in seen[1:]) == Counter(p for _, p, _ in routes) + Counter(
        ["/sapi/v1/asset/transfer", "/sapi/v1/capital/deposit/hisrec"])
    assert all(params.items() >= bounds.items() for _, params in seen[1:])
    assert [params["current"] for _, params in seen if params.get("type") == "MAIN_UMFUTURE"] == [1, 2]
    assert [params["offset"] for p, params in seen if p.endswith("/hisrec")] == [0, 1000]


@pytest.mark.parametrize("why", ["identity", "deadline", "rate_limit", "partial", "retry", "late"])
def test_no_partial_history_or_late_page(why):
    calls = []
    now = [500]

    def get(path, params):
        calls.append(path)
        if path == "/api/v3/account":
            if why == "deadline":
                now[0] += 10_000
            return dict(uid=8 if why == "identity" else 7, accountType="SPOT", canTrade=True)
        if why == "late":
            now[0] += 10_001
        if why == "rate_limit":
            raise ValueError("BINANCE_RATE_LIMITED")
        if why == "partial" and params.get("type") == "MAIN_UMFUTURE":
            return dict(total=1, rows=[])
        return {"total":0} if "type" in params else []

    client = SimpleNamespace(get=get, attempts=2 if why == "retry" else 1, retry_after=None)
    with ThreadPoolExecutor(max_workers=11) as pool, pytest.raises(ValueError):
        _history(client, "7", 100, 500, lambda: now[0], pool)
    if why == "retry":
        assert calls == []
    elif why in {"identity", "deadline"}:
        assert calls == ["/api/v3/account"]
    elif why == "rate_limit":
        assert calls[0] == "/api/v3/account" and 1 <= len(calls) - 1 <= 6


@pytest.mark.parametrize("age", [2_001, 5_726, 9_999, 10_000, 10_001])
def test_read_only_capture_uses_one_deadline(monkeypatch, age):
    from backend.services.action import s2_native_source as src

    calls = []

    def transport(config, method, path, query, headers, *, timeout):
        assert method == "GET" and "recvWindow=9500" in query
        calls.append(timeout)
        return 200, {}, b"{}"

    monkeypatch.setattr(src, "connect_spot_transport", transport)
    config = SimpleNamespace(api_secret="synthetic", api_key="synthetic")
    stamps = iter([1_500, 1_000 + age])
    def read():
        return src._capture(config, "spot", lambda: next(stamps), 1_000, [7,"7"], "offline")
    if age > 10_000:
        with pytest.raises(ValueError):
            read()
    else:
        assert read()["end"] == 1_000 + age
    assert calls == [9.5]
