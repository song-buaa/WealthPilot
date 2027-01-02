"""Owner-specific synthetic principal and signed-wallet probes; no account requests."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.services.action import m6_capital, s2_settled_sleeves as gate
from backend.services.action.s2_execution import verify_transfer
from tests.test_s2_shared_r07 import OWNER


def proof(action, amount="4", ref="415", *, at=23):
    from decimal import Decimal as D
    before = dict(spot="12", um="24", earn="30")
    directions = dict(REDEEM=(1,0,-1), SUBSCRIBE=(-1,0,1),
                      SPOT_TO_UM=(-1,1,0), UM_TO_SPOT=(1,-1,0))
    after = {s:str(D(before[s])+D(amount)*k) for s,k in zip(before,directions[action])}
    raw = dict(asset="USDT", amount=amount)
    if action in ("REDEEM", "SUBSCRIBE"):
        raw.update(productId="USDT001", time=at)
    else:
        raw.update(type="MAIN_UMFUTURE" if action=="SPOT_TO_UM" else "UMFUTURE_MAIN",
                   timestamp=at, tranId=ref,status="CONFIRMED")
    receipt = dict(client_id="local-only", native_ref=ref, owner=OWNER, operation=action,
                   asset="USDT",status="SETTLED", history_complete=True,other_activity=False,
                   amount=amount,records=[raw],opening_at=at-2,closing_at=at+1,before=before,after=after)
    return dict(key="a"*64,action=action,native_ref=ref,claimed_at=at-1,
                intent=dict(amount=amount,product="USDT001"), proof=receipt)


def parts(legs, *, extra=None):
    pages = {k:[dict(total=0)] for k in gate.PREFUND_ROUTES}
    for item in [*legs,*(extra or [])]:
        native, = item["proof"]["records"]
        if "type" in native:
            body, = pages[native["type"]]
            body.setdefault("rows",[]).append(native.copy())
            body["total"] += 1
    return gate._fold(OWNER,legs,[dict(native_ref="999",closing_at=12)],[],set(),
                      SimpleNamespace(product="USDT001"),pages)


@pytest.mark.parametrize("leg",["SPOT_TO_UM","UM_TO_SPOT","SUBSCRIBE","REDEEM"])
def test_all_cash_deltas_hold(leg):
    before = proof("SPOT_TO_UM",ref="999",at=11)
    row = proof(leg)
    cash, original, _ = parts([row],extra=[before])
    assert len(original)==1 and original[0]["tranId"]=="999"
    assert sum(cash.values())==0
    assert cash["spot"]==(-4 if leg in ("SPOT_TO_UM","SUBSCRIBE")else 4)
    assert cash["um"]==(4 if leg=="SPOT_TO_UM" else -4 if leg=="UM_TO_SPOT" else 0)


@pytest.mark.parametrize("fault",["missing","second","duplicate","cross","product","unpaid","overlap","manual","unknown"])
def test_same_amount_cannot_mint(fault):
    anchor=proof("SPOT_TO_UM",ref="999",at=11)
    leg=proof("SPOT_TO_UM")
    legs=[leg]
    others=[anchor]
    if fault=="second":others.append(proof("SPOT_TO_UM",ref="550"))
    if fault=="duplicate":others.append(leg)
    if fault=="cross":leg["proof"]["owner"]=[0,"fixture-only"]
    if fault=="missing":leg["proof"]["records"][0].pop("type")
    if fault=="manual":leg["native_ref"]="999"
    if fault=="product":legs=[proof("REDEEM")]; legs[0]["intent"]["product"]="USDT003"
    if fault=="unpaid":leg["proof"]["after"]["um"]="24"
    if fault=="overlap":legs.append(proof("REDEEM",ref="500",at=24))
    if fault=="unknown":leg["proof"]["other_activity"]=True
    with pytest.raises((ValueError,LookupError)):
        parts(legs, extra=others)


def test_income_does_not_carry_new_external_principal():
    legs=[proof("SPOT_TO_UM"),proof("UM_TO_SPOT",at=45,ref="613")]
    fills=[dict(incomeType="REALIZED_PNL",time=3,asset="USDT",income="-0.1")]
    income=[dict(incomeType="TRANSFER",time=at,asset="USDT",income=value,tranId=ref)
            for at,value,ref in ((23,"4",415),(45,"-4",613))]
    assert gate.split_income(fills+income,legs,10)==fills
    for invalid in (income[:1],income*2,[income[0]|dict(income="-4"),income[1]],
                    [income[0]|dict(tranId=613),income[1]], [income[0]|dict(time=18),income[1]]):
        with pytest.raises(ValueError): gate.split_income(fills+invalid,legs,10)
