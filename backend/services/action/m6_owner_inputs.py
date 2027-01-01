"""Build M6 preparation evidence directly from qualified Scope, Binance and Policy owners."""
from datetime import datetime, timezone
from decimal import Decimal

from app.fx_service import fx_service
from backend.services.broker_sync.binance.client import verify_spot_identity
from backend.services.broker_sync.binance.sync_service import BinanceSyncService
from backend.services.allocation_service import _assembled_policy_assets
from backend.services.investment_policy.btc_governance import ExposureEvidence, Position, Funding, StrategyBudgetEvidence, OpenOrder
from backend.services.investment_policy.runtime import assets_qualified
from .m6_capital import _opening, opening, settled_deposits, reconciled_capital, capital_history, checkpoint, read_prefund_proofs
from .m6_signal_job import clock_ms
from .spot_order_execution import AllocationEvidence, capture_spot_account, create_runtime_adapter, prepare_monthly_policy
from .spot_sizing import Snapshot, Quote, Limits, PendingOrder, calculate_intent, number, fingerprint, floor_units
from .state_machine import OrderStatus
from .m6_monthly import CapitalMovement, current_target, ExistingOrder, legacy_release_plan
from .m6_legacy import pending_release, reconcile_release, release
from .m6_authorization import runtime_reader

MAX_AGE_MS = 60_000


def quote_and_limits(client, *, policy_ref, equity, clock=clock_ms):
    product = client.get("/api/v3/exchangeInfo", {"symbol":"BTCUSDT"})["symbols"]
    if (len(product) != 1 or product[0]["symbol"] != "BTCUSDT" or product[0]["status"] != "TRADING"
            or product[0]["isSpotTradingAllowed"] is not True or "LIMIT" not in product[0]["orderTypes"]):
        raise ValueError("M6_PRODUCT_UNQUALIFIED")
    filt = {x["filterType"]:x for x in product[0]["filters"]}
    lot, price = filt["LOT_SIZE"], filt["PRICE_FILTER"]
    minimum = max(number(filt[k]["minNotional"],positive=True) for k in ("NOTIONAL","MIN_NOTIONAL") if k in filt)
    tick, step = number(price["tickSize"],positive=True), number(lot["stepSize"],positive=True)
    account = client.get("/api/v3/account", {"omitZeroBalances":"false"})
    verify_spot_identity(account, client.config.account_id)
    rates=client.get("/api/v3/account/commission", {"symbol":"BTCUSDT"})
    if rates.get("symbol")!="BTCUSDT":
        raise ValueError("M6_FEE_IDENTITY_INVALID")
    commission_categories=(rates[name] for name in ("standardCommission","specialCommission","taxCommission"))
    fee=sum((max(number(category[key]) for key in ("maker","taker"))
             +max(number(category[key]) for key in ("buyer","seller")) for category in commission_categories),Decimal(0))
    if fee >= 1:
        raise ValueError("M6_FEE_BOUND_INVALID")
    book = client.get("/api/v3/ticker/bookTicker", {"symbol":"BTCUSDT"})
    mark = client.get("/api/v3/ticker/price", {"symbol":"BTCUSDT"})
    if book.get("symbol") != "BTCUSDT" or mark.get("symbol") != "BTCUSDT":
        raise ValueError("M6_QUOTE_IDENTITY_INVALID")
    bid, ask = number(book["bidPrice"],positive=True), number(book["askPrice"],positive=True)
    if bid > ask:
        raise ValueError("M6_QUOTE_UNQUALIFIED")
    quote = Quote(clock(),str(bid),str(ask),str(tick),str(step),str(number(lot["minQty"],positive=True)),str(minimum),True)
    valuation = number(mark["price"],positive=True)
    limit = Limits(policy_ref,True,True,False,str(equity),str(equity),str(fee),
                   str(floor_units(ask,tick)+tick),str(floor_units(bid,tick)),MAX_AGE_MS)
    return quote, limit, valuation, number(price["maxPrice"],positive=True)


