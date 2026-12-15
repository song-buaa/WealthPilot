"""Pure Phase 2 research calculation over a qualified, clocked input receipt."""
from datetime import date, datetime, timedelta
from math import isfinite
import re

from backend.services import quality_valuation_research as archive, s3_relative_value
from backend.services.market_data.evidence import stamp
from backend.services.s3_phase2.history import historical_risk, coverage
from backend.services.s3_phase2.economics import CASES, CASH, MODES, REINVEST, attribution, bond, etf, returns

VERSION = 's3-phase2.cross-asset.v1'
FUNDS = ('QQQ','VOO','SPMO')
BONDS = ('IB01','CBU3')
US = frozenset(f'{s}:US' for s in ('AAPL','GOOG','MSFT','NVDA','META','BRK.B','TSLA','ANT'))
CHINA = (
    ('PDD:US','PDD:US','TRANSITION_EXIT'),
    ('MEITUAN','3690:HK','TRANSITION_EXIT'),
    ('LI','LI:US','LONG_TERM_OBSERVATION'),
)


def positive(value):
    value = float(value)
    if not isfinite(value) or value <= 0:
        raise ValueError('S3_NON_POSITIVE_INPUT')
    return value


def active_scope(context):
    us = s3_relative_value.policy_pool(context)
    allocation = context['snapshot']['allocation']
    core = sorted(row['symbol'] for row in us['issuers'].values())
    if set(core) != US or set(allocation['etf_internal']) != set(FUNDS):
        raise ValueError('S3_PHASE2_ACTIVE_POLICY_UNSUPPORTED_SCOPE')
    # The three China issuers are approved research identities, not inferred holdings.
    # Verify their policy category and do not silently promote/remove a security.
    clauses = allocation.get('source_clauses', {})
    china_clause = clauses.get('3.3', {}).get('text', '')
    pattern = re.compile(r'(?:美团.{0,16}拼多多|拼多多.{0,16}美团).{0,12}退出')
    if (not pattern.search(china_clause) or not re.search(r'理想汽车.{0,20}降低集中度', china_clause)
            or any(float(allocation['neutral'][key]) <= 0 for key in ('china','gold','btc','ib01','cbu3'))):
        raise ValueError('S3_PHASE2_ACTIVE_POLICY_UNSUPPORTED_SCOPE')
    assets = [dict(id=s, quote_symbol=s, role='STRATEGIC_DIRECT') for s in core]
    assets += [dict(id=s,quote_symbol=q,role=role) for s,q,role in CHINA]
    assets += [dict(id=s,quote_symbol=s+':US',role='STRATEGIC_ETF') for s in FUNDS]
    assets += [dict(id='GOLD',quote_symbol='GLDM:US',role='STRATEGIC_GOLD'),
               dict(id='BTC',quote_symbol='BTC:USD',role='STRATEGIC_BTC_SPOT'),
               dict(id='SPY',quote_symbol='SPY:US',role='EQUITY_REFERENCE')]
    assets += [dict(id=s,quote_symbol=s+':LSE',role='STABLE_BUDGET_REFERENCE') for s in BONDS]
    return dict(reference=us['reference'], effective_at=us['effective_at'], assets=assets, us_direct=us,
                etf_weights=allocation['etf_internal'], neutral=allocation['neutral'])


