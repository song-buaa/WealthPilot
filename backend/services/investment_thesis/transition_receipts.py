"""Short-lived D handoff in the existing private analysis cache, shared by Web/MCP."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

from app.asset_views import _private_file, cache_root
from .contracts import canonical

TTL = 300
CAPACITY = 8
MAX_BYTES = 16 * 1024 * 1024
ERROR = "E1_PORTFOLIO_ANALYSIS_REFERENCE_INVALID_REANALYZE"


def remember(source):
    root = cache_root()
    payload = canonical({"nonce": secrets.token_hex(16), "source": source}).encode()
    if len(payload) > MAX_BYTES:
        raise ValueError("E1_PORTFOLIO_EVIDENCE_TOO_LARGE")
    ref = hashlib.sha256(payload).hexdigest()
    fd = os.open(root / "portfolio-transition.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        files = [p for p in root.glob("portfolio-transition-*.json")
                 if re.fullmatch(r"portfolio-transition-[0-9a-f]{64}\.json", p.name)]
        now = time.time()
        for old in sorted(files, key=lambda p: p.lstat().st_mtime)[:max(0, len(files) - CAPACITY + 1)]:
            old.unlink(missing_ok=True)
        for old in files:
            try:
                if now - old.lstat().st_mtime >= TTL:
                    old.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        with tempfile.NamedTemporaryFile(dir=root, prefix=".portfolio-transition-", delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(payload)
                temp.close()
                temporary.replace(root / f"portfolio-transition-{ref}.json")
            finally:
                temporary.unlink(missing_ok=True)
    return ref


def recall(ref, portfolio_id):
    if not re.fullmatch(r"[0-9a-f]{64}", ref or ""):
        raise ValueError(ERROR)
    try:
        with _private_file(cache_root() / f"portfolio-transition-{ref}.json") as stream:
            if not 0 <= time.time() - os.fstat(stream.fileno()).st_mtime < TTL:
                raise ValueError(ERROR)
            payload = stream.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES or hashlib.sha256(payload).hexdigest() != ref:
            raise ValueError(ERROR)
        source = json.loads(payload)["source"]
        view = source["snapshot"]
        captured = datetime.fromisoformat(view["captured_at"])
        if (view["snapshot_id"] != "current-observation" or view["portfolio_id"] != portfolio_id
                or source["policy"]["reference"]["scope"] != f"portfolio:{portfolio_id}"
                or not 0 <= (datetime.now(timezone.utc) - captured).total_seconds() < TTL):
            raise ValueError(ERROR)
        return source
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(ERROR) from None
