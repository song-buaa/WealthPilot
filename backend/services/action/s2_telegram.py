"""One owner-only Telegram route for the existing independent S2 watch. No trading commands."""
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import secrets
from datetime import datetime, timezone, timedelta
import ssl
import time
from urllib.parse import urlencode, urlsplit

from app.shared_sqlite import private_file
from .s2_heartbeat import transition, write_file
from .s2_health_receipt import _ALLOWED
from .s2_astar import HOUR, POOL
from .s2_observation import check_dir

ROUTE = "s2-telegram-private.json"
ACK = "s2-watch-acks.json"
QUEUE = "s2-watch-state.json"
PATTERN = re.compile(r"[1-9][0-9]{5,14}:[A-Za-z0-9_-]{30,65}")
TITLES = {
    "ENTRY_GATE_BLOCKED":"新开仓风险或资格未过", "ENTRY_DISABLED":"开仓暂停","RULE_UNQUALIFIED":"策略门禁阻断",
    "SCHEDULER_STALE":"策略轮询停止","CLOCK_INVALID":"时钟异常","SCAN_MISSING":"正式整点检查缺失",
    "SCAN_INCOMPLETE":"整点检查未完成","STREAM_UNQUALIFIED":"行情不合格",
    "HEARTBEAT_INVALID":"心跳损坏","HEARTBEAT_UNAVAILABLE":"心跳不可读",
    "ENTRY_UNRESOLVED":"订单结果待核，禁止追单","PROTECTION_UNKNOWN":"保护待核",
    "RUNTIME_FAILURE":"运行异常","CONNECTION_UNQUALIFIED":"连接异常",
    "SCAN_INVALID":"整点证据异常","PAPER_FAULT":"独立模拟历史异常，观察与实盘分开核验",
    "STARTUP_UNVERIFIED":"启动待验","CONTRACT_UNAVAILABLE":"运行目录不可读",
    "JOURNAL_UNKNOWN":"告警队列不可读","TEST":"本人通道验证，无交易",
    "TELEGRAM_FAILED":"上次投递失败，请检查通道","EXECUTION_DENIED":"开仓申请未通过",
    "PAUSED":"新仓暂停","REVIEW_WINDOW":"准入结果不完整",
}
TITLES.update(LOOKUP_THROTTLED="交易所限频，等待原定退避",PREFUND_M6_GAP_UNKNOWN="优先资金未核",
              PREFUND_M6_MANUAL_REVIEW="资金优先级待本人核对",QUALIFIED_INPUT_UNAVAILABLE="开仓证据不齐",
              PROTECTION_RECONCILIATION_BLOCKED="保护对账受阻",PROTECTION_RESIZE_REQUIRED="保护覆盖待核")
TITLES.update(UNGUARDED="持仓缺少保护", FLAT_HELD="外部平仓已核，原单待查")
for items in _ALLOWED.values():
    for code in items:
        TITLES.setdefault(code,"准入或风险异常 "+code)
for asset in POOL:
    TITLES["ENTRY_RESULT_"+asset]="开仓检查结果"
    TITLES["SHORT_OPEN_"+asset]=asset+" 已确认开空"
STAGES={"OPEN":"首报","ESCALATED":"升级","SUMMARY":"状态摘要","RECOVERED":"解除"}


def require(ok):
    if not ok:
        raise ValueError("S2_TELEGRAM_REFUSED")


def tunnel():
    """Use only the approved local CONNECT route. TLS ends at the official Bot host."""
    import urllib.request as request
    url = request.getproxies().get("https")
    if not url:
        return http.client.HTTPSConnection("api.telegram.org",443,timeout=5,context=ssl.create_default_context())
    parts = urlsplit(url)
    require(parts.scheme=="http" and parts.hostname in ("127.0.0.1","localhost","::1") and parts.port
            and parts.username is None and parts.password is None and not parts.query
            and parts.path in ("","/") and not parts.fragment)
    connection=http.client.HTTPSConnection(parts.hostname,parts.port,timeout=5,context=ssl.create_default_context())
    connection.set_tunnel("api.telegram.org",443)
    return connection


