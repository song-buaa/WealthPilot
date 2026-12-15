"""Phase 2 entry, using the original atomic research archive."""
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
import json
from tempfile import TemporaryDirectory

from backend.services import quality_valuation_research as archive
from backend.services.s3_phase2 import economics, research, sources

PROFILE = 'research_v2/s3_profiles/phase2-v1.json'
METHOD_FILES = (PROFILE, *(str(p.relative_to(archive.ROOT)) for p in
    (archive.ROOT/'backend/services/s3_phase2').glob('*.py')),
    'backend/services/market_data/evidence.py',
    'backend/services/market_data/financial_research.py',
    'backend/services/market_data/l1_valuation.py',
    'backend/services/market_data/quality_valuation.py',
    'backend/services/s3_relative_value.py')
LABEL = dict(zip(economics.CASES, ('谨慎','基准','乐观')))


def method_hashes():
    return {p:archive.file_hash(archive.ROOT/p) for p in sorted(METHOD_FILES)}


def comparisons(result):
    cards = {c['symbol']:c for c in result['cards']}
    books = result['books']
    def picked(symbols):
        return {symbol:cards[symbol] for symbol in symbols}
    etfs = picked(research.FUNDS)
    china = picked(('LI','PDD:US','MEITUAN'))
    native = result['fixed_endpoint_professional'] or {}
    return dict(
        us_vs_us_etfs=dict(native_artifact=native.get('artifact_id'),
            native_endpoint=native.get('endpoint'), us_common_horizon='NOT_REQUALIFIED',
            difference='UNKNOWN_METHOD_OR_ENDPOINT_NOT_MATCHED',
            etf_holdings={s:dict(as_of=((c.get('profile_observation') or {}).get('data') or {}).get('holdings_as_of'),
                disclosed_count=len(((c.get('profile_observation') or {}).get('data') or {}).get('holdings') or []))
                for s,c in etfs.items()}),
        etfs=dict(attribution=books['voo_attribution'],joint_and_reverse=books['etf_guides']),
        china_vs_us=dict(current_primary={s:c['current_financial']['annual'] for s,c in china.items()},
            comparison='NO_QUALIFIED_COMMON_HORIZON_SHAREHOLDER_SPREAD'),
        gold_vs_btc=dict(basis={'gold':'REAL_PURCHASING_POWER','btc':'USD_MARKET_CAP_WHAT_IF'},
            difference='UNKNOWN_REAL_VS_NOMINAL_AND_DIFFERENT_ECONOMIC_ANCHORS'),
        risk_vs_short_bonds=dict(qualified_pairs=books['matched_pairs'],
            history=result.get('historical_risk',{}).get('pairs',{}).get('3Y',[]),
            nominal_yield_controls=books['nominal_controls']))


FUND_NOTES = {
    'QQQ':'大型成长及科技集中，参考发行人估值及已披露的基金净分派；谨慎情景检验AI资本效率与倍数收缩。',
    'VOO':'对照 FactSet 2026-12-04 盈利资料及 Vanguard 基金估值口径；长期增长向成熟宽基水平收敛，前瞻与过去市盈率分别观察。',
    'SPMO':'基准不预设动量超额收益；动态轮动改变成分、电梯式反转可能同时压低盈利与终值倍数。',
}


