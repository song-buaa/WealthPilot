"""Read-only explanation of frozen decisions. Never replace a result or a gate."""

RECOVERY = {
    'S3_REVIEWED_EVENT_ORIGINAL_REQUIRED': '复核逐件裁决的 SEC 正文、哈希和获取时钟，原件不齐不沿用。',
    'S3_REPRICE_NEW_FILING_REQUIRES_RESEARCH':
        '复核新增申报内容、营业窗口及股份影响；新申报不一定是新财报。',
    'PROFESSIONAL_NEW_DISCLOSURE_REQUIRES_REVIEW': '核对最新定期及临时申报与档案差量。',
    'OPERATING_BRIDGE_OWNER_EPS_REQUIRED': '由财务来源方确认最新发布和连续四季上市单位 EPS，再核经营窗口。',
    'S3_QUALITY_DISCLOSURE_NOT_QUALIFIED': '核对申报编号、正文身份、内容哈希及可知时钟。',
    'KNOWN_CAPITAL_STRUCTURE_CHANGE_REQUIRES_ENTITLEMENT_BRIDGE': '复核分派、优先权、远期交收及上市股东权益。',
    'GOOG_CLASS_C_ORDINARY_ECONOMIC_BRIDGE_UNQUALIFIED': '核对 C 类上市报价、股份转换及普通股价值桥。',
    'POST_IPO_CLASS_A_DILUTION_AND_RECOVERY_CASH_FLOW_UNQUALIFIED': '核对上市 A 类专用报价、备考股本及现金义务。',
    'S3_REPRICE_REVIEW_WINDOW_EXPIRED': '重新专业复核原档案，不能延长原有效期。',
}


def explain(result, *, child=False, root=None):
    context = result.get('professional_qualification') or {}
    quality = result.get('quality_dossier') or {}
    rows = []
    for card in result['cards']:
        symbol = card['symbol']
        scope = card.get('holder_return_scope') or 'UNKNOWN'
        reason = card.get('failure_reason')
        qualified = bool(card.get('scenarios'))
        proof = (quality.get(symbol) or {}).get('reason')
        owner = (context.get('failures') or {}).get(symbol)
        receipt = (context.get('current_financial_qualification') or {}).get(symbol, {}).get('receipt') or {}
        codes = [] if qualified else list(dict.fromkeys(
            code for code in (reason, proof, owner, card.get('listed_eps_blocker'), card.get('source_failure')) if code))
        event = None
        if not qualified and not child:
            event = frozen_event(root, symbol, (quality.get(symbol) or {}).get('reviewed_at'), result.get('decision_at'))
        steps = [RECOVERY[c] for c in codes if c in RECOVERY]
        if qualified:
            steps = [card.get('holder_return_scope_reason') or '保留原经济范围、假设与风险限制。']
        elif not steps:
            steps = ['按原拒绝项核对来源、时钟及适用方法，缺证继续保留。']
        if event:
            steps.append(f"档案后索引事件 {event['form']} {event['accession']}，实质影响待复核。")
        rows.append(dict(symbol=symbol, index_event=event, scope=scope if qualified else 'UNKNOWN',
                         basis='FIXED_ENDPOINT_PARENT_OR_REFRESH' if child else 'ORIGINAL_RESEARCH',
                         reasons=codes, recovery=steps,
                         pending_latest_release=receipt.get('pending_latest_release'),
                         missing_flow_or_eps_periods=receipt.get('missing_periods'),
                         missing_eps_periods=receipt.get('eps_missing_periods')))
    return dict(version='s3.qualification-view.v1', rows=rows)


def frozen_event(root, symbol, review_at, decision_at):
    """Secondary diagnostic only. Never infer economic materiality or change eligibility."""
    from backend.services import quality_valuation_research as archive
    from backend.services.s3_relative_value import check_recent_filings, engine
    if not root or not review_at:
        return None
    try:
        manifest = archive._load(root, 'manifest.json')
        rec = manifest['companies'][symbol]['submissions']
        recent = archive._load(root, rec['path'], rec['sha256'])['filings']['recent']
        reviewed = engine.stamp(review_at)
        keys = ('accessionNumber', 'form', 'filingDate', 'acceptanceDateTime')
        for values in zip(*(recent[key] for key in keys), strict=True):
            try:
                check_recent_filings({k:[v] for k,v in zip(keys,values)}, reviewed)
            except ValueError as exc:
                if str(exc) != 'S3_REPRICE_NEW_FILING_REQUIRES_RESEARCH':
                    return None
                if not engine.stamp(values[3]) <= engine.stamp(rec['fetched_at']) <= engine.stamp(decision_at):
                    return None
                return dict(accession=values[0],form=values[1],filed=values[2],accepted_at=values[3],
                            reviewed_at=review_at,submissions_sha256=rec['sha256'],
                            interpretation='INDEX_ONLY_MATERIALITY_NOT_ASSESSED')
    except (KeyError, ValueError, OSError, TypeError, AttributeError):
        return None
    return None


def phase2_view(response):
    """Label only native Professional receipts, never the common five-year view."""
    result = response['professional_result']
    native = [row['native_professional'] for row in result['cards'] if row.get('native_professional')]
    if native:
        reference = result.get('native_professional_reference') or {}
        view = explain({'cards':native}, child=bool(reference.get('parent_artifact_id')))
        result['native_qualification_view'] = dict(view, reference=reference,
            scope='NATIVE_PROFESSIONAL_ONLY_NOT_COMMON_FIVE_YEAR')
    return response
