"""Build one private seven-section report. No broker calls, LLM, or archive writes."""
from collections import Counter, defaultdict
from decimal import Decimal as D, localcontext
from functools import lru_cache
from hashlib import sha256
import logging
import re

from .period_inputs import _account_aliases
from .weekly_assets import marks
from .period_performance import _metric
from .period_performance_contracts import Period
from .tiger_hsbc import ISSUE
from .ibkr_hsbc import ISSUE as IBKR_CONDITIONAL_ISSUE
from .weekly_returns import (
    DAY, INVALID, NAMES, bound_books, contributions, endpoint, fx,
    period_data, periods, returns,
)

LOG = logging.getLogger(__name__)
LABELS = ("本周", "本月以来", "最近30天", "本年以来", "最近365天", "上周", "最近四周")
HEADINGS = ("投资绩效总览", "本周组合整体收益", "本周账户收益分析", "本周资产类别及标的收益贡献",
            "本周收益与投资策略的关系", "其他周期收益简评", "关键绩效发现及数据说明")
CLASSES = dict(EQUITY="股票及权益基金", FIXED_INCOME="固收", GOLD="黄金", BTC="BTC", CASH="现金", OTHER="其他", UNCLASSIFIED="未分类")
DASH = "—"


def money(x):
    return f"{D(_metric(x).display):,.2f}" if x is not None else DASH


def pct(x):
    return _metric(x, rate=True).display if x is not None else DASH


def metric_row(net):
    if not net:
        return [DASH]*5
    return [money(v.value) for v in (net.opening_value, net.closing_value,
                                     net.net_external_flow, net.net_investment_gain)] + [net.modified_dietz.display or DASH]


def join(cells):
    return "| " + " | ".join(map(str, cells)) + " |"


def scope(rows):
    return "、".join(NAMES[r.source] for r in rows)


def priced(session, pid, folder, period, data, owners, rows, r0, r1):
    return priced_sources(session, pid, folder, period, data, owners, (row.source for row in rows), r0, r1)


def priced_sources(session, pid, folder, period, data, owners, sources, r0, r1):
    from .estimate_archive import read_tiger_sales
    output, refs, missing = [], [], []
    for src in sources:
        native, book = owners[src]
        try:
            a, first = endpoint(session, pid, folder, src, (native, book), period.start)
            b, last = endpoint(session, pid, folder, src, (native, book), period.end)
            trades = [e for e in data.events if e.account_ref == book.account_ref]
            sales = ()
            if src == "TIGER":
                sales = read_tiger_sales(folder, pid, book.account_ref, _account_aliases(session, pid),
                                         period.start, period.end, require_full_page=True)
            part = contributions(a, b, trades, sales, r0, r1)
            if len(part) < len(a.keys() | b.keys()):
                missing.append(NAMES[src]+"部分持仓缺价款或数量桥")
            output.extend(part)
            refs.extend([first, last, *[x["source_sha256"] for x in sales]])
        except INVALID:
            missing.append(NAMES[src]+"缺两端证券凭证")
    return output, refs, missing


def amounts(parts):
    values = defaultdict(D)
    for key, _, _, _, gain, _, _ in parts:
        values[key] += gain
    return sorted(values.items(), key=lambda x: (-x[1], x[0]))


def asset_sum(marks_by_source):
    return sum((mark.amount for mark in marks_by_source.values()), D(0)) if marks_by_source else None


def asset_label(marks_by_source):
    if len(marks_by_source) == len(NAMES) and all(mark.complete for mark in marks_by_source.values()):
        return "六户资产估值"
    known = "、".join(name + ("部分" if not marks_by_source[source].complete else "")
                     for source, name in NAMES.items() if source in marks_by_source)
    return f"有估值小计（{known}）" if known else "无有据估值"


def allocation(opening_marks, closing_marks):
    def split(marks_by_source):
        assets = asset_sum(marks_by_source)
        buckets = defaultdict(D)
        for mark in marks_by_source.values():
            for kind, value in mark.categories.items():
                buckets[kind if kind in CLASSES else "OTHER"] += value
        if assets is not None:
            buckets["UNSPLIT"] = assets - sum(buckets.values())
        return assets, buckets

    a, x = split(opening_marks)
    b, y = split(closing_marks)
    lines = ["**资产配置**（含估算）", "",
             f"期初分母为{asset_label(opening_marks)}，期末分母为{asset_label(closing_marks)}。"
             "分类金额使用各边界有据持仓，不受收益资格或标的归因限制。",
             "", "| 类别 | 期初资产 | 期初占比 | 期末资产 | 期末占比 |",
             "|---|---:|---:|---:|---:|"]
    for kind, label in (*CLASSES.items(), ("UNSPLIT", "未拆分净值")):
        cells = []
        for denominator, buckets in ((a, x), (b, y)):
            amount = buckets.get(kind)
            cells.extend((money(amount), pct(amount/denominator if denominator and amount is not None else None)))
        lines.append(join([label, *cells]))
    lines += ["", "未拆分净值含缺分类的券商余额、应计款及估值口径差；银行登记计入现金配置。"
              "两端分类覆盖不同，配置差异不能直接归因于交易。", ""]
    return lines


