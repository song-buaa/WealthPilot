"""Thin tool registration backed by the existing private loopback bridge."""
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.services.consumption.mcp_contracts import DetailQuery, RUN_ID, SpendingQuery, SyncRequest
from pocs.chatgpt_skills.prepare import PrepareClient
import re


def register(server, config, meta):
    client = PrepareClient(config)
    base = client.base.removesuffix("/api/asset-analysis") + "/api/internal/consumption"
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

    def call(path, query=None):
        try:
            return client._call(path, query.model_dump(mode="json") if query else None, base=base)
        except ValueError:
            raise ToolError("CONSUMPTION_BRIDGE_UNAVAILABLE") from None

    @server.tool(meta=meta, annotations=write, description=(
        "Start a Gmail credit card statement sync only when the user explicitly requests it. "
        "Pass confirmed=true and one unique request_id, reuse it for retries. Returns immediately. "
        "Poll get_consumption_status with the same returned run ID until terminal. "
        "Bank results are independent. Never trigger a sync as part of a spending or status query."
    ))
    def start_consumption_sync(request: SyncRequest) -> dict:
        return call("/sync", request)

    @server.tool(meta=meta, annotations=read, description=(
        "With run_id read the same sync run without starting work. Otherwise read last sync, Gmail authorization, "
        "data freshness, accounts, coverage, held statements and unmatched refunds."
    ))
    def get_consumption_status(run_id: str | None = None) -> dict:
        if run_id and not re.fullmatch(RUN_ID, run_id):
            raise ToolError("INVALID_CONSUMPTION_RUN_ID")
        return call("/runs/" + run_id if run_id else "/quality")

    @server.tool(meta=meta, annotations=read, description=(
        "Existing consumption analytics for up to 24 calendar months. Defaults to 12 ending at the latest "
        "actual consumption data month. Set months=1 for latest, end_month YYYY-MM plus months=1 for one "
        "month, both start_month and end_month for an inclusive month range, or start_date and end_date "
        "for an inclusive day range. Use coverage and comparison flags "
        "when interpreting totals, averages, trend, MoM and primary/secondary category structures."
    ))
    def get_consumption_statistics(query: SpendingQuery) -> dict:
        return call("/statistics", query)

    @server.tool(meta=meta, annotations=read, description=(
        "Page through active net consumption in amount-descending order. Default range is the rolling 12 "
        "data months. Filter by inclusive dates, category, account IDs from status, amount, or "
        "classification_status=NEEDS_REVIEW. Use view=candidates for eligibility review, distinct from "
        "unclassified spending. Returned notes and descriptions are sanitized. No edits."
    ))
    def list_consumption_details(query: DetailQuery) -> dict:
        return call("/details", query)
