"""Reconnect Phase 1 through its original eligibility, requalification and archive contracts."""
from datetime import timedelta
from itertools import islice
import json
import os
import re

from backend.services import s3_relative_value as original
from backend.services.market_data.evidence import stamp
from backend.services.s3_v11.research import A_ID

LIMIT = 96


def archive_candidates(root):
    """Bounded metadata discovery. Full checks happen in the Phase 1 Owner."""
    candidates = []
    with os.scandir(root) as entries:
        for row in islice(entries, 4000):
            if re.fullmatch('[a-f0-9]{64}',row.name) and row.is_dir(follow_symlinks=False):
                candidates.append((row.stat(follow_symlinks=False).st_mtime,row.name))
    recent = [name for _,name in sorted(candidates,reverse=True)[:LIMIT]]
    return list(dict.fromkeys([*recent,A_ID]))


def parent_option(root, policy, cutoff, names):
    recent_attempt = None
    for name in names:
        try:
            folder=root/name
            path=folder/'bundle.json'
            if folder.is_symlink() or path.is_symlink() or path.stat().st_size>32_000_000:
                continue
            raw=json.loads(path.read_bytes())
            payload=raw['payload']
            provenance=payload['entry_provenance']
            if (not payload.get('professional_context') or provenance.get('operation')=='price_revaluation'
                    or provenance.get('synthetic') or provenance.get('policy_pool')!=policy):
                continue
            observed=stamp(payload['result']['decision_at'])
            if not observed or observed>cutoff:
                continue
            # Integrity confirmation is required before deriving a parent or a cooldown.
            checked = original.verified_parent(root,name)['payload']
            if cutoff-observed<=timedelta(hours=18):
                recent_attempt=name
            context=checked['professional_context']
            for card in checked['result']['cards']:
                if not card.get('scenarios'):
                    continue
                reviewed=context['companies'].get(card['symbol'],{}).get('reviewed_at',context['reviewed_at'])
                try:
                    original.require_review_clock(reviewed,cutoff)
                    return name,recent_attempt
                except ValueError:
                    continue
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return None,recent_attempt


def select_result(projection, mode):
    result=projection['professional_result']
    envelope=projection['evidence']
    queried = projection['queried_at']
    endpoint = result.get('forecast_endpoint') or original.endpoint(stamp(queried)).isoformat()
    return dict(artifact_id=envelope['artifact_id'],decision_at=queried,
                method=result.get('method_version'), endpoint=endpoint,
                parent_artifact_id=envelope.get('execution',{}).get('parent_artifact_id'),
                remaining_years=result.get('remaining_years'),
                status=projection['status'], mode=mode,
                verification=envelope.get('verification'),
                provider_counts=envelope.get('execution',{}).get('provider_call_counts'), cards=[
                    {k:c[k] for k in ('symbol','scenarios','holder_return_scope','comparison_status',
                                     'failure_reason','current_price_evidence','research_method_blockers',
                                     'high_sensitivity','joint_qualification','holder_return_scope_reason') if k in c}
                    for c in result['cards']])


def acquire(root, policy, portfolio_id, cutoff, purpose):
    """No refreshed domain assumptions, no cross-policy rollover and no paid PEER."""
    import fcntl
    from backend.services.s3_research_entry import run_company_pool

    # Different Job IDs still share one requalification slot. The original archive
    # records the completed attempt, including no-eligible-card outcomes.
    lockfd=os.open(root/'.phase2-professional.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(lockfd,'r+') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return None,'PHASE2_PROFESSIONAL_REQUALIFICATION_IN_PROGRESS'
        parent,attempt=parent_option(root,policy,cutoff,archive_candidates(root))
        if parent:
            try:
                result=select_result(original.run(root,parent,policy),'ORIGINAL_FIXED_ENDPOINT')
                if any(c.get('scenarios') for c in result['cards']):
                    return result,'PROFESSIONAL_OWNER_FIXED_ENDPOINT'
                return result,'PROFESSIONAL_OWNER_LOCAL_REJECTIONS'
            except (OSError,ValueError,KeyError,TypeError):
                return None,'PROFESSIONAL_OWNER_REPRICE_REJECTED'
        if attempt:
            from backend.services.s3_research_entry import read_company_pool
            try:
                prior=select_result(read_company_pool(attempt,archive_root=root),'RECENT_REQUALIFICATION_REFERENCE')
                return prior,'PROFESSIONAL_RECENT_ATTEMPT_WITHOUT_ELIGIBLE_FIXED_ENDPOINT'
            except (OSError,ValueError,KeyError,TypeError):
                return None,'PROFESSIONAL_RECENT_ATTEMPT_UNAVAILABLE'
        try:
            fresh = run_company_pool(dict(scope='active_us_direct',method='professional',purpose=purpose),
                                     archive_root=root,portfolio_id=portfolio_id)
            if fresh['evidence']['entry_provenance'].get('policy_pool')!=policy:
                return None,'PHASE2_ACTIVE_POLICY_CHANGED'
            output=select_result(fresh,'FRESH_OWNER_REQUALIFICATION')
            return output,'PROFESSIONAL_OWNER_REQUALIFIED' if any(c.get('scenarios') for c in output['cards']) else 'PROFESSIONAL_OWNER_REQUALIFIED_NO_ELIGIBLE_RETURNS'
        except (OSError,ValueError,KeyError,TypeError):
            return None,'PROFESSIONAL_OWNER_REQUALIFICATION_UNAVAILABLE'