def attribution(parts, total):
    lines = ["**有据标的价格贡献**", "",
             "按期末参考汇率折算期末市值减期初市值，加卖出收入、减买入价款。"
             "以下为毛价格贡献，费用及未覆盖损益保留在差额。", "",
             "| 类别 | 价格贡献 |", "|---|---:|"]
    buckets = defaultdict(D)
    for _, category, _, _, gain, _, _ in parts:
        buckets[category if category in CLASSES else "OTHER"] += gain
    for category, label in CLASSES.items():
        lines.append(join([label, money(buckets.get(category))]))
    lines.append("")
    ranked = amounts(parts)
    for label, chosen in (("正贡献前五", [(k, v) for k, v in ranked if v > 0][:5]),
                          ("负贡献前五", [(k, v) for k, v in reversed(ranked) if v < 0][:5])):
        lines.append(f"**{label}**　" + ("、".join(f"{k} {money(v)}" for k, v in chosen) or "无合格标的"))
        lines.append("")
    lines += ["| 标的 | 价格贡献 | 依据 |", "|---|---:|---|"]
    for key, value in ranked:
        lines.append(join([key, money(value), "、".join(sorted({x[-1] for x in parts if x[0] == key}))]))
    gross = sum(v for _, v in ranked)
    rest = total.net_investment_gain.value - gross
    lines += ["", f"标的合计 {money(gross)} 元，诊断小计与毛价格贡献的差额 {money(rest)} 元。"
              "差额含汇率、现金收益、费用及未覆盖持仓，未拆分或分摊。"]
    return lines


def tiger_reference(ledger):
    if not ledger:
        return []
    lines = ["", "**老虎证券资金账参考（纽约业务日期，DATE）**",
             f"档案核对 {len(ledger)} 条原币记录。卖出贷记是券商入账价款，实际成交数量、成本和完整收益待证。"]
    fees = defaultdict(list)
    for event in ledger:
        day, kind = event["source_business_date"], event["kind"]
        symbol = event.get("symbol") or ""
        value = f"{money(D(event['amount']))} {event['currency']}"
        if kind == "FEE":
            fees[day, symbol, event["currency"]].append((event["type"], D(event["amount"])))
        elif kind == "FX_LEG":
            if legs := event.get("legs"):
                amounts = " / ".join(f"{money(D(leg['amount']))} {leg['currency']}" for leg in legs)
                lines.append(f"- {day} 账户内换汇 {amounts}。")
            elif not event.get("fx_pair_ref"):
                lines.append(f"- {day} 换汇单腿 {value}，对应腿待证。")
        elif kind == "CASH_TRANSFER":
            lines.append(f"- {day} {event['type']} {value}，仅老虎证券侧，对手方及组合本金归属待证。")
        else:
            label = {"SALE_CREDIT": "卖出贷记", "DIVIDEND": "股息", "TAX": "股息税"}.get(kind, "未归类现金记录")
            lines.append(f"- {day} {symbol} {label} {value}。")
    for (day, symbol, currency), charges in sorted(fees.items()):
        total = sum(amount for _, amount in charges)
        details = "、".join(f"{name} {money(amount)}" for name, amount in charges)
        lines.append(f"- {day} {symbol} 费用合计 {money(total)} {currency}（{details}）。")
    return lines


