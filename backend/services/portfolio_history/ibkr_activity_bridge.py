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
from .weekly_returns import DAY, INVALID, Row, boundary, daily_window, fx, principal, utc

NY = ZoneInfo("America/New_York")


def _statement(folder, owner, entry, *, span=False):
    """Only the exact original activity statement behind the same-account daily row."""
    native, _ = owner
    if entry.flow < 0 or not span and entry.flow != 0:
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
                    "withdrawals", "accountTransfers", "internalTransfers", "paxosTransfers"))
                or not span and D(number(row.get("deposits"))) != 0):
            raise ValueError("IBKR_PRINCIPAL_OR_SCOPE_UNKNOWN")
        currencies.add(currency)
    if "BASE_SUMMARY" not in currencies or len(currencies) < 2:
        raise ValueError("IBKR_CASH_SCOPE_INCOMPLETE")
    # The broker's base-currency translation line is not a cash movement.
    funds, = statement.findall("StmtFunds")
    for line in funds:
        code = line.get("activityCode")
        if line.tag != "StatementOfFundsLine" or not (code in {"SELL", "BUY", "DIV", "FRTAX", "FOREX"}
                or span and code == "DEP"
                or (code == "ADJ" and line.get("activityDescription") == "FX Translations P&L"
                    and line.get("levelOfDetail") == "BaseCurrency")):
            raise ValueError("IBKR_UNEXPLAINED_FUNDS")
    return statement


def _closed_tail(day, last, latest, *, span=False):
    """Only an NY holiday or weekend at an observation with all held venues closed."""
    if (not span and not last.near_boundary) or not last.positions:
        return False
    if day <= latest:
        return False
    # The USD London lines can carry an EBS primary listing in Flex. During
    # a missing label both calendars must close; never infer from US alone.
    venues = {"US": ("XNYS",), "LSE": ("XLON", "XSWX")}
    for symbol in last.positions:
        markets = venues.get(symbol.rpartition(":")[2])
        if not markets:
            return False
        for market in markets:
            close = _previous_close(market, day+DAY)
            if not close or close[0] > latest or (span and market != "XSWX" and close[0] != latest):
                return False
    return True


def _last_statement_before_gap(folder, owner, first, start, end, rows):
    """Fill no business day. Bind the *prior* published close to the opening observation.

    A weekend can itself have a Flex statement, and publication can stop on an
    earlier holiday. Never require a NY label for each calendar day. Conversely
    one missed open venue, an unbound inventory or a cash discrepancy is fatal.
    """
    _, book = owner
    anchor = max((row for row in book.daily if row.day < start), key=lambda r: r.day, default=None)
    if (not anchor or not first.near_boundary or not first.cash
            or sum(row.day == anchor.day for row in book.daily) != 1):
        return None
    identities = _identity_map(first)
    if len(identities) != len(first.mark.instruments):
        return None
    for day in (start, end):
        if day not in rows and not _closed_tail(day, first, anchor.day):
            return None
    statement = _statement(folder, owner, anchor)
    # The anchor is an endpoint check only. Never count any of its prior
    # movements in this BJT window or mistake its broker NAV for the BJT mark.
    balances = dict(first.cash)
    _reconcile_day(statement, anchor, None, identities, balances, {}, book, [], None, {})
    for ccy, value in balances.items():
        signed = first.cash[ccy]
        # Only cent-displayed USD/HKD CashBalance can hide a finer AF remainder.
        # No FX netting. A half-cent tie, another currency, or more precise
        # native observation requires a separate reconciliation.
        if value == signed:
            continue
        if (ccy not in {"USD", "HKD"} or signed != signed.quantize(D(".01"))
                or abs(value - signed) >= D(".005")):
            return None
    return anchor, statement


