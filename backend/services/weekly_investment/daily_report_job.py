"""Generate the two daily V2 HTML drafts from closed, qualified evidence."""
from contextlib import closing
from datetime import date, datetime, timedelta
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


def _coverage(metrics):
    """Compare business qualifications, never changing presentation, clocks or prices."""
    covered = set()
    for window, data in metrics.items():
        if not isinstance(data, dict):
            continue
        for group in data.get("sources", []):
            for field in ("coverage", "principal_coverage", "attribution_coverage"):
                grade = group.get(field)
                if grade in ("PARTIAL", "COMPLETE"):
                    covered.add((window, group["source"], field))
                if grade == "COMPLETE":
                    covered.add((window, group["source"], field, grade))
        ref = data.get("decision_reference") or {}
        for account in ref.get("accounts", []):
            estimate = account.get("conditional_estimate") or {}
            # A native zero approximation may enter a subtotal without
            # supplying a comparable rate. Track end marks and eligibility
            # separately so late evidence cannot overwrite a stronger draft.
            for side in ("opening", "closing"):
                mark = account.get(side) or {}
                if mark.get("value") is not None:
                    covered.add((window, account["source"], side))
                    if mark.get("status") == "KNOWN":
                        covered.add((window, account["source"], side, "KNOWN"))
            if estimate.get("source_coverage") == "BOUND_ACCOUNT":
                covered.add((window, account["source"], "bound"))
            for metric in ("net_investment_gain", "modified_dietz"):
                fact = estimate.get("performance", {}).get(metric) or {}
                if fact.get("value") is not None:
                    covered.add((window, account["source"], metric))
                    if fact.get("status") == "KNOWN":
                        covered.add((window, account["source"], metric, "KNOWN"))
            if (account.get("flexible_reference") or {}).get("quantity_bridge") == "RECONCILED_CONDITIONAL_SCOPE":
                covered.add((window, account["source"], "wallet"))
        for portfolio, key in ((data.get("portfolio"), "net_investment_gain"),
                               (ref.get("decision_portfolio"), "conditional_six_source_net_gain")):
            if ((portfolio or {}).get(key) or {}).get("value") is not None:
                covered.add((window, "portfolio", key))
        if any((r.get("conditional_estimate") or {}).get("assumptions")
               and "BROKER_NET_LIQUIDATION_BJT_OBSERVATION" in r["conditional_estimate"]["assumptions"]
               for r in ref.get("accounts", [])):
            covered.add((window, "IBKR", "BOUND_NAV"))
        activity = data.get("trade_activity") or {}
        if activity.get("status") == "COMPLETE":
            covered.add((window, "trades", "complete"))
        for fill in activity.get("executions", []):
            if fill.get("event_ref"):
                covered.add((window, "execution", fill["event_ref"]))
                for name in ("realized_pnl", "buy_since_fill_pnl"):
                    if isinstance(fill.get(name), dict) and fill[name].get("amount") is not None:
                        covered.add((window, fill["event_ref"], name))
        for item in activity.get("coverage", []):
            if item.get("status") in ("COMPLETE", "PARTIAL"):
                covered.add((window, "trade_coverage", item["source"]))
            if item.get("status") == "COMPLETE":
                covered.add((window, "trade_complete", item["source"]))
    return covered


def _account_ready(account):
    estimate = account.get("conditional_estimate") or {}
    performance = estimate.get("performance") or {}
    if estimate.get("source_coverage") != "BOUND_ACCOUNT":
        return False
    for metric in ("net_investment_gain", "modified_dietz"):
        value = performance.get(metric) or {}
        if value.get("status") not in {"ESTIMATED", "KNOWN"} or value.get("value") is None:
            return False
    return all((account.get(side) or {}).get("value") is not None for side in ("opening", "closing"))


def _waiting(metrics):
    primary = metrics["report"]
    if not primary.get("sources"):
        return ((primary.get("portfolio") or {}).get("net_investment_gain") or {}).get("value") is None
    accounts = (primary.get("decision_reference") or {}).get("accounts", [])
    # A shell estimate or repeated owner never releases the early slot.
    from ..portfolio_history.daily_state import SOURCES
    return (len(accounts) != len(SOURCES) or {a["source"] for a in accounts} != set(SOURCES)
            or any(not _account_ready(a) for a in accounts)
            or (primary.get("trade_activity") or {}).get("status") != "COMPLETE"
            or not ((primary.get("decision_reference") or {}).get("decision_portfolio") or {}).get(
                "conditional_six_source"))


