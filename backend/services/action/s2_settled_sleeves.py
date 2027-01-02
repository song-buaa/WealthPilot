"""Re-project settled shared legs in memory from the original S2 journal.

No new base, exchange reader, mutable cache or M6 movement. The manual prefix
and historical UM settlement must pass independently on every cut.
"""
from decimal import Decimal, localcontext, Rounded, Inexact

from . import m6_capital
from .m6_monthly import PREFUND_ROUTES, prefunded_cash
from .spot_sizing import fingerprint, number


def _check(ok):
    if not ok:
        raise ValueError("S2_SHARED_PROJECTION_CONFLICT")


def validated_legs(factory, owner, history):
    """Batch must match the local append-only rows, even if caller omitted a leg."""
    from .s2_native_cash import settled_legs

    with factory() as db, db.no_autoflush:
        receipt = settled_legs(db, owner, history["end"])
    _check(fingerprint(receipt) == fingerprint(history.get("shared_legs", [])))
    return receipt


def _fold(owner, legs, proofs, manual, claimed, view, pages):
    """Derive signed internal deltas, removing ONLY exact native UM rows."""
    from .s2_execution import verify_transfer
    manual_ids = {str(p["native_ref"]) for p in proofs}
    seen = {("REDEEM", str(i)) for i in claimed}
    seen.update(("REDEEM", str(p["native_ref"])) for p in manual)
    native = {}
    for route in PREFUND_ROUTES:
        for row in m6_capital._rows(pages[route], True):
            ref = str(row["tranId"])
            _check(row["type"] == route and ref not in native)
            native[ref] = row
    legs_um = []
    delta = {k: Decimal(0) for k in ("spot", "um", "earn")}
    previous = max(p["closing_at"] for p in [*proofs, *manual])
    for leg in legs:
        proof, intent = leg["proof"], leg["intent"]
        action, ref = leg["action"], leg["native_ref"]
        _check((action, ref) not in seen and proof["opening_at"] > previous)
        previous = proof["closing_at"]
        seen.add((action, ref))
        item, = proof["records"]
        changes = verify_transfer(action, intent["amount"], proof, owner=owner,
                                  native_ref=ref, client_id=proof["client_id"])
        if action in ("SPOT_TO_UM", "UM_TO_SPOT"):
            _check(ref not in manual_ids and ref in native and fingerprint(native.pop(ref)) == fingerprint(item))
            legs_um.append(leg)
        else:
            _check(intent["product"] == view.product == item["productId"])
        for key, change in zip(("spot","um","earn"), changes, strict=True):
            delta[key] += change
    _check(set(native) == manual_ids and sum(delta.values()) == 0)
    return delta, list(native.values()), legs_um


def _opening_um(factory, owner, proofs, history, initial, excluded, legs):
    """Keep both previously sealed P&L cases. Attribute no other income to S2."""
    from .s2_realized_bridge import ledger_delta, released_entry
    entry = released_entry(factory, owner)
    if entry is None:
        _check("r07_close" not in history)
        return initial, initial
    proof, = proofs
    _check(proof["operation"] == "SPOT_TO_UM" and initial == number(proof["amount"], positive=True)
           and excluded == number(proof["before"]["um"]))
    terminal = entry.get("external_exit", entry)["review"]["recorded_at"]
    _check(legs[0]["intent"]["opening_at"] > terminal)
    prior, realized = ledger_delta(owner,entry,proof["closing_at"],history["end"],
                                   history["r07_close"],shared_moves=legs,close_factory=factory)
    result = initial + prior
    _check(result > 0 and ("external_exit" in entry or result < initial))
    # The independent balance equation includes full P&L. Profits above
    # already attributed principal stay in UM, outside both spending limits.
    return number(min(result,initial) + min(0,realized)), number(result + realized)


def split_personal(owner, history, legs, original, proofs, view, wallets, row, spot):
    # Replay the original personal seal with only the manual UM prefix.
    # _fold checked every later UM row against the native receipt and
    # removed it exactly once. Never discard a row by time or amount.
    from .s2_personal_convert import _receipt
    doc = _receipt()
    _check(legs[0]["intent"]["opening_at"] > doc["cut"])
    pages = history["pages"].copy()
    for route in PREFUND_ROUTES:
        rows = [r for r in original if r["type"] == route]
        if rows:
            pages[route] = [dict(total=len(rows),rows=rows)]
        elif fingerprint(pages[route]) != doc["page_digests"][route]:
            pages[route] = [dict(total=0)]
            if fingerprint(pages[route]) != doc["page_digests"][route]:
                pages[route] = [dict(total=0,rows=[])]
        _check(fingerprint(pages[route]) == doc["page_digests"][route])
    from .s2_personal_flow import replay
    return replay(doc, owner, history | {"pages":pages},proofs,view,wallets["spot"],row,
                  settled_strategy_spot=spot)