def bank_transfers(data):
    banks = {a.account_ref: NAMES[source.source] for source in data.sources
             if source.source in {"CMB_CHAOCHAOBAO", "HSBC_ONE"} for a in source.accounts}
    transfers = {e.event_ref: e for e in data.events if e.kind == "CASH_TRANSFER"}
    names = {a.account_ref: NAMES[source.source] for source in data.sources for a in source.accounts}
    lines, seen = [], set()
    net = defaultdict(D)
    for event in transfers.values():
        if (event.account_ref not in banks or event.quality != "FACT"
                or event.native_amount is None or not event.currency or not event.business_date):
            continue
        amount = event.native_amount
        if not (event.direction == "IN" and amount > 0 or event.direction == "OUT" and amount < 0):
            continue
        bank = banks[event.account_ref]
        net[bank, event.currency] += amount
        if event.event_ref in seen:
            continue
        other = transfers.get(event.matched_transfer_leg_ref)
        if (other and other.quality == "FACT" and other.native_amount is not None
                and other.native_amount * amount < 0 and other.business_date and other.currency
                and {event.direction, other.direction} == {"IN", "OUT"}
                and event.transfer_scope == other.transfer_scope == "INTERNAL"
                and event.transfer_ref and event.transfer_ref == other.transfer_ref
                and other.matched_transfer_leg_ref == event.event_ref
                and event.account_ref != other.account_ref and other.account_ref in names):
            outgoing, incoming = (event, other) if event.direction == "OUT" else (other, event)
            qualification = "条件匹配，组合内部" if {ISSUE, IBKR_CONDITIONAL_ISSUE}.intersection(event.issues) else "组合内部"
            lines.append(f"- {outgoing.business_date} 转出，{incoming.business_date} 入账。"
                         f"{names[outgoing.account_ref]} → {names[incoming.account_ref]}，"
                         f"{money(abs(outgoing.native_amount))} {outgoing.currency} 转出，"
                         f"{money(abs(incoming.native_amount))} {incoming.currency} 入账（{qualification}）。")
            seen.add(other.event_ref)
        elif (event.transfer_scope == "INTERNAL" and event.matched_transfer_leg_ref
              and "TRANSFER_COUNTERLEG_OUTSIDE_PERIOD" in event.issues):
            lines.append(f"- {event.business_date} {bank} {money(amount)} {event.currency}，"
                         "已匹配对侧在本期之外，按已知边界处理。")
        else:
            lines.append(f"- {event.business_date} {bank} 已证转账 {money(amount)} {event.currency}，"
                         "对侧逐笔券商流水待核。")
    if not lines:
        return []
    totals = [f"- {bank} 已见转账净额 {money(amount)} {currency}。"
              "覆盖限于已取得的转账证据，账户余额与期间损益另行核验。"
              for (bank, currency), amount in sorted(net.items())]
    return ["", "**银行资金调拨**", *lines, *totals]


def activities(data, rows, owners, plan, parts, week, tiger_ledger=()):
    lines = []
    if plan["status"] == "OK":
        digest = sha256(plan["markdown"].encode()).hexdigest()
        if digest != plan["sha256"]:
            raise ValueError("WEEKLY_PLAN_CHANGED")
        lines.append(f"已读同周确认计划（{digest[:12]}）。以下仅对照实际成交，不推断计划完成或策略优劣。")
    else:
        lines.append("同周未取得可核对的正式计划。旧 ISO 周和后续计划不替代本周计划。")
    for row in rows:
        for day, value in row.flows:
            lines.append(f"- {day} {NAMES[row.source]} 已识别的账户侧本金 {money(value)} 元（诊断口径）。")
    if owner := owners.get("GUOJIN"):
        # Reviewed cash directions can explain activity without proving
        # the other side of a transfer or qualifying the period's net capital.
        reviewed = {(flow.day, flow.key, flow.amount) for window in owner[1].reviewed
                    for flow in window.flows if week.start <= flow.day < week.end}
        for day, _, value in sorted(reviewed):
            lines.append(f"- {day} 国金证券已核资金流水 {money(value)} 元。"
                         "仅列该账户方向，对腿及完整净本金未核验。")
    names = {a.account_ref: NAMES[s.source] for s in data.sources for a in s.accounts}
    trades = [e for e in data.events if e.kind == "EXECUTION"]
    for e in trades[:30]:
        if not e.instrument_ref or not re.fullmatch(r"[A-Z0-9.:-]+", e.instrument_ref):
            continue
        verb = {"BUY": "买入", "SELL": "卖出"}.get(e.direction, "成交")
        matched = ""
        if plan["status"] == "OK" and re.search(
                r"(?<![A-Z0-9])"+re.escape(e.instrument_ref.split(":")[0])+r"(?![A-Z0-9])", plan["markdown"]):
            matched = "，周计划提及该标的"
        fee = "" if e.commission is None else f"，佣金 {e.commission} {e.commission_currency or ''}"
        lines.append(f"- {e.business_date} {names.get(e.account_ref, '已登记账户')} {verb} {e.instrument_ref} "
                     f"{e.quantity if e.quantity is not None else DASH}，价款 {money(e.native_amount)} "
                     f"{e.currency or DASH}{fee}{matched}。")
    if len(trades) > 30:
        lines.append(f"共 {len(trades)} 笔，仅展示前 30 笔。")
    for key, _, _, _, _, buys, _ in parts:
        if buys:
            lines.append(f"- {key} 新买部分按期末价计约 {money(buys)} 元毛贡献。")
    counts = Counter(e.kind for e in data.events)
    details = "、".join(f"{label} {counts[k]} 笔" for k, label in
                 (("EXECUTION", "成交"), ("FX_CONVERSION", "换汇"), ("FEE", "独立费用"),
                  ("DIVIDEND", "股息"), ("INTEREST", "利息"), ("CASH_TRANSFER", "划转"),
                  ("SECURITY_TRANSFER", "转仓")) if counts[k])
    lines.append("期间事件表已见" + (details or "记录不足") + "。未见记录不代表没有发生。")
    lines.append("交易和换汇不计外部本金。净值已含费用、税息和股息时不重复调整。")
    return lines + bank_transfers(data) + tiger_reference(tiger_ledger)

