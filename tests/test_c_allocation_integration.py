"""Original B2/B3 read path with isolated ACTIVE policy and owner ETF manifest."""

from datetime import timedelta
from decimal import Decimal
import hashlib
import json

import pytest

from app import asset_views
from backend.services.investment_policy import runtime, store
from backend.services.investment_policy.contracts import digest
from tests import test_policy_integration as policies
from tests.test_allocation_snapshot_errors import client  # noqa: F401
from tests.test_b2_allocation import clock, owner_file, request, source  # noqa: F401
from tests.test_b3_allocation import B3_POLICY, b3  # noqa: F401
from tests.test_c_concentration import AT, STAMP, TESLA, holdings


@pytest.fixture
def active(tmp_path, monkeypatch, clock):
    raw = B3_POLICY.decode().replace("超过10%", "超过6%").replace("超过12%", "超过7%").replace("超过15%", "超过8%")
    monkeypatch.setattr(policies, "POLICY", raw.encode())
    monkeypatch.setattr(policies, "utc_now", lambda: STAMP)
    monkeypatch.setattr(runtime, "utc_now", lambda: STAMP)
    monkeypatch.setattr(store, "utc_now", lambda: STAMP)
    monkeypatch.setattr(asset_views, "now", lambda: AT)
    return policies.active.__wrapped__(tmp_path, monkeypatch)


@pytest.mark.parametrize("manifest_state", ["valid", "wrong_pin", "wrong_scope", "absent", "b3_berkshire_alias", "observed_ibkr"])
def test_original_snapshot_reads_pinned_etf_and_keeps_b3(active, b3, tmp_path, monkeypatch, client, manifest_state):
    view, classes = b3
    view["captured_at"] = STAMP
    quality = view["data_quality"]
    quality["accounts"][0]["account_synced_at"] = STAMP
    for row in quality["security_inputs"]:
        row.update(cash_as_of=STAMP, positions_as_of=STAMP,
                   price_as_of=AT.date().isoformat(), price_time_basis="close")
    if manifest_state == "observed_ibkr":
        view["captured_at"] = (AT - timedelta(minutes=10)).isoformat()
        observed = (AT - timedelta(hours=24)).isoformat()
        quality["accounts"][0].update(
            broker="snowball", source="ibkr_account_download", quality="partial",
            last_attempt_id=17, last_good_run_id=17, queried_at=observed, account_synced_at=observed,
            issues=["BROKER_VALUATION_TIME_UNKNOWN", "PRICE_TIME_UNKNOWN"],
        )
        for row in quality["security_inputs"]:
            row.update(cash_as_of=None, positions_as_of=None)
    quality["security_inputs"][4]["symbol"] = "BRK-B:US" if manifest_state == "b3_berkshire_alias" else "TSLA:US"
    path = tmp_path / "etf-owner.json"
    if manifest_state not in {"absent", "b3_berkshire_alias", "observed_ibkr"}:
        record = holdings("QQQ:US", {"TSLA:US":".1"}, valid_until=AT+timedelta(seconds=30))
        data = json.dumps({"schema_version":"wealthpilot.etf-evidence.v1",
                           "portfolio_id": 8 if manifest_state == "wrong_scope" else 7,
                           "records":[record.model_dump(mode="json")]}).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        monkeypatch.setenv("WEALTHPILOT_ETF_EVIDENCE_FILE", str(path))
        monkeypatch.setenv("WEALTHPILOT_ETF_EVIDENCE_SHA256",
                           "e"*64 if manifest_state == "wrong_pin" else hashlib.sha256(data).hexdigest())
    owner_file(view, tmp_path/"owner.json", monkeypatch, manual_classes=classes,
               confirmed_at=view["captured_at"], valid_until=(AT+timedelta(days=1)).isoformat())
    before_policy = active[0].path.read_bytes()
    result = request(view, tmp_path, monkeypatch, client)
    assert result.status_code == 200, result.text
    assert active[0].path.read_bytes() == before_policy
    if manifest_state not in {"absent", "b3_berkshire_alias", "observed_ibkr"}:
        assert path.read_bytes() == data
    meta = result.json()["policy_allocation"]
    c = meta["concentration"]
    assert c["snapshot_id"] == meta["snapshot_id"]
    assert c["snapshot_sha256"] == meta["snapshot_sha256"] == digest(view)
    assert c["policy_reference"] == meta["policy_reference"]
    assert c["classification_sha256"] == digest(meta["hierarchy"]["classified_assets"])
    assert Decimal(c["denominator_cny"]) == Decimal(meta["denominator_cny"]) == 1000
    if manifest_state == "b3_berkshire_alias":
        assert meta["hierarchy"]["classified_assets"]["position:5"]["bucket"] == "us_direct"
        key = "SEC_CIK_0001067983"
    else:
        key = TESLA
    expiry = (AT + timedelta(seconds=30) if manifest_state == "valid"
              else store.clock(view["captured_at"]) + timedelta(seconds=asset_views.VIEW_TTL))
    assert store.clock(c["expires_at"]) == expiry
    row = c["issuers"][key]
    assert row["risk_status"] == "HUMAN_REVIEW" and row["proven_upper_bound_pct"] is None
    assert isinstance(row["direct_pct"], str) and Decimal(row["direct_pct"]) == 30
    assert Decimal(row["direct_cny"]) == 300
    assert Decimal(row["indirect_known_cny"]) == (15 if manifest_state == "valid" else 0)
    assert not c["execution_authorized"]


