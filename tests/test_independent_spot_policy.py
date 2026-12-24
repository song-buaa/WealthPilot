from types import SimpleNamespace
import pytest
from backend.services.investment_policy.independent_spot import EDITS, IndependentSpotStrategy, revised_policy, source_bound


def test_exact_amendment_and_legacy_contract():
    raw='\n'.join(f'### {section} Test only\n\n{before}\n' for section,(before,_) in EDITS.items()).encode()
    revised=revised_policy(raw)
    assert all(after.encode() in revised for _,after in EDITS.values())
    with pytest.raises(ValueError,match='PREDECESSOR_MISMATCH'):
        revised_policy(revised)
    absent=SimpleNamespace(contextual_clauses={},independent_spot_strategy=None)
    assert source_bound(absent) is absent
    clauses={key:SimpleNamespace(text=after) for key,(_,after) in EDITS.items()}
    active=SimpleNamespace(contextual_clauses=clauses,independent_spot_strategy=IndependentSpotStrategy())
    assert source_bound(active) is active
    with pytest.raises(ValueError,match='SOURCE_MISMATCH'):
        source_bound(SimpleNamespace(contextual_clauses=clauses,independent_spot_strategy=None))
