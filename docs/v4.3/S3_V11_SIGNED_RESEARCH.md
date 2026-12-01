# S3 v1.1 签发方法研发及验收

方法 `s3-v1.1.signed-dual-channel.v1`。Research Only，限定为 PO 签发的八股同一历史收盘。生产既有 `standard` / `professional`、S3 v1.0、L1 和其他 MCP 入口继续使用原路径。没有默认方法切换。

## 入口和经济范围

- [签发模型](../../backend/services/s3_v11/model.py)提供 T1 账本、T2 云资本与融资、T3 经济尾值、T4 企业专项及 T5 双渠道共同压力。只有 M 是受控主报告基线，E 独立提供反证。两者结算隔离，Formal rank 始终为空。
- [冻结适配](../../backend/services/s3_v11/research.py)复用原 S3 内容寻址、文件校验和原子归档。输入为签发的 A 工件及复核过的原 v1.0 价格重估收据。两份历史工件须通过现有哈希核验。签发的情景输入随候选版本保存，研究输出由工程方法现场计算。
- GOOG 维持冻结 Class C 权益桥。META 常规基准 N/F，仅单列融资容量与弹性经营两条路径。NVDA 保留 `WARNING_PENDING_10Q`。ANT 备考单列，排除成熟发行人配对。MSFT、TSLA 限定，TSLA E 缺失。BRK.B B2 保留监管资本和票息代理。
- 候选价格重估只消费签发共同收盘的原 Owner 收据。变价、错误时钟、非原始价格和 ANT 价格范围不符均拒绝。未来复杂权益重定价及其重要性判断由研究 Owner 签发。周年研究现金不代表真实权益，财务收据不会进入历史 Evidence 索引。

```sh
PYTHONPATH=. python scripts/s3_quality_valuation.py v11 /path/to/v1.0/A/bundle.json /path/to/archive
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-reprice /path/to/v1.1/parent/bundle.json /path/to/v1.0/price-receipt/bundle.json /path/to/archive
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-replay /path/to/v1.1/parent/bundle.json
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-replay /path/to/v1.1/child/bundle.json --parent /path/to/v1.1/parent/bundle.json --price-receipt /path/to/v1.0/price-receipt/bundle.json
```

权威可读报告位于每个新工件的 `sources/s3-v11-research.md`。结构化结果含两渠道三情景、共同压力、逐年账本、四项参考价、配对不完整及反转信息、终值网格和反向 WACC。第六年后的现金仅用于终值。历史 A/B/C/D 工件保留原文件和方法。

## A01–A12 验收矩阵

| 合同 | 本候选验证 | 放行边界 |
|---|---|---|
| A01 | 原决策时钟、共同收盘和原证券范围绑定 A，终点锁定 2031-11-28 | 任何新事实单开时钟 |
| A02 | 内容寻址归档、方法与签发输入 SHA、父子校验及独立复算 | 历史 A/B/C/D 维持原内容 |
| A03 | 逐年现金、债务、股数及新融资期间禁酌情回购验证 | 实际股权及命名融资原件仍待证 |
| A04 | 固定票息与压力隔离、按签发税盾及到期本金核算 | 合同级票息、税率及税盾资格未重认证 |
| A05 | 首次超限即停，M/E 结算为空，覆盖恢复及替代路径 | 可行账本不授予真实融资资格 |
| A06 | WC 存量、租赁、合同及 CapEx 防重复按签发口径逐项复算 | **PARTIAL**，取得适用原始分类与时点后复验 |
| A07 | 原逐股质量警示、权益和限定范围保留 | **PARTIAL**，复杂权益和必要原件的当前资格未全面重证 |
| A08 | 24 条公司三情景与 72 条共同压力，另有 META 两条独立替代 | 完整逐股联合轴仍待专业合同 |
| A09 | 108 组 T3 网格、32 项压力和 4 项反向 WACC；M/E 不混排 | **PARTIAL**，ROIC、Beta/ERP、税务等仍为签发条件代理 |
| A10 | 接受签发价格收据，固定终点 M/E 周年假设重估，Provider/LLM/L1 均为零 | **PARTIAL**，真实除息／登记／支付权利、变价条件适用性及真实 MCP 验收待完成 |
| A11 | 原程序和工程模型独立运行并对照，ARM64 本机逆序并发一致 | Linux CI 独立留证 |
| A12 | A/B 报告、方法/来源坐标和剩余门禁留档，无私人资产和生产授权 | 独立产品验收及生产放行分开 |

