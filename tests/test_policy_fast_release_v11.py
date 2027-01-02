from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from time import perf_counter

import pytest

from backend.services.investment_policy import config_cli, runtime
from backend.services.investment_policy.configuration import from_snapshot
from backend.services.investment_policy.contracts import canonical, digest, parse_snapshot
from backend.services.investment_policy.external_content import content_only
from backend.services.investment_policy.fast_release import preview, preview_content, publish
from backend.services.investment_policy.formal_publisher import CONSUMERS
from backend.services.investment_policy.parser import PolicyError
from backend.services.investment_policy.service import PolicyService
from backend.services.investment_policy.store import clock, utc_now
from tests.test_policy_colocated import shared  # noqa: F401
from tests.test_policy_config_fast_release import (
    CODE, SCOPE, candidate_checks, edits, isolated, legacy_three, policy_mcp, run_publish, sign,
)


def current(publisher):
    return PolicyService(publisher.store).get_active_policy_context(SCOPE)


def raw_active(publisher):
    bundle_id = current(publisher)["policy_reference"]["bundle_id"]
    with publisher.store.connection() as db:
        row = db.execute("SELECT philosophy,policy FROM policy_bundles WHERE scope=? AND bundle_id=?",
                         (SCOPE,bundle_id)).fetchone()
    return bytes(row["philosophy"]), bytes(row["policy"])


def signed(candidate, key, *, approved_at=None):
    approval = {k:candidate[k] for k in ("contract", "operation", "scope", "environment", "store_identity")}
    approval |= dict(candidate_sha256=digest(candidate), approved_by="TEST ONLY USER",
                    approved_at=approved_at or utc_now(), approval_id="test-only-content-"+digest(candidate)[:20])
    return approval, key.sign(canonical(approval).encode()).hex()


def run(isolated, tmp_path, candidate, sources, approval=None, **overrides):
    publisher, _, _, key, trust = isolated
    return publish(publisher, candidate, *(approval or signed(candidate, key)), trust, sources=sources, **({
        "check_candidates":candidate_checks,
        "read_consumers":lambda _: {},
        "backup":lambda c:config_cli._backup(publisher.store,tmp_path,c),
    } | overrides))


def sources_for(publisher):
    return tuple(map(content_only, raw_active(publisher)))


def threshold_patch(policy):
    return policy.replace("严格超过10%".encode(), "严格超过10.25%".encode(), 1).replace(
        "不重复按普通10%规则".encode(), "不重复按普通10.25%规则".encode())


