"""Transport contracts, independent of ChatGPT plan and business runtime."""
from decimal import Decimal
from typing import Literal
from datetime import date, timezone
from pydantic import BaseModel, ConfigDict, Field, model_validator, AwareDatetime


class PerformancePeriodPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["week", "month", "quarter", "year", "ytd"]
    selection: Literal["current", "previous"] = "current"

    @model_validator(mode="after")
    def check_ytd(self):
        if self.kind == "ytd" and self.selection != "current":
            raise ValueError("YTD_REQUIRES_CURRENT")
        return self


class PerformancePeriodDates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    end_date_inclusive: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

    @model_validator(mode="after")
    def check_date_range(self):
        start = date.fromisoformat(self.start_date)
        end = date.fromisoformat(self.end_date_inclusive)
        if start > end or end == date.max:
            raise ValueError("INVALID_PERFORMANCE_PERIOD")
        return self


class PerformancePresetPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset: PerformancePeriodPreset


class PerformanceCustomPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dates: PerformancePeriodDates


class InvestmentPerformanceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: PerformancePresetPeriod | PerformanceCustomPeriod = Field(
        description="One natural period preset or inclusive YYYY-MM-DD dates, in Asia/Shanghai.")
    dimension: Literal["all", "portfolio", "account", "category", "instrument"] = "all"
    account_ref: str | None = Field(default=None, max_length=128,
        pattern=r"^(?:account_[0-9a-f]{20}|wealth:[1-9][0-9]{0,17})$",
        description="Use an account reference returned for the bound portfolio. Never pass a broker account ID.")
    instrument_ref: str | None = Field(default=None, max_length=80,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$",
        description="Canonical instrument reference returned for the bound portfolio.")
    limit: int = Field(default=30, ge=1, le=100, strict=True,
                       description="Maximum instrument detail rows per page. Does not limit the aggregate.")
    cursor: str | None = Field(default=None, min_length=1, max_length=2048,
        description="Reuse the opaque continuation cursor with the original request and filters.")

    @model_validator(mode="after")
    def check_filter_dimensions(self):
        if self.account_ref is not None and self.dimension not in {"account", "instrument"}:
            raise ValueError("ACCOUNT_FILTER_REQUIRES_ACCOUNT_OR_INSTRUMENT_DIMENSION")
        if self.instrument_ref is not None and self.dimension != "instrument":
            raise ValueError("INSTRUMENT_FILTER_REQUIRES_INSTRUMENT_DIMENSION")
        if self.cursor is not None and self.dimension not in {"all", "instrument"}:
            raise ValueError("CURSOR_REQUIRES_INSTRUMENT_DETAILS")
        return self


class ExplicitOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=30)
    side: Literal["BUY", "SELL"]
    quantity: int = Field(gt=0, strict=True)
    order_type: Literal["LIMIT", "CONDITIONAL_LIMIT"] = "LIMIT"
    limit_price: Decimal = Field(gt=0, allow_inf_nan=False)
    trigger_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def conditional_price(self):
        if self.order_type == "CONDITIONAL_LIMIT" and self.trigger_price is None:
            raise ValueError("TRIGGER_PRICE_REQUIRED")
        return self