## 两轮评审及剩余门禁

| 评审 | 工程处置与仍待的证据 |
|---|---|
| R1-001 | 账本分离必要支出、专项资金与回购。D02 的 GOOG/META 法律权益及实际资本事件待证。 |
| R1-002 | 云厂商谨慎、基准、刚性及弹性路径隔离。CapEx 桶和条件容量维持代理。 |
| R1-003 | WC、税盾、债务和独立 EV 路径复跑。D03/D09 的分类、实际票息、经营税与独立回报参数待证。 |
| R1-004 | 静态适配、独立账本、融资停止和 BRK 函数局部 Decimal 精度。D10 的真实产品验收待做。 |
| R1-005 | BRK B2 保留票息及监管资本折价。D01 尚缺可分配资金与分部债务的证据。 |
| R1-006 | NVDA 负增长与 AI 压力独立。D04 最新完整窗口、担保及边际投资回报仍待认证。 |
| R1-007 | ANT 备考、期初合同与前置压力单列。D05 必须继续核实实际交割与付款依据。 |
| R1-008 | 共同冲击和恢复分开，已失败路径不复活。D07 的复杂权益跨价传导待签。 |
| R1-009 | M 主报告加 E 强制并列及 10% 依赖警示已实施。E 经济参数证据仍待认证。 |
| R1-010 | 原 10%、−10% 和 2pp 执行，5pp 不用于自动分档。D08 如需启用 5pp 须另行定界。 |
| R1-011 | TSLA 逐年资金成本及各情景隔离。D06 归母税后持股收益与扩展经济范围继续受限。 |
| R2-001 | ANT 名义承诺与折现负债分开，TSLA 逐年重估资金成本；NVDA 无新增借款时 M 可相同。 |
| R2-002 | ARM64 实际复跑、同机严格并发比对、数值绝对容差 1e-9，结构与资格精确匹配。 |
| D09 | 财务原件、WC 归类及适用复杂权益证据未全面重认证，由原 4.1 Owner 协助核验。 |
| D10 | T3 网格和 T5 共同压力有签发参数；全八股逐股联合敏感性没有完整签发轴及幅度。真实权益、变价适用性和固定终点 MCP 生产放行仍待。 |

专业裁决所需的最小输入为逐公司联合扰动轴、幅度、组合和资格语义，以及变价触发复杂交易工具重审的口径。取得适用的真实股息原件后，应核对宣告、除息、登记、支付及是否在价格中含权。任何一项未获定界时维持冻结或限定。现有价格重估实例为正式 Owner 的历史冻结收据，不代表新行情或生产 MCP。

## D10 独立产品回审增量

4.4 Chat 专业裁决允许 `S3_V11_JOINT_SENSITIVITY_V1` 和 GOOG/META 权益价格适用性检查，完整产品验收维持 PARTIAL。原 98 条路径和工件保留；本节替代原台账中 D10 联合参数待裁决的状态。

