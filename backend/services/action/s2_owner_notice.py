"""Private watch. No order capability, wallet access or independent network route."""
from datetime import datetime, timedelta, timezone
from contextvars import ContextVar
from decimal import Decimal, localcontext
from hashlib import sha256

MINUTE = 60_000
LOCAL = timezone(timedelta(hours=8))
CRITICAL = {"JOURNAL_UNKNOWN","HEARTBEAT_INVALID","HEARTBEAT_UNAVAILABLE",
            "CLOCK_INVALID","CONTRACT_UNAVAILABLE","SCHEDULER_STALE","HOST_BINDING_UNAVAILABLE","STARTUP_UNVERIFIED"}
UNKNOWN = {"RESULT_UNKNOWN","RECONCILIATION_REQUIRED","ENTRY_UNRESOLVED","FACTS_UNQUALIFIED"}
MARKET = {"STREAM_UNQUALIFIED","SCAN_MISSING","SCAN_INCOMPLETE","SCAN_INVALID",
          "QUALIFIED_INPUT_UNAVAILABLE","RUNTIME_FAILURE","CONNECTION_UNQUALIFIED","ENTRY_GATE_BLOCKED"}
FUNDS = {"PREFUND_M6_GAP_UNKNOWN","PREFUND_WALLET_UNQUALIFIED","PREFUND_CLOSE_EVIDENCE_REQUIRED","PREFUND_M6_MANUAL_REVIEW"}


CHANNEL = ContextVar("s2_notice", default=None)


def capture(asset, role, order, fills):
    """In-memory tap only. Never change a position read or a dispatch decision."""
    sink = CHANNEL.get()
    if sink is not None and fills:
        try:
            with localcontext() as ctx:
                ctx.prec = 40
                key, value = receipt(asset, role, order, fills)
                sink[key] = value
        except (KeyError, TypeError, ArithmeticError, ValueError, OverflowError):
            return


def receipt(asset, role, order, fills):
    """Only complete, correlated native trade pages. No native identifier in the projection."""
    from .s2_astar import POOL
    if asset not in POOL or role not in {"ENTRY","STOP","TAKE","EXIT","EXTERNAL"}:
        raise ValueError("scope")
    side = "SELL" if role == "ENTRY" else "BUY"
    if not fills or len(fills)>=1000 or type(order["orderId"]) is not int or order["orderId"]<=0:
        raise ValueError("no complete fills")
    units = value = Decimal(0)
    seen = set()
    gross = fee = Decimal(0)
    known=True
    for row in fills:
        if (row["symbol"]!=asset+"USDT" or row["side"]!=side or row["positionSide"]!="SHORT"
                or row["orderId"]!=order["orderId"] or type(row["id"]) is not int or row["id"] in seen):
            raise ValueError("unbound fill")
        qty, price = Decimal(row["qty"]), Decimal(row["price"])
        if not all(x.is_finite() and x>0 and x.adjusted()<15 and -20<=x.as_tuple().exponent<=0
                   for x in (qty,price)):
            raise ValueError("amount")
        seen.add(row["id"])
        if row.get("commissionAsset")=="USDT" and type(row.get("commission")) is str and type(row.get("realizedPnl")) is str:
            gross += Decimal(row["realizedPnl"])
            fee += Decimal(row["commission"])
        else:
            known=False
        units += qty
        value += price*qty
    if units!=Decimal(order["executedQty"]) or order["symbol"]!=asset+"USDT" or order["side"]!=side:
        raise ValueError("incomplete")
    key = sha256(f"{asset}/{side}/{order['orderId']}".encode()).hexdigest()
    qualified=known and gross.is_finite() and fee.is_finite() and fee>=0
    return key, dict(asset=asset,role=role,
                     realized=format(gross,"f") if qualified else None,
                     fees=format(fee,"f") if qualified else None,qty=format(units,"f"),native_at=max(f.get("time",0) for f in fills),
                     price=f"{value/units:.10f}".rstrip("0").rstrip("."),cost=f"{value:.4f}")


def trade_line(f, coverage):
    from .s2_astar import POOL
    asset = f["asset"]
    if asset not in POOL:
        raise ValueError("asset")
    label = {"ENTRY":"开空", "STOP":"止损平空", "TAKE":"止盈平空",
             "EXIT":"策略平空", "EXTERNAL":"外部平空"}[f["role"]]
    qty, price, cost = [Decimal(f[k]) for k in ("qty","price","cost")]
    if not all(v.is_finite() and v>=0 and v.adjusted()<=15 and v.as_tuple().exponent>=-24
               for v in (qty,price,cost)) or qty<=0 or price<=0:
        raise ValueError("invalid totals")
    detail = f"{asset} {label}累计成交 {qty:f} 枚，均价 {price:f}，名义金额 {cost:f} USDT。"
    if f.get("realized") is not None and f.get("fees") is not None:
        gross,fees=Decimal(f["realized"]),Decimal(f["fees"])
        if (all(v.is_finite() and -24<=v.as_tuple().exponent<=0 and v.adjusted()<=15
                for v in (gross,fees)) and fees>=0):
            if f["role"]!="ENTRY":
                detail += f"该单已实现盈亏 {gross:f} USDT，"
            detail += f"该单手续费 {fees:f} USDT。"
    if f["role"]!="ENTRY":
        detail += "实际净损益待核（含手续费和资金费）。"
    return detail + " " + coverage


