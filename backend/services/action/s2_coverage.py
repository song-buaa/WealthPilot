"""Evidence for the private manual-prefund flat-book reader. No provider or writes.

API key rights and the venue's geographic product decision are different
evidence. This module does not invent a region, approval format or default.
"""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from pathlib import Path

from . import m6_capital, s2_allocation
from .m6_monthly import PREFUND_ROUTES, prefunded_cash
from .s2_astar import METHOD, MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS
from .s2_native_reader import _check_body, _require, _ROUTES, _wallets, quant_transfer_bit
from .s2_owner_inputs import FUNDING_WINDOW_MS, SCHEMA, _require_authority
from .spot_sizing import fingerprint, number


def _spot_contract(factory, owner, auth, opening, view, spot, rights):
    """Check account continuity only. Groups grant neither key rights nor product eligibility."""
    from backend.services.broker_sync.binance.client import verify_spot_identity

    verify_spot_identity(spot, owner[1])
    groups = spot["permissions"]
    _require(spot["canTrade"] is True and isinstance(groups, list) and len(groups) == 1)
    if groups == ["SPOT"]:
        _require("enableSpotAndMarginTrading" not in rights or rights["enableSpotAndMarginTrading"] is True)
        return

    # Only the sealed manual opening can anchor a group-only response. Never
    # learn a new group from the current batch or a subsequent account sync.
    from services.broker_sync.models import PositionSnapshotRun as Run
    from .s2_principal_only import _PIN

    _require(view.evidence == _PIN and auth.get("funding_mode") == MANUAL_PREFUND
             and auth.get("source") == MANUAL_PREFUND_SOURCE
             and auth.get("operations") == list(ORDER_OPERATIONS)
             and rights.get("enableSpotAndMarginTrading") is True
             and isinstance(groups[0], str) and re.fullmatch(r"TRD_GRP_[0-9]{3}", groups[0]))
    at = opening["event"]["effective_at"]
    _require(type(at) is int and at > 0)
    cutoff = datetime.fromtimestamp(at / 1000, timezone.utc).replace(tzinfo=None)
    with factory() as session, session.no_autoflush:
        raw = (session.query(Run.context_json)
               .filter_by(portfolio_id=owner[0], account_id=owner[1], broker="binance",
                          sync_source="api", status="success")
               .filter(Run.finished_at < cutoff)
               .order_by(Run.finished_at.desc(), Run.id.desc()).limit(1).scalar())
    _require(isinstance(raw, str))
    meta = json.loads(raw, object_pairs_hook=s2_allocation._unique_fields)
    _require(isinstance(meta, dict) and meta.get("source") == "binance_spot_account"
             and meta.get("source_completeness") == "SPOT_RESPONSE_ONLY"
             and meta.get("permission_semantics") == "ACCOUNT_TRADING_GROUPS_NOT_API_KEY_SCOPES"
             and meta.get("account_permission_groups") == groups)


def _private_legs(owner):
    """Read the same two-leg archive as 4.5, never its old allocation verdict."""
    from app.shared_sqlite import private_file

    root = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"]).parent
    path = private_file(root / "s2-m6-prefund-settlements.json", 0o600)
    doc = json.loads(path.read_bytes(), object_pairs_hook=s2_allocation._unique_fields)
    _require(doc["schema"] == "wp.s2.m6-prefund-settlements.v1" and doc["owner"] == owner
             and type(doc["owner"][0]) is int and doc["proofs"] and isinstance(doc["proofs"], list)
             and doc["proofs"] == m6_capital.read_prefund_proofs(*owner))
    # Historical redemptions are evidence, not a reusable old risk verdict.
    historical = doc.get("allocation_evidence", {}).get("manual_redemptions")
    reds = doc.get("manual_redemptions", historical)
    _require(historical is None or historical == reds)
    _require(isinstance(reds, list) and all(isinstance(p, dict) for p in [*reds, *doc["proofs"]]))
    return doc["proofs"], reds


def _region(read, owner, cut):
    """Private host verifier, scoped to Binance USD-M perpetuals at this cut.

    Only an independent verifier of an already approved original may supply
    its original bytes for this scope. A caller digest/flag does not suffice.
    No such verifier is registered by this module. Do not use canTrade here.
    """
    original = read(owner.copy(), cut) if callable(read) else None
    if not isinstance(original, bytes) or not original.strip():
        raise ValueError("S2_REGION_PRODUCT_ORIGINAL_MISSING")
    return sha256(original).hexdigest()