def test_single_approval_releases_l2_then_l1_and_rollback(isolated, tmp_path):
    publisher, originals, _, key, trust = isolated
    p, m = sources_for(publisher)
    sources = p + b"\nTEST ONLY philosophy clarification.\n", m + "\n## 11. 非执行政策说明\n\nTEST ONLY prose. 中国权益历史案例保留9%中性预算。\n".encode()
    candidate = preview_content(publisher,SCOPE,sources,code_sha=CODE)
    assert not candidate["changes"]["executable_thresholds"]
    assert set(candidate["changes"]["descriptive_diff"]) == {"philosophy","policy_notes"}
    assert len(publisher.store.history(SCOPE)) == 9
    approval = signed(candidate,key)
    started = perf_counter()
    receipt = run(isolated,tmp_path,candidate,sources,approval)
    assert receipt["status"] == "ACTIVATED_READBACK_PENDING"
    assert raw_active(publisher) == sources
    active = current(publisher)
    assert active["snapshot"]["content_approved_on"] is None
    assert active["release"]["verified_release_approval"]["approved_at"] == approval[0]["approved_at"]
    with policy_mcp() as mcp:
        def readbacks(_):
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from backend.api.discipline import router
            from backend.services.allocation_service import get_targets
            from backend.services.discipline_service import get_rules_config
            service = FastAPI()
            service.include_router(router)
            with TestClient(service) as web, runtime.bind(runtime.current(7)) as session:
                get_targets()
                refs = dict(web=web.get("/policy-context").json()["policy_reference"],
                    backend=current(publisher)["policy_reference"], allocation=session.receipts["allocation"],
                    discipline=get_rules_config()["policy_reference"],
                    peer=json.loads(runtime.prompt(7).rsplit("\n",1)[1])["policy_reference"])
            if mcp:
                refs["mcp"] = mcp()["policy_reference"]
            else:
                refs["mcp"] = runtime.context(7,consumer="mcp")["policy_reference"]
            return {name:dict(consumer=name, phase="ACTIVE", code_sha=CODE, runtime_id="test-only",
                              policy_reference=ref) for name, ref in refs.items()}
        retried = run(isolated,tmp_path,candidate,sources,approval,read_consumers=readbacks)
    assert retried["status"] == "ACTIVE_READBACK_PASS" and set(retried["consumers"]) == CONSUMERS
    assert receipt["release"] == retried["release"]
    assert len(publisher.store.release_history(SCOPE)) == 4
    print("V11_REHEARSAL_SECONDS=", round(perf_counter()-started,3), "MCP_PROTOCOL=", bool(mcp))

    rationale, policy = sources
    second_sources = rationale, threshold_patch(policy)
    second = preview_content(publisher,SCOPE,second_sources,code_sha=CODE)
    assert second["changes"]["executable_thresholds"] == {"issuer.warning.default":{"before":"10.0%","after":"10.2500%"}}
    run(isolated,tmp_path,second,second_sources)
    config = edits(parse_snapshot(current(publisher)["snapshot"]))
    l1, _ = preview(publisher,SCOPE,config,trust["listings"],code_sha=CODE)
    run_publish(publisher,l1,sign(key,l1),trust,tmp_path)
    snapshot = parse_snapshot(current(publisher)["snapshot"])
    assert next(r.threshold for r in snapshot.rules if r.rule_id=="issuer.warning.default") == Decimal(".1025")
    from backend.services.investment_policy.contracts import MetricEvidence
    from backend.services.investment_policy.evaluation import evaluate_snapshot
    at = utc_now()
    metric = MetricEvidence(value=Decimal(".101"), complete=True, fresh=True,
                            identity_verified=True, denominator_qualified=True, as_of=at)
    def triggers(value):
        return evaluate_snapshot(value, metrics={"issuer_weight":metric}, issuer_symbol="TEST:US",
            behavior_facts={}, as_of=at, max_age=timedelta(minutes=5))["triggers"]
    assert any(row["rule_id"]=="issuer.warning.default" for row in triggers(parse_snapshot(originals[-1]["snapshot"])))
    assert not any(row["rule_id"]=="issuer.warning.default" for row in triggers(snapshot))
    assert b"TEST ONLY philosophy clarification" in raw_active(publisher)[0]
    assert "中国权益历史案例保留9%中性预算。".encode() in raw_active(publisher)[1]
    rollback, _ = preview(publisher,SCOPE,None,[],code_sha=CODE,rollback_to=originals[-1]["bundle_id"])
    run_publish(publisher,rollback,sign(key,rollback),trust,tmp_path)
    assert current(publisher)["policy_reference"] == rollback["target"]
    for old in originals:
        assert publisher.store.read_bundle(SCOPE,old["bundle_id"]) == old


def test_candidate_binding_and_reject_unsupported_changes(isolated, tmp_path, monkeypatch):
    publisher, _, _, key, _ = isolated
    ph, policy = sources_for(publisher)
    source = ph + b"\nReview draft.\n", policy
    candidate = preview_content(publisher,SCOPE,source,code_sha=CODE)
    auth = signed(candidate,key)
    for replacement in ("达到或超过10%","严格超过0%","严格超过95%"):
        changed = policy.replace("严格超过10%".encode(),replacement.encode(),1)
        with pytest.raises(PolicyError):
            preview_content(publisher,SCOPE,(ph,changed),code_sha=CODE)
    with pytest.raises(PolicyError,match="SIGNED_USER_APPROVAL_REQUIRED"):
        run(isolated,tmp_path,candidate,source,(auth[0],"00"*64))
    with pytest.raises(PolicyError,match="FROZEN_CONTENT_CANDIDATE_MISMATCH"):
        run(isolated,tmp_path,candidate,(source[0]+b"x",policy),auth)
    with pytest.raises(PolicyError,match="FAST_RELEASE_INSTALLATION_BINDING_MISMATCH"):
        run(isolated,tmp_path,candidate|{"scope":"portfolio:9"},source)
    with pytest.raises(PolicyError,match="FAST_RELEASE_INSTALLATION_BINDING_MISMATCH"):
        run(isolated,tmp_path,candidate|{"store_identity":"0"*64},source)
    with pytest.raises(PolicyError,match="APPROVAL_TARGET_MISMATCH"):
        run(isolated,tmp_path,candidate|{"changes":{}},source,auth)
    old_clock = publisher.now
    monkeypatch.setattr(publisher,"now",lambda:(clock(candidate["created_at"])+timedelta(days=2)).isoformat())
    with pytest.raises(PolicyError,match="POLICY_CANDIDATE_EXPIRED"):
        run(isolated,tmp_path,candidate,source,auth)
    monkeypatch.setattr(publisher,"now",old_clock)
    assert len(publisher.store.release_history(SCOPE)) == 3
    changed = ph + b"\nNew content.\n", policy
    fresh = preview_content(publisher,SCOPE,changed,code_sha=CODE)
    run(isolated,tmp_path,fresh,changed)
    with pytest.raises(PolicyError,match="STALE_POLICY_CANDIDATE"):
        run(isolated,tmp_path,candidate,source,auth)