def _bridge(period, first, last, events, book, statements, closed_tail, *, matched_executions=False):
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
    if (not earlier or not later or set(earlier) != set(positions)
            or (not matched_executions and set(earlier) != set(later))
            or set(later) != set(last.positions)
            or any((earlier[k].identity, earlier[k].currency) != (later[k].identity, later[k].currency)
                   for k in earlier if k in later)):
        return None
    # Only signed, individually verified executions may change the universe.
    identities = {k: v.identity for k, v in {**earlier, **later}.items()}
    if (matched_executions and (len(set(identities.values())) != len(identities) or not all(identities.values())
            or not (set(earlier) ^ set(later)) <= {e.instrument_ref for e in events})):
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
                            e.business_date != stamp.astimezone(BJT).date() or e.instrument_ref not in identities
                            or identities[e.instrument_ref] != item.get("conid")
                            or (earlier.get(e.instrument_ref) or later[e.instrument_ref]).currency != ccy or e.direction not in ("BUY", "SELL")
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
                            or fee > 0 or -fee != e.commission
                            or (gross if matched_executions else abs(gross)) != e.native_amount
                            or e.taxes != 0 or D(number(item.get("taxes"))) != 0
                            or gross+fee != D(number(item.get("netCash")))):
                        return None
                    positions[e.instrument_ref] = positions.get(e.instrument_ref, D(0)) + qty
                    if matched_executions and positions[e.instrument_ref] < 0:
                        return None
                    if matched_executions and not positions[e.instrument_ref]:
                        del positions[e.instrument_ref]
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


def _identity_map(obs):
    held = {}
    for symbol, qty in obs.positions.items():
        lot = obs.mark.instruments[symbol]
        if (not lot.identity or not lot.identity.isdecimal() or lot.identity in held
                or lot.quantity != qty or lot.currency != "USD"):
            raise ValueError("IBKR_POSITION_NOT_BOUND")
        held[lot.identity] = qty
    return held


