"""Decision attribution bound to exactly the marks used by the account return.

Unbridged instruments, cash and net asset differences remain explicitly
unallocated. No inferred fee, execution, or balancing instrument is created.
"""
from collections import Counter, defaultdict
from decimal import Decimal as D

from .period_performance import _quantity_delta

ZERO = D(0)
ACTIVITY = {"EXECUTION", "SECURITY_TRANSFER", "SCOPE_CHANGE", "CORPORATE_ACTION", "RECLASSIFICATION"}
INCOME = {"DIVIDEND", "INTEREST", "FINANCING_INTEREST", "FEE", "TAX", "INCOME_TAX"}


def _broker_sales(source, key, currency, activity, ledger, fills):
    """Gross sale legs only, at closing FX. Receipts and bookings are not additional P&L."""
    if not ledger or ledger["unresolved"] or any(e.instrument_ref is None for e in activity):
        return []
    credits = [e for e in ledger["entries"] if e["kind"] == "SALE_CREDIT" and e["currency"] == currency]
    if source == "IBKR":
        # The activity bridge already checked execution id, gross, fee, quantity
        # and contract against Flex. Keep the formal unsigned amount untouched.
        trades = [e for e in activity if e.instrument_ref == key]
        by_ref = Counter((e["event_ref"], D(e["amount"])) for e in credits)
        if not trades or len({e.source_event_id for e in trades}) != len(trades):
            return []
        if any(e.kind != "EXECUTION" or e.quality != "FACT" or e.direction != "SELL"
               or e.quantity_delta is not None or e.currency != currency or not e.quantity or e.quantity <= 0
               or not e.native_amount or e.native_amount <= 0 or not e.source_event_id
               or by_ref[e.source_event_id+":SALE_CREDIT", e.native_amount] != 1 for e in trades):
            return []
        return [(e.event_ref, -e.quantity, e.native_amount) for e in trades]
    if source != "TIGER" or currency != "USD" or any(e.instrument_ref == key for e in activity):
        return []
    # Never synthesize fills from ledger amounts. Require the full multiset of
    # separately verified same-symbol proceeds and the observed position change.
    sales = [(e, item) for e, item in fills if e["instrument_ref"] == key]
    booked = [e for e in credits if (e.get("symbol") or "") + ":US" == key]
    if (not sales or any(e["direction"] != "SELL" or e["currency"] != currency for e, _ in sales)
            or len({e["event_ref"] for e, _ in sales}) != len(sales)
            or len({e["event_ref"] for e in booked}) != len(booked)
            or Counter((e["business_date"], D(item["quote_quantity"])) for e, item in sales)
               != Counter((e["source_business_date"], D(e["amount"])) for e in booked)):
        return []
    return [(e["event_ref"], -D(e["quantity"]), D(item["quote_quantity"])) for e, item in sales]


