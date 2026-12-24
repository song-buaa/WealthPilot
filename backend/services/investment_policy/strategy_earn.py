"""Narrow policy permission; execution and accounting remain separately qualified."""
from typing import Literal

from .contracts import Contract
from .parser import Document, PolicyError
from hashlib import sha256

OLD_NOTICE = "本政策不授予稳定币Earn、DeFi借贷、链上RWA或其他稳定币收益产品的投资资格；如有需要另行研究及正式批准。"
NOTICE = (
    "仅允许独立获批策略预算内闲置USDT参与Binance Simple Earn USDT Flexible；合格本金占原策略预算，不占普通交易现金额度，不增加总预算，"
    "不归为无风险稳健资产或BTC实际敞口。普通交易现金原1%约束及其他风险规则不变；赎回实际到账并确认Spot free、归属及用途后，"
    "方可用于已批准交易。仍在原独立策略预算内的已核实结算现金继续适用该预算规则；转出该预算的闲置现金适用普通交易现金资格及原1%约束。资产、奖励及在途金额不得重复计量，证据不足保持UNKNOWN；"
    "须披露平台、脱锚及流动性风险。其他稳定币及收益产品仍未经授权；本条不授权实际申赎、划转、自动任务或交易。"
)


class StrategyEarn(Contract):
    contract: Literal["wp.policy.strategy-earn.v1"] = "wp.policy.strategy-earn.v1"
    asset: Literal["USDT"] = "USDT"
    venue: Literal["BINANCE"] = "BINANCE"
    product: Literal["SIMPLE_EARN_FLEXIBLE"] = "SIMPLE_EARN_FLEXIBLE"
    funding: Literal["INDEPENDENTLY_APPROVED_IDLE_STRATEGY_BUDGET"] = "INDEPENDENTLY_APPROVED_IDLE_STRATEGY_BUDGET"
    ordinary_cash_limit_unchanged: Literal[True] = True
    redemption_gate: Literal["CREDITED_SPOT_FREE_OWNERSHIP_PURPOSE_AND_CASH_QUALIFICATION"] = "CREDITED_SPOT_FREE_OWNERSHIP_PURPOSE_AND_CASH_QUALIFICATION"
    accounting: Literal["DEDUPLICATE_PRINCIPAL_REWARDS_TRANSIT_UNKNOWN_FAIL_CLOSED"] = "DEDUPLICATE_PRINCIPAL_REWARDS_TRANSIT_UNKNOWN_FAIL_CLOSED"
    stable_asset: Literal[False] = False
    btc_actual_exposure: Literal[False] = False
    execution_authorized: Literal[False] = False


def revised_policy(policy: bytes) -> bytes:
    document = Document(policy, sha256(policy).hexdigest(), "policy")
    if document.ref("5.1").text.count(OLD_NOTICE) != 1 or policy.count(OLD_NOTICE.encode()) != 1:
        raise PolicyError("STRATEGY_EARN_PREDECESSOR_MISMATCH")
    return policy.replace(OLD_NOTICE.encode(), NOTICE.encode(), 1)
