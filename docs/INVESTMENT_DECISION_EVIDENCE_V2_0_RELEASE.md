# 投资辅助决策证据方法 v2.0 签发记录

2026-12-05（北京时间）完成正式签发。[PO 内容批准与 PM7 治理台账](https://github.com/song-buaa/WealthPilot/issues/119#issuecomment-7433128140)记录确切批准候选。4.4 为专业方法 Owner，4.5 为工程实施 Owner，PM7 负责协调公共合同复核与生产发布。生产激活以实际发布回执为准。

| 工件 | SHA256 |
| --- | --- |
| [批准原件](archive/WealthPilot_Investment_Decision_Evidence_v2.0_DRAFT.md)（33068 字节） | `83788cb9604f685e117fb956663d35c1e2b33d9a889bd8e4409d53999340f9dd` |
| [正式签发原文](../backend/services/investment_policy/methods/investment_execution_timing.v2.0.md) | `992714a956fd271b6b40b979c880771900ca1eadebe34e6034525d5522da704d` |
| [历史 v1.1](../backend/services/investment_policy/methods/investment_execution_timing.v1.1.md) | `389c73721244116ce53792d85edb6ea790db191aa7a7f88f8a8e91bbe3d1a0d1` |
| [历史 v1.0](../backend/services/investment_policy/methods/investment_execution_timing.v1.md) | `0a804df71a22ac21a383bbcb1f7831d46da11092bab41785abb17084f1c58961` |

差量仅涉及签发表头、批准引用及第六章发布治理。第一至第五章和第七章逐字节一致。交接 ZIP 校验值为 `c4aa591ec0b710989ac77fc8d447813f8422c4cef56f9f93217dd9dcae513018`，CRC 与清单 3/3 校验通过。

## 候选至签发完整差量

```diff
--- WealthPilot_Investment_Decision_Evidence_v2.0_DRAFT.md
+++ investment_execution_timing.v2.0.md
@@ -5,2 +5,2 @@
-| 方法标识（候选） | `investment_execution_timing.v2.0` |
-| 状态 | DRAFT / PENDING_PO_APPROVAL |
+| 方法标识 | `investment_execution_timing.v2.0` |
+| 状态 | PO_APPROVED / SIGNED |
@@ -8 +8,2 @@
-| 候选日期 | 2026-12-05 |
+| 签发日期 | 2026-12-05（北京时间） |
+| 批准依据 | [PO 内容批准及 PM7 核验台账](https://github.com/song-buaa/WealthPilot/issues/119#issuecomment-7433128140) |
@@ -270 +271 @@
-本候选拟在正式批准和发布后成为唯一现役辅助决策方法，完整替代 v1.1 的现役消费地位。历史 v1.0/v1.1 及其原始字节、指纹、报告和研究工件保持不变；本次已认可的独立辅助证据 v1.0 研究稿只作为融合输入，不单独发布或形成第二个现役权威。
+本方法已获 PO 批准并正式签发。经正式生产发布切换后，成为唯一现役辅助决策方法，完整替代 v1.1 的现役消费地位。历史 v1.0/v1.1 及其原始字节、指纹、报告和研究工件保持不变；本次已认可的独立辅助证据 v1.0 研究稿只作为融合输入，不单独发布或形成第二个现役权威。
@@ -280 +281 @@
-方法内容批准、正式签发、集成发布及交易授权分别治理。本候选未获 v2.0 确切原文批准，现役仍为 v1.1；不因候选生成触发生产变更。
+方法内容批准、正式签发、集成发布及交易授权分别治理。PO 已批准 v2.0 确切候选原文，本文件已正式签发。生产切换前 v1.1 仍为现役，实际激活以正式生产发布回执为准。
```
