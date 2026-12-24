"""Independently approved unleveraged Spot execution scope; no strategy or order approval."""
from typing import Literal
from hashlib import sha256
from .contracts import Contract
from .parser import Document, PolicyError

EDITS = {
    '4.3': ('当前没有任何具体量化策略或独立实盘资金预算获得批准；研究、模拟及Shadow不是实盘授权。', '正式政策正文不直接授予任何具体量化策略或独立实盘资金预算；具体方案及其授权状态以独立明确的批准记录为准。研究、模拟及Shadow不是实盘授权。'),
    '5.1': ('策略安排若与既有现金约束不兼容，须另行提出政策审批，不默认豁免。', '经Product Owner独立明确批准的无杠杆现货量化策略，其专属已核实结算现金可在该独立策略预算内保留和周转，不占用普通投资账户临时现金1%限额。原非策略资金现金约束不变。策略现金保持真实资产分类和统计纳入规则，并占用该策略预算及共享潜在BTC敞口，不重复计资；暂时空仓不强制转出或申购收益产品。'),
    '6.2': ('不能以不合格分母生成正式风险结论。', '不能以不合格分母生成正式风险结论。对于已由Product Owner独立明确批准的个人小资金无杠杆现货量化策略，组合分母或整体风险证据暂缺时，整体风险状态保留UNKNOWN，允许在指定账户、实际已结算且归属核实的独立策略预算和已验证的策略自有现货持仓范围内按获批规则运行；这是明确的执行资格例外，不视为共享BTC风险预算已通过，不增加其他账户或非策略资金的授权。已证实整体风险超出原限制，或已知证据足以证明新增交易将触发原限制时，停止新增BTC风险；相应策略可出售自有BTC降险。整体数据恢复资格后，新增BTC风险重新受原共享预算与风险规则约束。'),
    '9.3': ('策略通过不代表任何订单已授权，不自动提高BTC配置、不启用生产交易。', '研究或策略评估通过不代表任何订单已授权，不自动提高BTC配置、不启用生产交易。Product Owner可以对指定策略、账户、资金规则及执行方法独立明确授予可撤销的持续自动执行权限；仅当真实策略信号、授权、资金所有权、结算事实、订单身份及适用风险边界全部满足时，程序可按批准范围自动执行，不逐笔重复批准。'),
}


class IndependentSpotStrategy(Contract):
    contract: Literal["wp.policy.independent-spot.v1"] = "wp.policy.independent-spot.v1"
    separately_approved_authority_required: Literal[True] = True
    scope: Literal["DESIGNATED_UNLEVERAGED_SPOT_ACCOUNT_AND_SETTLED_OWNED_BUDGET"] = "DESIGNATED_UNLEVERAGED_SPOT_ACCOUNT_AND_SETTLED_OWNED_BUDGET"
    ordinary_cash_limit_applies_to_strategy_cash: Literal[False] = False
    aggregate_unknown_local_execution: Literal[True] = True
    known_risk_violation_blocks_new_exposure: Literal[True] = True
    existing_aggregate_risk_rules_retained: Literal[True] = True
    execution_authorized: Literal[False] = False


def revised_policy(policy: bytes) -> bytes:
    doc=Document(policy,sha256(policy).hexdigest(),"policy")
    for section,(before,after) in EDITS.items():
        if doc.ref(section).text.count(before)!=1 or policy.count(before.encode())!=1:
            raise PolicyError("INDEPENDENT_SPOT_PREDECESSOR_MISMATCH")
        policy=policy.replace(before.encode(),after.encode(),1)
    return policy


def source_bound(snapshot):
    present=[section in snapshot.contextual_clauses and after in snapshot.contextual_clauses[section].text
             for section,(_,after) in EDITS.items()]
    declared=getattr(snapshot,"independent_spot_strategy",None) is not None
    if any(present)!=declared or (declared and not all(present)):
        raise ValueError("INDEPENDENT_SPOT_SOURCE_MISMATCH")
    return snapshot
