"""Decision-level principal reconciliation. All output is a read-only estimate."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal as D

from .daily_state import SOURCES, BJT
from .period_performance import _same_currency_transfer_pair
from .period_inputs import _opaque
from .weekly_returns import Row, returns, dietz_details

ZERO = D(0)


def _receipt_route(item, bank):
    """The broker receipt identifies a deposit day. Its arrival time is not the posting clock."""
    refs = item.get("evidence_refs")
    return (item.get("counterparty_route") == "HSBC_ONE"
            and item.get("bank_event_ref") == bank.event_ref
            and bank.source_ref and item.get("bank_source_ref") == bank.source_ref
            and item.get("currency") == bank.currency == "HKD"
            and bank.native_amount < 0 and D(item["amount"]) == -bank.native_amount
            and item.get("business_date") == bank.business_date.isoformat()
            and isinstance(refs, (list, tuple)) and len(refs) > 0
            and all(isinstance(ref, str) and ref for ref in refs))


def verified_route_pairs(session, folder, owners, period, raw, activity):
    """Reuse existing authenticated bank notices and the cash bridge, no imports."""
    from .tiger_hsbc import _notices, PAYER, NOTICE_LAG
    from .ibkr_hsbc import PAYEE
    if "TIGER" not in owners:
        return [], set()
    _, book = owners["TIGER"]
    bank = [e for e in raw.events if e.source_type == "HSBC_ONE" and e.kind == "CASH_TRANSFER"
            and e.quality == "FACT" and e.transfer_ref and e.currency == "HKD"]
    ibkr = [e for e in raw.events if e.source_type == "IBKR" and e.kind in ("EXTERNAL_CASH","CASH_TRANSFER")
            and e.quality == "FACT" and e.currency == "HKD" and e.event_at and e.native_amount is not None
            and e.native_amount > 0]
    proposals, registered_routes = [], set()
    for notice in _notices(session, folder, book, period.start, period.end):
        n = notice["event"]
        bank_matches = [e for e in bank if e.transfer_ref==n["transfer_ref"]
                        and e.native_amount==D(n["native_amount"]) and e.business_date==date.fromisoformat(n["business_date"])]
        if len(bank_matches)!=1:
            continue
        leg, = bank_matches
        if leg.transfer_scope == "INTERNAL":
            continue  # existing authoritative association is handled first
        when = datetime.fromisoformat(n["observed_at"])
        if n["direction"]=="IN" and PAYER.fullmatch(notice["counterparty"]):
            registered_routes.add(leg.event_ref)
            for t in activity.get("TIGER", {}).get("principal", ()):
                clock = datetime.fromisoformat(t["observed_at"])
                if (t.get("counterparty_route")=="HSBC_ONE" and t["currency"]=="HKD"
                    and D(t["amount"]) == -leg.native_amount and t["business_date"]==leg.business_date.isoformat()
                    and abs(when-clock)<=NOTICE_LAG):
                    proposals.append((t["event_ref"],leg.event_ref,
                                      (t["funding_sha256"],t["ledger_sha256"],notice["archive_sha256"])))
        elif n["direction"]=="OUT" and PAYEE.fullmatch(notice["counterparty"]):
            registered_routes.add(leg.event_ref)
            for item in activity.get("IBKR", {}).get("principal", ()):
                if _receipt_route(item, leg):
                    proposals.append((leg.event_ref, item["event_ref"],
                                      (notice["archive_sha256"], *item["evidence_refs"])))
            for e in ibkr:
                if (e.native_amount==-leg.native_amount and e.business_date==leg.business_date
                    and e.event_at.astimezone(BJT).date()==leg.business_date
                    and timedelta()<=e.event_at-when<=timedelta(hours=1)):
                    proposals.append((leg.event_ref,e.event_ref,(notice["archive_sha256"],e.source_ref)))
    counts = defaultdict(int)
    for a,b,_ in proposals:
        counts[a]+=1
        counts[b]+=1
    return [(a,b,refs) for a,b,refs in proposals if counts[a]==counts[b]==1], registered_routes


def _authoritative_pair(a,b):
    if _same_currency_transfer_pair([a,b]):
        return True
    # Different native currencies require actual reciprocal association and
    # explicit, equal-and-opposite CNY economic value with FX provenance.
    return (a.currency is not None and b.currency is not None and a.currency!=b.currency
            and a.kind==b.kind and a.account_ref!=b.account_ref
            and a.matched_transfer_leg_ref==b.event_ref and b.matched_transfer_leg_ref==a.event_ref
            and a.quality==b.quality=="FACT" and a.native_amount is not None and b.native_amount is not None
            and a.native_amount*b.native_amount<0 and a.cny_amount is not None and b.cny_amount is not None
            and a.cny_amount*b.cny_amount<0 and a.cny_amount+b.cny_amount==0
            and (a.currency=="CNY" or a.fx_ref is not None) and (b.currency=="CNY" or b.fx_ref is not None))


def conditional_portfolio(period, rows, raw, rate, activity, bank_facts, route_pairs=(), *, registered_routes=(), diagnostics=None):
    """One evidence-bound six-account estimate, with explicit residual-flow assumptions.

    A provider's account-relative deposit may be internal at portfolio scope.
    Independent native matching takes priority over translated CNY amounts.
    In-transit balances crossing a boundary need a separate qualified valuation.
    """
    def reject(reason):
        if diagnostics is not None:
            diagnostics.append(reason)
        return None

    by_source = {r.source:r for r in rows}
    coverage = {s.source:s.accounts for s in raw.sources}
    if (len(rows)!=len(SOURCES) or set(by_source)!=set(SOURCES) or set(coverage)!=set(SOURCES)
            or any(len(a)!=1 for a in coverage.values()) or any(not r.evidence_refs for r in rows)):
        return reject("SIX_SAME_PERIOD_BOUND_ACCOUNT_ROWS_REQUIRED")
    scope = {s:a[0].account_ref for s,a in coverage.items()}
    for boundary in (raw.opening_boundary,raw.closing_boundary):
        if (not boundary or getattr(boundary.payload,"transit",()) or any(len(s.accounts)!=1 for s in boundary.payload.sources)
                or {s.source:s.accounts[0].account_ref for s in boundary.payload.sources}!=scope):
            return reject("BOUNDARY_ACCOUNT_SCOPE_OR_TRANSIT_UNVERIFIED")
    by_account = {a:s for s,a in scope.items()}
    legs, originals = {}, {}
    def add(ref,source,day,currency,native,cny,kind,certainty):
        if (ref in legs or not day or not period.start<=day<period.end or not currency
                or native is None or cny is None or not native.is_finite() or not cny.is_finite() or native*cny<=0):
            raise ValueError("PRINCIPAL_LEG_UNVERIFIED")
        legs[ref]=dict(source=source,day=day,currency=currency,native=native,cny=cny,kind=kind,certainty=certainty)
    banks = {}
    for source,facts in bank_facts.items():
        detail=facts.get("balance_implied_reference") or {}
        for item in detail.get("observed_flows",facts.get("observed_flows",())):
            if item["event_ref"] in banks:
                return reject("DUPLICATE_BANK_OBSERVATION")
            banks[item["event_ref"]]=(source,item)
    for e in raw.events:
        if e.account_ref not in by_account or e.included_in_event_ref or e.kind not in (
                "CASH_TRANSFER","EXTERNAL_CASH","SECURITY_TRANSFER","SCOPE_CHANGE"):
            continue
        if e.quality!="FACT" or e.kind not in ("CASH_TRANSFER","EXTERNAL_CASH"):
            return reject("PRINCIPAL_FACT_UNVERIFIED")
        source=by_account[e.account_ref]
        bank=banks.get(e.event_ref)
        cny=D(bank[1]["cny_amount"]) if bank and bank[1]["cny_amount"] is not None else e.cny_amount
        if cny is None and e.native_amount is not None and e.currency and e.business_date:
            cny=e.native_amount*rate(e.business_date,e.currency)
        add(e.event_ref,source,e.business_date,e.currency,e.native_amount,cny,e.transfer_scope,"FORMAL_OBSERVATION")
        originals[e.event_ref]=e
    for ref,(source,item) in banks.items():
        if ref in legs:
            continue
        add(ref,source,date.fromisoformat(item["business_date"]),item["currency"],D(item["native_amount"]),
            D(item["cny_amount"]),item.get("transfer_scope"),"BANK_OBSERVATION")
    known_routes=set(registered_routes)
    # A dated deposit attestation is a conditional account leg only. Its
    # midpoint may be consumed once, exclusively against the bound bank debit.
    deposits = set()
    for item in activity.get("IBKR", {}).get("principal", ()):
        if not item.get("bank_event_ref"):
            continue  # Existing Flex activity is already represented by period events.
        bank = originals.get(item.get("bank_event_ref"))
        ref = item["event_ref"]
        if (not bank or bank.source_type != "HSBC_ONE" or bank.kind != "CASH_TRANSFER"
                or not _receipt_route(item, bank) or bank.event_ref not in known_routes
                or not any(a == bank.event_ref and b == ref for a, b, _ in route_pairs)
                or any(e.source_type == "IBKR" for e in originals.values())):
            return reject("BROKER_DEPOSIT_ROUTE_UNVERIFIED")
        deposits.add(ref)
        known_routes.add(ref)
        add(ref, "IBKR", bank.business_date, bank.currency, D(item["amount"]),
            D(item["amount_cny"]), "UNKNOWN", "BROKER_RECEIPT_DATE_ONLY")
    for item in activity.get("TIGER",{}).get("principal",()):
        ref=item["event_ref"]
        day=date.fromisoformat(item["business_date"])
        amount=D(item["amount"])
        ids=[key for key,event in originals.items() if event.source_type=="TIGER"
             and event.source_event_id==_opaque("TIGER",scope["TIGER"],ref)]
        if ids:
            if len(ids)!=1 or (legs[ids[0]]["native"],legs[ids[0]]["day"],legs[ids[0]]["currency"])!=(amount,day,item["currency"]):
                return reject("BROKER_PRINCIPAL_IDENTITY_CONFLICT")
            if item.get("counterparty_route") in scope:
                known_routes.add(ids[0])
            continue
        if item.get("counterparty_route") in scope:
            known_routes.add(ref)
        add(ref,"TIGER",day,item["currency"],amount,amount*rate(day,item["currency"]),
            "UNKNOWN","BOUND_CASH_LEDGER")
    # Each actual principal must be independently tied to a row flow. Only a
    # unique, single-day broker NAV proxy may differ within a bounded FX tolerance.
    used, allocations = set(), {}
    for ref,leg in legs.items():
        r=by_source[leg["source"]]
        candidates=[i for i,(day,value) in enumerate(r.flows) if day==leg["day"] and value==leg["cny"]
                    and (i in r.midpoint_flow_indices) == (ref in deposits) and (r.source,i) not in used]
        if len(candidates)!=1:
            candidates=[i for i,(day,value) in enumerate(r.flows) if day==leg["day"] and value*leg["cny"]>0
                        and i not in r.midpoint_flow_indices and (r.source,i) not in used
                        and abs(value-leg["cny"])<=min(D(30),abs(leg["cny"])*D(".001")+D(".01"))]
            if (len(candidates)!=1 or "NEW_YORK_DAILY_NAV_PROXY" not in r.assumptions
                    or sum(l["source"]==r.source and l["day"]==leg["day"] for l in legs.values())!=1
                    or sum(day==leg["day"] for day,_ in r.flows)!=1):
                return reject("ACCOUNT_PRINCIPAL_AMOUNT_OR_DATE_UNRECONCILED")
        key=(r.source,candidates[0]);used.add(key);allocations[ref]=key
    # Do not substitute row arithmetic for missing principal evidence; a
    # bank-implied midpoint is retained only when its own audited detail exists.
    implied={}
    for source,facts in bank_facts.items():
        detail=facts.get("balance_implied_reference") or {}
        candidate=[(source,i) for i in by_source[source].midpoint_flow_indices if (source,i) not in used]
        if len(candidate)!=len(detail.get("implied_flows",())):
            return reject("BANK_IMPLIED_FLOW_COVERAGE_MISMATCH")
        for key,item in zip(candidate,detail.get("implied_flows",())):
            if by_source[source].flows[key[1]][1]!=D(item["cny_amount"]):
                return reject("BANK_IMPLIED_FLOW_AMOUNT_MISMATCH")
            implied[key]=item
            used.add(key)
    if used!={(r.source,i) for r in rows for i in range(len(r.flows))}:
        return reject("ACCOUNT_FLOW_LACKS_INDEPENDENT_PRINCIPAL_EVIDENCE")
    pairs=[]
    for ref,e in originals.items():
        if e.transfer_scope=="INTERNAL":
            other=originals.get(e.matched_transfer_leg_ref)
            if not other or not e.transfer_ref or e.transfer_ref!=other.transfer_ref or not _authoritative_pair(e,other):
                return reject("MISSING_INTERNAL_COUNTERLEG_OR_TRANSIT")
            if ref<other.event_ref:
                pairs.append((ref,other.event_ref,(),"AUTHORITATIVE_INTERNAL_PAIR"))
    pairs.extend((a,b,refs,"CONDITIONAL_ROUTE_NATIVE_CLOCK_MATCH") for a,b,refs in route_pairs)
    removed, used_refs, matches = set(),set(),[]
    for a,b,refs,kind in pairs:
        if a not in legs or b not in legs or a in used_refs or b in used_refs:
            return reject("INTERNAL_PAIR_DUPLICATE_OR_UNBOUND")
        x,y=legs[a],legs[b]
        if b in deposits:
            kind = "CONDITIONAL_BOUND_RECEIPT_AND_NATIVE_CASH_BRIDGE_DATE_ONLY"
        same_native=x["currency"]==y["currency"] and x["native"]+y["native"]==0
        cross_currency_proven=(kind=="AUTHORITATIVE_INTERNAL_PAIR" and x["currency"]!=y["currency"]
                               and a in originals and b in originals and _authoritative_pair(originals[a],originals[b]))
        if (x["source"]==y["source"] or not (same_native or cross_currency_proven)
                or (kind!="AUTHORITATIVE_INTERNAL_PAIR" and (x["day"]!=y["day"] or not all(refs)))):
            return reject("INTERNAL_NATIVE_PAIR_CONFLICT")
        keys=(allocations[a],allocations[b]);removed.update(keys);used_refs.update((a,b))
        row_translation=sum((by_source[src].flows[i][1] for src,i in keys),ZERO)
        matches.append(dict(legs=[a,b],sources=[x["source"],y["source"]],
                            currency=x["currency"] if same_native else None,currencies=[x["currency"],y["currency"]],
                            dates=[x["day"].isoformat(),y["day"].isoformat()],
                            native_amounts=[str(x["native"]),str(y["native"])],qualification=kind,
                            evidence_refs=list(refs),account_cny_translation_difference=str(row_translation)))
    if known_routes - used_refs:
        return reject("REGISTERED_ROUTE_COUNTERLEG_OR_TRANSIT_UNVERIFIED")
    external, midpoint, flow_evidence = [],[],[]
    by_key={key:ref for ref,key in allocations.items()}
    for r in rows:
        for i,(day,value) in enumerate(r.flows):
            key=(r.source,i)
            if key in removed: continue
            ref=by_key.get(key)
            leg=legs.get(ref)
            if leg and leg["kind"]=="INTERNAL":
                return reject("MISSING_INTERNAL_COUNTERLEG")
            if leg and leg["kind"] == "UNKNOWN" and leg["source"] == "HSBC_ONE":
                return reject("UNVERIFIED_HSBC_COUNTERLEG")
            if leg and any(other not in used_refs and other!=ref
                           and legs[other]["source"]!=r.source and legs[other]["currency"]==leg["currency"]
                           and (legs[other]["day"]==leg["day"] or legs[other]["native"]+leg["native"]==0)
                           and legs[other]["native"]*leg["native"]<0
                           for other in legs):
                # A potential unclassified counter-leg is not external by fiat.
                return reject("AMBIGUOUS_UNCLASSIFIED_COUNTERLEG")
            if i in r.midpoint_flow_indices: midpoint.append(len(external))
            external.append((day,value))
            flow_evidence.append(dict(source=r.source,event_ref=ref,
                qualification="OBSERVED_EXTERNAL" if leg and leg["kind"]=="EXTERNAL" else
                "BALANCE_IMPLIED_EXTERNAL_ASSUMPTION" if key in implied else "UNMATCHED_OBSERVED_FLOW_ASSUMED_EXTERNAL"))
    portfolio=Row("PORTFOLIO",sum(r.opening for r in rows),sum(r.closing for r in rows),tuple(external),
                  "six bound account decision endpoints and native matched legs",midpoint_flow_indices=tuple(midpoint))
    perf=returns([portfolio],period)
    gains=sum((returns([r],period).net_investment_gain.value for r in rows),ZERO)
    return dict(qualification="CONDITIONAL_SIX_SOURCE_MATCHED_PRINCIPAL_ESTIMATE",
                performance=perf.model_dump(mode="json"),dietz=dietz_details([portfolio],period),
                matched_internal_transfers=matches,external_flow_evidence=flow_evidence,
                account_inputs=[dict(source=r.source,opening_cny=str(r.opening),closing_cny=str(r.closing),
                    basis=r.observed,assumptions=list(r.assumptions),evidence_refs=list(r.evidence_refs)) for r in rows],
                account_gain_sum=str(gains),difference_vs_account_gain_sum=str(perf.net_investment_gain.value-gains),
                assumptions=["ACCOUNT_RETURN_ENDPOINT_TIMES_AND_ESTIMATION_ASSUMPTIONS_RETAINED",
                             "UNMATCHED_OBSERVED_OR_IMPLIED_PRINCIPAL_ASSUMED_EXTERNAL",
                             "NO_UNRECORDED_TRANSIT_OR_SCOPE_CHANGE"],
                account_flow_cny_differences=[dict(event_ref=ref,source=src,
                    observed_cny=str(legs[ref]["cny"]),account_used_cny=str(by_source[src].flows[i][1]))
                    for ref,(src,i) in allocations.items() if by_source[src].flows[i][1]!=legs[ref]["cny"]])
