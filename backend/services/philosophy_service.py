"""Read the formally published philosophy through the existing Policy owner."""
from backend.services.investment_policy.consumers import policy_document
from backend.services.investment_policy.parser import PolicyError


def get_philosophy() -> dict:
    return policy_document("philosophy")


def save_philosophy(content: str) -> None:
    raise PolicyError("POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE")


def reset_philosophy() -> dict:
    raise PolicyError("POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE")
