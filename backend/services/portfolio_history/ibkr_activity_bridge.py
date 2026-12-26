"""Decision-only IBKR daily cash reconciliation. Never publish or infer a principal event."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
from zoneinfo import ZoneInfo

from services.broker_sync.snowball.flex_client import parse_xml
from .broker_reference import _read
from .daily_state import BJT
from .period_close import _previous_close
from .period_estimates import owner_digest
from .period_inputs import _opaque
from .sources import number, timestamp
from .weekly_returns import DAY, INVALID, Row, boundary

NY = ZoneInfo("America/New_York")



def _statement(folder, owner, entry):
    """Only the exact original activity statement behind the same-account daily row."""
    native, _ = owner
    if entry.flow != 0:
        raise ValueError("IBKR_FLOW_REQUIRES_EXPLICIT_BRIDGE")
    body = _read(folder.parent / "data" / "ibkr-flex-private" / (entry.sha + ".xml"))
    if sha256(body).hexdigest() != entry.sha:
        raise ValueError("IBKR_STATEMENT_MISMATCH")
    root = parse_xml(body)
    if root.tag != "FlexQueryResponse" or root.get("type") != "AF":
        raise ValueError("IBKR_STATEMENT_INVALID")
    day = entry.day.strftime("%Y%m%d")
    statement, = [s for s in root.findall("FlexStatements/FlexStatement")
                  if s.get("toDate") == day and s.get("fromDate") == day]
    if (statement.get("accountId") != native
            or any(r.get("accountId", native) != native for r in statement.iter())):
        raise ValueError("IBKR_OWNER_MISMATCH")
    for tag in ("Transfers", "TradeTransfers", "UnsettledTransfers", "CorporateActions"):
        group, = statement.findall(tag)
        if len(group):
            raise ValueError("IBKR_TRANSFER_OR_ACTION")
    # Check gross legs as well as net funding; an offsetting pair isn't no activity.
    report, = statement.findall("CashReport")
    currencies = set()
    for row in report:
        currency = row.get("currency")
        if (row.tag != "CashReportCurrency" or not currency or currency in currencies
                or any(D(number(row.get(field))) != 0 for field in (
                    "deposits", "withdrawals", "accountTransfers", "internalTransfers", "paxosTransfers"))):
            raise ValueError("IBKR_PRINCIPAL_OR_SCOPE_UNKNOWN")
        currencies.add(currency)
    if "BASE_SUMMARY" not in currencies or len(currencies) < 2:
        raise ValueError("IBKR_CASH_SCOPE_INCOMPLETE")
    # The broker's base-currency translation line is not a cash movement.
    funds, = statement.findall("StmtFunds")
    for line in funds:
        code = line.get("activityCode")
        if line.tag != "StatementOfFundsLine" or not (code in {"SELL", "BUY", "DIV", "FRTAX", "FOREX"}
                or (code == "ADJ" and line.get("activityDescription") == "FX Translations P&L"
                    and line.get("levelOfDetail") == "BaseCurrency")):
            raise ValueError("IBKR_UNEXPLAINED_FUNDS")
    return statement


def _closed_tail(day, last, latest):
    """Only an NY holiday at a near-boundary observation with all held venues closed."""
    if not last.near_boundary or not last.positions or latest != day-DAY:
        return False
    venues = {"US": "XNYS", "LSE": "XLON"}
    for symbol in last.positions:
        venue = venues.get(symbol.rpartition(":")[2])
        if not venue or not _previous_close(venue, day+DAY):
            return False
    return True


def _bridge(period, first, last, events, book, statements, closed_tail):
    # Book dates are NY labels. Only event clocks can assign a leg to the BJT day.
    opened = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc)
    closed = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc)
    opening, closing = boundary(period.start), boundary(period.end)
    from services.broker_sync.snowball.midnight import PUBLICATION_WINDOW
    if (not opening-timedelta(hours=4) <= opened < opening+PUBLICATION_WINDOW
            or not closing <= closed < closing+PUBLICATION_WINDOW
            or not opening < closed or opened >= closed or not last.near_boundary):
        return None
    if any(e.kind != "EXECUTION" or e.quality != "FACT" or not e.source_event_id or
           e.account_ref != book.account_ref or e.source_type != "IBKR" or e.included_in_event_ref
           for e in events):
        return None
    executions = {e.source_event_id: e for e in events}
    if len(executions) != len(events):
        return None
    positions, cash, entries, seen = dict(first.positions), defaultdict(D, first.cash), [], set()
    earlier, later = first.mark.instruments, last.mark.instruments
    if (not earlier or not later or set(earlier) != set(later) or set(earlier) != set(positions)
            or any((earlier[k].identity, earlier[k].currency) != (later[k].identity, later[k].currency)
                   for k in earlier)):
        return None
    for statement in statements:
        for tag, detail in (("Trades", "Trade"), ("CashTransactions", "CashTransaction")):
            group, = statement.findall(tag)
            for item in group:
                if item.tag != detail:
                    return None
                stamp = datetime.fromisoformat(timestamp(item.get("dateTime"), "America/New_York"))
                # Evidence of movements straddling a clock disqualifies this reference.
                if (opening <= stamp < closing) != (opened < stamp <= closed):
                    return None
                if stamp in (opened, closed):
                    return None
                if not opening <= stamp < closing:
                    continue
                ccy = item.get("currency")
                if ccy not in cash or item.get("reportDate") != statement.get("toDate"):
                    return None
                if tag == "Trades":
                    ref = _opaque("IBKR", book.account_ref, item.get("ibExecID"))
                    e = executions.pop(ref, None)
                    if (not item.get("ibExecID") or not e or e.event_at != stamp or e.currency != ccy or
                            e.business_date != stamp.astimezone(BJT).date() or e.instrument_ref not in earlier
                            or earlier[e.instrument_ref].identity != item.get("conid")
                            or earlier[e.instrument_ref].currency != ccy or e.direction not in ("BUY", "SELL")
                            or item.get("buySell") != e.direction or item.get("levelOfDetail") != "EXECUTION"
                            or item.get("assetCategory") != "STK" or item.get("transactionType") != "ExchTrade"
                            or item.get("origTradeID") not in ("", "0", None)
                            or D(number(item.get("multiplier"))) != 1
                            or item.get("ibCommissionCurrency") != ccy or e.commission_currency != ccy):
                        return None
                    qty = D(number(item.get("quantity")))
                    gross = D(number(item.get("proceeds")))
                    fee = D(number(item.get("ibCommission")))
                    if (not qty or abs(qty) != e.quantity or (qty > 0) != (e.direction == "BUY")
                            or -qty*D(number(item.get("tradePrice"), positive=True)) != gross
                            or abs(gross) != e.native_amount or fee > 0 or -fee != e.commission
                            or e.taxes != 0 or D(number(item.get("taxes"))) != 0
                            or gross+fee != D(number(item.get("netCash")))):
                        return None
                    positions[e.instrument_ref] += qty
                    amounts = [("SALE_CREDIT" if gross > 0 else "BUY_DEBIT", gross), ("FEE", fee)]
                else:
                    kind = {"Dividends": "DIVIDEND", "Withholding Tax": "TAX"}.get(item.get("type"))
                    if not kind or not item.get("transactionID") or item.get("levelOfDetail") != "DETAIL":
                        return None
                    ref = _opaque("IBKR", book.account_ref, "cash", item.get("transactionID"))
                    value = D(number(item.get("amount")))
                    if not value or (kind == "DIVIDEND") != (value > 0):
                        return None
                    amounts = [(kind, value)]
                if ref in seen:
                    return None
                seen.add(ref)
                for kind, amount in amounts:
                    cash[ccy] += amount
                    entries.append(dict(kind=kind, event_ref=ref+":"+kind, currency=ccy,
                                        amount=str(amount), event_at=stamp.isoformat(),
                                        business_date=stamp.astimezone(BJT).date().isoformat()))
    if (executions or positions != last.positions or cash.keys() != last.cash.keys()
            or any(abs(last.cash[c]-cash[c]) > D("0.01") for c in cash)):
        return None
    if closed_tail and (entries or first.positions != last.positions or first.cash != last.cash):
        return None
    return entries


def ibkr_activity_row(session, pid, folder, owner, period, first, last, events, *, activity=None):
    """One-day conditional reference only. A missing session is never a zero-flow fact."""
    try:
        account, book = owner
        if (period.end != period.start+DAY or book.source != "IBKR" or book.portfolio_id != pid
                or owner_digest(pid, "IBKR", account, book.account_ref) != book.owner_digest
                or not first or not last or first.run_id == last.run_id
                or not first.net_value_certified or not last.net_value_certified or not last.near_boundary
                or any(e.kind in ("CASH_TRANSFER", "EXTERNAL_CASH", "SECURITY_TRANSFER", "SCOPE_CHANGE")
                       for e in events)):
            return None
        start = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc).astimezone(NY).date()
        end = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc).astimezone(NY).date()
        rows = {x.day: x for x in book.daily if start <= x.day <= end}
        if not rows or end-start != DAY or start not in rows or len(rows) != sum(start <= x.day <= end for x in book.daily):
            return None
        closed_tail = end not in rows
        if closed_tail and not _closed_tail(end, last, max(rows)):
            return None
        reports = [_statement(folder, owner, rows[day]) for day in sorted(rows)]
        lines = _bridge(period, first, last, events, book, reports, closed_tail)
        if lines is None:
            return None
        flags = ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF",
                 "ORIGINAL_FLEX_ACTIVITY_AND_NATIVE_CASH_QUANTITY_BRIDGE", "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED")
        label = "北京日界附近原生净值观察；纽约原始账单、成交和原币现金持仓勾稽"
        if closed_tail:
            label += "；末日休市日结未到，现金和数量相同，仅假设无未记本金"
            flags += ("HOLIDAY_TAIL_PRINCIPAL_UNVERIFIED",)
        refs = tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs,
                             *(x.sha for x in rows.values()), *(e.event_ref for e in events)}))
        if activity is not None:
            activity.update(entries=lines, principal=[], unresolved=[], evidence_refs=list(refs),
                            qualification="CASH_CHECK_ONLY_NOT_ADDITIONAL_PNL")
        return Row("IBKR", first.mark.amount, last.mark.amount, (), label,
                   refs, flags, principal_reconciled=not closed_tail)
    except INVALID + (ImportError,):
        return None
