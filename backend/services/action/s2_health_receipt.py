"""Local S2 health projection only. No external transport or execution authority."""
import logging
from uuid import uuid4

from .s2_entry_recovery import QUERY_CODES


_ALLOWED = {
    "INFO": frozenset({"PAUSED"}),
    "WARNING": frozenset({
        "RECONCILIATION_REQUIRED", "M6_PRIORITY", "PREFUND_M6_MANUAL_REVIEW",
        "PREFUND_M6_GAP_UNKNOWN", "PREFUND_CLOSE_EVIDENCE_REQUIRED",
        "PREFUND_WALLET_UNQUALIFIED", "QUALIFIED_INPUT_UNAVAILABLE",
    }),
    "ERROR": frozenset({
        *("LOOKUP_"+v for v in QUERY_CODES), "ENTRY_REJECTED",
        "FACTS_UNQUALIFIED", "RESULT_UNKNOWN", "PROTECTION_RECONCILIATION_BLOCKED",
        "PROTECTION_RESIZE_REQUIRED", "RUNTIME_FAILURE", "PROTECTION_FAILURE",
        "CONNECTION_UNQUALIFIED", "HOST_BINDING_UNAVAILABLE",
    }),
}


def _project(event):
    if type(event) is not dict or type(event.get("component")) is not str or event["component"] != "s2_usdm":
        raise ValueError("S2_INVALID_HEALTH_EVENT")
    code, severity = event.get("code"), event.get("severity")
    if (type(code) is not str or type(severity) is not str
            or code not in _ALLOWED.get(severity, ())):
        raise ValueError("S2_INVALID_HEALTH_EVENT")
    return code, severity


def local_health(event):
    """Emit a redacted local marker only. No acknowledgement of human delivery."""
    code, severity = _project(event)
    logging.getLogger("uvicorn.error.s2_health").log(
        getattr(logging, severity),
        "component=s2_usdm code=%s severity=%s event_ref=%s sink=LOCAL_LOG",
        code, severity, uuid4().hex,
    )


def isolated_health(receive):
    """Bind one offline receiver for one diagnostic, never a live delivery receipt."""
    if not callable(receive):
        raise ValueError("S2_DIAGNOSTIC_RECEIVER_REQUIRED")
    ref = "S2-ISOLATED-" + uuid4().hex
    received = set()

    def health(event):
        code, severity = _project(event)
        if code in received:
            return
        # Never forward amounts, native identifiers, exception text or free-form fields.
        try:
            accepted = receive(dict(component="s2_usdm", code=code, severity=severity,
                                    diagnostic="ISOLATED_NOT_REAL_FAULT", event_ref=ref + "-" + code))
        except Exception:
            raise RuntimeError("S2_ISOLATED_RECEIPT_FAILED") from None
        if accepted is not True:
            raise RuntimeError("S2_ISOLATED_RECEIPT_FAILED")
        received.add(code)

    return health