def api(token, op, **fields):
    require(op in {"getMe","getUpdates","sendMessage","getWebhookInfo"} and PATTERN.fullmatch(token))
    conn=tunnel()
    try:
        conn.request("POST","/bot"+token+"/"+op,urlencode(fields),
                     {"Content-Type":"application/x-www-form-urlencoded"})
        with conn.getresponse() as response:
            require(response.status==200)
            body=json.loads(response.read(1048577))
            require(body["ok"] is True)
            return body["result"]
    except Exception:
        raise OSError("S2_TELEGRAM_API_FAILED") from None
    finally:
        conn.close()


def verified(doc):
    require(set(doc)=={"bot","private","token","verified_at","receipt","binding"})
    require(type(doc["private"]) is int and doc["private"]>0 and type(doc["bot"]) is int
            and doc["bot"]>0 and PATTERN.fullmatch(doc["token"])
            and doc["token"].split(":")[0]==str(doc["bot"]) and doc["verified_at"]>0
            and type(doc["receipt"]) is int and doc["receipt"]>0 and doc["binding"]=="PO_PRIVATE_ECHO_V1")
    return doc


def private_challenge(updates, proof, since):
    people=set()
    for update in updates:
        note=update.get("message",{})
        peer, sender=note.get("chat",{}),note.get("from",{})
        if (note.get("text")=="/start "+proof and note.get("date",0)>=since
                and peer.get("type")=="private" and sender.get("is_bot") is False
                and type(sender.get("id")) is int and sender["id"]==peer.get("id")
                and not any(k in note for k in ("forward_origin","via_bot","sender_chat","business_connection_id"))):
            people.add(sender["id"])
    require(len(people)==1)
    return people.pop()


def post(doc, body, transport=api):
    # No redirects, arbitrary destinations, groups or callbacks.
    user=doc["private"]
    require(type(user) is int and user>0)
    res=transport(doc["token"],"sendMessage",chat_id=user,text=body,protect_content="true")
    require(res["chat"]["type"]=="private" and res["chat"]["id"]==user
            and res["from"]["id"]==doc["bot"] and res["from"]["is_bot"] is True
            and type(res["message_id"]) is int and res["message_id"]>0 and res["text"]==body)
    return res["message_id"]


def enroll(folder):
    """Run only by the owner at the interactive Mini terminal. No automatic re-binding."""
    import getpass
    import sys
    import warnings
    # getpass must never silently echo under an unqualified terminal.
    warnings.simplefilter("error", getpass.GetPassWarning)
    require(sys.stdin.isatty() and sys.stderr.isatty())
    check_dir(folder)
    explicit=folder/ROUTE
    require(not explicit.exists() and not explicit.is_symlink())
    token=getpass.getpass("只输入你本人专用于本策略的新 Bot Token（不回显）：").strip()
    bot=api(token,"getMe")
    require(bot["is_bot"] is True and str(bot["id"])==token.split(":")[0]
            and not api(token,"getWebhookInfo")["url"])
    require(re.fullmatch(r"[A-Za-z0-9_]{5,32}",bot["username"]))
    proof=secrets.token_urlsafe(24)
    since=int(time.time())-2
    print("请核本人机器人 @"+bot["username"]+"，只在与它的私人对话发送 /start "+proof,flush=True)
    input("发送后回车，5分钟内有效。")
    updates=api(token,"getUpdates",limit=100,timeout=0,allowed_updates='["message"]')
    require(int(time.time())-since<300 and len(updates)<100)
    peer=private_challenge(updates,proof,since)
    doc=dict(bot=bot["id"],token=token,private=peer)
    code=secrets.token_hex(5)
    receipt=post(doc,"WealthPilot Astar 双顶做空策略｜私人收件测试，无交易。请仅在本人本机终端输入 "+code)
    require(secrets.compare_digest(input("请将私聊中收到的验证码输入此处：").strip(),code)
            and int(time.time())-since<360)
    write_file(explicit,verified(doc|dict(binding="PO_PRIVATE_ECHO_V1",verified_at=int(time.time()*1000),receipt=receipt)))
    print("本人实收核验完成。仅告警。")


