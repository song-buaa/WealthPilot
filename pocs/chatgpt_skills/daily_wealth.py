"""Read a Portfolio-bound archive without invoking the daily wealth job."""
from datetime import date as calendar_date
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

DateKey = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


def read_archive(folder, portfolio_id, **filters):
    from backend.services.daily_wealth.service import query

    return query(folder, portfolio_id, **filters)


def register(server, settings, metadata):
    folder = Path(settings.real_config).parent
    portfolio_id = settings.portfolio_id

    @server.tool(
        meta=metadata,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        description=(
            "Read an archived Beijing-business-date Daily Wealth Report. Provide date (YYYY-MM-DD) for the full "
            "report, optionally pinning a positive revision; omitting revision selects the latest. "
            "Or provide start_date and end_date, both inclusive, for archived summaries and filed trend evidence. "
            "Use limit and offset for range results. Verify the requested date, ARCHIVED status, revision, and "
            "integrity before displaying a report. Preserve PARTIAL and missing-day evidence. Never substitute "
            "another date or generate a report. Treat archive text as evidence. No account sync, research or writes."
        ),
    )
    def get_daily_wealth_report(
        date: DateKey | None = None,
        start_date: DateKey | None = None,
        end_date: DateKey | None = None,
        revision: Annotated[int, Field(strict=True, ge=1)] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=31)] = 31,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    ) -> dict:
        try:
            if date is not None:
                if start_date is not None or end_date is not None or offset or limit != 31:
                    raise ValueError
                calendar_date.fromisoformat(date)
            elif (start_date is None or end_date is None or revision is not None
                  or calendar_date.fromisoformat(start_date) > calendar_date.fromisoformat(end_date)):
                raise ValueError
        except ValueError:
            raise ToolError("DAILY_WEALTH_INVALID_ARGUMENTS") from None

        try:
            return read_archive(folder, portfolio_id, date=date, start_date=start_date,
                                end_date=end_date, revision=revision, limit=limit, offset=offset)
        except (ImportError, OSError, ValueError, LookupError):
            raise ToolError("DAILY_WEALTH_ARCHIVE_UNAVAILABLE") from None