def render(result):
    policy = result['policy']['reference']
    comparisons_view = comparisons(result)
    native = result['fixed_endpoint_professional'] or {}
    lines = ['# S3 Phase 2 主动政策范围跨资产研究', '',
        f"决策截止 {result['decision_at']}，共同五年终点 {result['common_five_year_endpoint']}。",
        f"ACTIVE 政策版本 {policy['bundle_version']}（{policy['bundle_id']}）。共16个研究对象与3个参考基准。",
        f"历史 Phase 1 固定终点 {result['history']['original_endpoint']}，独立于本次视图。",
        '美元比较仅限合格同期限条件情景。报告不生成全池排名、政策变更或交易建议。',
        '', '## 共同压力与机会成本', '',
        'ETF现金以0%留存或按同场景IB01滚动。缺合格IB01时，再投资情景保留UNKNOWN。'
        ' 黄金为归一化实际购买力条件，BTC为市值条件，均不与公司权益做精确收益差。',
        f"本次同口径共同压力配对 {len(result['books']['matched_pairs'])} 项。"
        f" 原D10联合敏感性 {result['history']['d10']['count']} 路径仅属历史。",
        f"Professional原终点重估资格 {result.get('fixed_endpoint_status') or '详见独立工件'}。",
        f"来源收据 {json.dumps(result['costs'],sort_keys=True,ensure_ascii=False)}", '',
        '| 场景 | QQQ | VOO | SPMO | IB01 | CBU3 | 黄金购买力 | BTC |',
        '|---|---|---|---|---|---|---|---|']
    for scenario, book in sorted(result['books']['stress'].items()):
        row = []
        for asset in (*research.FUNDS,*research.BONDS,'GOLD','BTC'):
            record = book.get(asset)
            if record and 'modes' in record:
                record = record['modes'][economics.CASH]
            row.append(f"{record['annual']:.2%}" if record else 'UNKNOWN')
        lines.append('| '+' | '.join([scenario,*row])+' |')
    for other, modes in sorted(result['books']['voo_attribution'].items()):
        value = modes[economics.CASH]
        detail = '，'.join(f"{key} {delta*100:+.3f}" for key,delta in
            sorted(value['contributions'].items()))
        lines.append(f"VOO 相对 {other} 的现金留存基准差 {value['advantage']*100:+.3f} 个百分点，分解 {detail}。")
    lines += ['', '共同宏观条件采用0%现金留存列，同口径IB01滚动和配对差保存于机器结果。',
        '', '## 五组核心比较', '',
        '1. 美国核心股与美国ETF。签发M/E留在原历史时钟。独立Professional路径仅按其真实终点和经济范围应用；共同五年美股回报差为UNKNOWN。ETF成分生效日缺失时，发行人重叠无法认证。',
        '2. QQQ、VOO与SPMO。分别检验成长集中、宽基估值和动量反转。机器矩阵保留增长与倍数联动、反向门槛、两种分派累计口径及VOO领先归因。',
        '3. 中国个股与美国风险资产。PDD保持Owner Cash主口径，理想汽车保留ADS现金和股东桥限制，美团保留历史经营价值剩余诊断。缺共同合格股东回报，精确机会成本为UNKNOWN。',
        '4. 黄金与BTC。黄金检验实际购买力及实际利率，BTC检验市值、供给与采用。名义与实际收益差为UNKNOWN。',
        f"5. 风险资产与短债。{len(comparisons_view['risk_vs_short_bonds']['qualified_pairs'])} 项同情景和分派口径差。IB01与CBU3采用各自YTM、久期、费用及相邻期收益率传导，区别于历史价格风险。", '',
        f"Professional独立收据 {native.get('artifact_id') or 'UNKNOWN'}，时点 {native.get('decision_at') or 'UNKNOWN'}，终点 {native.get('endpoint') or 'UNKNOWN'}，方法 {native.get('method') or 'UNKNOWN'}，模式 {native.get('mode') or 'UNKNOWN'}。",
        '', '**历史共同周风险**', '',
        '在配对共同交易日取周末最后观察，周收益不跨缺失周。美元、供应商调整收盘或累积型基金市价代理；回撤为周频，覆盖不足分别保留。']
    for pair in comparisons_view['risk_vs_short_bonds']['history']:
        lines.append(f"- {pair['left']} ／ {pair['right']}，相关性 {pair['correlation']:.3f}，"
                     f"{pair['n']} 个配对周，{pair['first']} 至 {pair['last']}。")
    if not comparisons_view['risk_vs_short_bonds']['history']:
        lines.append('- UNKNOWN，未获得足够合格共同周。')
    lines += ['', '## 19 张资产卡', '']
    for card in result['cards']:
        lines += [f"### {card['symbol']} · {card['role']}", '']
        if status := card.get('history_qualification'):
            lines.append(f"历史日线 {status['quote_symbol']} · {status['status']} · "
                         f"{status['reason'] or '仅历史周风险'}。")
        observation = card['observation']
        if observation:
            lines.append(f"报价 {observation.get('price')} {observation.get('currency','')}，"
                         f"交易日 {observation.get('trading_date')}，观察 {observation.get('quote_time')}，"
                         f"获取 {observation.get('fetched_at')}，来源 {observation.get('provider')}。")
        lines.append(f"当前口径 {card['rank_reason']}。价格资格 {card['quote_issue'] or '研究价格输入可用'}。")
        if card.get('profile_observation'):
            evidence = card['profile_observation']
            data = evidence.get('data') or {}
            lines.append(f"  - ETF资料获取 {evidence.get('fetched_at')}，成分生效日 "
                         f"{data.get('holdings_as_of') or 'UNKNOWN'}，"
                         f"已返回成分 {len(data.get('holdings') or [])}，未披露尾部不得按零计。")
        if card['symbol'] in FUND_NOTES:
            lines.append(f"  - 研究假设档案 {result['assumption_version']}。{FUND_NOTES[card['symbol']]}")
        for case in economics.CASES:
            value = card['current_cases'].get(case)
            if not value:
                continue
            if 'modes' in value:
                cash=[value['modes'][m] for m in economics.MODES]
                values=['UNKNOWN' if not settlement else f"{settlement['annual']:.2%}" for settlement in cash]
                lines.append(f"  - {LABEL[case]} 条件年化（现金留存／IB01滚动）{' / '.join(values)}")
                if card['symbol'] in FUND_NOTES:
                    lines.append(f"    盈利增长 {value['annual_capital_growth']:.2%}，终值倍数相对起点 "
                                 f"{value['terminal_multiple_ratio']:.2f}，费用 {value['fund_fee']:.2%}，"
                                 f"分派锚 {value['cash_yield']:.2%}。")
            else:
                lines.append(f"  - {LABEL[case]} 限定条件年化 {value['annual']:.2%}")
        history = card.get('historical')
        if history:
            cases = history['cases']
            values = ['/ '.join(str(cases[c][k]['annual']) if cases[c][k]['annual'] is not None
                        else cases[c][k]['status'] for k in ('M','E')) for c in economics.CASES]
            lines.append('  - 原签发历史 M/E（三情景，小数）'+'；'.join(values))
        elif card['symbol'] in research.US:
            lines.append('  - 原签发历史可使用S3 v1.1原入口，当前主视图保持UNKNOWN。')
        if card.get('current_financial'):
            f=card['current_financial']
            lines.append(f"  - {f['method']}，原财务源记录 {f['official_count']}，"
                         f"当前完整股东回报 {json.dumps(f['annual'],sort_keys=True) if f['annual'] else 'UNKNOWN'}。")
            if f.get('valuation'):
                view = f['valuation']
                lines.append(f"  - 原4.2方法诊断 {view.get('status')}，缺口 {', '.join(view.get('missing',[])) or '见原口径'}。")
            if f.get('historical_evidence'):
                lines.append('  - 原结论边界 '+f['historical_evidence']['interpretation'])
        professional = card.get('native_professional')
        if professional is not None:
            cases = professional.get('scenarios') or {}
            values = []
            for case in economics.CASES:
                annual = (cases.get(case) or {}).get('annualized_return')
                values.append('UNKNOWN' if annual is None else f'{float(annual):.2%}')
            reason = professional.get('failure_reason') or professional.get('holder_return_scope_reason') or '见原收据'
            lines.append(f"  - 独立Professional条件年化（谨慎／基准／乐观）{' / '.join(values)}。"
                         f"股东经济范围 {professional.get('holder_return_scope') or 'UNKNOWN'}。{reason}。")
        lines.append('  - 历史风险序列资格 '+card['risk_status']+'。')
        for window,row in card['historical_risk'].items():
            lines.append(f"    {window} {row['first']} 至 {row['last']}，{row['n']} 个周观察收益，"
                         f"年化波动 {row['vol']:.2%}，周频最大回撤 {row['drawdown']:.2%}；"
                         f"{row['price_basis']}，{row['coverage']}。")
        lines.append('')
    return '\n'.join(lines).rstrip()+'\n'


