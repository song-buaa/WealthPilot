"""Versioned reading view. Financial settlement and its artifacts remain immutable."""
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path

from backend.services.s3_v11 import economic_tail, issuers, model, research

VERSION = "s3-v11.reading-view.gemini.v2"
D10_ID = "0d89ecf02aad73f8721b5470466081cd6ffb84cb74827e1f8ad1ae860a860949"
CASES = ("cautious", "base", "optimistic")
LABEL = dict(zip(CASES, ("谨慎", "基准", "乐观")))
SECURITY = {"GOOG": "Class C", "META": "Class A", "BRK.B": "Class B", "ANT": "Class A（备考）"}
FACILITY = {"AAPL", "GOOG", "MSFT", "META"}
DIMENSIONS = {
    "business_model": "业务模式", "competitive_advantage": "竞争优势",
    "growth_runway": "增长空间", "earnings_and_cash": "盈利与现金",
    "capital_allocation": "资本配置", "certainty_risks_and_counterevidence": "确定性、风险与反证",
}
FLOORS = {"data_trust": "数据可信", "financial_sustainability": "财务持续性",
          "profit_cash_support": "利润与现金支撑", "core_business_change": "核心业务变化"}
TRACK = {
    "AAPL": "设备换机、服务毛利、营运资本与现金转化、净稀释",
    "GOOG": "搜索变现、云收入及利润率、AI资本开支与融资、Class C权益变化",
    "MSFT": "云利润率、AI资本开支和租赁、自由现金、投资权益与退出条件",
    "NVDA": "毛利、收入增速与客户集中、存货及采购承诺、回收及可核10-Q",
    "META": "FoA收入与利润率、Reality Labs亏损、资本开支、融资与Class A权益",
    "BRK.B": "承保结果、投资收入、分部盈利、保险子公司可分配资本",
    "TSLA": "汽车利润率、FSD付费与利用率、Robotaxi经济性、扩张与融资",
    "ANT": "现金消耗、合同支付重叠、变现与收入、转换和稀释",
}
PATH_FIELDS = {
    "revenue": "收入", "ebit": "EBIT", "capex": "资本开支", "da": "折旧摊销",
    "maintenance": "维护投资", "committed_proxy": "合同支出代理", "elastic": "弹性投资",
    "wc": "经营营运资本", "lease_add": "新增租赁", "annual_market_cap": "年度融资容量代理",
    "outstanding_market_cap": "未偿融资限额代理", "funding_rate": "融资利率（%）",
    "earnings_proxy": "盈利代理", "nopat": "NOPAT", "fcff": "FCFF", "fcf": "FCF",
    "opening_cash": "期初现金", "closing_cash": "期末现金", "ending_cash": "期末现金",
    "closing_debt": "期末债务", "reserve": "最低保留现金", "closing_shares": "期末股本",
    "shares": "期末股本", "buyback": "回购", "facility_draw": "条件融资提款",
    "additional_asset_recovery": "附加资产回收", "claim_cash": "现金索偿",
    "ins_delta": "保险资金变化", "parent_delta": "母公司资金变化",
    "project_debt": "项目债务", "investment_cash": "投资现金",
    "closing_fleet": "期末车队（辆）", "incremental_fsd": "新增FSD", "expansion": "扩张支出",
    "funding_cost": "资金成本", "fixed_due": "固定合同支付", "variable_due": "可变合同支付",
    "overlap": "支出重叠", "external_equity": "外部权益融资",
}
STATUS = {
    "FINANCING_LIMIT_BREACH": "N/F（融资失败）",
    "BOUNDED_ECONOMIC_TAIL_NOT_CALIBRATED": "未校准（限定经济范围）",
}


@lru_cache(maxsize=1)
def reference():
    path = Path(__file__).with_name("s3_v11_report_reference.json")
    return json.loads(path.read_text(encoding="utf-8"))


def number(value, percentage=False):
    if value is None:
        return "UNKNOWN"
    return f"{float(value):.2%}" if percentage else f"{float(value):,.2f}"


def settlement(case, channel, field, percentage=False):
    value = case[channel]
    return STATUS.get(value["status"], number(value.get(field), percentage))