def test_real_v4_archive_reissues_exact_btc_content_in_isolation(isolated, tmp_path):
    import os
    from pathlib import Path
    from tests.test_policy_publisher import approval, installation

    archive_path = os.environ.get("WP_POLICY_V11_V4_ARCHIVE")
    if not archive_path:
        pytest.skip("Private frozen v4 archive is available only in the authorized local rehearsal")
    archive = Path(archive_path)
    original = tuple(next(archive.glob(pattern)).read_bytes() for pattern in (
        "投资理念_*.md", "*BTC_L2_PENDING_REVIEW_ONLY.md"))
    assert [sha256(raw).hexdigest() for raw in original] == [
        "699ab8b70dacb5eeeed79379061a3e401f7a0cca5babe8a42c108cc9292ea625",
        "4db2e3ce98a4e818589a579e54ea53e13f130e2a99f4873cdbe5511942971370",
    ]
    publisher, earlier, _, key, trust = isolated
    store = publisher.store
    paths = {}
    for role, raw in zip(("philosophy","policy"),original,strict=True):
        path = tmp_path / f"gold-{role}.md"
        path.write_bytes(raw)
        paths[role] = path
    gold = store.stage(scope=SCOPE, version=4, philosophy_path=paths["philosophy"],
        policy_path=paths["policy"], expected_hashes={role:sha256(path.read_bytes()).hexdigest()
            for role,path in paths.items()}, request_id="historical-v4",
        expected_head_version=3, created_at=utc_now())
    assert gold["structured_sha256"] == "1cb93c9080c75d0b2d1608bf631c4a8bb99d60b4a0ff011ef3f65e7482fe05b0"
    store.transition(scope=SCOPE, bundle_id=gold["bundle_id"], state="VALIDATED",
        expected_state="DRAFT", request_id="historical-v4-validate", at=utc_now())
    auth = approval(store,gold,sequence=3,active=digest(earlier[-1]))
    auth["approved_at"] = utc_now()
    publisher.approve(authorization=auth,request_id="historical-v4-fixture-approve")
    install = installation(gold,installed_at=utc_now())
    auth.update(operation="ACTIVATE",approved_at=utc_now(),installation_sha256=digest(install))
    publisher.release(authorization=auth,installation=install,request_id="historical-v4-fixture-release")

    candidate_sources = sources_for(publisher)
    candidate = preview_content(publisher,SCOPE,candidate_sources,code_sha=CODE)
    run(isolated,tmp_path,candidate,candidate_sources)
    assert raw_active(publisher) == candidate_sources
    before = parse_snapshot(gold["snapshot"])
    after = parse_snapshot(current(publisher)["snapshot"])
    assert from_snapshot(before) == from_snapshot(after)
    assert [r.model_dump(exclude={"source_clause","policy_version"}) for r in before.rules] == [
        r.model_dump(exclude={"source_clause","policy_version"}) for r in after.rules]
    assert before.btc_governance.model_dump(exclude={"source_clauses"}) == after.btc_governance.model_dump(
        exclude={"source_clauses"})
    assert store.read_bundle(SCOPE,gold["bundle_id"]) == gold
    l1, _ = preview(publisher,SCOPE,from_snapshot(after),trust["listings"],code_sha=CODE)
    run_publish(publisher,l1,sign(key,l1),trust,tmp_path)
    assert parse_snapshot(current(publisher)["snapshot"]).btc_governance.eligible_instrument == "UNLEVERAGED_SPOT"
    from backend.services.investment_policy.strategy_earn import revised_policy
    ph, old_policy = sources_for(publisher)
    new_policy = revised_policy(old_policy)
    earn = preview_content(publisher, SCOPE, (ph, new_policy), code_sha=CODE)
    assert earn["operation"] == "PUBLISH_L3"
    assert earn["changes"]["strategy_earn"]["execution_authorized"] is False
    with pytest.raises(PolicyError):
        preview_content(publisher, SCOPE, (ph, new_policy + b"\nunauthorized"), code_sha=CODE)
    run(isolated, tmp_path, earn, (ph, new_policy))
    earn_snapshot = parse_snapshot(current(publisher)["snapshot"])
    assert earn_snapshot.strategy_earn.asset == "USDT"
    assert earn_snapshot.btc_governance.stablecoin_yield == "NOT_AUTHORIZED"
    assert from_snapshot(earn_snapshot) == from_snapshot(after)
    l1, _ = preview(publisher, SCOPE, from_snapshot(earn_snapshot), trust["listings"], code_sha=CODE)
    run_publish(publisher, l1, sign(key, l1), trust, tmp_path)
    assert parse_snapshot(current(publisher)["snapshot"]).strategy_earn == earn_snapshot.strategy_earn


