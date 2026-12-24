"""Generate the two daily V2 HTML drafts from closed, qualified evidence."""
from contextlib import closing
from datetime import date, datetime
from html import escape
from html.parser import HTMLParser
import logging
import re
from pathlib import Path

from .archive import DEFAULT_QUOTA
from .daily_html import CURRENT_TEMPLATES, render
from .report_config import read_config
from .report_workflow import BJT, ReportWorkflow, source_qualification

LOG = logging.getLogger(__name__)
KINDS = ("wealth", "investment")


class ReportText(HTMLParser):
    """Text/Markdown companion to the same fixed structured HTML rendering."""
    def __init__(self):
        super().__init__()
        self.in_main = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.in_main = True
        if not self.in_main:
            return
        if tag in {"h1", "h2", "h3"}:
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in {"div", "p", "tr", "br", "li"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag == "main":
            self.in_main = False
        elif self.in_main and tag in {"h1", "h2", "h3", "p", "tr", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_main:
            self.parts.append(escape(data, quote=False))

    def markdown(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip()) + "\n"


def draft(service, kind, cutoff, source):
    qualified = source_qualification(kind, service.portfolio_id, cutoff, source)
    existing = service.latest(kind, cutoff)
    if existing is not None:
        # Do not replace a user-edited, reviewed, or already archived revision.
        document = existing["document"]
        if (document.get("template_version") == CURRENT_TEMPLATES[kind]
                and document.get("evidence") == qualified["required_evidence"]
                and document.get("metrics") == qualified["required_metrics"]):
            return existing, "REUSED"
        raise ValueError("DAILY_REPORT_EXISTING_VERSION")
    document = dict(markdown="待审阅日报", metrics=qualified["required_metrics"],
                    charts=source["document"]["charts"] if kind == "wealth" else [],
                    evidence=qualified["required_evidence"], template_version=CURRENT_TEMPLATES[kind])
    companion = ReportText()
    companion.feed(render(kind, cutoff, document).decode("utf-8"))
    document["markdown"] = companion.markdown()
    # Bind validation to precisely the source used to render this immutable draft.
    service.source_reader_html = lambda requested_kind, day: source if (requested_kind, day) == (kind, cutoff) else None
    return service.preview(kind, cutoff, document), "CREATED"


def run(database, contract, *, now=None):
    from app.shared_sqlite import load_contract
    from backend.services.daily_wealth.report_input import read_report_input
    from backend.services.portfolio_history.report_input import read_report_inputs

    now = now or datetime.now(BJT)
    local = now.astimezone(BJT)
    cutoff = local.date()
    if local.weekday() == 6 or local.hour != 0 or not 13 <= local.minute < 30:
        return {}
    folder = Path(contract).parent
    pid = load_contract(contract)["portfolio_id"]
    config = read_config(folder, pid)
    if not config or not config["enable_writes"] or not config.get("auto_daily_html_first_cutoff"):
        return {}
    if cutoff < date.fromisoformat(config["auto_daily_html_first_cutoff"]):
        return {}
    result = {}
    readers = {
        "wealth": lambda: read_report_input(folder, pid, cutoff, html=True),
        "investment": lambda: read_report_inputs(database, pid, cutoff, database_contract=contract, html=True),
    }
    for kind in KINDS:
        try:
            source = readers[kind]()
            if config != read_config(folder, pid) or load_contract(contract)["portfolio_id"] != pid:
                raise ValueError("DAILY_REPORT_SCOPE_CHANGED")
            with closing(ReportWorkflow(config["root"], pid, DEFAULT_QUOTA)) as service:
                record, action = draft(service, kind, cutoff, source)
            result[kind] = {"action": action, "status": record["status"], "revision": record["revision"],
                            "fingerprint": record["fingerprint"], "sha256": record["document"]["html_artifact"]["sha256"]}
            LOG.info("Daily HTML %s %s %s revision=%s sha256=%s at=%s", cutoff, kind, action,
                     record["revision"], result[kind]["sha256"], datetime.now(BJT).isoformat())
        except Exception as exc:
            # Do not let one unavailable source block the other report or the original B-1 job.
            reason = str(exc) if re.fullmatch(r"[A-Z][A-Z0-9_]{2,100}", str(exc)) else type(exc).__name__
            result[kind] = {"action": "NOT_READY", "error": reason}
            LOG.warning("Daily HTML %s %s unavailable (%s)", cutoff, kind, reason)
    return result


def register_scheduler(scheduler, database, contract):
    from apscheduler.triggers.cron import CronTrigger

    def execute():
        try:
            run(database, contract)
        except (OSError, ValueError, RuntimeError) as exc:
            LOG.error("Daily HTML gate unavailable (%s)", type(exc).__name__)

    scheduler.add_job(execute, CronTrigger(day_of_week="mon-sat", hour=0, minute="13,17,21,25,28", timezone=BJT),
                      id="daily_report_workflow_html", replace_existing=True, max_instances=1,
                      coalesce=True, misfire_grace_time=60)
