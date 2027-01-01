"""Private MCP projection. No exchange, polling, order, provider or asset refresh."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import os
import time

from app.shared_sqlite import private_file
from . import quant_ops as ops
from .quant_review import RECEIPT, BJT, active_gold, gold_check, qualified_gold

UNKNOWN = "UNKNOWN"
WINDOWS = {
    "M6":"每月1日 00:00 UTC 冻结，01:00–01:04 UTC 原执行窗",
    "ASTAR":"整点 UTC +120–180秒冻结，+180–240秒消费，15秒恢复检查",
    "EARN":"每日 02:10 UTC，UTC 每月首日保留；每分钟核对原未决",
    "GLDM":"每月1日 09:30 北京时间，仅提醒",
}
EARN = "EARN"
ASTAR = "ASTAR"


def schedule(name, now):
    utc = now.astimezone(timezone.utc)
    if name == ASTAR:
        t = utc.replace(minute=3,second=0,microsecond=0)
        if utc >= t:
            t += timedelta(hours=1)
    elif name == EARN:
        t = utc.replace(hour=2,minute=10,second=0,microsecond=0)
        if utc >= t:
            t += timedelta(days=1)
        if t.day == 1:
            t += timedelta(days=1)
    else:
        gold = name == "GLDM"
        ref = now.astimezone(BJT) if gold else utc
        t = ref.replace(day=1,hour=9 if gold else 1,minute=30 if gold else 0,second=0,microsecond=0)
        if ref >= t:
            t = (t+timedelta(days=32)).replace(day=1)
    return dict(rule=WINDOWS[name],next_window=t.isoformat(),basis="RULE_ONLY_NOT_SCHEDULER_PROOF")


def safe(fn, fallback=None):
    try:
        return fn()
    except Exception:
        # No raw errors, paths, account IDs or unverified balances cross the MCP boundary.
        return fallback


def ms(at):
    return datetime.fromtimestamp(at/1000,timezone.utc).isoformat(timespec="seconds")


def host_identity(portfolio):
    """Account comes from the trusted private host, never from a Chat parameter."""
    ref = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"])
    from app.shared_sqlite import load_contract
    ops.require(ref.is_absolute() and load_contract(ref)["portfolio_id"] == portfolio)
    root = ref.parent
    def owner():
        owners=set()
        for name in ("m6-spot-authorization.json","s2-astar-authorization.json"):
            path=root/name
            if path.exists() or path.is_symlink():
                doc=json.loads(private_file(path,0o600).read_bytes())
                if doc.get("portfolio_id")==portfolio:
                    owners.add(doc["account"])
        ops.require(len(owners)==1)
        return owners.pop()
    return root, safe(owner)


def qualifications(portfolio, account, now):
    from .m6_authorization import runtime_reader
    from .m6_earn_runtime import authority, sweeps_all_idle
    from .s2_runtime import read_authority
    from .m6_execution_job import qualified_policy
    from .s2_astar import MANUAL_PREFUND
    spot = safe(lambda:runtime_reader(portfolio,account,now_ms=now)) if account else None
    earn = safe(lambda:authority(portfolio,account,now)) if account else None
    astro = safe(lambda:read_authority(portfolio,account,now)) if account else None
    active = safe(lambda:active_gold(portfolio))
    qualified = bool(spot and active and safe(lambda:qualified_policy(portfolio)))
    manual = bool(astro and astro.get("funding_mode") == MANUAL_PREFUND)
    def fact(ok, ref, **data):
        return dict(allowed=bool(ok and ref and active),binding=ops.fingerprint([ref,active[1]]) if ref and active else None,**data)
    return {
        "M6":fact(qualified,(spot or {}).get("authorization_ref"),authorized=bool(spot)),
        "EARN":fact(earn and earn["mode"]=="AUTO",(earn or {}).get("digest"),
                    mode=(earn or {}).get("mode","UNKNOWN"),authorized=bool(earn),
                    sweep_all_idle=bool(earn and sweeps_all_idle(earn)),
                    max_transfer_usdt=(earn or {}).get("max_transfer"),
                    max_principal_usdt=(earn or {}).get("max_principal")) ,
        "ASTAR":fact(manual,(astro or {}).get("authorization_ref"),authorized=bool(astro),
                    cap=str(astro["cap_usdt"]) if manual else None),
        "GLDM":fact(active is not None,active[1] if active else None,target=str(active[0]) if active else None),
    }


@contextmanager
def scoped_reader(path, contract, portfolio):
    """Open the bound original ledger with a read-only URI; never bootstrap the app."""
    import sqlite3
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.shared_sqlite import verify
    from .models import AuditLog
    def connect():
        conn=sqlite3.connect(Path(path).resolve(strict=True).as_uri()+"?mode=ro",uri=True,timeout=2)
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            ops.require(verify(path,contract,connection=conn)["portfolio_id"]==portfolio)
            return conn
        except Exception:
            conn.close()
            raise
    engine=create_engine("sqlite://",creator=connect)
    try:
        with Session(engine,autoflush=False) as session:
            session.info["portfolio_id"]=portfolio
            yield session
    finally:
        engine.dispose()


def money(value):
    num=Decimal(str(value))
    ops.require(num.is_finite())
    return format(num,"f")


def read_ledger(session, portfolio, account):
    from . import m6_inventory, m6_signal_job, m6_earn, s2_execution, s2_principal_only
    from .models import AuditLog, OrderRecord
    from .m6_capital import _opening, capital_history
    from .m6_monthly import net_principal, CapitalMovement
    def rows(topic):
        return session.query(AuditLog).filter_by(event_type=topic).order_by(AuditLog.id.desc())
    def signals():
        for event in rows(m6_signal_job.EVENT):
            x=json.loads(event.payload)
            if [x["portfolio_id"],x["account"]]==[portfolio,account]:
                f=m6_signal_job.read_frozen(session,portfolio,account,x["opportunity"])
                return dict(opportunity=f.opportunity,as_of=ms(f.signal_at),trend_long=f.long,
                            target_btc_weight="0" if f.long is False else UNKNOWN,
                            execution_basis="冻结信号只给目标，资金待核不解锁，执行以当窗回执为准",
                            close_usdt=money(f.close),ma10_usdt=money(f.ma10),expired=time.time()*1000>=f.expires_at)
    def orders():
        output=[]
        for row in session.query(OrderRecord).filter_by(broker_name="binance",portfolio_id=portfolio,
                broker_account_id=account).order_by(OrderRecord.created_at.desc()):
            if row.is_exact_spot_order:
                signal=json.loads(row.submission_payload_json)["intent"]
                if signal.get("strategy")=="M6" and signal.get("account")==account:
                    output.append(dict(side=row.side,status=row.status,at=row.created_at.isoformat()))
        return output[:3]
    def spot():
        inv=m6_inventory.inventory(session,portfolio,account)
        return dict(allocated_btc=money(inv["allocated_btc"]),net_trade_usdt=money(inv["net_trade_usdt"]),
                    net_fee_bnb=money(inv["net_fee_bnb"]),trade_count=inv["trade_count"],source="M6 verified fills only; excludes unrelated BTC")
    def capital():
        opening=_opening(session,portfolio,account)
        at,_,deposits=capital_history(session,portfolio,account,opening)
        principal=net_principal([CapitalMovement(**opening["event"]),*deposits],as_of=at)
        return dict(last_checkpoint=ms(at),historical_net_principal_usdt=money(principal),
                    movements_after_opening=len(deposits),
                    source="M6 sealed checkpoint; no inference of current spendable funds")
    def earnings():
        principal,rewards,_,pending=m6_earn.journal(session,portfolio,account)
        view=safe(lambda:s2_principal_only.prefund_view(session,portfolio,account))
        result=dict(settled_principal_usdt=money(principal),settled_rewards_usdt=money(rewards),
                    restricted_projection_usdt=money(view.principal) if view else UNKNOWN,pending=pending is not None,
                    spot_excluded_usdt=money(view.spot_withheld) if view else UNKNOWN,
                    source="Earn journal + original one-purpose S2 bridge; do not sum")
        for log in rows(m6_earn.EVENT):
            x=json.loads(log.payload)
            if x["owner"]==[portfolio,account]:
                r=x.get("opening") or {}
                result.update(last_operation=x["transfer"]["operation"],state=x["state"],
                              opening_at=safe(lambda:ms(r["observed_at"])),historical_earn_total_usdt=safe(lambda:money(r["earn_total"])),
                              historical_spot_free_usdt=safe(lambda:money(r["spot_free"])))
                break
        # This is a historical reconciliation point, never current trading capacity.
        if (result.get("state")=="SETTLED" and not result["pending"] and r and "spot_delta" in x and
                r.keys()>={"earn_total","spot_free"}):
            result.update(implied_last_earn_usdt=money(Decimal(r["earn_total"])+Decimal(x["transfer"]["amount"])*
                          (1 if x["transfer"]["operation"]=="subscribe" else -1)),
                          implied_last_spot_free_usdt=money(Decimal(r["spot_free"])+Decimal(x["spot_delta"])),
                          measurement="HISTORICAL_TRANSFER_BRIDGE_ONLY_NOT_WALLET")
        return result
    def shorts():
        ledger=s2_execution.ledger(session,[portfolio,account])
        if any(row["action"]=="ENTRY" and (not Decimal(row["intent"]["reserve"]).is_finite() or
                    Decimal(row["intent"]["reserve"])<=0) for row in ledger.values() if row["state"] not in s2_execution.FINAL):
            raise ValueError("RESERVE_UNKNOWN")
        current=[r for r in ledger.values() if r["state"] not in s2_execution.FINAL]
        slots=[r for r in current if r["action"]=="ENTRY"]
        held=sum((Decimal(r["intent"]["reserve"]) for r in slots),Decimal(0))
        latest=sorted(ledger.values(),key=lambda r:r["claimed_at"],reverse=True)[:3]
        return dict(unresolved=sum(r["state"]=="CLAIMED" for r in current),
                    active_requests=len(slots),local_reserve_usdt=money(held),
                    remaining_slots_upper_bound=max(0,4-len(slots)),exchange_positions=UNKNOWN,
                    recent=[dict(at=ms(r["claimed_at"]),action=r["action"],state=r["state"],
                                 outcome=r.get("disposition",{}).get("cause")) for r in latest])
    return dict(signal=safe(signals),orders=safe(orders),inventory=safe(spot),
                capital=safe(capital),earn=safe(earnings),astar=safe(shorts))


def pulse(folder, at):
    h=json.loads(private_file(folder/"s2-health.json",0o600).read_bytes())
    age=at-h["observed_at"]
    if not 0 <= age <= 60_000:
        return dict(fresh=False,observed=ms(h["observed_at"]))
    return dict(fresh=True,local_short_assets=h.get("live_positions"),
                delivery=h.get("delivery_state"),observed=ms(h["observed_at"]),stream=h["stream_ready"],
                window=ms(h["last_scan_window"]) if h.get("last_scan_window") else None,
                completed=ms(h["last_scan_completed_at"]) if h.get("last_scan_completed_at") else None,
                scan=h.get("scan"),candidates=h.get("candidates"),
                affected=h.get("affected"),entry_outcomes=h.get("entry_results"),admission=h["admission"],
                protection=h["risk"],faults=h["active_faults"],queued=h["pending_notifications"],
                platform_ack_at=ms(h["last_ack"]["at"]) if h.get("last_ack") else None)


def position_view(config, evidence, *, journal, heartbeat, review, now):
    active_cap=evidence["ASTAR"].get("cap")
    cap=min(Decimal(active_cap),Decimal(config["astar_limit_usdt"])) if active_cap else None
    reserved=(journal.get("astar") or {}).get("local_reserve_usdt")
    values={}
    for name in WINDOWS:
        row = evidence[name]
        field=next(k for k,v in ops.NAMES.items() if v==name)
        gate=config[field]
        if name=="GLDM":
            gate=gate is not None
        values[name]=dict(schedule=schedule(name,now),new_operations=gate,
                          authority="VALID" if row.get("authorized") is True else ("MANUAL_REMINDER_ONLY"
                                    if name=="GLDM" else "UNVERIFIED_OR_OFF"),
                          execution="NEVER" if name=="GLDM" else "UNKNOWN_RECHECK_AT_RUNTIME",
                          qualification="SOURCE_PASSED" if row["allowed"] else "UNVERIFIED_OR_OFF",
                          performance="UNKNOWN_NO_VERIFIED_ATTRIBUTION")
    values["M6"].update(signal=journal.get("signal"),orders=journal.get("orders"),
                        capital=journal.get("capital"),inventory=journal.get("inventory"),
                        next_step="原月初按动态合格本金复核，暂停只拒新买")
    values["EARN"].update(mode=evidence["EARN"]["mode"],journal=journal.get("earn"),
                          limits={k:evidence["EARN"].get(k) for k in ("max_transfer_usdt","max_principal_usdt","sweep_all_idle")},
                          next_step="闲资申购不影响赎回、在途核对；非月初首日才可新增")
    values["ASTAR"].update(name="Astar 双顶做空策略",pulse=heartbeat,ledger=journal.get("astar"),
                            approved_limit_usdt=active_cap,operating_limit_usdt=str(cap) if cap is not None else None,
                            over_limit=True if cap is not None and reserved and Decimal(reserved)>cap else
                            False if cap is not None and reserved else None,
                            next_step="手动预置、M6 优先、逐仓一倍；超限停止新增，不强平或转钱")
    values["GLDM"].update(policy_target=evidence["GLDM"].get("target"),latest=review,
                         deviation_pct=config["gldm_deviation_pct"],next_step="按政策黄金中枢月检，只提醒本人手动调仓")
    return values


def directory_state(portfolio):
    """Read through the same signed projection; absence is not a deployed write switch."""
    folder = ops.directory()
    if folder is None:
        return dict(source="ORIGINAL_ONLY",revision=0,version=None,values=ops.DEFAULT.copy(),
                    history=[],write_scope=[],runtime_receipt=None)
    values,version,rows,auth,_ = ops.projection(folder,portfolio)
    def observed(label):
        stamp=json.loads(private_file(folder/("runtime-"+label+".json"),0o600).read_bytes())
        return stamp["at"] if stamp["portfolio"]==portfolio and stamp["version"]==version else None
    ack = {name:safe(lambda:observed(name)) for name in WINDOWS}
    recent=[dict(revision=i,field=r["approval"]["field"],before=r["approval"]["before"],
                 after=r["approval"]["after"],at=r["recorded_at"],version=ops.fingerprint(r["approval"]))
            for i,r in enumerate(rows,1)]
    return dict(source="ORIGINAL_AND_SIGNED_REDUCTIONS",revision=len(rows),version=version,values=values,
                history=recent[-10:],write_scope=auth["fields"] if auth["expires_at"]>time.time() else [],
                runtime_receipt=ack)


def status(config, *, clock=time.time):
    portfolio=config["portfolio_id"]
    now=int(clock()*1000)
    root,account=safe(lambda:host_identity(portfolio),(None,None))
    evidence=qualifications(portfolio,account,now)
    state=safe(lambda:directory_state(portfolio))
    journal={}
    if root is not None and account:
        try:
            with scoped_reader(config["database_path"],config["database_contract_path"],portfolio) as session:
                journal=read_ledger(session,portfolio,account)
        except Exception:
            journal={}
    heartbeat=safe(lambda:pulse(root,now)) if root and evidence["ASTAR"]["authorized"] else None
    review=safe(lambda:json.loads(private_file(ops.observation_directory(portfolio)/RECEIPT,0o600).read_bytes()))
    if review and (not isinstance(review,dict) or review.get("portfolio")!=portfolio):
        review=None
    default = ops.DEFAULT if state else dict(m6_buy=None,astar_entry=None,earn_subscribe=None,
                                              astar_limit_usdt=0,gldm_deviation_pct=None)
    settings=state["values"] if state else default
    at=datetime.fromtimestamp(now/1000,timezone.utc)
    rows=position_view(settings,evidence,journal=journal,heartbeat=heartbeat,review=review,now=at)
    for label,row in rows.items():
        if label=="GLDM":
            row["manual_target_only"]=True
            row["result_current"]=safe(lambda:qualified_gold(portfolio,settings["gldm_deviation_pct"],at))
        row["runtime_observation"]=safe(lambda: cycle_receipt(portfolio,label))
        if not state:
            row["new_operations"]=False
            row["entry_block"]="OVERLAY_UNREADABLE"
        elif not row["new_operations"]:
            row["entry_block"]="PAUSED_NEW_ONLY"
        elif not evidence[label]["allowed"]:
            row["entry_block"]="ORIGINAL_AUTHORITY_OR_POLICY_UNVERIFIED"
        else:
            row["entry_block"]="UNKNOWN_RECHECK_REQUIRED"
        row["consumer_version"]=safe(lambda:consumer_version(portfolio,label,state))
        row["service_runtime"]=service_receipt(portfolio,label,now)
        row["commit_capable"]=(os.environ.get("WEALTHPILOT_QUANT_CHAT")=="owner" and
                row["service_runtime"]["registered"] is True and evidence[label]["allowed"] and
                any(ops.NAMES[k]==label for k in (state or {}).get("write_scope",[])))
        row["available_to_spend"]=UNKNOWN
        row["gate_meaning"]="仅为新增操作配置，不代表资金、交易或调度已就绪"
        row["alarm_source"]="现役私有 Telegram，API 收执不等同本人确认" if label in ("ASTAR","GLDM") else "原调度结果，无独立送达证据"
        row["risk_gates"]="原订单终态、保护、资金、行情和权限逐次资格检查，禁止推断已放行"
        row["last_business_check"]=row["runtime_observation"] or (
            heartbeat.get("completed") if heartbeat and label==ASTAR else review.get("checked_at")
            if label=="GLDM" and review else None)
    pocket=journal.get("earn") or {}
    rows["EARN"]["historical_balance"]={k:pocket.get(k) for k in
        ("opening_at","historical_earn_total_usdt","historical_spot_free_usdt")}
    rows["EARN"]["pending_reconciliation"]=pocket.get("pending")
    rows["ASTAR"]["wallet_boundary"]="仅同户独立已清预置；旧合约余额、现货、Earn、限额均不可推断实际保证金"
    rows["ASTAR"]["last_scan_reason"]=(heartbeat or {}).get("scan") if (heartbeat or {}).get("fresh") else UNKNOWN
    rows["ASTAR"]["reserve_headroom_upper_bound_usdt"]=None
    ledger=journal.get("astar") or {}
    limit=rows["ASTAR"]["operating_limit_usdt"]
    if limit is not None and ledger.get("local_reserve_usdt") is not None:
        room=Decimal(limit)*Decimal(".9")-Decimal(ledger["local_reserve_usdt"])
        rows["ASTAR"]["reserve_headroom_upper_bound_usdt"]=money(max(room,Decimal(0)))
        rows["ASTAR"]["reserve_blocks_new"]=room<=0
    for label in ("M6","EARN","ASTAR"):
        rows[label]["wallet_qualified_at"]=None
    rows["EARN"]["income_scope"]="只计既有核验奖励。未归属尾差、待结申购不计可用本金。"
    rows["ASTAR"]["cash_envelope_upper_bound_usdt"]=limit
    rows["ASTAR"]["reserve_scope"]="仅本地在途预留。钱包余额、交易所仓位与可开金额待原链现场重核。"
    rows["M6"]["capital_scope"]="M6 优先按合格动态本金；审计头寸与净成交现金流不可视为当前钱包或策略利润"
    rows["GLDM"]["execution"]="NEVER"
    rows["M6"]["policy_reference"]=evidence["GLDM"].get("binding")
    rows["ASTAR"]["performance"]="UNKNOWN_NO_SETTLED_FEES_AND_FUNDING_ATTRIBUTION"
    rows["EARN"]["performance"]="HISTORICAL_SETTLED_SPOT_REWARDS_ONLY" if journal.get("earn") else UNKNOWN
    rows["ASTAR"]["remaining_reserve_basis"]="最多为运营限额的 90% 减本地占用。共享池、风控、钱包和交易所约束可以继续降至零。"
    for bucket in rows.values():
        bucket["evidence_gaps"]=[k for k,v in bucket.items() if v is None or v==UNKNOWN]
    if heartbeat and heartbeat.get("fresh"):
        rows["ASTAR"]["last_business_check"]=heartbeat.get("completed") or heartbeat.get("observed")
        rows["ASTAR"]["last_gate"]=heartbeat.get("admission")
        rows["ASTAR"]["alert_queue"]=heartbeat.get("queued")
    rows["GLDM"]["monitoring"]=safe(lambda:qualified_gold(portfolio,settings["gldm_deviation_pct"],at))
    if state and (os.environ.get("WEALTHPILOT_QUANT_CHAT")!="owner" or not state["version"]):
        state["write_scope"]=[]
    state = state or {"source":"UNVERIFIED"}
    return dict(status="PARTIAL",as_of=at.isoformat(),versioned_controls=state,
                strategies=rows,shared_pool="USDT 预置已计入共享池。M6 优先，Earn 是现金形态，禁止跨钱包相加。",
                source="本机既有审计、有效授权与冻结输入。缺证为 UNKNOWN。只读，不刷新账户。",
                live_balances=dict(available=UNKNOWN,settled_at=None,owner="4.1 + 4.5 fresh qualification at decision"),
                rollback="按历史原值重新预览、重新独立确认，追加新版本；不得重放旧版本、订单或样本。")


def service_receipt(portfolio,label,at):
    def observed():
        a=ops.observe_host(portfolio,label,at)
        return dict(observed=ms(a["at"]),registered=label in a["registered"],
                    next_fire=a["registered"].get(label),source="original_scheduler")
    return safe(observed,dict(registered=None,source="NO_FRESH_HOST_RECEIPT"))


def cycle_receipt(portfolio,label):
    folder=ops.observation_directory(portfolio)
    doc=json.loads(private_file(folder/("cycle-"+label+".json"),0o600).read_bytes())
    ops.require(doc["portfolio"]==portfolio)
    return {k:doc[k] for k in ("at","result")}


def consumer_version(portfolio,label,state):
    folder=ops.directory()
    code="astar_entry" if label==ASTAR else next(k for k,n in ops.NAMES.items() if n==label)
    candidate=ops.projection(folder,portfolio)[0]
    ops.require(state["values"]==candidate)
    return dict(projected=candidate[code],host_gate_observed=bool((state["runtime_receipt"] or {}).get(label)),
                scope="OWNER_PROJECTION_ONLY",trade_evidence=False)


def handle(config, operation, args, *, clock=time.time):
    """Route-only private MCP adapter. No caller-selected host, account, module or key."""
    from .quant_ops import ENV
    from app.shared_sqlite import load_contract, check_file
    portfolio=config["portfolio_id"]
    path=Path(config["database_contract_path"])
    contract=load_contract(path)
    ops.require(type(portfolio) is int and contract["portfolio_id"]==portfolio)
    check_file(config["database_path"],contract)
    os.environ["WEALTHPILOT_SQLITE_CONTRACT"]=str(path)
    os.environ["WEALTHPILOT_DB_PATH"]=str(config["database_path"])
    from app.database import DB_PATH
    ops.require(Path(DB_PATH).resolve(strict=True)==Path(config["database_path"]).resolve(strict=True))
    if os.environ.get(ENV):
        ops.require(ops.directory().parent==path.resolve().parent)
    if operation=="get_strategy_status" and args=={}:
        return status(config,clock=clock)
    if operation not in {"preview_strategy_config","commit_strategy_config"}:
        raise ValueError("UNKNOWN_OPERATION")
    if operation=="commit_strategy_config" and (
            os.environ.get("WEALTHPILOT_QUANT_CHAT")!="owner" or not os.environ.get(ENV)):
        raise ValueError("OWNER_OPERATIONS_NOT_INSTALLED")
    preview=operation=="preview_strategy_config"
    require_keys={"field","value"} if preview else {"field","value","candidate","expires_at","signature"}
    ops.require(set(args)==require_keys)
    field,value=args["field"],args["value"]
    ops.validate(field,value)
    name=ops.NAMES[field]
    if preview and (not os.environ.get(ENV) or os.environ.get("WEALTHPILOT_QUANT_CHAT")!="owner"):
        card=status(config,clock=clock)
        state=card["versioned_controls"]
        return dict(status="READ_ONLY_PREVIEW",strategy=name,field=field,before=state.get("values",{}).get(field),
                    after=value,version=state.get("version"),effect=ops.EFFECT[field],
                    exposure_at_preview=card["strategies"][name],manual_transfer=False,trading_authority=False,
                    blocker="OWNER_OPERATIONS_NOT_INSTALLED",commit_allowed=False)
    def evidence():
        _,account=host_identity(portfolio)
        source=qualifications(portfolio,account,int(clock()*1000))[name]
        if field=="astar_limit_usdt" and (not source["allowed"] or Decimal(value)>Decimal(source["cap"])):
            raise ValueError("REQUIRES_NEW_AUTHORITY")
        # No resumed or raised overlay can acquire a new funding scope.
        if not preview:
            ops.attached(portfolio,name,int(clock()*1000))
        return source
    proof=None if preview else (args["candidate"],args["expires_at"],args["signature"])
    response=ops.manage(portfolio,field,value,evidence=evidence,proof=proof,clock=clock)
    if preview:
        exposure=status(config,clock=clock)["strategies"][name]
        if field=="astar_limit_usdt":
            exposure["local_reserve_after_change"]=safe(lambda:
                "BLOCK_NEW_ONLY" if Decimal(exposure["ledger"]["local_reserve_usdt"])>=Decimal(value)*Decimal(".9")
                else "BELOW_LOCAL_BOUND_REAL_CASH_UNVERIFIED",UNKNOWN)
            exposure["post_change_reserve_ceiling_usdt"]=money(Decimal(value)*Decimal(".9"))
        host_ready=safe(lambda:(ops.attached(portfolio,name,int(clock()*1000)),True)[1],False)
        return response | dict(strategy=name, host_ready=host_ready,
                               blocker=None if host_ready else "FRESH_ORIGINAL_JOB_REQUIRED",
                               original_authority="unchanged; rechecked on commit and every entry",
                               current_scope="新风险/新申购，原在途继续；不撤单、不改本金、授权、信号或调度。",
                               exposure_at_preview=exposure)
    try:
        readback=directory_state(portfolio)
        if response["applied_version"]!=readback["version"]:
            return response | dict(effect_state="SUPERSEDED",current_version=readback["version"])
        receipt=consumer_version(portfolio,name,readback)
        return response | dict(effect_state="CONSUMER_READ" if receipt["host_gate_observed"] else "PENDING_CONSUMER",
                               readback=readback["values"],gate=receipt,
                               note="追加回执不授予交易权；下一次实际调度另核。")
    except Exception:
        return response | dict(effect_state="READBACK_UNAVAILABLE")
