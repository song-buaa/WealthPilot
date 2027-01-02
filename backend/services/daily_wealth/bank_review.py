"""One reviewed late receipt batch for the daily closing observation only."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

from backend.services.portfolio_history.native_bank_notices import Notice, project_amount
from .render import minor
from .service import ReportError


# Journal namespace and canonicalization follow native_bank_binding. Importing
# the writer would bring the application model graph into pure report reads.
PREFIX = "native-bank-baseline:"
EVENT_PREFIX = "native-bank-event:"

# Reviewed evidence digests only. No account identifiers, amounts or source IDs.
CLOSING = date(2027, 1, 2)
FROZEN = "a99e02d0637e5479052a84966e161037da83b56f1b39dee593cbd834f9579e7a"
BATCH = "651f058dc4f3f30387f5254084156dccaa8d36a78be8c28e9ff9ab901c48b212"
BJT = timezone(timedelta(hours=8))
REVIEW_END = datetime.combine(CLOSING, datetime.min.time(), BJT) + timedelta(hours=10, minutes=25)


def _check(ok):
    if not ok:
        raise ReportError("DAILY_WEALTH_BANK_EVIDENCE_MISMATCH")


def _clock(s):
    stamp = datetime.fromisoformat(s)
    _check(stamp.utcoffset() is not None)
    return stamp.astimezone(BJT)


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _select(conn, pid, cutoff):
    """Select by local business date, not SMS ingestion date or today's account."""
    selected = {}
    keys = set()
    for key, fp, raw, at in conn.exec_driver_sql(
            "SELECT preview_id,fingerprint,receipt_json,committed_at FROM manual_wealth_receipts "
            "WHERE portfolio_id=? AND preview_id LIKE ? AND "
            "substr(json_extract(receipt_json,'$.business_at'),1,10) BETWEEN ? AND ?",
            (pid, EVENT_PREFIX + "%", (cutoff - timedelta(days=2)).isoformat(), cutoff.isoformat())):
        row = json.loads(raw)
        if _clock(at) >= REVIEW_END:
            continue
        if row["kind"] in {"DUE", "EXPECTED_INTEREST"}:
            continue
        if _clock(row["business_at"]).date() != cutoff - timedelta(days=1):
            continue
        _check(key not in selected and row["key"] == key and row["status"] == "OBSERVED")
        content = {name: v for name, v in row.items() if name not in {"key", "status", "items"}}
        expected = sha256(json.dumps([row["baseline_ref"], row["source_ref"]]).encode()).hexdigest()
        _check(key == EVENT_PREFIX + expected and fp == _fingerprint(content))
        _check(_clock(at) >= _clock(row["observed_at"]))
        selected[key] = (row, fp, at)
        keys.add(row["baseline_ref"])
    _check(len(selected) == 11 and len(keys) == 4)
    for key in sorted(keys):
        fp, raw, at = conn.exec_driver_sql(
            "SELECT fingerprint,receipt_json,committed_at FROM manual_wealth_receipts "
            "WHERE portfolio_id=? AND preview_id=?", (pid, key)).one()
        row = json.loads(raw)
        _check(_clock(at) < REVIEW_END)
        _check(row["portfolio_id"] == pid and row["key"] == key == PREFIX + fp
               and row["status"] == "BASELINE_CONFIRMED")
        content = {name: row[name] for name in ("portfolio_id", "item_id", "identity", "amount",
                                               "boundary", "confirmation_ref", "scope")}
        _check(fp == _fingerprint(content))
        selected[key] = (row, fp, at)
    return selected


def _replay(base, events, closing):
    opening = _clock(base["boundary"])
    start = closing - timedelta(days=1)
    _check(opening < start and opening.date() == start.date() - timedelta(days=1))
    notices = []
    for event in events:
        at, received = _clock(event["business_at"]), _clock(event["observed_at"])
        _check(start <= at < closing and at <= received < closing
               and event["account_ref"] == f"wealth:{base['item_id']}"
               and event["item_id"] == base["item_id"])
        notices.append(Notice(event["kind"], Decimal(event["amount"]), at, event["source_ref"],
                              event["account_ref"], None if event["balance_after"] is None else
                              Decimal(event["balance_after"]), event["time_precision"], received,
                              event["obligation_ref"]))
    result = project_amount(Decimal(base["amount"]), opening, notices, liability=base["kind"] == "LIABILITY")
    _check(not result["pending"] and len(result["applied"]) == len(events))
    return minor(result["amount"])


def _funding(events):
    """Principal and card receipts consume the existing debit, never a second expense."""
    linked = set()
    for leg in events.values():
        if leg["kind"] not in {"REPAYMENT_PRINCIPAL", "CARD_PAYMENT"}:
            continue
        ref = leg["funding_ref"]
        _check(ref in events)
        debit = events[ref]
        _check(ref not in linked and debit["kind"] == "EXTERNAL_OUT"
               and debit["source_ref"] == leg["source_ref"] and debit["business_at"] == leg["business_at"]
               and debit["observed_at"] == leg["observed_at"] and debit.get("posting_proof"))
        _check(Decimal(leg["amount"]) == Decimal(debit["amount"]) if leg["kind"] == "CARD_PAYMENT"
               else Decimal(leg["amount"]) <= Decimal(debit["amount"]) and leg["obligation_ref"])
        linked.add(ref)
    _check(linked == {k for k, v in events.items() if v["kind"] == "EXTERNAL_OUT"})