def _movement(owner, opening, chain, view, claimed, proofs, reds, history, data, *, factory):
    """Replay both native wallet changes, settlement windows and actual transfer IDs."""
    start, end = opening["event"]["effective_at"], history["end"]
    _require(start == history["start"] and history["owner"] == owner and history["manual_redemptions"] == reds)
    if history.get("shared_legs"):
        from .s2_native_cash import settled_legs
        with factory() as session:
            legs = settled_legs(session, owner, end)
        _require(legs == history["shared_legs"])
        return s2_allocation.projection_current(factory, owner, legs, opening, chain, view, claimed,
                                                proofs, reds, history, data)["digest"]
    pages = history["pages"]
    _require(set(pages) == {key for key, _, _ in m6_capital._routes()})
    transfers, deposits = [], {}
    for route, _, transfer in m6_capital._routes():
        rows = m6_capital._rows(pages[route], transfer)
        if route in PREFUND_ROUTES:
            _require(all(r["type"] == route for r in rows))
            transfers.extend(rows)
        elif route in {"MAIN_FUNDING", "FUNDING_MAIN"} and rows:
            _require(m6_capital._rows(pages["MAIN_FUNDING"], True))
            if route == "FUNDING_MAIN":
                continue  # verified together in the paired route, in both readers
            from .s2_personal_convert import exclusion
            _require(exclusion(owner, history, proofs, view, _wallets(data)[0]["spot"], data["earn"]["rows"][0]) >= 0)
        elif route == "deposit":
            for row in rows:
                ref = "binance:deposit:" + str(row["id"])
                _require(ref not in deposits and row["coin"] == "USDT" and row["status"] == 1
                         and row["walletType"] == 0 and row["transferType"] == 0
                         and start <= row["insertTime"] <= row["completeTime"] < chain[0])
                deposits[ref] = (row["completeTime"], number(row["amount"], positive=True))
        else:
            _require(not rows)
    _require(deposits == {e.event_ref: (e.effective_at, number(e.amount)) for e in chain[2]
                          if e.kind == "EXTERNAL_DEPOSIT"})
    facts = dict(checkpoint_digest=chain[1], external_tail_empty=True, prefund_rows=transfers,
                 manual_redemptions=reds)
    # Also verify native redemption scope and both principal legs before
    # inferring exclusive UM ownership. No automatic claim on a pending entry.
    events = s2_allocation._flows(owner, start, end, chain, facts, proofs)
    debited = s2_allocation._redeemed(owner, start, end, view.product, reds, claimed,
                                     principal_only=bool(view.evidence))
    first = min(proofs, key=lambda row: row["opening_at"])
    paid = prefunded_cash(events, as_of=end)
    wallets, available = _wallets(data)
    # First flat funding only. The opening wallet is an exclusion, never
    # inferred from current free. Preserve gross observations for 4.5.
    excluded_um = number(first["before"]["um"])
    if excluded_um:
        _require(len(proofs) == 1 and first["operation"] == "SPOT_TO_UM"
                 and paid == number(first["amount"], positive=True) and data["um"]["positions"] == [])
    from .s2_realized_bridge import project
    eligible = project(factory, owner, proofs, end, paid, excluded_um,
                       number(wallets["um"]), number(available), history)
    rows = data["earn"]["rows"]
    excluded = number(rows[0]["cumulativeRealTimeRewards"]) if rows else number(0)
    if rows:
        _require(rows[0]["productId"] == view.product)
    _require(view.principal >= debited and view.principal - debited + excluded == number(wallets["earn"]))
    _require(number(max(proofs, key=lambda row: row["closing_at"])["after"]["um"]) == excluded_um + paid)
    return fingerprint([proofs, reds, transfers, str(paid), str(excluded_um), view.evidence]
                       + ([str(eligible), fingerprint(history["r07_close"])] if "r07_close" in history else []))


class OwnerCoverage:
    """Bound local proof source, not a coverage declaration."""

    def __init__(self, factory, owner, *, region_read=None):
        self.factory = factory
        self.owner = owner.copy()
        self.region_read = region_read

    def __call__(self, scope, cut):
        return _start(self.factory, self.owner, self.region_read, scope, cut)


bind_coverage_read = OwnerCoverage