def price_check(row, symbol, currency, cutoff, *, isin=None):
    if not row or row.get('status') != 'AVAILABLE':
        return 'MARKET_QUOTE_UNAVAILABLE'
    if row.get('symbol') != symbol or row.get('currency') != currency or (isin and row.get('isin') != isin):
        return 'MARKET_QUOTE_IDENTITY_OR_CURRENCY_UNQUALIFIED'
    try:
        positive(row.get('price'))
        fetched = stamp(row.get('fetched_at'))
        day = date.fromisoformat(row['trading_date'])
        timed = stamp(row.get('quote_time'))
        cap = cutoff - timedelta(days=7)
        precision = row.get('time_precision')
        if not fetched or not cap <= fetched <= cutoff or not cap.date() <= day <= fetched.date():
            return 'MARKET_QUOTE_CLOCK_UNQUALIFIED'
        if precision == 'DATE':
            if row.get('quote_time') is not None:
                return 'MARKET_QUOTE_CLOCK_UNQUALIFIED'
        elif precision in ('SECOND','MILLISECOND','UTC_BUCKET_END'):
            if not timed or not cap <= timed <= fetched:
                return 'MARKET_QUOTE_CLOCK_UNQUALIFIED'
        else:
            return 'MARKET_QUOTE_CLOCK_UNQUALIFIED'
    except (KeyError, ValueError, TypeError):
        return 'MARKET_QUOTE_CLOCK_OR_PRICE_UNQUALIFIED'
    if row.get('price_type') != 'CLOSE' or row.get('freshness') != 'RECENT_CLOSE':
        return 'QUALIFIED_COMPLETED_SESSION_CLOSE_REQUIRED'
    return None


def financial_views(inputs, cutoff):
    from backend.services.market_data import evidence, financial_research, l1_valuation, quality_valuation

    result = {}
    for asset,symbol in (('LI','LI:US'),('PDD:US','PDD:US'),('MEITUAN','3690:HK')):
        rows = inputs['official'].get(symbol, [])
        row = inputs['quotes'].get(symbol)
        currency = 'HKD' if symbol.endswith(':HK') else 'USD'
        market = {}
        if not price_check(row,symbol,currency,cutoff):
            market['quote'] = dict(symbol=symbol, current_price=row['price'], currency=currency,
                # The Owner Cash binder matches the completed exchange session date.
                # Exact quote time remains unchanged in the frozen source receipt.
                data_as_of=row['trading_date'], fetched_at=row['fetched_at'],
                source=row['provider'], record_id='phase2-quote:'+archive.digest(row),
                price_basis='close')
        assessment = evidence.assess(market, symbol=symbol, at=cutoff, research=rows,
                                     disclosure_verifier={r['record_id']:r for r in rows}.get)
        financial = financial_research.build_current(assessment)
        assessment['financial_research'] = financial
        result[asset] = dict(official_count=len(rows), issues=assessment['issues'],
                             financial_records=financial['records'], annual=None)
        if asset=='PDD:US':
            # These original server-bound receipts were acquired before T0.
            sources = {k:v|({'original':bytes.fromhex(v['original_hex'])} if 'original_hex' in v else {})
                       for k,v in inputs.get('pdd_value_sources',{}).items()}
            l1_valuation.bind_inputs(assessment, sources)
            owner = quality_valuation.propose_foreign_ads_conditional_research(assessment)
            has_owner_cash = ('owner_cash_model' in owner and
                              all(v['status']=='VERIFIED' for v in assessment['l1_valuation_sources'].values()))
            if has_owner_cash:
                result[asset]['owner_cash'] = owner
            result[asset].update(method='OWNER_CASH', source_qualification=assessment['l1_valuation_sources'],
                                 historical_cash_bridge=financial_research.annual_owner_cash_history(assessment),
                                 excluded_diagnostic_reason=None if has_owner_cash else 'OWNER_CASH_NOT_QUALIFIED')
            if has_owner_cash:
                result[asset]['annual'] = {c:owner['scenarios'][c]['annualized_return'] for c in CASES}
        elif asset=='LI':
            result[asset].update(method='4.2_ADS_RECOVERY', inputs=financial_research.build_valuation_inputs(assessment),
                valuation=quality_valuation.propose_foreign_ads_conditional_research(assessment),
                historical_evidence=dict(scope='HISTORICAL_CONDITIONAL_AND_REFUSAL',decision_at='2026-11-03T03:59:33.703649Z',
                    f08=dict(method='s3-foreign-ads-operating-recovery.v1',status='CONDITIONAL_RESEARCH_ONLY',
                        file='frozen/reuse/LI-F08.json',
                        sha256='b5a4b4770c9060e354ebb3bc7de802ffc57a6f7fa773254cad1e3031167cc3b1'),
                    f13=dict(status='HYPOTHESES_REQUIRED',file='frozen/reuse/LI-F13.json',
                        sha256='e158f9350cf1001d133e9fb8037f5cfdc7476f369a3bf358f594e5061779253e'),
                    interpretation='F08在原研究假设下复算为条件恢复估值，F13保留对当前股本、完整净现金和终值依据的拒绝。'))
        else:
            result[asset].update(method='BOUNDED_OPERATING_EV_RESIDUAL_DIAGNOSTIC',
                blocker='CURRENT_HKEX_SEGMENT_AND_SHAREHOLDER_CASH_BRIDGE_NOT_CONNECTED',
                historical_evidence=dict(scope='HISTORICAL_DIAGNOSTIC_ONLY',method='BOUNDED_OPERATING_EV_RESIDUAL_DIAGNOSTIC',
                    decision_at='2026-12-07T23:11:45.256088Z',artifact='WealthPilot_S3_Phase2_Round3_1_20261208',
                    package_sha256='10ab7da880a175b4934d4b6d33ec84d07266a1ffd1d4638c08f9ad751bbb34a0',
                    interpretation='Q3分部与静态现金桥支持经营价值剩余诊断，五年累计可归属自由现金流没有完整资格。'))
    return result


