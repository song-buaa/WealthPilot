"""Policy snapshots are derivatives, never independently editable authorities."""
from __future__ import annotations

from decimal import Decimal
from datetime import date
import hashlib
import json
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def canonical(value) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceClause(Contract):
    document: Literal["philosophy", "policy"] = "policy"
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    section: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    text: str


class Rule(Contract):
    rule_id: str
    policy_version: int = Field(ge=1)
    source_clause: SourceClause
    metric: str
    scope: str
    operator: Literal["gt", "gte", "prohibited", "qualitative"]
    threshold: Decimal | None
    action: Literal["WARNING", "HUMAN_REVIEW", "HARD_BLOCK", "CONTEXT_ONLY"]
    severity: Literal["WARNING", "HUMAN_REVIEW", "HARD_BLOCK", "CONTEXT_ONLY"]
    data_quality_requirement: str
    manual_review_required: bool
    auto_trade_allowed: Literal[False] = False
    subject: str | None = None

    @model_validator(mode="after")
    def semantics(self):
        if self.action != self.severity:
            raise ValueError("ACTION_SEVERITY_MISMATCH")
        if self.operator in {"gt", "gte"}:
            if self.threshold is None or not self.threshold.is_finite() or not 0 <= self.threshold <= 1:
                raise ValueError("INVALID_THRESHOLD")
            if self.action == "HARD_BLOCK":
                raise ValueError("REVIEW_THRESHOLD_IS_NOT_HARD_BLOCK")
        elif self.threshold is not None:
            raise ValueError("NO_INVENTED_QUALITATIVE_THRESHOLD")
        if self.manual_review_required != (self.action == "HUMAN_REVIEW"):
            raise ValueError("REVIEW_ACTION_MISMATCH")
        return self


REGISTERED_ASSETS = "REGISTERED_NON_PENSION_ASSETS"
REGISTERED_LIQUID_ASSETS = "REGISTERED_LIQUID_INVESTABLE_ASSETS"
REGISTERED_DENOMINATORS = frozenset({REGISTERED_ASSETS, REGISTERED_LIQUID_ASSETS})
Denominator = Literal["QUALIFIED_INVESTABLE_ASSETS", "REGISTERED_NON_PENSION_ASSETS",
                      "REGISTERED_LIQUID_INVESTABLE_ASSETS"]


class Allocation(Contract):
    allow_dynamic_growth: ClassVar[bool] = False
    denominator: Denominator
    neutral: dict[str, Decimal]
    etf_internal: dict[str, Decimal]
    direct_equity: dict[str, Decimal]
    growth_total: Decimal
    stable_total: Decimal
    specified_equity_total: Decimal
    flex_china_max_exclusive: Decimal
    flex_alternatives_max: Decimal
    flex_joint_max: Decimal
    us_core_floor: Decimal
    temporary_cash_max: Decimal
    china_equity_etf_target: Decimal
    cash_within_stable: Literal[True] = True
    unused_active_budget: Literal["US_ETF_CONDITIONAL"] = "US_ETF_CONDITIONAL"
    source_clauses: dict[str, SourceClause]

    @model_validator(mode="after")
    def closes(self):
        all_values = [*self.neutral.values(), *self.etf_internal.values(), *self.direct_equity.values(),
                      self.growth_total, self.stable_total, self.specified_equity_total,
                      self.flex_china_max_exclusive, self.flex_alternatives_max, self.flex_joint_max,
                      self.us_core_floor, self.temporary_cash_max, self.china_equity_etf_target]
        if any(not n.is_finite() or not 0 <= n <= 1 for n in all_values):
            raise ValueError("INVALID_ALLOCATION_NUMBER")
        required = {"us_etf", "us_direct", "china", "gold", "btc", "ib01", "cbu3", "cash"}
        if set(self.neutral) != required or sum(self.neutral.values()) != 1:
            raise ValueError("NEUTRAL_BUDGET_NOT_CLOSED")
        if not self.etf_internal or sum(self.etf_internal.values()) != 1:
            raise ValueError("ETF_BUDGET_NOT_CLOSED")
        if sum(self.direct_equity.values()) != self.neutral["us_direct"]:
            raise ValueError("DIRECT_EQUITY_NOT_CLOSED")
        specified = sum(v for k, v in self.direct_equity.items() if k != "unallocated")
        if specified != self.specified_equity_total:
            raise ValueError("SPECIFIED_EQUITY_NOT_CLOSED")
        growth = sum(self.neutral[k] for k in ("us_etf", "us_direct", "china", "gold", "btc"))
        stable = sum(self.neutral[k] for k in ("ib01", "cbu3", "cash"))
        if growth != self.growth_total or stable != self.stable_total or growth + stable != 1:
            raise ValueError("MAJOR_BUDGET_NOT_CLOSED")
        flex_floor = self.growth_total - self.flex_joint_max
        if (flex_floor < self.us_core_floor if self.allow_dynamic_growth else flex_floor != self.us_core_floor):
            raise ValueError("FLEX_FLOOR_MISMATCH")
        c, a = self.neutral["china"], self.neutral["gold"] + self.neutral["btc"]
        if not (c < self.flex_china_max_exclusive and a <= self.flex_alternatives_max and c + a <= self.flex_joint_max):
            raise ValueError("FLEX_BUDGET_INVALID")
        if self.temporary_cash_max > self.stable_total or self.china_equity_etf_target != 0:
            raise ValueError("CASH_OR_CHINA_ETF_INVALID")
        return self


