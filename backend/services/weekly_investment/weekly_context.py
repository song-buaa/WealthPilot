"""Small read-only index for V2 weekly reports. Never promote legacy observations."""
from datetime import date, timedelta
from pathlib import Path

from .report_workflow import ReportWorkflow, ReportWorkflowError, period


def _reference(entry):
    if entry is None:
        return None
    return {key: entry[key] for key in ("kind", "cutoff", "revision", "fingerprint")}


def weekly_context(workflow: ReportWorkflow, kind: str, cutoff: date) -> dict:
    """Resolve archived references only. Preview/confirmation recheck the live dependencies."""
    if kind not in {"plan", "review"}:
        raise ReportWorkflowError("INVALID_PERIOD")
    target = period(kind, cutoff)
    weeks = []
    for offset in reversed(range(4 if kind == "plan" else 1)):
        end = cutoff - timedelta(weeks=offset)
        investment = workflow.latest("investment", end, formal_only=True)
        review = workflow.latest("review", end, formal_only=True)
        plan = workflow.latest("plan", end - timedelta(weeks=1), formal_only=True)
        weeks.append(dict(period=period("review", end), investment=_reference(investment),
                          review=_reference(review), plan=_reference(plan)))

    last = weeks[-1]
    required = ["investment"] if kind == "review" else ["investment", "review"]
    missing = [key for key in required if last[key] is None]
    stale = []
    if kind == "plan" and not missing:
        refs = [ref for ref in review["document"]["evidence"]
                if isinstance(ref, dict) and ref.get("kind") == "investment"
                and ref.get("cutoff") == investment["cutoff"]]
        if not refs or any(ref.get("fingerprint") != investment["fingerprint"] for ref in refs):
            stale.append("review")
    assets = Path(__file__).with_name("assets")
    return dict(period=target, weeks=weeks, missing_dependencies=missing,
                sop_version="2.0", template_version="2.0",
                sop_markdown=(assets / "SOP.v2.md").read_text(encoding="utf-8"),
                template_markdown=(assets / f"{kind}-template.v2.md").read_text(encoding="utf-8"),
                stale_dependencies=stale,
                required_evidence=[last[key] for key in required if key not in missing + stale])