def _reconcile_day(statement, row, prior_nav, positions, balances, facts, book, lines, period, names,
                   *, confirmed_opening_deposits=None):
    """Reconcile gross native funding, each execution, and daily inventory, not just total NAV."""
    day = statement.get("toDate")
    nav, = statement.findall("ChangeInNAV")
    if (nav.get("currency") != "USD" or nav.get("fromDate") != day or nav.get("toDate") != day
            or D(number(nav.get("endingValue"))) != row.nav
            or D(number(nav.get("depositsWithdrawals"))) != row.flow
            or prior_nav is not None and D(number(nav.get("startingValue"))) != prior_nav):
        raise ValueError("IBKR_DAILY_BREAK")
    funds = [line for line in statement.find("StmtFunds") if line.get("activityCode") == "DEP"]
    if len(funds) != int(row.flow > 0):
        raise ValueError("IBKR_GROSS_FUNDING_COUNT")
    for line in funds:
        if (line.get("levelOfDetail") != "BaseCurrency" or line.get("currency") != "USD"
                or D(number(line.get("amount"))) != row.flow):
            raise ValueError("IBKR_DEPOSIT_CONFLICT")
    opening = dict(balances)
    if confirmed_opening_deposits and prior_nav is not None:
        raise ValueError("IBKR_DUPLICATE_DEPOSIT_LEG")
    deposits = defaultdict(D, confirmed_opening_deposits or {})
    if prior_nav is not None:
        transactions, = statement.findall("CashTransactions")
        trades, = statement.findall("Trades")
        for item in [*transactions, *trades]:
            stamp = datetime.fromisoformat(timestamp(item.get("dateTime"), "America/New_York"))
            bjt_day = stamp.astimezone(BJT).date()
            ccy = item.get("currency")
            if (not boundary(period.start) <= stamp < boundary(period.end)
                    or item.get("reportDate") != day or ccy not in balances
                    or not row.day-DAY <= stamp.astimezone(NY).date() <= row.day or not row.day <= bjt_day <= row.day+DAY):
                raise ValueError("IBKR_CLOCK_OR_CURRENCY")
            if item.tag == "Trade":
                raw_id = item.get("ibExecID")
                key = _opaque("IBKR", book.account_ref, raw_id)
                event = facts.pop(key)
                qty, proceeds = D(number(item.get("quantity"))), D(number(item.get("proceeds")))
                gross = -qty * D(number(item.get("tradePrice"), positive=True))
                fee = D(number(item.get("ibCommission")))
                if (not raw_id or event.event_at != stamp or event.business_date != bjt_day
                        or item.get("tradeDate") != day or item.get("buySell") != event.direction
                        or item.get("levelOfDetail") != "EXECUTION" or item.get("transactionType") != "ExchTrade"
                        or item.get("origTradeID") not in ("", "0", None)
                        or item.get("ibCommissionCurrency") != event.commission_currency or event.currency != ccy
                        or event.quantity != abs(qty) or not qty or event.direction != ("BUY" if qty > 0 else "SELL")
                        or D(number(item.get("multiplier"))) != 1 or D(number(item.get("taxes"))) != 0
                        or abs(gross) != event.native_amount or abs(gross-proceeds) > D("0.000000001")
                        or fee > 0 or -fee != event.commission):
                    raise ValueError("IBKR_TRADE_CONFLICT")
                if event.kind == "FX_CONVERSION" and item.get("assetCategory") == "CASH":
                    base, quote = item.get("symbol").split(".")
                    if (base == quote or quote != ccy or base not in balances
                            or item.get("ibCommissionCurrency") != ccy or fee or D(number(item.get("netCash")))):
                        raise ValueError("IBKR_FX_CONFLICT")
                    legs = [("FX_BASE", base, qty), ("FX_QUOTE", quote, proceeds)]
                elif event.kind == "EXECUTION" and item.get("assetCategory") == "STK":
                    conid = item.get("conid")
                    if (ccy != "USD" or event.commission_currency != ccy or event.taxes != 0
                            or not conid or conid not in positions or event.instrument_ref != names[conid]
                            or proceeds != gross or proceeds+fee != D(number(item.get("netCash")))):
                        raise ValueError("IBKR_NET_CASH_CONFLICT")
                    positions[conid] += qty
                    legs = [("SALE_CREDIT" if qty < 0 else "BUY_DEBIT", ccy, proceeds), ("FEE", ccy, fee)]
                else:
                    raise ValueError("IBKR_SCOPE")
            elif item.tag == "CashTransaction" and item.get("levelOfDetail") == "DETAIL":
                raw_id = item.get("transactionID")
                if not raw_id:
                    raise ValueError("IBKR_NO_ID")
                value = D(number(item.get("amount")))
                if item.get("type") == "Deposits/Withdrawals":
                    event = facts.pop(_opaque("IBKR", book.account_ref, raw_id))
                    if (event.kind != "EXTERNAL_CASH" or event.direction != "IN" or event.currency != ccy
                            or event.business_date != bjt_day or bjt_day != row.day or event.event_at != stamp
                            or event.native_amount != value or value <= 0):
                        raise ValueError("IBKR_FUNDING_CONFLICT")
                    deposits[ccy] += value
                    balances[ccy] += value
                    continue  # Retain the original signed flow once, never as income.
                kind = {"Dividends": "DIVIDEND", "Withholding Tax": "TAX"}[item.get("type")]
                if not value or (kind == "DIVIDEND") != (value > 0):
                    raise ValueError("IBKR_INCOME_CONFLICT")
                key = _opaque("IBKR", book.account_ref, "cash", raw_id)
                legs = [(kind, ccy, value)]
            else:
                raise ValueError("IBKR_ACTIVITY_UNKNOWN")
            for kind, currency, amount in legs:
                balances[currency] += amount
                lines.append(dict(kind="FX_LEG" if kind.startswith("FX_") else kind,
                                  fx_pair_ref=key if kind.startswith("FX_") else None,
                                  event_ref=f"{key}:{kind}", currency=currency,
                                  amount=str(amount), event_at=stamp.isoformat(), business_date=bjt_day.isoformat()))
    report = {x.get("currency"): x for x in statement.find("CashReport")}
    if (D(number(report.pop("BASE_SUMMARY").get("deposits"))) != row.flow or set(report) != balances.keys()
            or (row.flow > 0) != bool(deposits)):
        raise ValueError("IBKR_CASH_COVERAGE")
    for ccy, item in report.items():
        closing = D(number(item.get("endingCash")))
        if (item.get("fromDate") != day or item.get("toDate") != day
                or D(number(item.get("deposits"))) != deposits[ccy]
                or (prior_nav is not None and (abs(closing-balances[ccy]) > D("0.00000001")
                    or D(number(item.get("startingCash"))) != opening[ccy]))):
            raise ValueError("IBKR_DAILY_CASH_BREAK")
        balances[ccy] = closing
    inventory = {}
    group, = statement.findall("OpenPositions")
    for item in group:
        key = item.get("conid")
        if (item.tag != "OpenPosition" or key in inventory or item.get("levelOfDetail") != "SUMMARY"
                or item.get("assetCategory") != "STK" or item.get("reportDate") != day
                or item.get("currency") != "USD" or D(number(item.get("multiplier"))) != 1):
            raise ValueError("IBKR_HOLDING_UNKNOWN")
        inventory[key] = D(number(item.get("position")))
    if inventory != positions:
        raise ValueError("IBKR_HOLDING_BREAK")