- [四轴调度](../../backend/services/s3_v11_joint/grid.py)复用 T1–T5 的签发经营、融资和经济结算。八股基准各 81 条，加 META 两独立替代各 81 条，共 **810**。A 为经营增长／利润率，B 为现金转化／资本需求，C 为融资／经济索偿，D 独立变动 M 经营终值倍数与 E 资本成本。三阶水平均为研究压力。无抽样、无概率、无跨公司同序号比较。
- 该计算在各组合重新执行逐年账本，保留首次融资失败和空结算。经济范围保持原方法。META 常规中性路径仍 N/F，TSLA E 缺失，ANT 备考独列，NVDA 原冻结警示和 MSFT／TSLA BOUNDED 维持。原 72 条共同宏观路径继续承担跨公司同条件比较。全部正式排名为空。
- 云厂商 B 轴只缩放经营资产 WC 存量，负债继续按原经营口径变动。META A 轴调整 FoA 并保持 RL 独立损失假设。BRK.B BHE 项目债和回购不嵌入新网格。ANT 前置规则保留合同库存，期内重叠与终点后其他合同 80% 分列。D 轴对经营终值及资本成本的方向同时施压，资产、负债、独立索偿在各渠道均保留原口径。
- [权益价格合同](../../backend/services/s3_v11_joint/price_scope.py)只提供诊断。累积偏离对最近一次完整权益资格的 A 工件计量，含等于 5%。GOOG 边界 258.818 / 286.062 USD；META 边界 597.512 / 660.408 USD。经过资格核验的转换、发行/远期/优先股支付、类别权益变化、回购/SBC 变化及新披露等事件，或属于同证券类别与合同窗口的价格上下限跨越，可独立触发重审。
- 同决策时钟、固定终点、相同新的上市股价和权益单位下，经济权益总额、初始持有人经济股数、每股终端财富任一变化至少 1%，年化回报变化至少 0.5pp，或资格／研究门槛变动，均须重审。市场收盘不会作为 VWAP。当前仅确切冻结收据返回 `FROZEN_RECEIPT_REPRICE`。所有变价持续拒绝，诊断状态分别为 `ECONOMIC_SCOPE_REVIEW_REQUIRED`、`ENTITLEMENT_EVIDENCE_INSUFFICIENT` 或 `PRICE_QUALIFICATION_INVALID`。`CONDITIONAL_PRICE_ONLY_REPRICE` 保留给 A07/A10/D09 和产品专项验收通过后的单独发布。
- 原 #167 的两个确切冻结工件可在本版重算。仅这两个内容地址有历史兼容入口，并重新校验完整结果、内容哈希与原始来源。其他方法漂移继续拒绝。

| 合同 | 本轮增量结果 |
|---|---|
| A01/A02 | D10 绑定原签发父工件及固定预测终点，新归档有独立方法指纹。原父子内容地址保留。 |
| A03/A04/A05 | 全组合融资、现金、股数、合同守恒与失败即停按已签发条件执行。原件和实际税务资格边界仍适用。 |
| A06/A07/A09、D09 | 维持原产品台账。适用财务与权益原件由 4.1 Owner 原合同协调。 |
| A08/D10 | 810 条及原 10 个中性路径接受独立参考核对，执行相同输入零 Provider、零估值 LLM、零完整 L1。 |
| A10 | 权益价格适用性诊断和实际 Level 0 冻结收据校验。真实分派与生产 MCP 重估另验。 |
| A11/A12 | 810 条逆序并发、独立参考和精确 HEAD 正式 CI。补充包保存完整工件及复算指令。 |

```sh
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-joint /path/to/original-parent/bundle.json /path/to/archive
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-joint-replay /path/to/d10/bundle.json
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-price-scope GOOG --frozen-receipt /path/to/v1.0/price/bundle.json
PYTHONPATH=. python scripts/s3_quality_valuation.py v11-price-scope META --proposed-input /path/to/owner-price-scope-receipt.json
```

D10 正式报告位于新工件的 `sources/s3-v11-d10-sensitivity.md`，每个公司的 M/E 有效数、参考现值和最明显条件单轴影响均可追溯至完整结构化路径。价格诊断不提起新研究或改写原工件。

### D10 最终定向补验

META A 轴 ±4pp 仅施加在预测 FoA 营收，RL 独立亏损和原 ELASTIC_RESPONSE 变换沿用签发口径。使用直接 FoA 公式核对 243 条 META 路径，并用旧工件比对影响范围与 10% 阈值变动。TSLA E 报告明确标为「未校准（限定经济范围）」。新 D10 工件独立冻结，旧工件按原版本保留。GOOG/META 价格适用性限定验收为 PASS_WITH_SCOPE，Level 1 继续关闭。

## 最终接线候选

