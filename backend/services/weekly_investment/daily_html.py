"""Deterministic, self-contained daily HTML presentation from a saved V2 document."""
import base64
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import escape
import re

TEMPLATES = {"wealth": "wealth-daily-html.v1", "investment": "investment-daily-html.v1"}
MAX_HTML = 384 * 1024
ACCOUNTS = {
    "IBKR": "IBKR", "TIGER": "老虎证券", "GUOJIN": "国金证券",
    "BINANCE_SPOT": "Binance", "CMB_CHAOCHAOBAO": "招商银行", "HSBC_ONE": "汇丰银行",
}
WEALTH_SECTIONS = ("资产负债总览", "资产明细", "负债情况", "养老资产", "净资产历史趋势",
                   "降杠杆及财富里程碑", "综合财务评估", "数据覆盖与限制")
INVESTMENT_SECTIONS = ("投资绩效总览", "六账户收益分析", "资产类别及标的收益贡献",
                      "当日成交与损益", "资金划转及净入金", "其他周期收益简评", "关键发现及数据质量")
CSS = """
*{box-sizing:border-box}body{margin:0;background:#f4f5f7;color:#20252b;font:15px/1.55 -apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif}
main{max-width:760px;margin:auto;padding:14px}h1{font-size:25px;margin:4px 0}header p{color:#707780;margin:0 0 14px}
section{background:#fff;border:1px solid #e7e9ec;border-radius:13px;padding:14px;margin:12px 0}
h2{font-size:18px;margin:0 0 12px}h3{font-size:15px;margin:14px 0 6px}p{margin:8px 0}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.card{padding:10px;border:1px solid #e8eaed;border-radius:10px}
.card span{display:block;color:#626d78;font-size:13px}.card strong{font-size:clamp(16px,4.5vw,24px);overflow-wrap:anywhere}
.table{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}th,td{padding:8px 5px;border-bottom:1px solid #edf0f2;text-align:left;vertical-align:top}
th{white-space:nowrap}th:not(:first-child),td:not(:first-child){text-align:right}td:first-child,td:nth-child(3){white-space:nowrap}.positive{color:#138052}.negative{color:#b52b30}.unknown,.note{color:#69737f}
.bar{margin:7px 0}.bar-label{display:flex;justify-content:space-between;gap:8px}.bar-label span:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}.bar-label span:last-child{flex-shrink:0}.track{height:9px;background:#edf0f2;border-radius:6px;overflow:hidden}.fill{height:100%;background:#6389b4;border-radius:6px}
.fill.positive{background:#278964}.fill.negative{background:#d75b5e}summary{cursor:pointer;text-align:center;padding:10px;color:#52616f}details[open] summary{border-top:1px solid #edf0f2}
details{position:relative}details[open]{padding-bottom:39px}details>summary{list-style:none}details[open]>summary{position:absolute;bottom:0;left:0;right:0}summary::-webkit-details-marker{display:none}summary::after{content:'  ﹀'}details[open] summary::after{content:'  ﹇'}
svg{width:100%;height:auto;display:block}.chart{margin-top:14px}ul{padding-left:20px} @media(max-width:360px){main{padding:8px}section{padding:10px}th,td{padding:6px 4px}}
"""


def number(value):
    if isinstance(value, dict):
        value = value.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def amount(value, *, minor=False, rate=False):
    n = number(value)
    if n is None:
        return "—"
    if minor:
        n /= 100
    if rate:
        return f"{n * 100:,.2f}%"
    return f"{n:,.2f}"


def e(value):
    return escape(str(value) if value is not None else "—", quote=True)


def table(headers, rows):
    if not rows:
        return '<p class="unknown">暂无合格明细</p>'
    return ('<div class="table"><table><thead><tr>' + ''.join(f'<th>{e(h)}</th>' for h in headers)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{e(v)}</td>' for v in row)
                + '</tr>' for row in rows) + '</tbody></table></div>')


