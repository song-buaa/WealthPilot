"""ETF eligibility, frozen policy releases and allocation on isolated inputs."""
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from backend.services.investment_policy import config_cli, runtime
from backend.services.investment_policy.configuration import from_snapshot
from backend.services.investment_policy.contracts import digest, parse_snapshot
from backend.services.investment_policy.evaluation import budget_preview
from backend.services.investment_policy.external_content import content_only
from backend.services.investment_policy.fast_release import preview, preview_content, publish
from backend.services.investment_policy.parser import Document, PolicyError
from backend.services.investment_policy.store import utc_now
from tests.test_b3_allocation import b3, client, read, source  # noqa: F401
from tests.test_policy_config_fast_release import (
    CODE, SCOPE, candidate_checks, isolated, policy_mcp, run_publish, sign,
)
from tests.test_policy_fast_release_v11 import current, raw_active, run
from tests.test_policy_publisher import approval, installation


def owner_fixtures():
    defaults = dict(issuer_name="The Vanguard Group, Inc.", listing_market="NYSE_ARCA", currency="USD",
                    vehicle="ETF", asset_capability="US_EQUITY_ETF",
                    valid_from=(date.today()-timedelta(days=30)).isoformat(),
                    valid_until=(date.today()+timedelta(days=120)).isoformat())
    return [defaults | dict(symbol=symbol+":US", product_name=name, cusip=cusip, isin=isin,
                            evidence_url=f"https://fund-docs.vanguard.com/{factsheet}.pdf",
                            evidence_sha256=proof, identity_filing_url=filing)
            for symbol,name,cusip,isin,factsheet,proof,filing in [
        ("VOO","Vanguard S&P 500 ETF","922908363","US9229083632","F0968",
         "e96f5ad4c4aee46c64a609ff3fcab58e246e9e6b94f49b4986cb808b5ee82286",
         "https://www.sec.gov/Archives/edgar/data/1415726/000089418926028305/xslFormNPORT-P_X01/primary_doc.xml"),
        ("VTI","Vanguard Total Stock Market ETF","922908769","US9229087690","F0970",
         "0023c21e81aae5578890497e997e1f1c4bc3362b308567cac56c217c82bfa1f0",
         "https://www.sec.gov/Archives/edgar/data/1103243/000110324326000024/xslFormNPORT-P_X01/primary_doc.xml"),
    ]]


def replace(publisher, trust, old, new):
    conf = from_snapshot(parse_snapshot(current(publisher)["snapshot"])).model_dump(mode="json")
    conf["etf_internal"][new] = conf["etf_internal"].pop(old)
    return preview(publisher,SCOPE,conf,trust["listings"],code_sha=CODE,etf_listings=trust["etf_listings"])


def seed_frozen_v4(isolated, tmp_path):
    archive = os.getenv("WP_ETF_FROZEN_V4")
    if not archive:
        return
    publisher, originals, _, _, _ = isolated
    originals_p = Path(archive)
    paths = {"philosophy":next(originals_p.glob("投资理念_*.md")),
             "policy":next(originals_p.glob("*BTC_L2_PENDING_REVIEW_ONLY.md"))}
    hashes = {role:sha256(file.read_bytes()).hexdigest() for role,file in paths.items()}
    assert hashes == {
        "philosophy":"699ab8b70dacb5eeeed79379061a3e401f7a0cca5babe8a42c108cc9292ea625",
        "policy":"4db2e3ce98a4e818589a579e54ea53e13f130e2a99f4873cdbe5511942971370",
    }
    store = publisher.store
    gold = store.stage(scope=SCOPE, version=4, philosophy_path=paths["philosophy"],
        policy_path=paths["policy"], expected_hashes=hashes, request_id="etf-historical-v4",
        expected_head_version=3, created_at=utc_now())
    assert gold["structured_sha256"] == "1cb93c9080c75d0b2d1608bf631c4a8bb99d60b4a0ff011ef3f65e7482fe05b0"
    store.transition(scope=SCOPE,bundle_id=gold["bundle_id"],state="VALIDATED",
        expected_state="DRAFT",request_id="etf-gold-validate",at=utc_now())
    auth = approval(store,gold,sequence=3,active=digest(originals[-1]))
    auth["approved_at"] = utc_now()
    publisher.approve(authorization=auth,request_id="etf-gold-approve")
    installed = installation(gold,installed_at=utc_now())
    auth.update(operation="ACTIVATE",approved_at=utc_now(),installation_sha256=digest(installed))
    publisher.release(authorization=auth,installation=installed,request_id="etf-gold-release")
    originals.append(gold)