def _economic_change(previous, current):
    """Re-evaluate dated evidence even when the same accounts still qualify."""
    def proof(data, window, source):
        rows = (data[window].get("decision_reference") or {}).get("accounts", ())
        return {ref for row in rows if row["source"] == source
                for ref in (row.get("conditional_estimate") or {}).get("evidence_refs", ())}

    def facts(metrics):
        for window, data in metrics.items():
            if not isinstance(data, dict):
                continue
            ref = data.get("decision_reference") or {}
            for account in ref.get("accounts", ()):
                estimate = account.get("conditional_estimate") or {}
                for metric in ("net_investment_gain", "net_external_flow", "modified_dietz"):
                    value = (estimate.get("performance") or {}).get(metric) or {}
                    if value.get("value") is not None:
                        yield (window, account["source"], metric), (value.get("status"), value["value"])
                if estimate.get("dietz", {}).get("flows"):
                    yield (window, account["source"], "principal"), estimate["dietz"]["flows"]

    old, new = dict(facts(previous)), dict(facts(current))
    if not old.keys() <= new.keys() or any(
            old[key][0] == "KNOWN" and new[key][0] != "KNOWN"
            for key in old if key[2] != "principal"):
        return False
    # A payload timestamp, a changed quote, or a re-ordered list of references
    # alone must not consume the only automatic supplement.
    for (window, source, name), value in new.items():
        if old.get((window, source, name)) == value:
            continue
        if proof(current, window, source) - proof(previous, window, source):
            return True
    return False


def draft(service, kind, cutoff, source, *, slot=None):
    qualified = source_qualification(kind, service.portfolio_id, cutoff, source)
    existing = service.latest(kind, cutoff)
    natural = kind == "investment" and slot is not None
    parent = None
    if existing is not None:
        # Do not replace a user-edited, reviewed, or already archived revision.
        document = existing["document"]
        if (document.get("template_version") == CURRENT_TEMPLATES[kind]
                and document.get("evidence") == qualified["required_evidence"]
                and document.get("metrics") == qualified["required_metrics"]):
            return existing, "REUSED"
        if not natural or slot < 28 or not service.natural_parent(cutoff):
            raise ValueError("DAILY_REPORT_EXISTING_VERSION")
        before, after = document["metrics"], qualified["required_metrics"]
        old, new = _coverage(before), _coverage(after)
        if (document.get("template_version") != CURRENT_TEMPLATES[kind] or not old <= new
                or (old == new and not _economic_change(before, after))):
            return existing, "NO_IMPROVEMENT"
        parent = existing["fingerprint"]
    elif natural and slot < 25 and _waiting(qualified["required_metrics"]):
        raise ValueError("WAITING_FOR_CLOSED_EVIDENCE")
    document = dict(markdown="待审阅日报", metrics=qualified["required_metrics"],
                    charts=source["document"]["charts"] if kind == "wealth" else [],
                    evidence=qualified["required_evidence"], template_version=CURRENT_TEMPLATES[kind])
    companion = ReportText()
    companion.feed(render(kind, cutoff, document).decode("utf-8"))
    document["markdown"] = companion.markdown()
    # Bind validation to precisely the source used to render this immutable draft.
    service.source_reader_html = lambda requested_kind, day: source if (requested_kind, day) == (kind, cutoff) else None
    return service.preview(kind, cutoff, document, expected_parent=parent, natural=natural), (
        "SUPPLEMENTED" if parent else "CREATED")


