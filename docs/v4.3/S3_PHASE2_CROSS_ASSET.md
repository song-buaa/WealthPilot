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
- Phase 1 历史父子与 D10 引用沿原归档。历史数据、Professional 原终点的 Owner 资格以及当次五年严格区分。只有已验证同一 Policy 范围与时效的原父工件可重估。v1.1 的 GOOG/META 复杂权益门禁维持。缺有效原档的生产主机在卡中明示。
- LI 与 PDD 调原官方财务、Evidence、Financial Research 和 4.2 估值绑定。LI 的当前上市权益不足时保留原反推/拒绝。PDD 当前主结果只允许完整 Owner Cash，不使用 EPS/PE 填空。
- 美团的本期 HKEX 分部事实、可归属现金与经济股权桥尚未接到生产研究输入，保留 UNKNOWN 并标识内部接线缺口。生产历史风险序列适配尚未完成，明确保留状态。历史静态模型不可晋升当前结果。需要 4.1/4.2 对当前来源和资产资格定向协作。黄金仍为归一化实际购买力场景。
- 原归档已验证完整 bundle、来源和视图哈希。方法相同时重新运行纯计算进行对照，漂移时原结果完整性与复算资格分开报告。读回不获取报价、Policy 或模型。调用次数标明已测的 owner 批次数和直连公开端点请求。原 QuoteService 及财务 Owner 未返回底层准确 HTTP 总次数，该项保留 UNKNOWN。L1/PEER 与模型调用为零。

## 验证边界

本轮按 Round 3.1 同输入精确比对六个原函数，原 2,712 独立检查及 12 原定向检查可独立复跑。新测试覆盖范围、动态价格及YTM、源拒绝、政策变化、存档复算和19卡。上线、实际客户端发现及组合评估 Chat 真实自然语言调用分别取证。保持 Research Only。