def test_cli_one_confirmed_reference_routes_by_frozen_candidate(isolated, tmp_path, monkeypatch, capsys):
    import sys

    publisher, _, _, key, trust = isolated
    private = lambda name, data: config_cli._write(tmp_path / name, data)
    export = tmp_path / "export"
    candidate_file = tmp_path / "frozen.json"
    operator_input = tmp_path / "approved-test-receipt.json"
    script = tmp_path / "test_operator.py"
    script.write_text(
        "import json,sys\n"
        "signed=json.load(open(sys.argv[1]))\n"
        "request=json.load(sys.stdin)\n"
        "assert all(signed['approval'][key]==value for key,value in request.items())\n"
        "print(json.dumps(signed))\n")
    trust |= dict(backup_dir=str(tmp_path), approval_command=[sys.executable,str(script),str(operator_input)])
    private("trust.json", canonical(trust).encode())
    prefix = ["--db",str(publisher.store.path),"--scope",SCOPE,"--environment","ISOLATED_REHEARSAL",
              "--rehearsal-trust",str(tmp_path/"trust.json")]
    monkeypatch.setattr(config_cli,"_probes",lambda trust,phase,candidate,bundle=None: {
        name:dict(consumer=name,phase=phase,code_sha=CODE,runtime_id=f"test-{name}",
                  policy_reference=candidate["target"] if bundle else current(publisher)["policy_reference"])
        for name in CONSUMERS})
    config_cli.main([*prefix,"export-content","--out",str(export)])
    capsys.readouterr()
    config_cli.main([*prefix,"preview","--philosophy",str(export)+".philosophy.md",
                     "--policy",str(export)+".policy.md","--out",str(candidate_file)])
    summary = json.loads(capsys.readouterr().out)
    candidate = json.loads(candidate_file.read_bytes())
    assert summary["source_hashes"] == candidate["source_hashes"] and summary["candidate_sha256"] == digest(candidate)
    auth, signature = signed(candidate,key)
    private(operator_input.name, canonical(dict(approval=auth,signature=signature)).encode())
    with pytest.raises(PolicyError, match="TRUSTED_APPROVAL_OPERATOR_REJECTED"):
        config_cli.main([*prefix,"publish","--candidate",str(candidate_file),"--confirmed-ref","wrong"])
    cmd = [*prefix,"publish","--candidate",str(candidate_file),"--confirmed-ref",auth["approval_id"]]
    assert config_cli.main(cmd) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "ACTIVE_READBACK_PASS" and receipt["approval_ref"] == auth["approval_id"]
    assert config_cli.main(cmd) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    assert len(publisher.store.release_history(SCOPE)) == 4