def _session_tail(session, pid, folder, owner, period, first, last, events, proxy, activity):
    """A reconciled NY opening proxy and a new BJT observation across a closed-market tail."""
    from services.broker_sync.snowball.midnight import PUBLICATION_WINDOW
    _, book = owner
    window = daily_window(book, period)
    if (not window or window.period.end >= period.end or not proxy or not proxy.complete
            or any(window.period.end <= x.day < period.end for x in book.daily)
            or first.net_value_certified or not last.near_boundary
            or not first.mark.instruments or not last.mark.instruments
            or first.mark.evidence_refs == last.mark.evidence_refs):
        return None
    opened = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc)
    closed = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc)
    start, end = boundary(period.start), boundary(period.end)
    if (not start-timedelta(hours=4) <= opened < start or not end <= closed < end+PUBLICATION_WINDOW
            or opened.astimezone(NY).date() != start.astimezone(NY).date()
            or closed.astimezone(NY).date() != end.astimezone(NY).date()
            or not _closed_tail(opened.astimezone(NY).date(), first, window.opening_date, span=True)
            or not _closed_tail(closed.astimezone(NY).date(), last, window.closing_date, span=True)):
        return None
    days = sorted((x for x in book.daily if window.opening_date <= x.day < period.end), key=lambda x: x.day)
    if (not days or len({x.day for x in days}) != len(days) or days[-1].day != window.closing_date
            or proxy.evidence_refs != (days[0].sha,) or proxy.amount != window.opening*first.mark.fx_rates["USD"]
            or first.cash.keys() != last.cash.keys()):
        return None
    facts = {e.source_event_id: e for e in events}
    if (len(facts) != len(events) or any(not e.source_event_id or e.source_type != "IBKR" or e.quality != "FACT"
            or e.account_ref != book.account_ref or e.included_in_event_ref or not e.event_at
            or not opened < e.event_at < closed or not start <= e.event_at < end for e in events)):
        return None
    positions, balances, entries = _identity_map(first), dict(first.cash), []
    names = {lot.identity: name for name, lot in first.mark.instruments.items()}
    previous = None
    for row in days:
        statement = _statement(folder, owner, row, span=True)
        _reconcile_day(statement, row, previous, positions, balances, facts, book, entries, period, names)
        if previous is None and any(abs(balances[k]-first.cash[k]) > D(".005") for k in balances):
            return None
        previous = row.nav
    if (facts or positions != _identity_map(last)
            or names != {lot.identity: name for name, lot in last.mark.instruments.items()}
            or any(abs(balances[k]-last.cash[k]) > D(".005") for k in balances)
            or len({i["event_ref"] for i in entries}) != len(entries)):
        return None
    flows = principal(book, window.period, window, lambda day: fx(session, pid, {"IBKR": owner}, day), events)
    refs = tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs, *window.evidence,
                         *(e.event_ref for e in events)}))
    flags = ("NY_OPEN_NAV_PROXY_BJT_NEAR_CLOSE", "NEW_YORK_DAILY_NAV_PROXY",
             "HOLIDAY_TAIL_PRINCIPAL_UNVERIFIED", "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED",
             "NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF", "NATIVE_CASH_AND_QUANTITY_RECONCILED")
    if activity is not None:
        observed = [dict(kind="DEPOSIT", event_ref=e.event_ref, currency=e.currency, amount=str(e.native_amount),
                         event_at=e.event_at.isoformat(), business_date=e.business_date.isoformat())
                    for e in events if e.kind == "EXTERNAL_CASH"]
        activity.update(entries=entries+observed, principal=observed, unresolved=[], evidence_refs=list(refs),
                        qualification="CASH_CHECK_ONLY_NOT_ADDITIONAL_PNL")
    return Row("IBKR", proxy.amount, last.mark.amount, flows,
               "纽约期初日结参考与同户休市持仓现金已核；期末北京日界附近新净值；尾段仅假设无未记本金",
               refs, flags, principal_reconciled=False)


