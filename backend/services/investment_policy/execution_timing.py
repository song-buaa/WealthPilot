"""Versioned analysis references, separate from Policy Bundle authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import hashlib
from pathlib import Path
from typing import Literal

VERSION = "2.0"
METHOD_ID = f"investment_execution_timing.v{VERSION}"
EvidenceFocus = Literal["event_risk", "macro_risk"]
SOURCE_SHA256 = "992714a956fd271b6b40b979c880771900ca1eadebe34e6034525d5522da704d"
ASSET = Path(__file__).with_name("methods") / f"{METHOD_ID}.md"

# Operational summary of the signed method for clients using existing tools.
EVIDENCE_WORKFLOW = (
    "Select evidence for the actual question; reuse qualified observations and avoid unrelated lookups. "
    "For material company or industry events, verify official disclosures first. If useful, use client web "
    "search for the relevant Polymarket contract. Check identity, full settlement rules, deadline and time zone, "
    "quote basis and observed time, market status, spread and liquidity; missing material evidence remains UNKNOWN. "
    "Treat market prices as conditional evidence, never as objective probabilities, S3 weights or trade signals. "
    "For FOMC and material portfolio macro risk, verify official Federal Reserve decisions and the meeting first, "
    "then obtain matching CME FedWatch observations via client web search when useful. Compare Polymarket only "
    "for the same outcome and observation window; do not average, chain marginal probabilities, or invent a rate path. "
    "For longer-term strategy use macro evidence only when a structural factor is material. "
    "For execution timing, establish existing allocation need, investment eligibility, accessible budget "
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
    "Non-execution event and macro studies do not require CNN, DD252 or RS20. Skip auxiliary lookups for pure quotes, "
    "holdings, balances, historical reads, or valuation without a material event or macro question."
)
_current = ContextVar("investment_execution_timing_reference", default=None)


@lru_cache(maxsize=2)
def _sections(asset, sha256):
    source = asset.read_bytes()
    if hashlib.sha256(source).hexdigest() != sha256:
        raise ValueError("ANALYSIS_METHOD_SOURCE_SHA_MISMATCH")
    text = source.decode("utf-8")
    return text[text.index("## 一、"):text.index("## 五、")].strip()


def reference(evidence_focus: EvidenceFocus | None = None):
    result = {"method_id": METHOD_ID, "version": VERSION, "source_sha256": SOURCE_SHA256,
              "authority": "ANALYSIS_REFERENCE", "execution_authorized": False}
    if evidence_focus is not None:
        result["evidence_focus"] = evidence_focus
    try:
        guidance = _sections(ASSET, SOURCE_SHA256)
    except (OSError, ValueError):
        return {**result, "status": "UNAVAILABLE", "reason": "METHOD_ASSET_UNVERIFIED"}
    return {**result, "status": "PO_APPROVED", "guidance": guidance,
            "evidence_workflow": EVIDENCE_WORKFLOW, "market_inputs": "NOT_QUERIED_BY_METHOD"}


@contextmanager
def bind_reference(enabled, *, evidence_focus: EvidenceFocus | None = None):
    method = reference(evidence_focus) if evidence_focus else reference() if enabled else None
    token = _current.set((method, enabled))
    try:
        yield method
    finally:
        _current.reset(token)


def current_reference():
    bound = _current.get()
    return bound[0] if bound is not None else None


_PROMPT_FOCUS = {
    "event_risk": (
        "重大企业或行业事件先核查官方披露和影响路径。相关 Polymarket 观察须核实子市场、完整结算规则、"
        "截止和观察时点，以及状态、流动性和价差。缺证保留 UNKNOWN。市场报价仅用于条件风险情景，"
        "不得直接用于 S3 权重、重估或交易。"
    ),
    "macro_risk": (
        "FOMC 研究先核查美联储官方事实、目标会议和当前区间，再参考同会议、同结果和有时点的 CME FedWatch。"
        "Polymarket 只作可比补充；不同来源不求平均，不把边际概率拼成确定利率路径。"
        "解释组合传导。长期研究仅考虑有实质相关性的结构因素。"
    ),
}


def prompt_text():
    method = current_reference()
    if not method or method["status"] != "PO_APPROVED":
        return ""
    guidance = []
    if _current.get()[1]:
        guidance.append(
            "先核实投资资格、配置需求、可用预算和 ACTIVE 约束。正常计划不等待恐慌；"
            "回撤时仅评估在可用预算内加快既定建仓，强势仅辅助既定减仓，必要退出纪律优先。"
            "仅使用合格的 CNN/DD252/RS20 观察。严格总回报不足时标记 UNKNOWN，价格参考另列。"
        )
    if focus := method.get("evidence_focus"):
        guidance.append(_PROMPT_FOCUS[focus])
    return ("\n[投资辅助决策证据 " + method["method_id"]
            + "。正式政策、专业估值、原报告证据与权限优先。方法未取得市场观察；"
              "区分官方事实、市场定价及条件推断。仅使用已具资格的观察及明确假设。]\n"
            + "\n".join(guidance))