def registered_candidate(tmp_path, monkeypatch, shared):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from backend.services.investment_policy.colocated import CoLocatedPolicyStore
    from backend.services.investment_policy.fast_release import fast_store_identity
    from backend.services.investment_policy.external_content import REGISTERED_SCOPE_EDITS

    from tests.test_policy_v3_targets import raw_amendment
    from tests import test_policy_v3_targets
    def scope_fixture(approval):
        raw = raw_amendment(approval)
        policy = raw["policy"].decode()
        for section, replacements in REGISTERED_SCOPE_EDITS.items():
            heading = next(line for line in policy.splitlines() if line.startswith(f"### {section} "))
            policy = policy.replace(heading + "\n", heading + "\n" +
                                    "\n".join(before for before, _ in replacements) + "\n", 1)
        return raw | {"policy":policy.encode()}

    monkeypatch.setattr(test_policy_v3_targets, "raw_amendment", scope_fixture)
    database, contract, _ = shared
    store = CoLocatedPolicyStore(database, contract)
    publisher, bundles, sources = legacy_three(tmp_path, store=store)
    monkeypatch.setenv("WEALTHPILOT_POLICY_DB_PATH", str(database))
    monkeypatch.setenv("WEALTHPILOT_POLICY_SCOPE", SCOPE)
    monkeypatch.setenv("WEALTHPILOT_POLICY_SHARED_CONTRACT", str(contract))
    key = Ed25519PrivateKey.generate()
    trust = dict(code_sha=CODE, scope=SCOPE, approval_key=key.public_key().public_bytes_raw().hex(),
                 approved_by="TEST ONLY USER", environment=publisher.environment, store_identity=fast_store_identity(store))
    evidence = publisher, bundles, sources, key, trust
    return evidence

def registered_sources(philosophy, policy):
    from backend.services.investment_policy.external_content import REGISTERED_SCOPE_EDITS

    for edits_for_section in REGISTERED_SCOPE_EDITS.values():
        for old, new in edits_for_section:
            assert policy.count(old.encode()) == 1
            policy = policy.replace(old.encode(), new.encode(), 1)
    return philosophy, policy