def load(path, initial=None):
    if initial is not None and not path.exists() and not path.is_symlink():
        return initial
    with private_file(path,0o600).open("rb") as f:
        raw=f.read(2_000_001)
    require(len(raw)<=2_000_000)
    data=json.loads(raw)
    require(type(data) is dict)
    return data


# Only transient checks inside the one-minute decision window can wait.
_CHECKS = {"ENTRY_GATE_BLOCKED", "QUALIFIED_INPUT_UNAVAILABLE", "SCAN_INCOMPLETE", "SCAN_MISSING"}
_DOWN = {"SCHEDULER_STALE", "CLOCK_INVALID", "HEARTBEAT_INVALID", "HEARTBEAT_UNAVAILABLE",
         "JOURNAL_UNKNOWN", "CONTRACT_UNAVAILABLE", "RUNTIME_FAILURE", "CONNECTION_UNQUALIFIED",
         "HOST_BINDING_UNAVAILABLE"}
_REVIEW = {"RESULT_UNKNOWN", "ENTRY_UNRESOLVED", "RECONCILIATION_REQUIRED", "FACTS_UNQUALIFIED"}
_CASH = {"M6_PRIORITY", "PREFUND_M6_MANUAL_REVIEW", "PREFUND_M6_GAP_UNKNOWN",
         "PREFUND_WALLET_UNQUALIFIED", "PREFUND_CLOSE_EVIDENCE_REQUIRED"}
_RESULTS = {
    "LOCAL_VETO": "下单前最后一次安全检查没通过，订单没有发给币安。",
    "WINDOW_CLOSED": "下单时间已过，订单没有发给币安。",
    "NEVER_DISPATCHED": "本轮结束前没有发出订单。",
    "NATIVE_REJECTION": "已向币安提交订单，币安拒绝了这笔订单。",
    "ZERO_FILL": "已向币安下单，订单已结束，成交量为零。",
}


