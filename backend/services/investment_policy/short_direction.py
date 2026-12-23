"""Conditionally admitted short direction, separate from long spot budgets."""
from typing import Literal
from .contracts import Contract
from .parser import PolicyError

NOTICE = (
    "加密货币及黄金允许建立空头经济敞口，方向不限于套期保值。具体标的、工具、账户、是否使用杠杆及倍数、额度和退出条件，由PO对具体方案独立明确批准。"
    "本条不预先批准任何具体工具、资金、杠杆、订单或自动交易；不得使用长期现货预算作为空头保证金，不改变长期现货无杠杆及无借币限制，不得新增消费信用贷用于BTC投资。"
)
EDITS = {
    "4.1": (("仅无杠杆现货经济敞口", "长期配置仅无杠杆现货经济敞口"),),
    "4.3": (
        ("ETH、SOL、BNB及其他加密货币不纳入主动投资范围", "ETH、SOL、BNB及其他加密货币不纳入长期主动配置范围；空头方向按第5.3节独立准入"),
        ("现阶段只允许无杠杆BTC现货投资", "长期配置和原现货策略只允许无杠杆BTC现货投资"),
    ),
    "5.3": (
        ("BTC投资现阶段禁止使用", "原BTC长期配置及现货策略禁止使用"),
        ("未批准的其他工具不取得交易资格。", "未批准的其他工具不取得交易资格。"+NOTICE),
        ("须独立专项研究和正式政策批准", "须独立专项研究和正式政策批准；加密货币及黄金空头方向按本节独立个案准入"),
    ),
    "6.2": (
        ("既有3%软预警和4%人工专项复核只依据", "独立空头风险不得抵消长期现货风险或占用原现货预算，具体空头风险额度与计算合同须单独批准。既有3%软预警和4%人工专项复核只依据"),
    ),
}


class ShortDirection(Contract):
    contract: Literal["wp.policy.short-direction.v1"] = "wp.policy.short-direction.v1"
    assets: tuple[Literal["CRYPTO"], Literal["GOLD"]] = ("CRYPTO", "GOLD")
    purpose: Literal["NOT_LIMITED_TO_HEDGING"] = "NOT_LIMITED_TO_HEDGING"
    individual_approval_required: Literal[True] = True
    tool_leverage_budget: Literal["PO_CASE_BY_CASE"] = "PO_CASE_BY_CASE"
    existing_btc_governance_scope: Literal["LONG_SPOT_AND_ORIGINAL_SPOT_STRATEGY"] = "LONG_SPOT_AND_ORIGINAL_SPOT_STRATEGY"
    long_spot_budget_available: Literal[False] = False
    execution_authorized: Literal[False] = False


def revised_policy(policy: bytes) -> bytes:
    from .parser import Document
    from hashlib import sha256

    doc = Document(policy, sha256(policy).hexdigest(), "policy")
    for section, edits in EDITS.items():
        original = doc.ref(section).text
        for before, after in edits:
            if original.count(before) != 1 or policy.count(before.encode()) != 1:
                raise PolicyError("SHORT_SCOPE_PREDECESSOR_MISMATCH")
            policy = policy.replace(before.encode(), after.encode(), 1)
    return policy


def short_eligibility(direction, *, asset, identity_verified, individual_approval_verified=False):
    if not identity_verified:
        status = "UNKNOWN"
    elif direction is None or asset not in direction.assets:
        status = "NOT_ELIGIBLE"
    elif not individual_approval_verified:
        status = "INDIVIDUAL_APPROVAL_REQUIRED"
    else:
        status = "INDIVIDUALLY_APPROVED_DIRECTION_REQUIRES_EXECUTION_GATES"
    return {"status": status, "execution_authorized": False}
