"""No credential, execution interface or scheduler. Private evidence is synthetic."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from backend.services.action import m6_earn_runtime as earn, s2_continuation as link, independent_spot_risk
from backend.services.action.spot_sizing import fingerprint, canonical

PIN = "WEALTHPILOT_M6_EARN_CONTINUATION_SHA256"


def put(path, data):
    raw = canonical(data).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


@pytest.mark.parametrize("fault", [
    "ok", "pin", "deactivated", "revoked", "start", "expiry", "proof", "mode", "parent",
    "other", "cap", "old_sha", "other_case", "wrong_owner", "superseded", "expiry_type",
    "invalid_scope", "grant_changed", "missing_product", "wrong_release", "normal",
])
def test_earn_case_is_separate_and_does_not_edit_the_source(monkeypatch, tmp_path, fault):
    original = tmp_path/"m6-earn-authorization.json"
    case = tmp_path/"m6-earn-continuation.json"
    proof = tmp_path/"m6-earn-resumption.bin"
    ctx = dict(mode="POLICY_ACTIVE", status="ACTIVE",
               policy_reference={"bundle_sha256":link.ACTIVE, "scope":"portfolio:7"})
    spot = dict(authorization_ref="a"*64)
    data = dict(portfolio_id=7,account="123",enabled=True,mode="AUTO",sweep_all_idle=True,
                policy_ref=link.OLD,spot_authorization_ref=spot["authorization_ref"],
                approval_ref="owner-original",product="USDT001",not_before_ms=5,expires_at_ms=None)
    if fault=="normal":
        data["policy_ref"]=link.ACTIVE
    if fault=="mode":
        data["mode"]="TRIAL"
    if fault=="cap":
        data["max_transfer"]="0.1"
    if fault=="missing_product":
        data["product"]=""
    if fault=="old_sha":
        data["policy_ref"]="c"*64
    if fault=="parent":
        spot["authorization_ref"]="f"*64
    if fault=="invalid_scope":
        ctx["policy_reference"]["scope"]="portfolio:8"
    if fault=="superseded":
        ctx["policy_reference"]["bundle_sha256"]="7"*64
    before=put(original,data)
    archived=fingerprint(data)
    evidence=put(proof,{"reference":"reviewed-by-pm"})
    seal=dict(schema="wp.m6.earn.continuation.v1",owner=[7,"123"],enabled=True,
              source_sha256=before,authorization_ref=archived,spot_authorization_ref=spot["authorization_ref"],
              approval_ref=data["approval_ref"],old_bundle=link.OLD, active_bundle=link.ACTIVE,
              release_sha256="4"*64, pm_receipt_sha256=evidence, issued_at=100,expires_at=200)
    amendments={"deactivated":{"enabled":False},"start":{"issued_at":99},"expiry":{"expires_at":130},
                "expiry_type":{"expires_at":"200"},"other_case":{"approval_ref":"other-case"},
                "wrong_owner":{"owner":[7,"125"]},"wrong_release":{"release_sha256":"b"*64}}
    pin=put(case,seal|amendments.get(fault,{}))
    if fault=="grant_changed":
        original.write_bytes(original.read_bytes()+b" ")
    if fault=="proof":
        proof.write_bytes(b"edited")
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(tmp_path/"contract.json"))
    if fault not in {"pin","normal"}:
        monkeypatch.setenv(PIN,pin)
    monkeypatch.setattr(earn,"runtime_reader",lambda *args,**kwargs:None if fault=="revoked" else spot)
    monkeypatch.setattr(independent_spot_risk,"active_scope",lambda _: (ctx,SimpleNamespace(strategy_earn=True)))
    monkeypatch.setattr(link,"_release_pair",lambda *_:("4"*64,100))
    if fault in {"ok","normal"}:
        doc=earn.authority(7,"123",130)
        assert doc["digest"]==archived and doc["policy_ref"]==link.ACTIVE
        assert doc["spot"]==spot and doc["product"]==data["product"]
        assert earn.deadline(doc,999)==(999 if fault=="normal" else 200)
        if fault=="ok":
            with pytest.raises(ValueError):
                earn.authority(7,"123",200)
            monkeypatch.delenv(PIN)
            with pytest.raises(ValueError):
                earn.authority(7,"123",130)
        assert sha256(original.read_bytes()).hexdigest()==before
    else:
        with pytest.raises(ValueError):
            earn.authority(7,"456" if fault=="other" else "123",130)
