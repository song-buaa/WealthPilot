"""Deterministic, self-contained daily HTML presentation from a saved V2 document."""
import base64
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import escape
import re

TEMPLATES = {"wealth": "wealth-daily-html.v1", "investment": "investment-daily-html.v1"}
CURRENT_TEMPLATES = {kind: name.replace(".v1", ".v2") for kind, name in TEMPLATES.items()}
HTML_TEMPLATES = {*TEMPLATES.values(), *CURRENT_TEMPLATES.values()}
MAX_HTML = 384 * 1024
ACCOUNTS = {
    "IBKR": "IBKR", "TIGER": "老虎证券", "GUOJIN": "国金证券",
    "BINANCE_SPOT": "Binance", "CMB_CHAOCHAOBAO": "招商银行", "HSBC_ONE": "汇丰银行",
}
WEALTH_SECTIONS = ("资产负债总览", "资产明细", "负债情况", "养老资产", "净资产历史趋势",
                   "降杠杆及财富里程碑", "综合财务评估", "数据覆盖与限制")
INVESTMENT_SECTIONS = ("投资绩效总览", "账户收益分析", "资产类别及标的贡献",
                      "当日成交与损益", "资金调拨与净入金", "其他周期收益", "关键绩效发现及数据质量")
CSS = r"""
*{box-sizing:border-box}
body{margin:0;background:#f1f5f9;color:#17243a;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:760px;margin:0 auto;padding:0 12px 4px}
header{margin:0;padding:0 4px 8px}
h1{font-size:28px;line-height:1.25;margin:0 0 3px;letter-spacing:-.7px}
.brand{font-weight:750;color:#2563eb;letter-spacing:.4px}
.muted,small{color:#64748b}
.tag{display:inline-block;background:#e5edf9;color:#315b99;border-radius:6px;padding:3px 9px;font-size:12px;margin-top:8px}
nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 16px}
nav a{color:#315b99;background:#fff;border:1px solid #e2e8f0;border-radius:7px;text-decoration:none;padding:5px 10px;font-size:12px}
section{background:white;border:1px solid #e2e8f0;border-radius:16px;margin-bottom:14px;padding:16px;box-shadow:0 2px 8px #0f172a06}
h2{font-size:19px;margin:0 0 14px;display:flex;gap:9px;align-items:center}
h2 span{color:#2563eb;font-size:12px;font-weight:700}
h3,figcaption{font-size:14px;font-weight:700;margin:17px 0 9px}
p{margin:10px 0;color:#475569;font-size:14px}
.hero{padding:17px;background:#f4f8ff;border-radius:12px;display:flex;flex-direction:column;gap:3px}
.hero strong{font-size:34px;letter-spacing:-1px;line-height:1.2}
.hero.compact strong{font-size:27px}
.hero span{font-size:13px;color:#64748b}
.hero .down,.down{color:#b91c1c!important}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:10px 0}
.kpi{border:1px solid #e5eaf1;border-radius:10px;padding:10px;display:flex;flex-direction:column;gap:3px}
.kpi strong{font-size:clamp(14px,4vw,22px);letter-spacing:-.5px;white-space:nowrap}
.kpi span{font-size:11px;color:#64748b}
.ratio{display:flex;justify-content:space-between;font-size:12px;margin:9px 0}
.ratio-track,.track{height:8px;background:#e8eef6;border-radius:9px;overflow:hidden}
.ratio-track{background:#16a34a}
.ratio-track i{display:block;background:#64748b;height:100%}
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:12px;line-height:1.5}
th,td{padding:9px 5px;border-bottom:1px solid #e8edf4;text-align:right;white-space:nowrap}
th{background:#f5f7fb;color:#64748b;font-weight:600}
td:first-child,th:first-child{text-align:left;white-space:normal}
figure{margin:12px 0 16px;padding:12px;border:1px solid #e5eaf1;border-radius:12px}
figure figcaption{margin:0 0 12px}
.donut{display:grid;grid-template-columns: minmax(95px,140px) minmax(0,1fr);align-items:center;gap:12px}
.donut svg{width:100%}
.legend{display:flex;align-items:center;gap:6px;font-size:12px;margin:7px 0}
.legend i{width:8px;height:8px;border-radius:2px;flex:none}
.legend span{flex:1;min-width:0}
.legend small{display:block;font-size:10px}
.legend b{font-size:11px;white-space:nowrap}
.barrow{margin:10px 0}
.barrow>div:first-child{display:flex;justify-content:space-between;gap:8px;font-size:12px;margin-bottom:5px}
.track i{display:block;height:100%;background:#2563eb;border-radius:9px}
.svgmuted{fill:#64748b}
.svgtext{fill:#17243a}
.trend{width:100%;display:block}
aside{background:#fff8e8;border-left:3px solid #d97706;padding:10px;font-size:13px;margin:12px 0}
.milestone{display:flex;flex-direction:column;padding:12px 0;border-bottom:1px solid #e2e8f0}
.milestone b{color:#166534;font-size:14px}
.milestone span{font-size:18px;font-weight:700}
footer{padding:12px 8px;font-size:11px;color:#64748b;overflow-wrap:anywhere}
@media(max-width:390px){section{padding:12px}
.donut{grid-template-columns:95px minmax(0,1fr);gap:8px}
.legend b{font-size:10px}
th,td{font-size:11px;padding:8px 3px}
.kpi{padding:8px}
}
@media print{body{background:white}
section{box-shadow:none;break-inside:avoid}
nav{display:none}
}
header .muted{font-size:13px;line-height:1.5}
section:last-child{margin-bottom:4px}
.pension-table .pillar td{background:#f0f5fb;color:#17243a;font-weight:700;padding-top:11px;padding-bottom:11px}
.pension-table .pillar td:first-child{border-left:3px solid #2563eb;padding-left:8px}
.pension-table .pillar.p2 td:first-child{border-left-color:#0d9488}
.pension-table .pillar.p3 td:first-child{border-left-color:#d97706}
.pension-table .child td{color:#475569}
.pension-table .child td:first-child{padding-left:22px;position:relative}
.pension-table .child td:first-child:before{content:"";position:absolute;left:10px;top:0;bottom:0;border-left:1px solid #cbd5e1}
.pension-table .child td:first-child:after{content:"";position:absolute;left:10px;top:50%;width:7px;border-top:1px solid #cbd5e1}
.pension-table .total td{background:#e8eff9;font-weight:750;color:#17243a;border-top:2px solid #c5d3e6}
.pension-table td:last-child{white-space:nowrap}

.up{color:#15803d!important}
.neutral{color:#64748b!important}
.return-hero{display:grid;grid-template-columns:1fr;gap:10px}
.return-hero .hero{min-width:0}
.return-hero .hero strong{font-size:clamp(26px,8vw,36px)}
.return-hero .hero.secondary{background:#f7f9fc}
.return-hero .hero.secondary strong{font-size:28px}
.note{color:#64748b;font-size:12px;line-height:1.65;margin:9px 0 0}
.account-table{table-layout:fixed}
.account-table th:first-child{width:34%}
.account-table th:nth-child(2){width:31%}
.account-table td{font-size:13px}
.account-table td:first-child{font-weight:600}
.account-table tr:last-child td{border-bottom:0}
.diverge{height:10px;border-radius:4px;background:#edf2f7;position:relative;overflow:hidden}
.diverge:before{content:'';height:100%;position:absolute;left:50%;width:1px;background:#aab7c8}
.diverge i{position:absolute;top:0;height:100%;border-radius:3px}
.diverge i.pos{background:#16a34a}
.diverge i.neg{background:#dc2626}
.axis{display:flex;justify-content:space-between;color:#64748b;font-size:11px;margin-top:4px}
.barrow b{white-space:nowrap}
.periods{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.periods .kpi strong{font-size:clamp(13px,4.4vw,22px)}
.periods .kpi:first-child{grid-column:1/-1;background:#f4f8ff}
.periods .kpi .sub{font-size:12px;color:#64748b}
.events{list-style:none;margin:0;padding:0}
.events li{padding:10px 0;border-bottom:1px solid #e8edf4}
.events li:last-child{border-bottom:0}
.events b{display:block;font-size:14px}
.events small{display:block;line-height:1.6}
.findings{margin:0;padding-left:18px;color:#475569;font-size:14px}
.findings li{margin:7px 0}
details{margin-top:12px;border-top:1px solid #e8edf4;padding-top:10px}
summary{cursor:pointer;color:#2563eb;font-weight:600;font-size:13px;list-style-position:inside}
.quality{background:#fff8e8;border-radius:8px;padding:10px 12px;color:#854d0e;font-size:12px;line-height:1.65;margin-top:10px}
.mini{font-size:12px;color:#64748b;margin-bottom:7px}
@media(min-width:580px){.return-hero{grid-template-columns:1.2fr 1fr}
.periods{grid-template-columns:repeat(3,minmax(0,1fr))}
.periods .kpi:first-child{grid-column:auto}
}
@media(max-width:360px){.account-table td,.account-table th{font-size:11px}
.account-table th:first-child{width:35%}
.account-table th:nth-child(2){width:31%}
.periods .kpi{padding:8px}
}


.summary-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
.summary-grid .kpi:last-child{grid-column:1/-1}
.summary-grid .kpi strong{font-size:clamp(13px,4.4vw,21px)}
.flow-kpi{background:#f4f8ff;border-radius:10px;padding:11px 13px;margin-bottom:7px;display:flex;align-items:center;justify-content:space-between;gap:8px}
.flow-kpi strong{font-size:20px;white-space:nowrap}
.flow-kpi span{font-size:13px;color:#64748b}
.arrow-toggle summary{list-style:none;display:flex;align-items:center;justify-content:center;height:44px;padding:0;border:0;border-radius:10px;background:#f4f8ff;touch-action:manipulation}
.arrow-toggle summary::-webkit-details-marker{display:none}
.arrow-toggle summary::marker{content:''}
.arrow-toggle summary:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.arrow-toggle summary::after{content:'';display:block;width:10px;height:10px;border-right:2px solid #2563eb;border-bottom:2px solid #2563eb;transform:rotate(45deg) translate(-2px,-2px);transition:transform .15s}
.arrow-toggle[open] summary::after{transform:rotate(225deg) translate(-2px,-2px)}
.arrow-toggle .extra{padding-top:3px}
.reconcile{display:grid;grid-template-columns:1fr auto;gap:6px 8px;padding:10px 12px;margin:0 0 12px;background:#f4f8ff;border-radius:10px;font-size:12px}
.reconcile b{white-space:nowrap}
.reconcile .total{border-top:1px solid #dbe5f0;padding-top:6px;font-weight:700}
.note strong{font-weight:600}
.return-hero{grid-template-columns:1.2fr 1fr;gap:8px}
.return-hero .hero{padding:12px}
.return-hero .hero strong{font-size:clamp(19px,5.5vw,34px);white-space:nowrap}
.return-hero .hero.secondary strong{font-size:clamp(19px,5.5vw,34px)}
@media(max-width:360px){.return-hero .hero{padding:9px}
.return-hero .hero small{font-size:11px}
.return-hero .hero strong{font-size:19px}
.return-hero .hero.secondary strong{font-size:19px}
}

.instrument-toggle{position:absolute;width:1px;height:1px;opacity:0;margin:0;clip-path:inset(50%)}
.instrument-extra{display:none}
.instrument-toggle:checked~.instrument-extra{display:contents}
.instrument-arrow{display:flex;align-items:center;justify-content:center;min-height:44px;cursor:pointer;touch-action:manipulation;background:transparent;margin:2px 0 -5px}
.instrument-arrow span{display:block;width:10px;height:10px;border-right:2px solid #64748b;border-bottom:2px solid #64748b;transform:rotate(45deg);margin-top:-5px}
.instrument-toggle:checked~.instrument-arrow span{transform:rotate(225deg);margin-top:5px}
.instrument-toggle:focus-visible~.instrument-arrow{outline:2px solid #2563eb;outline-offset:2px;border-radius:6px}

.account-table th:last-child{white-space:normal;overflow-wrap:normal;line-height:1.35}
.account-rate-label{display:block}

.instrument-toggle:checked~.instrument-initial{display:none}
.execution-table{min-width:0}
.execution-table th{white-space:normal}
.execution-table td[colspan]{text-align:center;color:#64748b;padding:13px 4px}

.barrow>div:first-child>span{min-width:0;overflow-wrap:anywhere}
.barrow>div:first-child>b{flex:none}
.barrow>div:first-child>.instrument-name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;overflow-wrap:normal}
@media(max-width:360px){.instrument-name{font-size:11px}
}

.trade-empty{background:#f4f8ff;border-radius:10px;padding:12px 14px;margin-bottom:10px}
.trade-empty strong{font-size:15px}
.trade-empty p{font-size:12px;margin:3px 0 0;color:#64748b}
.trade-coverage{table-layout:fixed}
.trade-coverage th,.trade-coverage td{white-space:normal}
.trade-coverage th:first-child{width:36%}
.trade-coverage th:nth-child(2){width:30%}

.unknown{color:#64748b}
.tablewrap{max-width:100%}

.rank-expand{position:relative;padding-bottom:44px}
.rank-expand>summary{position:absolute;bottom:0;left:0;right:0}

.rank-short:has(+.rank-expand[open]){display:none}
.rank-expand:not([open]){margin-top:0}

.positive{color:#15803d}
.negative{color:#b91c1c}
.track .positive{background:#16a34a}
.track .negative{background:#dc2626}

.kpi strong,.hero strong{white-space:normal;overflow-wrap:anywhere}
p,aside,small,.quality{overflow-wrap:anywhere}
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


def money(value, *, minor=False, signed=False):
    n = number(value)
    if n is None:
        return "—"
    if minor:
        n /= 100
    prefix = "−" if n < 0 else "+" if signed and n > 0 else ""
    return f"{prefix}¥{abs(n):,.2f}"


def tone(value):
    n = number(value)
    return "down" if n is not None and n < 0 else "up" if n is not None and n > 0 else "neutral"


def native_number(value):
    n = number(value)
    return format(n, "f") if n is not None else "—"


def e(value):
    return escape(str(value) if value is not None else "—", quote=True)


def table(headers, rows, *, cls=""):
    if not rows:
        return '<p class="unknown">暂无合格明细</p>'
    return (f'<div class="tablewrap"><table class="{cls}"><thead><tr>' + ''.join(f'<th>{e(h)}</th>' for h in headers)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{e(v)}</td>' if cls != "account-table" or col == 0 else f'<td class="{tone(str(v).replace("¥", "").replace("−", "-").replace(",", "").rstrip("%"))}">{e(v)}</td>' for col, v in enumerate(row))
                + '</tr>' for row in rows) + '</tbody></table></div>')


def cards(rows):
    return '<div class="grid">' + ''.join(
        f'<div class="kpi"><span>{e(label)}</span><strong>{e(value)}</strong></div>'
        for label, value in rows) + '</div>'


def hero(label, value, detail=None, *, secondary=False, value_class="", detail_class=""):
    cls = "hero secondary" if secondary else "hero"
    return (f'<div class="{cls}"><small>{e(label)}</small><strong class="{value_class}">{e(value)}</strong>'
            + (f'<span class="{detail_class}">{e(detail)}</span>' if detail else "") + "</div>")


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
        if signed and value is not None:
            width /= 2
            left = Decimal(50) - width if value < 0 else Decimal(50)
            fill = f'<i class="{"neg" if value < 0 else "pos"}" style="left:{left:.4f}%;width:{width:.4f}%"></i>'
        else:
            fill = f'<i class="{cls}" style="width:{width:.4f}%"></i>' if value is not None else ""
        parts.append(f'<div class="barrow"><div><span class="instrument-name" title="{e(label)}">{e(label)}</span>'
                     f'<b class="{cls}">{e(amount(value, minor=minor))}</b></div>'
                     f'<div class="{"diverge" if signed else "track"}">{fill}</div></div>')
    return "".join(parts) or '<p class="unknown">暂无合格图表数据</p>'


def _donut(points, *, minor=False):
    known = [(str(p.get("label")), number(p.get("value"))) for p in points]
    total = sum((value for _, value in known if value is not None and value > 0), Decimal(0))
    if not total or any(value is None or value < 0 for _, value in known):
        return _bars(known, minor=minor)
    colors = ("#2563eb", "#0d9488", "#d97706", "#64748b", "#8b5cf6", "#16a34a")
    offset = Decimal(0)
    arcs, legends = [], []
    for index, (label, value) in enumerate(known):
        share = value * 100 / total
        color = colors[index % len(colors)]
        arcs.append(f'<circle cx="50" cy="50" r="36" fill="none" stroke="{color}" stroke-width="20" '
                    f'pathLength="100" stroke-dasharray="{share:.6f} {100-share:.6f}" stroke-dashoffset="{-offset:.6f}" '
                    'transform="rotate(-90 50 50)"/>')
        legends.append(f'<div class="legend"><i style="background:{color}"></i><span>{e(label)}'
                       f'<small>{share:.1f}%</small></span><b>{e(amount(value, minor=minor))}</b></div>')
        offset += share
    return '<div class="donut"><svg viewBox="0 0 100 100" role="img" aria-label="结构占比">' + "".join(arcs) + '</svg><div>' + "".join(legends) + '</div></div>'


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
    return '<svg class="trend" viewBox="0 0 300 106" role="img" aria-label="净资产趋势">' + "".join(marks) + '</svg>' + table(("日期", "净资产"), [(k, amount(v, minor=minor)) for k, v in rows])


def _wealth(document):
    metrics = document["metrics"]
    closing = metrics.get("closing") or {}
    changes = metrics.get("changes") or {}
    presentation = metrics.get("html_presentation") or {}
    sections = _sections(presentation.get("markdown", ""))
    charts = presentation.get("charts", [])
    fields = (("core_assets_cny_minor", "核心总资产"), ("liabilities_cny_minor", "已登记总负债"),
              ("pension_benefit_cny_minor", "独立养老权益"), ("extended_net_worth_cny_minor", "扩展净资产参考"))
    delta = changes.get("core_net_worth_cny_minor")
    overview = hero("核心净资产", money(closing.get("core_net_worth_cny_minor"), minor=True),
                    money(delta, minor=True, signed=True) + " 较上一业务日", detail_class=tone(delta))
    overview += '<div class="grid">'
    for key, label in fields:
        change = changes.get(key)
        overview += (f'<div class="kpi"><span>{label}</span><strong>{e(money(closing.get(key), minor=True))}</strong>'
                     f'<small class="{tone(change)}">{e("与昨日持平" if number(change) == 0 else money(change, minor=True, signed=True))}</small></div>')
    overview += "</div>"
    assets, debt = number(closing.get("core_assets_cny_minor")), number(closing.get("liabilities_cny_minor"))
    if assets is not None and assets > 0 and debt is not None:
        ratio = debt / assets * 100
        width = min(Decimal(100), max(Decimal(0), ratio))
        overview += (f'<div class="ratio"><b>核心资产负债率</b><b>{ratio:.2f}%</b></div>'
                     f'<div class="ratio-track"><i style="width:{width:.4f}%"></i></div>'
                     f'<div class="ratio muted"><span>负债 {ratio:.2f}%</span><span>净资产 {100-ratio:.2f}%</span></div>')
    rows = []
    for key, label in (*fields[:2], ("core_net_worth_cny_minor", "核心净资产"), *fields[2:]):
        end = number(closing.get(key))
        change = number(changes.get(key))
        before = end-change if end is not None and change is not None else None
        rows.append((label, amount(before, minor=True), amount(end, minor=True), amount(change, minor=True)))
    overview += '<h3>每日财富变化</h3>' + table(("指标", "上一业务日", "当日", "变化"), rows)
    overview += '<p>两端同口径可比时，观察差仍不等同投资收益或资金流；不可比的变化保持未知。</p>'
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
            groups[3].append(f'<figure><figcaption>{e(title)}</figcaption>' + _trend(points, minor=unit == "CNY_MINOR") + "</figure>")
        else:
            index = 2 if "养老" in title else 1 if "负债" in title else 0
            diagram = (_bars([(p.get("label"), p.get("value")) for p in points], minor=unit == "CNY_MINOR")
                       if "持仓" in title else _donut(points, minor=unit == "CNY_MINOR"))
            groups[index].append(f'<figure><figcaption>{e(title)}</figcaption>' + diagram + "</figure>")
    def source_section(index):
        return sections[index] if index < len(sections) else '<p class="unknown">暂无已冻结明细</p>'
    pension = presentation.get("pension") or []
    hierarchy = ""
    if pension:
        rows = []
        for idx, pillar in enumerate(pension):
            rows.append(f'<tr class="pillar p{idx+1}"><td>{e(pillar.get("label"))}</td><td>{e(money(pillar.get("value"), minor=True))}</td></tr>')
            for item in pillar.get("items", []):
                rows.append(f'<tr class="child"><td>{e(item.get("label"))}<br><small>{e(item.get("semantics"))}</small></td>'
                            f'<td>{e(money(item.get("value"), minor=True))}</td></tr>')
        rows.append(f'<tr class="total"><td>养老登记合计</td><td>{e(money(presentation.get("pension_registered"), minor=True))}</td></tr>')
        hierarchy = '<div class="tablewrap"><table class="pension-table"><thead><tr><th>支柱及项目</th><th>登记金额</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>"
    manual_assets = presentation.get("manual_assets") or []
    bank_table = '<h3>银行及住房明细</h3>' + table(("账户","金额"), [(row.get("label"), money(row.get("value"), minor=True)) for row in manual_assets]) if manual_assets else ""
    return [
        overview,
        "".join(groups[0]) + bank_table + source_section(1),
        hero("总负债", amount(closing.get("liabilities_cny_minor"), minor=True)) + "".join(groups[1]) + source_section(2),
        "".join(groups[2]) + hierarchy + source_section(3),
        "".join(groups[3]) + source_section(5),
        source_section(6),
        source_section(4),
        '<p>数据资格：' + e(metrics.get("source_quality")) + '</p>' + source_section(7) + source_section(0),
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
    detail = (f'<div class="rank-short">{collapsed}</div><details class="rank-expand arrow-toggle"><summary aria-label="展开或收起全部标的"></summary>'
              f'<div class="rank-full">{expanded}</div></details>' if more else collapsed)
    categories = decision.get("gross_category_contributions") or {}
    result = _bars([(k, v) for k, v in categories.items()], signed=True)
    aligned = decision.get("aligned_attribution") or {}
    return '<figure><figcaption>资产类别贡献</figcaption>' + result + '</figure><figure><figcaption>标的贡献</figcaption>' + detail + '</figure><p class="note">有据毛价格贡献不等于净收益。</p>' + table(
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
    overview = '<div class="return-hero">' + hero("组合净收益（" + label + "）", money(gain, signed=True), value_class=tone(gain)) + hero(
        "Modified Dietz 收益率", amount((portfolio if label == "正式收益" else conditional).get("modified_dietz"), rate=True),
        secondary=True, value_class=tone((portfolio if label == "正式收益" else conditional).get("modified_dietz"))) + "</div>"
    refs = decision.get("reference_asset_totals") or {}
    overview += '<div class="summary-grid">' + "".join(
        f'<div class="kpi"><span>{e(name)}</span><strong>{e(value)}</strong></div>' for name, value in (
        ("期初组合估值", money(refs.get("opening"))), ("期末组合估值", money(refs.get("closing"))),
        ("净入金（" + label + "）", money((portfolio if label == "正式收益" else conditional).get("net_external_flow"), signed=True)))) + "</div>"
    assumptions = estimate.get("assumptions") or []
    overview += '<p class="note">净收益＝期末净值－期初净值－净入金。<br>Modified Dietz 收益率＝组合净收益 ÷（期初组合估值＋按时间加权的净入金）。</p>'
    source_rows = {r["source"]: r for r in report.get("sources", [])}
    references = {r["source"]: r for r in decision.get("accounts", [])}
    accounts = []
    for source, name in ACCOUNTS.items():
        row = source_rows.get(source, {})
        ref = references.get(source, {})
        formal = row.get("performance") or {}
        estimated = (ref.get("conditional_estimate") or {}).get("performance") or {}
        qualified = formal if number(formal.get("net_investment_gain")) is not None else estimated
        basis = "正式" if qualified is formal else "条件估算" if qualified else "缺证"
        accounts.append((name, money(qualified.get("net_investment_gain"), signed=True),
                         amount(qualified.get("modified_dietz"), rate=True)))
    account_table = table(("账户", "净收益", "Modified Dietz 收益率"), accounts, cls="account-table")
    account_table += '<p class="note">有合格正式结果时使用正式值，其余采用有据条件估算；缺证为未知。</p>'
    trade = report.get("trade_activity") or {}
    fills = []
    for item in trade.get("executions", []):
        reported = item.get("source_reported_quote_amount")
        quote = reported if reported is not None else item.get("gross_calculated_amount")
        pnl = item.get("realized_pnl") if item.get("direction") == "SELL" else item.get("buy_since_fill_pnl")
        pnl = pnl or {}
        fills.append((ACCOUNTS.get(item.get("source"), item.get("source")), item.get("direction"),
                      _instrument_name(report, item),
                      native_number(item.get("quantity")), native_number(item.get("price")), amount(quote),
                      (item.get("quote_currency") if reported is not None else item.get("currency")),
                      item.get("amount_basis"), amount(pnl.get("amount")), pnl.get("currency"), pnl.get("status")))
    if not fills:
        executed = '<div class="trade-empty"><strong>本期确认无成交</strong></div>' if trade.get("status") == "COMPLETE" else '<div class="trade-empty"><strong>成交明细缺证</strong><p>不代表零成交。</p></div>'
    else:
        executed = table(("账户", "方向", "标的", "数量", "价格", "成交金额", "币种", "金额依据", "逐笔损益", "损益币种", "资格"), fills)
    executed += table(("账户", "覆盖", "实际成交数"), [
        (ACCOUNTS.get(r.get("source"), r.get("source")), r.get("status"), r.get("actual_execution_count"))
        for r in trade.get("coverage", [])], cls="trade-coverage")
    funding = '<div class="flow-kpi"><span>组合净入金（' + e(label) + '）</span><strong>' + e(amount((portfolio if label == "正式收益" else conditional).get("net_external_flow"))) + '</strong></div>'
    funding += table(("账户", "正式净入金"), [(name, amount((source_rows.get(k, {}).get("performance") or {}).get("net_external_flow"))) for k, name in ACCOUNTS.items()])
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
    other = '<div class="periods">'
    for key, name in (("week_to_date", "本周至今"), ("month_to_date", "本月至今"),
                      ("quarter_to_date", "本季至今"), ("half_year_to_date", "本半年至今"),
                      ("year_to_date", "本年至今")):
        window = data.get(key) or {}
        performance = window.get("portfolio") or {}
        reference = (((window.get("decision_reference") or {}).get("decision_portfolio") or {})
                     .get("conditional_six_source") or {}).get("performance") or {}
        selected = performance if number(performance.get("net_investment_gain")) is not None else reference
        other += (f'<div class="kpi"><span>{name}</span><strong>{e(amount(selected.get("net_investment_gain")))}</strong>'
                  f'<span>{e(amount(selected.get("modified_dietz"), rate=True))}</span></div>')
    other += "</div>"
    quality = '<p>数据资格：' + e(data.get("source_quality")) + '</p>'
    quality += table(("账户", "覆盖"), [(name, source_rows.get(k, {}).get("coverage", "UNKNOWN")) for k, name in ACCOUNTS.items()])
    # Candidate narrative remains escaped and is not parsed as authoritative numbers.
    issues = report.get("issues") or []
    if assumptions:
        quality += "<p>条件估算依据：" + e("；".join(map(str, assumptions))) + "</p>"
    if issues:
        quality += "<p>来源限制：" + e("；".join(map(str, issues))) + "</p>"
    narrative = _sections(document["markdown"])
    if len(narrative) == len(INVESTMENT_SECTIONS):
        quality += narrative[-1]
    return [overview, account_table, _contributions(report, decision, gain), executed,
            funding, other, quality]


def render(kind, cutoff, document):
    template = document.get("template_version")
    if kind not in TEMPLATES or template not in (TEMPLATES[kind], CURRENT_TEMPLATES[kind]) or cutoff.weekday() == 6:
        raise ValueError("REPORT_HTML_TEMPLATE_INVALID")
    if template == CURRENT_TEMPLATES[kind]:
        from .daily_html_v2 import render_v2
        return render_v2(kind, cutoff, document)
    names, bodies = (WEALTH_SECTIONS, _wealth(document)) if kind == "wealth" else (INVESTMENT_SECTIONS, _investment(document))
    title = "财富总览日报" if kind == "wealth" else "投资收益日报"
    weekday = "一二三四五六日"[cutoff.weekday()]
    content = "".join(f'<section><h2><span>{i + 1:02}</span>{name}</h2>{body}</section>' for i, (name, body) in enumerate(zip(names, bodies)))
    style = CSS
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" '
            f'content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:"><title>{title}</title>'
            f'<style>{style}</style></head><body><main><header><h1>{title}</h1><div class="muted">{cutoff.year}年{cutoff.month}月{cutoff.day}日 星期{weekday}</div></header>'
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
        if document.get("template_version") in HTML_TEMPLATES:
            raise ValueError("CORRUPT_REPORT_HTML")
        return None
    prefix = "Wealth" if kind == "wealth" else "Return"
    try:
        raw = base64.b64decode(artifact["base64"], validate=True)
        if (kind not in TEMPLATES or document.get("template_version") not in (TEMPLATES[kind], CURRENT_TEMPLATES[kind])
                or cutoff.weekday() == 6 or artifact["template_version"] != document["template_version"]
                or artifact["filename"] != f"{prefix}_Daily_{cutoff.isoformat()}.html"
                or artifact["mime_type"] != "text/html"
                or artifact["size"] != len(raw) or len(raw) > MAX_HTML
                or sha256(raw).hexdigest() != artifact["sha256"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("CORRUPT_REPORT_HTML") from None
    return artifact
