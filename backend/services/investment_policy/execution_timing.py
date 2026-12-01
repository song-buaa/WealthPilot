"""A signed analysis reference, separate from Policy Bundle authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import hashlib
from pathlib import Path

METHOD_ID = "investment_execution_timing.v1"
SOURCE_SHA256 = "0a804df71a22ac21a383bbcb1f7831d46da11092bab41785abb17084f1c58961"
ASSET = Path(__file__).with_name("methods") / f"{METHOD_ID}.md"
_current = ContextVar("investment_execution_timing_reference", default=None)


@lru_cache(maxsize=1)
def _sections():
    source = ASSET.read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise ValueError("ANALYSIS_METHOD_SOURCE_SHA_MISMATCH")
    text = source.decode("utf-8")
    return text[text.index("## 一、"):text.index("## 五、")].strip()


def reference():
    result = {"method_id": METHOD_ID, "version": "1.0", "source_sha256": SOURCE_SHA256,
              "authority": "ANALYSIS_REFERENCE", "execution_authorized": False}
    try:
        return {**result, "status": "PO_APPROVED", "guidance": _sections(),
                "market_inputs": "NOT_QUERIED_BY_METHOD"}
    except (OSError, ValueError):
        return {**result, "status": "UNAVAILABLE", "reason": "METHOD_ASSET_UNVERIFIED"}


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
    return ("\n[人工执行时机参考 " + METHOD_ID
            + "。保留正式政策、既有资格、原报告证据及输出合同。"
              "本参考未采集任何市场观察。只使用本次已具资格的证据，缺源明确降级。]\n"
            + principles)