def test_voo_and_second_etf_with_six_consumers_b3_and_rollback(isolated, tmp_path, b3, monkeypatch, client):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.discipline import router
    from backend.services.allocation_service import get_targets
    from backend.services.discipline_service import get_rules_config

    seed_frozen_v4(isolated,tmp_path)
    pub, originals, _, key, trust = isolated
    trust["etf_listings"] = owner_fixtures()
    original_raw = raw_active(pub)
    original_snapshot = parse_snapshot(current(pub)["snapshot"])
    old_doc = Document(original_raw[1], original_snapshot.source_hashes["policy"],"policy")
    candidate, sources = replace(pub,trust,"SPY","VOO")
    assert candidate["changes"] == {"etf_internal":{
        "before":{"SPY":"0.3","QQQ":"0.5","SPMO":"0.2"}, "after":{"VOO":"0.3","QQQ":"0.5","SPMO":"0.2"}}}
    assert sources["philosophy.md"] == original_raw[0]
    new_doc = Document(sources["policy.md"], candidate["source_hashes"]["policy"],"policy")
    if "9.1" in old_doc.sections:
        assert new_doc.ref("9.1").text == old_doc.ref("9.1").text
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as web, policy_mcp() as mcp:
        def results(candidate):
            context = current(pub)
            refs = dict(web=web.get("/policy-context").json()["policy_reference"],
                backend=context["policy_reference"], discipline=get_rules_config()["policy_reference"],
                peer=json.loads(runtime.prompt(7).rsplit("\n",1)[1])["policy_reference"])
            with runtime.bind(runtime.current(7)) as session:
                get_targets()
                refs["allocation"] = session.receipts["allocation"]
            refs["mcp"] = mcp()["policy_reference"] if mcp else runtime.context(7,consumer="mcp")["policy_reference"]
            return {name:dict(consumer=name,phase="ACTIVE",code_sha=CODE,runtime_id="isolated",
                              policy_reference=ref) for name,ref in refs.items()}
        one = sign(key,candidate)
        receipt = run_publish(pub,candidate,one,trust,tmp_path,results)
        assert receipt["status"] == "ACTIVE_READBACK_PASS"
        assert run_publish(pub,candidate,one,trust,tmp_path,results) == receipt
        target = parse_snapshot(current(pub)["snapshot"])
        config_before, config_after = [from_snapshot(x).model_dump(mode="json") for x in (original_snapshot,target)]
        assert {k:v for k,v in config_before.items() if k!="etf_internal"} == {
            k:v for k,v in config_after.items() if k!="etf_internal"}
        assert len(target.rules) == len(original_snapshot.rules) == 8
        assert [r.model_dump(exclude={"source_clause","policy_version"}) for r in target.rules] == [
            r.model_dump(exclude={"source_clause","policy_version"}) for r in original_snapshot.rules]
        if hasattr(original_snapshot,"btc_governance"):
            assert original_snapshot.btc_governance.model_dump(exclude={"source_clauses"}) == (
                target.btc_governance.model_dump(exclude={"source_clauses"}))

        view, _ = b3
        view["data_quality"]["security_inputs"][2]["symbol"] = "VOO:US"
        from app import asset_views
        from backend.services.investment_policy import store
        from tests.test_investable_assets import AT, STAMP
        with monkeypatch.context() as fixture_clock:
            fixture_clock.setattr(runtime, "utc_now", lambda:STAMP)
            fixture_clock.setattr(store, "utc_now", lambda:STAMP)
            fixture_clock.setattr(asset_views, "now", lambda:AT)
            result = read(b3,tmp_path,fixture_clock,client)
        assert result.status_code == 200, result.text
        etf = result.json()["policy_allocation"]["hierarchy"]["etf"]
        assert Decimal(etf["other_etf_amount_cny"]) == 90  # historical SPY is lawful and still counted
        assert {k:Decimal(x["target_ratio_of_d"]) for k,x in etf["products"].items()} == {
            "VOO":Decimal(".09"), "QQQ":Decimal(".15"), "SPMO":Decimal(".06")}
        assert Decimal(etf["products"]["VOO"]["amount_gap_to_d_target_cny"]) == 60
        concentration = result.json()["policy_allocation"]["concentration"]
        if "etfs" in concentration:
            assert concentration["etfs"]["position:3"]["freshness_status"] == "UNAVAILABLE"
        else:
            assert concentration["status"] == "UNKNOWN"
        # Model the independently classified canonical holding, without holdings evidence.
        from backend.services.investment_policy.allocation_hierarchy import _identity
        coverage = view["data_quality"]["investable_scope_evidence"]["coverage"]
        row = view["data_quality"]["security_inputs"][2]
        assert _identity("position:3",row,"EQUITY",coverage,set(),{},target.etf_listings)[:2] == ("us_etf","VOO")
        assert _identity("position:3",row | {"isin":"CONFLICT"},"EQUITY",coverage,set(),{},target.etf_listings) is None
        from backend.services.instruments.etf_holdings import ETF_IDENTITIES
        assert "VOO:US" not in ETF_IDENTITIES  # no ownership of 4.1 constituent coverage implied
        monkeypatch.setitem(ETF_IDENTITIES, "VOO:US", "US9229083632")
        assert current(pub)["policy_reference"] == candidate["target"]  # future 4.1 onboarding


        # L2 inherits the qualified products and a subsequent L1 can replace them.
        plain = tuple(map(content_only, raw_active(pub)))
        l2_sources = plain[0]+b"\nTEST ONLY ETF approval continuity.\n", plain[1]
        l2 = preview_content(pub,SCOPE,l2_sources,code_sha=CODE)
        assert run(isolated,tmp_path,l2,l2_sources,read_consumers=results)["status"] == "ACTIVE_READBACK_PASS"
        assert "VOO:US" in parse_snapshot(current(pub)["snapshot"]).etf_listings
        second,_ = replace(pub,trust,"VOO","VTI")
        assert run_publish(pub,second,sign(key,second),trust,tmp_path,results)["status"] == "ACTIVE_READBACK_PASS"
        assert set(current(pub)["snapshot"]["allocation"]["etf_internal"]) == {"VTI","QQQ","SPMO"}
        restore,_ = preview(pub,SCOPE,None,[],code_sha=CODE,rollback_to=originals[-1]["bundle_id"])
        assert run_publish(pub,restore,sign(key,restore),trust,tmp_path,results)["status"] == "ACTIVE_READBACK_PASS"
    assert raw_active(pub) == original_raw
    for old in originals:
        assert pub.store.read_bundle(SCOPE,old["bundle_id"]) == old
    evidence_path = os.getenv("WP_ETF_ISOLATED_RECEIPT")
    if evidence_path:
        Path(evidence_path).write_text(json.dumps(dict(environment="ISOLATED_REHEARSAL",
            candidate_sha256=digest(candidate), candidate=candidate, six_consumer_receipt=receipt["consumers"],
            used_real_mcp_protocol=bool(mcp)),ensure_ascii=False,indent=2)+"\n")