def classify(data, extra):
    """Risk identity follows the live sample, not a changing diagnostic code."""
    from .s2_astar import POOL
    active = set(data.get("incidents", {})) | set(extra)
    readings = data.get("protection_observations", {})
    positions = set(data.get("live_positions", ())) & POOL
    pending = set(data.get("pending_stops", ())) & POOL
    live = positions | pending
    facts = data.get("watch_facts", {})
    observed = data.get("observed_at", 0)
    # Keep the occupancy identity separate from an inactive stale diagnostic.
    stale_case = bool(data.get("external_exit_review") and data.get("retired_assets")
                      and not data.get("late_conflict") and not live and not data.get("uncertain_entries") and not data.get("scope_changed"))
    if stale_case:
        active = active - {"ENTRY_UNRESOLVED","PROTECTION_UNKNOWN","PROTECTION_RECONCILIATION_BLOCKED"}
    if not live and active & {"PROTECTION_UNKNOWN", "UNGUARDED","PROTECTION_RESIZE_REQUIRED","PROTECTION_RECONCILIATION_BLOCKED"}:
        live = {"全池"}
    risks = {}
    closed = set()
    protected = set()
    for asset in sorted(live):
        sample = facts.get(asset,{})
        observation = readings.get(asset,{})
        recent = 0 <= data["now"]-observed <= 30_000 and observed > 0
        identity = asset+"/"+sample.get("scope", "prior")
        if (asset in pending and observation.get("value")=="EXTERNAL_FLAT"
                and recent and 0 <= data["now"]-observation["at"] < 90_000
                and type(sample.get("stop_at")) is int and observation["claimed"]==sample["stop_at"]):
            closed.add(asset)
            continue
        if (asset in positions and asset not in pending and recent
                and sample.get("protected") is True and not active & {"PROTECTION_UNKNOWN","UNGUARDED","PROTECTION_RESIZE_REQUIRED"}):
            protected.add(asset)
            continue
        fresh = (recent and asset in pending and type(sample.get("stop_at")) is int
                 and observation.get("claimed")==sample["stop_at"]
                 and 0<=data["now"]-observation["at"]<90_000)
        if fresh and observation.get("value")=="EXTERNAL_PAIR":
            risks[identity] = (1, asset+" 已见外部全量止损和止盈，自动保护仍待对账",
                               "请勿重复挂单。新增开仓仍暂停，保护单变化后需复核。")
            continue
        exposed = fresh and observation.get("value")=="EXPOSED"
        risks[identity] = (3 if exposed else 2,asset+(" 空头没有有效止损" if exposed else " 止损及持仓状态尚未核实"),
                           "请立即关注风险。系统只核查原请求，请勿重复下单。")
    material_unknown = active & UNKNOWN or any(c.startswith("LOOKUP_") for c in active)
    if (not live or data.get("uncertain_entries")) and material_unknown:
        risks["order"] = (1,"订单结果尚未核实","系统正在核查，请立即关注风险，请勿重复下单。")
    if data.get("late_conflict"):
        risks["late"] = (3,"原订单出现迟到冲突","新风险暂停，请立即关注，不重复下单。")
    if active & CRITICAL:
        risks["watch"] = (1,"定时检查或私信通道中断","持仓安全尚未核实，请立即检查策略运行。")
    if active & FUNDS or data.get("manual_review"):
        risks["funds"] = (1,"资金归属或占用待核","系统暂停新增风险，请勿重复调拨。")
    if (positions & protected) and active & (MARKET-{"ENTRY_GATE_BLOCKED"}):
        risks["monitor"] = (1,"有仓期间监测受阻","保护状态尚未核实，请立即关注现有持仓。")
    if "PAUSED" in active and positions - protected - closed:
        risks["pause"] = (1,"有仓时执行暂停","持仓保护待核，请立即关注。")
    impairment = bool((active & MARKET and not live) or closed)
    if "M6_PRIORITY" in active and active & MARKET == {"ENTRY_GATE_BLOCKED"} and not closed:
        impairment = False
    # External flat has the verified opening and matching external buy. Historical
    # STOP disposition is still unknown. It can never stand in for live exposure.
    return risks, impairment, closed, protected


