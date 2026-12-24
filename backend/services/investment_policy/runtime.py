"""One policy owner and per-analysis pin. Default LEGACY; no initialization/write."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import re

from pydantic import Field

from backend.services.instruments.issuers import policy_target_identity

from .contracts import Contract, MetricEvidence, canonical, digest, parse_snapshot
from .evaluation import evaluate_snapshot
from .parser import PolicyError
from .service import PolicyService
from .store import PolicyStore, clock, utc_now

def _installed_runtime():
    # Resolve at process import. A later "current" symlink change therefore
    # cannot make an old Web or MCP worker claim the newly installed code.
    directory = Path(__file__).resolve().parents[4]
    sha = directory.name
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        return None
    try:
        receipt = json.loads((directory / "installed.json").read_text())
    except (OSError, ValueError):
        return None
    if receipt.get("package_verified") is not True or receipt.get("revision") != sha:
        return None
    return {"code_sha": sha, "runtime_id": str(os.getpid())}


_INSTALLED_RUNTIME = _installed_runtime()


POLICY_ENV_KEYS = {"WEALTHPILOT_POLICY_DB_PATH", "WEALTHPILOT_POLICY_SCOPE", "WEALTHPILOT_POLICY_SHARED_CONTRACT"}
_current = ContextVar("wealthpilot_policy_session", default=None)


class PolicyAssets(Contract):
    """Explicit source-owner qualification; never accepted as MCP tool arguments.

    Stored investment-only holdings cannot prove a full investable denominator.
    Pension exclusions, deduplication, FX, external gold/BTC and freshness must
    already be evidenced by the asset owner. Otherwise measurements stay UNKNOWN.
    """
    portfolio_id: int
    snapshot_id: str
    as_of: str
    denominator_cny: Decimal | None = None
    denominator_basis: str = "QUALIFIED_INVESTABLE_ASSETS"
    denominator_qualified: bool = False
    complete_inventory: bool = False
    fx_qualified: bool = False
    pension_exclusion_verified: bool = False
    deduplication_verified: bool = False
    external_assets_verified: bool = False
    coverage_evidence: list[str] = Field(default_factory=list)
    issuer_weights: dict[str, MetricEvidence] = Field(default_factory=dict)
    bucket_weights: dict[str, MetricEvidence] = Field(default_factory=dict)
    btc_weight: MetricEvidence | None = None
    major_class_weights: dict[str, MetricEvidence] = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)


def resolve(portfolio_id, **selection):
    path = os.environ.get("WEALTHPILOT_POLICY_DB_PATH")
    scope = os.environ.get("WEALTHPILOT_POLICY_SCOPE")
    if not path:
        if os.environ.get("WEALTHPILOT_POLICY_SHARED_CONTRACT"):
            return {"mode":"UNAVAILABLE", "status":"UNAVAILABLE", "policy_reference":None, "reason":"POLICY_DATABASE_BINDING_INCOMPLETE"}
        return {"mode": "LEGACY", "status": "NOT_ACTIVE", "policy_reference": None, "reason": "NO_POLICY_CONFIG"}
    if scope != f"portfolio:{portfolio_id}":
        return {"mode": "UNAVAILABLE", "status": "UNAVAILABLE", "policy_reference": None, "reason": "POLICY_SCOPE_MISMATCH"}
    try:
        from .colocated import configured_store
        store = configured_store(path, shared_contract=os.environ.get("WEALTHPILOT_POLICY_SHARED_CONTRACT"))
        value = PolicyService(store).get_active_policy_context(scope, **selection)
    except (ValueError, OSError):
        value = {"status": "UNAVAILABLE", "reason": "POLICY_STORE_UNAVAILABLE", "policy_reference": None}
    value["mode"] = {"ACTIVE": "POLICY_ACTIVE", "NOT_ACTIVE": "LEGACY"}.get(value["status"], "UNAVAILABLE")
    value["read_at"] = utc_now()
    return value


class PolicySession:
    def __init__(self, portfolio_id, *, assets=None, historical_at=None, expected_bundle_sha=None):
        if (historical_at is None) != (expected_bundle_sha is None):
            raise PolicyError("POLICY_HISTORY_BINDING_REQUIRED")
        self.portfolio_id = portfolio_id
        self.historical_at = historical_at
        self.expected_bundle_sha = expected_bundle_sha
        self._payload = canonical(self._resolve())
        self.assets = assets
        self.receipts = {}

    @property
    def context(self):
        return json.loads(self._payload)

    @property
    def mode(self):
        return self.context["mode"]

    @property
    def denominator_basis(self):
        return self.context.get("snapshot", {}).get("allocation", {}).get("denominator")

    @property
    def registered_assets(self):
        from .contracts import REGISTERED_DENOMINATORS
        return self.denominator_basis in REGISTERED_DENOMINATORS

    def _resolve(self):
        if self.historical_at is not None:
            return resolve(self.portfolio_id, as_of=self.historical_at, expected_bundle_sha=self.expected_bundle_sha)
        return resolve(self.portfolio_id)

    def with_assets(self, assets):
        return PolicySession(self.portfolio_id, assets=assets, historical_at=self.historical_at,
                             expected_bundle_sha=self.expected_bundle_sha)

    def ensure_current(self, *, allow_unavailable=False):
        actual = self._resolve()
        if actual["mode"] != self.mode or actual.get("policy_reference") != self.context.get("policy_reference"):
            raise PolicyError("POLICY_VERSION_CONFLICT")
        if actual["status"] == "UNAVAILABLE" and not allow_unavailable:
            raise PolicyError("POLICY_CONTEXT_UNAVAILABLE")

    def consumer(self, name):
        self.ensure_current()
        self.receipts[name] = self.context.get("policy_reference")
        return self.context

    def attach_asset_view(self, view):
        """Consume only the existing frozen-input owner's snapshot, no refresh.

        Old investment-only eligibility is not full policy qualification. A new
        source-owner receipt must bind the same immutable ID/scope; absence is
        explicit UNKNOWN, never inferred from net worth or a recent capture.
        """
        if not view or not view.get('snapshot_id'):
            return
        if view.get('portfolio_id')!=self.portfolio_id:
            raise PolicyError('POLICY_ASSET_SCOPE_MISMATCH')
        if self.assets and self.assets.snapshot_id!=view['snapshot_id']:
            raise PolicyError('POLICY_ASSET_SNAPSHOT_CONFLICT')
        if self.assets:
            return
        if self.registered_assets:
            from backend.services.investable_assets import project_investable_assets
            projection = project_investable_assets(view, portfolio_id=self.portfolio_id,
                snapshot_id=view["snapshot_id"], snapshot_sha256=digest(view), at=clock(utc_now()),
                denominator_basis=self.denominator_basis)
            self.assets = projection.policy_assets
            if projection.valid_until:
                self.allocation_source = {"snapshot_id":view["snapshot_id"], "as_of":view["captured_at"],
                    "expires_at":projection.valid_until.isoformat(), "snapshot_sha256":projection.snapshot_sha256}
            return
        receipt=view.get('data_quality',{}).get('policy_asset_qualification')
        if receipt:
            assets=PolicyAssets.model_validate(receipt)
            if assets.snapshot_id!=view['snapshot_id'] or assets.portfolio_id!=self.portfolio_id:
                raise PolicyError('POLICY_ASSET_RECEIPT_MISMATCH')
            self.assets=assets
        else:
            self.assets=PolicyAssets(portfolio_id=self.portfolio_id,snapshot_id=view['snapshot_id'],
                as_of=view.get('captured_at') or utc_now(),issues=['LEGACY_U1_IS_NOT_FULL_INVESTABLE_QUALIFICATION',
                    *view.get('data_quality',{}).get('issues',[])])


@contextmanager
def bind(session):
    token = _current.set(session)
    try:
        yield session
    finally:
        _current.reset(token)


def current(portfolio_id=None):
    session = _current.get()
    if session and (portfolio_id is None or session.portfolio_id == portfolio_id):
        return session
    if session:
        raise PolicyError("POLICY_SCOPE_MISMATCH")
    if portfolio_id is None:
        import sys
        portfolio_id = getattr(sys.modules.get('app.state'), 'portfolio_id', 0) or 1
    return PolicySession(portfolio_id)


def _includes_btc_governance(view, symbol):
    if view == "philosophy":
        return False
    if not symbol:
        return view != "position"
    ticker, _, market = symbol.partition(":")
    if view == "full":
        return True
    return (market.upper() in {"CRYPTO", "DIGITAL_ASSET"}
            or (not market and ticker.upper() in {"BTC", "USDT", "ETH", "SOL", "BNB", "USDC"}))



def context(portfolio_id=None, *, consumer="policy", view="full", symbol=None, btc_position_symbol=None):
    if view not in {"full", "portfolio", "position", "risk", "philosophy"}:
        raise PolicyError("POLICY_VIEW_INVALID")
    session = current(portfolio_id)
    value = session.consumer(consumer)
    value = deepcopy(value)
    if value["mode"] != "POLICY_ACTIVE":
        return value
    snap = value.pop("snapshot")
    value.update(bundle_id=value["policy_reference"]["bundle_id"], bundle_version=value["policy_reference"]["bundle_version"],
        bundle_sha=value["policy_reference"]["bundle_sha256"], scope=value["policy_reference"]["scope"],
        targets=snap["allocation"], rules=snap["rules"], philosophy=snap["contextual_clauses"]["philosophy"],
        clauses=snap["contextual_clauses"], precision="UNKNOWN_REQUIRES_QUALIFIED_ASSET_VIEW", execution_authorized=False)
    value['synthetic']=value.get('release',{}).get('synthetic',False) is True
    value['obligations'] = {k: v for k,v in snap['contextual_clauses'].items()
                            if k in {'5.2','5.3','6.3','7.1','7.2','7.3','8','9.2','10'}}
    btc_view, btc_symbol = (view, symbol) if btc_position_symbol is None else ("position", btc_position_symbol)
    if "btc_governance" in snap and _includes_btc_governance(btc_view, btc_symbol):
        governance = snap["btc_governance"]
        value["btc_governance"] = governance
        value["obligations"].update(governance["source_clauses"])
    if "independent_spot_strategy" in snap and view != "philosophy":
        value["independent_spot_strategy"] = snap["independent_spot_strategy"]
        value["obligations"].update({key:snap["contextual_clauses"][key] for key in ("4.3","5.1","6.2","9.3")})
    if "strategy_earn" in snap and view != "philosophy":
        value["strategy_earn"] = snap["strategy_earn"]
    if "short_direction" in snap and view != "philosophy":
        value["short_direction"] = snap["short_direction"]
        value["obligations"]["5.3"] = snap["contextual_clauses"]["5.3"]
    if view == "position":
        ticker = symbol.removesuffix(":US") if symbol else None
        direct = snap["allocation"]["direct_equity"]
        target_issuers = snap.get("target_issuers")
        if target_issuers is not None:
            issuer = snap["target_symbols"].get(f"{ticker}:US")
            value["position_target"] = {label: direct[label] for label, target in target_issuers.items()
                                        if issuer == target}
        else:
            value["position_target"] = {label: target for label, target in direct.items()
                                        if label != "unallocated" and ticker in policy_target_identity(label)[0]}
    if view in {'portfolio','position','full','risk'}:
        with bind(session):
            value['risk_diagnostic'] = diagnose(session.portfolio_id,issuer_symbol=symbol)
    if view == "risk":
        for key in ("targets", "philosophy", "clauses"):
            value.pop(key, None)
    if view == "philosophy":
        for key in ("targets", "rules", "clauses", "obligations"):
            value.pop(key, None)
    if view != "full":
        value.pop("clauses", None)
    if _INSTALLED_RUNTIME:
        value["policy_runtime"] = _INSTALLED_RUNTIME.copy()
    return value


def diagnose(portfolio_id=None, *, issuer_symbol=None, behaviors=None):
    session = current(portfolio_id)
    portfolio_id = session.portfolio_id
    raw = session.consumer("discipline")
    if raw["mode"] != "POLICY_ACTIVE":
        return {"status": "UNKNOWN", "mode": raw["mode"], "policy_reference": raw.get("policy_reference"), "auto_trade_allowed": False}
    metrics, qualified = {}, False
    assets = session.assets
    if assets and assets.portfolio_id == portfolio_id:
        # Qualification is necessary even when the individual metric claims it.
        qualified = assets_qualified(session)
        if qualified:
            def qualify(evidence):
                return evidence.model_copy(update={'complete':evidence.complete and assets.complete_inventory})
            if issuer_symbol and issuer_symbol in assets.issuer_weights:
                metrics["issuer_weight"] = qualify(assets.issuer_weights[issuer_symbol])
            if assets.btc_weight:
                metrics["btc_weight"] = qualify(assets.btc_weight)
    result = evaluate_snapshot(parse_snapshot(raw["snapshot"]), metrics=metrics, issuer_symbol=issuer_symbol,
        behavior_facts=behaviors or {}, as_of=utc_now(), max_age=timedelta(minutes=5))
    # Portfolio diagnostics retain every evidenced issuer risk. UNKNOWN coverage
    # cannot replace a known breach; repeat only issuer-specific rules here.
    result['issuers']={}
    if issuer_symbol is None and assets and qualified:
        with bind(session):
            for symbol in assets.issuer_weights:
                checked=diagnose(portfolio_id,issuer_symbol=symbol,behaviors=behaviors)
                triggers=[dict(t,issuer=symbol) for t in checked['triggers'] if t['rule_id'].startswith('issuer.')]
                unknown=[dict(u,issuer=symbol) for u in checked['unknown'] if u.get('rule_id','').startswith('issuer.')]
                result['issuers'][symbol]={'triggers':triggers,'unknown':unknown}
                result['triggers'].extend(triggers)
                result['unknown'].extend(unknown)
    # Strategic review belongs to the qualified B3 snapshot, never to caller
    # supplied weights. Reuse its single portfolio diagnostic at the top level.
    result["major_classes"] = {}
    review = getattr(session, "allocation_hierarchy", {}).get("strategic_review", {})
    source = getattr(session, "allocation_source", {})
    if (issuer_symbol is None and review.get("status") in {"HUMAN_REVIEW", "NO_RULE_TRIGGERED"}
            and review.get("policy_reference") == raw["policy_reference"]
            and assets_qualified(session, complete=True)
            and source.get("snapshot_id") == assets.snapshot_id
            and source.get("snapshot_sha256") == review["snapshot_sha256"]
            and clock(utc_now()) <= clock(source["expires_at"])):
        if review["status"] == "HUMAN_REVIEW":
            result["triggers"].append({**review, "action": "HUMAN_REVIEW", "auto_trade_allowed": False})
        result["unknown"] = [item for item in result["unknown"]
                             if item.get("rule_id") != review["rule_id"]]
    result["portfolio_compliance"] = "UNKNOWN" if result["unknown"] else "NOT_AN_EXECUTION_ASSESSMENT"
    if result["status"] == "UNKNOWN" and not result["unknown"]:
        result["status"] = "NO_RULE_TRIGGERED_NOT_EXECUTION_APPROVAL"
    actions = {item["action"] for item in result["triggers"]}
    for level in ("HARD_BLOCK", "HUMAN_REVIEW", "WARNING"):
        if level in actions:
            result["status"] = level
            break
    missing_view = (["REGISTERED_INVENTORY_VIEW_UNAVAILABLE"] if session.registered_assets else [
        "FULL_INVESTABLE_ASSET_DENOMINATOR_UNVERIFIED", "PENSION_DEDUP_FX_EXTERNAL_GOLD_BTC_COVERAGE_UNKNOWN"])
    result.update(policy_reference=raw["policy_reference"], mode=raw["mode"],
        asset_snapshot_id=assets.snapshot_id if assets else None,
        asset_issues=assets.issues if assets else missing_view)
    return result


def assets_qualified(session, *, complete=False):
    assets=session.assets
    if not assets or assets.portfolio_id!=session.portfolio_id:
        return False
    try:
        now = clock(utc_now())
        captured = clock(assets.as_of)
        # Only the server-owned Allocation assembly issues a strategic receipt.
        # Other PolicyAssets callers retain their original five-minute limit.
        source = getattr(session, "allocation_source", {})
        expiry = (clock(source["expires_at"]) if source.get("snapshot_id") == assets.snapshot_id
                  and source.get("as_of") == assets.as_of else captured + timedelta(minutes=5))
        if assets.denominator_basis != (getattr(session, "denominator_basis", None) or "QUALIFIED_INVESTABLE_ASSETS"):
            return False
        from .contracts import REGISTERED_DENOMINATORS
        registered = assets.denominator_basis in REGISTERED_DENOMINATORS
        return bool(assets.denominator_qualified and assets.denominator_cny is not None and assets.denominator_cny.is_finite()
            and assets.denominator_cny>0 and (registered or assets.coverage_evidence) and assets.fx_qualified
            and assets.pension_exclusion_verified and assets.deduplication_verified and (registered or assets.external_assets_verified)
            and (assets.complete_inventory or not complete)
            and captured <= now <= expiry)
    except PolicyError:
        return False


def assert_editable(portfolio_id=None):
    if current(portfolio_id).mode != "LEGACY":
        raise PolicyError("POLICY_BUNDLE_READ_ONLY_USE_CONTROLLED_RELEASE")


def peer_context(portfolio_id, *, position_only=False, loaded=None):
    symbol = getattr(getattr(loaded, "target_position", None), "symbol", None)
    from .execution_timing import current_reference

    value = context(portfolio_id, consumer="peer", view="portfolio",
                    btc_position_symbol=(symbol or "") if position_only else None)
    if (method := current_reference()) is not None:
        value["execution_timing_method"] = method
    return value


def prompt(portfolio_id, *, position_only=False, loaded=None):
    from .execution_timing import prompt_text

    value = peer_context(portfolio_id, position_only=position_only, loaded=loaded)
    value.pop("execution_timing_method", None)
    if value["mode"] == "LEGACY":
        return prompt_text()
    return "\n[唯一生效政策，数值只使用本结构；政策不是交易授权；旧索引和旧数值字段不适用。仓位/分母缺失为UNKNOWN，禁止生成精确交易数量。]\n" + canonical(value) + prompt_text()


class AbsentLegacyThreshold(str):
    """Compatibility with original prompt percent formatting; never a number."""
    def __new__(cls, value=None):
        return super().__new__(cls, "NOT_APPLICABLE_USE_POLICY_REFERENCE")

    def __format__(self, spec):
        return str(self)


def sanitize_loaded(loaded, portfolio_id):
    raw = current(portfolio_id).consumer("peer")
    from copy import copy
    from decision_engine.data_loader import InvestmentRules
    loaded = copy(loaded)
    loaded.rules = InvestmentRules(*[AbsentLegacyThreshold() for _ in range(4)])
    loaded.full_discipline_rules = {}
    loaded.retrieved_principles = []  # Preserve the historical payload shape.
    loaded.policy_context = peer_context(portfolio_id,
        position_only=getattr(loaded, "target_position", None) is not None, loaded=loaded)
    loaded.rules_provenance = raw.get("policy_reference") or {"status": raw["status"]}
    return loaded