@pytest.mark.parametrize("mode", ["missing", "duplicate", "alias", "currency", "vehicle", "isin", "expired", "stock", "budget"])
def test_reject_ineligible_or_invalid_etf(isolated, mode):
    pub, _, _, _, trust = isolated
    voo,vti = owner_fixtures()
    bad = {
        "missing":[], "duplicate":[voo,voo], "alias":[voo,voo|{"symbol":"NEWX:US"}],
        "currency":[voo|{"currency":"EUR"}], "vehicle":[voo|{"asset_capability":"BOND_ETF"}],
        "isin":[voo|{"isin":vti["isin"]}], "expired":[voo|{"valid_until":(date.today()-timedelta(days=1)).isoformat()}],
        "stock":[voo|{"symbol":"AAPL:US"}], "budget":[voo],
    }
    config = from_snapshot(parse_snapshot(current(pub)["snapshot"])).model_dump(mode="json")
    config["etf_internal"]["VOO"] = config["etf_internal"].pop("SPY")
    if mode=="budget":
        config["etf_internal"]["VOO"] = "0.29"
    with pytest.raises(ValueError):
        preview(pub,SCOPE,config,trust["listings"],code_sha=CODE,etf_listings=bad[mode])


def test_frozen_etf_candidate_rechecks_owner_approval_and_consumer_scope(isolated,tmp_path):
    pub, _, _, key, trust = isolated
    trust["etf_listings"] = owner_fixtures()
    candidate,_ = replace(pub,trust,"SPY","VOO")
    stale,_ = replace(pub,trust,"SPY","VTI")
    auth, signature = sign(key,candidate)
    with pytest.raises(PolicyError, match="SIGNED_USER_APPROVAL_REQUIRED"):
        run_publish(pub,candidate,(auth,"00"*64),trust,tmp_path)
    with pytest.raises(PolicyError, match="APPROVAL_TARGET_MISMATCH"):
        run_publish(pub,candidate|{"changes":{}},(auth,signature),trust,tmp_path)
    with pytest.raises(PolicyError, match="ETF_LISTING_OWNER_DATA_CHANGED"):
        run_publish(pub,candidate,(auth,signature),trust|{"etf_listings":[]},tmp_path)
    failed = run_publish(pub,candidate,(auth,signature),trust,tmp_path)
    assert failed["status"] == "ACTIVATED_READBACK_PENDING"
    wrong = lambda c: {n:r|{"policy_reference":c["before"]["active"]}
        for n,r in candidate_checks(c,None).items()}
    assert run_publish(pub,candidate,(auth,signature),trust,tmp_path,wrong)["status"] == "ACTIVATED_READBACK_PENDING"
    assert len(pub.store.release_history(SCOPE)) == 4
    with pytest.raises(PolicyError, match="STALE_POLICY_CANDIDATE"):
        run_publish(pub,stale,sign(key,stale),trust,tmp_path)
