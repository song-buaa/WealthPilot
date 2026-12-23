from hashlib import sha256

import pytest

from backend.services.investment_policy.btc_governance import eligibility
from backend.services.investment_policy.parser import PolicyError
from backend.services.investment_policy.strategy_earn import NOTICE, OLD_NOTICE, StrategyEarn, revised_policy


def test_exact_earn_scope_replaces_only_existing_prohibition():
    original = ("# Policy\n\n## 5.资金\n\n### 5.1 现金\n\n" + OLD_NOTICE + "\n\n### 5.2 其他\n\n不变\n").encode()
    revised = revised_policy(original)
    assert revised == original.replace(OLD_NOTICE.encode(), NOTICE.encode())
    assert sha256(revised).digest() != sha256(original).digest()
    with pytest.raises(PolicyError):
        revised_policy(revised)
    with pytest.raises(PolicyError):
        revised_policy(original + OLD_NOTICE.encode())


def test_earn_contract_does_not_authorize_execution_or_generic_yield():
    scope = StrategyEarn()
    assert scope.execution_authorized is False
    assert scope.ordinary_cash_limit_unchanged is True
    assert scope.stable_asset is False and scope.btc_actual_exposure is False
    for asset in ("USDT", "OTHER_STABLECOIN"):
        assert eligibility(asset=asset, instrument="YIELD", purpose="INVESTMENT", identity_verified=True)["status"] == "NOT_AUTHORIZED"
    for change in ({"asset": "USDC"}, {"product": "LOCKED"}, {"execution_authorized": True}):
        with pytest.raises(ValueError):
            StrategyEarn(**change)
