"""Narrow operational reductions. No policy publishing or trading authority.

One private owner directory shared by the existing consumer and private MCP.
The host installs the public key and empty history; neither is a Chat argument.
"""
from contextlib import contextmanager
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.shared_sqlite import private_file
from backend.services.investment_policy.contracts import canonical
from .s2_astar import MANUAL_PREFUND_CAP

DEFAULT = {"m6_buy": True, "astar_entry": True, "earn_subscribe": True,
           "astar_limit_usdt": int(MANUAL_PREFUND_CAP), "gldm_deviation_pct": 30}
ENV = "WEALTHPILOT_QUANT_OPS_DIR"
DOMAIN = "WP-QUANT-CHAT/1"
TTL = 600
EFFECT = {
    "m6_buy": "仅影响新增 BTC 买入，继续月度信号、降风险卖出、查证及在途结算。",
    "astar_entry": "只管新开空。已有风险的查询、止损、止盈、撤余单、退出继续。",
    "earn_subscribe": "仅切换新增申购。原有赎回、回收、核对及 M6 优先顺序不变。",
    "astar_limit_usdt": "USDT 运营上限。原资金优先和九成上界仍适用；超限只拒新增，不强平、不自动转账。",
    "gldm_deviation_pct": "相对 ACTIVE 黄金中枢的偏离百分比，含边界。下次月检仅提醒手动调仓。",
}
NAMES = {"m6_buy":"M6", "astar_entry":"ASTAR", "earn_subscribe":"EARN",
         "astar_limit_usdt":"ASTAR", "gldm_deviation_pct":"GLDM"}


def require(ok):
    if not ok:
        raise ValueError("QUANT_CONTROL_UNVERIFIED")


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def directory():
    raw = os.environ.get(ENV)
    if raw is None:
        return None
    path = Path(raw)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700)
    return path


def validate(name, value):
    if name not in DEFAULT:
        raise ValueError("NOT_EDITABLE")
    if type(value) is not type(DEFAULT[name]):
        raise ValueError("INVALID_VALUE_TYPE")
    if name == "astar_limit_usdt" and not 1 <= value <= MANUAL_PREFUND_CAP:
        raise ValueError("OUTSIDE_APPROVED_CAP")
    if name == "gldm_deviation_pct" and not 1 <= value <= 100:
        raise ValueError("REMINDER_RANGE_ONLY")


def _verify(key, data, signature):
    require(isinstance(signature,str) and re.fullmatch("[0-9a-f]{128}",signature))
    try:
        key.verify(bytes.fromhex(signature), canonical(data).encode())
    except InvalidSignature:
        raise ValueError("INDEPENDENT_OWNER_SIGNATURE_REQUIRED") from None


def _owner(folder, portfolio):
    auth = json.loads(private_file(folder/"owner.json",0o600).read_bytes())
    require(set(auth) == {"portfolio","public_key","instance","fields","expires_at"}
            and type(portfolio) is int and portfolio == auth["portfolio"] and type(auth["portfolio"]) is int
            and portfolio>0 and re.fullmatch("[0-9a-f]{32}",auth["instance"])
            and isinstance(auth["fields"],list) and set(auth["fields"]) <= DEFAULT.keys()
            and type(auth["expires_at"]) is int)
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(auth["public_key"]))
    return auth, key


def projection(folder, portfolio):
    """Replay signed receipts in order. Corrupt/missing enabled state cannot silently enable new risk."""
    auth,key = _owner(folder, portfolio)
    rows = json.loads(private_file(folder/"history.json",0o600).read_bytes())
    require(type(rows) is list)
    version = fingerprint([DOMAIN,auth["instance"],portfolio,DEFAULT])
    config = DEFAULT.copy()
    for row in rows:
        data = row["approval"]
        _verify(key,data,row["signature"])
        name = data["field"]
        validate(name,data["after"])
        require(set(row)=={"approval","recorded_at","signature"}
                and set(data)=={"domain","instance","portfolio","base","field","before","after","effect","qualification","expires_at"}
                and type(data["portfolio"]) is int and type(data["expires_at"]) is int
                and re.fullmatch("[a-f0-9]{64}",data["qualification"])
                and data["field"] in auth["fields"] and type(row["recorded_at"]) is int
                and row["recorded_at"] < data["expires_at"] <= min(auth["expires_at"], row["recorded_at"] + TTL)
                and data["domain"] == DOMAIN and data["base"] == version
                and data["instance"] == auth["instance"] and data["portfolio"] == portfolio
                and type(data["before"]) is type(config[name]) and data["before"] == config[name]
                and data["after"] != data["before"] and data["effect"] == EFFECT[name])
        config[name] = data["after"]
        version = fingerprint(data)
    return config,version,rows,auth,key