def run(database, contract, *, now=None):
    from app.shared_sqlite import load_contract
    from backend.services.daily_wealth.report_input import read_report_input
    from backend.services.portfolio_history.report_input import read_report_inputs

    now = now or datetime.now(BJT)
    local = now.astimezone(BJT)
    cutoff = local.date()
    scheduled = local.replace(hour=22, minute=50, second=0, microsecond=0)
    late = scheduled <= local <= scheduled + timedelta(seconds=60)
    if not late and (local.weekday() == 6 or local.hour != 0 or not 13 <= local.minute < 30):
        return {}
    folder = Path(contract).parent
    pid = load_contract(contract)["portfolio_id"]
    config = read_config(folder, pid)
    if not config or not config["enable_writes"] or not config.get("auto_daily_html_first_cutoff"):
        return {}
    if cutoff < date.fromisoformat(config["auto_daily_html_first_cutoff"]):
        return {}
    if late:
        return _late_windows(database, contract, pid, config, cutoff, read_report_inputs)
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
                record, action = draft(service, kind, cutoff, source, slot=local.minute)
            result[kind] = {"action": action, "status": record["status"], "revision": record["revision"],
                            "fingerprint": record["fingerprint"], "sha256": record["document"]["html_artifact"]["sha256"]}
            LOG.info("Daily HTML %s %s %s revision=%s sha256=%s at=%s", cutoff, kind, action,
                     record["revision"], result[kind]["sha256"], datetime.now(BJT).isoformat())
        except Exception as exc:
            # Do not let one unavailable source block the other report or the original B-1 job.
            reason = str(exc) if re.fullmatch(r"[A-Z][A-Z0-9_]{2,100}", str(exc)) else type(exc).__name__
            result[kind] = {"action": "NOT_READY", "error": reason}
            LOG.warning("Daily HTML %s %s unavailable (%s)", cutoff, kind, reason)
    # One bounded previous daily window. The regular 22:00 read can supply
    # yesterday's NY close. Sunday has no daily draft of its own.
    if local.minute == 28:
        prior = cutoff - timedelta(days=2 if local.weekday() == 0 else 1)
        if prior >= date.fromisoformat(config["auto_daily_html_first_cutoff"]):
            try:
                with closing(ReportWorkflow(config["root"], pid, DEFAULT_QUOTA)) as service:
                    if service.natural_parent(prior):
                        source = read_report_inputs(database, pid, prior, database_contract=contract, html=True)
                        if config != read_config(folder, pid) or load_contract(contract)["portfolio_id"] != pid:
                            raise ValueError("DAILY_REPORT_SCOPE_CHANGED")
                        record, action = draft(service, "investment", prior, source, slot=local.minute)
                        LOG.info("Daily HTML previous %s %s revision=%s", prior, action, record["revision"])
            except Exception as exc:
                LOG.warning("Daily HTML prior evidence check %s unavailable (%s)", prior, type(exc).__name__)
    return result


def _late_windows(database, contract, pid, config, cutoff, reader):
    """Bounded replay on the same job after normal broker archives, including weekends."""
    from app.shared_sqlite import load_contract

    start = date.fromisoformat(config["auto_daily_html_first_cutoff"])
    folder = Path(contract).parent
    result = {}
    # The Friday book can arrive on the Monday read. Include the latest
    # completed Sunday separately, even after its underlying daily slot ages out.
    weekly = cutoff - timedelta(days=(cutoff.weekday() + 1) % 7)
    for day in sorted({cutoff - timedelta(days=i) for i in range(4)} | {weekly}, reverse=True):
        if day < start:
            continue
        try:
            is_daily = day.weekday() != 6
            source = reader(database, pid, day, database_contract=contract, html=is_daily)
            if config != read_config(folder, pid) or load_contract(contract)["portfolio_id"] != pid:
                raise ValueError("DAILY_REPORT_SCOPE_CHANGED")
            source_qualification("investment", pid, day, source)
            day_report = source["metrics"]["report"]
            benchmark = day_report.get("decision_reference") or {}
            count = sum(_account_ready(account) for account in benchmark.get("accounts", ()))
            action = "RECALCULATED"
            if is_daily:
                with closing(ReportWorkflow(config["root"], pid, DEFAULT_QUOTA)) as service:
                    if service.natural_parent(day):
                        _, action = draft(service, "investment", day, source, slot=28)
            result[str(day)] = action
            LOG.info("Investment late evidence %s %s accounts=%d digest=%s",
                     day, action, count, source["input_digest"])
        except Exception as exc:
            result[str(day)] = "UNAVAILABLE"
            LOG.warning("Investment late evidence %s unavailable (%s)", day, type(exc).__name__)
    return result


def register_scheduler(scheduler, database, contract):
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.combining import OrTrigger

    def execute():
        try:
            run(database, contract)
        except (OSError, ValueError, RuntimeError) as exc:
            LOG.error("Daily HTML gate unavailable (%s)", type(exc).__name__)

    trigger = OrTrigger([
        CronTrigger(day_of_week="mon-sat", hour=0, minute="13,17,21,25,28", timezone=BJT),
        CronTrigger(hour=22, minute=50, timezone=BJT),
    ])
    scheduler.add_job(execute, trigger, id="daily_report_workflow_html", replace_existing=True, max_instances=1,
                      coalesce=True, misfire_grace_time=60)