def ibkr_activity_row(session, pid, folder, owner, period, first, last, events, *, activity=None, opening_proxy=None,
                      all_events=None, tiger_book=None, rates=None):
    """Conditional reference only. A missing session is never a zero-flow fact."""
    try:
        account, book = owner
        if (book.source != "IBKR" or book.portfolio_id != pid
                or owner_digest(pid, "IBKR", account, book.account_ref) != book.owner_digest
                or not first or not last or first.run_id == last.run_id
                or not last.net_value_certified or not last.near_boundary):
            return None
        if period.end > period.start+DAY:
            return _session_tail(session, pid, folder, owner, period, first, last, events, opening_proxy, activity)
        if (period.end != period.start+DAY or not first.net_value_certified
                or any(e.kind in ("CASH_TRANSFER", "EXTERNAL_CASH", "SECURITY_TRANSFER", "SCOPE_CHANGE")
                       for e in events)):
            return None
        start = datetime.fromisoformat(first.observed_at).replace(tzinfo=timezone.utc).astimezone(NY).date()
        end = datetime.fromisoformat(last.observed_at).replace(tzinfo=timezone.utc).astimezone(NY).date()
        rows = {x.day: x for x in book.daily if start <= x.day <= end}
        if (start != boundary(period.start).astimezone(NY).date()
                or end != boundary(period.end).astimezone(NY).date()):
            return None
        if end-start != DAY or len(rows) != sum(start <= x.day <= end for x in book.daily):
            return None
        closed_tail = end not in rows
        if events and closed_tail and start in rows and not _closed_tail(end, last, start):
            if any(x.day >= end for x in book.daily):
                return None
            from .ibkr_execution_tail import session_executions
            return session_executions(session, pid, folder, owner, period, first, last, rows[start], events, activity)
        if not events and ((closed_tail and not _closed_tail(end, last, start))
                           or (not closed_tail and
                               (rows[end].flow > 0 or start in rows and rows[start].flow > 0))):
            return _pending_activity(session, pid, folder, owner, period, first, last, rows, start, end,
                                     activity, all_events, tiger_book, rates)
        anchor = None
        if start not in rows:
            if not (utc(period.start) <= datetime.fromisoformat(first.observed_at)
                    and start == boundary(period.start).astimezone(NY).date()
                    and end == boundary(period.end).astimezone(NY).date()):
                return None
            prior = _last_statement_before_gap(folder, owner, first, start, end, rows)
            if prior is None or _identity_map(first).keys() != _identity_map(last).keys():
                return None
            anchor, statement = prior
            reports = [statement]
        else:
            if closed_tail and not _closed_tail(end, last, start):
                return None
            reports = []
        reports.extend(_statement(folder, owner, rows[day]) for day in sorted(rows))
        if anchor:
            rows[anchor.day] = anchor
        lines = _bridge(period, first, last, events, book, reports, closed_tail,
                        matched_executions=bool(events and not closed_tail and set(first.positions) != set(last.positions)))
        if lines is None:
            return None
        flags = ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF",
                 "ORIGINAL_FLEX_ACTIVITY_AND_NATIVE_CASH_QUANTITY_BRIDGE", "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED")
        label = "北京日界附近原生净值观察；纽约原始账单、成交和原币现金持仓勾稽"
        if anchor:
            label += f"；纽约{anchor.day}日结锚定期初原币现金和持仓，休市缺报段仅假设无未记本金；估值行情时钟未核"
            flags += ("PRIOR_FLEX_INVENTORY_AND_CASH_ANCHOR", "HOLIDAY_TAIL_PRINCIPAL_UNVERIFIED",
                      "MARKET_CLOCK_UNVERIFIED")
        elif closed_tail:
            label += "；末日休市日结未到，现金和数量相同，仅假设无未记本金"
            flags += ("HOLIDAY_TAIL_PRINCIPAL_UNVERIFIED",)
        refs = tuple(sorted({*first.mark.evidence_refs, *last.mark.evidence_refs,
                             *(x.sha for x in rows.values()), *(e.event_ref for e in events)}))
        if activity is not None:
            activity.update(entries=lines, principal=[], unresolved=[], evidence_refs=list(refs),
                            qualification="CASH_CHECK_ONLY_NOT_ADDITIONAL_PNL")
        return Row("IBKR", first.mark.amount, last.mark.amount, (), label,
                   refs, flags, principal_reconciled=not closed_tail and anchor is None)
    except INVALID + (ImportError, IndexError):
        return None


