"""Approved daily report presentation. Only structured, source-bound fields are consumed."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .account_summary import project
from .daily_html import (ACCOUNTS, CSS, INVESTMENT_SECTIONS, WEALTH_SECTIONS,
                         amount, e, hero, money, native_number, number, table, tone)

CATEGORY = {"EQUITY": "权益资产", "CASH": "现金", "FIXED_INCOME": "固定收益", "BTC": "比特币"}
NAME_ALIASES = {
    "ANTHROPIC PBC-CL A": "Anthropic", "ISHARES TRSY 1-3YR USD ACC B": "1–3年美债ETF",
    "ALPHABET INC-CL C": "谷歌", "ISHARES US TREAS 0-1YR USD A": "0–1年美债ETF",
    "LI AUTO INC - ADR": "理想汽车（美股）", "NVIDIA CORP": "英伟达",
    "INVESCO QQQ TRUST SERIES 1": "纳指100ETF", "INVESCO S&P 500 MOMENTUM ETF": "标普500动量ETF",
    "VANGUARD S&P 500 ETF": "标普500ETF", "伯克希尔B": "伯克希尔B股",
    "Meta Platforms": "Meta", "Meta Platforms, Inc.": "Meta", "BTC 现货": "比特币",
    "朝朝宝": "招商银行朝朝宝", "农行-网捷贷": "农业银行网捷贷", "北京银行-京e贷": "北京银行京e贷",
    "南京银行-信易贷": "南京银行信易贷", "建行-快贷": "建设银行快贷",
    "招行-e招贷": "招商银行e招贷（参考）", "支付宝-借呗": "支付宝借呗", "萧山农商-浙里贷": "萧山农商浙里贷",
    "北京基本养老保险个人账户": "北京个人账户", "杭州基本养老保险个人账户": "杭州个人账户",
    "建设银行企业年金": "建行企业年金",
    "建信普泽养老目标日期2050五年持有期混合型发起式基金中基金（FOF）": "建信普泽养老2050 FOF",
    "华夏养老目标日期2050五年持有期混合型发起式基金中基金（FOF）Y类": "华夏养老2050 FOF Y",
    "易方达养老目标日期2055五年持有期混合型基金中基金（FOF）": "易方达养老2055 FOF",
}
PILLARS = ("第一支柱：基本养老保险", "第二支柱：企业年金", "第三支柱：个人养老金及商业养老险")
PENSION_ORDER = ("易方达养老2055 FOF", "建信普泽养老2050 FOF", "华夏养老2050 FOF Y", "自由人生养老险")


def short(name):
    return NAME_ALIASES.get(name, name or "名称待确认")


def pct(value):
    n = number(value)
    if n is None:
        return "待核"
    return ("−" if n < 0 else "+" if n > 0 else "") + f"{abs(n)*100:.2f}%"


def md(value):
    try:
        d = date.fromisoformat(value)
        return f"{d.month}月{d.day}日"
    except (ValueError, TypeError):
        return "日期待核"


def chart_rows(presentation, title):
    return next((c["points"] for c in presentation.get("charts", []) if c.get("title") == title), [])


def fig(title, body):
    return f"<figure><figcaption>{e(title)}</figcaption>{body}</figure>"


def donut(rows, total, *, pension=False):
    vals = [(label, number(value)) for label, value in rows]
    total = number(total)
    colors = ("#2563eb", "#0d9488", "#d97706") if pension else ("#2563eb", "#d97706", "#0d9488", "#64748b", "#7c3aed", "#0891b2", "#be185d")
    if total is None or total <= 0 or any(v is None or v < 0 for _, v in vals) or sum(v for _, v in vals) != total:
        return '<p class="muted">结构合计或分量待核。</p>'
    arcs, legends = [], []
    offset = Decimal(0)
    for i, (label, value) in enumerate(vals):
        share = value * 100 / total
        color = colors[i % len(colors)]
        arcs.append(f'<circle cx="80" cy="80" r="60" fill="none" stroke="{color}" stroke-width="23" pathLength="100" stroke-dasharray="{share:.6f} {100-share:.6f}" stroke-dashoffset="{-offset:.6f}" transform="rotate(-90 80 80)"/>')
        legends.append(f'<div class="legend"><i style="background:{color}"></i><span>{e(label)}<small>{share:.2f}%</small></span><b>{e(money(value,minor=True))}</b></div>')
        offset += share
    center = f'<text x="80" y="76" text-anchor="middle" class="svgmuted" font-size="11">合计</text><text x="80" y="94" text-anchor="middle" class="svgtext" font-size="15" font-weight="700">{total/1000000:.2f}万</text>'
    return '<div class="donut"><svg viewBox="0 0 160 160" role="img" aria-label="结构占比">'+''.join(arcs)+center+'</svg><div>'+''.join(legends)+'</div></div>'


def bars(rows, *, signed=False, maximum=None):
    maximum = maximum or max((abs(number(v)) for _,v in rows if number(v) is not None), default=Decimal(0))
    out = []
    for label, value in rows:
        n = number(value)
        width = abs(n)*100/maximum if n is not None and maximum else 0
        if signed:
            width /= 2
            left = 50-width if n is not None and n < 0 else 50
            fill = f'<i class="{"neg" if n < 0 else "pos"}" style="left:{left:.6f}%;width:{width:.6f}%"></i>' if n is not None else ""
        else:
            fill = f'<i style="width:{width:.6f}%"></i>' if n is not None else ""
        out.append(f'<div class="barrow"><div><span class="instrument-name" title="{e(label)}">{e(label)}</span><b class="{tone(n) if signed else ""}">{e(money(n, signed=signed, minor=not signed))}</b></div><div class="{"diverge" if signed else "track"}">{fill}</div></div>')
    return "".join(out)


def axis(maximum):
    return '<div class="axis"><span>负贡献</span><span>0</span><span>正贡献</span></div>'


def trend(points):
    values=[number(p.get("value")) for p in points]
    known=[v for v in values if v is not None]
    if not known:
        return '<p>历史净资产待核。</p>'
    # Axis is anchored to whole ten-thousand CNY ticks; gaps break lines.
    step=Decimal(1000000)
    lo=min(Decimal(0),(min(known)/step).to_integral_value(rounding=ROUND_FLOOR)*step)
    hi=max(step,(max(known)/step).to_integral_value(rounding=ROUND_CEILING)*step)
    while (hi-lo)/step>6:step*=2
    x=lambda k: 66+270*k/max(1,len(points)-1)
    y=lambda n: 175-140*float((n-lo)/(hi-lo))
    parts=[]
    tick=lo
    while tick<=hi:
        yy=y(tick)
        parts.append(f'<line x1="56" y1="{yy:.1f}" x2="350" y2="{yy:.1f}" stroke="#e2e8f0"/><text x="52" y="{yy+3:.1f}" text-anchor="end" font-size="10" class="svgmuted">{tick/1000000:g}万</text>')
        tick+=step
    prev=None
    for i,(p,v) in enumerate(zip(points,values)):
        a=x(i)
        if i and p.get("break_before"):
            prev = None
            divider = (a + x(i-1)) / 2
            parts.append(f'<line x1="{divider:.1f}" x2="{divider:.1f}" y1="25" y2="175" stroke="#d97706" stroke-dasharray="3 3"/>')
        if v is None:
            prev=None
            if len(points) <= 13:
                label = "待核" if p.get("unverified") else "缺失"
                parts.append(f'<text x="{a:.1f}" y="100" text-anchor="middle" font-size="11" class="svgmuted">{label}</text>')
        else:
            b=y(v)
            if prev:parts.append(f'<line x1="{prev[0]:.1f}" y1="{prev[1]:.1f}" x2="{a:.1f}" y2="{b:.1f}" stroke="#2563eb" stroke-width="2"/>')
            parts.append(f'<circle cx="{a:.1f}" cy="{b:.1f}" r="3" fill="#2563eb"/>')
            prev=(a,b)
        if len(points)<=7 or i in (0,len(points)-1):
            try: dt=date.fromisoformat(p.get("date"));label=f"{dt.month}/{dt.day}"
            except (ValueError,TypeError):label="待核"
            parts.append(f'<text x="{a:.1f}" y="195" text-anchor="middle" font-size="11" class="svgmuted">{e(label)}</text>')
    return '<svg class="trend" viewBox="0 0 370 210" aria-label="核心净资产观察趋势">'+''.join(parts)+'</svg>'


def _recent_days(points, cutoff):
    """Select seven calendar slots, without carrying values across gaps or scope changes."""
    observed = {p.get("date"): p for p in points}
    rows = []
    for offset in range(6, -1, -1):
        day = (cutoff - timedelta(days=offset)).isoformat()
        row = dict(observed.get(day) or {"date": day, "value": None})
        if not rows:
            row.pop("break_before", None)
        elif day == "2027-01-01" and row.get("value") is not None:
            row["break_before"] = True
        rows.append(row)
    return rows


def _history(points, cutoff):
    week = _recent_days(points, cutoff)
    rows = []
    for point in week:
        day = point["date"]
        label = md(day)
        if point.get("break_before"):
            label += " · 年初基线调整" if day == "2027-01-01" else " · 口径调整"
        value = point.get("value")
        state = "金额待核" if point.get("unverified") else "归档缺失"
        rows.append((label, money(value, minor=True) if number(value) is not None else state))
    return fig("近七日核心净资产", trend(week)) + table(("日期", "核心净资产"), rows)


def _annual_base(metrics, cutoff):
    return cutoff == date(2027, 1, 1) and bool(metrics.get("annual_wealth_revision"))


def _daily_change(metrics, key, cutoff):
    """Only qualified source changes. Never infer a delta from adjacent balances."""
    if number(metrics.get("closing", {}).get(key)) is None:
        return "金额待核"
    if _annual_base(metrics, cutoff):
        return "年初基线"
    if not metrics.get("endpoint_comparable"):
        return "暂不可比"
    value = number((metrics.get("changes") or {}).get(key))
    if value is None:
        return "变化待核"
    if value == 0:
        return "与昨日持平"
    return "较昨日 " + money(value, minor=True, signed=True)


def _wealth_name(label):
    names = {
        "朝朝宝": "招商银行", "招商银行朝朝宝": "招商银行",
        "汇丰 One": "汇丰银行", "汇丰One": "汇丰银行",
        **ACCOUNTS, "BINANCE_SPOT": "Binance",
        "理想汽车": "理想汽车（美股）", "理想汽车－Ｗ": "理想汽车（港股）",
        "美团－Ｗ": "美团", "盈透账户现金（USD）": "IBKR", "盈透证券": "IBKR",
        "老虎证券账户": "老虎证券", "国金证券账户": "国金证券", "汇丰银行 One": "汇丰银行",
        "盈透证券账户": "IBKR", "招商银行（朝朝宝）": "招商银行",
        "招行-e招贷": "招商银行e招贷", "招商银行e招贷（参考）": "招商银行e招贷",
        "USDT（美元等值交易现金）": "USDT", "USDC（钱包合计）": "USDC",
    }
    clean = (label or "").removesuffix("（期后补登）").removesuffix("（登记钱包）")
    for city in ("北京", "杭州", "深圳"):
        if clean == city + "基本养老保险个人账户":
            return city + "个人账户"
    return names.get(clean, short(clean))


def _liquid_reference(p):
    from ..daily_wealth.daily_sources import REFERENCE_LABELS

    rows = p.get("reference_components") or []
    total = p.get("reference_amount_cny_minor")
    anchor = p.get("annual_revision") == 1 or (
        p.get("annual_revision") == 2 and p.get("investment_anchor_revision") == 1)
    if (not anchor or type(total) is not int or total <= 0
            or not isinstance(rows, list) or len(rows) != len(REFERENCE_LABELS)
            or not all(isinstance(r, dict) and type(r.get("amount_cny_minor")) is int for r in rows)
            or {r.get("source") for r in rows} != REFERENCE_LABELS.keys()
            or sum(r["amount_cny_minor"] for r in rows) != total):
        return ""
    return '<p>年初可投资资产参考：' + e(money(total, minor=True)) + '（估算）</p>'


def _daily_evaluation(metrics):
    from ..daily_wealth.daily_sources import FLOW_LABELS

    facts = metrics.get("attribution") or {}
    rows = []
    for key, label in FLOW_LABELS.items():
        row = (facts.get("observations") or {}).get(key)
        if row and number(row.get("amount")) is not None:
            rows.append((label, money(row["amount"], minor=True)))
    for key, label in (("in", "入账"), ("out", "扣款")):
        row = (facts.get("bank_notices") or {}).get(key)
        if row and number(row.get("amount")) is not None:
            rows.append((f"招商银行{label}（用途待核）", money(row["amount"], minor=True)))
    gain = facts.get("formal_gain")
    if number(gain) is not None:
        rows.append(("组合投资收益", money(gain, minor=True, signed=True)))
    elif number(facts.get("conditional_gain")) is not None and type(facts.get("covered")) is int:
        rows.append((f'账户净收益估算（覆盖 {facts["covered"]}/6 户）',
                     money(facts["conditional_gain"], minor=True, signed=True)))
    return table(("当日已知收支与收益", "金额"), rows) if rows else ""


def wealth(document, cutoff):
    """Render only the PO-approved daily fields. Keep diagnostics in source evidence."""
    m = document["metrics"]
    c = m.get("closing", {})
    delta = m.get("changes", {})
    p = m.get("html_presentation", {})
    fields = (("core_assets_cny_minor","核心总资产"),("liabilities_cny_minor","已登记总负债"),
            ("pension_benefit_cny_minor","独立养老权益"),("extended_net_worth_cny_minor","扩展净资产参考"))
    net = c.get("core_net_worth_cny_minor")

    def change(key):
        return _daily_change(m, key, cutoff)

    def balance(value):
        return money(value, minor=True) if number(value) is not None else "待核"

    def color(key):
        return tone(delta.get(key)) if m.get("endpoint_comparable") and not _annual_base(m, cutoff) else "neutral"

    overview = hero("核心净资产", balance(net), change("core_net_worth_cny_minor"),
                    detail_class=color("core_net_worth_cny_minor"))
    overview += '<div class="grid">' + ''.join(
        f'<div class="kpi"><span>{label}</span><strong>{e(balance(c.get(key)))}</strong>'
        f'<small class="{color(key)}">{e(change(key))}</small></div>'
        for key, label in fields) + '</div>'
    assets,debt=number(c.get(fields[0][0])),number(c.get(fields[1][0]))
    ratio=debt/assets*100 if debt is not None and assets is not None and assets>0 else None
    if ratio is not None:
        overview+=f'<div class="ratio"><b>核心资产负债率</b><b>{ratio:.2f}%</b></div><div class="ratio-track"><i style="width:{max(0,min(100,ratio)):.4f}%"></i></div><div class="ratio muted"><span>负债 {ratio:.2f}%</span><span>净资产 {100-ratio:.2f}%</span></div>'

    cats=(("investment_assets_cny_minor","投资资产"),("cash_deposits_cny_minor","银行现金及存款"),("housing_assets_cny_minor","住房公积金"))
    arows=[(label,c.get(key)) for key,label in cats]
    asset=fig("核心资产结构",donut(arows,c.get(fields[0][0])))
    asset += table(("资产类别", "当日金额", "每日变化"), [
        (label, balance(c.get(key)), change(key)) for key, label in (*cats, fields[0])])
    manual = p.get("manual_assets", [])
    if manual:
        asset += '<h3>银行及住房明细</h3>' + table(("账户", "金额"), [
            (_wealth_name(r.get("label")), balance(r.get("value"))) for r in manual])
    if "ordinary_investable_cny_minor" in c:
        ordinary = c["ordinary_investable_cny_minor"]
        asset += f'<p>普通可投资资产：{e(balance(ordinary))}</p>'
    asset += _liquid_reference(p)
    holdings=sorted((r for r in chart_rows(p,"主要投资持仓参考") if number(r.get("value")) is not None),key=lambda r:-number(r["value"]))[:10]
    if holdings:
        asset += fig("主要投资持仓参考", bars([(_wealth_name(r["label"]), r["value"]) for r in holdings]))
    loans=sorted([(_wealth_name(r.get("label")),r.get("value")) for r in chart_rows(p,"负债结构")],key=lambda r:(number(r[1]) is None,-(number(r[1]) or 0)))
    liability = hero("已登记负债", balance(debt), change(fields[1][0]), secondary=True)
    heading = "负债项目" if "liability_groups" in p else "贷款"
    liability+=fig("已登记负债结构",donut(loans,debt))+table((heading,"本金或参考余额"),[(k,balance(v)) for k,v in [*loans,("合计",debt)]])
    groups = p.get("liability_groups")
    if groups is not None:
        breakdown = [e(f"{label} {count} 笔") for label, count, _ in groups if label != "登记合计"]
        if breakdown:
            liability += '<p>' + '；'.join(breakdown) + '</p>'
        if not any(label == "登记合计" for label, _, _ in groups):
            liability += '<aside>负债明细与合计待核。</aside>'
        has_card = any(label == "信用卡" for label, _, _ in groups)
    else:
        has_card = any("信用卡" in label for label, _ in loans)
    if not has_card:
        liability += '<aside>信用卡欠款尚未登记。</aside>'
    pension=p.get("pension",[]); pension_total=p.get("pension_registered")
    def pillar_label(row):
        label=str(row.get("label") or "")
        return next((name for i,name in enumerate(PILLARS,1) if str(i) in label or name.split("：")[0] in label), label or "支柱待核")
    pension_change = change(fields[2][0]) if pension_total == c.get(fields[2][0]) else "变化待核"
    pension_html = hero("独立养老权益", balance(pension_total), pension_change, secondary=True)
    pension_html+=fig("养老三支柱结构",donut([(pillar_label(row).split("：")[0],row.get("value")) for i,row in enumerate(pension)],pension_total,pension=True))
    pr=[]
    for i,pillar in enumerate(pension):
        label=pillar_label(pillar)
        pr.append(f'<tr class="pillar p{i+1}"><td>{e(label)}</td><td>{e(money(pillar.get("value"),minor=True))}</td></tr>')
        items=[]
        for r in pillar.get("items",[]):
            name = _wealth_name(r.get("label"))
            items.append((name,r.get("value")))
        if label==PILLARS[2]:items.sort(key=lambda x:PENSION_ORDER.index(x[0]) if x[0] in PENSION_ORDER else len(PENSION_ORDER))
        pr.extend(f'<tr class="child"><td>{e(label)}</td><td>{e(balance(value))}</td></tr>' for label,value in items)
    pr.append(f'<tr class="total"><td>三支柱合计</td><td>{e(balance(pension_total))}</td></tr>')
    pension_html += ('<div class="tablewrap"><table class="pension-table"><thead><tr><th>支柱及项目</th>'
                     '<th>登记金额</th></tr></thead><tbody>' + ''.join(pr) + '</tbody></table></div>')
    if any(item.get("semantics") == "cumulative_paid_premium" for row in pension for item in row.get("items", [])):
        pension_html += '<p>商业养老险按累计实缴保费列示。</p>'
    points=chart_rows(p,"核心净资产观察趋势") or chart_rows(p,"净资产趋势")
    history = _history(points, cutoff)
    extended=c.get(fields[3][0]); threshold=40000000
    def milestone(value,condition,label):
        val=number(value);state="✓ " if val is not None and condition(val) else "待核：" if val is None else "当前状态："
        return f'<div class="milestone"><b>{e(state+label)}</b><span>{e(balance(value))}</span></div>'
    milestones=milestone(net,lambda n:n>0,"核心净资产为正" if number(net) is not None and number(net)>0 else "核心净资产")
    milestones+=milestone(extended,lambda n:n>threshold,"扩展净资产参考高于40万元" if number(extended) is not None and number(extended)>threshold else "扩展净资产参考")
    evaluation = _daily_evaluation(m)
    if m.get("endpoint_comparable") and not _annual_base(m, cutoff):
        evaluation += table(("净资产变化构成", "每日变化"), [
            (label, change(key)) for key, label in (*cats, fields[1], ("core_net_worth_cny_minor", "核心净资产"))])
    elif not _annual_base(m, cutoff):
        evaluation += "<p>与昨日暂不可比。</p>"
    if m.get("quality") != "COMPLETE" or not evaluation:
        evaluation += '<p>仅列已知项目，部分数据待核。</p>'
    return [overview, asset, liability, pension_html, history, milestones, evaluation]


def investment(document, cutoff):
    from .report_workflow import investment_windows
    _, starts = investment_windows(cutoff, html=True)
    data = document["metrics"]
    summaries = {key: project(data.get(key) or {}, {"start": start.isoformat(), "end": cutoff.isoformat()})
                 for key, start in starts.items()}
    summary = summaries["report"]
    r=data.get("report",{});d=r.get("decision_reference",{});dp=d.get("decision_portfolio",{})
    est=dp.get("conditional_six_source") or {}; formal=r.get("portfolio") or {}; use_formal=number(formal.get("net_investment_gain")) is not None
    p=formal if use_formal else est.get("performance",{});gain=number(p.get("net_investment_gain"))
    basis="正式" if use_formal else "条件估算" if gain is not None else "待核"
    overview='<div class="return-hero">'+hero("组合净收益（"+basis+"）",money(gain,signed=True),value_class=tone(gain))+hero("Modified Dietz 收益率",pct(p.get("modified_dietz")),secondary=True,value_class=tone(p.get("modified_dietz")))+'</div>'
    refs=d.get("reference_asset_totals",{})
    ac={x["source"]:x for x in d.get("accounts",[])}; src={x["source"]:x for x in r.get("sources",[])}
    endpoint_sources={side:{key for key,row in ac.items() if number((row.get(side) or {}).get("value")) is not None} for side in ("opening","closing")}
    comparable=endpoint_sources["opening"] & endpoint_sources["closing"]
    qualified=gain is not None and all(number(p.get(key)) is not None for key in ("opening_value","closing_value","net_external_flow"))
    if qualified:
        endpoints=(("期初组合估值",p.get("opening_value"),False),("期末组合估值",p.get("closing_value"),False))
        overview+='<div class="summary-grid">'+''.join(f'<div class="kpi"><span>{e(name)}</span><strong>{e(money(value,signed=sign))}</strong></div>' for name,value,sign in (*endpoints,("净入金（估算）" if not use_formal else "净入金",p.get("net_external_flow"),True)))+'</div>'
        overview+='<p class="note">组合净收益 = 期末组合估值 − 期初组合估值 − 净入金。<br>Modified Dietz 收益率 = 组合净收益 ÷（期初组合估值 + 按时间加权的净入金）。</p>'
    else:
        overview = hero(summary.label(), money(summary.subtotal, signed=True) if summary.amounts else "待核",
                        value_class=tone(summary.subtotal))
        overview+='<p class="note">六账户组合：净收益、净入金、Modified Dietz 收益率均待核。</p>' if all(number(p.get(k)) is None for k in ("net_investment_gain","net_external_flow","modified_dietz")) else '<p class="note">'+e("组合净收益 "+money(gain,signed=True)+"；净入金 "+money(p.get("net_external_flow"),signed=True)+"；Modified Dietz "+pct(p.get("modified_dietz"))+"。")+'</p>'
        overview += '<p class="note">'+e(summary.note())+'按账户估算金额相加，不代表组合净收益。</p>'
        if comparable:
            totals=[sum((number(ac[key][side]["value"]) for key in comparable),Decimal(0)) for side in ("opening","closing")]
            overview+='<div class="summary-grid">'+''.join(f'<div class="kpi"><span>{e(label)}同范围参考资产</span><strong>{e(money(value))}</strong></div>' for label,value in zip(("期初","期末"),totals))+'<div class="kpi"><span>期末全部已覆盖参考资产（'+str(len(endpoint_sources["closing"]))+'/'+str(len(ACCOUNTS))+'）</span><strong>'+e(money(refs.get("closing")))+'</strong></div></div>'
            overview+='<p class="note">'+e(f"共同估值范围 {len(comparable)}/{len(ACCOUNTS)}；仅资产观察，差额不等于收益。")+'</p>'
        else:
            overview+='<p class="note">缺少共同估值范围，不能比较两端资产。</p>'
        missing=[]
        for side,label in (("opening","期初"),("closing","期末")):
            names=[ACCOUNTS[key] for key in ACCOUNTS if key not in endpoint_sources[side]]
            if names:missing.append(label+"缺"+"、".join(names))
        if missing:overview+='<p class="note">'+e("；".join(missing)+"。")+'</p>'

    rows = []
    by_source = {line.source: line for line in summary.lines}
    for key, name in ACCOUNTS.items():
        line = by_source.get(key)
        if line:
            rows.append((name + ("（零收益近似）" if line.cash_approximation else ""),
                         money(line.gain, signed=True), pct(line.rate)))
        else:
            formal = src.get(key, {}).get("performance") or {}
            rows.append((name, money(formal.get("net_investment_gain"), signed=True),
                         pct(formal.get("modified_dietz"))))
    a=d.get("aligned_attribution") or {}
    cash_basis = any(line.cash_approximation for line in summary.lines)
    rate_title = "账户收益率" if cash_basis else "Modified Dietz 收益率"
    account=table(("账户","净收益",rate_title),rows,cls="account-table")
    if account.startswith('<div class="tablewrap">'):account=account[len('<div class="tablewrap">'):-len("</div>")]
    if cash_basis:
        account+='<p class="note">招商银行跨余额校准，日常现金管理利息按零估算，实际本金流及 Modified Dietz 待核。其他账户按原口径展示。</p>'
    if qualified:
        account+='<p class="note">账户净收益与 Modified Dietz 收益率'+("均为条件估算。" if all((ac.get(k,{}).get("conditional_estimate") or {}).get("performance",{}).get("net_investment_gain",{}).get("status")=="ESTIMATED" for k in ACCOUNTS) else "按各账户已核资格展示。")+'六账户净收益合计 '+e(money(a.get("account_gain_sum"),signed=True))+'，组合层配对内部调拨后的人民币折算口径差为 '+e(money(a.get("account_to_portfolio_translation_difference"),signed=True))+'。</p>'
    else:
        account+='<p class="note">小计按同窗条件金额相加。缺证保留待核。账户收益率不相加、不平均。</p>'

    if not a:
        attribution='<p class="note">缺少对齐端点归因证据，暂不能展示贡献及对账，不使用其他归因口径替代。</p>'
    else:
        pairs=(("已覆盖归因",a.get("covered_contribution")),("账户至组合折算差",a.get("account_to_portfolio_translation_difference")),("折算差单列后仍未归因",a.get("portfolio_unallocated_after_translation")),("组合净收益（"+basis+"）",gain))
        attribution='<div class="reconcile">'+''.join(f'<span class="{("total" if i==3 else "")}">{e(label)}</span><b style="text-align:right" class="{tone(value)} {("total" if i==3 else "")}">{e(money(value,signed=True))}</b>' for i,(label,value) in enumerate(pairs))+'</div>'
        if qualified:
            attribution+='<p class="note">归因质量 '+e({"PARTIAL":"部分覆盖","ESTIMATED":"条件估算","KNOWN":"已核","UNKNOWN":"待核"}.get(a.get("quality"),"待核"))+'。组合净收益相对已覆盖归因的差额为 '+e(money(a.get("portfolio_unexplained_difference"),signed=True))+'。上表单列已知折算差，保留其余未归因金额。标的项按账户列示后端对齐端点的已覆盖贡献，资产类别另含现金等分量。</p>'
        else:
            attribution+='<p class="note">部分归因：仅展示已覆盖贡献。组合净收益待核，暂不能完成组合归因对账。</p>'

        cats=sorted([(CATEGORY.get(k,"其他资产"),v) for k,v in a.get("categories",{}).items() if number(v) is not None],key=lambda x:-abs(number(x[1])))
        maxcat=max((abs(number(v)) for _,v in cats),default=Decimal(0));attribution+=fig("资产类别贡献",bars(cats,signed=True,maximum=maxcat)+axis(maxcat))
        instruments=[]
        for key,row in ac.items():
            for item in (row.get("aligned_attribution") or {}).get("instruments",[]):
                value=number(item.get("covered_contribution"))
                if value is None:continue
                ref=item.get("instrument_ref");name=(r.get("html_names",{}).get(key,{ }).get(ref,{}) or {}).get("name") or item.get("instrument_name")
                name=short(name)
                if name=="理想汽车":name+="（港股）" if str(ref).endswith(":HK") else "（美股）" if str(ref).endswith(":US") else ""
                instruments.append((name+" · "+ACCOUNTS.get(key,"账户待核"),value))
        pos=sorted([i for i in instruments if i[1]>0],key=lambda i:(-i[1],i[0]));neg=sorted([i for i in instruments if i[1]<0],key=lambda i:(i[1],i[0]))
        groups=(neg,pos) if gain is not None and gain<0 else (pos,neg)
        top=[i for g in groups for i in g[:3]]; full=[i for g in groups for i in g]+[i for i in instruments if i[1]==0]
        maximum=max((abs(v) for _,v in full),default=Decimal(0))
        plot=bars(top,signed=True,maximum=maximum)
        if len(full)>len(top):
            plot='<input type="checkbox" class="instrument-toggle" id="instrument-toggle" aria-label="展开或收起标的贡献"><div class="instrument-initial">'+plot+'</div><div class="instrument-extra">'+bars(full,signed=True,maximum=maximum)+'</div>'+axis(maximum)+'<label class="instrument-arrow" for="instrument-toggle"><span></span></label>'
        else:plot+=axis(maximum)
        attribution+=fig("标的贡献",plot)
        residual=[ACCOUNTS.get(k,"账户待核")+" "+money(v,signed=True) for k,v in a.get("account_unallocated",{}).items() if number(v) is not None and abs(number(v))>=Decimal("0.005")]
        attribution+='<p class="note">账户未归因余额 '+e("，".join(residual) if residual else "无已核非零残差")+'。</p>'
    trade=r.get("trade_activity",{}); fills=trade.get("executions",[])
    if fills:
        rows=[]
        for x in fills:
            reported=x.get("source_reported_quote_amount");value=reported if reported is not None else x.get("gross_calculated_amount")
            pnl=(x.get("realized_pnl") if x.get("direction")=="SELL" else x.get("buy_since_fill_pnl")) or {}
            nm=(r.get("html_names",{}).get(x.get("source"),{}).get(x.get("instrument_ref"),{}) or {}).get("name") or x.get("instrument_name")
            pnl_status = pnl.get("status")
            pnl_text = "损益待核"
            if number(pnl.get("amount")) is not None and pnl_status in {"FACT", "KNOWN", "ESTIMATED"}:
                pnl_text = amount(pnl.get("amount")) + " " + str(pnl.get("currency") or "币种待核")
                pnl_text += "（估算）" if pnl_status == "ESTIMATED" else "（已核）"
            rows.append((ACCOUNTS.get(x.get("source"),"待核"),"卖出" if x.get("direction")=="SELL" else "买入",short(nm),native_number(x.get("quantity")),native_number(x.get("price"))+" "+str(x.get("currency") or ""),amount(value)+" "+str((x.get("quote_currency") if reported is not None else x.get("currency")) or "币种待核"),pnl_text))
        executed=table(("账户","方向","标的","数量","成交价","成交金额","损益"),rows,cls="execution-table")
    else:executed='<div class="trade-empty"><strong>'+("已确认当日无成交" if trade.get("status")=="COMPLETE" else "尚未查到已确认成交")+'</strong><p>'+("成交覆盖完整。" if trade.get("status")=="COMPLETE" else "成交覆盖不完整，暂不能确认当日无交易。")+'</p></div>'
    labels={"COMPLETE":"完整","PARTIAL":"部分覆盖","UNKNOWN":"待核实","NOT_APPLICABLE":"不适用"}
    executed+=table(("账户","已确认成交","数据覆盖"),[(ACCOUNTS.get(x.get("source"),"待核"),str(x.get("known_execution_count"))+" 笔" if x.get("known_execution_count") is not None else "待核",labels.get(x.get("status"),"待核")) for x in trade.get("coverage",[]) if x.get("source") in tuple(ACCOUNTS)[:4]],cls="trade-coverage")
    executed+='<p class="note">招商银行、汇丰银行不适用证券及现货成交统计。</p><p class="note">有成交时逐笔展示账户、买卖方向、标的、数量、成交价、成交金额及损益。卖出列已实现损益，买入列成交后至截止的未实现损益（有据时）；逐笔损益不重复计入组合收益。</p>'
    funding='<div class="flow-kpi"><span>组合净入金（'+("正式" if use_formal else "估算")+'）</span><strong class="'+tone(p.get("net_external_flow"))+'">'+e(money(p.get("net_external_flow"),signed=True))+'</strong></div><ul class="events">'
    displayed_legs=set()
    for x in est.get("matched_internal_transfers",[]):
        names=x.get("sources",[]); vals=x.get("native_amounts",[])
        if len(names)!=2 or not vals or number(vals[0]) is None:continue
        displayed_legs.update((source,ref) for source,ref in zip(names,x.get("legs",[])) if ref)
        currency=x.get("currency") or "原币"
        funding+=f'<li><b>{e(ACCOUNTS.get(names[0],"待核"))} → {e(ACCOUNTS.get(names[1],"待核"))}</b><small>{e(("HK$ " if currency=="HKD" else currency+" ")+amount(abs(number(vals[0]))))} · 条件匹配内部调拨</small></li>'
    external={(x.get("source"),x.get("event_ref")) for x in est.get("external_flow_evidence",[])}
    for source,activity in d.get("observed_activity",{}).items():
        for x in activity.get("entries",[]):
            identity=(source,x.get("event_ref"))
            if identity in displayed_legs:
                continue
            if identity in external or x.get("transfer_scope")=="UNKNOWN":
                if identity[1]:
                    displayed_legs.add(identity)
                qualification="条件估算视作外部入金" if (source,x.get("event_ref")) in external else "资金归属待核，未认定为组合本金或投资收益"
                if x.get("applied_to_closing"):
                    qualification+="；已反映于账户期末观察"
                funding+=f'<li><b>{e("招商银行（朝朝宝）" if source=="CMB_CHAOCHAOBAO" else ACCOUNTS.get(source,"待核"))}动账</b><small>{e(money(x.get("cny_amount"),signed=True))} · {e(qualification)}</small></li>'
    funding+='</ul><p class="note">匹配内部调拨排除于组合本金流；外部入金按后端资格及时间权重计算。</p>'
    other='<div class="periods">'; week=None; missing_rows=[]
    for key,name in (("week_to_date","本周"),("month_to_date","本月"),("quarter_to_date","本季度"),("half_year_to_date","下半年" if cutoff.month>=7 else "上半年"),("year_to_date","本年")):
        window=data.get(key) or {}; f=window.get("portfolio") or {}; ref=(((window.get("decision_reference") or {}).get("decision_portfolio") or {}).get("conditional_six_source") or {}).get("performance") or {}; selected=f if number(f.get("net_investment_gain")) is not None else ref
        period=window.get("requested_period") or {}; start=period.get("start")
        try: sd=date.fromisoformat(start); end=cutoff-timedelta(days=1); label=f"{sd.month}/{sd.day}–{end.month}/{end.day}"
        except (ValueError,TypeError):label="日期待核"
        if key=="week_to_date":week=selected
        figures = summaries[key]
        value=number(selected.get("net_investment_gain"))
        if value is not None:
            card= f'<strong class="{tone(value)}">{e(money(value,signed=True))}</strong><span class="sub">Modified Dietz {e(pct(selected.get("modified_dietz")))}</span>'
        elif figures.subtotal is not None:
            card = (f'<strong class="{tone(figures.subtotal)}">{e(money(figures.subtotal,signed=True))}</strong>'
                    f'<span class="sub">{e(figures.label())}</span><span class="sub">{e(figures.note())}</span>'
                    '<span class="sub">组合净收益和收益率待核</span>')
        else:
            card='<strong class="neutral">待核</strong><span class="sub">组合收益及收益率缺证</span>'
        other+=f'<div class="kpi"><span>{name} {e(label)}</span>{card}</div>'
        if value is None:
            groups = {}
            included = {line.source for line in figures.lines if line.gain is not None}
            for row in (window.get("decision_reference") or {}).get("accounts", []):
                if row["source"] in included:
                    continue
                reason = str(row.get("reason") or "")
                label_reason = ("券商日结未覆盖" if "日结仅至" in reason else
                                "估值或本金缺证" if "券商日结" in reason or "估值" in reason else
                                "库存或钱包本金缺证" if "库存" in reason else "条件金额待核")
                groups.setdefault(label_reason, []).append(ACCOUNTS[row["source"]])
            missing="；".join("、".join(names)+"（"+reason+"）" for reason,names in groups.items())
            if missing:missing_rows.append((name,missing))
    other+='</div>'
    if missing_rows:
        other+='<details><summary>查看各周期缺证账户</summary>'+''.join(f'<p class="note"><strong>{e(name)}</strong>：{e(missing)}</p>' for name,missing in missing_rows)+'</details>'
    other+='<p class="note">按各期间独立汇总账户条件值。缺证不补零，银行近似收益不计作独立收益证据。</p>' if missing_rows else '<p class="note">周期数值依后端资格展示。</p>'
    if qualified:
        findings=[f"当日组合净收益 {money(gain,signed=True)}，Modified Dietz 收益率 {pct(p.get('modified_dietz'))}，{basis}。"]
    else:
        findings=["六账户当日组合收益及 Modified Dietz 待核。"]
    if a.get("categories"):
        eligible=[(k,number(v)) for k,v in a["categories"].items() if number(v) is not None]
        if eligible:
            k,v=max(eligible,key=lambda x:abs(x[1]));findings.append(f"{CATEGORY.get(k,'其他资产')}贡献 {money(v,signed=True)}，是已覆盖归因的主要{'拖累' if v<0 else '贡献'}。")
    if week and number(week.get("net_investment_gain")) is not None:findings.append(f"本周净收益 {money(week.get('net_investment_gain'),signed=True)}，Modified Dietz 收益率 {pct(week.get('modified_dietz'))}。")
    quality_label={"KNOWN":"已核","ESTIMATED":"条件估算","PARTIAL":"部分覆盖","UNKNOWN":"待核"}.get(data.get("source_quality"),"待核")
    if qualified:
        quality_note="银行本金及跨账户匹配保留来源资格。"
        if not use_formal:quality_note+="正式组合收益与收益率尚未核实。"
    else:
        quality_note="历史日界估值、资金本金及应计证据尚未完整，不将观察资产变化视为收益。"
        missing_names=[ACCOUNTS.get(key,key) for key,row in ac.items()
                       if row.get("reason") and not (key in by_source and by_source[key].cash_approximation)]
        if cash_basis:
            quality_note+="招商银行本金流待核，校准差额不列为收益、消费或外部入金。"
        if missing_names:quality_note+="当日期间收益缺证："+ "、".join(missing_names)+"。"
    spot = ac.get("BINANCE_SPOT", {})
    if (spot.get("flexible_reference") or {}).get("quantity_bridge") == "RECONCILED_CONDITIONAL_SCOPE":
        flexible = spot["flexible_reference"]
        quality_note += (" 币安按现货与同户已核活期底层余额估算，申赎抵销，奖励已含在余额中。"
                         "份额与价格取样时间有差异，假设无遗漏净本金。")
        if flexible.get("registered_wallets_consumed"):
            quality_note += "合约按两端净权益计一次，同户内划抵销。"
            ledger = flexible.get("um_ledger")
            if ledger:
                settled = ledger["settled"]
                labels = (("已实现损益", settled["REALIZED_PNL"]), ("手续费", settled["COMMISSION"]),
                          ("资金费", settled["FUNDING_FEE"]), ("浮盈变化", ledger["floating_change"]))
                quality_note += "合约收益拆分（USDT，已含在账户内）" + "、".join(
                    f"{title} {Decimal(value):+.8f}" for title, value in labels) + "。"
                if ledger["position_coverage"] != "PAIR_RECONCILED":
                    quality_note += "历史持仓只有账户级证据，逐仓数量未全核。"
        else:
            quality_note += "独立合约账户未纳入。"
        quality_note += " USDT 采用美元平价参考，其他底层资产使用独立交易对报价。"
        if spot.get("scope_limitation") == "SPOT_AND_BOUND_FLEXIBLE_ONLY":
            quality_note += " 仅两端共同范围，非完整钱包收益。"
        if flexible.get("wallet_coverage") == "ALLOWED_ROUTES_COMPLETE_WINDOW_ONLY":
            quality_note += " 已核可查钱包路径，无法排除其他路径的对冲划转。"
        else:
            quality_note += " 末段钱包路径覆盖有限。"
        if flexible.get("other_product_legs"):
            quality_note += " 其他产品申购实扣及权益待证，假设无遗漏净本金。"
        if any(row.get("spot_dividend_legs") for row in flexible.get("activity", {}).values()):
            quality_note += " 活动已到账奖励计一次，自动申购不再计收益。"
        if flexible.get("unclocked_realtime_upper_native"):
            quality_note += " 未核归属时点的后续累计奖励未倒填。"
    broker_basis = (ac.get("IBKR", {}).get("conditional_estimate") or {}).get("assumptions") or []
    if "PRIOR_FLEX_INVENTORY_AND_CASH_ANCHOR" in broker_basis:
        quality_note += (" IBKR 取北京日界附近两次独立净值观察，以休市前纽约日结勾稽现金和持仓。"
                         "行情时钟待核，假设无未记本金。")
    proxy = "NEW_YORK_DAILY_NAV_PROXY"
    ibkr_estimate = ac.get("IBKR", {}).get("conditional_estimate") or {}
    ibkr_formal = (src.get("IBKR") or {}).get("performance") or {}
    ibkr_row_uses_proxy = (
        number(ibkr_formal.get("net_investment_gain")) is None
        and number((ibkr_estimate.get("performance") or {}).get("net_investment_gain")) is not None
        and proxy in (ibkr_estimate.get("assumptions") or ())
    )
    portfolio_uses_proxy = qualified and not use_formal and any(
        row.get("source") == "IBKR" and proxy in (row.get("assumptions") or ())
        for row in (est.get("account_inputs") or ())
    )
    if ibkr_row_uses_proxy or portfolio_uses_proxy:
        quality_note = "IBKR 采用纽约日结参考估值（非北京时间 00:00 的正式估值）。" + quality_note
    quality='<ul class="findings">'+''.join(f'<li>{e(x)}</li>' for x in findings)+'</ul><div class="quality"><b>数据质量 · '+e(quality_label)+'</b><br>'+e(quality_note)+'</div>'

    return [overview,account,attribution,executed,funding,other,quality]


def render_v2(kind, cutoff, document):
    if kind == "wealth":
        names, bodies = WEALTH_SECTIONS[:-1], wealth(document, cutoff)
    else:
        names, bodies = INVESTMENT_SECTIONS, investment(document, cutoff)
    title="财富总览日报" if kind=="wealth" else "投资收益日报"
    style = CSS
    if kind == "wealth":
        style += """
.kpi small{font-size:12px}.trend{display:block;width:100%}
.kpi strong,.hero strong{white-space:normal;overflow-wrap:anywhere}
.trend{max-width:530px;margin:auto}
@media(max-width:420px){
  .grid{gap:6px}.kpi{padding:8px}.kpi small{font-size:11px}
  table{table-layout:fixed}th,td{white-space:normal;overflow-wrap:anywhere;padding:7px 3px}
  th:first-child:not(:nth-last-child(2)),td:first-child:not(:nth-last-child(2)){width:24%}
  .legend span{overflow-wrap:anywhere}.tablewrap table{width:100%}
}
"""
    sections="".join(f'<section><h2><span>{i+1:02}</span>{name}</h2>{body}</section>' for i,(name,body) in enumerate(zip(names,bodies)))
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:"><title>{title}</title><style>{style}</style></head><body><main><header><h1>{title}</h1><div class="muted">{cutoff.year}年{cutoff.month}月{cutoff.day}日 星期{"一二三四五六日"[cutoff.weekday()]}</div></header>{sections}</main></body></html>').encode()