def attribution(result, ref):
    if result["frozen_v1_0_artifact"] != ref["baseline"]:
        raise ValueError("REPORT_BASELINE_MISMATCH")
    rows = {}
    for symbol in model.SYMS:
        old = result["v1_0"][symbol]["cases"]
        expanded = symbol == "TSLA"
        a = (ref["cards"]["TSLA:US"]["extended_annual"] if expanded else
             {case: old[case]["annualized_return"] for case in CASES})
        triples = result["valuation"]["triples"][symbol]
        b = {name: triples[name]["M"]["annual"] for name in CASES}
        delta = (Decimal(str(b["base"])) - Decimal(str(a["base"]))) * 100 if (
            b["base"] is not None and a["base"] is not None) else None
        rows[symbol] = dict(v1_0=a, m=b, scope="BOUNDED_EXTENDED" if expanded else triples["base"]["scope"],
                            base_delta_pp=str(delta) if delta is not None else None)
        if expanded:
            rows[symbol]["v1_0_core"] = {case: old[case]["annualized_return"] for case in CASES}
    return rows


def operating_path(case):
    by_year = {item["year"]: item for item in case["inputs"]}
    for row in case["rows"]:
        year = row["year"]
        by_year[year] = {**by_year.get(year, {}), **row}
    return [{k: row[k] for k in ("year", *PATH_FIELDS) if k in row}
            for _, row in sorted(by_year.items())]


def failure_line(case):
    failure = case["failure"]
    if not failure:
        return None
    return (
        f"{LABEL.get(case['case'], case['case'])} Y{failure['year']} N/F（融资失败）。"
        f"保留现金 {number(failure.get('reserve'))}，需求 {number(failure.get('required_draw'))}，"
        f"条件容量 {number(failure.get('available_draw'))}，缺口 {number(failure.get('unfunded_gap'))}（十亿美元）。"
    )


def write_capital_cost(lines, triples):
    lines.extend(["## AAPL E 尾值与资本成本（T3）", "",
        "Y5明确预测与Y6经济过渡采用不同约束。Y6净再投资按增量NOPAT／增量ROIC及适用下限确定，"
        "与折旧及营运资本变化桥接至CapEx。跳变降低经济终值的现金转化，不能直接削减CapEx而沿用增长。"
        "下列资本成本和回报率为签发代理或条件假设，A09仍为PARTIAL。"
        "股权成本 = Rf + 杠杆Beta × ERP。WACC按目标权重合成股权成本与税后债务成本。", ""])
    for i, name in enumerate(CASES):
        case = triples[name]
        y5, y6 = case["inputs"][-1], case["tail_rows"][0]
        params = case["economic_params"]
        _, beta, ke = economic_tail.wacc("AAPL", name)
        kd = economic_tail.KD[i] * (1 - economic_tail.TAX["AAPL"][i])
        lines.append(f"- {LABEL[name]}：CapEx Y5 {number(y5['capex'])} → Y6 {number(y6['capex'])} 十亿美元。"
                     f"Y6再投资 {number(y6['reinvestment'])}，Y6增长 {number(y6['growth'], True)}，"
                     f"近端／成熟增量ROIC {number(params['roic_near'], True)}／{number(params['roic_mature'], True)}。"
                     f"Rf {number(economic_tail.RF, True)}，ERP {number(economic_tail.ERP[i], True)}，"
                     f"无杠杆Beta {economic_tail.BETA['AAPL']}，杠杆Beta {beta:.4f}，"
                     f"股权成本 {number(ke, True)}，税后债务成本 {number(kd, True)}，"
                     f"债务目标占比 {number(economic_tail.DV['AAPL'], True)}，WACC {number(params['wacc'], True)}。")