def test_l3_registered_scope_requires_exact_clause_and_signed_candidate(tmp_path, monkeypatch, shared, capsys):
    import sys
    from backend.services.investment_policy.contracts import REGISTERED_ASSETS

    evidence = registered_candidate(tmp_path, monkeypatch, shared)
    publisher, _, _, key, trust = evidence
    database, contract, _ = shared
    store = publisher.store
    prior = current(publisher)
    export = tmp_path / "export"
    prefix = ["--db", str(database), "--shared-contract", str(contract), "--scope", SCOPE,
              "--environment", publisher.environment, "--rehearsal-trust", str(tmp_path / "trust.json")]
    config_cli.main([*prefix, "export-content", "--out", str(export)])
    capsys.readouterr()
    philosophy, policy = ((tmp_path / f"export.{role}.md").read_bytes() for role in ("philosophy", "policy"))
    assert (philosophy, policy) == sources_for(publisher)
    _, proposed = registered_sources(philosophy, policy)
    draft = preview_content(publisher, SCOPE, (philosophy, proposed), code_sha=CODE)
    assert draft["operation"] == "PUBLISH_L3" and draft["change_level"] == "L3"
    assert draft["changes"]["registered_asset_scope"]["after"] == REGISTERED_ASSETS
    assert current(publisher)["policy_reference"] == prior["policy_reference"]
    bad = proposed.replace("现金总可投资资产2%以内".encode(), "现金总可投资资产3%以内".encode())
    with pytest.raises(PolicyError, match="UNSUPPORTED_EXECUTABLE_POLICY_CHANGE"):
        preview_content(publisher, SCOPE, (philosophy, bad), code_sha=CODE)
    approval, _ = signed(draft, key)
    l2 = approval | {"operation": "PUBLISH_L2"}
    with pytest.raises(PolicyError, match="APPROVAL_TARGET_MISMATCH"):
        run(evidence, tmp_path, draft, (philosophy, proposed), (l2, key.sign(canonical(l2).encode()).hex()))
    candidate_path = tmp_path / "l3.json"
    operator_receipt = tmp_path / "approved-test-receipt.json"
    operator = tmp_path / "receive_approval.py"
    operator.write_text(
        "import json,sys\n"
        "request=json.load(sys.stdin)\n"
        "record=json.load(open(sys.argv[1]))\n"
        "assert all(record['approval'][key]==value for key,value in request.items())\n"
        "print(json.dumps(record))\n")
    trust.update(backup_dir=str(tmp_path), approval_command=[sys.executable, "-I", str(operator), str(operator_receipt)])
    config_cli._write(tmp_path / "trust.json", canonical(trust).encode())
    config_cli._write(tmp_path / "policy-l3.md", proposed)
    monkeypatch.setattr(config_cli, "_probes", lambda trust, phase, candidate, bundle=None: {
        name: dict(consumer=name, phase=phase, code_sha=CODE, runtime_id=f"test-{name}",
                   policy_reference=candidate["target"] if bundle else current(publisher)["policy_reference"])
        for name in CONSUMERS})
    config_cli.main([*prefix, "preview", "--philosophy", str(export)+".philosophy.md", "--policy",
                     str(tmp_path / "policy-l3.md"), "--out", str(candidate_path)])
    capsys.readouterr()
    exact = json.loads(candidate_path.read_bytes())
    assert exact["changes"] == draft["changes"]
    auth, signature = signed(exact, key)
    config_cli._write(operator_receipt, canonical(dict(approval=auth, signature=signature)).encode())
    with pytest.raises(PolicyError, match="TRUSTED_APPROVAL_OPERATOR_REJECTED"):
        config_cli.main([*prefix, "publish", "--candidate", str(candidate_path), "--confirmed-ref", "wrong"])
    command = [*prefix, "publish", "--candidate", str(candidate_path), "--confirmed-ref", auth["approval_id"]]
    assert config_cli.main(command) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ACTIVE_READBACK_PASS" and set(result["consumers"]) == CONSUMERS
    assert config_cli.main(command) == 0 and json.loads(capsys.readouterr().out) == result
    assert len(store.release_history(SCOPE)) == 4
    next_snapshot = current(publisher)["snapshot"]
    assert next_snapshot["allocation"]["denominator"] == REGISTERED_ASSETS
    assert runtime.diagnose(7)["asset_issues"] == ["REGISTERED_INVENTORY_VIEW_UNAVAILABLE"]
    assert next_snapshot["allocation"]["neutral"] == prior["snapshot"]["allocation"]["neutral"]
    assert {r["rule_id"]:r["threshold"] for r in next_snapshot["rules"]} == {
        r["rule_id"]:r["threshold"] for r in prior["snapshot"]["rules"]}

    # Related consumers use this exact activated policy in the rehearsal only.
    from backend.services import allocation_service
    from tests.test_investable_assets import view as source_view
    with pytest.MonkeyPatch.context() as blocked:
        fixture = source_view.__wrapped__(blocked)
    fixture["captured_at"] = utc_now()
    fixture["data_quality"].pop("investable_scope_evidence")
    fixture["data_quality"]["security_inputs"][0].update(economic_asset_class="CASH",
        classification_verification_status="VERIFIED", classification_source="TEST_ONLY",
        classification_version="canonical-v1")
    fixture["views"]["get_manual_wealth_items"]["items"].extend([
        dict(id=1, kind="asset", item_type="bank_cash", currency="CNY", current_value=80),
        dict(id=2, kind="asset", item_type="housing_fund", currency="CNY", current_value=20),
    ])
    monkeypatch.setattr(allocation_service, "_read_allocation_view", lambda *a, **kw: fixture)
    result = allocation_service.get_snapshot(7)
    estimate = allocation_service.read_allocation_estimate(7)
    assert result.total_investable_assets == 1100
    assert result.unclassified_amount == 20
    assert Decimal(estimate["denominator_cny"]) == 1100 and estimate["denominator_qualified"]
    assert not result.policy_allocation["execution_authorized"]
    assert result.policy_allocation["hierarchy"]["status"] != "QUALIFIED"

    from backend.services.allocation_scenarios import registered_scenario_inputs
    fixture["issuer_exposure"] = {"companies":[{"issuer_id":"TEST_ONLY", "weight_of_investments":1,
        "members":[{"id":1, "market_value_cny":1}]}]}
    _, groups, _ = registered_scenario_inputs(fixture)
    assert groups[0]["weight_of_investments"] == pytest.approx(1000 / 1100)
    assert fixture["issuer_exposure"]["companies"][0]["weight_of_investments"] == 1


