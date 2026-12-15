# S3 Phase 2｜ACTIVE 政策范围跨资产研究

4.4 牵头实现。4.0 复核公共 MCP 合同，PM7 协调受保护集成，4.5 验收实际自然语言消费。本文件记录代码和证据范围。离线 Round 3.1 Gemini 复评为 86.85/100，研究包 PASS_WITH_SCOPE。此结论不代表生产应用已通过。 [PM7 状态纠正](https://github.com/song-buaa/WealthPilot/issues/119#issuecomment-7505651749)

## 原 MCP 调用

```json
{
  "request_id": "phase2-test-a-unique-id",
  "request": {
    "method": "phase2",
    "scope": "active_cross_asset",
    "purpose": "开展当前跨资产相对投资价值研究"
  }
}
```

保持原 start → get → read。只在用户明确启动新研究时调用 start，保留原 job ID，不自动重新启动失败、超时或过期的研究。请求不得提供证券列表、历史父工件或时钟。先核对当次 ACTIVE Policy，再取证，再重核 ACTIVE 和冻结当次时钟。研究范围变化到未支持的规则时直接拒绝。19 张卡和完整文本在原读回内返回，客户端核对 `report_card_count` 与 UTF-8 `report_sha256`。Job 仍使用原进程内去重与处理预算。

## 方法和依据

- 生产代码复用 Round 3.1 的现金留存、共同 IB01 再投资、逐期久期、费用和条件压力公式。版本化参数仅包含审批通过的情景假设及日期明确的 QQQ 净分派基点。当前市场报价、YTM、久期、现金率等从新输入绑定。无合格 IB01 时，再投资保持 UNKNOWN。VOO/SPMO 分派定义保留条件假设及毛额敏感性。
- 4.1 QuoteService 提供已完成的收盘价、会话、时间精度和上市单位。#210 提供基金资料。BTC 使用研究原 Coinbase USD 日线，保持完整 UTC 桶。两只短债读取原 iShares 官方事实表，绑定 ISIN、累积份额、币种、费率、日期、久期和收益率，只读原站且复用既有 PDF 依赖。原 PDF 与 Coinbase 记录哈希随冻结工件。不会用 GLDM 价格冒充黄金现货。
- Phase 1 历史父子与 D10 引用沿原归档。历史数据、Professional 原终点的 Owner 资格以及当次五年严格区分。最近归档中，只有已验证且 Policy 范围相同、逐股研究档案仍适用的原 Professional 父工件可重估。无合格父工件时经原 Owner 重新认证。近期重认证收据仅作为独立参考。重认证和原终点重估分别展示工件、方法、时点和逐股范围。v1.1 的 GOOG/META 复杂权益门禁维持。缺有效原档的生产主机在卡中明示。
- LI 与 PDD 调原官方财务、Evidence、Financial Research 和 4.2 估值绑定。LI 的当前上市权益不足时保留原反推/拒绝。PDD 当前主结果只允许完整 Owner Cash，不使用 EPS/PE 填空。
- 美团的本期 HKEX 分部事实、可归属现金与经济股权桥尚未接到生产研究输入，保留 UNKNOWN 并标识内部接线缺口。保留原美团静态现金桥的历史资格和来源。历史风险使用 4.1 行情 Owner 按周计算代表标的的 3/5 年波动、回撤和共同周相关性。供应商复权收盘与累积型基金市价代理分别注明，缺失周不填补。历史静态模型不可晋升当前结果。需要 4.1/4.2 对当前来源和资产资格定向协作。黄金仍为归一化实际购买力场景。
- 原归档已验证完整 bundle、来源和视图哈希。方法相同时重新运行纯计算进行对照，漂移时原结果完整性与复算资格分开报告。读回不获取报价、Policy 或模型。调用次数标明已测的 owner 批次数和直连公开端点请求。原 QuoteService 及财务 Owner 未返回底层准确 HTTP 总次数，该项保留 UNKNOWN。L1/PEER 与模型调用为零。

## 验证边界

本轮按 Round 3.1 同输入精确比对六个原函数，原 2,712 独立检查及 12 原定向检查可独立复跑。新测试覆盖范围、动态价格及YTM、源拒绝、政策变化、Professional时钟和独立期限、历史周缺口、存档复算和19卡。五组比较在报告和机器结果并列保留。上线、实际客户端发现及组合评估 Chat 真实自然语言调用分别取证。保持 Research Only。

### V1.2 历史日线资格
按当次已核政策研究池 quote_symbol 去重，原八序列优先，再 NVDA 及其余可用美国上市单位。沿用原 20 秒请求预算、四线程和 4.1 日线缓存。美国用供应商复权收盘，伦敦仅原两只累积基金 USD 市价代理。GLDM 代表载体，LI 代表美国 ADS。未接合格 HKD 历史汇率与 BTC 日历的路径不尝试。history_owner_calls 计调用尝试，含缓存，不等同网络次数。
新卡 history_qualification 区分 NOT_ATTEMPTED、UNAVAILABLE、PARTIAL、QUALIFIED。覆盖只指历史周统计，仍需看各窗起止与实际连续周数，未补齐缺失周，不赋予前瞻估值资格。旧工件不补造尝试状态，保留原报告和哈希。方法文件变化时沿用原完整性与方法漂移提示，复算须原版本。

### V1.3 原生资格阅读视图

沿 [#231 统一台账](https://github.com/song-buaa/WealthPilot/issues/231#issuecomment-7726670023)，4.5 牵头消费，4.4 负责专业投影。原生卡片快照只保留部分字段。start 和 read 在原有 native_qualification_view 下增加 s3.native-layers.v1 阅读字段，研究报告、决策时钟、历史工件、方法哈希及计算结果不变。get 沿用同一任务结果。

- 仅从本次已验证引用定位同一私有归档，核对内容地址、结果摘要、方法、时钟、政策及父子关系。FROZEN_PAYLOAD_HASH_MATCH 表示引用内容匹配，不等于重新认证财务原件。可选的 SEC 索引事件按原清单和索引哈希验证，只用作申报线索。
- original_professional 保存原判断、未决证据、恢复条件、方法限制及财季。missing_flow_or_eps_periods 是原始覆盖提示，不能替代 missing_eps_periods 或最终经营桥状态。同季多个来源不累加 EPS。
- fixed_endpoint 仅对应实际重估子件。未重估时为 null，原本无情景的标的不可解读为本次重新评估。common_five_year 单列直接美股仍未取得的共同数值比较资格。外层 scope 保持原生摘要值，reasons 和 recovery 汇总相关线索，具体时点及原因以各层为准。
- 引用缺失、错父件、跨政策、旧版验证不足或时钟冲突时仅返回 NATIVE_SUMMARY_ONLY，未绑定层为 null。不得补跑研究、推定 FULL 或替换历史报告。