def operations(portfolio, *, consumer=None):
    """Default deployment has no overlay. Damaged installed controls block only new activity."""
    try:
        root = directory()
        if root is None:
            return DEFAULT.copy()
        values, version, rows, _, _ = projection(root,portfolio)
        if rows and consumer:
            record_reader(root,portfolio,version,consumer)
        return values
    except Exception:
        return dict(m6_buy=False,astar_entry=False,earn_subscribe=False,astar_limit_usdt=0,
                    gldm_deviation_pct=None)


def record_reader(root, portfolio, version,consumer):
    """Best-effort runtime observation only. The MCP projection never acknowledges itself."""
    from .s2_heartbeat import write_file
    try:
        require(consumer in NAMES.values())
        path = root/("runtime-"+consumer+".json")
        if not path.exists() or json.loads(private_file(path,0o600).read_bytes()).get("version") != version:
            write_file(path,dict(portfolio=portfolio,version=version,at=int(time.time())))
    except (OSError,ValueError,LookupError,AttributeError):
        pass


def accepts(portfolio, field, *, intent=None, at=None):
    values = operations(portfolio, consumer=NAMES[field])
    if values[field] is not True:
        return False
    if field == "astar_entry" and intent is not None and ENV in os.environ:
        try:
            cap = Decimal(intent["liquid_cap"])
            limit = values["astar_limit_usdt"]
            if cap.is_finite() and cap > limit and limit == MANUAL_PREFUND_CAP and type(at) is int:
                from .s2_shared_entry import FIELD, check_entry
                if FIELD in intent and intent["owner"][0] == portfolio:
                    return check_entry(intent["owner"], at, intent) == 1
            return cap.is_finite() and 0 < cap <= limit
        except (KeyError, TypeError, ArithmeticError, ValueError, IndexError, OSError):
            return False
    return True


def operational_limit(portfolio, eligible):
    """Reduce only the original cash input, before the original reservation math."""
    if ENV not in os.environ:
        return eligible
    return min(eligible, Decimal(operations(portfolio,consumer="ASTAR")["astar_limit_usdt"]))


@contextmanager
def locked(folder):
    with private_file(folder/"owner.json",0o600).open("rb") as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def manage(portfolio, field, value, *, evidence, proof=None, clock=time.time):
    """Stateless preview. CAS commit requires an owner signature from outside the model."""
    from .s2_heartbeat import write_file
    validate(field,value)
    if proof is not None:
        require(type(proof) is tuple and len(proof)==3 and type(proof[1]) is int
                and isinstance(proof[0],str) and re.fullmatch("[0-9a-f]{64}",proof[0])
                and isinstance(proof[2],str))
    folder = directory()
    if folder is None:
        raise ValueError("NO_OPERATOR_INSTALLATION")
    with locked(folder):
        config,version,rows,auth,key = projection(folder,portfolio)
        now = int(clock())
        if proof is not None:
            ref, deadline, signature = proof
            for i,row in enumerate(rows,1):
                ticket = row["approval"]
                if ref == fingerprint(ticket):
                    require((field,value,deadline,signature)==(ticket["field"],ticket["after"],
                            ticket["expires_at"],row["signature"]))
                    return dict(status="ALREADY_RECORDED",revision=i,applied_version=ref,
                                current_version=version,active=ref==version,repeat=True)
        if field not in auth["fields"] or now >= auth["expires_at"]:
            raise ValueError("OPERATOR_SCOPE_REQUIRED")
        if config[field] == value:
            raise ValueError("NO_CHANGE")
        scope = evidence()
        if not scope or not scope.get("allowed"):
            raise ValueError("ORIGINAL_AUTHORITY_OR_POLICY_UNAVAILABLE")
        deadline = min(now+TTL,auth["expires_at"]) if proof is None else deadline
        if type(deadline) is not int or not now < deadline <= min(now+TTL,auth["expires_at"]):
            raise ValueError("PREVIEW_EXPIRED")
        ticket = dict(domain=DOMAIN, instance=auth["instance"], portfolio=portfolio, base=version,
                      field=field, before=config[field], after=value, effect=EFFECT[field],
                      qualification=fingerprint(scope), expires_at=deadline)
        candidate = fingerprint(ticket)
        if proof is None:
            return dict(status="PREVIEW_ONLY", version=version, revision=len(rows), candidate=candidate,
                        proposal=ticket, signing_text=canonical(ticket),
                        manual_transfer=False, trading_authority=False,
                        confirmation="请本人核对完整候选，使用独立运营密钥签署 signing_text 的 UTF-8 原文。仅提交本次签名，禁止提供私钥。")
        if ref != candidate:
            raise ValueError("VERSION_OR_AUTHORITY_CHANGED")
        _verify(key,ticket,signature)
        require(projection(folder,portfolio)[1] == version and evidence() == scope
                and now <= int(clock()) < deadline)
        write_file(folder/"history.json",rows+[dict(approval=ticket,signature=signature,recorded_at=now)])
        # A lost response is reconciled by replaying the signed candidate, never a second revision.
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return dict(status="RECORDED",revision=len(rows)+1, applied_version=candidate,repeat=False)


