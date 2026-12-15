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


def explain(result, *, child=False, root=None, anchor=None, manifest_sha=None):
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
            event = frozen_event(root, symbol, (quality.get(symbol) or {}).get('reviewed_at'), result.get('decision_at'),
                                 anchor=anchor, manifest_sha=manifest_sha)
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


def _read_json(anchor, folder, name, expected=None):
    """Bind every component to the original archive root, never a resolved subroot."""
    import json
    from hashlib import sha256
    from pathlib import Path
    from backend.services import quality_valuation_research as archive

    name = Path(name)
    relative = folder.relative_to(anchor) / name
    if name.is_absolute() or '..' in relative.parts or anchor.is_symlink():
        raise ValueError('S3_ARCHIVE_INVALID')
    current = anchor
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('S3_ARCHIVE_INVALID')
    data = archive.safe_file(anchor, relative).read_bytes()
    if expected is not None and sha256(data).hexdigest() != expected:
        raise ValueError('SOURCE_HASH_MISMATCH')
    return json.loads(data)


def frozen_event(root, symbol, review_at, decision_at, *, anchor=None, manifest_sha=None):
    """Secondary diagnostic only. Never infer economic materiality or change eligibility."""
    from backend.services.s3_relative_value import check_recent_filings, engine
    if not root or not review_at:
        return None
    try:
        manifest = _read_json(anchor or root, root, 'manifest.json', manifest_sha)
        rec = manifest['companies'][symbol]['submissions']
        recent = _read_json(anchor or root, root, rec['path'], rec['sha256'])['filings']['recent']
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


def _linked(root, identity, response):
    """Check the frozen content address only. No economic replay or new qualification."""
    import re
    from backend.services import quality_valuation_research as store

    if not re.fullmatch('[0-9a-f]{64}', identity):
        raise ValueError
    bundle = _read_json(root, root / identity, 'bundle.json')
    payload = bundle['payload']
    origin = payload['entry_provenance']
    policy = response['evidence']['policy_reference']
    if (bundle['artifact_id'] != identity or store.digest(payload) != identity
            or origin['synthetic'] is not response['synthetic']
            or not policy or origin['policy_pool']['reference'] != policy
            or origin['research_method'] != 'professional'):
        raise ValueError
    return payload


