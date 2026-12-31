"""Reconcile an observed execution window against a signed, overlapping Flex session."""
import json
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D

from .ibkr_session_cash import _agrees, _dividend_observation
from .sources import number
from .weekly_returns import Row

ZERO = D(0)


def consumes_history(session, query, pending, run, book):
    """All visible fills must already be committed and each must bind to an event."""
    if (query.get("scope") != "current_gateway_visible_executions" or query.get("exec_details_end") is not True
            or query.get("status") != "completed_with_events" or query.get("committed") is not True
            or query.get("persistence_status") != "reconciled"
            or any(query[k] != 0 for k in ("excluded_fx_count", "unprocessed_count", "failed_or_conflict_count"))):
        return False
    from .models import HistoryImport
    from .period_inputs import _opaque
    receipt = session.get(HistoryImport, query["import_id"])
    if (not receipt or receipt.portfolio_id != run.portfolio_id or receipt.account_id != run.account_id
            or receipt.source != "ibkr_recent" or receipt.broker != "ibkr"):
        return False
    proof = json.loads(receipt.evidence_json)
    if proof["account_id"] != run.account_id or proof["broker"] != "ibkr":
        return False
    raw = proof["event_identities"]
    due = [ref for ref, e in pending.items()
           if e.event_at.astimezone(timezone.utc).replace(tzinfo=None) < run.finished_at]
    if (not due or len(due) != query["queried_count"] or len(due) != query["deduplicated_count"]
            or query["existing_count"] < 0 or query["inserted_count"] < 0
            or len(due) != query["existing_count"] + query["inserted_count"]):
        return False
    if (len(raw) != len(due) or any(kind != "EXECUTION" for kind, _ in raw)
            or {_opaque("IBKR", book.account_ref, ident) for _, ident in raw} != set(due)):
        return False
    for ref in due:
        del pending[ref]
    return True


def _reconcile_executions(statement, entry, period, first, last, book, events):
    """Validate the common NY label and its inventory. No principal by residual."""
    from .ibkr_activity_bridge import _bridge, _identity_map

    trades, = statement.findall("Trades")
    transactions, = statement.findall("CashTransactions")
    if (not events or not first.near_boundary or len(transactions) or len(trades) != len(events) or entry.flow
            or any(e.kind != "EXECUTION" or e.direction not in ("BUY", "SELL")
                   or e.currency != "USD" or e.taxes != 0 for e in events)):
        return None
    lines = _bridge(period, first, last, events, book, [statement], False, matched_executions=True)
    if not lines or len(lines) != 2*len(events):
        return None
    inventory = _identity_map(first)
    totals = defaultdict(D)
    day = entry.day.strftime("%Y%m%d")
    for trade in trades:
        if trade.tag != "Trade" or trade.get("tradeDate") != day or trade.get("reportDate") != day:
            return None
        qty = D(number(trade.get("quantity")))
        key = trade.get("conid")
        inventory[key] = inventory.get(key, ZERO) + qty
        if inventory[key] < ZERO:
            return None
        if not inventory[key]:
            del inventory[key]
        totals["netTradesPurchases" if qty > 0 else "netTradesSales"] += D(number(trade.get("proceeds")))
        totals["commissions"] += D(number(trade.get("ibCommission")))
    if inventory != _identity_map(last):
        return None
    closing = {}
    report, = statement.findall("CashReport")
    for leg in report:
        ccy = leg.get("currency")
        if ccy == "BASE_SUMMARY":
            continue
        if (leg.get("fromDate") != day or leg.get("toDate") != day or ccy in closing
                or any(D(number(leg.get(k))) for k in ("dividends", "withholdingTax", "deposits",
                                                       "brokerInterest", "otherFees"))):
            return None
        fields = ("netTradesPurchases", "netTradesSales", "commissions")
        if any(D(number(leg.get(k))) != (totals[k] if ccy == "USD" else ZERO) for k in fields):
            return None
        closing[ccy] = D(number(leg.get("endingCash")))
        if closing[ccy] - D(number(leg.get("startingCash"))) != sum(
                (D(number(leg.get(k))) for k in fields), ZERO):
            return None
    if "USD" not in closing or not _agrees(last.cash, closing):
        return None
    positions, = statement.findall("OpenPositions")
    statement_qty = {}
    for line in positions:
        key = line.get("conid")
        if (line.tag != "OpenPosition" or not key or key in statement_qty
                or line.get("assetCategory") != "STK" or line.get("levelOfDetail") != "SUMMARY"
                or line.get("reportDate") != day or line.get("currency") != "USD"
                or D(number(line.get("multiplier"))) != 1):
            return None
        statement_qty[key] = D(number(line.get("position")))
    return lines if inventory == statement_qty else None


def session_executions(session, pid, folder, owner, period, first, last, entry, events, activity):
    """Only conditional while the later NY session is pending. No second trade or fee booking."""
    from services.broker_sync.models import PositionSnapshotRun as Run
    from .ibkr_activity_bridge import _pending_cash_runs, _statement, _identity_map

    statement = _statement(folder, owner, entry)
    lines = _reconcile_executions(statement, entry, period, first, last, owner[1], events)
    if not lines:
        return None
    observed = _pending_cash_runs(session, pid, owner[0], period, first, last, executions=events, book=owner[1])
    if not observed:
        return None
    marks, proofs = observed
    accrual = _dividend_observation(session.get(Run, first.run_id))
    for point in [*marks, last]:
        at = datetime.fromisoformat(point.observed_at).replace(tzinfo=timezone.utc)
        cash = defaultdict(D, first.cash)
        inventory = dict(first.positions)
        for fact in events:
            if fact.event_at == at:
                return None
            if fact.event_at < at:
                delta = fact.quantity if fact.direction == "BUY" else -fact.quantity
                inventory[fact.instrument_ref] = inventory.get(fact.instrument_ref, ZERO) + delta
                if inventory[fact.instrument_ref] < ZERO:
                    return None
                if not inventory[fact.instrument_ref]:
                    del inventory[fact.instrument_ref]
                cash[fact.currency] += fact.native_amount - fact.commission
        _identity_map(point)
        if (point.positions != inventory or not _agrees(point.cash, cash)
                or _dividend_observation(session.get(Run, point.run_id)) != accrual):
            return None
        for key in inventory:
            held = point.mark.instruments[key]
            expected = first.mark.instruments.get(key) or last.mark.instruments[key]
            if (held.identity, held.currency) != (expected.identity, expected.currency):
                return None
        proofs.update(point.mark.evidence_refs)
    refs = tuple(sorted({entry.sha, *proofs, *first.mark.evidence_refs, *(e.event_ref for e in events)}))
    if activity is not None:
        activity.update(entries=lines, principal=[], unresolved=[], evidence_refs=list(refs),
                        qualification="CASH_CHECK_ONLY_NOT_ADDITIONAL_PNL")
    return Row("IBKR", first.mark.amount, last.mark.amount, (),
               "北京近界账户净值观察，按实际时钟与原始结单、成交、手续费、各次原币现金及持仓核对；纽约末段未出，假设无未见抵销本金，估值时钟待证",
               refs, ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF",
                      "MATCHED_FLEX_EXECUTIONS_AND_NATIVE_CASH_CHECKPOINTS", "NY_ACTIVITY_PENDING",
                      "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED"), principal_reconciled=False)