def observation_directory(portfolio):
    """Private host telemetry only. Never supplies controls, signatures or receipts for writes."""
    folder = directory()
    if folder is not None:
        return folder
    from app.shared_sqlite import load_contract
    path = Path(os.environ["WEALTHPILOT_SQLITE_CONTRACT"])
    require(os.environ.get("WEALTHPILOT_QUANT_CHAT") == "read"
            and type(portfolio) is int and portfolio > 0 and path.is_absolute()
            and path.resolve(strict=True) == path and load_contract(path)["portfolio_id"] == portfolio
            and path.parent.stat().st_uid == os.getuid() and stat.S_IMODE(path.parent.stat().st_mode)==0o700)
    return path.parent


def observe_host(portfolio, label, now):
    if ENV in os.environ:
        return attached(portfolio, label, now)
    root = observation_directory(portfolio)
    doc = json.loads(private_file(root/"quant-read-scheduler.json",0o600).read_bytes())
    require(doc["portfolio"] == portfolio and doc["reader"] == DOMAIN and doc["instance"] == "READ_ONLY"
            and type(doc["at"]) is int and 0 <= now-doc["at"] < 120_000 and label in doc["registered"])
    return doc


def cycle(portfolio,label,result):
    """Only the original owner job may report its own execution result."""
    if ENV not in os.environ and os.environ.get("WEALTHPILOT_QUANT_CHAT") != "read":
        return
    try:
        from .s2_heartbeat import write_file
        require(label in {"M6","EARN"})
        if not isinstance(result,str) or not re.fullmatch("[A-Z0-9_]{1,64}",result):
            result="UNKNOWN"
        write_file(observation_directory(portfolio)/("cycle-"+label+".json"),
                   dict(portfolio=portfolio,at=int(time.time()*1000),result=result))
    except Exception:
        pass  # Readback loss cannot stall trading or claim recovery.


def attached(portfolio, label, now):
    """A worker with a detached private folder must not report a successful write."""
    root = directory()
    host = json.loads(private_file(root/"scheduler.json",0o600).read_bytes())
    require(host["portfolio"]==portfolio and 0<=now-host["at"]<120_000
            and host["reader"]==DOMAIN and host["instance"]==_owner(root,portfolio)[0]["instance"]
            and label in host["registered"])
    return host


def register_receipt(scheduler,portfolio):
    """Existing backend only: report the jobs actually attached, not just code presence."""
    from .s2_heartbeat import write_file
    def attest():
        try:
            registered={}
            for label,job in (("M6","m6_monthly_execution"),("ASTAR","s2_usdm_qualification"),
                              ("EARN","m6_earn_idle"),("GLDM","quant_gldm_review")):
                current=scheduler.get_job(job)
                if current is not None and current.next_run_time:
                    registered[label]=current.next_run_time.isoformat()
            folder=observation_directory(portfolio)
            installed = ENV in os.environ
            instance = _owner(folder,portfolio)[0]["instance"] if installed else "READ_ONLY"
            name = "scheduler.json" if installed else "quant-read-scheduler.json"
            write_file(folder/name,dict(portfolio=portfolio,at=int(time.time()*1000),
                       registered=registered,reader=DOMAIN,instance=instance))
        except Exception:
            pass  # Observation expires. No control or trading effect.
    scheduler.add_job(attest,"interval",id="quant_gate_receipt",seconds=60,
                      max_instances=1,coalesce=True,replace_existing=True)
