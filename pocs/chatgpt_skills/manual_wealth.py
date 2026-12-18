"""Explicit confirmation contract for the private manual-wealth bridge."""
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from pocs.chatgpt_skills.prepare import PrepareClient


class ManualWealthUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    asset_ref: str = Field(min_length=1, max_length=256)
    record_version: str = Field(min_length=1, max_length=256)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    original_value: str = Field(pattern=r"^(0|[1-9][0-9]{0,12})(\.[0-9]{1,2})?$", max_length=64)
    value_as_of: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    update_source: Literal["MANUAL", "PDF", "SCREENSHOT"]

    @field_validator("value_as_of")
    @classmethod
    def valid_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value


Updates = Annotated[list[ManualWealthUpdate], Field(min_length=1, max_length=50)]


class PreviewManualWealthUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    updates: Updates


class CommitManualWealthUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preview_token: str = Field(min_length=1, max_length=512)
    fingerprint: str = Field(min_length=1, max_length=256)
    confirmation: str = Field(min_length=1, max_length=2000, pattern=r"\S")


ERRORS = frozenset({
    "MANUAL_WEALTH_FORBIDDEN", "MANUAL_WEALTH_NOT_CONFIGURED",
    "MANUAL_WEALTH_SCOPE_MISMATCH", "MANUAL_WEALTH_UNAVAILABLE",
    "MANUAL_WEALTH_INVALID_INPUT", "MANUAL_WEALTH_VERSION_CONFLICT",
    "MANUAL_WEALTH_INELIGIBLE", "MANUAL_WEALTH_FX_UNAVAILABLE",
    "MANUAL_WEALTH_PREVIEW_EXPIRED", "MANUAL_WEALTH_CONTENT_CHANGED",
    "MANUAL_WEALTH_CONFIRMATION_REQUIRED", "MANUAL_WEALTH_STORAGE_UNAVAILABLE",
})


class ManualWealthClient(PrepareClient):
    """Reuse private config validation and the no-proxy, no-redirect loopback transport."""

    def __init__(self, path, portfolio_id):
        super().__init__(path)
        self.base = self.base.removesuffix("/asset-analysis") + "/wealth/manual-update"
        self.portfolio_id = portfolio_id

    def preview(self, request):
        return self._request("/preview", request)

    def commit(self, request):
        return self._request("/commit", request)

    def _request(self, path, request):
        try:
            return self._call(path, request.model_dump(mode="json"), safe_errors=ERRORS,
                              headers={"X-WealthPilot-Portfolio": str(self.portfolio_id)})
        except ValueError as exc:
            code = str(exc)
            raise ValueError(code if code in ERRORS else "MANUAL_WEALTH_UNAVAILABLE") from None


_REQUESTS = {"preview_manual_wealth_update": PreviewManualWealthUpdate,
             "commit_manual_wealth_update": CommitManualWealthUpdate}


class ManualWealthProtectedTools:
    request_models = _REQUESTS

    async def list_tools(self):
        tools = await super().list_tools()
        return [
            tool.model_copy(update={"input_schema": self.request_models[tool.name].model_json_schema()})
            if tool.name in self.request_models else tool
            for tool in tools
        ]

    async def call_tool(self, name, arguments, context=None):
        if name in self.request_models:
            from mcp.server.mcpserver.exceptions import ToolError

            try:
                self.request_models[name].model_validate(arguments)
            except ValidationError:
                code = "HSBC_STATEMENT_INVALID_INPUT" if name.endswith("_hsbc_statement") else "MANUAL_WEALTH_INVALID_ARGUMENTS"
                if name.endswith("_hang_seng_cn_statement"):
                    code = "HANG_SENG_STATEMENT_INVALID_INPUT"
                if name.endswith("_guojin_manual_update"):
                    code = "GUOJIN_MANUAL_INVALID_INPUT"
                raise ToolError(code) from None
        return await super().call_tool(name, arguments, context)


def register_tools(server, client, security_meta):
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    def invoke(operation, request):
        try:
            return operation(request)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description=(
            "用户要求更新手工资产余额、公积金、养老金、保险累计实缴保费，或上传截图、PDF 要求更新时先读取现值并预览。Preview an explicit valuation update for existing editable manual wealth records. Use asset_ref "
            "and record_version from the current get_manual_wealth_items result, never a historical snapshot. "
            "Send the original-currency amount as a decimal string and the source valuation date. Show the "
            "complete returned preview, including every change, before asking the user to send its required_confirmation verbatim. "
            "Preview does not update wealth records."
        ))
    def preview_manual_wealth_update(updates: Updates) -> dict:
        return invoke(client.preview, PreviewManualWealthUpdate(updates=updates))

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False),
        description=(
            "Update only the manual valuations shown in the complete preview, using its exact token and fingerprint. "
            "Wait for an actual new user message containing the exact confirmation required by the preview and "
            "pass it verbatim. Never infer or generate confirmation, or reuse consent from a prior preview. "
            "The server checks the submitted text and cannot independently authenticate human intent. "
            "After an uncertain result, read back current records before considering a new preview. "
            "No broker sync, trading, or historical snapshot edits."
        ))
    def commit_manual_wealth_update(preview_token: str, fingerprint: str, confirmation: str) -> dict:
        return invoke(client.commit, CommitManualWealthUpdate(
            preview_token=preview_token, fingerprint=fingerprint, confirmation=confirmation))