class Snapshot(Contract):
    schema_version: Literal["wp.policy.v1"] = "wp.policy.v1"
    parser_version: Literal["approved-markdown-v1"] = "approved-markdown-v1"
    policy_version: int = Field(ge=1)
    source_hashes: dict[Literal["philosophy", "policy"], str]
    content_approved_on: str
    allocation: Allocation
    rules: list[Rule]
    # Full clauses preserve non-numeric obligations, retirement and transition context.
    contextual_clauses: dict[str, SourceClause]

    @field_validator("content_approved_on")
    @classmethod
    def valid_date(cls, value):
        date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def provenance(self):
        if set(self.source_hashes) != {"philosophy", "policy"}:
            raise ValueError("EXACTLY_TWO_SOURCE_DOCUMENTS_REQUIRED")
        ids = [r.rule_id for r in self.rules]
        if len(set(ids)) != len(ids) or not ids:
            raise ValueError("MISSING_OR_DUPLICATE_RULE")
        for r in self.rules:
            if r.policy_version != self.policy_version:
                raise ValueError("MIXED_POLICY_VERSIONS")
        refs = [r.source_clause for r in self.rules] + list(self.allocation.source_clauses.values()) + list(self.contextual_clauses.values())
        if any(ref.source_sha256 != self.source_hashes[ref.document] for ref in refs):
            raise ValueError("SOURCE_MAPPING_MISMATCH")
        return self


B3_NODE_TARGETS = {"growth_and_alternatives": Decimal("0.70"), "stable_pool": Decimal("0.30")}


class StrategicReviewScope(Contract):
    fixed_node_targets: ClassVar[bool] = True
    rule_id: Literal["allocation.deviation"] = "allocation.deviation"
    nodes: dict[str, Decimal]
    review_unit: Literal["PORTFOLIO_PER_SNAPSHOT"]
    cash: Literal["QUALIFIED_TEMPORARY_INVESTMENT_CASH_IN_STABLE_POOL"]
    product_decision_ref: str = Field(min_length=1)
    content_status: Literal["DRAFT_CONTENT", "APPROVED_CONTENT"]
    content_approval_ref: str | None
    source_clause: SourceClause

    @model_validator(mode="after")
    def exact_scope(self):
        if (set(self.nodes) != set(B3_NODE_TARGETS)
                or (self.fixed_node_targets and self.nodes != B3_NODE_TARGETS)
                or self.source_clause.document != "policy"
                or self.source_clause.section != "6.3"):
            raise ValueError("INVALID_B3_NODE_SCOPE")
        if (self.content_status == "APPROVED_CONTENT") != bool(self.content_approval_ref):
            raise ValueError("B3_CONTENT_APPROVAL_REFERENCE_MISMATCH")
        return self


