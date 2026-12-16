"""Protected ChatGPT attachment contract for Hang Seng China."""
from .hsbc_statement import ChatGPTFile, CommitStatement, PreviewStatement, STATEMENT_ERRORS, StatementClient

REQUESTS = {"preview_hang_seng_cn_statement": PreviewStatement,
            "commit_hang_seng_cn_statement": CommitStatement}
ERRORS = STATEMENT_ERRORS | {"HANG_SENG_STATEMENT_" + reason for reason in (
    "NOT_CONFIGURED", "ACCOUNT_UNVERIFIED", "PDF_UNVERIFIED", "OLDER_THAN_CURRENT_BALANCE",
    "STORAGE_UNAVAILABLE", "DATE_UNVERIFIED", "INVALID_INPUT", "CONFIRMATION_REQUIRED",
    "PREVIEW_EXPIRED", "CONTENT_CHANGED", "VERSION_CONFLICT", "DATE_CONFLICT", "ARCHIVE_MISMATCH",
    "UNAVAILABLE", "NOTICE_SCAN_LIMIT", "SAME_DAY_BALANCE_UNVERIFIED",
)} | {"HANG_SENG_ACCOUNT_BINDING_UNVERIFIED", "HANG_SENG_FX_UNAVAILABLE"}


class HangSengStatementClient(StatementClient):
    def __init__(self, path, portfolio_id):
        super().__init__(path, portfolio_id)
        self.base = self.base.removesuffix("/hsbc-statement") + "/hang-seng-cn/statement"

    def _request(self, path, request):
        try:
            return self._call(path, request.model_dump(mode="json"), safe_errors=ERRORS,
                              headers={"X-WealthPilot-Portfolio": str(self.portfolio_id)}, timeout=20)
        except ValueError as exc:
            code = str(exc)
            raise ValueError(code if code in ERRORS else "HANG_SENG_STATEMENT_UNAVAILABLE") from None


def register_tools(server, client, security_meta):
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    def invoke(operation, payload):
        try:
            return operation(payload)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(meta={**security_meta, "openai/fileParams": ["file"]},
                 annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
                 description="Preview an original user-attached Hang Seng China bank statement PDF. Show all "
                             "balance differences and the exact confirmation text. This step never writes.")
    def preview_hang_seng_cn_statement(file: ChatGPTFile) -> dict:
        return invoke(client.preview, PreviewStatement(file=file))

    @server.tool(meta=security_meta,
                 annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False),
                 description="Commit the exact Hang Seng China statement preview only after the user sends "
                             "its confirmation text in a new message. Relay the text verbatim. Never infer "
                             "confirmation. The server checks the text, not the human identity. Preview expires "
                             "in 15 minutes. Reconcile an uncertain response or retry the identical confirmation.")
    def commit_hang_seng_cn_statement(preview_token: str, fingerprint: str, confirmation: str) -> dict:
        return invoke(client.commit, CommitStatement(preview_token=preview_token, fingerprint=fingerprint,
                                                     confirmation=confirmation))
