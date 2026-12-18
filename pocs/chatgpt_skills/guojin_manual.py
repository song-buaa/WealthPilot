"""Private contract for recording already observed Guojin account facts."""
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pocs.chatgpt_skills.manual_wealth import (
    ERRORS as BRIDGE_ERRORS, CommitManualWealthUpdate, ManualWealthClient,
)


Text = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
DecimalString = Annotated[str, Field(max_length=64, pattern=r"^-?[0-9]+(\.[0-9]+)?$")]


class Holding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    symbol: Text
    quantity: DecimalString
    available_quantity: DecimalString | None = None
    reference_price_hkd: DecimalString | None = None
    broker_cost_hkd: DecimalString | None = None
    broker_market_value_cny: DecimalString | None = None
    broker_pnl_cny: DecimalString | None = None
    name: Text | None = None


class ObservedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: Text
    kind: Literal["EXECUTION", "CASH_TRANSFER", "DIVIDEND"]
    direction: Literal["BUY", "SELL", "IN", "OUT"]
    symbol: Text | None = None
    quantity: DecimalString | None = None
    price_hkd: DecimalString | None = None
    amount_cny: DecimalString | None = None
    fee_hkd: DecimalString | None = None


class GuojinManualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["calibration", "execution", "cash_fact"]
    business_date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    holdings: Annotated[list[Holding], Field(max_length=500)] | None = None
    cash_cny: DecimalString | None = None
    available_cash_cny: DecimalString | None = None
    withdrawable_cash_cny: DecimalString | None = None
    event: ObservedEvent | None = None
    observation_ref: Text

    @field_validator("business_date")
    @classmethod
    def valid_date(cls, value):
        date.fromisoformat(value)
        return value


class PreviewGuojinManualUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request: GuojinManualRequest


REQUESTS = {
    "preview_guojin_manual_update": PreviewGuojinManualUpdate,
    "commit_guojin_manual_update": CommitManualWealthUpdate,
}
ERRORS = BRIDGE_ERRORS | {"GUOJIN_MANUAL_" + reason for reason in (
    "INVALID_INPUT", "NOT_CONFIGURED", "UNAVAILABLE", "ACCOUNT_UNVERIFIED",
    "SCOPE_MISMATCH", "VERSION_CONFLICT", "INELIGIBLE", "CONTENT_CHANGED",
    "PREVIEW_EXPIRED", "CONFIRMATION_REQUIRED", "STORAGE_UNAVAILABLE",
    "EVIDENCE_UNVERIFIED", "EVENT_CONFLICT", "DATE_CONFLICT",
    "INVALID_AMOUNT", "HGT_SYMBOL_REQUIRED", "QUANTITY_INVALID", "DATE_OR_EVIDENCE_INVALID",
    "OLDER_OBSERVATION", "CALIBRATION_REQUIRED", "LIMIT", "EVENT_INVALID", "EVENT_ALREADY_RECORDED",
    "OPERATION_INVALID", "PRICE_UNAVAILABLE", "SCOPE_INVALID", "ACCOUNT_UNPROVEN",
    "PREVIEW_LIMIT", "PUBLICATION_FAILED", "AUTHORITY_ACTIVE",
)}


class GuojinManualClient(ManualWealthClient):
    def __init__(self, path, portfolio_id):
        super().__init__(path, portfolio_id)
        self.base = self.base.removesuffix("/manual-update") + "/guojin-manual"

    def _request(self, path, request):
        try:
            return self._call(path, request.model_dump(mode="json", exclude_unset=True),
                              safe_errors=ERRORS,
                              headers={"X-WealthPilot-Portfolio": str(self.portfolio_id)})
        except ValueError as exc:
            code = str(exc)
            raise ValueError(code if code in ERRORS else "GUOJIN_MANUAL_UNAVAILABLE") from None


def register_tools(server, client, security_meta):
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    def invoke(operation, payload):
        try:
            return operation(payload)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(meta=security_meta,
                 annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
                 description="Preview a manual Guojin account calibration or an already observed execution/cash fact. "
                             "Only use actual user-provided evidence, original date and amounts as decimal strings. "
                             "May retrieve current market quotes and FX for indicative valuation. Do not invent missing facts. "
                             "Never submit or execute orders, transfer cash or sync a broker. "
                             "Show the complete preview and its required_confirmation before requesting confirmation.")
    def preview_guojin_manual_update(request: GuojinManualRequest) -> dict:
        return invoke(client.preview, PreviewGuojinManualUpdate(request=request))

    @server.tool(meta=security_meta,
                 annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
                 description="Record only the exact Guojin manual preview after a new actual user message contains its "
                             "required_confirmation. Pass the token, fingerprint and confirmation verbatim. Never infer "
                             "confirmation. The server checks text, not human identity. If uncertain, reconcile first. "
                             "May retrieve current market quotes and FX for valuation. No order execution, funds transfer or broker synchronization.")
    def commit_guojin_manual_update(preview_token: str, fingerprint: str, confirmation: str) -> dict:
        return invoke(client.commit, CommitManualWealthUpdate(
            preview_token=preview_token, fingerprint=fingerprint, confirmation=confirmation))