def exposure_from_policy(policy, snapshot, authority, proof, rate, principal, *, earn_principal=0):
    """Conservative exact binding to an already complete policy valuation."""
    if not assets_qualified(policy, complete=True):
        raise ValueError("POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED")
    secondary = policy.allocation_hierarchy["secondary"]
    if any(secondary.get(k,{}).get("current_ratio") is None for k in ("btc","cash")):
        raise ValueError("POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED")
    policy_btc = number(secondary["btc"]["amount_cny"])
    total_account_btc = number(snapshot.total_account_btc)*number(snapshot.mark)*rate
    own_btc = number(snapshot.allocated_btc)*number(snapshot.mark)*rate
    own_cash = number(snapshot.cash_total)*rate
    if total_account_btc > policy_btc or (own_cash - number(earn_principal)*rate) > number(secondary["cash"]["amount_cny"]):
        raise ValueError("M6_POLICY_ACCOUNT_MARK_MISMATCH")
    stamp = datetime.fromtimestamp(snapshot.observed_at/1000,timezone.utc)
    budget_cny = own_btc+own_cash
    if not budget_cny:
        raise ValueError("M6_NO_QUALIFIED_CAPITAL")
    positions = (Position(identity="m6-btc",asset="BTC",sleeve="STRATEGY",capital_id="m6-btc",qualified=True,value_cny=own_btc),
                 Position(identity="m6-cash",asset="USDT",sleeve="STRATEGY",capital_id="m6-cash",qualified=True,value_cny=own_cash),
                 Position(identity="other-btc",asset="BTC",sleeve="OTHER",capital_id="other-btc",qualified=True,value_cny=policy_btc-own_btc))
    funding = (Funding(identity="m6-funding",capital_id="m6-cash",sleeve="STRATEGY",qualified=True,value_cny=own_cash),)
    budget=StrategyBudgetEvidence(as_of=stamp,authorization_ref=authority["authorization_ref"],ownership_ref=proof.receipt_sha256,
        authorized_cny=budget_cny,occupied_principal_cny=min(own_btc,principal*rate),remaining_deployable_cny=own_cash,
        position_ids={"m6-btc","m6-cash"},funding_balances_cny={"m6-cash":own_cash})
    orders=tuple(OpenOrder(identity=row.ref,side=row.side,qualified=True,
                 value_cny=number(row.remaining)*number(row.limit)*rate,funding_id="m6-cash",sleeve="STRATEGY")
                 for row in snapshot.pending)
    return ExposureEvidence(as_of=stamp,denominator_cny=policy.assets.denominator_cny,denominator_qualified=True,
        positions_complete=True,funding_complete=True,orders_complete=True,positions=positions,
        uninvested_funding=funding,open_orders=orders,strategy_budget_cny=budget_cny,strategy_budget_evidence=budget)


def _policy_digest(portfolio_id):
    from backend.services.investment_policy.runtime import resolve
    context=resolve(portfolio_id)
    return (context.get("policy_reference") or {}).get("bundle_sha256") if context.get("mode")=="POLICY_ACTIVE" else None


def _fx_rate(client):
    rate_quote=fx_service.get_quote("USD","CNY")
    parity=client.get("/api/v3/ticker/price", {"symbol":"USDCUSDT"})
    if (rate_quote.quality!="current" or rate_quote.rate is None or parity.get("symbol")!="USDCUSDT"
            or abs(number(parity["price"],positive=True)-Decimal(1))>Decimal("0.01")):
        raise ValueError("M6_USDT_VALUATION_UNQUALIFIED")
    return number(str(rate_quote.rate),positive=True)


