"""In-process S2 health projection. No transport, scheduler, or execution authority."""
from uuid import uuid4


_ALLOWED = {
    "INFO": frozenset({"PAUSED"}),
    "WARNING": frozenset({
        "RECONCILIATION_REQUIRED", "M6_PRIORITY", "PREFUND_M6_MANUAL_REVIEW",
        "PREFUND_M6_GAP_UNKNOWN", "PREFUND_CLOSE_EVIDENCE_REQUIRED",
        "PREFUND_WALLET_UNQUALIFIED", "QUALIFIED_INPUT_UNAVAILABLE",
    }),
    "ERROR": frozenset({
        "FACTS_UNQUALIFIED", "RESULT_UNKNOWN", "PROTECTION_RECONCILIATION_BLOCKED",
        "PROTECTION_RESIZE_REQUIRED", "RUNTIME_FAILURE", "PROTECTION_FAILURE",
        "CONNECTION_UNQUALIFIED", "HOST_BINDING_UNAVAILABLE",
    }),
}


def isolated_health(receive):
    """Bind one offline receiver for one diagnostic, never a live delivery receipt."""
    if not callable(receive):
        raise ValueError("S2_DIAGNOSTIC_RECEIVER_REQUIRED")
    ref = "S2-ISOLATED-" + uuid4().hex
    received = set()

    def health(event):
        if type(event) is not dict or event.get("component") != "s2_usdm":
            raise ValueError("S2_INVALID_HEALTH_EVENT")
        code, severity = event.get("code"), event.get("severity")
        if (type(code) is not str or type(severity) is not str
                or code not in _ALLOWED.get(severity, ())):
            raise ValueError("S2_INVALID_HEALTH_EVENT")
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