def _review(receipts, rows, captured, cutoff):
    closing = datetime.combine(cutoff, datetime.min.time(), BJT)
    events = {k: v for k, (v, _, _) in receipts.items() if k.startswith(EVENT_PREFIX)}
    _check(Counter(v["kind"] for v in events.values()) == Counter(
        EXTERNAL_IN=1, EXTERNAL_OUT=2, DRAW=1, REPAYMENT_PRINCIPAL=1, CARD_PAYMENT=1, CARD_CHARGE=5))
    credit, = [v for v in events.values() if v["kind"] == "EXTERNAL_IN"]
    draw, = [v for v in events.values() if v["kind"] == "DRAW"]
    _check(draw.get("posting_proof") and draw["time_precision"] == "MINUTE"
           and credit["time_precision"] == "DATE_REALTIME"
           and _clock(draw["business_at"]) <= _clock(credit["observed_at"])
           and Decimal(draw["amount"]) <= Decimal(credit["amount"]))
    _funding(events)
    _check(len({v["source_ref"] for v in events.values() if not v.get("funding_ref")}) == 9)
    changes = {}
    for key, (base, _, _) in receipts.items():
        if not key.startswith(PREFIX):
            continue
        item = rows[base["item_id"]]
        facts = [v for v in events.values() if v["baseline_ref"] == key]
        # Validate the original cut first. The later approval can bind an
        # unchanged registration but cannot reset the frozen opening.
        before = [v for v in facts if _clock(receipts[v["key"]][2]) <= captured]
        bank = item.get("bank_balance") or {}
        registered = item.get("stored_current_value", item["current_value"])
        _check(item["kind"].upper() == base["kind"] and item["currency"] == "CNY"
               and item["effective_included_in_net_worth"] and not item["already_investment_accounted"]
               and item["value_as_of"] == base["boundary"][:10]
               and minor(registered) == minor(base["registered_amount"]) == minor(base["amount"])
               and (bank.get("audit_ref") == key or (
                   _clock(receipts[key][2]) > captured and not before
                   and minor(item["current_value"]) == minor(base["amount"])))
               and _replay(base, before, closing) == minor(item["current_value"]))
        changes[item["id"]] = _replay(base, facts, closing)
    _check(len(changes) == 4)
    return changes, events


def correction(database, contract, pid, capture, rows):
    from app.shared_sqlite import load_contract
    from pocs.poc02_wealth_mcp.reader import readonly_snapshot

    _check(load_contract(contract)["portfolio_id"] == pid and capture["sha256"] == FROZEN)
    with readonly_snapshot(database, contract) as connection:
        batch = _select(connection, pid, CLOSING)
    signature = _fingerprint([capture["sha256"], sorted((key, *row) for key, row in batch.items())])
    _check(signature == BATCH)
    updates, events = _review(batch, rows, _clock(capture["view"]["captured_at"]), CLOSING)
    return updates, events, dict(kind="wealth_reviewed_bank_receipts", business_date=CLOSING.isoformat(),
                                 start=(CLOSING - timedelta(days=1)).isoformat(), end_exclusive=CLOSING.isoformat(),
                                 sha256=signature, count=len(events))


def apply_closing(view, updates):
    """Update a private copy before deriving summary, changes, trends and item charts."""
    views = view["views"]
    wealth = views["wealth_summary"]
    manual = views["get_manual_wealth_items"]["items"]
    assets = debts = 0
    for row in manual:
        if row["id"] not in updates:
            continue
        revised = updates[row["id"]]
        delta = revised - minor(row["current_value"])
        if row["kind"] == "asset":
            _check(row["item_type"] == "bank_cash" and row["category"] == "cash_deposits")
            assets += delta
        else:
            debts += delta
        row["current_value"] = revised / 100
    for name, delta in (("total_assets", assets), ("total_liabilities", debts), ("net_worth", assets - debts)):
        overview = views["get_wealth_overview"]
        field = name + "_minor"
        _check(minor(wealth[name]) == overview[field] == minor(view["totals"][name]))
        overview[field] += delta
        wealth[name] = view["totals"][name] = overview[field] / 100
    deposits, = [r for r in wealth["asset_breakdown"] if r["category"] == "cash_deposits"]
    deposits["value"] = (minor(deposits["value"]) + assets) / 100
    for point in wealth["liability_breakdown"]:
        point["value"] = sum(minor(v["current_value"]) for v in manual
                             if v["kind"] == "liability" and v["category"] == point["category"]
                             and v["effective_included_in_net_worth"]) / 100
    for block, field in (("asset_breakdown", "total_assets"), ("liability_breakdown", "total_liabilities")):
        _check(sum(minor(r["value"]) for r in wealth[block]) == minor(wealth[field]))


def reconcile(attribution, events):
    """Show each leg in its own existing category. Never infer a formal total."""
    def subtotal(kind):
        matched = [minor(row["amount"]) for row in events.values() if row["kind"] == kind]
        return dict(count=len(matched), amount=sum(matched))

    notices = attribution["bank_notices"]
    # Keep the original observation and its coverage badge. If the spending
    # owner later supplies eligible rows, never add SMS totals a second time.
    _check(notices.get("in") == subtotal("EXTERNAL_IN"))
    _check("out" not in notices or notices["out"] == subtotal("EXTERNAL_OUT"))
    notices["out"] = subtotal("EXTERNAL_OUT")
    # The statement owner has no eligible cash flows at this sealed cut.
    # Never sum unposted card authorizations as settled spending.
    _check(not attribution["observations"])
    attribution["observations"]["card"] = subtotal("CARD_PAYMENT")