def _build(portfolio_id,account,authority,inventory,service,receipt,events,available,pending):
    from dataclasses import replace
    from backend.services.investment_policy.parser import PolicyError
    from .m6_monthly import net_principal
    from .independent_spot_risk import qualified_unknown_context
    balances={row["asset"]:row for row in receipt["balance_inventory"]}
    cash,btc=balances["USDT"],balances["BTC"]
    rate=_fx_rate(service.client)
    principal=net_principal(events,as_of=receipt["observed_at"])
    ref=_policy_digest(portfolio_id)
    if not ref:
        raise ValueError("M6_ACTIVE_POLICY_REQUIRED")
    quote,limits,mark,ceiling=quote_and_limits(service.client,policy_ref=ref,equity=available)
    equity=available+inventory["allocated_btc"]*mark
    limits=replace(limits,max_exposure_usdt=str(equity),max_order_usdt=str(equity))
    snapshot=Snapshot(account,"M6",receipt["observed_at"],str(inventory["allocated_btc"]),str(available),
                      btc["free"],cash["free"],pending,True,str(mark),btc["quantity"])
    proof=AllocationEvidence(account,fingerprint(receipt),snapshot.observed_at,snapshot.allocated_btc,snapshot.cash_total,True)
    args=dict(snapshot=snapshot,quote=quote,limits=limits,capital_events=events,allocation_proof=proof,
        account_receipt=receipt,fx_usdt_cny=str(rate),sell_price_ceiling=str(ceiling),unsettled_credit_cny="0")
    try:
        with _assembled_policy_assets(portfolio_id,strategic=False) as policy:
            args["exposure"]=exposure_from_policy(policy,snapshot,authority,proof,rate,principal,
                                                  earn_principal=receipt.get("m6_earn_principal", 0))
    except (PolicyError,ValueError) as error:
        if str(error) not in {"POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED","POLICY_BUCKET_CLASSIFICATION_UNVERIFIED"}:
            raise
        risk=qualified_unknown_context(portfolio_id)
        if risk is None:
            raise ValueError("M6_INDEPENDENT_POLICY_NOT_ACTIVE") from None
        args.update(exposure=None,independent_context=risk,strategy_authority=authority)
    return args


def _legacy_preflight(factory,portfolio_id,account,signal,authority,inventory,service,receipt):
    from dataclasses import replace
    if inventory["trade_count"] or not signal.long:
        raise ValueError("M6_LEGACY_RELEASE_NOT_INITIAL_BUY")
    with factory() as session:
        if _opening(session,portfolio_id,account):
            raise ValueError("M6_LEGACY_OPENING_ALREADY_BOUND")
    balances={row["asset"]:row for row in receipt["balance_inventory"]}
    cash=balances["USDT"]
    pending=[]; orders=[]; reserved=Decimal(0)
    for row in receipt["orders"]:
        ref=str(row["native_id"])
        if (ref not in authority["legacy_buy_order_refs"] or row["symbol"]!="BTCUSDT:SPOT"
                or row["side"]!="BUY" or row["order_type"]!="LIMIT" or row["time_in_force"]!="GTC"
                or row["status"] not in {"NEW","PARTIALLY_FILLED"}):
            raise ValueError("M6_LEGACY_ORDER_NOT_APPROVED")
        remaining=number(row["remaining_quantity"],positive=True); price=number(row["limit_price"],positive=True)
        reserve=remaining*price; reserved+=reserve
        pending.append(PendingOrder(ref,account,"LEGACY_MANUAL","BUY",str(remaining),str(price),"0",
                                    OrderStatus.BROKER_PENDING if row["status"]=="NEW" else OrderStatus.PARTIALLY_FILLED))
        orders.append(ExistingOrder(ref,account,"BUY","USDT",str(reserve),"LEGACY_MANUAL",False,False,True))
    if reserved!=number(cash["locked"]):
        raise ValueError("M6_LEGACY_LOCKED_USDT_UNQUALIFIED")
    total=number(cash["free"])+reserved
    events=[CapitalMovement("m6-provisional-opening","OPENING_ALLOCATION",str(total),receipt["observed_at"],True)]
    preview=_build(portfolio_id,account,authority,inventory,service,receipt,events,total,tuple(pending))
    now=clock_ms()
    result=prepare_monthly_policy(portfolio_id,signal,now=now,**preview)
    risk=result.get("risk_result")
    if (risk is None or not risk.passed or not result.get("bounded_limits")
            or result.get("reason") not in {"INTENT_ONLY","INSUFFICIENT_BALANCE_OR_MINIMUM"}):
        raise ValueError("M6_LEGACY_RISK_UNQUALIFIED")
    # A projected executable BUY is necessary solely for releasing approved
    # existing reservations. It never becomes a committed order claim.
    actual=preview["snapshot"]
    hypothetical=replace(actual,pending=(),account_free_usdt=str(total))
    target=current_target(signal,hypothetical,net_external_principal=total,now=now)["signal"]
    projected=calculate_intent(target,hypothetical,preview["quote"],result["bounded_limits"],now,reserve_sell_fee=True)
    intent=projected.get("intent")
    if not intent or intent["side"]!="BUY":
        raise ValueError("M6_LEGACY_NO_QUALIFIED_BUY")
    plan=legacy_release_plan(signal,now=now,account=account,current_btc=actual.allocated_btc,
         projected_target_btc=intent["desired_btc"],orders=orders,preflight_qualified=True)
    if not plan["cancel_refs"]:
        raise ValueError("M6_LEGACY_NO_QUALIFIED_BUY")
    adapter=create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
    return release(factory,portfolio_id,account,adapter=adapter,signal=signal,authority=authority,receipt=receipt,
                   planned_refs=plan["cancel_refs"],validated_buy_intent=intent,
                   refresh=lambda:capture_spot_account(service),authority_reader=runtime_reader,policy_reader=_policy_digest)


