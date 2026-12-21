"""The versioned 4.1 input and 4.7 output contracts for period performance."""

from datetime import date
from decimal import Decimal
import re
from typing import Annotated, Literal, Union

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, model_validator


def _decimal_input(value):
    if isinstance(value, str) or isinstance(value, Decimal) or type(value) is int:
        return value
    raise ValueError("Use a decimal string or Decimal")


def _business_date(value):
    if type(value) is date or isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return value
    raise ValueError("Expected a YYYY-MM-DD calendar date")


BusinessDate = Annotated[date, BeforeValidator(_business_date)]
Number = Annotated[Decimal, BeforeValidator(_decimal_input), Field(allow_inf_nan=False, max_digits=38)]
Ref = Annotated[str, Field(min_length=1, max_length=160)]
Coverage = Literal["COMPLETE", "PARTIAL", "UNKNOWN"]
FactQuality = Literal["FACT", "ESTIMATE", "UNKNOWN"]
MetricStatus = Literal["KNOWN", "ESTIMATED", "PARTIAL", "UNKNOWN"]
Source = Literal["IBKR", "TIGER", "GUOJIN", "BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE"]
SOURCES = ("IBKR", "TIGER", "GUOJIN", "BINANCE_SPOT", "CMB_CHAOCHAOBAO", "HSBC_ONE")
Dimension = Literal["all", "portfolio", "account", "category", "instrument"]


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EvidenceProjection(Contract):
    # The existing 4.1 snapshot has additional source clocks and diagnostics.
    model_config = ConfigDict(frozen=True, extra="ignore")


class CustomDates(Contract):
    start_date: BusinessDate
    end_date_inclusive: BusinessDate

    @model_validator(mode="after")
    def ordered(self):
        if self.end_date_inclusive < self.start_date or self.end_date_inclusive == date.max:
            raise ValueError("PERIOD_RANGE_INVALID")
        return self


class Preset(Contract):
    kind: Literal["week", "month", "quarter", "year", "ytd"]
    selection: Literal["current", "previous"]

    @model_validator(mode="after")
    def valid_ytd(self):
        if self.kind == "ytd" and self.selection != "current":
            raise ValueError("PERIOD_RANGE_INVALID")
        return self


class DatePeriod(Contract):
    dates: CustomDates


class PresetPeriod(Contract):
    preset: Preset


class PerformanceRequest(Contract):
    period: Union[DatePeriod, PresetPeriod]
    dimension: Dimension = "all"
    account_ref: Ref | None = None
    instrument_ref: Ref | None = None
    include_broker_reference: bool = Field(default=False, strict=True)
    limit: int = Field(default=30, strict=True, ge=1, le=100)
    cursor: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,8}\.[0-9a-f]{64}$")] | None = None

    @model_validator(mode="after")
    def continuation(self):
        if self.cursor and self.dimension not in ("all", "instrument"):
            raise ValueError("PERFORMANCE_PAGE_INVALID")
        if self.instrument_ref and self.dimension not in ("all", "instrument"):
            raise ValueError("PERFORMANCE_FILTER_INVALID")
        return self


class Period(Contract):
    start: date
    end: date  # exclusive


class FXQuote(EvidenceProjection):
    rate: Number | None = None
    rate_date: str | None = None
    fetched_at: str | None = None
    source: str | None = None
    quality: str | None = None


class Component(EvidenceProjection):
    observed_fact_quality: str | None = Field(default=None, exclude_if=lambda q: q is None)
    component_ref: Ref
    kind: Literal["CASH", "SECURITY", "FINANCING", "RECEIVABLE", "PAYABLE", "IN_TRANSIT"]
    instrument_ref: Ref | None = None
    quantity: Number | None = None
    effective_at: str | None = None
    # Native broker exports can retain one observation clock per report.
    observed_at: str | dict[str, str | None] | None = None
    price_at: str | None = None
    price_basis: str | None = None
    multiplier: Number | None = None
    currency: str | None = None
    native_market_value: Number | None = None
    cny_value: Number | None = None
    fx_quote_to_cny: FXQuote | None = None
    canonical_category: str | None = None
    included_in_component_ref: Ref | None = None
    transfer_ref: Ref | None = None
    quality: FactQuality
    reason: str | None = None
    source_ref: str | None = None


