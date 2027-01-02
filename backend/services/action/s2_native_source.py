"""Unregistered, GET-only source for one private S2 snapshot. No write adapter."""
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import BoundedSemaphore, Event
from hashlib import sha256
from hmac import new as hmac_new
from urllib.parse import urlencode

from backend.services.broker_sync.binance.client import (
    BinanceReadonlyClient, connect_spot_transport, connect_usdm_transport, verify_spot_identity,
)
from .m6_capital import collect_history
from .s2_native_reader import _ROUTES, _require, _project
from .s2_owner_inputs import FUNDING_WINDOW_MS, _bind, _require_authority
from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
from .spot_sizing import fingerprint


def _capture(config, name, clock, start, owner, batch_id, *, window_ms=FUNDING_WINDOW_MS):
    """Closed set of GETs. Neither a method nor a URL is supplied by the caller."""
    _require(0 < window_ms <= FUNDING_WINDOW_MS)
    route = _ROUTES[name]
    at = clock()
    _require(0 <= at - start < window_ms)
    remaining = window_ms - (at - start)
    query, headers = "", {"Accept": "application/json"}
    if name != "venue":
        params = {"asset": "USDT", "current": 1, "size": 100} if name == "earn" else {}
        query = urlencode(sorted(dict(params, timestamp=at, recvWindow=remaining).items()))
        digest = hmac_new(config.api_secret.encode(), query.encode(), sha256).hexdigest()
        headers["X-MBX-APIKEY"] = config.api_key
        query += "&signature=" + digest
    transport = connect_usdm_transport if route.startswith("/fapi/") else connect_spot_transport
    status, _, raw = transport(config, "GET", route, query, headers, timeout=remaining / 1000)
    end = clock()
    _require(status == 200 and at <= end <= start + window_ms)
    return dict(owner=owner, batch_id=batch_id, start=at, end=end, status=status, method="GET",
                unfiltered=True, path=route, sha256=sha256(raw).hexdigest(), body_b64=b64encode(raw).decode())


def _history(client, account, opening_at, cut, clock, pool, *, with_segments=False):
    """Authenticate and sync the clock once before the twelve independent GET routes."""
    _require(client.attempts == 1 and client.retry_after is None and 0 <= clock() - cut < FUNDING_WINDOW_MS)
    verify_spot_identity(client.get("/api/v3/account", {"omitZeroBalances":"true"}), account)
    stopped = Event()
    slots = BoundedSemaphore(6)

    class Window:
        def get(self, path, params):
            with slots:
                _require(not stopped.is_set() and 0 <= clock() - cut < FUNDING_WINDOW_MS)
                try:
                    page = client.get(path, params)
                    _require(0 <= clock() - cut <= FUNDING_WINDOW_MS)
                    return page
                except Exception:
                    stopped.set()
                    raise

    # No speculative pages, route substitution, retries or cross-cut reuse.
    pages, segments = collect_history(Window(), opening_at, cut, executor=pool)
    return (pages, segments) if with_segments else pages