class FlatReview:
    """Non-executable conclusion. Deliberately contains no capital or order proof."""
    __slots__ = ("observed_at", "orders_at")

    def __init__(self, receipt):
        self.observed_at = receipt["observed_at"]
        self.orders_at = receipt["orders_observed_at"]


def _empty_target(factory, portfolio_id, account, signal, inventory, receipt):
    """A negative trend implies zero regardless of capital. Never infer spendable cash."""
    from .m6_earn import journal
    if (signal.long is not False or inventory["allocated_btc"] != 0 or inventory["trade_count"] != 0
            or receipt["account"] != account or receipt["orders"] != []
            or type(receipt["observed_at"]) is not int or type(receipt["orders_observed_at"]) is not int
            or not signal.opens_at <= receipt["observed_at"] <= receipt["orders_observed_at"] < signal.expires_at
            or receipt["orders_observed_at"]-receipt["observed_at"] > MAX_AGE_MS
            or pending_release(factory, portfolio_id, account)):
        return False
    btc, = [row for row in receipt["balance_inventory"] if row["asset"] == "BTC"]
    cash, = [row for row in receipt["balance_inventory"] if row["asset"] == "USDT"]
    if number(btc["free"]) or number(btc["locked"]) or number(cash["locked"]) or number(cash["free"]) < 0:
        return False
    with factory() as session:
        _, _, _, pending = journal(session, portfolio_id, account)
        return bool(pending and pending["state"] == "ACCEPTED" and pending.get("broker_id")
                    and pending["transfer"]["operation"] == "subscribe"
                    and pending["opening"]["observed_at"] < signal.opens_at
                    and _opening(session, portfolio_id, account))


def evidence_reader(factory, portfolio_id, account, signal, authority, inventory, *, warm_earn=None):
    """Build qualified current evidence; release approved legacy cash only after a valid buy."""
    service=BinanceSyncService()
    if service.account_id!=account:
        raise ValueError("M6_ACCOUNT_IDENTITY_MISMATCH")
    receipt=capture_spot_account(service)
    try:
        refreshed = warm_earn is not None and warm_earn()
    except ValueError as error:
        # The original two-wallet rejection stays in force. Only a read-only
        # zero-to-zero decision can finish independently of that cash dispute.
        if (error.args == ("M6_EARN_SETTLEMENT_UNVERIFIED",)
                and _empty_target(factory, portfolio_id, account, signal, inventory, receipt)):
            return FlatReview(receipt)
        raise
    if refreshed:
        receipt=capture_spot_account(service)
    if pending_release(factory,portfolio_id,account):
        adapter=create_runtime_adapter(factory,portfolio_id,runtime_authorized=True)
        receipt=reconcile_release(factory,portfolio_id,account,adapter=adapter,refresh=lambda:capture_spot_account(service))
    if receipt["orders"]:
        receipt=_legacy_preflight(factory,portfolio_id,account,signal,authority,inventory,service,receipt)
    try:
        receipt, available, events, proof = read_capital(factory, portfolio_id, account, service, receipt,
                                                         authority, inventory, initialize=True)
    except ValueError as error:
        # The automatic recovery may return without closing (e.g. beyond the
        # venue history window); it must never allow spending pending principal.
        if (error.args == ("M6_EARN_SETTLEMENT_PENDING",)
                and _empty_target(factory, portfolio_id, account, signal, inventory, receipt)):
            return FlatReview(receipt)
        raise
    prepared=_build(portfolio_id,account,authority,inventory,service,receipt,events,available,())
    if not proof:
        return prepared
    with factory() as session:
        checkpoint(session,portfolio_id,account,inventory=inventory,account_receipt=receipt,**proof)
    return prepared


