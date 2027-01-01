"""Read the formal 4.3 policy and registered 4.5 snapshot. Reminders only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .quant_ops import validate, operations, observation_directory

BJT = timezone(timedelta(hours=8))
RECEIPT = "gldm-monthly.json"


def gold_check(target, weight, deviation):
    validate("gldm_deviation_pct", deviation)
    target, weight = Decimal(str(target)), Decimal(str(weight))
    if not (Decimal(0) < target < 1 and 0 <= weight <= 1):
        raise ValueError("INVALID_GOLD_BASIS")
    lower = target * (100 - deviation) / 100
    upper = target * (100 + deviation) / 100
    return dict(target=str(target), weight=str(weight), lower=str(lower), upper=str(upper),
                deviation_pct=deviation, manual_only=True,
                result="BELOW" if weight <= lower else "ABOVE" if weight >= upper else "WITHIN")


def active_gold(portfolio):
    """Same neutral secondary node as formal allocation, not gold + BTC or a price signal."""
    from backend.services.investment_policy.runtime import resolve
    from backend.services.investment_policy.contracts import parse_snapshot
    policy = resolve(portfolio)
    ref = policy.get("policy_reference") or {}
    if policy.get("mode")!="POLICY_ACTIVE" or ref.get("scope") != f"portfolio:{portfolio}":
        raise ValueError("ACTIVE_REQUIRED")
    return parse_snapshot(policy["snapshot"]).allocation.neutral["gold"],ref["bundle_sha256"]


def qualified_gold(portfolio, cutoff, now):
    from backend.services.allocation_service import _assembled_policy_assets
    from backend.services.investment_policy.runtime import assets_qualified
    target, policy = active_gold(portfolio)
    with _assembled_policy_assets(portfolio, strategic=False) as session:
        data = session.allocation_hierarchy
        source = session.allocation_source
        row = data["secondary"]["gold"]
        stamp = datetime.fromisoformat(source["as_of"])
        if (not session.registered_assets or session.context["policy_reference"]["bundle_sha256"] != policy
                or not assets_qualified(session,complete=True) or data["status"] != "QUALIFIED"
                or Decimal(row["target_ratio"]) != target or stamp.tzinfo is None
                or not stamp <= now < datetime.fromisoformat(source["expires_at"])):
            raise ValueError("GLDM_INPUT_NOT_QUALIFIED")
        # Compare the original amounts; avoid decision errors from rounded display weights.
        base = session.assets.denominator_cny
        amount = Decimal(row["amount_cny"])
        if not 0 < base or not 0 <= amount <= base:
            raise ValueError("GLDM_AMOUNT_UNKNOWN")
        result = gold_check(target, amount/base, cutoff)
        if abs(amount - base*target)*100 >= base*target*cutoff:
            result["result"] = "BELOW" if amount < base*target else "ABOVE"
        else:
            result["result"] = "WITHIN"
        return result | dict(as_of=source["as_of"], active=policy, snapshot=source["snapshot_sha256"],
                             amount_cny=str(amount), denominator_cny=str(base))


def monthly_review(portfolio, *, now=None, reader=qualified_gold, sender=None):
    """One independent check per Beijing calendar month. Never dispatch a broker intent."""
    from .s2_heartbeat import write_file
    from .s2_telegram import ROUTE, load, verified, post
    from app.shared_sqlite import private_file
    import os
    from pathlib import Path
    root = observation_directory(portfolio)
    at = (now or datetime.now(BJT)).astimezone(BJT)
    month = at.strftime("%Y-%m")
    path = root/RECEIPT
    if path.exists() and load(path).get("month") >= month:
        return
    row = dict(month=month,checked_at=at.isoformat(),portfolio=portfolio,
               result="UNKNOWN",delivery="NONE",manual_only=True)
    try:
        row.update(reader(portfolio,operations(portfolio,consumer="GLDM")["gldm_deviation_pct"],at))
    except Exception:
        row["reason"] = "ACTIVE_OR_QUALIFIED_FRESH_ALLOCATION_MISSING"
    if row["result"] in ("ABOVE","BELOW"):
        row["delivery"] = "DISPATCH_UNCONFIRMED"
        write_file(path,row)
        try:
            if sender is None:
                folder = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"]).parent
                doc = verified(load(private_file(folder/ROUTE,0o600)))
                sender = lambda body: post(doc,body)
            pct = lambda k: format(Decimal(row[k])*100,".4f")+"%"
            receipt = sender(f"北京时间{at:%Y-%m-%d %H:%M} GLDM 月检｜黄金当前 {pct('weight')}，"
                             f"达到相对偏离 {row['deviation_pct']}% 边界。请本人手动调回 {pct('target')}。"
                             f"依据 {row['as_of']}，没有自动下单。")
            if type(receipt) is int and receipt > 0:
                row["delivery"] = "API_ACCEPTED"
        except Exception:
            row["delivery"]="UNVERIFIED"
    write_file(path,row)


def register_monthly(scheduler, portfolio):
    import os
    if not os.environ.get("WEALTHPILOT_QUANT_OPS_DIR") and os.environ.get("WEALTHPILOT_QUANT_CHAT") != "read":
        return
    def review():
        try:
            monthly_review(portfolio)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("GLDM monthly check unavailable")
    scheduler.add_job(review,"cron",id="quant_gldm_review",day=1,hour=9,minute=30,
                      timezone="Asia/Shanghai",max_instances=1,coalesce=True,
                      misfire_grace_time=300,replace_existing=True)
