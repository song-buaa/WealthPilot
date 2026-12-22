"""Read an explicitly approved, owner-bound historical IBKR scenario input."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from .broker_reference import _read
from .weekly_returns import DAY, Row, boundary, returns


def location(folder, owner_digest, day):
    return Path(folder) / f'ibkr-bjt-scenario-evidence-{owner_digest}-{day.isoformat()}.json'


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
    if (evidence['portfolio_id']!=book.portfolio_id or evidence['account_ref']!=book.account_ref
            or evidence['owner_digest']!=book.owner_digest or date.fromisoformat(evidence['day'])!=period.start):
        raise ValueError('IBKR_SCENARIO_OWNER_MISMATCH')
    baseline = date.fromisoformat(evidence['baseline_market_date'])
    if not period.start-4*DAY <= baseline < period.start or not any(
            d.day==baseline and d.sha==evidence['baseline_flex_sha'] for d in book.daily):
        raise ValueError('IBKR_SCENARIO_BASELINE_UNVERIFIED')
    refs = tuple(sorted(set(evidence['source_evidence_refs'])))
    if not refs or evidence['baseline_flex_sha'] not in refs:
        raise ValueError('IBKR_SCENARIO_EVIDENCE_MISSING')
    bank, = [e for e in events if e.event_ref==evidence['bank_event_ref']]
    currency = evidence['transfer_currency']
    principal = Decimal(evidence['transfer_amount'])
    if (bank.source_type!='HSBC_ONE' or bank.account_ref!='wealth:7' or bank.kind!='CASH_TRANSFER'
            or bank.quality!='FACT' or bank.transfer_scope!='UNKNOWN' or bank.business_date!=period.start
            or bank.currency!=currency or bank.native_amount!=-principal or principal<=0):
        raise ValueError('IBKR_SCENARIO_TRANSFER_UNVERIFIED')
    if any(e.account_ref==book.account_ref and e.kind in ('CASH_TRANSFER','EXTERNAL_CASH','SECURITY_TRANSFER','SCOPE_CHANGE','EXECUTION','FX_CONVERSION')
           for e in events):
        # Later independently verified activity should use the normal return path.
        raise ValueError('IBKR_SCENARIO_NEW_ACTIVITY_REQUIRES_RECONCILIATION')
    opening_cash = {c:Decimal(v) for c,v in evidence['opening_cash'].items()}
    if not opening_cash or any(not v.is_finite() for v in opening_cash.values()):
        raise ValueError('IBKR_SCENARIO_CASH_INVALID')
    accrual = Decimal(evidence['opening_net_accrual_usd'])
    if not accrual.is_finite():
        raise ValueError('IBKR_SCENARIO_ACCRUAL_INVALID')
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
        opening_security+=qty*before*rates(period.start-DAY,c)
        closing_security+=qty*after*rates(period.end-DAY,c)
    if not identities:
        raise ValueError('IBKR_SCENARIO_POSITION_EMPTY')
    opening=opening_security+sum(v*rates(period.start-DAY,c) for c,v in opening_cash.items())+accrual*rates(period.start-DAY,'USD')
    closing_without=closing_security+sum(v*rates(period.end-DAY,c) for c,v in opening_cash.items())+accrual*rates(period.end-DAY,'USD')
    flow=principal*rates(period.start,currency)
    if flow<=0 or not flow.is_finite():
        raise ValueError('IBKR_SCENARIO_FX_INVALID')
    # Same original amount and actual boundary mark; if the transfer valuation
    # changed between payment and closing, retain that FX difference.
    ending_transfer=principal*rates(period.end-DAY,currency)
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