def _pending_cash_runs(session, pid, native, period, first, last, *, executions=(), book=None):
    """Read already retained API evidence only. The Gateway scope is narrower than Flex."""
    import json
    from services.broker_sync.models import PositionSnapshotRun as Run
    from .decision_snapshot import _observe
    if (not first.near_boundary or not first.cash or not last.cash
            or (not executions and first.positions != last.positions) or first.mark.evidence_refs == last.mark.evidence_refs
            or first.run_id == last.run_id
            or not first.positions or (not executions and _identity_map(first) != _identity_map(last))
            or not utc(period.start) <= datetime.fromisoformat(first.observed_at)
            or datetime.fromisoformat(last.observed_at) < utc(period.end)):
        return None
    runs = session.query(Run).filter_by(portfolio_id=pid, account_id=native, broker="snowball",
        sync_source="api", status="success").filter(
            Run.finished_at >= datetime.fromisoformat(first.observed_at),
            Run.finished_at <= datetime.fromisoformat(last.observed_at)).order_by(Run.finished_at).limit(33).all()
    if not 3 <= len(runs) <= 32 or (runs[0].id, runs[-1].id) != (first.run_id, last.run_id):
        return None
    from services.broker_sync.snowball.midnight import PUBLICATION_WINDOW
    endpoint_proofs = set()
    marks = []
    pending = {e.source_event_id: e for e in executions}
    for run in runs:
        metadata = json.loads(run.context_json)
        query = metadata["history_query"]
        if query["status"] == "completed_with_events" and pending:
            from .ibkr_execution_tail import consumes_history
            batch = metadata.get("history_import_id")
            if (not isinstance(batch, str) or not batch.strip() or batch != query.get("import_id")
                    or not consumes_history(session, query, pending, run, book)):
                return None
        elif (query["status"] != "completed_empty" or query["scope"] != "current_gateway_visible_executions"
                or query["exec_details_end"] is not True or query["persistence_status"] != "no_events"
                or any(query[k] != 0 for k in ("queried_count", "excluded_fx_count", "unprocessed_count",
                                               "failed_or_conflict_count"))):
            return None
        if run.id in (first.run_id, last.run_id):
            endpoint = first if run.id == first.run_id else last
            # A retained endpoint names a *daily boundary* digest; a separate
            # observation names a Run digest. Re-read and compare the whole
            # same-account observation without replacing either proof.
            day = period.start if run.id == first.run_id else period.end
            proof = sha256(run.context_json.encode()).hexdigest()
            rebuilt = _observe(session, "IBKR", run, day, proof, boundary(day)+PUBLICATION_WINDOW, retained=False)
            if (not rebuilt or not rebuilt.net_value_certified or not rebuilt.near_boundary
                    or rebuilt.observed_at != endpoint.observed_at or rebuilt.positions != endpoint.positions
                    or rebuilt.cash != endpoint.cash or rebuilt.mark.amount != endpoint.mark.amount
                    or rebuilt.mark.instruments != endpoint.mark.instruments
                    or rebuilt.mark.fx_rates != endpoint.mark.fx_rates
                    or f"Run {run.id}" not in endpoint.mark.evidence_refs):
                return None
            endpoint_proofs.add(proof)
            continue
        proof = sha256(run.context_json.encode()).hexdigest()
        mid = _observe(session, "IBKR", run, period.end, proof, None, retained=False)
        if (not mid or not mid.net_value_certified or not utc(period.start) < run.finished_at < utc(period.end)
                or (not executions and _identity_map(mid) != _identity_map(first))):
            return None
        marks.append(mid)
    if pending:
        return None
    return marks, endpoint_proofs


