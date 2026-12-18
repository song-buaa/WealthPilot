"""MCP transport contract for a user-supplied HSBC statement."""
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pocs.chatgpt_skills.manual_wealth import ERRORS, CommitManualWealthUpdate, ManualWealthClient


class ChatGPTFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    download_url: str = Field(min_length=1, max_length=8192)
    file_id: str = Field(min_length=1, max_length=512)
    mime_type: str = Field(default="", max_length=128)
    file_name: str = Field(default="", max_length=255)


class PreviewStatement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    file: ChatGPTFile


class BalanceCalibration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    balance_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    savings_hkd: str = Field(pattern=r"^\d{1,15}(?:\.\d{1,2})?$")
    savings_usd: str = Field(pattern=r"^\d{1,15}(?:\.\d{1,2})?$")
    term_hkd: str = Field(pattern=r"^\d{1,15}(?:\.\d{1,2})?$")


class HSBCPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    file: ChatGPTFile | None = None
    calibration: BalanceCalibration | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.file is None) == (self.calibration is None):
            raise ValueError("HSBC_STATEMENT_INVALID_INPUT")
        return self


class CommitStatement(CommitManualWealthUpdate):
    """Separate statement confirmation endpoint and token namespace."""


REQUESTS = {"preview_hsbc_statement": HSBCPreviewRequest, "commit_hsbc_statement": CommitStatement}
STATEMENT_ERRORS = ERRORS | {
    "HSBC_STATEMENT_NOT_CONFIGURED", "HSBC_STATEMENT_INVALID_FILE",
    "HSBC_STATEMENT_DOWNLOAD_UNAVAILABLE", "HSBC_STATEMENT_FILE_TOO_LARGE",
    "HSBC_STATEMENT_UNAVAILABLE", "HSBC_STATEMENT_INVALID_INPUT",
    "HSBC_STATEMENT_INVALID_ATTACHMENT_URL", "HSBC_STATEMENT_ATTACHMENT_HOST_MISMATCH",
    "HSBC_STATEMENT_ATTACHMENT_MIME_UNSUPPORTED", "HSBC_STATEMENT_RESPONSE_MIME_UNSUPPORTED",
    "HSBC_STATEMENT_RESPONSE_ENCODING_UNSUPPORTED", "HSBC_STATEMENT_RESPONSE_LENGTH_MISMATCH",
    "HSBC_STATEMENT_PDF_SIGNATURE_MISMATCH",
    "HSBC_STATEMENT_PREVIEW_EXPIRED", "HSBC_STATEMENT_CONTENT_CHANGED",
    "HSBC_STATEMENT_CONFIRMATION_REQUIRED", "HSBC_STATEMENT_STORAGE_UNAVAILABLE",
    "HSBC_STATEMENT_INELIGIBLE", "HSBC_STATEMENT_IDENTITY_UNVERIFIED",
    "HSBC_STATEMENT_HKD_SAVINGS_SCOPE_UNVERIFIED", "HSBC_STATEMENT_NOTICE_SCAN_LIMIT",
    "HSBC_STATEMENT_FX_UNAVAILABLE", "HSBC_STATEMENT_PDF_UNVERIFIED",
    "HSBC_STATEMENT_OLDER_THAN_CURRENT_BASELINE", "HSBC_STATEMENT_VERSION_CONFLICT",
    "HSBC_STATEMENT_STATEMENT_DATE_CONFLICT", "HSBC_STATEMENT_ARCHIVE_MISMATCH",
}


class StatementClient(ManualWealthClient):
    def __init__(self, path, portfolio_id):
        super().__init__(path, portfolio_id)
        self.base = self.base.removesuffix("/manual-update") + "/hsbc-statement"

    def _request(self, path, request):
        try:
            return self._call(path, request.model_dump(mode="json", exclude_none=True), safe_errors=STATEMENT_ERRORS,
                              headers={"X-WealthPilot-Portfolio": str(self.portfolio_id)}, timeout=20)
        except ValueError as exc:
            code = str(exc)
            raise ValueError(code if code in STATEMENT_ERRORS else "HSBC_STATEMENT_UNAVAILABLE") from None


def register_tools(server, client, security_meta):
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    def invoke(operation, request):
        try:
            return operation(request)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(meta={**security_meta, "openai/fileParams": ["file"]},
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
        description=(
            "Preview a user-attached original HSBC Hong Kong monthly statement PDF. Use only a file supplied "
            "through ChatGPT attachment handling, or supply calibration with the user-confirmed balance date and all three original-currency balances. Choose exactly one. Present all proposed changes and the exact confirmation "
            "phrase. Preview does not change balances. HOST_OBSERVED only identifies the attachment host; "
            "no file was downloaded and no preview or confirmation is available. "
            "ATTACHMENT_HOST_NOT_PINNED means validation stopped before download. "
            "Report only the returned host and status, and do not retry automatically."
        ))
    def preview_hsbc_statement(file: ChatGPTFile | None = None, calibration: BalanceCalibration | None = None) -> dict:
        return invoke(client.preview, HSBCPreviewRequest(file=file, calibration=calibration))

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False),
        description=(
            "Apply the reviewed HSBC statement using its exact preview token and fingerprint. Wait until the "
            "user sends the exact required confirmation in a new message, then relay it verbatim. The server "
            "checks the text and cannot independently authenticate human intent. The preview expires after 15 "
            "minutes. After an uncertain response, reconcile the result or retry the identical confirmation."
        ))
    def commit_hsbc_statement(preview_token: str, fingerprint: str, confirmation: str) -> dict:
        return invoke(client.commit, CommitStatement(
            preview_token=preview_token, fingerprint=fingerprint, confirmation=confirmation))
