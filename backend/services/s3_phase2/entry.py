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


def render(result):
    policy = result['policy']['reference']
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
              '', '## 19 张资产卡', '']
    for card in result['cards']:
        lines += [f"### {card['symbol']} · {card['role']}", '']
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
        for case in economics.CASES:
            value = card['current_cases'].get(case)
            if not value:
                continue
            if 'modes' in value:
                cash=[value['modes'][m] for m in economics.MODES]
                values=['UNKNOWN' if not settlement else f"{settlement['annual']:.2%}" for settlement in cash]
                lines.append(f"  - {LABEL[case]} 条件年化（现金留存／IB01滚动）{' / '.join(values)}")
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
        lines += ['  - 历史风险序列资格 '+card['risk_status']+'。','']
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
                ('method','annual','issues','source_qualification','blocker') if k in financial}
        cards.append(compact)
    return dict(synthetic=result['synthetic'],scenario='cross_asset_research',status=result['status'],
                issues=result['issues'],queried_at=result['decision_at'],conclusion=text,
                intent=dict(method='phase2',scope='active_cross_asset',purpose=result['purpose']),
                professional_result=dict(cards=cards,comparisons=result['books']['matched_pairs'],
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
        inputs = json.loads(Path(frozen_inputs).read_text()) if synthetic else sources.capture(root,policy,directory)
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