def read_capital(factory, portfolio_id, account, service, receipt, authority, inventory, *, initialize=False):
    """Original owner cash bridge, with confirmed Earn principal kept outside Spot free."""
    from .m6_earn import journal, has_archive
    balances={row["asset"]:row for row in receipt["balance_inventory"]}
    cash,btc=balances["USDT"],balances["BTC"]
    if receipt["orders"] or number(cash["locked"]) or inventory["allocated_btc"]>number(btc["free"]):
        raise ValueError("M6_AVAILABLE_BALANCE_UNQUALIFIED")
    available=number(cash["free"])
    with factory() as session:
        saved=_opening(session,portfolio_id,account)
        earn_principal, spot_rewards, journal_product, pending = journal(session,portfolio_id,account)
        archived = has_archive(session, portfolio_id, account)
    if pending:
        raise ValueError("M6_EARN_SETTLEMENT_PENDING")
    if archived:
        from .m6_split_cash import read
        return read(factory, [portfolio_id, account], service, receipt, inventory)
    prefund_proofs = read_prefund_proofs(portfolio_id, account)
    if not saved:
        if prefund_proofs or not initialize:
            raise ValueError("M6_CAPITAL_OPENING_UNQUALIFIED")
        if earn_principal:
            from .m6_earn_runtime import wallet
            if number(wallet(service.client,receipt,journal_product)["earn_total"]) < earn_principal:
                raise ValueError("M6_EARN_PRINCIPAL_UNQUALIFIED")
            receipt = receipt | {"m6_earn_principal":str(earn_principal)}
        with factory() as session:
            saved=opening(session,portfolio_id,account,receipt,authority=authority,inventory=inventory,
                          earn_principal=earn_principal,earn_spot_rewards=spot_rewards)
    with factory() as session:
        start,previous,prior_deposits=capital_history(session,portfolio_id,account,saved)
    deposits=(); digest=None
    cutoff=receipt["observed_at"]
    if cutoff<start:
        raise ValueError("M6_CAPITAL_OBSERVATION_REGRESSED")
    if cutoff>start:
        deposits,digest=settled_deposits(service.client,account,start,cutoff,
                                         portfolio_id=portfolio_id,prefund_proofs=prefund_proofs)
        fresh=capture_spot_account(service)
        if (fresh["orders"] or fresh["balance_inventory"]!=receipt["balance_inventory"]
                or not 0<=fresh["observed_at"]-cutoff<=MAX_AGE_MS):
            raise ValueError("M6_CAPITAL_SNAPSHOT_CHANGED")
        receipt=fresh
    with factory() as session:
        current_principal, current_rewards, product, pending = journal(session,portfolio_id,account)
        if (current_principal, current_rewards) != (earn_principal, spot_rewards) or pending:
            raise ValueError("M6_EARN_JOURNAL_CHANGED")
    if earn_principal:
        from .m6_earn_runtime import wallet
        if number(wallet(service.client,receipt,product)["earn_total"]) < earn_principal:
            raise ValueError("M6_EARN_PRINCIPAL_UNQUALIFIED")
        receipt = receipt | {"m6_earn_principal": str(earn_principal)}
    events=reconciled_capital(saved,prior_deposits+deposits,inventory,account=account,cash_total=available,
                             now=receipt["observed_at"],earn_principal=earn_principal,earn_spot_rewards=spot_rewards)
    proof=dict(opening_receipt=saved,start=start,end=cutoff,previous=previous,deposits=deposits,source_digest=digest,
               earn_principal=earn_principal,earn_spot_rewards=spot_rewards)
    return receipt, available+earn_principal, events, proof


def read_capital_valuation(factory, portfolio_id, account, *, batch, authority, now):
    """Passive private 4.1 replay only. The executable read_capital still rejects pending Earn."""
    from .m6_valuation import _qualified

    return _qualified(factory, portfolio_id, account, batch=batch, authority=authority, now=now)
