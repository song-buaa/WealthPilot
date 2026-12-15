"""Thin public-company research entry. No account, policy or trading authority."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from backend.utils.symbol import normalize_symbol, parse_symbol


class CompanyPoolRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    symbols: list[str] | None = Field(default=None, min_length=1, max_length=20)
    scope: Literal['explicit', 'active_us_direct', 'active_cross_asset'] = 'explicit'
    parent_artifact_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    purpose: str = Field(min_length=1, max_length=1000)
    method: Literal['standard','professional','v1.1','phase2'] = 'standard'

    @field_validator('symbols')
    @classmethod
    def canonical_symbols(cls, values):
        if values is None:
            return None
        result = []
        for value in values:
            ticker, market = parse_symbol(value.strip().upper() if ':' in value else value.strip().upper()+':US')
            if market != 'US' or not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,15}', ticker):
                raise ValueError('S3_US_EQUITIES_ONLY')
            result.append(normalize_symbol(ticker, market))
        if len(result) != len(set(result)):
            raise ValueError('S3_DUPLICATE_COMPANY')
        return result

    @field_validator('purpose')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('S3_PURPOSE_REQUIRED')
        return value

    @model_validator(mode='after')
    def scope_contract(self):
        if self.method == 'phase2' or self.scope == 'active_cross_asset':
            if (self.scope != 'active_cross_asset' or self.method != 'phase2'
                    or self.symbols is not None or self.parent_artifact_id):
                raise ValueError('S3_PHASE2_ACTIVE_SCOPE_REQUIRED')
            return self
        if self.method == 'v1.1':
            from backend.services.s3_v11_entry import SYMBOLS
            if self.scope != 'explicit' or set(self.symbols or ()) != set(SYMBOLS):
                raise ValueError('S3_V11_SIGNED_EIGHT_SECURITIES_REQUIRED')
            return self
        if self.scope == 'explicit':
            if not self.symbols or self.parent_artifact_id:
                raise ValueError('S3_EXPLICIT_SYMBOLS_REQUIRED')
        elif self.symbols is not None or self.method != 'professional':
            raise ValueError('S3_ACTIVE_SCOPE_REQUIRES_PROFESSIONAL_WITHOUT_SYMBOLS')
        return self


def private_archive(path, *, create=True):
    root = Path(path).expanduser().absolute()
    # Reject linked ancestors too: operator configuration is not a client path.
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError('S3_ARCHIVE_INVALID')
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = root.stat()
    if not root.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('S3_ARCHIVE_INVALID')
    return root


def transport_result(result):
    """Lossless decisions, deduplicated citations; full audit tree stays frozen.

    Never recompute or truncate a gate, scenario, sensitivity, rank or warning.
    Only repeated raw financial input trees and uncited historical catalog rows
    are omitted. Aliases resolve to original Evidence IDs and publication links.
    """
    value = deepcopy(result)
    catalog = {}
    for card in value['cards']:
        quality = card.get('quality', {})
        catalog.update(quality.pop('evidence_catalog', {}))
        quality.pop('gaap_series', None)
        inputs = quality.pop('financial_inputs', {})
        quality['financial_reconciliation'] = {k: inputs[k] for k in
            ('period', 'latest_cash', 'conflicts', 'normalization', 'rejected_refs') if k in inputs}
    references = set()
    def collect(item):
        if isinstance(item, dict):
            for key, child in item.items():
                if key == 'evidence_refs':
                    references.update(child)
                else:
                    collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)
    collect(value)
    aliases = {ref: 'e'+str(i+1) for i, ref in enumerate(sorted(references))}
    def replace(item):
        if isinstance(item, dict):
            return {k: replace(v) for k,v in item.items()}
        if isinstance(item, list):
            return [replace(v) for v in item]
        return aliases.get(item, item) if isinstance(item, str) else item
    value = replace(value)
    sources, documents = {}, {}
    citations = {}
    for original, alias in aliases.items():
        row = catalog.get(original, {})
        citation = {k: row[k] for k in ('field','period','currency','unit','published_at','fetched_at','historical_only') if k in row}
        citation['record_id'] = original
        links = []
        for link in row.get('publication_links', []):
            source = {k: link[k] for k in ('source_url','source_document_sha256') if k in link}
            key = tuple(sorted(source.items()))
            if key not in documents:
                documents[key] = 'd'+str(len(documents)+1)
                sources[documents[key]] = source
            links.append(dict(source=documents[key], **{k: link[k] for k in
                ('source_locator',) if k in link}))
        citation['publication_links'] = links
        citation['catalog_status'] = 'AVAILABLE' if row else 'REFER_TO_FROZEN_OWNER_ASSESSMENT'
        citations[alias] = citation
    value['evidence_catalog'] = citations
    value['evidence_sources'] = sources
    value['transport_projection'] = 's3-mcp.cited-evidence.v1; full original result remains in immutable bundle'
    return value


def report_summary(result):
    from backend.services.quality_valuation_research import markdown
    summary = markdown(result).split('## 逐公司判断卡')[0].strip()
    noncomparable = {c['symbol'] for c in result['cards'] if c['comparison_status'] != 'COMPARABLE'}
    lines = []
    for line in summary.splitlines():
        if any(line.startswith('| '+symbol+' |') for symbol in noncomparable):
            # No rank exists: a false instability flag cannot mean stable rank.
            line = line.rsplit('|', 2)[0] + '| 不参与排名 |'
        lines.append(line)
    return '\n'.join(lines)


def project(bundle, verification, *, inputs=None):
    from backend.services import quality_valuation_research as store
    payload = bundle['payload']; result = payload['result']
    provenance = payload.get('entry_provenance', {})
    if type(provenance.get('synthetic')) is not bool:
        raise ValueError('S3_ARTIFACT_UNAVAILABLE')
    synthetic = provenance['synthetic']
    policy = provenance.get('policy_pool')
    presented = transport_result(result)
    summary = report_summary(result)
    if policy:
        from backend.services.s3_relative_value import product_view
        summary, relative = product_view(result, policy)
        presented['relative_value'] = relative
        from backend.services.s3_qualification_view import explain
        child = provenance.get('operation') == 'price_revaluation'
        view = explain(result, child=child, root=inputs if verification.get('verified') else None)
        presented['qualification_view'] = view
        summary += '\n\n## 逐股资格与复核条件'
        if child:
            summary += '\n无原情景的标的沿用父件拒绝，不能视为本次重新核验。'
        for row in view['rows']:
            summary += f"\n- {row['symbol']} · {row['scope']} · " + ' '.join(row['recovery'])
    prices = {symbol: [{k: record.get('values', {}).get('provenance', {}).get(k, record.get(k))
        for k in ('record_id', 'source_url', 'raw_sha256', 'data_as_of', 'fetched_at', 'price_basis')}
        for record in assessment.get('records', []) if record.get('kind') == 'technical']
        for symbol, assessment in payload['assessments'].items()}
    if payload.get('execution'):
        prices = {card['symbol']: [card['current_price_evidence']] for card in result['cards']
                  if card.get('current_price_evidence')}
    execution = {'execution': payload['execution']} if payload.get('execution') else {}
    return dict(synthetic=synthetic, scenario='company_pool_research', status=result['status'],
        issues=result.get('issues', []), queried_at=result['decision_at'],
        conclusion=summary,
        intent=dict(symbols=provenance['symbols'], purpose=payload['request']['purpose'],
            method=provenance.get('research_method','standard')),
        professional_result=presented,
        evidence=dict(artifact_id=bundle['artifact_id'], verification=verification,
            entry_provenance=provenance, price_sources=prices, **execution, full_result_sha256=store.digest(result), method_files=payload['method_files'], source_manifest_sha256=payload['request']['source_manifest_sha256']),
        data_quality=dict(maturity='RESEARCH_ONLY', comparable_count=result['comparable_count']),
        scope=dict(mode='DETERMINISTIC_RESEARCH_SKILL', holdings_used=False,
            configuration_priority='UNKNOWN_NOT_EVALUATED', company_priority_is_not_portfolio_allocation=True),
        limitations=['Research Only: finite-window US GAAP nonfinancial screening, not complete enterprise quality or investment advice.',
            'Candidate scenario inputs are research assumptions, not verified forecasts, guidance or effective Investment Policy.',
            'Conditional discounted prices are not objective fair value or complete DCF.',
            'No four-agent model review is claimed. Unknown and noncomparable companies remain in the original result.',
            'Frozen reads retain the original decision clock; they are not refreshed market information.'],
        professional_analysis_complete=False, execution_authorized=False, order_created=False)


def run_company_pool(request, *, archive_root, source_root=None, reuse_sources=None, synthetic=False, portfolio_id=None, frozen_at=None):
    from backend.services import s3_pool_research as engine
    from backend.services import quality_valuation_research as store
    request = CompanyPoolRequest.model_validate(request)
    root = private_archive(archive_root)
    if request.method == 'phase2':
        from backend.services.s3_phase2.entry import start
        if frozen_at is not None or (source_root is not None and not synthetic):
            raise ValueError('S3_PHASE2_LIVE_CLOCK_OVERRIDE_FORBIDDEN')
        from backend.services.s3_qualification_view import phase2_view
        return phase2_view(start(request,root,portfolio_id,synthetic=synthetic,
                     frozen_inputs=Path(source_root)/'phase2-inputs.json' if source_root else None), root=root)
    if request.method == 'v1.1':
        from backend.services.s3_v11_entry import start
        return start(request, root)
    if frozen_at is not None and source_root is None:
        raise ValueError('S3_FROZEN_CLOCK_REQUIRES_FROZEN_SOURCE')
    policy = None
    if request.scope == 'active_us_direct':
        from backend.services.investment_policy.runtime import resolve
        from backend.services.s3_relative_value import policy_pool, run
        policy = policy_pool(resolve(portfolio_id))
        if request.parent_artifact_id:
            return run(root, request.parent_artifact_id, policy, source_root=source_root, frozen_at=frozen_at)
    symbols = [row['symbol'] for row in policy['issuers'].values()] if policy else request.symbols
    source_mode = 'FROZEN_REQUALIFICATION' if source_root is not None else 'PUBLIC_CAPTURE'
    if source_root is None:
        if synthetic:
            raise ValueError('S3_SYNTHETIC_SOURCE_REQUIRED')
        from backend.services.s3_pool_capture import capture_pool
        source_root = root / '.captures' / uuid.uuid4().hex
        # A new professional clock must refresh mutable SEC metadata as well
        # as issuer context; an old submissions list cannot prove no new filing.
        capture_pool(symbols, source_root,
            reuse=None if request.method=='professional' else reuse_sources, **({'listed_prices': True} if policy else {}))
    source_root = Path(source_root)
    if request.method=='professional' and source_mode=='PUBLIC_CAPTURE':
        from backend.services.s3_professional_research import capture_context
        capture_context(source_root,symbols,**({'relative': True} if policy else {}))
        if policy:
            from backend.services import s3_current_financial
            manifest_file = source_root / 'manifest.json'
            manifest = json.loads(manifest_file.read_text())
            s3_current_financial.capture(source_root, manifest, symbols)
            manifest_file.write_text(json.dumps(manifest, indent=2))
    # Capture/load first; never accept a client-supplied or backdated clock.
    decision_at = frozen_at or datetime.now(timezone.utc).isoformat()
    raw = dict(pool_id='chatgpt_company_pool', pool_version='v1', purpose=request.purpose,
        companies={s: None for s in symbols}, decision_at=decision_at,
        source_manifest_sha256=store.file_hash(source_root / 'manifest.json'))
    bundle, files = engine.make_bundle(source_root, raw)
    bundle['payload']['entry_provenance'] = dict(version='s3-mcp.entry.v1', synthetic=synthetic,
        source_mode=source_mode, symbols=symbols,research_method='standard',requested_method=request.method)
    if policy:
        bundle['payload']['entry_provenance']['policy_pool'] = policy
    bundle['artifact_id'] = store.digest(bundle['payload'])
    target = store.save_bundle(root, bundle, files)
    if request.method=='professional':
        from backend.services.s3_professional_research import make_bundle as professional_bundle
        from backend.services.s3_operating_research import replay as professional_replay
        bundle,files=professional_bundle(target/'bundle.json')
        target=store.save_bundle(root,bundle,files)
        verification=professional_replay(target/'bundle.json')
    else:verification = engine.replay(target / 'bundle.json')
    return project(bundle, verification, inputs=target / 'sources/baseline/sources/inputs')


def read_company_pool(artifact_id, *, archive_root, synthetic=False):
    from backend.services import quality_valuation_research as store
    from backend.services import s3_pool_research as engine
    if not isinstance(artifact_id, str) or not re.fullmatch(r'[a-f0-9]{64}', artifact_id):
        raise ValueError('S3_ARTIFACT_INVALID')
    path = private_archive(archive_root, create=False) / artifact_id / 'bundle.json'
    if path.parent.is_symlink():
        raise ValueError('S3_ARTIFACT_INVALID')
    bundle = store.read_bundle(path)
    if bundle['artifact_id'] != artifact_id:
        raise ValueError('S3_ARTIFACT_INVALID')
    if bundle['payload']['result']['method_version'] == 's3-phase2.cross-asset.v1':
        from backend.services.s3_phase2.entry import read
        from backend.services.s3_qualification_view import phase2_view
        return phase2_view(read(bundle,synthetic=synthetic), root=path.parent.parent)
    if bundle['payload']['result']['method_version'] == 's3-v1.1.signed-dual-channel.v1':
        from backend.services.s3_v11_entry import read
        return read(path.parent.parent, artifact_id, bundle)
    try:
        if bundle['payload'].get('entry_provenance', {}).get('operation') == 'price_revaluation':
            from backend.services.s3_relative_value import verify
            verification = verify(path.parent.parent, path, bundle)
        elif bundle['payload']['result']['method_version'].startswith('s3-p2.'):
            from backend.services.s3_operating_research import replay as professional_replay
            verification=professional_replay(path)
        else:verification = engine.replay(path)
    except ValueError as error:
        if str(error) != 'METHOD_DRIFT_REPLAY_REQUIRES_ORIGINAL_VERSION':
            raise
        verification = dict(verified=False, integrity_verified=True,
            reason='METHOD_DRIFT_REPLAY_REQUIRES_ORIGINAL_VERSION')
    return project(bundle, verification, inputs=path.parent / 'sources/baseline/sources/inputs')