class Details(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["wealthpilot.details.v1"] = "wealthpilot.details.v1"
    synthetic: bool
    queried_at: str
    status: Literal["ok", "partial", "unavailable"]
    issues: list[str]
    amount_unit: Literal["major"] = "major"
    scope: str
    items: list[dict]
    accounts: list[dict] = Field(default_factory=list)
    portfolio_summary: dict | None = None
    sources: dict[str, str] = Field(default_factory=dict)
    snapshot_id: str | None = None
    data_quality: dict | None = None
    issuer_exposure: dict | None = None


class RetirementRecord(BaseModel):
    asset_ref: str
    name: str
    source: str
    value_as_of: str | None
    original_currency: str | None
    original_amount: float | None = Field(description="Major units in original_currency.")
    fx_rate_date: str | None
    quality: Literal["ok", "partial"]
    issues: list[str]


class RegisteredRetirementItem(RetirementRecord):
    pillar: Literal[1, 2, 3]
    asset_type: Literal["basic_pension", "enterprise_annuity", "personal_pension", "pension_insurance"]
    registered_amount_cny_minor: int | None
    source_updated_at: str
    last_verified_at: str
    freshness: Literal["latest", "suggested_update", "long_unupdated"]
    amount_semantics: Literal["personal_account_balance", "registered_account_value",
                              "registered_product_or_account_value", "unknown"]
    deduplication: Literal["amount_link_only", "no_link_recorded"]


class UnassignedRetirementPosition(RetirementRecord):
    asset_type: Literal["retirement_position"]
    observed_amount_cny_minor: int | None
    source_observed_date: str | None
    deduplication: Literal["excluded_pending_identity"]


class RetirementSubtotal(BaseModel):
    registered_amount_cny_minor: int | None = Field(
        description="Sum of known registered amounts in CNY cents. Null if none are known.")
    record_count: int = Field(description="Number of registration records, regardless of amount availability.")


class RetirementPillar(RetirementSubtotal):
    pillar: Literal[1, 2, 3]
    registered_amount_share_pct: float | None
    items: list[RegisteredRetirementItem]


class RetirementProductSubtotal(RetirementSubtotal):
    asset_type: Literal["personal_pension", "pension_insurance"]


class RetirementOverview(RetirementSubtotal):
    schema_version: Literal["wealthpilot.retirement-overview.v1"] = "wealthpilot.retirement-overview.v1"
    currency: Literal["CNY"] = "CNY"
    amount_basis: Literal["registered_amount"] = "registered_amount"
    queried_at: AwareDatetime
    synthetic: bool
    status: Literal["partial", "no_records"]
    coverage: Literal["unknown"]
    pillars: list[RetirementPillar]
    third_pillar_breakdown: list[RetirementProductSubtotal]
    unassigned_retirement_positions: list[UnassignedRetirementPosition]
    issues: list[str]


class PrepareResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysis_request_id: str
    state: Literal["preparing", "ready", "failed", "expired"]
    snapshot_id: str | None
    data_quality: dict
    web_view_url: str | None = None


SyncBroker = Literal["binance", "tiger", "futu", "ibkr", "snowball", "guojin"]
SYNC_REQUEST_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
ACCOUNT_REF_PATTERN = r"^account_[0-9a-f]{20}$"


class AccountSyncStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=SYNC_REQUEST_PATTERN)
    broker: SyncBroker | None = None
    account_ref: str | None = Field(default=None, pattern=ACCOUNT_REF_PATTERN)

    @model_validator(mode="after")
    def one_target(self):
        if (self.broker is None) == (self.account_ref is None):
            raise ValueError("ACCOUNT_SYNC_SINGLE_SCOPE_REQUIRED")
        return self


class AccountSyncReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: int
    broker: SyncBroker
    account_ref: str = Field(pattern=ACCOUNT_REF_PATTERN)
    state: Literal["running", "success", "failed", "busy"]
    accepted_at: str | None
    finished_at: str | None
    reason_code: str | None


class AccountSyncQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker: SyncBroker | None = None
    account_ref: str | None = Field(default=None, pattern=ACCOUNT_REF_PATTERN)
    run_id: int | None = Field(default=None, gt=0, strict=True, le=9223372036854775807)
    request_id: str | None = Field(default=None, pattern=SYNC_REQUEST_PATTERN)
    execution_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,128}$")

    @model_validator(mode="after")
    def one_target(self):
        if sum(value is not None for value in (self.broker, self.account_ref, self.run_id, self.request_id)) != 1:
            raise ValueError("ACCOUNT_SYNC_SINGLE_SCOPE_REQUIRED")
        return self


class TradeSyncQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str | None = Field(default=None,pattern=r"^[A-Za-z0-9_-]{1,64}$")
    batch_id: str | None = Field(default=None,pattern=r"^[A-Za-z0-9_-]{1,64}$")
    symbol: str | None = Field(default=None,pattern=r"^[A-Za-z0-9:._-]{1,50}$")
    limit: int = Field(default=10,ge=1,le=20,strict=True)


class TradeSyncMCPQuery(TradeSyncQuery):
    account_sync: AccountSyncQuery | None = None

    @model_validator(mode="after")
    def exclusive_branch(self):
        if self.account_sync is not None and self.model_fields_set.intersection({"order_id", "batch_id", "symbol", "limit"}):
            raise ValueError("ACCOUNT_SYNC_ORDER_FILTER_CONFLICT")
        return self


class TradeSyncResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["wealthpilot.trade-sync.v1"]
    synthetic: bool
    queried_at: str
    status: Literal["ok","partial"]
    scope: str
    items: list[dict]


class TradeHistoryQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    account_ref: str | None = Field(default=None,pattern=r'^history_account_[0-9a-f]{24}$')
    symbol: str | None = Field(default=None,pattern=r'^[A-Za-z0-9:._-]{1,128}$')
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    limit: int = Field(default=50,ge=1,le=200,strict=True)
    offset: int = Field(default=0,ge=0,le=10000,strict=True)
    snapshot_id: str | None = Field(default=None,pattern=r'^asset-view:v1:[1-9][0-9]{0,17}$')

    @model_validator(mode='after')
    def interval(self):
        if self.start:self.start=self.start.astimezone(timezone.utc)
        if self.end:self.end=self.end.astimezone(timezone.utc)
        if self.start and self.end and not 0 < (self.end-self.start).total_seconds() <= 3660*86400:
            raise ValueError('HISTORY_COVERAGE_INVALID')
        return self


class TradeHistoryResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    uncertain_events: list[dict] = Field(default_factory=list)
    schema_version: Literal['wealthpilot.trade-history.v1']
    synthetic: bool
    queried_at: str
    snapshot_id: str | None
    status: Literal['ok','partial']
    issues: list[str]
    scope: str
    accounts: list[dict]
    items: list[dict]
    attribution: list[dict]
    coverage: list[dict]
    total: int
    next_offset: int | None


class TradePreview(ExplicitOrder):
    broker: str
    account_scope: str
    time_in_force: Literal["GTC"]
    price_basis: str
    estimated_notional: Decimal
    fees: str
    execution_path: str


class RiskPreview(BaseModel):
    passed: bool
    requires_confirmation: bool
    warnings: list[dict]
    confirmation_text_required: str | None
    discipline_available: bool
    fx_rate_to_cny: str
    fx_basis: str


class OrderState(BaseModel):
    order_id: str
    strategy_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: int
    filled_quantity: int
    status: str
    broker: str
    limit_price: str | None
    avg_filled_price: str | None
    updated_at: str


class TradeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["wealthpilot.trade.v1"] = "wealthpilot.trade.v1"
    synthetic: bool
    broker: str
    draft_id: str
    draft_status: str
    preview_hash: str
    preview: TradePreview
    risk: RiskPreview
    orders: list[OrderState]
    queried_at: str


class TradabilityResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal['wealthpilot.tradability.v1']
    synthetic: bool
    queried_at: str
    broker: Literal['ibkr','tiger']
    account_ref: str | None
    accounts: list[dict]
    tradability: Literal['YES','NO','UNKNOWN']
    purpose: Literal['BUY_STOCK_OR_ETF']
    instrument: dict | None
    supported_order_types: list[str] | None
    trading_hours: dict | None
    minimum_quantity: float | None
    fees: dict
    evidence_source: str
    evidence_at: str | None
    issues: list[str]
    limitations: list[str]