def _pending_activity(session, pid, folder, owner, period, first, last, rows, start, end,
                      activity, all_events, tiger_book, rates):
    """A conditional cash bridge while the final NY session is unpublished.

    Never extrapolate an old NY close. Reconcile all held currencies against
    independent same-account observations and reject any contrary statement.
    """
    from .ibkr_receipt import deposit_leg
    from .ibkr_session_cash import session_cash, check_bookings
    native, book = owner
    confirmation = rows.get(end)
    if not confirmation and any(x.day >= end for x in book.daily):
        return None
    observations = _pending_cash_runs(session, pid, native, period, first, last)
    if not observations:
        return None
    marks, endpoint_proofs = observations
    if not marks:
        return None
    credits, support = [], set()
    if start in rows:
        prior = rows[start]
        statement = _statement(folder, owner, prior, span=True)
        credits, support = session_cash(session, folder, owner, period, statement, prior, first, tiger_book, rates)
    else:
        bridge = _last_statement_before_gap(folder, owner, first, start, start, rows)
        if not bridge:
            return None
        prior, _ = bridge
    # Download may omit a zero currency. Only the signed original report
    # can attest a dropped line; no synthetic opening balance is injected.
    if credits:
        check_bookings(session, first, last, marks, credits)
        changed = set()
    else:
        if (first.cash.keys() != last.cash.keys() or any(r.cash not in (first.cash, last.cash)
                or (i and marks[i-1].cash == last.cash and r.cash != last.cash) for i, r in enumerate(marks))):
            return None
        changed = {c for c in first.cash if last.cash[c] != first.cash[c]}
    flows, principal_legs = (), []
    proofs = {prior.sha, *support, *endpoint_proofs, *first.mark.evidence_refs, *last.mark.evidence_refs,
              *(ref for mark in marks for ref in mark.mark.evidence_refs)}
    flags = ("BROKER_NET_LIQUIDATION_BJT_OBSERVATION", "NEAR_BOUNDARY_OBSERVATION_NOT_EFFECTIVE_AT_CUTOFF",
             "NY_ACTIVITY_PENDING", "GATEWAY_VISIBLE_EXECUTIONS_ONLY",
             "UNOBSERVED_OFFSETTING_MOVEMENTS_NOT_CERTIFIED")
    label = "北京日界附近同户净值、日内及两端原币现金、证券数量及可见成交核对；纽约完整账单待核"
    if confirmation and confirmation.flow == 0:
        from .ibkr_session_cash import verify_released_tail
        verify_released_tail(_statement(folder, owner, confirmation), period, last)
        if changed or not support:
            return None
        proofs.add(confirmation.sha)
        flags = tuple(x for x in flags if x != "NY_ACTIVITY_PENDING") + ("LATE_FLEX_OVERLAP_CONFIRMED",)
        label = label.removesuffix("；纽约完整账单待核") + "；迟到纽约尾段按实际时钟复核，截点后流水未前移"
    elif not changed and confirmation:
        return None
    if not changed and all_events is not None:
        from .tiger_hsbc import _notices
        from .ibkr_hsbc import PAYEE
        if (not tiger_book or any(n["event"]["direction"] == "OUT" and PAYEE.fullmatch(n["counterparty"])
                for n in _notices(session, folder, tiger_book, period.start, period.end))):
            return None  # a potentially in-transit principal requires separate coverage
    if changed:
        if changed != {"HKD"} or all_events is None or rates is None:
            return None
        leg = deposit_leg(session, folder, owner, tiger_book, period, all_events,
                          last.cash["HKD"]-first.cash["HKD"], rates)
        stamp = datetime.fromisoformat(leg["observed_at"]).astimezone(timezone.utc).replace(tzinfo=None)
        if not any(datetime.fromisoformat(r.observed_at) >= stamp and r.cash == last.cash for r in marks):
            return None
        if confirmation:
            from .ibkr_session_cash import recheck_deposit
            recheck_deposit(_statement(folder, owner, confirmation, span=True), confirmation, first, last, owner, leg)
            proofs.add(confirmation.sha)
            flags = tuple(x for x in flags if x != "NY_ACTIVITY_PENDING") + ("LATE_FLEX_NATIVE_DEPOSIT_VERIFIED",)
            label = label.removesuffix("；纽约完整账单待核") + "；迟到纽约账单原币入金复核一致"
        leg["evidence_refs"] = sorted(proofs.union(leg["evidence_refs"]))
        proofs.update(leg["evidence_refs"])
        principal_legs.append(leg)
        flows = ((period.start, D(leg["amount_cny"])),)
        flags += ("DEPOSIT_DATE_ONLY_MIDPOINT_ESTIMATE", "MASKED_RECEIPT_UNIQUE_BANK_CASH_MATCH")
        label += "；同户券商可用通知、银行指定收款方及原币到账观察唯一相符，按日中估算，到账钟未证"
    elif credits:
        flags += ("FLEX_TIMED_CASH_AND_ACCRUAL_RELEASE",)
        label += "；按账单实际时钟勾稽股息、扣税、原币余额和应计转现，不重复计收益"
    else:
        label += "；三次及以上原币现金和持仓一致，未见交易或净流，未认证抵消流水"
    refs = tuple(sorted(proofs))
    if activity is not None:
        activity.update(entries=credits+[dict(kind="DEPOSIT", **{k: item[k] for k in
            ("event_ref", "currency", "amount", "business_date", "event_at")}) for item in principal_legs],
                        principal=principal_legs, unresolved=[], evidence_refs=list(refs),
                        qualification=("FLEX_NATIVE_OVERLAP_COUNTERCHECK" if confirmation and not changed else
                                       "FLEX_DATE_ONLY_COUNTERCHECK" if confirmation else
                                       "VISIBLE_EXECUTIONS_AND_CASH_ONLY_PENDING_FLEX"))
    return Row("IBKR", first.mark.amount, last.mark.amount, flows, label, refs, flags,
               principal_reconciled=False, midpoint_flow_indices=(0,) if flows else ())
