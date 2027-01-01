"""Single-opportunity orchestration; no public or externally supplied approval path."""
from datetime import datetime, timezone
from uuid import uuid5, NAMESPACE_URL
import logging

from sqlalchemy import text

from .m6_authorization import matches, runtime_reader
from .m6_inventory import inventory
from .m6_monthly import METHOD
from .m6_signal_job import read_frozen, clock_ms
from .models import OrderRecord, SymbolStrategy
from .order_manager import OrderManager
from .ownership import execution_owner
from .spot_order_execution import authorize_strategy_review, prepare_monthly_policy, recover_due
from .spot_sizing import fingerprint, number

logger = logging.getLogger(__name__)


def qualified_policy(portfolio_id):
    """Original full qualification or an explicitly activated independent-scope exception."""
    from backend.services.allocation_service import _assembled_policy_assets
    from backend.services.investment_policy.runtime import assets_qualified
    from backend.services.investment_policy.parser import PolicyError
    from .independent_spot_risk import active_scope
    try:
        with _assembled_policy_assets(portfolio_id, strategic=False) as policy:
            rows=policy.allocation_hierarchy["secondary"]
            if assets_qualified(policy,complete=True) and all(rows.get(key,{}).get("current_ratio") is not None for key in ("btc","cash")):
                return True
    except PolicyError as error:
        if str(error) not in {"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED","POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}:
            return False
    return active_scope(portfolio_id) is not None


def opportunity_now(now):
    stamp = datetime.fromtimestamp(now/1000, timezone.utc)
    if stamp.day != 1 or stamp.hour != 1 or stamp.minute >= 5:
        return None
    return stamp.date().isoformat()


def ensure_strategy(session, portfolio_id, account, intent, opportunity):
    """Use the existing strategy table, one deterministic strategy per opportunity."""
    identity = str(uuid5(NAMESPACE_URL, f"wealthpilot:m6:{portfolio_id}:{account}:{opportunity}"))
    basis = f"M6 {METHOD} {opportunity}"
    session.rollback()
    session.execute(text("BEGIN IMMEDIATE"))
    row = session.get(SymbolStrategy, identity)
    if row is None:
        row = SymbolStrategy(id=identity, symbol="BTCUSDT", side=intent["side"], status="active",
                             order_type="LIMIT", decision_basis=basis)
        session.add(row)
    elif (row.symbol, row.side, row.status, row.decision_basis) != ("BTCUSDT", intent["side"], "active", basis):
        raise ValueError("M6_OPPORTUNITY_STRATEGY_CONFLICT")
    session.commit()
    return identity


def execute_once(factory, portfolio_id, account, *, evidence_reader, adapter_factory,
                 authority_reader=runtime_reader, policy_check=qualified_policy, clock=clock_ms,
                 fund_buy=None):
    """Read one on-time signal; consume same-clock qualified Owner evidence and dispatch once.

    `evidence_reader` is an internal source-owner implementation, never request
    parameters. It returns the existing prepare_monthly_policy inputs. No
    simulated, missing or incomplete inputs are substituted here. Recovery of
    any previous claim precedes fresh intent sizing.
    """
    now = clock()
    opportunity = opportunity_now(now)
    if opportunity is None:
        return "OUTSIDE_M6_WINDOW"
    authority = authority_reader(portfolio_id, account, now_ms=now)
    if not authority:
        return "AUTHORIZATION_DISABLED"
    with factory() as session:
        session.info["portfolio_id"] = portfolio_id
        signal = read_frozen(session, portfolio_id, account, opportunity)
        if signal is None:
            return "M6_SIGNAL_NOT_FROZEN"
        client_id = "s8-" + fingerprint([account, "M6", METHOD, opportunity])[:28]
        key = fingerprint([portfolio_id, account, client_id])
        if session.query(OrderRecord.id).filter_by(submission_key=key).first():
            return "M6_OPPORTUNITY_ALREADY_CLAIMED"
        if not policy_check(portfolio_id):
            return "POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED"
        prior = inventory(session, portfolio_id, account)
    evidence = evidence_reader(portfolio_id, account, signal, authority, prior)
    from .m6_owner_inputs import FlatReview
    if type(evidence) is FlatReview:
        if signal.long is not False or prior["allocated_btc"] != 0 or prior["trade_count"] != 0:
            raise ValueError("M6_INVALID_FLAT_REVIEW")
        end = clock()
        if opportunity_now(end) != opportunity:
            return "OUTSIDE_M6_WINDOW"
        if not now <= evidence.observed_at <= evidence.orders_at <= end <= evidence.observed_at + 60_000:
            return "M6_OWNER_EVIDENCE_UNAVAILABLE"
        return "M6_TARGET_ZERO_ALREADY_FLAT_EARN_UNRESOLVED"
    if evidence is None:
        return "M6_OWNER_EVIDENCE_UNAVAILABLE"
    if (number(evidence["snapshot"].allocated_btc) != prior["allocated_btc"]
            or evidence["snapshot"].account != account):
        return "M6_INVENTORY_SCOPE_MISMATCH"
    now = clock()
    if opportunity_now(now) != opportunity:
        return "OUTSIDE_M6_WINDOW"
    result = prepare_monthly_policy(portfolio_id, signal, now=now, **evidence)
    from .quant_ops import accepts
    if (result.get("intent") or {}).get("side") == "BUY" and not accepts(portfolio_id, "m6_buy"):
        return "M6_BUY_PAUSED"
    if fund_buy is not None and number(evidence.get("account_receipt", {}).get("m6_earn_principal", 0)):
        funding = fund_buy(signal, evidence, result)
        if funding is not None:
            if funding != "EARN_SETTLED_REBUILD":
                return funding
            now = clock()
            if opportunity_now(now) != opportunity:
                return "OUTSIDE_M6_WINDOW"
            current_authority = authority_reader(portfolio_id,account,now_ms=now)
            if not current_authority or current_authority["authorization_ref"] != authority["authorization_ref"]:
                return "M6_AUTHORITY_OR_RISK_CHANGED"
            evidence = evidence_reader(portfolio_id,account,signal,current_authority,prior)
            now = clock()
            if opportunity_now(now) != opportunity:
                return "OUTSIDE_M6_WINDOW"
            if (evidence is None or number(evidence["snapshot"].allocated_btc) != prior["allocated_btc"]
                    or evidence["snapshot"].account != account):
                return "M6_OWNER_EVIDENCE_UNAVAILABLE"
            result = prepare_monthly_policy(portfolio_id,signal,now=now,**evidence)
    intent = result.get("intent")
    if intent is None:
        return result["reason"]
    if (intent.get("side") == "BUY" and "m6_owned_spot" in evidence.get("account_receipt", {})
            and number(intent["reserve_usdt"]) > number(evidence["account_receipt"]["m6_owned_spot"])):
        return "M6_STRATEGY_SPOT_INSUFFICIENT"
    if intent.get("side") == "BUY" and not accepts(portfolio_id, "m6_buy"):
        return "M6_BUY_PAUSED"
    if (intent["client_id"] != client_id
            or not matches(authority_reader(portfolio_id, account, now_ms=now), intent, now=now)
            or not result.get("risk_result") or not result["risk_result"].passed):
        return "M6_AUTHORITY_OR_RISK_CHANGED"
    with factory() as session:
        session.info["portfolio_id"] = portfolio_id
        adapter = adapter_factory(factory, portfolio_id, runtime_authorized=True)
        manager = OrderManager(session, adapter)
        if execution_owner(session, adapter).account_id != account:
            raise ValueError("M6_EXECUTION_OWNER_MISMATCH")
        current = inventory(session, portfolio_id, account)
        if current != prior:
            return "M6_INVENTORY_CHANGED"
        strategy_id = ensure_strategy(session, portfolio_id, account, intent, opportunity)
        now = clock()
        review = manager.review_spot_order(strategy_id, intent, result["risk_result"], now)
        approval = authorize_strategy_review(manager, review, intent, now, authorization_reader=authority_reader)
        session.commit()
        manager.dispatch_spot_order(strategy_id, intent, approval, clock())
    return "M6_OPPORTUNITY_DISPATCHED"


def recover(factory, portfolio_id, account, *, adapter_factory, clock=clock_ms):
    """Recover existing exact claims only; never acquire new strategy authority."""
    with factory() as session:
        session.info["portfolio_id"] = portfolio_id
        rows = session.query(OrderRecord).filter_by(broker_name="binance", portfolio_id=portfolio_id,
                                                    broker_account_id=account).all()
        if not any(row.is_exact_spot_order for row in rows):
            return []
        adapter = adapter_factory(factory, portfolio_id, runtime_authorized=True)
        if execution_owner(session, adapter).account_id != account:
            raise ValueError("M6_EXECUTION_OWNER_MISMATCH")
        return recover_due(OrderManager(session, adapter), clock())


def register_scheduler(scheduler, factory, portfolio_id):
    """Existing backend lifecycle, gated monthly execution and scoped recovery."""
    from functools import partial
    from backend.core.env import normalized_optional_env
    from .m6_owner_inputs import evidence_reader
    from .m6_earn_runtime import idle_tick, recover_pending, redeem_for_buy
    from .m6_earn import journal
    from .spot_order_execution import create_runtime_adapter

    def configured_account():
        if normalized_optional_env("ENABLE_BINANCE_QUANT_SPOT_TRADING") != "true":
            return None
        return normalized_optional_env("BINANCE_UID")

    def tick():
        account = configured_account()
        if not account:
            return
        try:
            state = execute_once(factory,portfolio_id,account,
                evidence_reader=partial(evidence_reader,factory,warm_earn=lambda: earn_recovery(account)),
                adapter_factory=create_runtime_adapter,fund_buy=partial(redeem_for_buy,factory,portfolio_id,account))
            from .quant_ops import cycle
            cycle(portfolio_id,"M6",state)
            logger.info("M6 monthly execution: %s",state)
        except (ValueError, OSError, TypeError, KeyError, ArithmeticError):
            from .quant_ops import cycle
            cycle(portfolio_id,"M6","CHECK_FAILED")
            logger.warning("M6 monthly execution refused or reconciliation required")

    def earn_recovery(account):
        with factory() as session:
            if journal(session,portfolio_id,account)[3] is None:
                return
        from backend.services.broker_sync.binance.sync_service import BinanceSyncService
        from .spot_order_execution import capture_spot_account
        service = BinanceSyncService()
        if service.account_id != account:
            raise ValueError("M6_EARN_OWNER_MISMATCH")
        recover_pending(factory,portfolio_id,account,service,capture_spot_account,now=clock_ms())
        return True

    def idle():
        account = configured_account()
        if account:
            try:
                from .quant_ops import cycle
                state=idle_tick(factory,portfolio_id,account)
                cycle(portfolio_id,"EARN",state)
                logger.info("M6 Earn idle: %s",state)
            except (ValueError,OSError,TypeError,KeyError,ArithmeticError):
                from .quant_ops import cycle
                cycle(portfolio_id,"EARN","CHECK_FAILED")
                logger.warning("M6 Earn idle refused or reconciliation required")

    def recovery():
        account = configured_account()
        if not account:
            return
        try:
            from .m6_legacy import pending_release, reconcile_release
            if pending_release(factory,portfolio_id,account):
                from backend.services.broker_sync.binance.sync_service import BinanceSyncService
                from .spot_order_execution import capture_spot_account
                service=BinanceSyncService()
                if service.account_id!=account:
                    raise ValueError("M6_ACCOUNT_IDENTITY_MISMATCH")
                adapter=create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
                reconcile_release(factory,portfolio_id,account,adapter=adapter,refresh=lambda:capture_spot_account(service))
            recover(factory,portfolio_id,account,adapter_factory=create_runtime_adapter)
        except (ValueError, OSError, TypeError, KeyError, ArithmeticError):
            logger.warning("M6 existing claim recovery unavailable")
        try:
            earn_recovery(account)
        except (ValueError, OSError, TypeError, KeyError, ArithmeticError):
            logger.warning("M6 Earn existing claim recovery unavailable")

    scheduler.add_job(idle,"cron",id="m6_earn_idle",hour=2,minute=10,timezone="UTC",max_instances=1,
                      coalesce=True,misfire_grace_time=10,replace_existing=True)
    scheduler.add_job(tick,"cron",id="m6_monthly_execution",day=1,hour=1,minute="0-4",second="5,35",
                      timezone="UTC",max_instances=1,coalesce=True,misfire_grace_time=3,replace_existing=True)
    scheduler.add_job(recovery,"interval",minutes=1,id="m6_claim_recovery",max_instances=1,
                      coalesce=True,misfire_grace_time=30,replace_existing=True)