@pytest.mark.parametrize("case", ["valid", "expired", "conflicting_view", "conflicting_policy", "observation", "symbol"])
def test_current_risk_context_consumes_only_bound_formal_issuer_hits(monkeypatch, case):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from backend.services import allocation_service

    policy = {"bundle_sha256": "a" * 64}
    expiry = (AT + timedelta(seconds=30)).isoformat()
    source = {"snapshot_id": None, "snapshot_sha256": "b" * 64, "as_of": STAMP, "expires_at": expiry}
    hit = {"rule_id": "issuer.review", "action": "HUMAN_REVIEW", "operator": "gte", "threshold": "0.08"}
    concentration = {
        **source, "snapshot_at": STAMP, "evaluated_at": STAMP, "status": "DIAGNOSTIC", "denominator_cny": "1000",
        "policy_reference": policy,
        "issuers": {TESLA: {"policy_hits": [hit], "formal_lower_bound_pct": "8", "known_lower_bound_pct": "12",
                            "risk_evidence_expires_at": expiry, "unknown_coverage": True}},
        "etf_observation": {"issuers": {TESLA: {"combined_observed_pct": "99"}}},
    }
    if case == "expired":
        concentration["issuers"][TESLA]["risk_evidence_expires_at"] = (AT - timedelta(seconds=1)).isoformat()
    elif case == "conflicting_view":
        concentration["snapshot_sha256"] = "c" * 64
    elif case == "conflicting_policy":
        concentration["policy_reference"] = {"bundle_sha256": "d" * 64}
    elif case == "observation":
        concentration["issuers"][TESLA]["policy_hits"] = []

    diagnostic = {"status": "UNKNOWN", "triggers": [], "issuers": {}, "portfolio_compliance": "UNKNOWN"}
    session = SimpleNamespace(registered_assets=True, mode="POLICY_ACTIVE", allocation_source=source,
                              allocation_concentration=concentration)

    def read_current(*args, **kwargs):
        calls.append(kwargs)
        return {"snapshot_id": None}

    calls = []
    monkeypatch.setattr(runtime, "current", lambda *_: session)
    monkeypatch.setattr(runtime, "context", lambda *_, **__: {
        "policy_reference": policy, "risk_diagnostic": diagnostic, "execution_authorized": False})
    monkeypatch.setattr(store, "utc_now", lambda: STAMP)
    monkeypatch.setattr(allocation_service, "_read_allocation_view", read_current)
    monkeypatch.setattr(allocation_service, "_assembled_policy_assets", lambda *_, **__: nullcontext(session))
    result = allocation_service.read_risk_context("private", 7, symbol="AAPL:US" if case == "symbol" else None)
    assert calls == [{"database": "private", "contract": None, "market_valuation": True}]
    assert result["concentration"] is concentration and not result["execution_authorized"]
    assert diagnostic["portfolio_compliance"] == "UNKNOWN"
    if case == "valid":
        assert diagnostic["status"] == "HUMAN_REVIEW"
        assert diagnostic["triggers"] == [
            {**hit, "issuer": TESLA, "value": "0.08", "coverage": "LOWER_BOUND_ONLY", "auto_trade_allowed": False}]
    else:
        assert diagnostic["status"] == "UNKNOWN" and not diagnostic["triggers"]
