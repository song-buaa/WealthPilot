"""Scoped execution exception only under the exact ACTIVE independent Spot policy."""
from dataclasses import replace
from decimal import Decimal
import os

from app.database import DB_PATH
from backend.services.allocation_service import read_risk_context
from backend.services.investment_policy.contracts import parse_snapshot
from backend.services.investment_policy.runtime import resolve
from .spot_sizing import fingerprint, number
from .risk_engine import RiskCheckResult


def active_scope(portfolio_id):
    context=resolve(portfolio_id)
    if context.get("mode")!="POLICY_ACTIVE" or not context.get("snapshot"):
        return None
    policy=parse_snapshot(context["snapshot"])
    if getattr(policy,"independent_spot_strategy",None) is None:
        return None
    return context,policy


def qualified_unknown_context(portfolio_id):
    active=active_scope(portfolio_id)
    if active is None:
        return None
    context,policy=active
    risk=read_risk_context(DB_PATH,portfolio_id,os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"),consumer="m6_independent_spot")
    if risk.get("policy_reference")!=context.get("policy_reference"):
        raise ValueError("M6_INDEPENDENT_POLICY_CHANGED")
    diag=risk.get("risk_diagnostic",{})
    if (diag.get("status") not in {"UNKNOWN","WARNING","HUMAN_REVIEW","HARD_BLOCK"}
            or not set(diag.get("asset_issues",[]))&{"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED","POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}
            or not risk.get("concentration",{}).get("snapshot_id")):
        return None
    return risk


def prepare_independent(portfolio_id,signal,snapshot,quote,limits,now,*,allocation_proof,account_receipt,
                        authority,risk_context,fx_usdt_cny,sell_price_ceiling):
    """Apply only the signed scoped exception. Formal aggregate risk stays UNKNOWN."""
    from .spot_order_execution import prepare,account_snapshot_matches
    from .m6_authorization import runtime_reader
    active=active_scope(portfolio_id)
    if active is None:
        return {"reason":"M6_INDEPENDENT_POLICY_NOT_ACTIVE","intent":None}
    context,policy=active
    ref=context["policy_reference"]["bundle_sha256"]
    current=runtime_reader(portfolio_id,snapshot.account,now_ms=now)
    if (not current or current["authorization_ref"]!=authority["authorization_ref"]
            or limits.policy_ref!=ref or risk_context.get("policy_reference")!=context["policy_reference"]
            or not account_snapshot_matches(snapshot,allocation_proof,account_receipt,now=now,max_age_ms=limits.max_age_ms)):
        return {"reason":"M6_INDEPENDENT_EVIDENCE_UNQUALIFIED","intent":None}
    diagnostic=risk_context["risk_diagnostic"]
    concentration=risk_context["concentration"]
    if (diagnostic.get("status") not in {"UNKNOWN","WARNING","HUMAN_REVIEW","HARD_BLOCK"}
            or not set(diagnostic.get("asset_issues",[]))&{"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED","POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}):
        return {"reason":"M6_INDEPENDENT_EXCEPTION_NOT_APPLICABLE","intent":None}
    btc=concentration.get("btc",{})
    stop=bool(diagnostic.get("existing_safety_blocks") or btc.get("policy_hits") or diagnostic.get("triggers"))
    rate=number(fx_usdt_cny,positive=True)
    total=number(snapshot.cash_total)+number(snapshot.allocated_btc)*number(snapshot.mark,positive=True)
    capped=min(number(limits.max_exposure_usdt),total)
    # When a known denominator and lower-bound BTC exposure are available,
    # even a partial proof of an existing or projected limit breach prevents buys.
    denominator=concentration.get("denominator_cny")
    known=btc.get("known_spot_cny")
    if denominator is not None and known is not None:
        lower=number(known)
        denom=number(denominator,positive=True)
        owned=number(snapshot.allocated_btc)*number(snapshot.mark)*rate
        lower=max(lower,number(snapshot.total_account_btc)*number(snapshot.mark)*rate)
        room=max(Decimal(0),policy.allocation.neutral["btc"]*denom-(lower-owned))
        capped=min(capped,max(number(snapshot.allocated_btc)*number(snapshot.mark),room/rate))
        if any(lower>denom*rule.threshold or (lower==denom*rule.threshold and rule.operator=="gte")
               for rule in policy.rules if rule.metric=="btc_weight"):
            stop=True
        # A bounded increase may use only the remaining known room; no unknown
        # aggregate ratio is returned or promoted.
    limit=replace(limits,max_exposure_usdt=str(capped),max_order_usdt=str(min(number(limits.max_order_usdt),total)),
                  stop_new_risk=bool(limits.stop_new_risk or stop))
    risk=RiskCheckResult()
    result=prepare(signal,snapshot,quote,limit,now,allocation_proof=allocation_proof,risk_result=risk,policy_ref=ref)
    result.update(risk_result=risk,bounded_limits=limit)
    intent=result.get("intent")
    if intent:
        if intent["side"]=="SELL":
            if sell_price_ceiling is None:
                return {"reason":"M6_SPOT_SELL_PRICE_CEILING_REQUIRED","intent":None}
            intent["sell_price_ceiling"]=str(number(sell_price_ceiling,positive=True))
            intent["unsettled_credit_cny"]="0"
        intent.update(policy_asset_snapshot_id=concentration["snapshot_id"],policy_evidence_digest=fingerprint(risk_context),
            strategy_budget_digest=fingerprint([authority["authorization_ref"],allocation_proof.receipt_sha256,str(total)]),
            strategy_authorization_ref=authority["authorization_ref"],aggregate_policy_risk_status="UNKNOWN_INDEPENDENT_SCOPE")
    return result
