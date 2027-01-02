"""GET-only native movement selector for an acknowledged S2 cash leg.

Internal to the bound venue reader, never a client proof or cash authority.
Use the existing same-UID terminal wallet pages once. A position page cannot
prove Earn history. Only the native row is returned to the settlement verifier.
"""
from backend.services.portfolio_history.spot_wallet_archive import _routes, _rows
from backend.services.broker_sync.binance.earn import _page
from .m6_capital import verify_history
from .s2_native_reader import _require
from .s2_owner_inputs import FUNDING_WINDOW_MS, _bind, verified_quant_cut
from .s2_wallet_roll import _native
from .spot_sizing import fingerprint


def native_cash_record(owner, row, *, native, history, viewer, clock):
    """For a private projected GET cut only. Missing/delayed evidence rejects.

    Inputs are the in-process reader's native result, immutable covered source
    and its same-account Spot history client. All periods are [opening, cut).
    The caller still verifies activity outside these routes, journal identity,
    the three balances and owner approvals before it may close anything.
    """
    intent = row["intent"]
    opening, cut = intent["opening_at"], native["observed_at"]
    _bind(native, "4.1", owner, clock(), native["policy_ref"], intent["authority"])
    _require(type(owner[0]) is int and len(owner) == 2 and owner[1]
             and row["state"] == "ACCEPTED" and row["owner"] == intent["owner"] == owner
             and owner == native["owner"] == history["owner"] and viewer.config.account_id == owner[1]
             and verified_quant_cut(native)
             and native["transfer_allowed"] is True and native["identity_verified"] is True
             and history["complete"] is True and history["um_exclusive"] is True
             and native["history_digest"] == fingerprint(history)
             and type(opening) is int and type(cut) is int and type(row["claimed_at"]) is int
             and 0 < history["start"] <= opening <= row["claimed_at"] < cut == history["end"]
             and cut - opening < 30 * 86400000 and 0 <= clock() - cut < FUNDING_WINDOW_MS)
    return _single_movement(owner, row, native["wallet_settled"], history, viewer, clock)


def _single_movement(owner, row, after, history, viewer, clock):
    intent = row["intent"]
    opening, cut = intent["opening_at"], history["end"]
    pages = history["pages"]
    verify_history(history["start"], cut, pages, history.get("segments"))
    found = []
    for label, _, transfer in _routes():
        for item in _rows(pages[label], transfer):
            if transfer:
                at = item["timestamp"]
                _require(item["type"] == label and type(at) is int and history["start"] <= at < cut)
                if at >= opening:
                    found.append((label, item))
            elif label == "deposit":
                _require(type(item["insertTime"]) is int and type(item["completeTime"]) is int
                         and history["start"] <= item["insertTime"] <= item["completeTime"] < opening)
            else:
                raise ValueError("S2_CASH_WITHDRAWAL_CONFLICT")

    # Reuse the original exhaustive Simple Earn reader. No row filtering by
    # product or id before checking unrelated movements and opposite legs.
    params = {"startTime": opening, "endTime": cut-1}
    for label, path in (("SUBSCRIBE", "history/subscriptionRecord"),
                        ("REDEEM", "history/redemptionRecord"),
                        ("REWARD", "history/rewardsRecord")):
        _require(0 <= clock()-cut < FUNDING_WINDOW_MS and viewer.config.account_id == owner[1])
        args = params | {"type": "ALL"} if label == "REWARD" else params
        result = _page(viewer, path, args)
        found.extend((label, item) for item in result["rows"])

    _require(len(found) == 1)
    direction, record = found[0]
    action = row["action"]
    expected = {"SPOT_TO_UM": "MAIN_UMFUTURE", "UM_TO_SPOT": "UMFUTURE_MAIN",
                "SUBSCRIBE": "SUBSCRIBE", "REDEEM": "REDEEM"}
    _require(direction == expected[action] and viewer.config.account_id == owner[1]
             and 0 <= clock() - cut <= FUNDING_WINDOW_MS)
    proof = dict(before=intent["before"], after=after, closing_at=cut-1)
    field = "time" if action in {"REDEEM", "SUBSCRIBE"} else "timestamp"
    _require(type(record[field]) is int and row["claimed_at"] <= record[field] < cut)
    _native(row, proof, record)
    return record.copy()