def bind_read_once(owner, *, clock, authority_read, opening_at, history_client,
                   coverage_read, risk_read, quant_read=None):
    """Supply read_once() to 4.5 bind_dynamic_readers, disabled until explicitly bound.

    opening_at is the ledger opening event time. history_client is the existing
    same-UID read-only Spot client. coverage_read(owner, cut) returns a verifier
    that consumes this exact GET batch and its terminal history pages.
    risk_read(owner, native, history) must bind the exact resulting digests.
    Neither proof is inferred from balances. Clock is UTC epoch milliseconds.
    """
    from .s2_coverage import OwnerCoverage
    _require(type(coverage_read) is OwnerCoverage)
    if quant_read is None:
        from .brokers.binance_spot_execution import quant_configuration
        quant_read = quant_configuration
    _require(type(owner) is list and len(owner) == 2 and type(owner[0]) is int and owner[0] > 0
             and isinstance(owner[1], str) and owner[1] and type(opening_at) is int
             and isinstance(history_client, BinanceReadonlyClient)
             and history_client.config.account_id == owner[1] and history_client.config.https_connect_port)
    scope = owner.copy()

    def read_once():
        try:
            cut = clock()
            auth = deepcopy(authority_read(scope.copy(), cut))
            _require_authority(scope, auth, cut)
            _require(auth["funding_mode"] == MANUAL_PREFUND and auth["source"] == MANUAL_PREFUND_SOURCE
                     and auth["operations"] == list(ORDER_OPERATIONS)
                     and 0 < opening_at < cut)
            config = quant_read()
            _require(config.account_id == scope[1] == history_client.config.account_id
                     and config.https_connect_port
                     and config.https_connect_port == history_client.config.https_connect_port)
            batch_id = fingerprint([scope, cut, auth["policy_ref"], auth["authorization_ref"]])
            # No caller-supplied flag bundle. Local checks run before the GETs;
            # settlement and eligibility are derived after the same batch closes.
            finish = coverage_read(scope.copy(), cut)
            _require(callable(finish))

            with ThreadPoolExecutor(max_workers=len(_ROUTES)+1) as pool:
                jobs = {key: pool.submit(_capture, config, key, clock, cut, scope, batch_id) for key in _ROUTES}
                # The caller verifies UID while native GETs run. Reuse the same
                # bounded pool for history without blocking a worker on its own jobs.
                pages, segments = _history(history_client, scope[1], opening_at, cut, clock, pool,
                                           with_segments=True)
                receipts = {key: job.result() for key, job in jobs.items()}
                source = dict(owner=scope, start=opening_at, end=cut, pages=pages)
                if segments is not None:
                    source["segments"] = segments
                if pages.get("MAIN_FUNDING", [{}])[0].get("rows"):
                    from .s2_personal_flow import capture
                    from .s2_native_reader import _check_body
                    product, = _check_body(receipts["earn"], _ROUTES["earn"])["rows"]
                    source["personal"] = capture(history_client, pages, cut, pool, product)
            # Only the original same-host Quant can carry the optional wallet bit.
            # Injected history readers, duplicate roles and mid-cut rotations cannot.
            from .s2_native_reader import _check_body
            rights = _check_body(receipts["rights"], _ROUTES["rights"])
            if rights.get("permitsUniversalTransfer") is True:
                from .brokers.binance_spot_execution import quant_configuration
                from backend.services.broker_sync.binance.client import configuration
                viewer = configuration()
                _require(config == quant_configuration() and viewer.account_id == scope[1]
                         and viewer.api_key != config.api_key and viewer.api_secret != config.api_secret)
            proof = deepcopy(finish(deepcopy(auth), deepcopy(receipts), deepcopy(source)))
            _bind(proof, "4.1", scope, clock(), auth["policy_ref"], auth["authorization_ref"])
            _require(proof["observed_at"] == cut and proof["um_exclusive"] is True
                     and isinstance(proof["manual_redemptions"], list))
            source.update(complete=True, um_exclusive=proof["um_exclusive"],
                          manual_redemptions=proof.pop("manual_redemptions"))
            if "shared_legs" in proof:
                _require("shared_legs" not in source)
                source["shared_legs"] = proof.pop("shared_legs")
            if "r07_close" in proof:
                source["r07_close"] = proof.pop("r07_close")
            proof.update(batch_id=batch_id, receipts_digest=fingerprint(receipts), history_digest=fingerprint(source))
            batch = dict(coverage=proof, history=source, receipts=receipts)
            native = _project(scope.copy(), auth, batch, clock())
            risk = deepcopy(risk_read(scope.copy(), native, deepcopy(source)))
            _bind(risk, "4.5", scope, clock(), auth["policy_ref"], auth["authorization_ref"])
            _require(risk["risk_passed"] is True and risk["m6_pending"] is False
                     and risk["native_at"] == cut and risk["observed_at"] >= cut
                     and risk["history_digest"] == proof["history_digest"]
                     and risk["receipts_digest"] == proof["receipts_digest"])
            _require_authority(scope, auth, clock())
            _require(auth == authority_read(scope.copy(), clock()) and config == quant_read())
            _require(0 <= clock() - cut <= FUNDING_WINDOW_MS)
            return batch | {"risk": risk}
        except (LookupError, TypeError, ArithmeticError, AttributeError, OSError, ValueError, RuntimeError):
            raise ValueError("S2_NATIVE_SOURCE_UNVERIFIED") from None

    return read_once
