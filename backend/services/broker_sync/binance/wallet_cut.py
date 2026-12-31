"""Bind a native wallet observation to a frozen business date without changing B1."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from sqlalchemy import text

from .client import receipt_candidate
from .earn import _decimal
from backend.services.portfolio_history.daily_state import _instant, boundary
from backend.services.portfolio_history.spot_evidence import _inventory


def _check(ok):
    if not ok:
        raise ValueError("BINANCE_WALLET_CUT_UNVERIFIED")


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _products(meta, opened, finished):
    """Resolve native products by terminal provider pages, never LD notional."""
    coins = {receipt_candidate(a) for a, q in _inventory(meta).items() if q and a.startswith("LD")}
    _check(None not in coins)
    proofs, missing = {}, []
    for coin in sorted(coins):
        key = coin.lower()+"_flexible_observation"
        if key in meta:
            obs = meta[key]
            _check(obs["scope"] == coin+"_FLEXIBLE_ONLY" and obs["qualification"] == "OBSERVATION_ONLY"
                   and not obs.get("rate_limited"))
            page = obs["endpoints"]["position"]
        elif "binance_valuation" in meta and "usdt_flexible_observation" not in meta:
            # A registered inventory-only Run has a terminal position, not a
            # transaction ledger. Never copy an adjacent Run's activity clock.
            _check(coin in meta.get("wallet_flexible_positions", {}))
            page = meta["wallet_flexible_positions"][coin]
        else:
            missing.append(coin)
            continue
        row, = page["rows"]
        stamp = _instant(page["observed_at"])
        _check(page["status"] == "OBSERVED"
               and type(page["total"]) is int and page["total"] == 1
               and page["identity_coverage"] == "UNIQUE_OBSERVED" and row["asset"] == coin
               and isinstance(row["productId"], str) and row["productId"].strip()
               and page["page_sha256"] == [_hash(dict(total=1, rows=[row]))]
               and stamp and opened <= stamp <= finished and _decimal(row["totalAmount"]) > 0
               and _decimal(row["collateralAmount"]) == 0)
        proofs[coin] = dict(product_sha256=_hash([coin, row["productId"]]),
                            position_sha256=page["page_sha256"][0], observed_at=stamp.isoformat())
    return proofs, missing


def wallet_cut(session, pid, native, book, document, day, reference):
    """Select an immutable supplementary receipt, not a revision of the original source.

    A daytime analysis snapshot may have been frozen before the ordinary cron.
    Only that same holder's later successful pre-cut observation can supplement
    a missing product page. Never walk past an invalid or conflicting latest run.
    """
    _check(document and document.get("payload") and document.get("evidence_sha256"))
    pair = reference(session, pid, native, book, document, day)
    if not pair:
        raise ValueError("BINANCE_BOUNDARY_ACCOUNT_UNVERIFIED")
    ref, meta = pair
    end = boundary(day)
    original = ref["run_id"]
    _check(type(original) is int and original > 0)
    # Preserve the exact boundary input when it already has a product record.
    params = dict(pid=pid, native=native, frozen=original, cutoff=end.replace(tzinfo=None),
                  earliest=(end-timedelta(hours=3)).replace(tzinfo=None))
    criteria = """portfolio_id=:pid AND account_id=:native AND broker='binance'
                  AND sync_source='api' AND status='success'"""
    row = session.execute(text(
        "SELECT id,finished_at,context_json FROM position_snapshot_runs WHERE " + criteria +
        " AND id=:frozen"), params).one()
    frozen_meta = json.loads(row[2])
    if "usdt_flexible_observation" not in frozen_meta and "binance_valuation" not in frozen_meta:
        newer = session.execute(text(
            "SELECT id,finished_at,context_json FROM position_snapshot_runs WHERE " + criteria +
            " AND id>:frozen AND finished_at>:prior AND finished_at>=:earliest AND finished_at<:cutoff "
            "AND triggered_by='cron' ORDER BY finished_at DESC,id DESC LIMIT 1"),
            dict(params, prior=row[1])).first()
        if newer is not None:
            # A separate native evidence locator. The frozen document itself
            # and its account/time facts remain immutable.
            locator = dict(payload=dict(sources=[dict(source="BINANCE_SPOT", accounts=[
                dict(account_ref=book.account_ref, source="binance_spot_account",
                     source_ref=f"position-sync-run:{newer[0]}")])]))
            supplement = reference(session, pid, native, book, locator, day)
            _check(supplement and supplement[1] and supplement[1].get("usdt_flexible_observation"))
            ref, meta = supplement
            row = newer
    if ("binance_valuation" in frozen_meta and "usdt_flexible_observation" not in frozen_meta
            and "wallet_flexible_positions" in frozen_meta):
        # The activity reader can return earlier corroboration or None.
        # Keep the frozen Spot ref and use only its own checked inventory.
        ref = {k: v for k, v in ref.items() if k != "prior_earn_observation"}
        meta = frozen_meta
    if not meta:
        raise ValueError("BINANCE_FLEXIBLE_BOUNDARY_OBSERVATION_MISSING")
    raw = frozen_meta if original == row[0] else json.loads(row[2])
    _check(ref["run_id"] == row[0])
    if raw != meta:
        # Existing adjacent corroboration is not a new inventory clock.
        _check("binance_valuation" not in raw and "binance_valuation" not in meta)
        return ref, meta, None
    observed = _instant(ref["observed_at"])
    finished = datetime.fromisoformat(row[1])
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    _check(end-timedelta(days=1) <= observed <= finished < end)
    registered = "binance_valuation" in raw
    if row[0] != original:
        # A supplemental cut must stand on its own, including the same Spot witness.
        _check(ref.get("earn_observation") and ref.get("spot_usdt_plus_earn_reference") is not None
               and observed <= _instant(ref["earn_observation"]["observed_at"]) <= finished)
    # Never silently demote a damaged wallet record to a legacy Spot source.
    _check(registered or not {"um_observation", "wallet_flexible_positions"}.intersection(raw))
    products, missing = _products(raw, observed, finished)
    if registered:
        _check(not missing)
        proof = raw["binance_valuation"]
        _check(proof["schema"] == "wp.binance.valuation.v1" and proof["status"] == "RECONCILED"
               and proof["positions_counted_once"] is True and proof["receipt_basis"] == "REFERENCE_ONLY"
               and proof["scope"] == "REGISTERED_WALLETS"
               and proof["scope_completeness"] == "REGISTERED_WALLETS_RECONCILED"
               and proof["price_complete"] is True and raw["complete"] is True
               and not raw["outside_scope"] and _instant(proof["spot_opened_at"]) == observed
               and observed <= _instant(proof["wallet_checked_at"]) <= _instant(proof["observed_at"]) <= finished
               and _instant(proof["observed_at"])-observed <= timedelta(minutes=1)
               and set(raw.get("wallet_flexible_positions", {})) == set(products))
        for coin in products:
            item = proof["assets"][coin]
            page = raw["wallet_flexible_positions"][coin]
            _check((coin.lower()+"_flexible_observation" not in raw or
                    page == raw[coin.lower()+"_flexible_observation"]["endpoints"]["position"])
                   and _decimal(item["earn_quantity"]) == _decimal(page["rows"][0]["totalAmount"])
                   and _instant(item["earn_observed_at"]) == _instant(page["observed_at"]))
    evidence = dict(schema="wp.binance.wallet-cut.v1", date=day.isoformat(),
                    scope="REGISTERED_WALLETS" if registered else "SPOT_FLEXIBLE_ONLY",
                    account_ref=book.account_ref, owner_digest=book.owner_digest, products=products,
                    requires_history=missing, original_run_id=original, run_id=row[0], available_at=finished.isoformat(),
                    source_sha256=sha256(row[2].encode()).hexdigest(),
                    revision=document.get("revision"), boundary_sha256=document.get("evidence_sha256"))
    return ref, meta, evidence