def cards(rows):
    return '<div class="grid">' + ''.join(
        f'<div class="card"><span>{e(label)}</span><strong>{e(value)}</strong></div>'
        for label, value in rows) + '</div>'


def _markdown_blocks(text):
    """Allow only plain text, headings and table cells; no executable HTML or links."""
    blocks, rows = [], []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|") and line.endswith("|"):
            row = [cell.strip() for cell in line[1:-1].split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", cell) for cell in row):
                rows.append(row)
            continue
        if rows:
            blocks.append(table(rows[0], rows[1:]))
            rows = []
        if line:
            blocks.append(f'<p>{e(line.lstrip("# ").replace("**", ""))}</p>')
    if rows:
        blocks.append(table(rows[0], rows[1:]))
    return "".join(blocks)


def _sections(markdown):
    chunks = re.split(r"(?m)^##\s+[^\n]+\n", markdown)
    return [_markdown_blocks(chunk) for chunk in chunks[1:]]


def _bars(rows, *, minor=False, signed=False):
    rows = [(label, number(value)) for label, value in rows]
    maximum = max((abs(value) for _, value in rows if value is not None), default=Decimal(0))
    parts = []
    for label, value in rows:
        width = (abs(value) * 100 / maximum) if value is not None and maximum else 0
        cls = ("positive" if value > 0 else "negative" if value < 0 else "") if signed and value is not None else ""
        fill = f'<div class="fill {cls}" style="width:{width:.4f}%"></div>' if value is not None else ""
        parts.append(f'<div class="bar"><div class="bar-label"><span title="{e(label)}">{e(label)}</span>'
                     f'<span class="{cls}">{e(amount(value, minor=minor))}</span></div>'
                     f'<div class="track">{fill}</div></div>')
    return "".join(parts) or '<p class="unknown">暂无合格图表数据</p>'


def _trend(points, *, minor=False):
    rows = [(p.get("date") or p.get("label"), number(p.get("value"))) for p in points]
    known = [v for _, v in rows if v is not None]
    if not known:
        return '<p class="unknown">暂无合格趋势数据</p>'
    lo, hi = min(known), max(known)
    marks, prev = [], None
    for i, (_, value) in enumerate(rows):
        if value is None:
            prev = None
            continue
        x = 15 + 270 * i / max(1, len(rows) - 1)
        y = 92 - 76 * float((value - lo) / (hi - lo)) if hi != lo else 54
        point = (x, y)
        if prev is not None:
            marks.append(f'<line x1="{prev[0]:.2f}" y1="{prev[1]:.2f}" x2="{x:.2f}" y2="{y:.2f}" stroke="#6389b4" stroke-width="2"/>')
        marks.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3" fill="#6389b4"/>')
        prev = point
    return '<svg viewBox="0 0 300 106" role="img" aria-label="净资产趋势">' + "".join(marks) + '</svg>' + table(("日期", "净资产"), [(k, amount(v, minor=minor)) for k, v in rows])


def _wealth(document):
    metrics = document["metrics"]
    closing = metrics.get("closing") or {}
    changes = metrics.get("changes") or {}
    presentation = metrics.get("html_presentation") or {}
    sections = _sections(presentation.get("markdown", ""))
    charts = presentation.get("charts", [])
    overview = cards([(label, amount(closing.get(key), minor=True)) for key, label in (
        ("core_net_worth_cny_minor", "核心净资产"), ("core_assets_cny_minor", "核心资产"),
        ("liabilities_cny_minor", "负债"), ("ordinary_investable_cny_minor", "普通可投资资产"))])
    overview += table(("指标", "期间观察变化"), [("核心净资产", amount(changes.get("core_net_worth_cny_minor"), minor=True)),
        ("负债", amount(changes.get("liabilities_cny_minor"), minor=True))])
    groups = [[], [], [], []]
    for chart in charts:
        if not isinstance(chart, dict):
            continue
        title = str(chart.get("title", ""))
        points = chart.get("points") or []
        if not isinstance(points, list) or not all(isinstance(p, dict) for p in points):
            continue
        unit = chart.get("unit")
        if unit not in ("CNY", "CNY_MINOR"):
            continue
        if "趋势" in title and chart.get("kind") == "line":
            groups[3].append(f'<h3>{e(title)}</h3>' + _trend(points, minor=unit == "CNY_MINOR"))
        else:
            index = 2 if "养老" in title else 1 if "负债" in title else 0
            groups[index].append(f'<h3>{e(title)}</h3>' + _bars([(p.get("label"), p.get("value")) for p in points], minor=unit == "CNY_MINOR"))
    def source_section(index):
        return sections[index] if index < len(sections) else '<p class="unknown">暂无已冻结明细</p>'
    return [
        overview + source_section(0),
        "".join(groups[0]) + source_section(1),
        "".join(groups[1]) + source_section(2),
        "".join(groups[2]) + source_section(3),
        "".join(groups[3]) + source_section(5),
        source_section(6),
        source_section(4),
        '<p>数据资格：' + e(metrics.get("source_quality")) + '</p>' + source_section(7),
    ]


def _performance_values(performance):
    return tuple(amount(performance.get(key), rate=key == "modified_dietz") for key in
                 ("opening_value", "closing_value", "net_external_flow", "net_investment_gain", "modified_dietz"))


def _instrument_name(report, item):
    named = ((report.get("html_names") or {}).get(item.get("source"), {})
             .get(item.get("instrument_ref")) or {}).get("name")
    return named or item.get("instrument_name") or item.get("name") or "名称待确认"


def _contributions(report, decision, gain):
    rows = []
    for item in decision.get("gross_price_contributions", []):
        value = number(item.get("gross_price_contribution"))
        if value is not None:
            name = _instrument_name(report, item)
            rows.append((str(name) + " · " + ACCOUNTS.get(item.get("source"), "账户待确认"), value))
    positives = sorted((r for r in rows if r[1] > 0), key=lambda r: (-r[1], r[0]))
    negatives = sorted((r for r in rows if r[1] < 0), key=lambda r: (r[1], r[0]))
    zeros = [r for r in rows if r[1] == 0]
    groups = (negatives, positives) if gain is not None and gain < 0 else (positives, negatives)
    top = [r for group in groups for r in group[:3]]
    more = [r for group in groups for r in group[3:]] + zeros
    # Keep grouping order when expanded; keep the single disclosure control at bottom.
    grouped = []
    for group in groups:
        grouped.extend(group)
    grouped += zeros
    collapsed = _bars(top, signed=True)
    expanded = _bars(grouped, signed=True)
    detail = (f'<div class="rank-short">{collapsed}</div><details class="rank-expand"><summary aria-label="展开或收起全部标的">全部标的</summary>'
              f'<div class="rank-full">{expanded}</div></details>' if more else collapsed)
    categories = decision.get("gross_category_contributions") or {}
    result = _bars([(k, v) for k, v in categories.items()], signed=True)
    aligned = decision.get("aligned_attribution") or {}
    return result + '<h3>有据毛价格贡献（不等于净收益）</h3>' + detail + table(
        ("口径", "人民币"), [("组合未解释差额", amount(aligned.get("portfolio_unexplained_difference"))),
                            ("账户至组合折算差额", amount(aligned.get("account_to_portfolio_translation_difference"))),
                            ("原正式未分配", amount(report.get("unallocated")))])


def _investment(document):
    data = document["metrics"]
    report = data.get("report") or {}
    decision = report.get("decision_reference") or {}
    portfolio = report.get("portfolio") or {}
    estimate = (decision.get("decision_portfolio") or {}).get("conditional_six_source") or {}
    conditional = estimate.get("performance") or {}
    gain = number(portfolio.get("net_investment_gain"))
    if gain is None:
        gain = number(conditional.get("net_investment_gain"))
    label = "正式收益" if number(portfolio.get("net_investment_gain")) is not None else "条件估算"
    overview = cards([(label + "（元）", amount(gain)),
                      (label + "收益率", amount((portfolio if label == "正式收益" else conditional).get("modified_dietz"), rate=True))])
    refs = decision.get("reference_asset_totals") or {}
    overview += cards([("期初参考资产（元，非正式净值）", amount(refs.get("opening"))),
                       ("期末参考资产（元，非正式净值）", amount(refs.get("closing")))])
    overview += table(("口径", "期初", "期末", "净入金", "净收益", "收益率"), [
        ("正式", *_performance_values(portfolio)), ("条件估算", *_performance_values(conditional))])
    assumptions = estimate.get("assumptions") or []
    if assumptions:
        overview += "<p>条件估算依据：" + e("；".join(map(str, assumptions))) + "</p>"
    overview += '<p>净收益＝期末净值－期初净值－净入金。</p><p>收益率＝Modified Dietz（原后端结果）。</p>'
    source_rows = {r["source"]: r for r in report.get("sources", [])}
    references = {r["source"]: r for r in decision.get("accounts", [])}
    accounts = []
    for source, name in ACCOUNTS.items():
        row = source_rows.get(source, {})
        ref = references.get(source, {})
        accounts.append((name, "正式", *_performance_values(row.get("performance") or {})))
        estimated = (ref.get("conditional_estimate") or {}).get("performance") or {}
        if estimated:
            accounts.append((name, "条件估算", *_performance_values(estimated)))
        elif any(number(ref.get(k)) is not None for k in ("opening", "closing")):
            accounts.append((name, "参考资产", amount(ref.get("opening")), amount(ref.get("closing")), "—", "—", "—"))
    account_table = table(("账户", "口径", "期初", "期末", "净入金", "净收益", "收益率"), accounts)
    trade = report.get("trade_activity") or {}
    fills = []
    for item in trade.get("executions", []):
        reported = item.get("source_reported_quote_amount")
        quote = reported if reported is not None else item.get("gross_calculated_amount")
        pnl = item.get("realized_pnl") if item.get("direction") == "SELL" else item.get("buy_since_fill_pnl")
        pnl = pnl or {}
        fills.append((ACCOUNTS.get(item.get("source"), item.get("source")), item.get("direction"),
                      _instrument_name(report, item),
                      amount(item.get("quantity")), amount(item.get("price")), amount(quote),
                      (item.get("quote_currency") if reported is not None else item.get("currency")),
                      item.get("amount_basis"), amount(pnl.get("amount")), pnl.get("currency"), pnl.get("status")))
    if not fills:
        executed = '<p>本期确认无成交。</p>' if trade.get("status") == "COMPLETE" else '<p class="unknown">成交明细缺证，不代表零成交。</p>'
    else:
        executed = table(("账户", "方向", "标的", "数量", "价格", "成交金额", "币种", "金额依据", "逐笔损益", "损益币种", "资格"), fills)
    executed += table(("账户", "覆盖", "实际成交数"), [
        (ACCOUNTS.get(r.get("source"), r.get("source")), r.get("status"), r.get("actual_execution_count"))
        for r in trade.get("coverage", [])])
    funding = table(("账户", "正式净入金"), [(name, amount((source_rows.get(k, {}).get("performance") or {}).get("net_external_flow"))) for k, name in ACCOUNTS.items()])
    observed = []
    for source, activity in (decision.get("observed_activity") or {}).items():
        for item in activity.get("entries", []):
            if not (item.get("transfer_scope") or item.get("kind") in {
                "DEPOSIT", "WITHDRAWAL", "TRANSFER", "CASH_TRANSFER", "EXTERNAL_CASH", "INTERNAL_TRANSFER"
            }):
                continue
            observed.append((ACCOUNTS.get(source, source), item.get("business_date") or item.get("source_business_date"),
                             item.get("transfer_scope") or item.get("kind"),
                             amount(item.get("native_amount", item.get("amount"))), item.get("currency"),
                             amount(item.get("cny_amount")), activity.get("qualification")))
    funding += '<h3>已观察资金活动（不另作本金合计）</h3>' + table(
        ("账户", "日期", "性质", "原币金额", "币种", "人民币", "资格"), observed)
    other = table(("期间", "期初", "期末", "净入金", "净收益", "收益率"), [
        (label, *_performance_values((data.get(key) or {}).get("portfolio", {}))) for key, label in
        (("month_to_date", "本月至今"), ("year_to_date", "本年至今"))])
    quality = '<p>数据资格：' + e(data.get("source_quality")) + '</p>'
    quality += table(("账户", "覆盖"), [(name, source_rows.get(k, {}).get("coverage", "UNKNOWN")) for k, name in ACCOUNTS.items()])
    # Candidate narrative remains escaped and is not parsed as authoritative numbers.
    issues = report.get("issues") or []
    if issues:
        quality += "<p>来源限制：" + e("；".join(map(str, issues))) + "</p>"
    narrative = _sections(document["markdown"])
    if len(narrative) == len(INVESTMENT_SECTIONS):
        quality += narrative[-1]
    return [overview, account_table, _contributions(report, decision, gain), executed,
            funding, other, quality]


def render(kind, cutoff, document):
    template = TEMPLATES.get(kind)
    if template is None or document["template_version"] != template or cutoff.weekday() == 6:
        raise ValueError("REPORT_HTML_TEMPLATE_INVALID")
    names, bodies = (WEALTH_SECTIONS, _wealth(document)) if kind == "wealth" else (INVESTMENT_SECTIONS, _investment(document))
    title = "财富总览日报" if kind == "wealth" else "投资收益日报"
    weekday = "一二三四五六日"[cutoff.weekday()]
    content = "".join(f'<section><h2>{i + 1}、{name}</h2>{body}</section>' for i, (name, body) in enumerate(zip(names, bodies)))
    style = CSS + '.rank-expand[open]{margin-top:0}.rank-short:has(+.rank-expand[open]){display:none}'
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" '
            f'content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:"><title>{title}</title>'
            f'<style>{style}</style></head><body><main><header><h1>{title}</h1><p>{cutoff.isoformat()} · 星期{weekday}</p></header>'
            f'{content}</main></body></html>').encode("utf-8")


