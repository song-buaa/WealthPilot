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
from .s2_astar import POOL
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
for items in _ALLOWED.values():
    for code in items:
        TITLES.setdefault(code,"准入或风险异常 "+code)
for asset in POOL:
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


def summarize(batch, now, stale):
    stamp=datetime.fromtimestamp(now/1000, timezone(timedelta(hours=8)))
    lines=[f"北京时间 {stamp:%m月%d日 %H:%M:%S} · Astar 双顶做空策略"]
    for code,items in sorted(batch.items()):
        latest=items[-1]
        label=TITLES[code]
        stage=STAGES[latest["stage"]]
        if code.startswith("SHORT_OPEN_") and stage=="解除":
            label=code[11:]+" 空仓已对账平仓"
        if code.startswith("SHORT_OPEN_") and latest["stage"] in {"ESCALATED","SUMMARY"}:
            label=code[11:]+" 空头持仓仍在核对"
            stage="持仓复核"
        lines.append(f"{stage}｜{label} · 持续{max(0,(latest['at'] if stage=='解除' else now)-latest['since'])//1000}秒 · {latest['event_id'][:8]}")
    main=next((items[-1]["view"] for items in batch.values()),{})
    lines.append("开仓、持仓和保护待核，调度或心跳异常。" if stale else main["context"])
    lines.append("如有异常请核对本人账户与保护，勿补单。")
    return "\n".join(lines)


def context(data):
    # Use fixed fields only; do not forward arbitrary raw notifications or account data.
    assets=data.get("affected","全池")
    if type(assets) is not str or not set(assets.split(","))<=set(POOL):
        assets="全池"
    admission = "阻断" if data.get("admission")=="阻断" else "仍须原准入"
    risk=data.get("risk")
    safe = risk if risk in {"有未决，保护待核","按原保护流程核查","本地无活动请求，交易所另核"} else "仓位保护待核"
    return dict(context=f"范围 {assets}；开仓 {admission}；{safe}。")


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
        if state.get("failed"):
            extra.add("TELEGRAM_FAILED")
        extra.intersection_update(TITLES)
        transition(state,{k:now for k in extra},now,clear=set(state.get("incidents",{})))
        write_file(folder/QUEUE,state)
        events=incoming+state["outbox"]
        grouped={}
        keys=set()
        for e in sorted(events,key=lambda x:x["at"]):
            if e["event_id"] in receipts:
                continue
            require(e["code"] in TITLES and e["stage"] in STAGES and re.fullmatch("[a-f0-9]{32}",e["event_id"]))
            grouped.setdefault(e["code"],[]).append(e|dict(view=context(current)))
            keys.add(e["event_id"])
        if not grouped:
            if state.get("outbox"):
                state.update(outbox=[],failed=False,retry_at=0)
                write_file(folder/QUEUE,state)
            return "NO_CHANGE"
        if now < state.get("retry_at",0):
            return "RETRY_WAIT"
        try:
            doc=verified(load(folder/ROUTE))
        except (OSError,LookupError,ValueError,TypeError,RecursionError,RuntimeError):
            return "OWNER_UNBOUND"
        try:
            # Deliver a single current-state digest, retaining all prior correlation keys.
            body=summarize(grouped,now,bool(extra-{"TELEGRAM_FAILED","PAPER_FAULT"}))
            receipt=post(doc,body,transport)
        except (OSError,LookupError,ValueError,TypeError,RuntimeError,ArithmeticError):
            state.update(failed=True,retry_at=now+min(300000,15000*2**min(5,state.get("misses",0))),misses=state.get("misses",0)+1)
            write_file(folder/QUEUE,state)
            return "FAILED_RETRY"
        # API acceptance is distinct from owner receipt. Never persist body, token or chat identity.
        pending={e["event_id"] for e in incoming}
        receipts={k:v for k,v in receipts.items() if k in pending}
        receipts.update({k:dict(event_id=k,at=now,accepted=True,receipt=receipt) for k in keys})
        write_file(path,receipts)
        state.update(last_api_acceptance=now,failed=False,retry_at=0,misses=0,outbox=[])
        write_file(folder/QUEUE,state)
        return "API_ACCEPTED_OWNER_UNCONFIRMED"