def test_manual_funding_guidance_keeps_other_policy_semantics(isolated):
    from backend.services.investment_policy.configuration import compile_config, inherited_policy
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    from backend.services.investment_policy.external_content import derive_revision, source_bindings

    publisher, _, _, _, _ = isolated
    ph, policy = sources_for(publisher)
    policy = (policy + """
### 5.1 Test cash budget

Protect the cash limit. 不能拿证券市值直接证明明日可以支付人民币贷款。原挂单说明。

银行流动资金、生活现金、应急储备及还款储备沿用既有独立用途。

BTC资金政策留在原有条款。

### 5.3 Test funding management

既有禁止事项及交易授权不变。

保留保护。也不假定负净资产时该公式仍有解释力。**

原人工周转说明。

BTC投资现阶段仅允许原有工具资格。

### 7.2 Test checklist

1. Scope stays fixed.
2. Existing rules continue.
3. 原检查事项。
4. External authorization remains.
""".encode())
    # Use synthetic replacements for the three sections if the seed already has them.
    from backend.services.investment_policy.parser import Document
    seed = sources_for(publisher)[1]
    seed_doc = Document(seed, sha256(seed).hexdigest(), "policy")
    appended = policy[len(seed):]
    guide = Document(appended, sha256(appended).hexdigest(), "policy")
    original = seed.decode().splitlines(keepends=True)
    for section in sorted(guide.sections, key=lambda k: seed_doc.sections.get(k, (len(original),))[0], reverse=True):
        replacement = guide.ref(section).text.strip("\n") + "\n\n"
        if section in seed_doc.sections:
            start, finish = seed_doc.sections[section]
            original[start:finish] = [replacement]
        else:
            original.append(replacement)
    policy = "".join(original).encode()
    base = parse_snapshot(current(publisher)["snapshot"])
    base = base.model_copy(update={"allocation": base.allocation.model_copy(
        update={"denominator": REGISTERED_LIQUID_ASSETS})})
    changes = {
        "原挂单说明。": "\n\n检查实际资金安排。\n\n待到账资金按第5.3节单独评估。",
        "原人工周转说明。": "经人工授权的临时周转应及时补足。\n\n原交易资格继续有效，不授权自动融资或自动交易。",
        "原检查事项。": "复核资金与交收安排。",
    }
    proposed = policy
    for before, after in changes.items():
        proposed = proposed.replace(before.encode(), after.encode())
    new, receipt = derive_revision(base, ph, policy, ph, proposed, 8, source_bindings(base))
    assert set(receipt["manual_guidance"]) == {
        "settlement_and_pending_orders", "short_term_funding", "pretrade_funding_check"}
    assert not receipt["executable_thresholds"]
    old_semantics, new_semantics = (inherited_policy(snapshot) for snapshot in (base, new))
    assert {k:v for k,v in old_semantics.items() if k != "source_hashes"} == {
        k:v for k,v in new_semantics.items() if k != "source_hashes"}
    cfg = from_snapshot(new)
    left, right = [issuer for issuer, weight in cfg.direct_issuer_targets.items() if weight > Decimal(".001")][:2]
    cfg.direct_issuer_targets[left] += Decimal(".001")
    cfg.direct_issuer_targets[right] -= Decimal(".001")
    l1, l1_snapshot = compile_config(new, ph, proposed, cfg, [], version=9, created_at=utc_now(),
        bindings={"labels":new.target_issuers, "symbols":new.target_symbols})
    assert l1_snapshot.allocation.direct_equity != new.allocation.direct_equity
    assert all(after.encode() in l1 for after in changes.values())
    second_on_l1 = content_only(l1).replace("待到账资金按第5.3节单独评估。".encode(), "资金抵达时点须单独确认。".encode())
    _, receipt = derive_revision(l1_snapshot, ph, l1, ph, second_on_l1, 10, source_bindings(l1_snapshot))
    assert list(receipt["manual_guidance"]) == ["settlement_and_pending_orders"]
    for before, after in [
        ("Protect the cash limit.", "Ignore the cash limit."),
        ("BTC资金政策留在原有条款。", "BTC资金政策放宽。"),
        ("BTC投资现阶段仅允许原有工具资格。", "BTC投资现阶段允许杠杆。"),
        ("既有禁止事项及交易授权不变。", "撤销既有禁止事项。"),
        ("4. External", "4. New external"),
        ("经人工授权", "允许ＢＴＣ杠杆并"),
        ("经人工授权", "| 模拟表 |"),
        ("经人工授权", "允许自动交易并"),
        ("复核资金与交收安排。", "复核资金与交收安排。\n\n附带条款。"),
        ("严格超过10%", "达到或超过10%"),
    ]:
        candidate = proposed.replace(before.encode(), after.encode(), 1)
        assert candidate != proposed
        with pytest.raises(PolicyError):
            derive_revision(base, ph, policy, ph, candidate, 8, source_bindings(base))