def fund_parameters(profile, receipt, symbol, cutoff):
    item = receipt['profiles'].get(symbol+':US') or {}
    data = item.get('data') or {}
    at = stamp(item.get('fetched_at'))
    if not at or not cutoff-timedelta(days=7) <= at <= cutoff or item.get('status') not in ('OK','PARTIAL'):
        return None
    try:
        fee = positive(data.get('net_expense_ratio'))
        if fee != profile['approved_fee']:
            raise ValueError('S3_ETF_FEE_CHANGE_REVIEW_REQUIRED')
        if symbol=='QQQ':
            anchor = profile['net_distribution_anchor']
            if not 0 <= (cutoff.date()-date.fromisoformat(anchor['fiscal_end'])).days <= 366:
                return None
            payout = anchor['distribution_usd']/anchor['nav_usd']
            definition = 'DATED_REVIEWED_NET_DISTRIBUTION'
        else:
            payout = positive(data.get('dividend_yield'))
            definition = 'PROVIDER_RATE_NET_BASIS_CONDITION'
        if payout >= 1:
            return None
        return dict(fee=fee,cash_yield=payout,definition=definition)
    except (TypeError,ValueError):
        return None


def market_books(inputs, params, cutoff):
    qs = inputs['quotes']
    fund_inputs = {s:fund_parameters(params['etfs'][s],inputs,s,cutoff) for s in FUNDS}
    def settle(case, stress=None):
        rate_shift = (stress or {}).get('bond_yield_shift',0)
        bonds = {}
        for s in BONDS:
            quote = qs.get(s+':LSE')
            facts = inputs['bonds'].get(s)
            profile = params['bonds'][s]
            issue = price_check(quote,s+':LSE','USD',cutoff,isin=profile['isins'])
            if (not issue and facts and facts['isin']==profile['isins'] and facts['fee']==profile['fee']
                    and stamp(facts['as_of']) <= stamp(facts['fetched_at']) <= cutoff
                    and timedelta(0) <= cutoff-stamp(facts['as_of']) <= timedelta(days=45)):
                bonds[s] = bond(quote['price'],profile|{'ytm':facts['ytm'],'duration':facts['duration']},case,rate_shift)
        reference = [row['total_factor'] for row in bonds['IB01']['rows']] if 'IB01' in bonds else None
        funds = {}
        for s in FUNDS:
            quote, profile = qs.get(s+':US'),params['etfs'][s]
            if price_check(quote,s+':US','USD',cutoff) or not fund_inputs[s]:
                continue
            cash = fund_inputs[s]
            dg,mult,payout = (stress or {}).get('etf',{}).get(s,(0,1,1))
            kwargs = dict(price=quote['price'], growth=profile['growth'][case]+dg,
                multiple=profile['terminal_multiple_ratio'][case]*mult, fee=cash['fee'],
                cash_yield=cash['cash_yield']*payout, reinvestment=reference or [1]*5)
            value = etf(**kwargs)
            if s!='QQQ':
                alternative = etf(**kwargs,cash_is_gross=True)['modes']
                if reference is None:
                    alternative[REINVEST] = None
                value['gross_distribution_definition_sensitivity'] = alternative
            if reference is None:
                value['modes'][REINVEST] = None
            funds[s] = value | {'distribution_definition':cash['definition'],
                                'valuation_status':'CONDITIONAL_ASSUMPTIONS_ONLY'}
        gold = params['gold']
        s = 'gold_real_multiplier'
        gold_multiple = (1+gold['annual_inflation'][case])**5*gold['real_loose_tight_factor'][case]*(stress or {}).get(s,1)
        btc = None
        quote = qs.get('BTC:USD')
        if not price_check(quote,'BTC:USD','USD',cutoff):
            inputs_btc = params['btc']
            value = inputs_btc['cap_usd'][case]*(stress or {}).get('btc_cap_multiplier',1)/inputs_btc['terminal_units']
            btc = dict(price=quote['price'], terminal=value, **returns(quote['price'],value))
        return funds|bonds|{'GOLD':returns(1,gold_multiple),'BTC':btc}

    cases = {c:settle(i) for i,c in enumerate(CASES)}
    stress = {name:settle(1, spec|({'bond_yield_shift':0} if name=='REAL_DISCOUNT_RATE_UP' else {}))
              for name,spec in sorted(params['stress'].items())}
    pairs = []
    for scenario, book in stress.items():
        for i,left in enumerate(FUNDS):
            for right in FUNDS[i+1:]+BONDS:
                for mode in MODES:
                    l,r = ((book.get(s) or {}).get('modes',{}).get(mode) for s in (left,right))
                    if l and r:
                        pairs.append(dict(state=scenario,left=left,right=right,mode=mode,
                                          diff_pp=100*(l['annual']-r['annual'])))
    baseline = cases['base']
    calibrated = {s:dict(growth=baseline[s]['annual_capital_growth'],multiple=baseline[s]['terminal_multiple_ratio'],
                         fee=baseline[s]['fund_fee'],cash_yield=baseline[s]['cash_yield'])
                   for s in FUNDS if s in baseline}
    marks = [r['total_factor'] for r in baseline['IB01']['rows']] if 'IB01' in baseline else None
    guides = {}
    for s,p in calibrated.items():
        guides[s] = {}
        modes = MODES if marks else (CASH,)
        for mode in modes:
            flat = etf(1,**(p|{'multiple':1}),reinvestment=marks or [1]*5)
            unit = flat['terminal_capital']
            paid = flat['modes'][mode]['terminal_distribution_account']
            guides[s][mode] = dict(
                reverse_multiple_ratio={str(h):((1+h)**5-paid)/unit for h in (0,.05,.1)},
                joint_grid={f"{g}/{m}":etf(1,**(p|{'growth':p['growth']+g,'multiple':p['multiple']*m}),
                                         reinvestment=marks or [1]*5)['modes'][mode]['annual']
                            for g in (-.025,0,.025) for m in (.8,1,1.2)})
    voo_attribution = {other:{mode:attribution(calibrated,marks or [1]*5,'VOO',other,mode)
                                for mode in (MODES if marks else (CASH,))}
                       for other in ('QQQ','SPMO') if other in calibrated and 'VOO' in calibrated}
    return dict(cases=cases, stress=stress, matched_pairs=pairs, etf_guides=guides, voo_attribution=voo_attribution,
                nominal_controls={str(shift):{s:value for s,value in settle(1,{'bond_yield_shift':shift}).items()
                                               if s in BONDS} for shift in (-.01,.01)})