class BoundaryAccount(EvidenceProjection):
    account_ref: Ref
    coverage: Coverage
    quality: FactQuality
    source_inventory_empty_confirmed: bool = False
    reason: str | None = None
    components: tuple[Component, ...]


class BoundarySource(EvidenceProjection):
    source: Source
    coverage: Coverage
    accounts: tuple[BoundaryAccount, ...]


class BoundaryPayload(EvidenceProjection):
    business_date: date
    scope_revision: Ref
    captured_at_utc: AwareDatetime
    sources: tuple[BoundarySource, ...]
    transit: tuple[Component, ...] = ()
    reference: dict[str, str | None] = Field(default_factory=dict)


class SecurityClose(Contract):
    portfolio_id: int = Field(gt=0, strict=True)
    source: Literal["IBKR", "TIGER", "GUOJIN"]
    account_ref: Ref
    instrument_ref: Ref
    exchange: Ref
    currency: Ref
    native_price: Number = Field(gt=0)
    price_basis: Literal["RAW_DAILY_CLOSE"]
    market_date: BusinessDate
    price_at: str | None = None
    source_ref: Ref
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CloseProjection(Contract):
    component_ref: Ref
    quote: SecurityClose
    native_market_value: Number
    cny_value: Number
    quality: Literal["ESTIMATE"]
    reason: Literal["PREVIOUS_SESSION_CLOSE"]


