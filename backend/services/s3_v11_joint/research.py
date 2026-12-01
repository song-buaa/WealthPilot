"""Offline D10 artifact adapters, using the original archive and decision clock."""

from pathlib import Path
from tempfile import TemporaryDirectory

from backend.services import quality_valuation_research as archive
from backend.services.s3_v11 import research as original

from . import grid

REPORT = "s3-v11-d10-sensitivity.md"


def method_hashes():
    return original.method_hashes() | {
        str(path.relative_to(archive.ROOT)): archive.file_hash(path)
        for path in sorted(Path(__file__).parent.glob("*.py"))
    }


def _result():
    calculated = grid.evaluate()
    return dict(
        calculated,
        decision_at=original.ORIGIN.isoformat(),
        forecast_endpoint=original.END.isoformat(),
        method_version=grid.VERSION,
        parent_artifact=original.ORIGINAL_PARENT_ID,
        execution_authorized=False,
        order_created=False,
        maturity="RESEARCH_ONLY",
        cards=[],
    )


def render(result):
    def pct(value):
        return f"{value:.2%}"

    lines = [
        "# S3 v1.1 D10 八股联合敏感性",
        "",
        f"签发父工件 {original.ORIGINAL_PARENT_ID}。研究时钟 {result['decision_at']}。固定终点 {result['forecast_endpoint']}。",
        "648 条常规基准网格及 162 条 META 独立替代网格。每组为 A/B/C/D 四轴各三个水平的完整组合。",
        "M 与 E 分开结算。10% 通过数仅为条件路径数。公司间比较沿用共同宏观情景。",
        "无正式排名。投资动作 NOT_AUTHORIZED。联合计算 Provider、估值 LLM、完整 L1 均为 0。",
        "",
        "| 公司／路径 | 渠道 | 有效／总数 | 年化范围 | 条件现值 USD | 10% 通过数 | 最大条件单轴变化 |",
        "|---|---|---:|---|---|---:|---|",
    ]
    for group in result["groups"]:
        path_name = f"{group['symbol']} / {group['alternative'] or 'NORMAL'}"
        for channel, info in group["channels"].items():
            annual, pv = info["ranges"]["annual"], info["ranges"]["pv"]
            a = " / ".join(pct(x["value"]) for x in annual) if annual else "N/F"
            p = " / ".join(f"{x['value']:.2f}" for x in pv) if pv else "N/F"
            axis = info["most_sensitive_axis"] or "N/F"
            if group["symbol"] == "TSLA" and channel == "E":
                a, p, axis = "未校准（限定经济范围）", "—", "—"
            lines.append(
                f"| {path_name} | {channel} | {info['valid']}/{info['total']} | {a} | {p} | {info['hurdle_pass']} | {axis} |"
            )
    lines += [
        "",
        "失败年份、需求、缺口、M/E 警示、极值组合及匹配归因依据见 bundle.json。",
    ]
    return "\n".join(lines) + "\n"


def freeze(parent, destination):
    if original.replay(parent)["artifact_id"] != original.ORIGINAL_PARENT_ID:
        raise ValueError("D10_SIGNED_PARENT_REQUIRED")
    result = _result()
    with TemporaryDirectory(prefix="s3-v11-d10-report-") as directory:
        report = Path(directory) / REPORT
        report.write_text(render(result), encoding="utf-8")
        payload = dict(
            method_files=method_hashes(),
            result=result,
            source_files={REPORT: archive.file_hash(report)},
            parent_artifact_id=original.ORIGINAL_PARENT_ID,
            view_hashes=archive.view_hashes(result),
        )
        bundle = dict(artifact_id=archive.digest(payload), payload=payload)
        folder = archive.save_bundle(destination, bundle, {REPORT: report})
    return dict(
        artifact_id=bundle["artifact_id"],
        bundle=str(folder / "bundle.json"),
        report=str(folder / "sources" / REPORT),
        path_count=result["path_count"],
    )


def replay(path):
    checked = archive.read_bundle(path)
    payload = checked["payload"]
    if (
        payload["method_files"] != method_hashes()
        or payload["parent_artifact_id"] != original.ORIGINAL_PARENT_ID
    ):
        raise ValueError("D10_METHOD_OR_PARENT_MISMATCH")
    calculated = _result()
    result_hash = archive.digest(calculated)
    if result_hash != archive.digest(payload["result"]) or render(calculated) != (
        Path(path).parent / "sources" / REPORT
    ).read_text(encoding="utf-8"):
        raise ValueError("D10_RECOMPUTATION_DIFFERENCE")
    return dict(
        artifact_id=checked["artifact_id"],
        result_sha256=result_hash,
        verified=True,
        path_count=calculated["path_count"],
    )