def render(result, operating):
    ref = reference()
    values = result["valuation"]
    history = operating["valuation"]
    changes = attribution(operating, ref)
    lines = ["# WealthPilot S3 v1.1｜八股研究报告", "",
             f"阅读视图 `{VERSION}`，估值方法 `{result['method_version']}`。"
             f"证据截止 {research.ORIGIN.isoformat()}，结算时钟 {result['decision_at']}，"
             f"固定终点 {result['forecast_endpoint']}。2026-11-27 美股半日市原始收盘，美元。", "",
             "## 研究摘要", "",
             "M 是受控主报告，E 是独立经济反证。两轨不平均、不混排。"
             "显式融资容量约束使部分云与平台情景停止。NVDA 保留原时点10-Q警示，"
             "ANT 备考独列，MSFT和TSLA为限定经济范围。无正式排名或投资行动。", "",
             "A06/A07/A09/D09 PARTIAL。真实持有人分派 UNKNOWN，周年现金为签发代理。"
             "GOOG/META Level 1 关闭。下文 N/F 表示签发融资失败，未校准表示该经济尾值缺少校准，UNKNOWN表示证据不足。", "",
             "| 证券 | 收盘 | 范围 | M谨慎／基准／乐观 | E谨慎／基准／乐观 |",
             "|---|---:|---|---|---|"]
    for sym in model.SYMS:
        t = values["triples"][sym]
        channels = ["／".join(settlement(t[k], c, "annual", True) for k in CASES) for c in ("M", "E")]
        lines.append(f"| {sym}:US | {number(model.PRICE[sym])} | {t['base']['scope']} | {' | '.join(channels)} |")
    lines.extend(["", "## 同时点 A/B 方法归因", "", "以下使用原始时点父结算，与子工件同价重估独立。TSLA按扩展限定范围匹配。", "",
                  "| 证券 | A原三情景年化 | B-M三情景年化 | 基准差 pp | 归因 |",
                  "|---|---|---|---:|---|"])
    for sym, row in changes.items():
        a = "／".join(number(row["v1_0"][k], True) for k in CASES)
        b = "／".join(settlement(history["triples"][sym][k], "M", "annual", True) for k in CASES)
        diff = f"{Decimal(row['base_delta_pp']):+.2f}" if row["base_delta_pp"] is not None else "N/F（融资失败）"
        lines.append(f"| {sym}:US | {a} | {b} | {diff} | {research.ATTRIBUTION[sym]} |")
    core = changes["TSLA"]["v1_0_core"]
    lines.extend(["", f"TSLA旧主营独列：{'／'.join(number(core[k], True) for k in CASES)}。", "",
                  "## 四类参考价格与终值警示", "",
                  "| 证券／渠道 | 基准现值 | 10%参考价 | 谨慎回报底线参考价 | 双门参考价 | 尾值警示 |",
                  "|---|---:|---:|---:|---:|---|"])
    for item in values["summary"]:
        channel, sym = item["channel"], item["symbol"]
        prices = [settlement(values["triples"][sym]["base"], channel, "pv")] + [
            STATUS.get(values["triples"][sym][case][channel]["status"], number(item[key]))
            if item[key] is None else number(item[key])
            for key, case in (("hurdle_price", "base"), ("downside_price", "cautious"), ("dual_price", "cautious"))
        ]
        lines.append(f"| {sym}:US／{channel} | {' | '.join(prices)} | {item['terminal_warning']} |")
    lines.extend(["", "## E渠道经济尾值方法", "",
                  "| 方法 | 适用证券 | 基准折现率与增量ROIC约束 |", "|---|---|---|"])
    approaches = {"分阶段净再投资／FCFF": ("AAPL", "GOOG", "MSFT", "META"),
                  "正常化盈利与再投资代理": ("NVDA",), "分部税后盈利代理": ("BRK.B",),
                  "FCF增长代理": ("ANT",)}
    for label, symbols in approaches.items():
        params = []
        for sym in symbols:
            p = history["triples"][sym]["base"]["economic_params"]
            if not p and sym == "META":
                # Signed tail inputs remain visible even when the base path stops.
                params.append(f"META {number(economic_tail.wacc(sym, 'base')[0], True)}；"
                              f"ROIC {number(economic_tail.NEAR[sym][1], True)}→{number(economic_tail.MATURE[sym][1], True)}（条件输入，基准未结算）")
                continue
            near = p.get("roic_near", p.get("near"))
            mature = p.get("roic_mature", p.get("mature"))
            roic = f"{number(near, True)}→{number(mature, True)}" if near is not None else "无经认证ROIC"
            rate = p.get("wacc", p.get("k"))
            params.append(f"{sym} {number(rate, True)}；ROIC {roic}")
        lines.append(f"| {label} | {', '.join(symbols)} | {'。'.join(params)} |")
    lines.extend(["", "TSLA E 未校准（限定经济范围）。", ""])
    write_capital_cost(lines, history["triples"]["AAPL"])
    for shock in history["terminal_diagnostics"]["sensitivity"]:
        if shock["symbol"] == "AAPL" and shock["source_stress"] == "NORMAL":
            lines.append(f"- T3 {shock['test']}：E年化 {number(shock['annual'], True)}，现值 {number(shock['pv'])} USD。")
    write_issuers(lines, history, values, ref)
    write_stress(lines, values, ref)
    return "\n".join(lines) + "\n"


