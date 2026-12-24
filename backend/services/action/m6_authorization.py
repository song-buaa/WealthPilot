"""Private, independently approved, revocable M6 strategy authority.

The original Policy still controls shared limits; this is not a policy or a
human per-order confirmation. Neither a strategy signal nor a public API can
create this owner-only authority.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from app.shared_sqlite import private_file
from .m6_monthly import METHOD
from .spot_sizing import fingerprint

NAME = "m6-spot-authorization.json"
SCHEMA = "wealthpilot.independent-spot-authorization.v1"
BUDGET = "QUALIFIED_ACCOUNT_AVAILABLE_USDT_DYNAMIC"


def load(folder, portfolio_id, account, *, now_ms=None):
    path = Path(folder) / NAME
    if not path.exists() and not path.is_symlink():
        return None
    data = json.loads(private_file(path, 0o600).read_bytes())
    required = {"schema", "portfolio_id", "account", "strategy", "method", "symbol", "budget_basis",
                "enabled", "approved_at", "approval_ref", "legacy_buy_order_refs"}
    if (not isinstance(data, dict) or set(data) != required or data["schema"] != SCHEMA
            or type(data["portfolio_id"]) is not int or data["portfolio_id"] != portfolio_id
            or data["account"] != account or data["strategy"] != "M6" or data["method"] != METHOD
            or data["symbol"] != "BTCUSDT" or data["budget_basis"] != BUDGET or type(data["enabled"]) is not bool
            or not isinstance(data["approval_ref"], str) or not re.fullmatch(r"[a-zA-Z0-9:/._#-]{10,256}", data["approval_ref"])):
        raise ValueError("M6_AUTHORIZATION_INVALID")
    refs = data["legacy_buy_order_refs"]
    if (not isinstance(refs, list) or any(not isinstance(v, str) or not re.fullmatch(r"[1-9][0-9]*", v) for v in refs)
            or len(refs) != len(set(refs))):
        raise ValueError("M6_AUTHORIZATION_INVALID")
    approved = datetime.fromisoformat(data["approved_at"])
    now_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp()*1000)
    if approved.utcoffset() is None or int(approved.timestamp()*1000) > now_ms:
        raise ValueError("M6_AUTHORIZATION_INVALID")
    return {**data, "authorization_ref": fingerprint(data)} if data["enabled"] else None


def runtime_reader(portfolio_id, account, *, now_ms=None):
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract:
        return None
    return load(Path(contract).parent, portfolio_id, account, now_ms=now_ms)


def matches(authorization, intent, *, now):
    if not authorization:
        return False
    approved = int(datetime.fromisoformat(authorization["approved_at"]).timestamp()*1000)
    return (authorization["authorization_ref"] == intent.get("strategy_authorization_ref")
            and authorization["account"] == intent.get("account") and authorization["strategy"] == intent.get("strategy")
            and intent.get("strategy_method") == authorization["method"] and intent.get("symbol") == authorization["symbol"]
            and bool(intent.get("capital_event_digest")) and bool(intent.get("market_signal_digest"))
            and approved <= now and approved <= intent.get("not_before", 0) <= now < intent.get("expires_at", 0))