def plan(state, data, extra, now):
    """Advance a copy. The private watcher persists it only after API acceptance."""
    from .s2_astar import POOL
    incidents = state.setdefault("notices",{})
    last = state.setdefault("reported",{})
    messages = []
    risks, impaired, closed, protected = classify(data | {"now":now}, extra)
    seen = state.setdefault("fills",{})
    receipts = data.get("fill_notes",{})
    first_launch=not state.get("first_projection")
    state.setdefault("first_projection",now)
    for key, fact in receipts.items():
        if fact.get("native_at") and not 0 <= now-fact["native_at"] <= 24*60*MINUTE:
            # Do not broadcast a previous day's entry as a new live trade on migration.
            continue
        if (first_launch and fact.get("native_at") and now-fact["native_at"]>90_000
                and fact["asset"] in data.get("retired_assets",())):
            seen[key]=fact["qty"]
            continue
        if key not in seen or Decimal(fact["qty"]) > Decimal(seen[key]):
            coverage = ("止损止盈均已核实。" if fact["asset"] in protected else
                        "最新核实已无持仓，原止损结果未知。" if fact["asset"] in closed else "保护状态待核。")
            text=trade_line(fact,coverage)
            if fact["role"]!="ENTRY" and fact["asset"] not in closed:
                text+=" 余仓与其余保护继续逐项核对。"
            messages.append(text)
            seen[key]=fact["qty"]
    for event in data.get("outbox",[]):
        asset = event["code"].removeprefix("SHORT_OPEN_")
        if (asset in POOL and event["stage"]=="OPEN" and asset in data.get("live_positions",[]) and asset not in closed
                and not any(f["asset"]==asset and f["role"]=="ENTRY" for f in receipts.values())):
            key="legacy/"+event["ref"]
            if key not in seen:
                seen[key]="1"
                messages.append(asset+" 已确认开空，数量、均价、名义金额待核，保护待核。")
    if (not data.get("live_positions") and not data.get("pending_stops") and data.get("external_exit_review")
            and not data.get("late_conflict") and 0<=now-data.get("observed_at",0)<=30_000):
        for asset in data.get("retired_assets",[]):
            if asset not in POOL:
                continue
            marker=data.get("retired_scopes",{}).get(asset)
            if not marker or marker in state.setdefault("retirements",{}):
                continue
            if asset+"/"+marker not in last:
                messages.append(asset+" 外部平仓已核实，原仓风险占用已解除。原止损请求结局仍未知，请勿重复平仓。开仓资格另行核定。")
            state["retirements"][marker]=True
    if impaired:
        risks["ordinary"]=(0,"新开仓检查持续受阻","系统自动重查，未取得完整证据前暂停新增。")
    for k,(level,label,action) in risks.items():
        item=incidents.setdefault(k,dict(start=now))
        item.pop("clearing",None)
        elapsed=now-item["start"]
        if elapsed < 0:
            raise ValueError("clock regression")
        prior=last.get(k)
        if not level:
            if elapsed<=15*MINUTE or prior:
                continue
        elif prior and level<=prior["level"] and now<prior["due"] and not (
                "/" in k and level == 1 < prior["level"]):
            continue
        stage="再次提醒" if prior else ("紧急" if level else "运行提醒")
        messages.append(f"{stage}：{label}。{action}")
        last[k]=dict(level=level,due=now+(5 if not prior or level>prior["level"] else 30)*MINUTE)
    for asset in sorted(closed):
        identity=asset+"/"+data.get("watch_facts",{}).get(asset,{}).get("scope","prior")
        if identity not in incidents and state.get("last_flat",{}).get(asset)!=identity:
            messages.append(asset+" 原仓已由外部平仓，当前未见持仓或挂单。原止损结果未知，继续核查，请勿重复平仓。")
        state.setdefault("last_flat",{})[asset]=identity
    for k in sorted(set(incidents)-risks.keys()):
        if k in {"order","funds","monitor","pause"} and (
                not data.get("observed_at") or now-data["observed_at"]>30_000 or "watch" in risks):
            continue
        asset=k.split("/")[0]
        if k=="ordinary" and now-incidents[k].setdefault("clearing",now)<MINUTE:
            continue
        if k in last:
            if (k=="order" and closed or k in {"monitor","pause"} and closed and not risks):
                last.pop(k)
                incidents.pop(k)
                continue
            if asset in closed:
                messages.append(asset+" 外部平仓已核，原仓风险解除。原止损请求结果未知，继续对账，请勿重复平仓。")
            elif asset in protected:
                messages.append(asset+" 已核到覆盖持仓的止损和止盈。")
            elif (asset in POOL and asset in data.get("retired_assets",())
                  and data.get("retired_scopes",{}).get(asset)==k.split("/")[-1]):
                messages.append(asset+" 原仓占用已核销，保护请求历史结果仍未知，无需重复操作。")
            elif asset in POOL:
                # Missing observations cannot clear a previously verified risk.
                continue
            else:
                messages.append("此前"+("开仓检查故障" if k=="ordinary" else "告警")+"已解除，其他风险独立跟踪。")
            last.pop(k)
        incidents.pop(k)
    # Only retain cumulative facts still visible in the bounded source.
    if len(seen)>256:
        state["fills"]={k:v for k,v in seen.items() if k in receipts or k in
                        {"legacy/"+ev["ref"] for ev in data.get("outbox",[])}}
    # Retire the prior transient incident only after a truly qualified cycle;
    # the scope match above prevents reusing an earlier closure for a new trade.
    return messages


