"""The daily book renders one immutable account projection per evidence window."""
from dataclasses import dataclass
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, localcontext

from .daily_html import ACCOUNTS, number

GAIN = "net_investment_gain"
RATE = "modified_dietz"
CENT = Decimal("0.01")
MISMATCH = "REPORT_ACCOUNT_SUMMARY_MISMATCH"


def _require(ok):
    if not ok:
        raise ValueError(MISMATCH)


def _eligible(metric):
    if not metric or metric.get("status") not in ("ESTIMATED", "KNOWN"):
        return None
    value = number(metric)
    _require(metric.get("value") is None or value is not None)
    return value


@dataclass(frozen=True)
class Line:
    source: str
    gain: Decimal | None
    rate: Decimal | None
    limited: bool
    cash_approximation: bool = False


@dataclass(frozen=True)
class Summary:
    lines: tuple[Line, ...]
    subtotal: Decimal | None
    amounts: int
    paired: int
    rounding: Decimal

    def check(self):
        # Check the actual eligible cells at their original precision. Render
        # rounding is audited separately, never allocated to an instrument.
        amounts = [r.gain for r in self.lines if r.gain is not None]
        _require(len({r.source for r in self.lines}) == len(self.lines))
        _require(self.amounts == len(amounts) and self.paired ==
                 sum(r.gain is not None and r.rate is not None for r in self.lines))
        _require(self.subtotal == (sum(amounts, Decimal(0)) if amounts else None))
        cents = sum((n.quantize(CENT) for n in amounts), Decimal(0))
        _require(self.rounding == (self.subtotal or Decimal(0)).quantize(CENT) - cents)

    def label(self):
        return f"账户条件净收益小计（金额覆盖 {self.amounts}/{len(ACCOUNTS)}）"

    def note(self):
        n = len(ACCOUNTS)
        parts = [f"金额和收益率均可估算 {self.paired}/{n}。"]
        if self.amounts != self.paired:
            parts.append(f"另有 {self.amounts-self.paired} 户仅有金额。")
        if any(r.limited and (r.gain is not None or r.rate is not None) for r in self.lines):
            parts.append("币安仅含两端共同核实的现货和活期，不含合约钱包。")
        if any(r.cash_approximation for r in self.lines):
            parts.append("招行按日常现金管理零收益近似计入。余额校准差额不计收益或出入金。")
        if self.rounding:
            parts.append(f"先合计再取分，较逐行显示值相加差 {self.rounding:+.2f} 元。")
        return "".join(parts)


def _project(window, expected):
    ref = window.get("decision_reference") or {}
    if ref.get("evidence_digest"):
        from .report_workflow import digest
        _require(digest({k: v for k, v in ref.items() if k != "evidence_digest"}) == ref["evidence_digest"])
    by_source, used, lines = {}, set(), []
    coverage = ref.get("coverage") or {}
    for account in ref.get("accounts", ()):
        source = account["source"]
        _require(source in ACCOUNTS and source not in by_source)
        by_source[source] = account
        estimate = account.get("conditional_estimate")
        cash = account.get("cash_management_reference")
        if cash is not None:
            _require(estimate is None and isinstance(cash, dict) and cash)
            estimate = cash
        elif (not estimate or estimate.get("source_coverage") != "BOUND_ACCOUNT"
              or estimate.get("qualification") != "CONDITIONAL_ESTIMATE" or estimate.get("currency") != "CNY"):
            continue
        owner = estimate.get("account_ref")
        _require(isinstance(owner, str) and owner.strip() and account.get("account_refs") == [owner] and owner not in used)
        used.add(owner)
        _require(ref.get("currency") == window.get("portfolio_currency", "CNY") == "CNY"
                 and ref.get("evidence_digest") and ref.get("formal_evidence_digest")
                 and ref["formal_evidence_digest"] == window.get("evidence_digest")
                 and ref.get("period") == estimate.get("period") == window.get("effective_period") == expected
                 and (window.get("requested_period") or expected) == expected)
        _require(isinstance(estimate.get("evidence_refs"), (tuple, list)) and estimate["evidence_refs"]
                 and all(isinstance(v, str) and v.strip() for v in estimate["evidence_refs"]))
        _require(account.get("reference_account_ref") in (None, owner))
        if cash is not None:
            _require(source == "CMB_CHAOCHAOBAO" and cash["qualification"] == "PO_APPROVED_ZERO_RETURN_APPROXIMATION"
                     and cash["currency"] == "CNY" and source not in coverage.get("conditional_return_sources", ())
                     and cash["gain_cny"] == "0" and cash["assumed_rate"] in ("0", None)
                     and (cash["assumed_rate"] is None or number(account["opening"]["value"]) > 0))
            lines.append(Line(source, Decimal(cash["gain_cny"]), number(cash["assumed_rate"]), False, True))
            continue
        data = estimate["performance"]
        limited = source == "BINANCE_SPOT" and account.get("scope_limitation") == "SPOT_AND_BOUND_FLEXIBLE_ONLY"
        lines.append(Line(source, _eligible(data.get(GAIN)), _eligible(data.get(RATE)), limited))
    if "conditional_return_sources" in coverage:
        sources = coverage["conditional_return_sources"]
        _require(len(sources) == len(set(sources)) and set(sources) <= by_source.keys())
        # Identity coverage is not a guarantee of two usable metrics.
        expected_refs = coverage["conditional_account_refs"]
        _require(len(expected_refs) == len(set(expected_refs)) == len(sources))
        owners = {name: (by_source[name].get("conditional_estimate") or {}).get("account_ref") for name in sources}
        _require(set(owners.values()) == set(expected_refs))
        # A separately approved rate assumption cannot certify a Dietz row.
        _require(all(owners.get(v.source) == by_source[v.source]["account_refs"][0]
                     for v in lines if not v.cash_approximation))
    _require(not used or "conditional_return_sources" in coverage)
    if not any(r.gain is not None and not r.cash_approximation for r in lines):
        # A bank assumption alone never creates an apparent zero book.
        lines = [r for r in lines if not r.cash_approximation]
    amounts = [x.gain for x in lines if x.gain is not None]
    total = sum(amounts, Decimal(0)) if amounts else None
    paired = sum(x.rate is not None for x in lines if x.gain is not None)
    delta = (total or Decimal(0)).quantize(CENT) - sum((v.quantize(CENT) for v in amounts), Decimal(0))
    result = Summary(tuple(lines), total, len(amounts), paired, delta)
    result.check()
    return result


def project(window, expected):
    """No repricing, zero-filling, or aggregation of rates across accounts."""
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.rounding = ROUND_HALF_EVEN
            return _project(window, expected)
    except (KeyError, TypeError, AttributeError, DecimalException) as exc:
        raise ValueError(MISMATCH) from exc
