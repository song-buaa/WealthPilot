"""Synthetic receipts only. Exercise the real private-file reader and the bonus bridge."""
from decimal import Decimal as D
from hashlib import sha256
import json

import pytest

from backend.services.action import s2_personal_convert as case
from backend.services.action.s2_allocation import spot_without_bonus
from backend.services.action.s2_principal_only import PrincipalView, _PIN
from backend.services.action.spot_sizing import fingerprint


@pytest.fixture
def sample(tmp_path, monkeypatch):
    owner = [1, "test"]
    view = PrincipalView(D("10"), D(0), "P", D(".01"), _PIN)
    proofs = [dict(operation="SPOT_TO_UM", closing_at=8, after={"spot": ".02"})]
    leg = dict(asset="USDC", status="CONFIRMED", type="MAIN_FUNDING", tranId=1, timestamp=90000001, amount="5")
    pages = {"MAIN_FUNDING": [dict(total=1, rows=[leg])], "FUNDING_MAIN": [{"total": 0}]}
    source = dict(start=1, end=93000000, pages=pages)
    deal = dict(fromAsset="USDC", toAsset="USDT", orderStatus="SUCCESS", walletType="FUNDING",
                orderId=2, quoteId=3, createTime=90000002, fromAmount="5", toAmount="4")
    product = dict(asset="USDT", productId="P", autoSubscribe=False, collateralAmount="0",
                   cumulativeBonusRewards=".04", cumulativeRealTimeRewards=".1", cumulativeTotalRewards=".14")
    doc = dict(schema="wp.s2.personal-convert.v1", owner_digest=fingerprint(owner), start=1, cut=92000000,
               anchor=".01", prior=".02", prefund_digest=fingerprint(proofs[0]), movement=pages["MAIN_FUNDING"],
               page_digests={k: fingerprint(v) for k, v in pages.items()}, product=product.copy(),
               conversion=dict(startTime=89000000, endTime=92000000, moreData=False, list=[deal]),
               snapshots=[dict(at=100, spot=".02"), dict(at=86400100, spot=".03")],
               history={"history/rewardsRecord": [
                   dict(asset="USDT", productId="P", time=t, type="BONUS", rewards=".01")
                   for t in (2, 6, 101, 86400101)]},
               spot=[dict(asset="USDT", free="4.04", locked="0")],
               wallets=dict(Funding=[], Spot=[dict(asset="USDT", free="4.04", locked="0", freeze="0",
                                                    withdrawing="0")]))
    path = tmp_path / "s2-personal-convert-r07.json"
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT", str(tmp_path / "contract"))
    path.write_bytes(json.dumps(doc).encode())
    path.chmod(0o600)
    monkeypatch.setattr(case, "_SEAL", sha256(path.read_bytes()).hexdigest())
    return [owner, source, proofs, view, "4.04", product], path


def test_exact_no_credit_and_growing_bonus(sample):
    args, _ = sample
    for step in (D(0), D(".01")):
        args[4] = D("4.04")+step
        args[5].update(cumulativeBonusRewards=D(".04")+step, cumulativeTotalRewards=D(".14")+step)
        personal = case.exclusion(*args)
        assert personal == D(4)
        assert spot_without_bonus(args[3], args[4]-personal, args[5]) == 0


@pytest.mark.parametrize("failure", [
    "missing", "permissions", "tamper", "duplicate", "reverse", "owner", "shift", "prefund",
    "wrong_asset", "same_value_new_id", "counter", "extra", "short", "missing_page", "occupied",
])
def test_no_ordinary_flow_exception(sample, failure):
    args, path = sample
    owner, history, proofs, _, _, product = args
    pages = history["pages"]
    row = pages["MAIN_FUNDING"][0]["rows"][0]
    if failure == "missing":
        path.unlink()
    elif failure == "permissions":
        path.chmod(0o644)
    elif failure == "tamper":
        path.write_bytes(path.read_bytes()+b" ")
    elif failure == "duplicate":
        pages["MAIN_FUNDING"][0]["rows"].append(row.copy())
    elif failure == "reverse":
        pages["FUNDING_MAIN"] = [dict(total=1, rows=[row])]
    elif failure == "owner":
        owner[1] = "other"
    elif failure == "shift":
        history["end"] = 91000000
    elif failure == "prefund":
        proofs[0]["closing_at"] += 1
    elif failure == "wrong_asset":
        row["asset"] = "USDT"
    elif failure == "same_value_new_id":
        row["tranId"] += 1
    elif failure == "counter":
        product["cumulativeBonusRewards"] = ".03"
    elif failure == "extra":
        args[4] = "4.04000001"
    elif failure == "short":
        args[4] = "4.03999999"
    elif failure == "missing_page":
        del pages["FUNDING_MAIN"]
    elif failure == "occupied":
        product["collateralAmount"] = ".1"
    with pytest.raises((ValueError, RuntimeError, OSError)):
        case.exclusion(*args)