def _start(factory, bound, region_read, scope, cut):
    """Prepare the local half first, finish only against the actual ten unfiltered GETs.

    The approved host owns the trusted region verifier. Without one, stop
    before querying the exchange. No new credential, monitor or data source.
    """
    _require(scope == bound and type(scope[0]) is int and type(cut) is int and cut > 0)
    region = _region(region_read, bound, cut)
    proofs, reds = _private_legs(bound)
    snapshot = s2_allocation._ledger(factory, bound, flat=True)
    from .s2_native_cash import settled_legs
    with factory() as session:
        legs_before = settled_legs(session, bound, cut)

    def finish(auth, receipts, history):
        _require_authority(bound, auth, cut)
        _require(history["end"] == cut and _private_legs(bound) == (proofs, reds)
                 and snapshot == s2_allocation._ledger(factory, bound, flat=True))
        opening, chain, inventory, view, claimed = snapshot
        _require(history["owner"] == bound and history["start"] == opening["event"]["effective_at"])
        _require(m6_capital.verify_history(history["start"], cut, history["pages"], history.get("segments")))
        _require(set(receipts) == set(_ROUTES))
        batch_id = fingerprint([bound, cut, auth["policy_ref"], auth["authorization_ref"]])
        _require(all(r["owner"] == bound and r["method"] == "GET" and r["batch_id"] == batch_id
                     and type(r["start"]) is int and type(r["end"]) is int
                     and cut <= r["start"] <= r["end"] <= cut+FUNDING_WINDOW_MS for r in receipts.values()))
        data = {name: _check_body(receipts[name], path) for name, path in _ROUTES.items()}
        _spot_contract(factory, bound, auth, opening, view, data["spot"], data["rights"])
        _require(all(data[k] == [] for k in ("orders", "um_orders", "algo")))
        _require(data["mode"]["canTrade"] is True and data["rights"]["enableFutures"] is True)
        _require(isinstance(data["um"]["positions"], list)
                 and not number(data["um"]["totalOpenOrderInitialMargin"])
                 and not number(data["um"]["totalMaintMargin"]))
        # _project verifies all position quantities, isolated margins and
        # every native leg before risk consumption. Validate full scope here.
        _require(all(number(p["positionAmt"]) == 0 for p in data["um"]["positions"]))
        # The public symbol list alone says nothing about this key or account.
        quant_transfer_bit(data["rights"], bound, auth, cut)
        _require(data["rights"]["enableWithdrawals"] is False
                 and data["rights"]["enableInternalTransfer"] is False
                 and data["rights"]["enableReading"] is True)
        _require(not any(number(r["walletBalance"]) for r in data["um"]["assets"] if r["asset"] != "USDT"))
        _require(number(data["um"]["totalWalletBalance"]) == number(_wallets(data)[0]["um"]))
        _require(not number(data["um"]["totalInitialMargin"]))
        # The existing projector separately verifies every receipt's clock,
        # account, mode, lock, page completeness and exact permissions.
        _require(_region(region_read, bound, cut) == region)
        history = history | {"manual_redemptions": deepcopy(reds)}
        from .s2_realized_bridge import released_entry, read_settlement
        entry = released_entry(factory, bound)
        if entry is not None:
            from .s2_principal_only import _PIN
            _require(view.evidence == _PIN and len(proofs) == 1 and "r07_close" not in history
                     and auth.get("funding_mode")==MANUAL_PREFUND and auth.get("source")==MANUAL_PREFUND_SOURCE
                     and auth.get("authorization_ref")==entry["intent"]["authority"])
            history["r07_close"] = read_settlement(bound, entry, proofs[0]["closing_at"], cut)
        with factory() as session:
            _require(settled_legs(session, bound, cut) == legs_before)
        if legs_before:
            history["shared_legs"] = legs_before
        # The source publishes these two flags after this receipt returns.
        # Only stamp the private replay after native pages and UM exclusivity passed.
        sealed_history = history | dict(complete=True, um_exclusive=True) if legs_before else history
        legs = _movement(bound, opening, chain, view, claimed, proofs, reds, sealed_history, data, factory=factory)
        reply = dict(schema=SCHEMA, issuer="4.1", method=METHOD, owner=bound.copy(),
                    policy_ref=auth["policy_ref"], authority_ref=auth["authorization_ref"],
                    observed_at=cut, settled_at=cut, complete=True, credential_source="BINANCE_QUANT",
                    credential_source_verified=True, connect_reachable=True, region_product_eligible=True,
                    orders_complete=True, position_complete=True, history_complete=True,
                    settled_complete=True, inflight=False, um_exclusive=True, manual_redemptions=reds,
                    region_digest=region, legs_digest=legs, opening_digest=opening["receipt_sha256"],
                    inventory_digest=inventory["receipt_sha256"])

        if entry is not None:
            reply["r07_close"] = history["r07_close"]
        if legs_before:
            reply["shared_legs"] = legs_before
        return reply

    return finish