def aligned_attribution(row, opening, closing, events, *, bank_detail=None, cash_activity=None, bound_fills=(), flexible=None):
    if (opening is None or closing is None or not row.evidence_refs
            or not set(opening.evidence_refs+closing.evidence_refs).issubset(row.evidence_refs)):
        return {"quality": "UNKNOWN", "reason": "RETURN_ENDPOINT_EVIDENCE_NOT_BOUND"}
    if flexible and row.source == "BINANCE_SPOT" and flexible.get("bound_activity") and not flexible.get("um_ledger"):
        # The conversion is already in the account endpoints, not a listed
        # execution. Never allocate its residual to a market price change.
        return {"quality": "UNKNOWN", "reason": "NATIVE_CONVERSION_ATTRIBUTION_UNVERIFIED"}
    # A documented late bank correction may change only the reference opening.
    corrected = (bank_detail or {}).get("corrected_opening_reference")
    if row.opening != (opening.amount if corrected is None else D(corrected)) or row.closing != closing.amount:
        return {"quality": "UNKNOWN", "reason": "RETURN_ENDPOINT_VALUES_DIFFER"}
    gain = row.closing-row.opening-sum((amount for _, amount in row.flows),ZERO)
    if cash_activity and not set(cash_activity.get("evidence_refs", ())).issubset(row.evidence_refs):
        cash_activity = None
    parts, gaps = [], []
    # Receipt totals already include reinvested interest. Separate its
    # valuation from price movements without adding it to the account gain.
    accrual = {}
    derivatives = {}
    if (flexible and row.source == "BINANCE_SPOT"
            and flexible["quantity_bridge"] == "RECONCILED_CONDITIONAL_SCOPE"):
        cash_legs = list(flexible["deposit_legs"])
        if not flexible.get("registered_wallets_consumed"):
            cash_legs.extend(flexible.get("internal_wallet_legs", ()))
        if len(cash_legs) != len(row.flows):
            return {"quality": "UNKNOWN", "reason": "SPOT_FUNDING_NOT_ALIGNED"}
        accrual = {
            asset: sum((D(legs.get(key, "0")) for key in (
                "realtime_delta", "rewards_paid", "bonus_paid", "spot_dividends_paid")), ZERO)
            for asset, legs in flexible["activity"].items()
        }
    start, end = opening.instruments, closing.instruments
    if start is not None and end is not None:
        activity = [e for e in events if e.kind in ACTIVITY and not e.included_in_event_ref]
        for key in sorted(start.keys() | end.keys()):
            a, b = start.get(key), end.get(key)
            trades = [e for e in activity if e.instrument_ref == key]
            # A new underlying need not have a quote at an explicitly
            # empty opening. Recognize only a proved native credit, not a
            # synthetic purchase, mark or contribution from changing prices.
            coin = key.removesuffix(":CRYPTO")
            if (a is None and b is not None and coin in accrual and key.endswith(":CRYPTO")
                    and D(flexible.get("opening", {}).get("inventory", {}).get(coin, "-1")) == ZERO
                    and accrual[coin] == b.quantity > ZERO and b.native_value == b.price*b.quantity
                    and not trades and all(e.instrument_ref is not None for e in activity)):
                value = str(b.native_value*b.fx_rate)
                parts.append(dict(instrument_ref=key, category=b.category, currency=b.currency,
                    opening_quantity="0", closing_quantity=str(b.quantity), opening_price=None,
                    closing_price=str(b.price), opening_fx=None, closing_fx=str(b.fx_rate),
                    opening_price_basis="VERIFIED_EMPTY_NATIVE_INVENTORY", closing_price_basis=b.price_basis,
                    opening_fx_basis="NO_OPENING_BALANCE", closing_fx_basis=b.fx_basis,
                    opening_value="0", closing_value=value, gross_price_contribution="0",
                    fx_contribution="0", quantity_change=str(b.quantity), event_refs=[],
                    reward_quantity=str(b.quantity), reward_contribution=value, covered_contribution=value,
                    proof="FLEXIBLE_NATIVE_QUANTITY_BRIDGE", qualification="CONDITIONAL_NATIVE_REWARDS_ONLY"))
                continue
            # A missing side is never automatically a new purchase or full sale.
            if (a is None or b is None or a.currency != b.currency or a.identity != b.identity
                    or a.category != b.category or any(e.instrument_ref is None for e in activity)):
                gaps.append(key)
                continue
            proceeds, proceeds_cny, delta, buys = ZERO, ZERO, ZERO, ZERO
            sales = _broker_sales(row.source, key, b.currency, activity, cash_activity, bound_fills)
            if sales:
                delta = sum((qty for _, qty, _ in sales), ZERO)
                proceeds = sum((value for _, _, value in sales), ZERO)
                proceeds_cny = proceeds*b.fx_rate
            for trade in ([] if sales else trades):
                units = _quantity_delta(trade)
                # The existing Spot projector may label the BTCUSDT quote USD.
                # Only the owner-bound, already reconciled native inventory can
                # support this alias. No synthetic fill-date CNY fact is created.
                native_pair = bool(accrual and key == "BTC:CRYPTO" and a.currency == "USDT"
                                   and trade.currency in ("USD", "USDT"))
                if (trade.kind != "EXECUTION" or trade.quality != "FACT" or units is None
                        or (trade.currency != a.currency and not native_pair) or trade.native_amount is None
                        or (trade.cny_amount is None and not native_pair) or trade.native_amount*units >= ZERO):
                    break
                delta += units
                proceeds += trade.native_amount
                proceeds_cny += trade.native_amount*b.fx_rate if native_pair else trade.cny_amount
                if units > 0:
                    buys += units*b.price + trade.native_amount
            else:
                reward = accrual.get(key.removesuffix(":CRYPTO"), ZERO) if key.endswith(":CRYPTO") else ZERO
                if a.quantity+delta+reward == b.quantity:
                    gross = (b.native_value-a.native_value+proceeds-reward*b.price)*b.fx_rate
                    fx = a.native_value*(b.fx_rate-a.fx_rate)+proceeds_cny-proceeds*b.fx_rate
                    opening_price_effect=a.quantity*(b.price-a.price)*b.fx_rate
                    execution_quantity_effect=(delta*b.price+proceeds)*b.fx_rate
                    value_rounding=(b.native_value-b.quantity*b.price-a.native_value+a.quantity*a.price)*b.fx_rate
                    category=b.category if b.category not in ("UNKNOWN",None,"") else "UNCLASSIFIED"
                    parts.append(dict(instrument_ref=key, category=category, currency=b.currency,
                        opening_quantity=str(a.quantity), closing_quantity=str(b.quantity),
                        opening_price=str(a.price), closing_price=str(b.price),
                        opening_fx=str(a.fx_rate), closing_fx=str(b.fx_rate),
                        opening_price_basis=a.price_basis, closing_price_basis=b.price_basis,
                        opening_fx_basis=a.fx_basis, closing_fx_basis=b.fx_basis,
                        opening_value=str(a.native_value*a.fx_rate), closing_value=str(b.native_value*b.fx_rate),
                        gross_price_contribution=str(gross), fx_contribution=str(fx),
                        opening_quantity_price_effect=str(opening_price_effect),
                        execution_quantity_effect=str(execution_quantity_effect),
                        market_value_rounding_effect=str(value_rounding), new_buy_price_effect=str(buys*b.fx_rate),
                        quantity_change=str(delta+reward), signed_execution_proceeds_native=str(proceeds),
                        covered_contribution=str(gross+fx+reward*b.price*b.fx_rate),
                        proof="BROKER_SALES_AT_CLOSING_FX" if sales else
                              "EXECUTION_QUANTITY_BRIDGE" if trades else "UNCHANGED_INVENTORY",
                        event_refs=[ref for ref, _, _ in sales] or [e.event_ref for e in trades], qualification="CONDITIONAL_PRICE_AND_FX_ONLY"))
                    if accrual and trades:
                        parts[-1]["execution_fx_basis"] = "NATIVE_USDT_LEGS_AT_CLOSING_REFERENCE_FX"
                    if reward:
                        parts[-1].update(proof="FLEXIBLE_NATIVE_QUANTITY_BRIDGE",
                                         reward_quantity=str(reward),
                                         reward_contribution=str(reward*b.price*b.fx_rate),
                                         qualification="CONDITIONAL_PRICE_FX_AND_NATIVE_REWARDS")
                    continue
            gaps.append(key)
    elif opening.instruments is not None or closing.instruments is not None:
        gaps.append("INCOMPLETE_INSTRUMENT_ENDPOINT")
    cash_fx, booked_income, conversion_effect = None, [], None
    if bank_detail and bank_detail.get("fx_gain_cny") is not None:
        # Bank model derives FX from signed native balances and actual/explicitly
        # assumed flows, with PO-approved ordinary native interest approximation.
        cash_fx = D(bank_detail["fx_gain_cny"])
    elif (opening.native_balances is not None and closing.native_balances is not None
          and opening.fx_rates is not None and closing.fx_rates is not None):
        currencies = opening.native_balances.keys() | closing.native_balances.keys()
        if currencies <= opening.fx_rates.keys() and currencies <= closing.fx_rates.keys():
            # For unchanged native cash, no-flow cash FX is directly observable.
            if not row.flows and opening.native_balances == closing.native_balances:
                cash_fx = sum((opening.native_balances[c]*(closing.fx_rates[c]-opening.fx_rates[c])
                               for c in currencies),ZERO)
            elif cash_activity is not None and not cash_activity["unresolved"]:
                legs = cash_activity["principal"]
                entries = cash_activity["entries"]
                if (len(legs) == len(row.flows) and all(e["currency"] in currencies for e in entries)
                        and all(closing.native_balances.get(c,ZERO)-opening.native_balances.get(c,ZERO)
                                == sum((D(e["amount"]) for e in entries if e["currency"]==c),ZERO)
                                for c in currencies)):
                    # All known non-principal bookings are valued at closing FX
                    # consistently with the security mark convention. The
                    # principal translation uses the actual account-return inputs.
                    cash_fx = (sum((opening.native_balances.get(c,ZERO)*(closing.fx_rates[c]-opening.fx_rates[c])
                                    for c in currencies),ZERO)
                               +sum((D(e["amount"])*closing.fx_rates[e["currency"]] for e in legs),ZERO)
                               -sum((amount for _,amount in row.flows),ZERO))
                    booked_income = [dict(event_ref=e["event_ref"],kind=e["kind"],currency=e["currency"],
                        native_amount=str(e["amount"]),cny_amount=str(D(e["amount"])*closing.fx_rates[e["currency"]]),
                        qualification="BOOKED_COMPONENT_AT_CLOSING_REFERENCE_FX")
                        for e in entries if e["kind"] in INCOME]
                    exchanges=[e for e in entries if e["kind"]=="FX_LEG"]
                    if exchanges and all(e.get("fx_pair_ref") for e in exchanges):
                        conversion_effect=sum((D(e["amount"])*closing.fx_rates[e["currency"]]
                                               for e in exchanges),ZERO)
    if accrual:
        # Only the opening cash exposure has a pure FX contribution. Execution,
        # FX and timing differences without separate proof stay in the residual.
        cash_fx = opening.native_balances["USDT"]*(closing.fx_rates["USDT"]-opening.fx_rates["USDT"])
    categories = defaultdict(lambda: ZERO)
    if accrual:
        categories["CASH"] += accrual["USDT"]*closing.fx_rates["USDT"]
        if flexible.get("registered_wallets_consumed"):
            # Both margin endpoints are net of the internal principal leg;
            # unresolved settled movements already deny this estimate.
            margin = D(flexible["closing"]["registered_wallet"]["unrealized_pnl"])
            margin -= D(flexible["opening"]["registered_wallet"]["unrealized_pnl"])
            um = flexible.get("um_ledger")
            if um:
                # Decompose the already marked equity. Do not append these
                # components to account gain or commission events a second time.
                settled = {k: D(um["settled"][k]) for k in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")}
                if (D(um["floating_change"]) != margin or sum(settled.values(), margin) != D(um["native_gain"])
                        or D(um["internal_change"]) != -sum(
                            (D(r["native_amount"]) for r in flexible.get("internal_wallet_legs", [])), ZERO)):
                    return {"quality": "UNKNOWN", "reason": "UM_ATTRIBUTION_UNRECONCILED"}
                derivatives = {k: str(v*closing.fx_rates["USDT"])
                               for k, v in dict(settled, UNREALIZED_CHANGE=margin).items()}
                margin += sum(settled.values(), ZERO)
            categories["OTHER"] += margin*closing.fx_rates["USDT"]
        # Separately receipted transfers across the Spot/Earn mark boundary
        # affect this scope's cash FX only. Earn subscriptions stay internal.
        cash_fx += sum((D(f["native_amount"])*closing.fx_rates["USDT"] for f in cash_legs), ZERO)
        cash_fx -= sum((value for _, value in row.flows), ZERO)
    for item in parts:
        categories[item["category"]] += D(item["covered_contribution"])
    if cash_fx is not None:
        categories["CASH"] += cash_fx
    if booked_income:
        categories["CASH"] += sum((D(e["cny_amount"]) for e in booked_income),ZERO)
    if conversion_effect is not None:
        categories["CASH"] += conversion_effect
    # Only expose separately proven income/charges, never infer their economic
    # attribution from the residual. Formal event data can be viewed independently.
    observed_income = [{"event_ref":e.event_ref, "kind":e.kind, "instrument_ref":e.instrument_ref,
                        "native_amount":str(e.native_amount) if e.native_amount is not None else None,
                        "currency":e.currency, "cny_amount":str(e.cny_amount) if e.cny_amount is not None else None,
                        "qualification":"OBSERVED_ACTIVITY_NOT_ADDED_TO_RETURN_BRIDGE"}
                       for e in events if e.kind in INCOME and not e.included_in_event_ref and e.quality=="FACT"]
    if cash_activity:
        booked_refs={e["event_ref"] for e in booked_income}
        observed_income.extend(dict(e,qualification="BOOKING_OBSERVATION_NOT_ADDED_TO_RETURN_BRIDGE")
                               for e in cash_activity["entries"] if e["kind"] in INCOME and e["event_ref"] not in booked_refs)
    used = {ref for part in parts for ref in part["event_refs"]}
    proof = sorted({e["source_ref"] for e, _ in bound_fills if e["event_ref"] in used})
    explained = sum(categories.values(),ZERO)
    return {"qualification":"SAME_RETURN_ENDPOINT_CONDITIONAL_COMPONENT_BRIDGE", "quality":"PARTIAL",
            "opening_basis":opening.detail,"closing_basis":closing.detail,
            "evidence_refs":list(row.evidence_refs)+proof,"opening_value":str(row.opening),"closing_value":str(row.closing),
            "net_investment_gain":str(gain), "instruments":parts,
            "categories":{k:str(v) for k,v in sorted(categories.items())},
            **({"um_contribution_cny_at_closing_fx": derivatives} if derivatives else {}),
            **({"flexible_cash_reward_contribution": str(accrual["USDT"]*closing.fx_rates["USDT"])}
               if accrual else {}),
            "cash_fx_contribution":str(cash_fx) if cash_fx is not None else None,
            "booked_income_and_charges":booked_income,
            "internal_currency_conversion_contribution":str(conversion_effect) if conversion_effect is not None else None,
            "observed_income_and_charges":observed_income, "uncovered_instruments":gaps,
            "covered_contribution":str(explained),"unexplained_difference":str(gain-explained),
            "residual_qualification":"UNALLOCATED_NOT_AN_ECONOMIC_CAUSE",
            "fx_convention":"OPENING_NATIVE_EXPOSURE_AT_RATE_CHANGE; PRICE_RATE_INTERACTION_AT_CLOSING_FX"}