class SnapshotV2(Snapshot):
    schema_version: Literal["wp.policy.v2"] = "wp.policy.v2"
    parser_version: Literal["approved-markdown-v2"] = "approved-markdown-v2"
    strategic_review_scope: StrategicReviewScope
    direct_target_count: ClassVar[int | None] = 6

    @property
    def content_status(self):
        return self.strategic_review_scope.content_status

    @model_validator(mode="after")
    def strategic_review_binding(self):
        if (self.direct_target_count is not None
                and len(self.allocation.direct_equity.keys() - {"unallocated"}) != self.direct_target_count):
            raise ValueError("POLICY_SOURCE_TARGET_COUNT_MISMATCH")
        mapping = self.strategic_review_scope
        rule = next((r for r in self.rules if r.rule_id == mapping.rule_id), None)
        if (rule is None or (rule.metric, rule.scope, rule.operator, rule.threshold, rule.action, rule.subject)
                != ("major_class_absolute_deviation", "APPROVED_MAJOR_ASSET_CLASS", "gt",
                    Decimal("0.05"), "HUMAN_REVIEW", None)
                or rule.source_clause != mapping.source_clause
                or mapping.source_clause != self.contextual_clauses.get("6.3")
                or (self.allocation.growth_total, self.allocation.stable_total)
                != (mapping.nodes["growth_and_alternatives"], mapping.nodes["stable_pool"])):
            raise ValueError("B3_SCOPE_RULE_OR_SOURCE_MISMATCH")
        return self


class PolicyAmendmentApproval(Contract):
    status: Literal["DRAFT_CONTENT", "APPROVED_CONTENT"]
    approved_on: date | None
    reference: str | None

    @model_validator(mode="after")
    def approval_fields(self):
        approved = self.status == "APPROVED_CONTENT"
        if approved != (self.approved_on is not None) or approved != bool(self.reference):
            raise ValueError("POLICY_AMENDMENT_APPROVAL_INCOMPLETE")
        return self


class SnapshotV2WithAmendment(SnapshotV2):
    amendment_approval: PolicyAmendmentApproval
    direct_target_count: ClassVar[int] = 8

    @property
    def content_status(self):
        return self.amendment_approval.status

    @model_validator(mode="after")
    def amendment_binding(self):
        if (self.strategic_review_scope.content_status != "APPROVED_CONTENT"
                or (self.amendment_approval.approved_on is not None
                    and self.amendment_approval.approved_on.isoformat() != self.content_approved_on)):
            raise ValueError("POLICY_AMENDMENT_APPROVAL_MISMATCH")
        return self


def parse_snapshot(value) -> Snapshot:
    """Decode frozen versions explicitly; unknown formats fail closed."""
    if not isinstance(value, dict):
        return Snapshot.model_validate(value)
    if "btc_governance" not in value:
        clauses = value.get("contextual_clauses") or {}
        if isinstance(clauses, dict) and any(
                "BTC治理合同：" in str(clauses.get(section, "")) for section in ("4.3", "9.3")):
            raise ValueError("BTC_GOVERNANCE_DERIVATIVE_MISSING")
    if value.get("schema_version") == "wp.policy.external.v1":
        from .external_content import ExternalBtcSnapshot, ExternalSnapshot
        model = ExternalBtcSnapshot if "btc_governance" in value else ExternalSnapshot
        return model.model_validate(value)
    if value.get("schema_version") == "wp.policy.config.v1":
        from .configuration import ConfiguredSnapshot, ConfiguredSnapshotWithBtcGovernance
        model = ConfiguredSnapshotWithBtcGovernance if "btc_governance" in value else ConfiguredSnapshot
        return model.model_validate(value)
    if value.get("schema_version") == "wp.policy.v2":
        if "btc_governance" in value:
            from .btc_governance import SnapshotV2WithBtcGovernance
            return SnapshotV2WithBtcGovernance.model_validate(value)
        model = SnapshotV2WithAmendment if "amendment_approval" in value else SnapshotV2
        return model.model_validate(value)
    return Snapshot.model_validate(value)


class PolicyReference(Contract):
    """Optional future E1/analysis reference, without modifying their schemas."""
    bundle_id: str
    bundle_version: int
    bundle_sha256: str
    structured_sha256: str
    scope: str


class MetricEvidence(Contract):
    value: Decimal | None = None
    complete: bool = False
    fresh: bool = False
    identity_verified: bool = False
    denominator_qualified: bool = False
    as_of: str | None = None

    @field_validator("value")
    @classmethod
    def finite(cls, value):
        if value is not None and (not value.is_finite() or value < 0):
            raise ValueError("INVALID_METRIC")
        return value
