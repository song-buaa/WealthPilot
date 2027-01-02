from hashlib import sha256
from types import SimpleNamespace

import pytest

from backend.services.action import s2_continuation as bridge, s2_readiness, s2_runtime
from backend.services.action.s2_astar import (
    METHOD, POOL, MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS, case_authority,
)
from backend.services.action.spot_sizing import canonical
from backend.services.investment_policy.short_direction import ShortDirection
from tests.test_s2_closed_review import joint_material
from tests.test_s8_s2_astar import T, NOW, OWNER


def seal(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


@pytest.mark.parametrize("fault", [
    "valid", "without_pin", "swapped", "after", "before", "revoked", "region",
    "unrelated", "changed_doc", "higher", "enabled_int", "no_pm", "stale", "dual",
    "wrong_account", "wrong_release", "recaptured", "no_funding", "moved", "expired_scope",
])
def test_continuation(tmp_path, monkeypatch, fault):
    context = dict(mode="POLICY_ACTIVE", status="ACTIVE",
                   policy_reference=dict(scope=f"portfolio:{OWNER[0]}", bundle_sha256=bridge.ACTIVE))
    auth = dict(schema="wp.s2.astar.v1", account=OWNER[1], portfolio_id=OWNER[0], method=METHOD,
                policy_ref=bridge.OLD, symbols=sorted(a+"USDT" for a in POOL), strategy="S2",
                instrument="USDT_PERPETUAL", margin="ISOLATED", leverage=1, side="SHORT",
                source=MANUAL_PREFUND_SOURCE, enabled=True, operations=list(ORDER_OPERATIONS),
                approved_at=T-1, expires_at=NOW+90000, approval_ref="pm-po-sha256:"+"b"*64,
                cap_usdt="106" if fault=="higher" else "105", funding_mode=MANUAL_PREFUND)
    if fault=="dual":
        auth["budget_basis"]="QUALIFIED_SHARED_SETTLED_USDT"
    if fault=="no_funding":
        auth.pop("funding_mode")
    if fault=="unrelated":
        auth["policy_ref"]="e"*64
    if fault=="moved":
        context["policy_reference"]["bundle_sha256"]="c"*64
    base = s2_runtime.read_authority
    native, signed = joint_material(tmp_path, monkeypatch, "stale" if fault=="expired_scope" else "", auth)
    monkeypatch.setattr(s2_runtime,"read_authority",base)
    private = tmp_path/"s2-astar-authorization.json"
    record = tmp_path/"s2-astar-continuation.json"
    digest = seal(private, canonical(auth).encode())
    pm = tmp_path/"s2-astar-resumption.bin"
    proof = seal(pm, b"reviewed private fixture")
    envelope = dict(schema="wp.s2.astar.continuation.v1", owner=OWNER, enabled=True,
                    authorization_ref=signed["authorization_ref"], source_sha256=digest,
                    scope_sha256=sha256((tmp_path/"s2-product-scope.json").read_bytes()).hexdigest(),
                    approval_ref=auth["approval_ref"], old_bundle=bridge.OLD, active_bundle=bridge.ACTIVE,
                    pm_receipt_sha256=proof, release_sha256="d"*64, issued_at=NOW-1,
                    expires_at=auth["expires_at"])
    changes = dict(after={"expires_at":NOW}, before={"issued_at":NOW+1}, revoked={"enabled":False},
                   enabled_int={"enabled":1}, wrong_account={"owner":[OWNER[0],"888"]},
                   wrong_release={"release_sha256":"b"*64}, region={"scope_sha256":"b"*64},
                   recaptured={"issued_at":T})
    data = canonical(envelope|changes.get(fault,{})).encode()
    pin = seal(record,data)
    if fault!="without_pin":
        monkeypatch.setenv("WEALTHPILOT_S2_CONTINUATION_SHA256",pin)
    if fault=="no_pm":
        pm.unlink()
    if fault=="changed_doc":
        seal(private,private.read_bytes()+b" ")
    if fault=="swapped":
        seal(record,data+b" ")
    if fault=="stale":
        record.chmod(0o644)
    monkeypatch.setattr(bridge, "_release_pair",lambda *_: ("d"*64,T+500))
    def read(pid, account, now):
        return case_authority(tmp_path,portfolio_id=pid, account=account, now=now,
                              policy=(context, SimpleNamespace(short_direction=ShortDirection())))
    monkeypatch.setattr(s2_runtime,"read_authority",read)
    if fault=="valid":
        current = read(*OWNER,NOW)
        assert current == signed | {"policy_ref":bridge.ACTIVE}
        assert s2_readiness.region_original(OWNER,NOW) == native
        from backend.services.action.s2_wallet_roll import _scope
        from backend.services.action.s2_native_reader import quant_transfer_bit
        rights = dict(enableReading=True, enableFutures=True, enableSpotAndMarginTrading=True,
                      permitsUniversalTransfer=True, enableWithdrawals=False, enableInternalTransfer=False,
                      ipRestrict=False)
        assert quant_transfer_bit(rights, OWNER, current, NOW) is True
        assert _scope(OWNER, NOW, current) != _scope(OWNER, NOW, signed)
        with pytest.raises(ValueError):
            _scope(OWNER, NOW, current | {"cap_usdt": "104"})
        with pytest.raises(ValueError):
            quant_transfer_bit(rights, OWNER, signed, NOW)
        assert read(*OWNER,auth["expires_at"]) is None
        pm.unlink()
        with pytest.raises(OSError):
            read(*OWNER,NOW)
    else:
        try:
            assert read(*OWNER,NOW) is None
        except (OSError, ValueError):
            pass


@pytest.mark.parametrize("change",["ok","later","modified","wrong_scope","revoked","direction","earn",
                                    "rollback","approval","head","action","other_portfolio"])
def test_release_contract(monkeypatch, change):
    from datetime import datetime, timezone
    from unittest.mock import MagicMock
    from backend.services.investment_policy.contracts import digest

    now=datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat()
    scope="portfolio:7"
    snapshot=dict(short_direction={"pool":["BTC"]},strategy_earn={"idle":True})
    old=dict(scope=scope,bundle_id="old",snapshot=snapshot)
    new=dict(scope=scope,bundle_id="new",snapshot=snapshot.copy())
    if change=="direction":
        new["snapshot"]["short_direction"]={"pool":["XLM"]}
    if change=="earn":
        new["snapshot"]["strategy_earn"]={"idle":False}
    monkeypatch.setattr(bridge,"OLD",digest(old))
    monkeypatch.setattr(bridge,"ACTIVE",digest(new))
    def row(bundle,seq):
        return dict(sequence=seq,bundle_id=bundle["bundle_id"],scope=scope,
                    action="RELEASE",environment="PRODUCTION",synthetic=False,
                    predecessor_sequence=seq-1,bundle_sha256=digest(bundle),
                    effective_at=now,request_sha256="b"*64)
    rows=[row(new,13),row(old,12)]+[None]*11
    effective = dict(policy_reference=dict(bundle_sha256=digest(new)),snapshot=new["snapshot"],
                     release=dict(request_sha256="b"*64,verified_release_approval=dict(operation="PUBLISH_L2")))
    if change=="later":rows.append(None)
    if change=="modified":old["snapshot"]={}
    if change=="wrong_scope":rows[1]["scope"]="portfolio:1"
    if change=="rollback":rows[0]["action"]="ROLLBACK"
    if change=="revoked":rows[0]["synthetic"]=True
    if change=="head":effective["release"]["request_sha256"]="c"*64
    if change=="action":effective["release"]["verified_release_approval"]["operation"]="ROLLBACK"
    if change=="other_portfolio":scope="portfolio:8"
    store=MagicMock()
    store._read=lambda row:row
    store._bundle=lambda db,scope,name: {"old":old,"new":new}[name]
    db=store.connection.return_value.__enter__.return_value
    def query(sql,args):
        assert sql.startswith("SELECT ") and args[0]==scope
        events=[] if change=="approval" else [dict(state="APPROVED",approval_ref="ref",recorded_at=now)]
        return SimpleNamespace(fetchall=lambda:rows if "policy_releases" in sql else events)
    db.execute.side_effect=query
    monkeypatch.setattr(bridge,"configured_store",lambda *args,**kwargs:store)
    monkeypatch.setenv("WEALTHPILOT_POLICY_DB_PATH","offline")
    monkeypatch.setenv("WEALTHPILOT_POLICY_SHARED_CONTRACT","offline")
    calls=[]
    monkeypatch.setattr(bridge,"verify_formal_release",lambda store,db,b,r:calls.append(b["bundle_id"]))
    if change=="ok":
        assert bridge._release_pair(scope,effective)==(digest(rows[0]),NOW)
        assert calls==["new","old"]
    else:
        with pytest.raises(ValueError):
            bridge._release_pair(scope,effective)