def bind_evidence_read(owner, *, clock, history_client, quant_read=None):
    """Query a pending leg only. No strategy snapshot, allocation, or eligibility grant."""
    from concurrent.futures import ThreadPoolExecutor
    from backend.services.broker_sync.binance.client import BinanceReadonlyClient, verify_spot_identity
    from .s2_native_source import _capture, _history
    from .s2_native_reader import _ROUTES, _check_body, _wallets
    from .s2_execution import verify_transfer
    from .spot_sizing import number
    if quant_read is None:
        from .brokers.binance_spot_execution import quant_configuration
        quant_read = quant_configuration
    _require(type(owner) is list and len(owner) == 2 and type(owner[0]) is int and owner[0] > 0
             and isinstance(owner[1], str) and owner[1] and callable(clock)
             and isinstance(history_client, BinanceReadonlyClient))
    bound = owner.copy()
    routes = ("spot", "earn", "um", "orders", "um_orders", "algo", "mode")

    def evidence_read(scope, row):
        try:
            intent = row["intent"]
            begin, cut = intent["opening_at"], clock()
            _require(scope == bound == row["owner"] == intent["owner"] and type(scope[0]) is int
                     and type(row["owner"][0]) is int and type(intent["owner"][0]) is int
                     and row["state"] == "ACCEPTED" and row["native_ref"] and intent["cash_pin"]
                     and row["action"] in {"REDEEM","SUBSCRIBE","UM_TO_SPOT","SPOT_TO_UM"}
                     and row["client_id"] == "s2-"+row["key"][:29]
                     and type(begin) is type(cut) is type(row["claimed_at"]) is int
                     and 0 < begin <= row["claimed_at"] < cut < begin+30*86400000
                     and row["claimed_at"]-begin <= FUNDING_WINDOW_MS)
            config, reader = quant_read(), history_client.config
            _require(config.account_id == reader.account_id == bound[1] and config.https_connect_port
                     and config.https_connect_port == reader.https_connect_port
                     and config.api_key != reader.api_key and config.api_secret != reader.api_secret)
            tag = fingerprint([bound, row["key"], row["native_ref"], cut])
            with ThreadPoolExecutor(max_workers=len(routes)+6) as pool:
                jobs = {k: pool.submit(_capture, config, k, clock, cut, bound.copy(), tag) for k in routes}
                pages = _history(history_client, bound[1], begin, cut, clock, pool)
                receipts = {k: job.result() for k, job in jobs.items()}
            observed = clock()
            data = {}
            for name, receipt in receipts.items():
                _require(receipt["owner"] == bound and type(receipt["owner"][0]) is int
                         and receipt["method"] == "GET" and receipt["unfiltered"] is True
                         and receipt["batch_id"] == tag and type(receipt["start"]) is int
                         and type(receipt["end"]) is int and cut <= receipt["start"] <= receipt["end"] <= observed)
                data[name] = _check_body(receipt, _ROUTES[name])
            verify_spot_identity(data["spot"], bound[1])
            _require(data["mode"]["dualSidePosition"] is True and data["mode"]["multiAssetsMargin"] is False
                     and data["um"]["positions"] == [] and all(data[k] == [] for k in ("orders","um_orders","algo")))
            after, free = _wallets(data)
            _require(number(after["um"]) == number(free) == number(data["um"]["totalWalletBalance"]))
            if data["earn"]["rows"]:
                _require(data["earn"]["rows"][0]["productId"] == intent["product"])
            history = dict(owner=bound, start=begin, end=cut, pages=pages)
            record = _single_movement(bound, row, after, history, history_client, clock)
            _require(config == quant_read() and reader == history_client.config and scope == bound
                     and 0 <= clock()-cut <= FUNDING_WINDOW_MS)
            proof = dict(client_id=row["client_id"], native_ref=row["native_ref"], owner=bound.copy(),
                         operation=row["action"], asset="USDT", status="SETTLED", history_complete=True,
                         other_activity=False, amount=record["amount"], history_digest=intent["history_digest"],
                         matched_count=1, records=[record], opening_at=begin, closing_at=cut,
                         before=intent["before"].copy(), after=after, closing_history=fingerprint(history),
                         closing_receipts=fingerprint(receipts))
            verify_transfer(row["action"], intent["amount"], proof, owner=bound,
                            native_ref=row["native_ref"], client_id=row["client_id"])
            return proof
        except (LookupError, TypeError, ArithmeticError, AttributeError, OSError, ValueError, RuntimeError):
            raise ValueError("S2_NATIVE_CASH_QUERY_ONLY") from None

    return evidence_read


def settled_legs(session, owner, cut):
    """Exact replay for the owner readers. No projection of an unresolved claim."""
    from .s2_execution import FLOW, ledger
    from .s2_wallet_roll import replay
    rows = ledger(session, owner)
    legs = sorted((r for r in rows.values() if r["action"] in FLOW), key=lambda r:r["claimed_at"])
    if not legs:
        return []
    by_sample = {}
    prior = 0
    for row in legs:
        intent = row["intent"]
        proof = row["receipt"]
        _require(intent["cash_pin"] and row["state"] == "RECONCILED"
                 and intent["history_digest"] == proof["history_digest"]
                 and intent["before"] == proof["before"]
                 and prior < intent["opening_at"] == proof["opening_at"] and proof["closing_at"] < cut)
        prior = proof["closing_at"]
        by_sample.setdefault(intent["sample_id"], {})[row["key"]] = proof
    for sample, evidence in by_sample.items():
        last = max(evidence.values(),key=lambda proof: proof["closing_at"])
        first = rows[next(iter(evidence))]
        replay(owner, rows, observed=cut, wallets=last["after"], sample_id=sample,
               authority=first["intent"]["authority"], receipts=evidence)
    return [dict(key=row["key"], action=row["action"], native_ref=row["native_ref"],
                 claimed_at=row["claimed_at"], intent={k:row["intent"][k] for k in
                 ("amount","product","opening_at","before")}, proof=row["receipt"]) for row in legs]