原 `start_company_pool_research` 接受显式 `method: "v1.1"`、`scope: "explicit"` 及恰好签发八股：AAPL、GOOG（Class C）、MSFT、NVDA、META（Class A）、BRK.B、TSLA、ANT（Class A）。同一请求必须提供原 `purpose` 字段。它作为作业用途，签发报告与工件保持固定。缺省方法仍为 standard，professional 继续原入口。

原部署配置的私有 S3 归档根必须包含已验收的原 A 工件和签发价格收据，各占以原工件 ID 命名的目录并附原 sources、cards 及视图。无需额外的 Worker、工具或外部数据源。首次 start 按签发 A 复算；传已验证的 v1.1 根 `parent_artifact_id` 才可对签发报价执行固定终点重估。原 get 返回异步结果，原 read 从私有归档校验内容地址、方法、父子、视图和原价格收据。传输保留逐股三情景条件输入和 M/E 结果，完整年度和尾值账本保存在冻结工件。

A/B 研究基准为 2026-11-28 01:53:01.323224 UTC，重估子工件的收据时钟为 2026-11-28 02:25:06.359391 UTC。相同价格、固定终点，后者不能解释为变价验收。v1.1 有意拒绝客户端价格、源路径、时钟及参数。GOOG/META Level 1 关闭，缺证或校验失败时停止。真实分派须具备证券类别、除息、登记、实际支付及持有人资格，当前仅保留签发周年条件现金，实际权益 UNKNOWN。生产归档加载、正式真实价格变化和实际权益检验由产品及 PM5 单独验收。

## Gemini 最终报告差量

MCP 的 `conclusion` 由 [版本化阅读投影](../../backend/services/s3_v11_report.py) 输出。响应的
`professional_result.reading_view` 标识版本、原工件 ID、正文 SHA-256 和报告来源投影摘要。
归档中的原报告仍按原方法校验。新版正文对原工件只读，子工件的经营账本来自已核验父工件，
子结算按原时钟和固定终点呈现。D10 使用原签发父时点，联合敏感性与子结算区分。报告阅读不更新既有
工件、method fingerprint 或签发结果。[引用投影导出](../../scripts/s3_v11_report_reference.py)
校验原 v1.0 和 D10 内容地址，只保留公开研究卡、来源坐标及 D10 汇总。

| 评审 | 处置 |
|---|---|
| GEM-S3-001 | TSLA 旧扩展对新版扩展作差。旧主营单列。原结构化年化先作差，再舍入。 |
| GEM-S3-002 | 披露首次超限年份、需求、条件容量与缺口。保持签发停止规则。 |
| GEM-S3-003 | 披露 AAPL Y5–Y6 CapEx、增长／ROIC约束、WACC条件代理及原压力。 |
| GEM-S3-004 | 在现有 MCP 返回完整可独立阅读的确定性报告。 |
| GEM-S3-005 | 保留 META 独立替代及原共同压力适用边界。 |
| GEM-S3-006 | 披露 E 四类尾值方法，TSLA E 未校准单列。 |
| GEM-S3-007 | ANT 发行人新股与老股出售拆分，原质量卡未重认证。 |
| GEM-S3-008 | 显式融资容量检验与发行人条件诊断分开，同一输出标明 META:US Class A。 |

A01/A02/A08/A11/A12 增加原坐标、98 条及 D10 810 条数值不漂移验证、隔离 MCP 和报告交付收据。
A06/A07/A09/D09 继续 PARTIAL。A10 同价隔离验收有效，真实动态变价、持有人分派与生产 MCP 仍待适用验收。

阅读视图 `s3-v11.reading-view.gemini.v2` 补充账本期末现金、最低保留现金及估值超额现金的分别列示。
AAPL 谨慎为 448.02／35.00／413.02 十亿美元。每股终值、期间分派代理与期末财富读取当次签发结算，
父经营与子结算时钟仍分开。未完成路径不填期末现金。非经营权益调整与资本成本代理沿原签发参数或原桥列示。
真实分派继续 UNKNOWN。上一版阅读视图可用 `411fe79362c169fd341959366c3e54281f2d1896` 和其差量包复取，
历史内容地址、方法、父子工件及 D10 保持原版本。