class BoundaryState(EvidenceProjection):
    close_projections: tuple[CloseProjection, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    revision: int = Field(ge=1)
    status: Literal["COMPLETE", "PARTIAL", "UNKNOWN", "KNOWN", "ESTIMATE", "ESTIMATED"]
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload: BoundaryPayload


class AccountCoverage(Contract):
    account_ref: Ref
    principal_coverage: Coverage
    attribution_coverage: Coverage
    reasons: tuple[str, ...] = ()


class CoverageInterval(EvidenceProjection):
    account_ref: Ref
    instrument_ref: Ref | None = None
    source_ref: Ref
    start_at: AwareDatetime
    end_at: AwareDatetime
    coverage: Coverage
    complete_kinds: tuple[str, ...] = ()
    no_activity_kinds: tuple[str, ...] = ()
    source_sha256: str | None = None
    source_channel: str | None = None
    reason: str | None = None


class SourceCoverage(Contract):
    source: Source
    coverage: Coverage  # legacy source coverage
    identity_coverage: Coverage | None = None  # historical account membership for the whole period
    accounts: tuple[AccountCoverage, ...] = ()
    intervals: tuple[CoverageInterval, ...] = ()
    reasons: tuple[str, ...] = ()


EventKind = Literal[
    "EXTERNAL_CASH", "SCOPE_CHANGE", "CASH_TRANSFER", "SECURITY_TRANSFER",
    "EXECUTION", "DIVIDEND", "INTEREST", "FINANCING_INTEREST", "FEE", "TAX",
    "INCOME_TAX", "FX_CONVERSION", "FINANCING_PRINCIPAL", "CORPORATE_ACTION",
    "RECLASSIFICATION", "CASH_FX",
]


class PeriodEvent(EvidenceProjection):
    event_ref: Ref
    revision: Ref | None = None
    source_type: str | None = None
    source_ref: Ref | None = None
    source_event_id: Ref | None = None
    evidence_refs: tuple[Ref, ...] = ()
    event_at: AwareDatetime | None = None
    date_precision: str | None = None
    direction: str | None = None
    account_ref: Ref
    kind: EventKind
    business_date: date | None
    cny_amount: Number | None
    quality: FactQuality
    instrument_ref: Ref | None = None
    quantity: Number | None = None
    quantity_delta: Number | None = None
    currency: str | None = None
    native_amount: Number | None = None
    fx_ref: FXQuote | Ref | None = None
    commission: Number | None = None
    commission_currency: str | None = None
    commission_cny: Number | None = None
    taxes: Number | None = None
    charges_complete: bool | None = None
    category: str | None = None
    transfer_ref: Ref | None = None
    matched_transfer_leg_ref: Ref | None = None
    counterparty_account_ref: Ref | None = None
    transfer_scope: Literal["INTERNAL", "EXTERNAL", "UNKNOWN"] | None = None
    cash_component_ref: Ref | None = None
    included_in_event_ref: Ref | None = None
    evidence_ref: Ref | None = None
    issues: tuple[str, ...] = ()


class AccountNetValueProof(Contract):
    account_ref: Ref
    net_value_cny: Number | None
    quality: FactQuality
    evidence_refs: tuple[Ref, ...] = ()
    reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def supported_value(self):
        if self.quality == "UNKNOWN":
            if self.net_value_cny is not None:
                raise ValueError("PERFORMANCE_BOUNDARY_UNKNOWN_VALUE")
        elif self.net_value_cny is None or not self.evidence_refs:
            raise ValueError("PERFORMANCE_BOUNDARY_VALUE_EVIDENCE_REQUIRED")
        return self


class BoundarySourceProof(Contract):
    source: Source
    identity_coverage: Coverage
    accounts: tuple[AccountNetValueProof, ...] = ()


class BoundaryQualification(Contract):
    business_date: BusinessDate
    revision: int = Field(ge=1)
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sources: tuple[BoundarySourceProof, ...] = ()


class PeriodInputsV1(Contract):
    schema_version: Literal["wealthpilot.period-inputs.v1"] = "wealthpilot.period-inputs.v1"
    portfolio_id: int = Field(gt=0)
    scope_revision: Ref
    read_at: AwareDatetime
    opening_boundary: BoundaryState | None
    closing_boundary: BoundaryState | None
    boundary_qualifications: tuple[BoundaryQualification, ...] = ()
    sources: tuple[SourceCoverage, ...]
    events: tuple[PeriodEvent, ...] = ()
    evidence_refs: tuple[Ref, ...] = ()

    @model_validator(mode="after")
    def unique_owners(self):
        owners = {}
        if set(source.source for source in self.sources) != set(SOURCES) or len(self.sources) != len(SOURCES):
            raise ValueError("PERFORMANCE_SOURCE_SCOPE_INVALID")
        for source in self.sources:
            for account in source.accounts:
                if account.account_ref in owners:
                    raise ValueError("PERFORMANCE_ACCOUNT_DUPLICATE")
                owners[account.account_ref] = source.source
        for boundary in (self.opening_boundary, self.closing_boundary):
            if boundary is None:
                continue
            if boundary.close_projections:
                from .period_close import verify_projections
                verify_projections(boundary, self.portfolio_id)
            groups = boundary.payload.sources
            if len(groups) != len(SOURCES) or {group.source for group in groups} != set(SOURCES):
                raise ValueError("PERFORMANCE_SOURCE_SCOPE_INVALID")
            seen = set()
            for group in groups:
                for account in group.accounts:
                    refs = [row.component_ref for row in account.components]
                    if (account.account_ref in seen or owners.get(account.account_ref) != group.source
                            or len(refs) != len(set(refs))):
                        raise ValueError("PERFORMANCE_BOUNDARY_OWNERSHIP_INVALID")
                    seen.add(account.account_ref)
        boundaries = {
            (row.payload.business_date, row.revision, row.evidence_sha256): row
            for row in (self.opening_boundary, self.closing_boundary) if row is not None
        }
        qualified = set()
        for proof in self.boundary_qualifications:
            key = (proof.business_date, proof.revision, proof.evidence_sha256)
            if key in qualified or key not in boundaries:
                raise ValueError("PERFORMANCE_BOUNDARY_QUALIFICATION_VERSION_INVALID")
            qualified.add(key)
            groups = {group.source: {row.account_ref for row in group.accounts}
                      for group in boundaries[key].payload.sources}
            sources = {source.source for source in proof.sources}
            if len(sources) != len(proof.sources):
                raise ValueError("PERFORMANCE_SOURCE_SCOPE_INVALID")
            for source in proof.sources:
                refs = {row.account_ref for row in source.accounts}
                if len(refs) != len(source.accounts) or not refs <= groups[source.source]:
                    raise ValueError("PERFORMANCE_BOUNDARY_QUALIFICATION_OWNERSHIP_INVALID")
        event_refs = {event.event_ref for event in self.events}
        if len(event_refs) != len(self.events) or any(event.account_ref not in owners for event in self.events):
            raise ValueError("PERFORMANCE_EVENT_OWNERSHIP_INVALID")
        return self


class Metric(Contract):
    value: Decimal | None = None
    display: str | None = None
    status: MetricStatus
    reasons: tuple[str, ...] = ()


class NetPerformance(Contract):
    opening_value: Metric
    closing_value: Metric
    net_external_flow: Metric
    net_investment_gain: Metric
    modified_dietz: Metric
    net_value_change: Metric


class AccountResult(Contract):
    account_ref: Ref
    principal_coverage: Coverage
    attribution_coverage: Coverage
    reasons: tuple[str, ...] = ()
    performance: NetPerformance


class SourceResult(Contract):
    source: Source
    coverage: Coverage
    principal_coverage: Coverage
    attribution_coverage: Coverage
    performance: NetPerformance
    accounts: tuple[AccountResult, ...]
    reasons: tuple[str, ...] = ()


class Attribution(Contract):
    opening_value: Metric
    closing_value: Metric
    contribution: Metric


class CategoryResult(Attribution):
    category: str


class InstrumentResult(Attribution):
    instrument_ref: Ref
    holding_status: Literal["HELD", "CLOSED", "UNKNOWN"]
    realized_price_gain: Metric
    unrealized_price_gain: Metric


class BoundaryReference(Contract):
    business_date: date
    revision: int
    evidence_sha256: str
    captured_at_utc: AwareDatetime
    status: str
    u1_ref: str | None = None


class QualifiedSubset(Contract):
    account_refs: tuple[Ref, ...]
    performance: NetPerformance


class BrokerCashPath(Contract):
    instrument_ref: Ref
    sale_ledger_date: BusinessDate
    sale_ledger_updated_at: AwareDatetime
    sale_currency: Literal["USD"]
    sale_credit: Number
    fees: Number
    exchange_ledger_updated_at: AwareDatetime
    exchange_out: Number
    exchange_in_currency: Literal["HKD"]
    exchange_in: Number
    withdrawal_date: BusinessDate
    withdrawal_recorded_at: AwareDatetime
    withdrawal: Number
    qualification: Literal["SAME_BROKER_ARITHMETIC_ONLY"] = "SAME_BROKER_ARITHMETIC_ONLY"


class BrokerReference(Contract):
    source: Literal["TIGER"]
    account_ref: Ref
    start_date: BusinessDate
    end_date_inclusive: BusinessDate
    report_timezone: Literal["America/New_York"]
    currency: Literal["USD"]
    pnl: Number
    pnl_percentage: Number
    annualized_return: Number
    source_sha256: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...]
    cash_paths: tuple[BrokerCashPath, ...] = ()