def summarize(batch, now, stale):
    latest = {code:items[-1] for code,items in batch.items()}
    view = max(latest.values(), key=lambda e:e["at"])["view"]
    active = {code for code,e in latest.items() if e["stage"] != "RECOVERED"}
    # Existing high-risk facts outrank routine news. A paper outage is separate.
    active |= view["active"] - {"PAPER_FAULT"}
    positions = {k.removeprefix("SHORT_OPEN_") for k in active if k.startswith("SHORT_OPEN_")}
    closed = {k.removeprefix("SHORT_OPEN_") for k in latest if k.startswith("SHORT_OPEN_") and k not in active}
    results = [(code.removeprefix("ENTRY_RESULT_"), e["outcome"])
               for code,events in batch.items() if code.startswith("ENTRY_RESULT_")
               for e in events if e.get("outcome") in _RESULTS]
    uncertain = bool(active & _REVIEW or any(k.startswith("LOOKUP_") for k in active))
    protection = any(k.startswith("PROTECTION_") for k in active)
    down = stale or bool(active & _DOWN)
    title = "本次异常已解除"
    facts = []
    order = "这次检查无法确认是否已下单。"
    risk = "资金和持仓：尚未核实，请以币安账户为准。"
    action = "无需操作，系统会继续检查。"
    if results:
        title = "发现做空机会，本次未成交"
        if all(reason in {"LOCAL_VETO","WINDOW_CLOSED","NEVER_DISPATCHED"} for _,reason in results):
            title = "发现做空机会，未下单"
        order = " ".join(f"{asset}：{_RESULTS[reason]}" for asset,reason in results[:12])
        if len(results) > 12:
            order += f" 共{len(results)}笔，以上列出前12笔。"
        risk = "资金和持仓：本次没有新增仓位，也没有因这笔交易多占用保证金。"
        action = "你无需操作，请勿补单。系统会等待新的机会。"
    if closed:
        facts.append("、".join(sorted(closed))+" 的空头持仓已核对并平仓。")
    if positions:
        title = "已确认持有空头仓位"
        facts.append("、".join(sorted(positions))+" 已做空，价格上涨会造成亏损。")
        if not results:
            order = "开仓单已成交。"
        risk = "资金和持仓：已占用保证金，止损是否有效需另行确认。"
        action = "请核对币安持仓和止损单，勿重复下单。"
    elif closed and not results:
        title = "平仓已确认"
        order = "本次平仓已完成。"
        risk = "资金和持仓：这笔空单已平仓，实际盈亏请看币安账单。"
    if not results and not positions and not closed and active & {"SCAN_INCOMPLETE","SCAN_MISSING","SCAN_INVALID","STREAM_UNQUALIFIED","STARTUP_UNVERIFIED"}:
        title = "行情或信号检查未完成"
        facts.append("行情或信号数据不完整，系统会等待合格数据。")
    if active & {"ENTRY_GATE_BLOCKED","QUALIFIED_INPUT_UNAVAILABLE","PAUSED","ENTRY_DISABLED","RULE_UNQUALIFIED"}:
        if not results and not positions:
            title = "暂时不能开新仓"
        facts.append("开仓条件还没核实，系统已暂停新增仓位。")
    if active & _CASH:
        title = "开仓资金需要核对"
        facts.append("本次可用资金仍需确认。")
        action = "请核对可用余额及定投资金安排，先别补单或划款。"
    if "ENTRY_REJECTED" in active and not results and not positions:
        title = "交易所拒绝了开仓申请"
        order = "该订单已被拒绝，没有成交。"
        risk = "资金和持仓：该笔没有新增仓位。"
    if active & {"TELEGRAM_FAILED","PAPER_FAULT"}:
        if "PAPER_FAULT" in active:
            facts.append("模拟盘记录异常，实盘单独检查。")
        if "TELEGRAM_FAILED" in active:
            facts.append("此前有提醒未能及时发出。")
        if not results and not positions and not closed and active <= {"TELEGRAM_FAILED","PAPER_FAULT"}:
            title = "模拟盘异常" if "PAPER_FAULT" in active else "通知延迟"
            order = "这条提醒本身不涉及下单。"
            risk = "资金和持仓：本次提醒不涉及资金变动。"
    if set(latest) == {"TEST"} and not down and not view["pending"] and active <= {"TEST"}:
        return "Astar 双顶做空策略｜收件测试。仅验证通知，不涉及下单和资金，无需操作。"
    if not active and not results and not positions and not closed and set(latest) <= _CHECKS:
        title = "策略检查已恢复"
        order = "系统会继续寻找下一次机会，本次检查无法确认历史订单结果。"
    if down or uncertain or protection or view["pending"]:
        title = ("请立即检查持仓和止损" if protection else
                 "策略暂停更新" if down else "订单结果未确认")
        if down:
            facts.append("策略的定时检查已中断或无法核实。")
        if protection:
            facts.append("持仓的止损可能未生效。")
        order = (order+" 其他订单仍需核实。" if results or positions else "暂时无法确认订单是否已发出或成交。")
        risk = "资金和持仓：保证金占用、持仓和止损状态尚未核实。"
        action = "请立即查看币安合约的委托、持仓和止损单，切勿重复下单。"
    elif not results and not positions and not closed and not facts and set(latest) - _CHECKS:
        if active:
            title = "策略仍有异常"
            action = "请检查币安委托、持仓和止损单，勿补单。"
        else:
            order = "此前的提醒已解除，仍需以交易所记录确认是否成交。"
    if protection and view.get("stops"):
        title = "请立即核查止损，禁止重复下单"
        facts.append("、".join(view["stops"])+" 的止损请求结果未确认，止损可能尚未生效。")
        order = "开仓已有成交证据，止损仍在只读查证。" if positions & set(view["stops"]) else "保护结果待核，持仓以交易所为准。"
        risk = "新增风险已阻断，未确认的止损不能作为有效保护。"
        action = "请本人立即核对币安合约持仓、条件委托及止损；系统不会重发未决请求。"
    if protection and not view.get("stops") and positions:
        title = "保护复核失败，新增已暂停"
        facts.append("、".join(sorted(positions))+" 上次已证空头，当前止损或止盈覆盖不足或结果未确认。")
        order = "请按风险未受控处理。原请求只核查，不重复下单。"
        risk = "浮亏可能继续扩大，禁止增加仓位。"
        action = "请立即处理已告警的风险；系统继续只读核对未决，勿重复下单。"
    if protection and view.get("exposed"):
        title="紧急：空头持仓未见有效保护"
        facts=["、".join(view["exposed"])+" 交易所仍有做空持仓，未见有效止损委托。"]
        order="开仓已成交，保护未确认；系统只查询，不补发。"
        risk="价格上涨仍会扩大亏损；新增风险已阻断。"
        action="请本人立即处理该笔持仓风险，勿重复下单。"
    elif (protection and view.get("external_pair") and set(view["external_pair"]) == set(view.get("stops",()))
          and positions <= set(view["external_pair"])):
        title = "已见外部止损止盈，自动保护仍待对账"
        facts = ["、".join(view["external_pair"])+" 最近核查两张条件单均覆盖空仓全量，触发价与原计划一致。"]
        order = "系统未接管外部委托，原请求只查询。"
        risk = "新增风险仍阻断，仓位或委托变化需重新核对。"
        action = "请勿重复挂单。"
    elif protection and view.get("flat") and set(view["flat"])==set(view.get("stops",())) and positions <= set(view["flat"]):
        title="外部平空成交已核，保护原请求仍待对账"
        facts=["、".join(view["flat"])+" 原空头已由外部成交抵清，最新核查未见持仓及挂单。"]
        order="本次平仓不计为策略止损或止盈。原止损请求仍未确认。"
        risk="原请求和预算锁保留，未恢复新增。"
        action="已平仓请勿再次下单。系统继续只读对账。"
    if any(e["stage"] in {"ESCALATED","SUMMARY"} for e in latest.values()):
        title = "再次提醒，"+title
    # A retry backlog may contain earlier decisions. Never attribute them to the latest hour.
    times = [event["at"] for code, events in batch.items() if code.startswith("ENTRY_RESULT_")
             for event in events]
    if times and min(times)//HOUR != max(e["at"] for e in latest.values())//HOUR:
        facts.insert(0, "包含之前延迟送达的交易结果。")
    stamp = datetime.fromtimestamp(max(e["at"] for e in latest.values())/1000, timezone(timedelta(hours=8)))
    return "\n".join([f"Astar 双顶做空策略｜{title}",f"北京时间 {stamp:%m月%d日 %H:%M}",
                      *facts, "下单情况："+order, risk, "操作建议："+action])