BRIDGE_FIELDS = {
    "opening_cash": "期初现金", "debt": "期末债务", "lease": "租赁债务（已含于账本总债务）",
    "terminal_units_proxy": "期末权利单位代理", "shares": "期末股本",
    "terminal_equity_diagnostic": "M期末股东权益", "terminal_equity": "M期末股东权益",
    "equity": "M期末股东权益", "operating_value": "M经营价值",
    "additional_asset": "附加资产", "tail_claim": "尾部索偿", "project_debt": "项目债务",
    "insurance_delta": "保险资金变化", "parent_delta": "母公司资金变化",
    "residual_principal": "剩余本金", "residual_shares": "剩余转换股本", "tail_reserve": "尾部留存",
    "cumulative_funding_cost": "累计融资成本", "core_terminal": "主营期末每股", "spacex": "SpaceX权益",
}
UNITS = ("除明确标示外，金额为十亿美元，股本为十亿股或十亿原权利单位，价格及每股价值为 USD。"
         "TSLA 增量经营路径使用美元原额和车辆数，既有主营价值为每股 USD。"
         "空值代表 UNKNOWN，失败年之后没有完成账本。")


def closing_cash_bridge(case):
    """Label the signed Y5 cash basis. Never infer a Y5 value from an incomplete path."""
    rows, adapter = case["rows"], case["adapter_details"]
    if not rows or rows[-1]["year"] != 5 or case["failure"] or case["M"]["terminal"] is None:
        return None
    if case["symbol"] == "ANT":
        reserve = float(issuers.r4.F["ANT"]["cases"][case["case"]]["minimum_liquidity_bn"])
        return adapter["cash"], reserve, adapter["cash"] - reserve
    if {"closing_cash", "reserve"} <= rows[-1].keys() and adapter.get("cash") is not None:
        return rows[-1]["closing_cash"], rows[-1]["reserve"], adapter["cash"]
    return None


def settlement_row(case, channel):
    values = case[channel]
    # Wealth already includes the dated proxies applicable at this settlement's clock.
    # Use the preserved per-share components to disclose their aggregate.
    total = values.get("wealth")
    terminal = values.get("terminal")
    distributions = None if terminal is None or total is None else total - terminal
    return (settlement(case, channel, "terminal"),
            STATUS.get(values["status"], number(distributions)),
            settlement(case, channel, "wealth"))


def write_settlements(lines, triples):
    lines.extend(["### 每股结算（USD）", "",
        "期间分派代理为签发结算中的期末财富减每股终值。实际分派 UNKNOWN。",
        "", "| 情景／渠道 | 每股终值 | 期间分派代理合计 | 期末财富 |",
        "|---|---:|---:|---:|"])
    for name, case in triples.items():
        for channel in ("M", "E"):
            cells = " | ".join(settlement_row(case, channel))
            lines.append(f"| {name}／{channel} | {cells} |")
    lines.append("")


