"""Explicit frozen research adapter. No Provider, policy, jobs or position access."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.services import quality_valuation_research as archive

from . import model
from .inputs import BOOK

VERSION = "s3-v1.1.signed-dual-channel.v1"
A_ID = "baca93b6594ebcd9fe90ff98e37a64613cc5a48cba53eebdc50786d82a57110f"
PRICE_RECEIPT_ID = "a1a0681e0daf8fb3e56e9070fc6d5bf972df5089fbe8ee48965c8b13d883d636"
ORIGIN = datetime.fromisoformat("2026-11-28T01:53:01.323224+00:00")
END = ORIGIN.replace(year=2031)
SIGNED_PRICE_DATE = "2026-11-27"
# Only the exact immutable Draft #167 artifacts previously delivered qualify for
# transitional replay. The replay still recomputes and verifies the entire result.
ORIGINAL_PARENT_ID = "ceae106c453123a65f28ea709be042ccbabed43293cfa0c22d7bf010f6b84e2a"
ORIGINAL_ARTIFACTS = frozenset(
    {
        ORIGINAL_PARENT_ID,
        "0285bc3a4fec2619c02d30979fe4da9713b30af3dc1aa9f347fe307f4822179a",
    }
)
REPORT_NAME = "s3-v11-research.md"
BASIS_FIELDS = (
    "annualized_return",
    "total_return",
    "conditional_value",
    "terminal_price",
    "terminal_wealth",
)


def method_hashes():
    paths = [*Path(__file__).parent.glob("*.py"), *BOOK.glob("*.json")]
    paths.extend(
        archive.ROOT / name
        for name in (
            "backend/services/quality_valuation_research.py",
            "backend/services/investment_thesis/contracts.py",
        )
    )
    return {
        str(path.relative_to(archive.ROOT)): archive.file_hash(path)
        for path in sorted(paths)
    }


def baseline(path):
    basis = archive.read_bundle(path)
    result = basis["payload"]["result"]
    if (
        basis["artifact_id"] != A_ID
        or datetime.fromisoformat(result["decision_at"]) != ORIGIN
    ):
        raise ValueError("SIGNED_V1_0_BASELINE_REQUIRED")
    return {
        card["symbol"].removesuffix(":US"): {
            "scope": card["holder_return_scope"],
            "cases": {
                case: {key: values.get(key) for key in BASIS_FIELDS}
                for case, values in card["scenarios"].items()
            },
        }
        for card in result["cards"]
    }


def price_receipt(path):
    receipt = archive.read_bundle(path)
    payload = receipt["payload"]
    result = payload["result"]
    if (
        receipt["artifact_id"] != PRICE_RECEIPT_ID
        or payload["parent_artifact_id"] != A_ID
    ):
        raise ValueError("SIGNED_FIXED_PRICE_RECEIPT_REQUIRED")
    if datetime.fromisoformat(result["forecast_endpoint"]) != END:
        raise ValueError("PRICE_RECEIPT_ENDPOINT_CHANGED")
    observations = {}
    for card in result["cards"]:
        symbol = card["symbol"].removesuffix(":US")
        observation = dict(card["current_price_evidence"])
        # The v1.0 TSLA limited-scope card stores the cutoff at bundle level.
        # The exact reviewed receipt is required before inheriting that clock.
        if symbol == "TSLA" and "decision_at" not in observation:
            observation.update(
                decision_at=result["decision_at"],
                clock_basis="SIGNED_V1_0_BUNDLE_DECISION_AT",
            )
        observations[symbol] = observation
    return dict(
        artifact_id=receipt["artifact_id"],
        decision_at=result["decision_at"],
        observations=observations,
    )


def checked_marks(receipt):
    if receipt["artifact_id"] != PRICE_RECEIPT_ID or set(
        receipt["observations"]
    ) != set(model.SYMS):
        raise ValueError("INCOMPLETE_OR_UNRECOGNIZED_PRICE_RECEIPT")
    cutoff = datetime.fromisoformat(receipt["decision_at"])
    if cutoff.utcoffset() is None or not ORIGIN < cutoff < END:
        raise ValueError("PRICE_RECEIPT_CLOCK_INVALID")
    for symbol, observation in receipt["observations"].items():
        if (
            observation["currency"] != "USD"
            or observation["price_date"] != SIGNED_PRICE_DATE
            or observation["price_basis"] != "RAW_AS_TRADED_NOT_ADJUSTED"
            or datetime.fromisoformat(observation["decision_at"]) != cutoff
            or not datetime.fromisoformat(observation["fetched_at"]) <= cutoff
        ):
            raise ValueError("PRICE_RECEIPT_QUALIFICATION_INVALID")
        if observation.get("scope") != "FUNDAMENTAL_VALUATION_ONLY" and symbol == "ANT":
            raise ValueError("ANT_PRICE_SCOPE_REQUIRED")
        if float(observation["price"]) != model.PRICE[symbol]:
            raise ValueError("CHANGED_PRICE_REQUIRES_ECONOMIC_SCOPE_REVIEW")
    return cutoff


ANNIVERSARIES = tuple(ORIGIN.replace(year=ORIGIN.year + year) for year in range(6))


def calendar_coordinate(instant):
    """Signed ACT seconds fraction within each successive anniversary year."""
    if instant == END:
        return 5.0
    for index, (start, end) in enumerate(zip(ANNIVERSARIES, ANNIVERSARIES[1:])):
        if start <= instant < end:
            return (
                index
                + (instant - start).total_seconds() / (end - start).total_seconds()
            )
    raise ValueError("REPRICE_OUTSIDE_SIGNED_HORIZON")


def settle_at(path, marks, cutoff):
    """Reprice settled holder cash only. The parent owns all operating paths."""
    symbol = path["symbol"]
    result = {
        key: path[key]
        for key in (
            "symbol",
            "case",
            "scenario",
            "alternative",
            "ledger_status",
            "quality",
            "scope",
            "failure",
        )
    }
    price = float(marks[symbol]["price"])
    coordinate = calendar_coordinate(cutoff)
    remaining = 5.0 - coordinate
    payments = [
        (date, model.DIV[symbol]) for date in ANNIVERSARIES[1:] if date > cutoff
    ]
    for channel in ("M", "E"):
        original = path[channel]
        value = dict(original)
        terminal = original["terminal"]
        if terminal is not None:
            wealth = terminal + sum(amount for _, amount in payments)
            value.update(
                wealth=wealth,
                annual=(wealth / price) ** (1 / remaining) - 1,
                pv=terminal / 1.1**remaining
                + sum(
                    amount / 1.1 ** (calendar_coordinate(date) - coordinate)
                    for date, amount in payments
                ),
                cumulative=wealth / price - 1,
                included_cash_distributions=[
                    {
                        "assumed_anniversary_at": date.isoformat(),
                        "per_share_usd": amount,
                        "basis": "SIGNED_ASSUMPTION_NOT_DECLARED_ENTITLEMENT",
                    }
                    for date, amount in payments
                ],
            )
        result[channel] = value
    result["terminal_warning"] = model.terminal_warning(result["M"], result["E"])
    result.update(formal_rank=None, investment_action="NOT_AUTHORIZED")
    return result


def result(old, *, parent=None, receipt=None):
    if set(old) != set(model.SYMS) or (parent is None) != (receipt is None):
        raise ValueError("SIGNED_RESEARCH_BASIS_MISMATCH")
    data = model.evaluate() if parent is None else parent["valuation"]
    metadata = dict(
        decision_at=ORIGIN.isoformat(),
        forecast_endpoint=END.isoformat(),
        method_version=VERSION,
        frozen_v1_0_artifact=A_ID,
        signed_handoff_sha256="ade554ba7a24f1d83c51767e63f53782637a9cb80cf1a233fe1106e6dc23f41a",
        status="FROZEN_DIAGNOSTIC_RESEARCH_ONLY",
        maturity="RESEARCH_ONLY",
        formal_rank=None,
        investment_action="NOT_AUTHORIZED",
        execution_authorized=False,
        order_created=False,
        valuation_llm_calls=0,
        full_l1_calls=0,
        provider_calls=0,
        distribution_basis="SIGNED_FLAT_ANNUAL_PROXY_NOT_DECLARED_ENTITLEMENT",
        production_release="NOT_AUTHORIZED",
        price_scope="SIGNED_FROZEN_COMMON_CLOSE",
        v1_0=old,
    )
    if parent is not None:
        cutoff = checked_marks(receipt)
        marks = receipt["observations"]
        triples = {
            s: {case: settle_at(p, marks, cutoff) for case, p in paths.items()}
            for s, paths in data["triples"].items()
        }
        common = {
            case: {s: settle_at(p, marks, cutoff) for s, p in paths.items()}
            for case, paths in data["common"].items()
        }
        alternatives = [settle_at(path, marks, cutoff) for path in data["alternatives"]]
        remaining = 5.0 - calendar_coordinate(cutoff)
        data = dict(
            triples=triples,
            common=common,
            alternatives=alternatives,
            summary=model.summary(triples, common, years=remaining),
            pairs=model.pairs(common, "M") + model.pairs(common, "E"),
            terminal_diagnostics=parent["valuation"]["terminal_diagnostics"],
        )
        metadata.update(
            decision_at=cutoff.isoformat(),
            remaining_years=remaining,
            price_receipt=receipt["artifact_id"],
            price_scope="FROZEN_OWNER_RECEIPT",
        )
    cards = [
        dict(
            symbol=s + ":US",
            rank=None,
            group=None,
            ranking_unstable=True,
            rank_reason="Research Only · M/E 数值及限制见 sources/s3-v11-research.md",
            signed_scope=data["triples"][s]["base"]["scope"],
            signed_quality=data["triples"][s]["base"]["quality"],
            channels=data["triples"][s],
        )
        for s in model.SYMS
    ]
    return dict(metadata, valuation=data, cards=cards)


def _payload(computed, *, receipt, parent, report):
    return dict(
        result=computed,
        method_files=method_hashes(),
        receipt=receipt,
        parent_artifact_id=parent,
        source_files={REPORT_NAME: archive.file_hash(report)},
        view_hashes=archive.view_hashes(computed),
    )


def freeze(destination, *, baseline_path=None, parent_path=None, receipt_path=None):
    if baseline_path and not parent_path and not receipt_path:
        computed = result(baseline(baseline_path))
        parent_id = receipt = None
    elif not baseline_path and parent_path and receipt_path:
        bundle = _checked(parent_path)
        parent = bundle["payload"]["result"]
        if bundle["payload"]["parent_artifact_id"] is not None:
            raise ValueError("ROOT_RESEARCH_ARTIFACT_REQUIRED")
        parent_id, receipt = bundle["artifact_id"], price_receipt(receipt_path)
        computed = result(parent["v1_0"], parent=parent, receipt=receipt)
    else:
        raise ValueError("SELECT_BASELINE_OR_PARENT_AND_PRICE_RECEIPT")
    with TemporaryDirectory(prefix=".s3-v11-report-") as root:
        report = Path(root) / REPORT_NAME
        report.write_text(render(computed), encoding="utf-8")
        payload = _payload(computed, receipt=receipt, parent=parent_id, report=report)
        bundle = dict(artifact_id=archive.digest(payload), payload=payload)
        target = archive.save_bundle(destination, bundle, {REPORT_NAME: report})
    return {
        "artifact_id": bundle["artifact_id"],
        "bundle": str(target / "bundle.json"),
        "report": str(target / "sources" / REPORT_NAME),
    }


def _checked(path):
    bundle = archive.read_bundle(path)
    payload = bundle["payload"]
    if payload["result"]["method_version"] != VERSION or (
        payload["method_files"] != method_hashes()
        and bundle["artifact_id"] not in ORIGINAL_ARTIFACTS
    ):
        raise ValueError("METHOD_DRIFT_REPLAY_REQUIRES_ORIGINAL_VERSION")
    return bundle


def replay(path, parent_path=None, receipt_path=None):
    bundle = _checked(path)
    payload = bundle["payload"]
    old = payload["result"]["v1_0"]
    if payload["parent_artifact_id"] is None:
        if parent_path or receipt_path:
            raise ValueError("ROOT_REPLAY_TAKES_NO_PARENT_OR_RECEIPT")
        computed = result(old)
    else:
        if not parent_path or not receipt_path:
            raise ValueError("PARENT_AND_PRICE_RECEIPT_REQUIRED")
        parent = _checked(parent_path)
        if parent["artifact_id"] != payload["parent_artifact_id"]:
            raise ValueError("PARENT_ARTIFACT_MISMATCH")
        receipt = price_receipt(receipt_path)
        if receipt != payload["receipt"]:
            raise ValueError("REPRICE_RECEIPT_MISMATCH")
        original = result(old)
        if archive.digest(original) != archive.digest(parent["payload"]["result"]):
            raise ValueError("PARENT_RECOMPUTATION_DIFFERENCE")
        computed = result(old, parent=original, receipt=receipt)
    archived_report = Path(path).parent / "sources" / REPORT_NAME
    if archive.digest(computed) != archive.digest(payload["result"]) or render(
        computed
    ) != archived_report.read_text(encoding="utf-8"):
        raise ValueError("RECOMPUTATION_DIFFERENCE")
    return dict(
        artifact_id=bundle["artifact_id"],
        verified=True,
        result_sha256=archive.digest(computed),
    )


ATTRIBUTION = {
    "AAPL": "动态营运资本、现金回购及债务融资账本。E 用再投资与衰减约束终值。",
    "GOOG": "云与 AI 资本路径纳入资金账本，Class C 复杂权益仅限原冻结桥。",
    "MSFT": "已评审经营正常化及 AI 融资容量，OpenAI 清偿经济权益仍限定。",
    "NVDA": "上市 EPS 驱动、现金及投资风险条件桥。原时点继续提示待核 10-Q。",
    "META": "常规基准资金超限。高融资容量及弹性经营仅作两条独立替代路径。",
    "BRK.B": "保险监管资本、票息和 B2 Class B 分部及资产桥。",
    "TSLA": "限定主营及扩展业务，资金成本逐年变化。E 尚无合格独立尾值。",
    "ANT": "备考起点、现金消耗与合同支付，条件 M/E 独列，不进入成熟发行人配对。",
}


def render(computed):
    def pct(value):
        return "N/F" if value is None else f"{float(value):.2%}"

    valuation = computed["valuation"]
    lines = [
        "# S3 v1.1 八股专业研究与 v1.0 A/B 对照",
        "",
        f"USD 原始共同收盘 {SIGNED_PRICE_DATE}，A 样本 {A_ID}。",
        f"原预测起点 {ORIGIN.isoformat()}，研究时钟 {computed['decision_at']}，固定终点 {END.isoformat()}。",
        "M 为受控主报告，E 为强制并列反证。无正式排名、投资动作或生产放行资格。数值为条件年化回报。",
        "现金为签发的周年假设，实际除息、登记及付款权益待认证。新披露不得回填。",
        "价格重估限定签发收盘与原 Owner 收据。复杂经济路径变更须由研究 Owner 重审。",
        "",
        "| 公司 | v1.0 谨慎／基准／乐观 | 渠道 | v1.1 谨慎／基准／乐观 | 经济范围与差异 |",
        "|---|---|---|---|---|",
    ]
    for row in valuation["summary"]:
        symbol = row["symbol"]
        previous = computed["v1_0"][symbol]["cases"]
        ab = " / ".join(
            pct(previous.get(case, {}).get("annualized_return")) for case in model.N
        )
        new = " / ".join(pct(row[case]) for case in model.N)
        lines.append(
            f"| {symbol} | {ab} | {row['channel']} | {new} | {row['scope']}。{ATTRIBUTION[symbol]} |"
        )
    lines += [
        "",
        "## 四类参考价及慎重情景",
        "",
        "所有价格为 USD/股或初始持有人权益包，均为条件研究。",
        "",
        "| 公司／渠道 | 基准现金流现值 | 10% 年化所允许的价格 | −10% 谨慎累计价格 | 双门槛参考价 | 谨慎累计 | 最差已测压力年化 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in valuation["summary"]:
        prices = " | ".join(
            "N/F" if row[key] is None else f"{row[key]:.2f}"
            for key in ("pv", "hurdle_price", "downside_price", "dual_price")
        )
        lines.append(
            f"| {row['symbol']} / {row['channel']} | {prices} | "
            f"{pct(row['cautious_cumulative'])} | {pct(row['worst_tested'])} |"
        )
    lines += ["", "## META 独立替代路径", ""]
    for path in valuation["alternatives"]:
        lines.append(
            f"- {path['alternative']}，M {pct(path['M']['annual'])}，E {pct(path['E']['annual'])}。"
        )
    lines += [
        "",
        "## 共同压力与独立尾值",
        "",
        "9 组共同情景包含基准、持续压力和两年冲击后三年恢复。配对在同一渠道内计算。",
    ]
    for channel in ("M", "E"):
        pairs = [pair for pair in valuation["pairs"] if pair["channel"] == channel]
        lines.append(
            f"- {channel} 共 {len(pairs)} 对，{sum(p['status']=='INCOMPLETE' for p in pairs)} 对不完整，"
            f"{sum(p['observed_reversal'] for p in pairs)} 对已观察到反转。"
        )
    for row in valuation["terminal_diagnostics"]["reverse"]:
        lines.append(
            f"- {row['symbol']} 反向 WACC {pct(row['implied_old_multiple_wacc'])}，路径 {row['stress']}。"
        )
    lines += [
        "",
        "## 产品边界",
        "",
        "10% 年化、−10% 谨慎累计、2pp 比较带沿用签发合同。5pp 不参与自动分档。",
        "正式生产 MCP 重估、全八股新版联合轴、适用法律/财务口径证据和真实分派权益均须另行验收。",
    ]
    return "\n".join(lines) + "\n"