def context(data):
    # Never forward raw logs, exchange receipts, identifiers or account data.
    from .s2_astar import POOL
    names=data.get("pending_stops")
    stops=sorted(set(names) & POOL) if type(names) is list and all(type(k) is str for k in names) else []
    readings=data.get("protection_observations")
    def assets(value):
        if type(readings) is not dict:
            return []
        return [name for name in stops if type(readings.get(name)) is dict
                and readings[name].get("value")==value]
    return dict(exposed=assets("EXPOSED"),external_pair=assets("EXTERNAL_PAIR"),flat=assets("EXTERNAL_FLAT"),
                active=set(data.get("incidents", {})) & TITLES.keys(),stops=stops,
                pending="ENTRY_UNRESOLVED" in data.get("incidents", {}))


def paper_unhealthy(now):
    # Diagnostic only. The paper service cannot confer or remove entry eligibility.
    from .s2_observation import SOURCE
    try:
        h=load(SOURCE/"state/live-health.json")
        stamp=datetime.fromisoformat(h["observed"])
        return (h["hard_fault"] is not False or h["storage_ok"] is not True or stamp.utcoffset() is None
                or not 0 <= now-int(stamp.timestamp()*1000) <= 30_000 or bool(h.get("rewarm")))
    except (ValueError, LookupError, ArithmeticError, OSError, AttributeError, TypeError, RuntimeError):
        return True


