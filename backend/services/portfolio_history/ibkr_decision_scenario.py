"""Read an explicitly approved, owner-bound historical IBKR scenario input."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from .broker_reference import _read
from .weekly_returns import DAY, Row, boundary, returns


def location(folder, owner_digest, day):
    return Path(folder) / f'ibkr-boundary-scenario-{owner_digest}-{day.isoformat()}.json'


def read_scenarios(folder, book, period, rates, events):
    """Never install or refresh evidence here; this is a production read path.

    The evidence is acquired and verified outside this module under explicit
    authority. Source amounts are not posted into PeriodInputs or normal NAV.
    """
    if period.end-period.start != DAY:
        return ()
    envelope = json.loads(_read(location(folder,book.owner_digest,period.start)))
    payload = envelope['payload']
    if not isinstance(payload,str) or sha256(payload.encode()).hexdigest()!=envelope['sha256']:
        raise ValueError('IBKR_SCENARIO_HASH_INVALID')
    evidence = json.loads(payload,parse_float=Decimal)
    if (evidence.get('schema')!='ibkr-boundary-scenario-evidence-v1'
            or evidence.get('qualification')!='CONDITIONAL_SCENARIO_ONLY'
            or not all(evidence['verification'].get(k) is True for k in (
                'bank_event_bound','current_position_quantities_equal','flex_account_bound',
                'opening_boundary_account_bound','read_only','run_and_flex_position_quantities_equal',
                'source_amount_is_observed_not_proven_at_boundary'))
            or evidence['portfolio_id']!=book.portfolio_id or evidence['account_ref']!=book.account_ref
            or evidence['owner_digest']!=book.owner_digest or date.fromisoformat(evidence['day'])!=period.start):
        raise ValueError('IBKR_SCENARIO_OWNER_MISMATCH')
    baseline = date.fromisoformat(evidence['market_date'])
    if not period.start-4*DAY <= baseline < period.start or not any(
            d.day==baseline and d.sha==evidence['baseline_flex_sha'] for d in book.daily):
        raise ValueError('IBKR_SCENARIO_BASELINE_UNVERIFIED')
    refs = tuple(sorted(set(evidence['source_evidence_refs'])))
    if not refs or evidence['baseline_flex_sha'] not in refs or any(
            len(ref)!=64 or any(c not in '0123456789abcdef' for c in ref) for ref in refs):
        raise ValueError('IBKR_SCENARIO_EVIDENCE_MISSING')
    bank, = [e for e in events if e.event_ref==evidence['bank_event_ref']]
    currency = evidence['transfer_currency']
    principal = Decimal(evidence['transfer_amount'])
    if (bank.source_type!='HSBC_ONE' or bank.account_ref!='wealth:7' or bank.kind!='CASH_TRANSFER'
            or bank.quality!='FACT' or bank.transfer_scope!='UNKNOWN' or bank.business_date!=period.start
            or bank.currency!=currency or bank.native_amount!=-principal or principal<=0
            or not ({evidence['bank_receipt_ref'],evidence['bank_receipt_digest']} & set(bank.evidence_refs))):
        raise ValueError('IBKR_SCENARIO_TRANSFER_UNVERIFIED')
    if any(e.account_ref==book.account_ref and e.kind in ('CASH_TRANSFER','EXTERNAL_CASH','SECURITY_TRANSFER','SCOPE_CHANGE','EXECUTION','FX_CONVERSION')
           for e in events):
        # Later independently verified activity should use the normal return path.
        raise ValueError('IBKR_SCENARIO_NEW_ACTIVITY_REQUIRES_RECONCILIATION')
    opening_cash = {c:Decimal(v) for c,v in evidence['opening_cash'].items()}
    if not opening_cash or any(not v.is_finite() for v in opening_cash.values()):
        raise ValueError('IBKR_SCENARIO_CASH_INVALID')
    accrual = Decimal(evidence['opening_net_accrual_usd'])
    nav = {k:Decimal(v) for k,v in evidence['baseline_nav_component_usd'].items()}
    if (not accrual.is_finite() or nav['marginFinancingChargeAccruals'] != 0 or nav['cashShort'] != 0
            or nav['slbDirectSecuritiesBorrowed'] != 0
            or nav['slbCashCollateral'] + nav['slbDirectSecuritiesLent'] != 0
            or nav['interestAccruals']+nav['dividendAccruals'] != accrual
            or abs(nav['total']-nav['cash']-nav['stock']-accrual)>Decimal('0.01')):
        raise ValueError('IBKR_SCENARIO_ACCRUAL_INVALID')
    prior = evidence['earlier_observation']
    later = evidence['latest_observed_balance']
    observed = datetime.fromisoformat(prior['observed_at'])
    earlier_cash = {c:Decimal(v) for c,v in prior['cash'].items()}
    later_cash = {c:Decimal(v) for c,v in later['cash'].items()}
    if (prior['raw_record_sha'] not in refs or later['raw_sha'] not in refs or observed.utcoffset() is None
            or observed < boundary(period.end) or set(earlier_cash)!=set(opening_cash) or set(later_cash)!=set(opening_cash)
            or abs(earlier_cash[currency]-opening_cash[currency]-principal)>Decimal('0.005')
            or later_cash[currency]<earlier_cash[currency]
            or any(abs(earlier_cash[c]-opening_cash[c])>Decimal('0.005') or abs(later_cash[c]-opening_cash[c])>Decimal('0.005')
                   for c in opening_cash if c!=currency)):
        raise ValueError('IBKR_SCENARIO_CASH_CONTINUITY_UNVERIFIED')
    def historical_rate(which,c):
        quote=evidence[which+'_fx'][c]
        day=period.start if which=='opening' else period.end
        stamp=datetime.fromisoformat(quote['fetched_at']); valued=date.fromisoformat(quote['rate_date'])
        amount=Decimal(quote['rate'])
        if (stamp.utcoffset() is None or stamp>=boundary(day) or not day-7*DAY<=valued<day
                or not amount.is_finite() or amount<=0 or amount!=rates(day-DAY,c)):
            raise ValueError('IBKR_SCENARIO_FX_UNVERIFIED')
        return amount
    opening_security,closing_security, identities = Decimal(0),Decimal(0),set()
    for position in evidence['positions']:
        identity=position['contract_id']; qty=Decimal(position['quantity'])
        before,after=Decimal(position['opening_price']),Decimal(position['closing_price'])
        c=position['currency']
        a=datetime.fromisoformat(position['opening_bar_end']); b=datetime.fromisoformat(position['closing_bar_end'])
        if (identity in identities or not all(v.is_finite() and v>0 for v in (qty,before,after))
                or a.utcoffset() is None or b.utcoffset() is None
                or not boundary(period.start)-4*DAY <= a <= boundary(period.start)
                or not boundary(period.start) < b <= boundary(period.end)):
            raise ValueError('IBKR_SCENARIO_POSITION_INVALID')
        identities.add(identity)
        opening_security+=qty*before*historical_rate('opening',c)
        closing_security+=qty*after*historical_rate('closing',c)
    if not identities or len(identities)!=later['position_count']:
        raise ValueError('IBKR_SCENARIO_POSITION_EMPTY')
    opening=opening_security+sum(v*historical_rate('opening',c) for c,v in opening_cash.items())+accrual*historical_rate('opening','USD')
    closing_without=closing_security+sum(v*historical_rate('closing',c) for c,v in opening_cash.items())+accrual*historical_rate('closing','USD')
    flow=principal*historical_rate('closing',currency)
    if flow<=0 or not flow.is_finite():
        raise ValueError('IBKR_SCENARIO_FX_INVALID')
    # Same original amount and actual boundary mark; if the transfer valuation
    # changed between payment and closing, retain that FX difference.
    ending_transfer=principal*historical_rate('closing',currency)
    assumptions=('UNCHANGED_OBSERVED_SECURITY_QUANTITIES_AND_OTHER_NATIVE_CASH',
                 'OPENING_VERIFIED_NET_ACCRUAL_CARRIED_FORWARD',
                 'NO_OTHER_MATERIAL_FINANCING_OR_UNRECORDED_ACTIVITY_ASSUMED',
                 'IBKR_ARRIVAL_CLOCK_UNVERIFIED')
    result=[]
    for state in ('ARRIVED_BEFORE_CUTOFF','IN_TRANSIT_AT_CUTOFF'):
        arrived=state=='ARRIVED_BEFORE_CUTOFF'
        row=Row('IBKR',opening,closing_without+(ending_transfer if arrived else Decimal(0)),
                ((period.start,flow),) if arrived else (),
                '历史完整持仓价格与原币现金、应计持平近似；到账时点两情景',
                (*refs,envelope['sha256']),assumptions,midpoint_flow_indices=(0,) if arrived else ())
        result.append((row,{'bank_event_ref':bank.event_ref,'state':state,'amount_cny':flow,
                            'closing_transit_value':ending_transfer if not arrived else Decimal(0)}))
    return tuple(result)
