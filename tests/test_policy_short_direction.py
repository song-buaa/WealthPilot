from backend.services.investment_policy.short_direction import ShortDirection, short_eligibility
from backend.services.investment_policy.btc_governance import eligibility


def test_short_direction_requires_individual_decision():
    direction = ShortDirection()
    for asset in ("CRYPTO", "GOLD"):
        assert short_eligibility(direction, asset=asset, identity_verified=True)["status"] == "INDIVIDUAL_APPROVAL_REQUIRED"
        assert short_eligibility(direction, asset=asset, identity_verified=True, individual_approval_verified=True)["execution_authorized"] is False
    assert short_eligibility(direction, asset="EQUITY", identity_verified=True)["status"] == "NOT_ELIGIBLE"
    assert short_eligibility(None, asset="CRYPTO", identity_verified=True)["status"] == "NOT_ELIGIBLE"
    assert eligibility(asset="BTC", instrument="PERPETUAL", purpose="INVESTMENT", identity_verified=True, new_consumer_credit=False)["status"] == "HARD_BLOCK"
    assert eligibility(asset="BTC", instrument="UNLEVERAGED_SPOT", purpose="INVESTMENT", identity_verified=True, new_consumer_credit=False)["status"] == "POLICY_ELIGIBLE"