def _diagnostics(root, response, reference):
    from backend.services import quality_valuation_research as store
    from backend.services.market_data.evidence import stamp

    verification = reference['verification']
    identity = reference['artifact_id']
    if (response['evidence']['verification']['verified'] is not True
            or verification['verified'] is not True or verification['artifact_id'] != identity
            or not stamp(reference['decision_at']) <= stamp(response['queried_at'])):
        raise ValueError
    payload = _linked(root, identity, response)
    result = payload['result']
    if (store.digest(result) != verification['result_sha256']
            or result['decision_at'] != reference['decision_at']
            or result['method_version'] != reference['method']):
        raise ValueError
    parent = reference.get('parent_artifact_id')
    child = payload['entry_provenance'].get('operation') == 'price_revaluation'
    if child:
        if (reference['mode'] != 'ORIGINAL_FIXED_ENDPOINT' or parent != payload['parent_artifact_id']
                or result['forecast_endpoint'] != reference['endpoint']):
            raise ValueError
        original = _linked(root, parent, response)
        if (original['entry_provenance']['policy_pool'] != payload['entry_provenance']['policy_pool']
                or store.digest(original['result']) != payload['parent_result_sha256']
                or original['result']['decision_at'] != result['original_decision_at']
                or not stamp(result['original_decision_at']) <= stamp(result['decision_at'])):
            raise ValueError
    elif not parent and reference['mode'] == 'FRESH_OWNER_REQUALIFICATION':
        original = payload
    else:
        raise ValueError
    if (not original.get('professional_context')
            or not original['result']['method_version'].startswith('s3-p2.')
            or original['entry_provenance'].get('operation') == 'price_revaluation'):
        raise ValueError

    def layers(data, fixed=False):
        # Optional index evidence is used only when the original manifest still matches.
        expected = None if fixed else original['source_files'].get('baseline/sources/inputs/manifest.json')
        inputs = root / (parent or identity) / 'sources/baseline/sources/inputs' if expected else None
        rows = explain(data, child=fixed, root=inputs, anchor=root, manifest_sha=expected)['rows']
        financial = (data.get('professional_qualification') or {}).get('current_financial_qualification', {})
        output = {}
        for row, card in zip(rows, data['cards'], strict=True):
            symbol = row['symbol']
            if symbol in output:
                raise ValueError
            row.update({k:card[k] for k in ('profile_reuse_status','research_method_blockers',
                'holder_return_scope_reason','limitations','listed_eps_blocker') if k in card})
            if symbol in financial:
                check = financial[symbol]
                receipt = check.get('receipt') or {}
                bridge = check.get('bridge') or {}
                row['financial'] = dict(latest_period=receipt.get('latest_period'), window=receipt.get('window'),
                    bridge_status=bridge.get('status'), bridge_missing=bridge.get('missing_fields'),
                    eps_ttm=(bridge.get('eps') or {}).get('values',{}).get('diluted_eps_ttm'),
                    calendar_method=(receipt.get('nvda_calendar_proof') or {}).get('method'))
            materiality = card.get('nonoperating_materiality') or {}
            if materiality.get('exit_case_limit'):
                row['exit_case_limit'] = materiality['exit_case_limit']
            output[symbol] = row
        return output

    return (layers(original['result']), layers(result, True) if child else {},
            dict(artifact_id=parent or identity, method=original['result']['method_version'],
                 decision_at=original['result']['decision_at']))


def phase2_view(response, *, root=None):
    """Add a read-only diagnostic view. Keep the signed report and scopes untouched."""
    result = response['professional_result']
    cards = [c for c in result['cards'] if c.get('native_professional')]
    if not cards:
        return response
    reference = result.get('native_professional_reference') or {}
    child = bool(reference.get('parent_artifact_id'))
    view = explain({'cards':[c['native_professional'] for c in cards]}, child=child)
    try:
        if root is None:
            raise ValueError
        parents, fixed, origin = _diagnostics(root, response, reference)
        symbols = {c['symbol'] for c in cards}
        if (len(symbols) != len(cards) or parents.keys() != symbols or (child and fixed.keys() != symbols)
                or any(c['symbol'] != row['symbol'] or row['scope'] != (fixed or parents)[c['symbol']]['scope']
                       for c,row in zip(cards, view['rows'], strict=True))):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        parents, fixed, origin = {}, {}, None
    for card,row in zip(cards, view['rows'], strict=True):
        symbol = card['symbol']
        row['original_professional'] = parents.get(symbol)
        row['fixed_endpoint'] = fixed.get(symbol)
        # No Phase 2 common shareholder calculation exists for the direct US sleeve.
        row['common_five_year'] = dict(scope='UNKNOWN', reason=card.get('rank_reason'),
            quote_issue=card.get('quote_issue'), endpoint=result.get('common_five_year_endpoint'))
        if origin:
            row['financial_basis'] = 'ORIGINAL_PROFESSIONAL'
            for key in ('pending_latest_release','missing_flow_or_eps_periods','missing_eps_periods'):
                row[key] = parents[symbol][key]
            for key in ('reasons','recovery'):
                row[key] = list(dict.fromkeys(row[key] + parents[symbol][key] + fixed.get(symbol,{}).get(key,[])))
    result['native_qualification_view'] = dict(view, reference=reference, original_reference=origin,
        diagnostic_version='s3.native-layers.v1',
        diagnostic_source='FROZEN_PAYLOAD_HASH_MATCH' if origin else 'NATIVE_SUMMARY_ONLY',
        scope='NATIVE_PROFESSIONAL_ONLY_NOT_COMMON_FIVE_YEAR')
    return response