def write_paths(lines, sym, triples):
    lines.extend([UNITS, ""])
    for name in CASES:
        case = triples[name]
        lines.extend([f"#### {LABEL[name]}经营、资金与权益", ""])
        rows = operating_path(case)
        if rows:
            lines.extend(["| 指标 | Y1 | Y2 | Y3 | Y4 | Y5 |", "|---|---:|---:|---:|---:|---:|"])
            years = {row["year"]: row for row in rows}
            for key, label in PATH_FIELDS.items():
                if not any(key in row for row in rows):
                    continue
                cells = [number(years.get(year, {}).get(key), key == "funding_rate")
                         for year in range(1, 6)]
                lines.append(f"| {label} | {' | '.join(cells)} |")
            lines.append("")
        failure = failure_line(case)
        if failure:
            lines.extend([failure, "首次超限停止，两轨均无期末结算。", ""])
        bridge = case["adapter_details"]
        vocabulary = [f"{label} {number(bridge[key])}" for key, label in BRIDGE_FIELDS.items() if key in bridge]
        cash = closing_cash_bridge(case)
        if cash is not None:
            closing, reserve, excess = map(number, cash)
            vocabulary[:0] = [f"账本期末现金 {closing}", f"最低保留现金 {reserve}",
                              f"进入估值的超额现金 {excess}"]
        elif sym in FACILITY or sym in {"NVDA", "ANT"}:
            vocabulary.append("Y5账本期末现金／最低保留现金／估值超额现金 UNKNOWN")
        if sym == "NVDA" and cash is not None:
            debt = case["rows"][-1]["closing_debt"]
            other_assets = (bridge["equity"] - bridge["operating_value"] - cash[2] + debt
                            + bridge["tail_claim"] - bridge["additional_asset"])
            vocabulary.extend([f"期末债务 {number(debt)}",
                               f"期初其他非经营资产估值净额 {number(other_assets)}"])
        if sym == "BRK.B" and bridge.get("equity") is not None:
            net = bridge["equity"] - bridge["operating_value"]
            vocabulary.append(f"非经营及权益净调整 {number(net)}（含监管折减）")
        if vocabulary:
            lines.extend(["**条件账本与权益桥**。" + "，".join(vocabulary) + "。", ""])
        economic = case["economic_tail_details"]
        if economic:
            metrics = {"ev5": "经营终值", "bridge": "非经营及权益净调整",
                       "terminal_equity": "期末股东权益", "operating_value_e": "E经营价值"}
            terms = [f"{label} {number(economic[k])}" for k, label in metrics.items() if k in economic]
            if cash is not None and sym in {"GOOG", "MSFT", "META"} and "bridge" in economic:
                net = economic["bridge"] - cash[2] + bridge["debt"]
                terms.append(f"除超额现金及账本债务外的权益调整净额 {number(net)}")
            if terms:
                lines.extend(["**E尾值桥**。" + "，".join(terms) + "。", ""])
        elif case["economic_params"].get("operating_value_e") is not None:
            lines.extend([f"**E尾值桥**。E经营价值 {number(case['economic_params']['operating_value_e'])}。"
                          "其余非经营和权益项目沿用签发桥。", ""])
        params = case["economic_params"]
        if params:
            rate = params.get("wacc", params.get("k"))
            capital = [f"E折现率代理 {number(rate, True)}"]
            if economic and "ke_proxy" in economic:
                capital.append(f"股权成本代理 {number(economic['ke_proxy'], True)}")
                i = CASES.index(name)
                kd = economic_tail.KD[i] * (1 - economic_tail.TAX[sym][i])
                capital.append(f"税后债务成本代理 {number(kd, True)}")
            if bridge.get("claim_discount_rate") is not None:
                capital.append(f"合同索偿折现率代理 {number(bridge['claim_discount_rate'], True)}")
            lines.extend(["**资本成本**。" + "，".join(capital) + "。", ""])
        if sym == "TSLA":
            lines.extend(["TSLA为主营加增量经营的限定诊断。未披露的最低现金、期末债务和总股本不作补值。", ""])


def quality_fact(symbol, key, fact):
    if symbol == "ANT" and key == "capital_allocation":
        return ("IPO 8-K 所列 Class A 合计出售 1.127bn 股。发行人新发 1.103351354bn 股，"
                "售股股东出售 23.648646m 股，后者不进入发行人募资。另有 Class N 定向融资。")
    return fact


