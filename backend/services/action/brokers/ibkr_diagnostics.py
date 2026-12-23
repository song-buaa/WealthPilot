"""Private, bounded diagnostics for one existing IBKR sync attempt."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic

active = ContextVar("ibkr_sync_diagnostic", default=None)
EVENT_CODES = frozenset({502, 504, 326, 1100, 1101, 1102, 1300, 2100, 2101})
STAGES = frozenset({
    "UNKNOWN", "CONNECT_BEGIN", "CONNECT_TIMEOUT", "CONNECT_REFUSED", "API_READY",
    "API_HANDSHAKE_READY", "SDK_STARTUP_TIMEOUT", "MANAGED_ACCOUNT_UNVERIFIED", "ACCOUNT_SUBSCRIBE", "ACCOUNT_DOWNLOAD_TIMEOUT",
    "ACCOUNT_NOT_READY", "NATIVE_CASH_MISSING", "NATIVE_CASH_INVALID",
    "NATIVE_CASH_CONFLICT", "POSITION_READ", "VALIDATION", "FX", "PUBLICATION",
})


class Attempt:
    def __init__(self, number):
        self.number = number
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.started = monotonic()
        self.stage = "UNKNOWN"
        self.connected = self.api_ready = self.account_bound = self.download_complete = None
        self.download_rows = None
        self.codes = set()

    def snapshot(self, status):
        return dict(attempt=self.number, started_at=self.started_at,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                    elapsed_ms=max(0, round((monotonic()-self.started)*1000)),
                    status=status, stage=self.stage, connected=self.connected, api_ready=self.api_ready,
                    account_bound=self.account_bound, download_complete=self.download_complete,
                    download_rows=self.download_rows, event_codes=sorted(self.codes))


def mark(stage=None, **facts):
    attempt = active.get()
    if attempt is None:
        return
    if stage in STAGES:
        attempt.stage = stage
    for key in ("connected", "api_ready", "account_bound", "download_complete"):
        if type(facts.get(key)) is bool:
            setattr(attempt, key, facts[key])
    if type(facts.get("download_rows")) is int and facts["download_rows"] >= 0:
        attempt.download_rows = facts["download_rows"]


@contextmanager
def observe_events(ib, *, handshake=False):
    """Attach to this SDK instance only for the current operation."""
    attempt = active.get()
    if attempt is None:
        yield
        return

    def on_error(req_id, code, message, contract):
        if type(code) is int and code in EVENT_CODES:
            attempt.codes.add(code)

    def on_api_start():
        attempt.api_ready = True
        attempt.stage = "API_HANDSHAKE_READY"

    # ib_async emits apiStart after its protocol handshake, before the SDK's
    # initial positions/account/executions synchronization.
    api_start = getattr(getattr(ib, "client", None), "apiStart", None) if handshake else None
    ib.errorEvent += on_error
    if api_start is not None:
        api_start += on_api_start
    try:
        yield
    finally:
        if api_start is not None:
            api_start -= on_api_start
        ib.errorEvent -= on_error