def make_artifact(kind, cutoff, document):
    raw = render(kind, cutoff, document)
    if len(raw) > MAX_HTML:
        raise ValueError("REPORT_HTML_TOO_LARGE")
    prefix = "Wealth" if kind == "wealth" else "Return"
    return {"filename": f"{prefix}_Daily_{cutoff.isoformat()}.html", "mime_type": "text/html",
            "template_version": document["template_version"], "size": len(raw),
            "sha256": sha256(raw).hexdigest(), "base64": base64.b64encode(raw).decode("ascii")}


def verify_artifact(kind, cutoff, document):
    artifact = document.get("html_artifact")
    if artifact is None:
        if document.get("template_version") in TEMPLATES.values():
            raise ValueError("CORRUPT_REPORT_HTML")
        return None
    prefix = "Wealth" if kind == "wealth" else "Return"
    try:
        raw = base64.b64decode(artifact["base64"], validate=True)
        if (kind not in TEMPLATES or document.get("template_version") != TEMPLATES[kind]
                or cutoff.weekday() == 6 or artifact["template_version"] != document["template_version"]
                or artifact["filename"] != f"{prefix}_Daily_{cutoff.isoformat()}.html"
                or artifact["mime_type"] != "text/html"
                or artifact["size"] != len(raw) or len(raw) > MAX_HTML
                or sha256(raw).hexdigest() != artifact["sha256"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("CORRUPT_REPORT_HTML") from None
    return artifact