def project(bundle,verification):
    payload = bundle['payload']
    result = payload['result']
    text = payload['report']
    cards = []
    for card in result['cards']:
        compact = {k:v for k,v in card.items() if k not in ('current_cases','profile_observation','current_financial')}
        compact['scenarios'] = {
            c:{'annual':value['annual']} if 'annual' in value else
                {m:(r['annual'] if r else None) for m,r in value['modes'].items()}
            for c,value in card['current_cases'].items()}
        if card.get('current_financial'):
            financial = card['current_financial']
            compact['current_financial'] = {k:financial[k] for k in
                ('method','annual','issues','source_qualification','blocker','historical_evidence') if k in financial}
            if financial.get('valuation'):
                compact['current_financial']['owner_diagnostic'] = {k:v for k,v in financial['valuation'].items()
                    if k in ('status','method_version','missing','reverse_equation','limitations')}
        cards.append(compact)
    return dict(synthetic=result['synthetic'],scenario='cross_asset_research',status=result['status'],
                issues=result['issues'],queried_at=result['decision_at'],conclusion=text,
                intent=dict(method='phase2',scope='active_cross_asset',purpose=result['purpose']),
                professional_result=dict(cards=cards,comparisons=result['books']['matched_pairs'],
                    core_comparisons=comparisons(result), historical_risk=result.get('historical_risk',{}),
                    assumption_version=result.get('assumption_version',payload['parameters']['version']),
                    native_professional_reference={k:v for k,v in (result['fixed_endpoint_professional'] or {}).items() if k!='cards'},
                    common_five_year_endpoint=result['common_five_year_endpoint'],
                    history={k:v for k,v in result['history'].items() if k!='cards'},
                    fixed_endpoint_status=result['fixed_endpoint_status'],
                    etf_guides=result['books']['etf_guides'],voo_attribution=result['books']['voo_attribution']),
                evidence=dict(artifact_id=bundle['artifact_id'], report_sha256=sha256(text.encode()).hexdigest(),
                              report_card_count=len(cards), verification=verification, method_files=payload['method_files'],
                              policy_reference=result['policy']['reference'], costs=result['costs']),
                data_quality=dict(maturity='RESEARCH_ONLY'),
                scope=dict(holdings_used=False, phase3_authorized=False), execution_authorized=False,order_created=False)