def test_review_pair_is_exact_standalone_and_inheritable(isolated, monkeypatch):
    from backend.services.investment_policy import external_content as ext
    from backend.services.investment_policy.configuration import compile_config, inherited_policy
    from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS
    from backend.services.investment_policy.parser import Document

    publisher = isolated[0]
    ph, seed = sources_for(publisher)
    base = parse_snapshot(current(publisher)["snapshot"])
    base = base.model_copy(update={"allocation": base.allocation.model_copy(
        update={"denominator": REGISTERED_LIQUID_ASSETS})})
    doc = Document(seed, sha256(seed).hexdigest(), "policy")
    lines = seed.splitlines(keepends=True)
    before = b"### 7.1 Research\n\nOriginal.\n\n### 7.2 Checklist\n\n3. Cash.\n4. Scope."
    after = b"### 7.1 Research\n\nReview pending orders.\n\n### 7.2 Checklist\n\n3. Check.\n4. Scope.\n\nReview."
    start = min((doc.sections[key][0] for key in ("7.1", "7.2", "7.3") if key in doc.sections), default=len(lines))
    end = doc.sections.get("7.3", (start,))[0]
    prefix = b"".join(lines[:start]) + b"\n"
    suffix = b"\n\n" + (b"".join(lines[end:]) if "7.3" in doc.sections else b"### 7.3 Protected\n")
    old, new = (prefix + block + suffix for block in (before, after))

    def revise(source, target, philosophy=ph):
        return ext.derive_revision(base, ph, source, philosophy, target, 13, ext.source_bindings(base))

    with pytest.raises(PolicyError):
        revise(old, new)
    monkeypatch.setattr(ext, "REVIEW_GUIDANCE_REVISIONS", {(sha256(before).hexdigest(), sha256(after).hexdigest())})
    snapshot, changes = revise(old, new)
    assert set(changes["manual_guidance"]) == {"research_and_pending_review", "pretrade_checklist"}
    assert not changes["executable_thresholds"] and not changes["descriptive_diff"]
    assert snapshot.source_hashes["philosophy"] == sha256(ph).hexdigest()
    assert snapshot.source_hashes["policy"] == sha256(new).hexdigest()
    assert len(snapshot.rules) == 8
    assert inherited_policy(base) | {"source_hashes":snapshot.source_hashes} == inherited_policy(snapshot)
    for bad in (new + b" ", new.replace(b"Review.", b"Auto."), new.replace(b"Check.", b"Check!"),
                new.replace(b"\n\n### 7.3", b"\n### 7.3"), threshold_patch(new)):
        assert bad != new
        with pytest.raises(PolicyError):
            revise(old, bad)
    with pytest.raises(PolicyError):
        revise(old, new, ph+b" ")
    with pytest.raises(PolicyError):
        revise(old.replace(b"Original.", b"Original!"), new)
    l1, _ = compile_config(snapshot, ph, new, from_snapshot(snapshot), [], version=14, created_at=utc_now(),
                          bindings={"labels":snapshot.target_issuers, "symbols":snapshot.target_symbols})
    assert after in l1
    assert changes["manual_guidance"]["research_and_pending_review"]["after"] == snapshot.contextual_clauses["7.1"].text
    assert changes["manual_guidance"]["pretrade_checklist"]["before"] == Document(old, sha256(old).hexdigest(), "policy").ref("7.2").text