def portfolio_summary(result):
    net = result.portfolio
    accepted = {"KNOWN", "ESTIMATED"}
    gain = money(net.net_investment_gain.value) if net.net_investment_gain.status in accepted else DASH
    rate = pct(net.modified_dietz.value) if net.modified_dietz.status in accepted else DASH
    flow = money(net.net_external_flow.value) if net.net_external_flow.status in accepted else DASH
    quality = f"六户 · 净收益 {net.net_investment_gain.status} / 收益率 {net.modified_dietz.status}"
    return gain, rate, flow, quality


def diagnostic_subtotal(result, rows):
    for estimate in result.conditional_estimates:
        if estimate.scope == "FOUR_ACCOUNT_SUBTOTAL" and estimate.period == result.effective_period:
            return estimate.performance, "四户诊断小计（条件估算）", estimate.sources
    if rows:
        return returns(rows, result.effective_period), scope(rows)+" · 诊断小计（条件估算）", tuple(r.source for r in rows)
    return None, "区间起点或本金记录不足", ()


def build(session, pid, folder, end, plan):
    with localcontext() as ctx:
        ctx.prec = 60
        return _build(session, pid, folder, end, plan)


def _build(session, pid, folder, end, plan):
    from .period_estimates import supplement
    from .period_performance_contracts import PerformanceRequest
    from .tiger_ledger import read_tiger_ledger

    connection = session.connection()
    if not connection.exec_driver_sql("PRAGMA query_only").scalar() or not connection.connection.driver_connection.in_transaction:
        raise ValueError("WEEKLY_READ_ONLY_REQUIRED")
    windows = periods(end)
    week = windows[0]
    windows += [Period(start=week.start-7*DAY, end=week.start), Period(start=end-28*DAY, end=end)]
    owners = bound_books(session, pid, folder)
    aliases = _account_aliases(session, pid)
    rates = lru_cache(None)(lambda day: fx(session, pid, owners, day))
    summaries, results = [], {}
    for period in windows:
        if period not in results:
            try:
                data, result, rows, notes = period_data(session, pid, folder, owners, period, rates)
            except ValueError as exc:
                if period == week or str(exc) != "PERIOD_INPUTS_LIMIT":
                    raise
                summaries.append((None, "超过单次事件读取上限，未截取部分期间", ()))
                continue
            request = PerformanceRequest(period={"dates": {"start_date": period.start,
                                                          "end_date_inclusive": period.end-DAY}},
                                         include_broker_reference=True)
            result = supplement(folder/"references.json", pid, request, result, (), aliases=aliases)
            results[period] = data, result, rows, notes
        _, res, selected, _ = results[period]
        summaries.append(diagnostic_subtotal(res, selected))
    data, result, rows, notes = results[week]
    if not rows:
        raise ValueError("NO_COMPARABLE_ACCOUNTS")
    total = returns(rows, week)
    rate0, rate1 = rates(week.start-DAY), rates(end-DAY)
    parts, refs, gaps = priced(session, pid, folder, week, data, owners, rows, rate0[2], rate1[2])
    ranked = amounts(parts)
    if (not ranked or total.modified_dietz.value is None
            or not any(r.source in ("TIGER", "IBKR") for r in rows)):
        raise ValueError("WEEKLY_INSUFFICIENT_EVIDENCE")
    opening_marks = marks(session, pid, folder, owners, week.start, rates)
    closing_marks = marks(session, pid, folder, owners, end, rates)
    gain = total.net_investment_gain.value
    if abs(gain-sum(r.closing-r.opening-sum(v for _, v in r.flows) for r in rows)) > D("0.0001"):
        raise ValueError("WEEKLY_RECONCILIATION")
    lines = ["金额为人民币元，收益率按日初本金加权 Modified Dietz。破折号表示未取得完整期间证据。",
             "", "| 统计周期 | 实际请求日期（含） | 投资净收益 | 收益率 | 净本金流 | 覆盖及质量 |",
             "|---|---|---:|---:|---:|---|"]
    for label, (net, label_scope, _), p in zip(LABELS, summaries[:5], windows):
        dates = f"{p.start} 至 {p.end-DAY}"
        if p not in results:
            lines.append(join([label, dates, DASH, DASH, DASH, "六户 · UNKNOWN（"+label_scope+"）"]))
            continue
        profit, ratio, cash, quality = portfolio_summary(results[p][1])
        lines.append(join([label, dates, profit, ratio, cash, quality]))
        if net is not None:
            _, _, cash, profit, ratio = metric_row(net)
            lines.append(join([label+"诊断", dates, profit, ratio, cash, label_scope]))
    chapters = [lines]
    x, y, cash, profit, ratio = metric_row(total)
    six_gain, six_rate, _, six_quality = portfolio_summary(result)
    lines = [f"期初{asset_label(opening_marks)} **{money(asset_sum(opening_marks))} 元**，"
             f"期末{asset_label(closing_marks)} **{money(asset_sum(closing_marks))} 元**。",
             "资产统计范围为六个登记账户。每个边界独立取证，使用估算或较早观察时注明时点。",
             "",
             f"六户组合净收益 {six_gain}，收益率 {six_rate}（{six_quality}）。",
             f"**{scope(rows)}诊断小计** 条件估算净收益 **{profit} 元（{ratio}）**。期初 {x} 元，期末 {y} 元，"
             f"净值变化 {money(total.net_value_change.value)} 元，净本金流 {cash} 元。",
             "按已见方向计入各户本金，未凭相近金额认定跨户身份。小计假定没有遗漏重大本金、在途或范围变动。"
             "账户间本金不可再加一次。不同范围不可直接相减。"]
    for label, (net, desc, _) in zip(LABELS[-2:], summaries[-2:]):
        lines.append(f"{label}（{desc}）  " + ("，".join(metric_row(net)[3:]) if net else "缺可比全段，不推算趋势。"))
    chapters.append(lines)
    lines = ["**六户资产估值（人民币）**", "",
             "| 账户 | 期初估值 | 期末估值 | 期初凭证 / 期末凭证 |", "|---|---:|---:|---|"]
    for src, name in NAMES.items():
        a, b = opening_marks.get(src), closing_marks.get(src)
        lines.append(join([name, money(a.amount if a else None), money(b.amount if b else None),
                           f"{a.detail if a else '缺合格期初估值'} / {b.detail if b else '缺合格期末估值'}"]))
    lines += ["", "**通过收益资格的账户及覆盖限制**", "",
             "| 账户 | 期初净值 | 期末净值 | 净本金流 | 净收益 | 收益率 | 口径 |", "|---|---:|---:|---:|---:|---:|---|"]
    by_source = {r.source: r for r in rows}
    for src, name in NAMES.items():
        group = next(s for s in result.sources if s.source == src)
        formal = group.accounts[0].performance if len(group.accounts) == 1 else None
        if formal and formal.net_investment_gain.value is not None:
            lines.append(join([name, *metric_row(formal), "原计算器 "+formal.net_investment_gain.status]))
        if src in by_source:
            row = by_source[src]
            cells = metric_row(returns([row], week))
            if src == "BINANCE_SPOT":
                cells[2] = "情景假设无净流"
            lines.append(join([name, *cells, "估算 · "+row.observed]))
        elif not formal or formal.net_investment_gain.value is None:
            lines.append(join([name, *metric_row(formal), notes.get(src, "缺两端净值或完整本金")]))
    lines.append(join(["诊断小计", *metric_row(total), scope(rows)+" 条件估算"]))
    for item in result.conditional_estimates:
        if item.currency == "USD":
            lines.append(f"\n{NAMES[item.sources[0]]} 纽约日结估算至 {item.closing_dates[0]}，"
                         f"{money(item.performance.net_investment_gain.value)} 美元（{pct(item.performance.modified_dietz.value)}）。")
    for item in result.broker_reference:
        lines.append(f"\n老虎证券原生参考 {item.start_date} 至 {item.end_date_inclusive}（纽约），"
                     f"{money(item.pnl)} 美元，{item.pnl_percentage}%。原生报告独立列示。")
    chapters.append(lines)
    chapters.append(allocation(opening_marks, closing_marks) + attribution(parts, total))
    tiger_ledger = tuple(event for source in data.sources if source.source == "TIGER"
                         for account in source.accounts
                         for event in read_tiger_ledger(folder, pid, account.account_ref, aliases,
                                                        week.start, week.end))
    refs.extend(event["source_sha256"] for event in tiger_ledger)
    chapters.append(activities(data, rows, owners, plan, parts, week, tiger_ledger))
    lines = []
    period_accounts = {}
    for label, (net, desc, diagnostic_sources), p in zip(LABELS[1:5], summaries[1:5], windows[1:5]):
        if p in results:
            _, res, selected, _ = results[p]
            conditional = {r.source: returns([r], p) for r in selected}
            conditional.update({e.sources[0]: e.performance for e in res.conditional_estimates
                                if e.scope == "ACCOUNT" and e.currency == "CNY" and e.period == p})
            period_accounts[p] = {}
            for group in res.sources:
                formal = group.accounts[0].performance if len(group.accounts) == 1 else group.performance
                if formal.net_investment_gain.status in {"KNOWN", "ESTIMATED"}:
                    gain, rate = metric_row(formal)[3:]
                    period_accounts[p][group.source] = f"{gain} / {rate}（原计算器）"
                elif group.source in conditional:
                    gain, rate = metric_row(conditional[group.source])[3:]
                    period_accounts[p][group.source] = f"{gain} / {rate}（条件估算）"
        if not net:
            lines.append(f"**{label}**　{p.start} 起没有完整可比结果，正负来源不外推。")
            continue
        values = [(source, account.net_investment_gain.value) for source, account in conditional.items()
                  if source in diagnostic_sources and account.net_investment_gain.value is not None]
        winners = [f"{NAMES[s]} {money(g)} 元" for s, g in sorted(values, key=lambda t: -t[1]) if g > 0]
        losers = [f"{NAMES[s]} {money(g)} 元" for s, g in sorted(values, key=lambda t: t[1]) if g < 0]
        lines.append(f"**{label}**　{desc} {money(net.net_investment_gain.value)} 元（{pct(net.modified_dietz.value)}）。"
                     f"已估账户最大正贡献 {next(iter(winners), DASH)}，最大负贡献 {next(iter(losers), DASH)}。")
    lines += ["", "**六户分周期净收益与收益率**", "", join(["账户", *LABELS[1:5]]), "|---|---|---|---|---|"]
    for source, name in NAMES.items():
        lines.append(join([name, *(period_accounts.get(p, {}).get(source, "UNKNOWN") for p in windows[1:5])]))
    chapters.append(lines)
    best = max(ranked, key=lambda x: abs(x[1]))
    largest = max(rows, key=lambda r: abs(returns([r], week).net_investment_gain.value))
    lines = [f"1. 有据标的中 {best[0]} 的价格影响最大，约 {money(best[1])} 元，可对照原有配置检查集中度。",
             f"2. 账户净收益绝对值最大的是 {NAMES[largest.source]}，"
             f"约 {money(returns([largest], week).net_investment_gain.value)} 元，已剔除已识别本金。",
             f"3. 价格按最近历史收盘或库存观察。美元折算从 {rate0[0]} 的 {rate0[2]} 至 {rate1[0]} 的 {rate1[2]}。"
             "纽约日结近似北京时间边界，休市期间沿用最近日结。估值和收益覆盖分别列明。",
             "4. " + ("；".join(gaps) or "期内未另拆已实现和未实现损益，价格贡献不等同账户净收益。")]
    chapters.append(lines)
    if len(chapters) != 7 or not all(chapters):
        raise ValueError("WEEKLY_SECTIONS")
    body = "\n\n".join(f"## 第{n}章｜{title}\n\n"+"\n".join(section)
                         for n, title, section in zip("一二三四五六七", HEADINGS, chapters))
    body += f"\n\n期间凭证 {result.evidence_digest[:16]} · 计划 {plan['status']} · " + " / ".join(
        x if x.startswith("Run ") else x[:12] for x in sorted(set(refs)))
    return body, data.read_at, tuple(sorted(by_source))