def business_summary(session, owner, now):
    """Reuse the original owner's scope and settlement routines; never poll a venue."""
    from .m6_inventory import inventory
    from .m6_earn import journal
    from .m6_signal_job import read_frozen
    stamp=datetime.fromtimestamp(now/1000,LOCAL)
    result={"asof":now}
    try:
        policy = read_frozen(session,*owner,stamp.date().replace(day=1).isoformat())
        value=inventory(session,*owner)
        result.update(btc=format(value["allocated_btc"],"f"),trades=value["trade_count"])
        if policy is not None:
            result.update(long=policy.long,signal=policy.signal_at)
    except (ValueError,KeyError,ArithmeticError,TypeError,LookupError):
        pass
    try:
        principal,interest,_,pending=journal(session,*owner)
        if pending is None:
            result.update(principal=format(principal,"f"),credited=format(interest,"f"))
        else:
            result["pending"]=True
    except (ValueError,KeyError,ArithmeticError,TypeError,LookupError):
        pass
    return result


def daily(data, now):
    """One local business date, no next-day backfill, no simulation or valuation estimates."""
    def stamp(value):
        if type(value) is int and 0<value<=now:
            return datetime.fromtimestamp(value/1000,LOCAL).strftime("%m-%d %H:%M")
        return "待核"

    def amount(row,k):
        try:
            v=Decimal(row[k])
            if v.is_finite() and -18<=v.as_tuple().exponent<=0 and v.adjusted()<16:
                return f"{v:f}"
        except (KeyError,ArithmeticError,TypeError,ValueError):
            pass
        return "待核"

    from .s2_astar import POOL
    check=data.get("observed_at")
    fresh=type(check) is int and 0<=now-check<=30_000
    active=data.get("incidents",{})
    v=data.get("business",{})
    if type(v.get("asof")) is not int or not 0<=now-v["asof"]<=15*MINUTE:
        v={}
    signal="看多" if v.get("long") is True else "防守" if v.get("long") is False else "待核"
    settled=v.get("trades")
    count=str(settled) if type(settled) is int and settled>=0 else "待核"
    mood="待核"
    if fresh:
        if active.keys() - {"PAPER_FAULT","PAUSED","M6_PRIORITY"} or not data.get("stream_ready"):
            mood="受限，新增资格待核"
        elif "PAUSED" in active:
            mood="新仓暂停"
        else:
            mood={"NO_SETUP":"无机会，正常","CANDIDATE":"有候选，成交另核"}.get(data.get("scan"),"等待检查")
    fills=data.get("fill_notes",{})
    day=datetime.fromtimestamp(now/1000,LOCAL).date()
    todays=[f for f in fills.values() if type(f.get("at")) is int and 0<f["at"]<=now
            and datetime.fromtimestamp(f["at"]/1000,LOCAL).date()==day and f.get("asset") in POOL]
    volume=sum((Decimal(f["cost"]) for f in todays),Decimal(0))
    trading=(f"今日已核 {len(todays)} 单、名义 {volume:.2f} USDT" if todays else "今日未见新增成交回执")
    earn="待勾稽" if v.get("pending") else "已核本金 "+amount(v,"principal")+" USDT"
    day_check = "本月提醒回执待核" if day.day==1 else "本月检查回执待核"
    return "\n".join([f"量化策略简报｜北京 {day:%m月%d日} 09:00",
        f"M6 · 本月信号{signal}（{stamp(v.get('signal'))}），已核 {count} 笔成交，归属 {amount(v,'btc')} BTC。收益待核。",
        f"Astar 双顶做空 · {mood}（扫描 {stamp(data.get('last_scan_completed_at'))}），{trading}，净损益待核。",
        f"USDT 闲资理财 · {earn}，已结利息 {amount(v,'credited')} USDT（账本 {stamp(v.get('asof'))}）。",
        f"GLDM 黄金月检 · 只提醒，{day_check}，持仓与收益待核，不自动交易。"])


def digest_date(now):
    stamp=datetime.fromtimestamp(now/1000, LOCAL)
    return stamp.date().isoformat() if stamp.hour==9 else None