def build(request, policy, inputs, params, decision_at, *, synthetic=False):
    cutoff = stamp(decision_at)
    effective = stamp(policy['effective_at'])
    if not cutoff or not effective or effective>cutoff:
        raise ValueError('S3_PHASE2_POLICY_CLOCK_INVALID')
    books = market_books(inputs,params,cutoff)
    china = financial_views(inputs,cutoff)
    endpoint = s3_relative_value.endpoint(cutoff).isoformat()
    risk = historical_risk(inputs.get('history_observations',{}),cutoff)
    native = inputs.get('fixed_endpoint_professional') or {}
    eligible_native = (native.get('mode') in ('ORIGINAL_FIXED_ENDPOINT','FRESH_OWNER_REQUALIFICATION')
                       and (native.get('verification') or {}).get('verified') is True
                       and stamp(native.get('decision_at')) is not None
                       and stamp(native['decision_at']) <= cutoff)
    native_cards = {c['symbol']:c for c in native.get('cards',[])} if eligible_native else {}
    result = dict(method_version=VERSION, decision_at=cutoff.isoformat(), common_five_year_endpoint=endpoint,
                  policy=policy, books=books, assumption_version=params['version'], history=inputs['history'], historical_risk=risk, status='partial', synthetic=synthetic,
                  costs=inputs['calls'], cards=[], issues=[], purpose=request['purpose'],
                  fixed_endpoint_professional=inputs.get('fixed_endpoint_professional'),
                  fixed_endpoint_status=inputs.get('fixed_endpoint_status'),
                  rankings_authorized=False, execution_authorized=False, order_created=False)
    for asset in policy['assets']:
        s,q = asset['id'],asset['quote_symbol']
        observation = inputs['quotes'].get(q)
        currency = 'HKD' if q.endswith(':HK') else 'USD'
        quote_issue = price_check(observation,q,currency,cutoff,
            isin=params['bonds'].get(s,{}).get('isins'))
        cases = {c:v[s] for c,v in books['cases'].items() if v.get(s) is not None}
        limitation = {
            'GOLD':'NORMALIZED_PURCHASING_POWER_SCENARIO_NO_QUALIFIED_SPOT_ANCHOR',
            'BTC':'USD_COMPLETED_DAY_AND_MARKET_CAP_WHAT_IF',
            'SPY':'REFERENCE_CLOSE_ONLY',
            'PDD:US':'OWNER_CASH_ONLY',
            'LI':'ADS_SHAREHOLDER_BRIDGE_REQUIRED',
            'MEITUAN':'CURRENT_HKEX_SEGMENT_AND_SHAREHOLDER_CASH_BRIDGE_NOT_CONNECTED',
        }.get(s)
        if s in FUNDS and not cases:
            limitation = 'ETF_CLOSE_PROFILE_OR_REVIEWED_FEE_BASIS_UNAVAILABLE'
        if s in BONDS and not cases:
            limitation = inputs.get('bond_issues',{}).get(s,'ISSUER_YTM_DURATION_OR_CLOSE_NOT_QUALIFIED')
        if s in US:
            limitation = 'V11_CHANGED_PRICE_AND_HOLDER_ECONOMICS_NOT_REQUALIFIED'
        if s=='GOLD':
            quote_issue = 'GLDM_IS_VEHICLE_NOT_SPOT'
        if s=='BTC' and not cases:
            limitation = 'BTC_USD_COMPLETED_DAY_UNAVAILABLE'
        risk_windows = {window:summary[q] for window,summary in risk['summaries'].items() if q in summary}
        result['cards'].append(dict(symbol=s, role=asset['role'], rank=None, group=None, ranking_unstable=None,
            rank_reason=limitation or 'RESEARCH_ONLY', quote_issue=quote_issue, observation=observation,
            scenarios={}, current_cases=cases, historical=inputs['history'].get('cards',{}).get(s),
            current_financial=china.get(s), native_professional=native_cards.get(s),
            historical_risk=risk_windows, risk_status=('OBSERVED_WEEKLY_PRICE_HISTORY'
                if risk_windows else risk['source_issues'].get(q,'HISTORICAL_SERIES_NOT_AVAILABLE')),
            profile_observation=inputs['profiles'].get(q)))
        receipt = inputs.get('history_observations',{}).get(q,{})
        if 'attempted' in receipt:
            result['cards'][-1]['history_qualification'] = dict(quote_symbol=q, **coverage(receipt,risk_windows))
    return result