def write_issuers(lines, history, values, ref):
    for sym in model.SYMS:
        security = f"{sym}:US"
        source = ref["cards"][security]
        triples = history["triples"][sym]
        lines.extend(["", f"## {security} {SECURITY.get(sym, '')}", "",
            f"签发状态：{triples['base']['quality']}。原六维与四项底线未重认证，"
            f"历史研究卡版本 `{source['quality_version']}`。"])
        if sym in FACILITY:
            lines.append("签发账本包含显式条件融资容量检验。容量为研究约束。")
        else:
            lines.append("不同经济范围下的条件诊断，未获同等融资资格。")
        if sym in {"MSFT", "GOOG"}:
            lines.append("谨慎情景中，MSFT约15.74亿美元缺口发生于Y1，GOOG约782.8亿美元缺口发生于Y2。"
                         "缺口量级相差约五十倍。MSFT接近其条件上限，GOOG剩余缺口大于其可用容量。两者均按各自已签发上限在首次超限时停止。")
        lines.extend(["", "### 历史六维、底线与跟踪事项", ""])
        for key, label in DIMENSIONS.items():
            row = source["dimensions"][key]
            fact = quality_fact(sym, key, row["fact"])
            evidence = "、".join(row["evidence"])
            lines.append(f"- **{label}**。事实：{fact} 判断：{row['judgment']} "
                         f"反证／失效条件：{row['counterevidence']} 来源键 {evidence}。")
        for key, label in FLOORS.items():
            floor = source["floors"].get(key, {})
            lines.append(f"- **{label}**。原状态 {floor.get('status', 'UNKNOWN')}。"
                         f"{floor.get('reason', '')} 未重认证。")
        lines.extend(["", f"跟踪指标：{TRACK[sym]}。指标只用于检验上述经营假设。", ""])
        write_settlements(lines, {LABEL[name]: values["triples"][sym][name] for name in CASES})
        write_paths(lines, sym, triples)
        lines.extend([f"### {security} {SECURITY.get(sym, '')} 发行人来源", ""])
        for key, doc in source["sources"].items():
            lines.append(f"- {security} · {key}。{doc['locator']}。披露 {doc['published_at']}，"
                         f"取证 {doc['fetched_at']}，SHA-256 `{doc['source_sha256']}`。"
                         f" [发行人原件]({doc['source_ref']})")


def write_stress(lines, values, ref):
    lines.extend(["", "## 共同宏观压力", "",
                  "| 共同情景 | 证券 | M年化 | E年化 | 融资停止 |",
                  "|---|---|---:|---:|---|"])
    for name, cases in values["common"].items():
        for sym, case in cases.items():
            m, e = [settlement(case, ch, "annual", True) for ch in ("M", "E")]
            lines.append(f"| {name} | {sym}:US | {m} | {e} | {failure_line(case) or '—'} |")
    lines.extend(["", "### META独立替代", "",
        "保留常规口径、替代独立适用性及不可比边界。未增加替代共同压力。",
        ""])
    for case in values["alternatives"]:
        outcome = "／".join(settlement(case, ch, "annual", True) for ch in ("M", "E"))
        lines.extend([f"- META:US Class A · {case['alternative']}。M／E {outcome}。", ""])
    write_settlements(lines, {case["alternative"]: case for case in values["alternatives"]})
    d10 = ref["d10"]
    lines.extend(["## D10 已验联合敏感性", "",
        f"历史基准 {d10['origin']}，签发 {d10['count']} 条路径。工件 `{d10['artifact_id']}`，"
        f"结果 SHA-256 `{d10['result_sha256']}`。用于原预测起点反证，子重估只改变价格结算时钟。"
        "A 为经营增长与利润率，B 为现金转化与资本需求，C 为融资与经济索偿，D 为M倍数及EWACC。"
        "条数是条件路径覆盖，不构成概率。", "",
        "| 证券／路径 | 渠道 | 有效／总数 | 年化范围 | 现值范围 USD | 10%达到数 | 最大条件单轴 |",
        "|---|---|---:|---|---|---:|---|"])
    for group in d10["groups"]:
        sym = group["symbol"]
        for channel in ("M", "E"):
            data = group["channels"][channel]
            span = []
            for key in ("annual", "pv"):
                points = data["ranges"].get(key) or []
                span.append(" 至 ".join(number(point["value"], key == "annual") for point in points)
                            or ("未校准" if sym == "TSLA" and channel == "E" else "UNKNOWN"))
            lines.append(f"| {sym}:US／{group['alternative'] or 'NORMAL'} | {channel} | "
                         f"{data['valid']}/{data['total']} | {' | '.join(span)} | "
                         f"{data['hurdle_pass']} | {data['most_sensitive_axis'] or '—'} |")