def funded_basis(owner, legs, proofs, reds, claimed, view, history, chain):
    """Replay only the original capital checkpoint before applying settled deltas."""
    from .s2_allocation import _flows, _redeemed
    start, end = history["start"], history["end"]
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        _check(start <= chain[0] <= end and legs
               and max(leg["proof"]["closing_at"] for leg in legs) < end
               and legs[0]["intent"]["opening_at"] > max(p["closing_at"] for p in proofs + reds))
        _check(m6_capital.verify_history(start, end, history["pages"], history.get("segments")))
        delta, original, moves = _fold(owner, legs, proofs, reds, claimed, view, history["pages"])
        deposits = {}
        for route, _, transfer in m6_capital._routes():
            rows = m6_capital._rows(history["pages"][route], transfer)
            if route == "deposit":
                for rec in rows:
                    ref = "binance:deposit:" + str(rec["id"])
                    _check(ref not in deposits and rec["coin"] == "USDT" and rec["status"] == 1
                           and rec["walletType"] == rec["transferType"] == 0
                           and start <= rec["insertTime"] <= rec["completeTime"] < chain[0])
                    deposits[ref] = (rec["completeTime"], number(rec["amount"], positive=True))
            elif route in ("MAIN_FUNDING", "FUNDING_MAIN") and rows:
                _check("personal" in history and m6_capital._rows(history["pages"]["MAIN_FUNDING"],True))
            elif route not in PREFUND_ROUTES:
                _check(not rows)
        _check(deposits == {e.event_ref: (e.effective_at, number(e.amount)) for e in chain[2]
                            if e.kind == "EXTERNAL_DEPOSIT"})
        facts = dict(checkpoint_digest=chain[1], external_tail_empty=True, prefund_rows=original,
                     manual_redemptions=reds)
        events = _flows(owner, start, end, chain, facts, proofs)
        old_earn = view.principal - _redeemed(owner, start, end, view.product, reds, claimed,
                                             principal_only=bool(view.evidence))
        manual = prefunded_cash(events, as_of=end)
        first = min(proofs, key=lambda row: row["opening_at"])
        excluded = number(first["before"]["um"])
        _check(not excluded or (len(proofs)==1 and first["operation"]=="SPOT_TO_UM"
                                 and manual == number(first["amount"],positive=True)))
        return delta, original, moves, events, old_earn, manual


def projection_current(factory, owner, legs, opening, chain, view, claimed, proofs, reds, history, data):
    from .s2_native_reader import _wallets
    from .s2_principal_only import _PIN

    with localcontext() as ctx:
        ctx.prec = 64
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        start, end = history["start"], history["end"]
        _check(view.evidence == _PIN and legs and history["owner"] == owner and type(owner[0]) is int
               and history["complete"] is True and history["um_exclusive"] is True
               and set(history["pages"])=={k for k,_,_ in m6_capital._routes()}
               and start == opening["event"]["effective_at"] and history["manual_redemptions"] == reds
               and fingerprint(legs) == fingerprint(validated_legs(factory, owner, history))
               and m6_capital.verify_history(start, end, history["pages"], history.get("segments")))
        delta, original, moves, events, old_earn, manual = funded_basis(
            owner, legs, proofs, reds, claimed, view, history, chain)
        first = min(proofs, key=lambda row: row["opening_at"])
        excluded = number(first["before"]["um"])
        base, gross_um = _opening_um(factory, owner, proofs, history, manual, excluded, legs)
        wallets, free = _wallets(data)
        row, = data["earn"]["rows"]
        earn = number(old_earn + delta["earn"])
        _check(view.evidence and row["productId"] == view.product and not view.spot_rewards
               and earn + number(row["cumulativeRealTimeRewards"]) == number(wallets["earn"]))
        _check(all(number(row["cumulativeRealTimeRewards"]) >= number(p["earn_realtime_at_close"])
                   for p in proofs if "earn_realtime_at_close" in p))
        um = number(base + delta["um"])
        _check(number(gross_um + delta["um"]) + excluded == number(wallets["um"]) == number(free))
        from .m6_monthly import net_principal
        # Only clear internal deltas adjust wallet location. The outside
        # principal and monthly event sequence remain byte-for-byte original.
        from .s2_allocation import _ledger
        op, checkpoint, inventory, here, used = _ledger(factory, owner, flat=True)
        _check((op,checkpoint,here,used) == (opening,chain,view,claimed))
        _check(not number(view.spot_rewards))
        principal = net_principal([m6_capital.CapitalMovement(**opening["event"]),*events], as_of=end)
        old_spot = number(principal + inventory["net_trade_usdt"] - old_earn - manual)
        events = m6_capital.reconciled_capital(opening,events,inventory,account=owner[1],now=end,
                                      cash_total=old_spot,earn_principal=old_earn)
        spot = number(old_spot + delta["spot"])
        side = split_personal(owner, history, legs, original, proofs, view, wallets, row, spot)
        _check(number(wallets["spot"]) == spot + side.personal_spot + side.paid_bonus)
        _check(spot + earn + um == old_spot + old_earn + base and not number(inventory["allocated_btc"]))
        _check(number(row["cumulativeBonusRewards"]) == side.paid_bonus)
        return dict(events=events, spot=str(spot), earn=str(earn), um=str(um), settled=str(spot+earn+um),
                    manual_remaining=str(number(manual+delta["um"])), personal=side, accrual=number(row["cumulativeRealTimeRewards"]),
                    digest=fingerprint([owner,history,view.evidence,inventory["receipt_sha256"],wallets,
                                        str(spot),str(earn),str(um)]))


def split_income(postings, shared_moves, sealed_end):
    """Split the independent UM register, preserving the two original trading cases."""
    from .s2_protection_case import signed
    rest = []
    legs = {}
    for row in shared_moves:
        proof = row["proof"]
        ref = row["native_ref"]
        _check(ref not in legs and proof["opening_at"] > sealed_end)
        legs[ref] = proof
    for posting in postings:
        if posting.get("incomeType") != "TRANSFER":
            rest.append(posting)
            continue
        ref = str(posting["tranId"])
        _check(ref in legs and posting["asset"] == "USDT" and not posting.get("symbol"))
        proof = legs.pop(ref)
        _check(type(posting["time"]) is int and proof["opening_at"] <= posting["time"] <= proof["closing_at"]
               and signed(posting["income"]) == number(proof["after"]["um"]) - number(proof["before"]["um"]))
    _check(not legs)
    return rest