def _business(folder, now, extra, current, incoming, state, path, receipts, transport):
    """One private sender. Timer state is independent of the scheduler's audit queue."""
    from copy import deepcopy
    from .s2_owner_notice import daily, digest_date, plan, LOCAL
    # A damaged source is not a healthy, empty account. Keep previous exposure open.
    if current:
        state["last_view"] = {k:current[k] for k in (
            "live_positions","pending_stops","watch_facts","observed_at","incidents") if k in current}
    else:
        current=state.get("last_view",{})
    work=deepcopy(state)
    lines=plan(work,current,extra,now)
    due=digest_date(now)
    day=due and due!=state.get("digest_reserved") and due!=state.get("digest_accepted")
    urgent=any(s.startswith("紧急") or "成交" in s or "外部平仓" in s for s in lines)
    if not lines and day:
        try:
            lines=[daily(current,now)]
        except (ValueError,ArithmeticError,LookupError,TypeError,OSError,OverflowError):
            lines=[daily({},now)]
    else:
        day=False

    ids={e["event_id"] for e in incoming}
    acks={k:v for k,v in receipts.items() if k in ids}

    def consume(sent=None):
        for key in ids-acks.keys():
            ack=dict(event_id=key,at=now)
            if sent is None:
                ack.update(handled=True)
            else:
                ack.update(accepted=True,receipt=sent)
            acks[key]=ack
        if acks!=receipts:
            write_file(path,acks)

    # Carry no payload or unverified position assertions from the legacy writer.
    work.update(outbox=[],incidents={})
    if not lines:
        if work!=state or not (folder/QUEUE).exists():
            write_file(folder/QUEUE,work)
        consume()
        return "NO_CHANGE"
    # Apply backoff only to previously attempted notifications. Always re-plan
    # against current evidence: no retry of stale stops or an earlier healthy digest.
    if now < state.get("retry_at",0) and (not urgent or state.get("retry_kind")==lines):
        return "RETRY_WAIT"
    try:
        doc=verified(load(folder/ROUTE))
    except (OSError,LookupError,ValueError,TypeError,RecursionError,RuntimeError):
        return "OWNER_UNBOUND"
    if day:
        # A network timeout cannot tell us if Telegram accepted the brief.
        # Reserve one daily attempt before I/O. No second digest on ambiguous send.
        state["digest_reserved"]=work["digest_reserved"]=due
        write_file(folder/QUEUE,state)
    try:
        stamp=datetime.fromtimestamp(now/1000,LOCAL)
        body="\n".join(lines) if day else f"Astar 双顶做空策略｜北京时间 {stamp:%m月%d日 %H:%M}\n"+"\n".join(lines)
        message_id=post(doc,body,transport)
    except (OSError,LookupError,ValueError,TypeError,RuntimeError,ArithmeticError):
        state.update(failed=True,retry_at=now+min(300000,15000*2**min(5,state.get("misses",0))),
                     misses=state.get("misses",0)+1,retry_kind=lines)
        write_file(folder/QUEUE,state)
        return "FAILED_RETRY"
    if day:
        work["digest_accepted"]=due
    work.pop("retry_kind",None)
    work.update(last_api_acceptance=now,failed=False,retry_at=0,misses=0)
    write_file(folder/QUEUE,work)
    consume(message_id if not day else None)
    return "API_ACCEPTED_OWNER_UNCONFIRMED"


def notify(folder, now, codes, *, transport=api):
    """Independent launchd single writer. Network operations never hold the trading mutex."""
    check_dir(folder)
    fd=os.open(folder/".s2-watch-lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=load(folder/QUEUE,dict(version=1))
        path=folder/ACK
        receipts=load(path,{})
        extra=set(codes)-{"DELIVERY_UNVERIFIED"}
        try:
            current=load(folder/"s2-incidents.json")
            require(current["schema_version"]==1 and type(current["outbox"]) is list)
            incoming=current["outbox"]
            extra-=set(current["incidents"])
        except (OSError,KeyError,ValueError,TypeError,RuntimeError,RecursionError):
            current,incoming={},[]
            extra.add("JOURNAL_UNKNOWN")
        extra.intersection_update(TITLES)
        extra = {code for code in extra if not code.startswith("ENTRY_RESULT_")}
        return _business(folder,now,extra,current,incoming,state,path,receipts,transport)
