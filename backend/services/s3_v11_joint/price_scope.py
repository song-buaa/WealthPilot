"""Complex-equity applicability diagnostic. The price adapter still supports Level 0 only."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from backend.services.s3_v11 import research

FROZEN = "FROZEN_RECEIPT_REPRICE"
CONDITIONAL = "CONDITIONAL_PRICE_ONLY_REPRICE"  # reserved for separate release
REVIEW = "ECONOMIC_SCOPE_REVIEW_REQUIRED"
INSUFFICIENT = "ENTITLEMENT_EVIDENCE_INSUFFICIENT"
INVALID = "PRICE_QUALIFICATION_INVALID"

EVENTS = frozenset(
    {
        "CONVERSION_SETTLEMENT_OR_EXERCISE",
        "CLASS_RIGHTS_OR_DISTRIBUTION",
        "ISSUANCE_ATM_FORWARD_OR_PREFERRED_PAYMENT",
        "PRICE_SENSITIVE_CAPITAL_ALLOCATION_CHANGE",
        "FILING_OR_TERMS_CHANGE",
    }
)
ANCHORS = {
    "GOOG": ("CLASS_C", Decimal("272.44")),
    "META": ("CLASS_A", Decimal("628.96")),
}
MATERIAL_FRACTION = Decimal(".01")
PRICE_FRACTION = Decimal(".05")
ANNUAL_DELTA = Decimal(".005")
CAPS = {
    "CLASS_A": (Decimal("444.0497"), Decimal("532.6704")),
    "CLASS_C": (Decimal("439.7537"), Decimal("527.7974")),
}


def _decimal(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("INVALID_DECIMAL")
    try:
        value = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("INVALID_DECIMAL") from exc
    if not value.is_finite():
        raise ValueError("INVALID_DECIMAL")
    return value


def _clock(text):
    result = datetime.fromisoformat(text)
    if result.utcoffset() is None:
        raise ValueError("UNQUALIFIED_CLOCK")
    return result


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _finish(symbol, status, reasons, **fields):
    return dict(
        symbol=symbol,
        status=status,
        reasons=reasons,
        reprice_allowed=status == FROZEN,
        endpoint=research.END.isoformat(),
        rights_anchor_artifact=research.ORIGINAL_PARENT_ID,
        formal_rank=None,
        investment_action="NOT_AUTHORIZED",
        **fields
    )


def frozen(symbol, source_path):
    if symbol not in ANCHORS:
        raise ValueError("COMPLEX_ISSUER_REQUIRED")
    try:
        receipt = research.price_receipt(source_path)
        research.checked_marks(receipt)
    except (OSError, KeyError, TypeError, ValueError):
        return _finish(symbol, INVALID, ["SIGNED_FROZEN_PRICE_RECEIPT_UNQUALIFIED"])
    return _finish(symbol, FROZEN, [], price_receipt=receipt["artifact_id"])


def _event_triggers(symbol, as_of, events):
    triggers, missing = [], []
    for event in events:
        try:
            kind = event["kind"]
            if (
                kind not in EVENTS
                or event["symbol"] != symbol
                or event["status"] != "OWNER_CONFIRMED"
                or not _sha(event["source_sha256"])
                or not _clock(event["effective_at"]) <= _clock(event["known_at"])
                or not research.ORIGIN < _clock(event["known_at"]) <= as_of
            ):
                raise ValueError("EVENT_SCOPE_INVALID")
            triggers.append(kind)
        except (KeyError, TypeError, ValueError):
            missing.append("EVENT_QUALIFICATION_UNPROVEN")
    return triggers, missing


def _crossings(symbol, as_of, windows):
    triggers, missing = [], []
    for window in windows:
        try:
            begin, end, known = [
                _clock(window[key]) for key in ("start_at", "end_at", "known_at")
            ]
            previous_end = _clock(window["anchor_observation_end_at"])
            lower, upper = [_decimal(window[key]) for key in ("lower", "upper")]
            before, after = [
                _decimal(window[key]) for key in ("anchor_value", "observed_value")
            ]
            terms = window["terms_reference"]
            share_class = window["share_class"]
            if (
                window["symbol"] != symbol
                or not terms
                or window["status"] != "OWNER_QUALIFIED_CONTRACT_OBSERVATION"
                or window["metric"] not in ("CONTRACT_VWAP", "CONTRACT_DEFINED_PRICE")
                or share_class
                not in (("CLASS_A", "CLASS_C") if symbol == "META" else CAPS)
                or not all(
                    _sha(window[key])
                    for key in (
                        "terms_sha256",
                        "observation_sha256",
                        "anchor_observation_sha256",
                    )
                )
                or not previous_end <= research.ORIGIN < end <= known <= as_of
                or not begin < end
                or not 0 < lower < upper
                or min(before, after) <= 0
            ):
                raise ValueError("CONTRACT_PRICE_UNPROVEN")
            if (
                symbol == "GOOG"
                and window["instrument_kind"] == "CAPPED_CALL"
                and (lower, upper) != CAPS[share_class]
            ):
                raise ValueError("CAPPED_CALL_RANGE_CHANGED_OR_UNPROVEN")
            if any(
                (before > x) - (before < x) != (after > x) - (after < x)
                for x in (lower, upper)
            ):
                triggers.append("CONTRACT_BOUNDARY_CROSSED:" + terms)
        except (KeyError, TypeError, ValueError):
            missing.append("CONTRACT_PRICE_APPLICABILITY_UNPROVEN")
    return triggers, missing


def _economic_triggers(symbol, as_of, price, comparison):
    try:
        old, new = comparison["before"], comparison["after"]
        if comparison["status"] != "OWNER_QUALIFIED_BRIDGE_COMPARISON" or not _sha(
            comparison["source_sha256"]
        ):
            raise ValueError("BRIDGE_EVIDENCE_INCOMPLETE")
        for item in (old, new):
            if (
                item["symbol"] != symbol
                or item["share_class"] != ANCHORS[symbol][0]
                or _clock(item["decision_at"]) != as_of
                or _clock(item["endpoint"]) != research.END
                or _decimal(item["price"]) != price
            ):
                raise ValueError("BRIDGE_BASIS_MISMATCH")
    except (KeyError, TypeError, ValueError):
        return [], ["MATCHED_ECONOMIC_BRIDGE_COMPARISON_UNPROVEN"]

    triggered, missing = [], []
    for field in ("valuation_qualification", "research_hurdle_state"):
        if not all(
            isinstance(item.get(field), str) and item[field] for item in (old, new)
        ):
            missing.append("BRIDGE_" + field.upper() + "_UNPROVEN")
        elif old[field] != new[field]:
            triggered.append("CHANGED_" + field.upper())
    for metric in (
        "terminal_economic_equity",
        "initial_holder_economic_shares",
        "terminal_wealth_per_share",
    ):
        try:
            a, b = (_decimal(item[metric]) for item in (old, new))
            if a <= 0 or (metric == "initial_holder_economic_shares" and b <= 0):
                raise ValueError("BRIDGE_VALUES_NOT_COMPARABLE")
        except (KeyError, TypeError, ValueError):
            missing.append("BRIDGE_" + metric.upper() + "_UNPROVEN")
            continue
        if abs(b - a) >= a * MATERIAL_FRACTION:
            triggered.append("MATERIAL_" + metric.upper())
    try:
        original_return, revised_return = (
            _decimal(item["annualized_return"]) for item in (old, new)
        )
    except (KeyError, TypeError, ValueError):
        missing.append("BRIDGE_ANNUALIZED_RETURN_UNPROVEN")
    else:
        if abs(revised_return - original_return) >= ANNUAL_DELTA:
            triggered.append("MATERIAL_ANNUALIZED_RETURN")
        if (original_return >= Decimal(".10")) != (revised_return >= Decimal(".10")):
            triggered.append("CHANGED_ANNUAL_RETURN_HURDLE")
    return triggered, missing


def assess(symbol, quote, *, events=(), contract_windows=(), bridge=None):
    """Assess a proposed mark. No supplied evidence can release Level 1 on this candidate."""
    if symbol not in ANCHORS:
        raise ValueError("COMPLEX_ISSUER_REQUIRED")
    share_class, anchor = ANCHORS[symbol]
    try:
        price = _decimal(quote["price"])
        clock, fetched, close = [
            _clock(quote[k]) for k in ("decision_at", "fetched_at", "session_close_at")
        ]
        if (
            quote["symbol"] != symbol
            or quote["share_class"] != share_class
            or quote["currency"] != "USD"
            or quote["basis"] != "RAW_AS_TRADED_NOT_ADJUSTED"
            or price <= 0
            or quote["status"] != "OWNER_QUALIFIED_CLOSE"
            or not _sha(quote["source_sha256"])
            or not close <= fetched <= clock
            or not research.ORIGIN < clock < research.END
            or close.date().isoformat() < research.SIGNED_PRICE_DATE
        ):
            raise ValueError("PRICE_BASIS_INVALID")
    except (KeyError, TypeError, ValueError):
        return _finish(symbol, INVALID, ["PRICE_IDENTITY_SOURCE_OR_CLOCK_UNQUALIFIED"])
    triggers = (
        ["CUMULATIVE_PRICE_CHANGE_AT_LEAST_5_PERCENT"]
        if abs(price - anchor) >= anchor * PRICE_FRACTION
        else []
    )
    missing = ["LEVEL_1_A07_A10_D09_PRODUCT_ACCEPTANCE_PENDING"]
    for found, gaps in (
        _event_triggers(symbol, clock, events),
        _crossings(symbol, clock, contract_windows),
    ):
        triggers.extend(found)
        missing.extend(gaps)
    if bridge is not None:
        found, gaps = _economic_triggers(symbol, clock, price, bridge)
        triggers.extend(found)
        missing.extend(gaps)
    return _finish(
        symbol,
        REVIEW if triggers else INSUFFICIENT,
        list(dict.fromkeys(triggers + missing)),
        anchor_price=str(anchor),
        proposed_price=str(price),
        cumulative_deviation=str(abs(price - anchor) / anchor),
        contract_market_price_used_as_vwap=False,
    )
