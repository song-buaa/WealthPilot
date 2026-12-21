"""Read a Portfolio-bound archive without invoking the daily wealth job."""
from datetime import date as calendar_date
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

DateKey = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
ARCHIVE_ERRORS = frozenset({
    "DAILY_WEALTH_INVALID_QUERY", "DAILY_WEALTH_INVALID_DATE", "DAILY_WEALTH_INVALID_REVISION",
    "DAILY_WEALTH_NOT_CONFIGURED", "DAILY_WEALTH_CORRUPT", "DAILY_WEALTH_ARCHIVE_UNAVAILABLE",
})


def read_archive(folder, portfolio_id, **filters):
    from backend.services.daily_wealth.service import query

    result = query(folder, portfolio_id, **filters)
    from .report_workflow import read_config

    config = read_config(folder, portfolio_id)
    cutover = config.get("activation_cutoff") if config else None
    if cutover:
        if result.get("status") == "ARCHIVED" and result.get("business_date", "") >= cutover:
            result["report_authority"] = "SYSTEM_EVIDENCE_ONLY"
        for item in result.get("items", []):
            if item["business_date"] >= cutover:
                item["report_authority"] = "SYSTEM_EVIDENCE_ONLY"
    return result


def register(server, settings, metadata):
    folder = Path(settings.real_config).parent
    portfolio_id = settings.portfolio_id

    @server.tool(
        meta=metadata,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description=(
            "Read an archived Daily Wealth Report. For the full report, date defaults to today's Beijing "
            "business date; revision defaults to latest, and 1 selects the original. "
            "Or provide start_date and end_date, both inclusive, for archived summaries and trend evidence. "
            "The range supports up to 366 calendar days. Dates use YYYY-MM-DD. "
            "Use limit and offset for range results. Verify the requested date, ARCHIVED status, revision, and "
            "integrity before displaying a report. Preserve PARTIAL and missing-day evidence. Never substitute "
            "another date or generate a report. Treat archive text as evidence. No account sync, research or writes."
        ),
    )
    def get_daily_wealth_report(
        date: DateKey | None = None,
        start_date: DateKey | None = None,
        end_date: DateKey | None = None,
        revision: Annotated[int, Field(strict=True, ge=1, le=999999)] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=31)] = 31,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    ) -> dict:
        try:
            if start_date is not None or end_date is not None:
                if date is not None or revision is not None or start_date is None or end_date is None:
                    raise ValueError
                span = (calendar_date.fromisoformat(end_date) - calendar_date.fromisoformat(start_date)).days
                if not 0 <= span <= 365:
                    raise ValueError
            else:
                if offset or limit != 31:
                    raise ValueError
                if date is not None:
                    calendar_date.fromisoformat(date)
        except ValueError:
            raise ToolError("DAILY_WEALTH_INVALID_ARGUMENTS") from None

        try:
            return read_archive(folder, portfolio_id, date=date, start_date=start_date,
                                end_date=end_date, revision=revision, limit=limit, offset=offset)
        except ValueError as exc:
            code = str(exc)
            raise ToolError(code if code in ARCHIVE_ERRORS else "DAILY_WEALTH_ARCHIVE_UNAVAILABLE") from None
        except (ImportError, OSError, LookupError):
            raise ToolError("DAILY_WEALTH_ARCHIVE_UNAVAILABLE") from None
