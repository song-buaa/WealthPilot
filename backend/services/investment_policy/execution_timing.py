"""Versioned analysis references, separate from Policy Bundle authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import hashlib
from pathlib import Path

METHOD_ID = "investment_execution_timing.v1.1"
SOURCE_SHA256 = "389c73721244116ce53792d85edb6ea790db191aa7a7f88f8a8e91bbe3d1a0d1"
ASSET = Path(__file__).with_name("methods") / f"{METHOD_ID}.md"

# The signed method owns the CNN source rules.
EVIDENCE_WORKFLOW = (
    "For execution timing only, establish existing allocation need, investment eligibility, accessible budget "
    "and ACTIVE risk limits, then retrieve the approved method. A method receipt is not market evidence. "
    "Before concluding, proactively request applicable missing DD252 and RS20 data using get_market_kline "
    "with period=1d and count sized to the whole observation window. DD252 needs at least 252 completed, "
    "qualified asset closes. Request enough bars explicitly (for example count=300), then select the latest "
    "252 qualifying closes in the observation window. RS20 needs 21 completed, qualified closes for both "
    "the asset and SPY on the same dates and basis. Reuse the asset DD252 tail and existing SPY closes when "
    "they align; share one SPY series across assets with the same window. SPY versus itself is not applicable. "
    "If short, check the actual request count, completed bars and coverage first. When needed, verify using "
    "both start/end and a sufficient count, since dates do not remove the cap. "
    "complete_range_verified=false alone does not prove a trading-session gap. Match dates, currency and "
    "qualified basis. Keep raw and adjusted prices separate from strict total return and PIT qualification. "
    "Use eligible price reference only unless strict evidence is verified; preserve UNKNOWN for strict results. "
    "Follow the returned signed method's CNN source rules when sentiment adds value; reuse one qualified market "
    "observation per US equity analysis. Explain non-applicability or why a query was skipped. Do not call missing "
    "evidence unavailable before reasonable attempts. Continue with the qualified evidence available. "
    "Skip these lookups for pure quotes, holdings, past reports, pure valuation, and strategic allocation design."
)
_current = ContextVar("investment_execution_timing_reference", default=None)


@lru_cache(maxsize=2)
def _sections(asset, sha256):
    source = asset.read_bytes()
    if hashlib.sha256(source).hexdigest() != sha256:
        raise ValueError("ANALYSIS_METHOD_SOURCE_SHA_MISMATCH")
    text = source.decode("utf-8")
    return text[text.index("## 一、"):text.index("## 五、")].strip()


def reference():
    result = {"method_id": METHOD_ID, "version": "1.1", "source_sha256": SOURCE_SHA256,
              "authority": "ANALYSIS_REFERENCE", "execution_authorized": False}
    try:
        guidance = _sections(ASSET, SOURCE_SHA256)
    except (OSError, ValueError):
        return {**result, "status": "UNAVAILABLE", "reason": "METHOD_ASSET_UNVERIFIED"}
    return {**result, "status": "PO_APPROVED", "guidance": guidance,
            "evidence_workflow": EVIDENCE_WORKFLOW, "market_inputs": "NOT_QUERIED_BY_METHOD"}


@contextmanager
def bind_reference(enabled):
    method = reference() if enabled else None
    token = _current.set(method)
    try:
        yield method
    finally:
        _current.reset(token)


def current_reference():
    return _current.get()


def prompt_text():
    method = current_reference()
    if not method or method["status"] != "PO_APPROVED":
        return ""
    guidance = method["guidance"]
    principles = guidance[guidance.index("## 二、"):guidance.index("## 三、")].strip()
    return ("\n[人工执行时机参考 " + method["method_id"]
            + "。保留正式政策、既有资格、原报告证据及输出合同。"
              "本参考未采集任何市场观察。只使用本次已具资格的证据，缺源明确降级。]\n"
            + principles)