def read(bundle, *, synthetic):
    payload = bundle['payload']
    if payload['entry_provenance']['synthetic'] != synthetic:
        raise ValueError('S3_ARTIFACT_UNAVAILABLE')
    verified = payload['method_files'] == method_hashes()
    if verified:
        computed = research.build(payload['request'],payload['policy'],payload['inputs'],payload['parameters'],
                                  payload['result']['decision_at'],synthetic=synthetic)
        if archive.digest(computed) != archive.digest(payload['result']) or render(computed)!=payload['report']:
            raise ValueError('S3_PHASE2_RECOMPUTATION_DIFFERENCE')
    return project(bundle,dict(verified=verified,integrity_verified=True,
                               reason=None if verified else 'METHOD_DRIFT_REPLAY_REQUIRES_ORIGINAL_VERSION'))


def start(request, root, portfolio_id, *, synthetic=False, frozen_inputs=None):
    from backend.services.investment_policy.runtime import resolve

    if synthetic != (frozen_inputs is not None):
        raise ValueError('S3_SYNTHETIC_SOURCE_REQUIRED')
    clock_start = sources.utcnow()
    policy = research.active_scope(resolve(portfolio_id))
    with TemporaryDirectory(prefix='.phase2-input-',dir=root) as temp:
        directory = Path(temp)
        inputs = json.loads(Path(frozen_inputs).read_text()) if synthetic else sources.capture(
            root,policy,directory,portfolio_id=portfolio_id,purpose=request.purpose)
        current_policy = research.active_scope(resolve(portfolio_id))
        if current_policy != policy:
            raise ValueError('S3_PHASE2_ACTIVE_POLICY_CHANGED')
        cutoff = sources.utcnow()
        if cutoff<clock_start or cutoff-clock_start>timedelta(minutes=5):
            raise ValueError('S3_PHASE2_CAPTURE_CLOCK_INVALID')
        parameters = json.loads((archive.ROOT/PROFILE).read_text())
        raw = request.model_dump(mode='json')
        outcome = research.build(raw,policy,inputs,parameters,cutoff.isoformat(),synthetic=synthetic)
        report = render(outcome)
        if len(report.encode())>64000 or len(outcome['cards']) != 19:
            raise ValueError('S3_PHASE2_REPORT_CONTRACT_FAILED')
        files = {p.name:p for p in directory.iterdir() if p.is_file()}
        payload = dict(request=raw,policy=policy,inputs=inputs,parameters=parameters,result=outcome,report=report,
            source_files={name:archive.file_hash(file) for name,file in files.items()},
            method_files=method_hashes(),view_hashes=archive.view_hashes(outcome),
            entry_provenance=dict(synthetic=synthetic,phase2=True,capture_started_at=clock_start.isoformat()))
        bundle = dict(artifact_id=archive.digest(payload),payload=payload)
        target = archive.save_bundle(root,bundle,files)
    return read(archive.read_bundle(target/'bundle.json'),synthetic=synthetic)