class ConditionalEstimate(Contract):
    qualification: Literal["CONDITIONAL_ESTIMATE"] = "CONDITIONAL_ESTIMATE"
    scope: Literal["ACCOUNT", "FOUR_ACCOUNT_SUBTOTAL"]
    sources: tuple[Source, ...]
    account_refs: tuple[Ref, ...]
    currency: Literal["CNY", "USD"]
    period: Period
    basis: Literal["BJT_REVIEWED", "NEW_YORK_DAILY"]
    opening_dates: tuple[BusinessDate, ...]
    closing_dates: tuple[BusinessDate, ...]
    performance: NetPerformance
    assumptions: tuple[str, ...]
    evidence_sha256: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...]


class PerformanceResult(Contract):
    schema_version: Literal["wealthpilot.investment-performance.v1"] = "wealthpilot.investment-performance.v1"
    method_version: Literal["modified-dietz-bjt-day-open.v1"] = "modified-dietz-bjt-day-open.v1"
    portfolio_currency: Literal["CNY"] = "CNY"
    requested_period: Period
    effective_period: Period | None
    period_in_progress: bool
    opening_boundary: BoundaryReference | None
    closing_boundary: BoundaryReference | None
    scope_revision: Ref
    evidence_digest: str
    evidence_refs: tuple[str, ...]
    portfolio: NetPerformance
    subset: QualifiedSubset | None
    sources: tuple[SourceResult, ...]
    categories: tuple[CategoryResult, ...]
    instruments: tuple[InstrumentResult, ...]
    instruments_total: int
    closed_count: int
    next_cursor: str | None
    selected_account: AccountResult | None = None
    unallocated: Metric
    issues: tuple[str, ...] = ()
    conditional_estimates: tuple[ConditionalEstimate, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    broker_reference: tuple[BrokerReference, ...] = Field(default=(), exclude_if=lambda refs: not refs)
    decision_reference: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda value: value is None)
