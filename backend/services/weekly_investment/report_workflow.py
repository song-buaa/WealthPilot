"""V2 report confirmation contract, shared with the existing report archive.

The original automatic observations are evidence inputs. This store owns only
user-facing report versions and their explicit confirmation, not source facts.
"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
import re
from zoneinfo import ZoneInfo

from .archive import Archive, ReportFiles
from .daily_html import HTML_TEMPLATES, make_artifact, verify_artifact

BJT = ZoneInfo("Asia/Shanghai")
SCHEMA = "wealthpilot.report-workflow.v2"
MAX_DOCUMENT = 1024 * 1024
KINDS = {"investment", "wealth", "review", "plan"}
SOURCE_KINDS = {"investment", "wealth"}
SOURCE_BINDING = "report_source_binding"


class ReportWorkflowError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


def period(kind, cutoff):
    """Cutoff is the exclusive Beijing business boundary, not a market close."""
    if kind not in KINDS or type(cutoff) is not date:
        raise ReportWorkflowError("INVALID_PERIOD")
    if kind in {"review", "plan"} and cutoff.weekday() != 6:
        raise ReportWorkflowError("WEEKLY_BOUNDARY_REQUIRED")
    weekly = cutoff.weekday() == 6
    start = cutoff - timedelta(days=7 if weekly else 1)
    # For a plan the cutoff identifies the completed week it consumes.
    if kind == "plan":
        start, end = cutoff, cutoff + timedelta(days=7)
    else:
        end = cutoff
    result = {"start": start.isoformat(), "end_exclusive": end.isoformat(),
              "timezone": "Asia/Shanghai", "frequency": "weekly" if weekly else "daily"}
    if weekly:
        iso = (start + timedelta(days=1)).isocalendar()
        result.update(year=iso.year, week=iso.week)
    return result


def investment_windows(cutoff, *, html=False):
    """Use the last included Beijing day to select calendar month and year."""
    target = period("investment", cutoff)
    last = cutoff - timedelta(days=1)
    starts = {
        "report": date.fromisoformat(target["start"]),
        "month_to_date": last.replace(day=1),
        "year_to_date": last.replace(month=1, day=1),
        **({"last_30_days": cutoff - timedelta(days=30),
            "last_365_days": cutoff - timedelta(days=365)} if target["frequency"] == "weekly" else {}),
    }
    if html and target["frequency"] != "daily":
        raise ValueError("REPORT_HTML_TEMPLATE_INVALID")
    if html:
        starts.update(week_to_date=last - timedelta(days=last.weekday()),
                      quarter_to_date=last.replace(month=1 + 3 * ((last.month - 1) // 3), day=1),
                      half_year_to_date=last.replace(month=1 if last.month <= 6 else 7, day=1))
    return target, starts


def source_qualification(kind, portfolio_id, cutoff, source):
    """Build a deterministic binding from the authenticated owner's read result.

    An absent closing observation cannot authorize a formal report. An actual
    partial closing observation can, even when the opening or submetrics lack
    evidence. The caller must preserve the authoritative evidence list and
    structured metrics in the reviewed document; narrative and presentation remain editable.
    """
    target = period(kind, cutoff)
    if cutoff > datetime.now(BJT).date():
        raise ReportWorkflowError("REPORT_PERIOD_NOT_CLOSED")
    if kind not in SOURCE_KINDS or not isinstance(source, dict) or source.get("period") != target:
        raise ReportWorkflowError("REPORT_SOURCE_PERIOD_MISMATCH")
    if kind == "wealth":
        if source.get("status") != "READY" or not isinstance(source.get("document"), dict):
            raise ReportWorkflowError("REPORT_SOURCE_MISSING")
        document = source["document"]
        evidence = document["evidence"]
        metrics = document["metrics"]
        quality = metrics["quality"]
        closing = [ref for ref in evidence if ref.get("kind") == "wealth_observation"
                   and ref.get("business_date") == cutoff.isoformat()]
        if (len(closing) != 1 or closing[0].get("source_status") not in {"CAPTURED", "ARCHIVED"}
                or not re.fullmatch(r"[a-f0-9]{64}", str(closing[0].get("snapshot_sha256", "")))):
            raise ReportWorkflowError("REPORT_SOURCE_MISSING")
        source_digest = digest(source)
    else:
        metrics = source["metrics"]
        primary = metrics["report"]
        boundary = primary.get("closing_boundary")
        expected = {"start": target["start"], "end": target["end_exclusive"]}
        if (primary.get("requested_period") != expected or primary.get("effective_period") != expected
                or primary.get("period_in_progress") is not False):
            raise ReportWorkflowError("REPORT_SOURCE_PERIOD_MISMATCH")
        if (not boundary or boundary.get("business_date") != cutoff.isoformat()
                or boundary.get("status") not in {"COMPLETE", "PARTIAL", "KNOWN", "ESTIMATE", "ESTIMATED"}
                or not re.fullmatch(r"[a-f0-9]{64}", str(boundary.get("evidence_sha256", "")))):
            raise ReportWorkflowError("REPORT_SOURCE_MISSING")
        evidence = source["evidence"]
        source_digest = digest({key: value for key, value in source.items()
                                if key not in {"observed_at", "input_digest"}})
        if source.get("input_digest") != source_digest:
            raise ReportWorkflowError("REPORT_SOURCE_INVALID")
        opening = primary.get("opening_boundary")
        if opening and opening.get("business_date") != target["start"]:
            raise ReportWorkflowError("REPORT_SOURCE_PERIOD_MISMATCH")
        complete = all(
            (result.get("opening_boundary") or {}).get("status") == "COMPLETE"
            and (result.get("closing_boundary") or {}).get("status") == "COMPLETE"
            and all(metric.get("status") == "KNOWN" for metric in result["portfolio"].values())
            and all(row.get("coverage") == "COMPLETE" and row.get("principal_coverage") == "COMPLETE"
                    and row.get("attribution_coverage") == "COMPLETE" for row in result["sources"])
            for result in source["metrics"].values()
        )
        quality = "COMPLETE" if complete else "PARTIAL"
    if (quality not in {"COMPLETE", "PARTIAL"} or not isinstance(evidence, list) or not evidence
            or any(not isinstance(ref, dict) or ref.get("kind") == SOURCE_BINDING for ref in evidence)):
        raise ReportWorkflowError("REPORT_SOURCE_INVALID")
    binding = dict(kind=SOURCE_BINDING, report_kind=kind, portfolio_id=portfolio_id,
                   cutoff=cutoff.isoformat(), period=target, source_digest=source_digest, quality=quality)
    return dict(status="QUALIFIED", binding=binding, required_evidence=[*evidence, binding],
                required_metrics={**metrics, "source_quality": quality})


class WorkflowFiles(ReportFiles):
    NAME_PATTERN = r"(?:draft\.json|natural\.json|confirmation\.json|record\.json|\.pending-[a-f0-9]{32})"


class ReportWorkflow(Archive):
    """Descriptor-anchored, immutable versions with a durable confirmation receipt.

    The surrounding application supplies a pre-provisioned private archive root
    and decides whether writes are allowed. No scheduler or data access lives here.
    """

    source_reader = None
    source_reader_html = None

    def qualify_source(self, kind, cutoff, *, html=False):
        if cutoff > datetime.now(BJT).date():
            raise ReportWorkflowError("REPORT_PERIOD_NOT_CLOSED")
        reader = self.source_reader_html if html else self.source_reader
        if reader is None:
            raise ReportWorkflowError("REPORT_SOURCE_UNAVAILABLE")
        try:
            source = reader(kind, cutoff)
            return source_qualification(kind, self.portfolio_id, cutoff, source)
        except (KeyError, TypeError, AttributeError):
            raise ReportWorkflowError("REPORT_SOURCE_INVALID") from None

    def _validate_source(self, kind, cutoff, document):
        if kind not in SOURCE_KINDS:
            return None
        qualified = self.qualify_source(kind, cutoff, html=document.get("template_version") in HTML_TEMPLATES)
        mismatch = self._binding_error(document, qualified)
        if mismatch:
            raise ReportWorkflowError(mismatch)
        return qualified["binding"]

    @staticmethod
    def _binding_error(document, qualified):
        if digest(document["evidence"]) != digest(qualified["required_evidence"]):
            return "REPORT_SOURCE_BINDING_MISMATCH"
        if digest(document["metrics"]) != digest(qualified["required_metrics"]):
            return "REPORT_SOURCE_METRICS_MISMATCH"
        return None

    def investment_draft_check(self, cutoff, qualified):
        """Explain a stale preview against this exact read. Confirmation always reads again."""
        head = self.latest("investment", cutoff)
        if not head or head["status"] != "REVIEWING":
            return None
        doc = head["document"]
        if doc.get("template_version") not in HTML_TEMPLATES:
            return None
        error = self._binding_error(doc, qualified)
        old, new = doc["metrics"], qualified["required_metrics"]
        changed = [key for key in investment_windows(cutoff, html=True)[1]
                   if digest(old.get(key)) != digest(new.get(key))]
        return dict(revision=head["revision"], fingerprint=head["fingerprint"],
                    status="NEW_PREVIEW_REQUIRED" if error else "SOURCE_MATCH",
                    reason=error, changed_metric_windows=changed)

    @contextmanager
    def _files(self, kind, cutoff, revision, create=False):
        period(kind, cutoff)
        if type(revision) is not int or not 1 <= revision <= 999999:
            raise ReportWorkflowError("INVALID_REVISION")
        with self.directory((kind, cutoff.isoformat(), f"v{revision:06d}"),
                            create=create) as fd:
            yield self._at(fd, WorkflowFiles)

    @staticmethod
    def _read(files, name):
        try:
            return json.loads(files.bounded_read(name, MAX_DOCUMENT))
        except FileNotFoundError:
            return None

    def _write(self, files, name, value):
        raw = canonical(value)
        if len(raw) > MAX_DOCUMENT:
            raise ReportWorkflowError("REPORT_TOO_LARGE")
        available = os.fstatvfs(self.files.fd)
        if (self._used(self.files.fd) + len(raw) > self.quota
                or len(raw) > available.f_bavail * available.f_frsize):
            raise ReportWorkflowError("REPORT_ARCHIVE_CAPACITY")
        files.write_bytes(name, raw, immutable=True)

    def _revisions(self, kind, cutoff):
        period(kind, cutoff)
        try:
            with self.directory((kind, cutoff.isoformat())) as fd:
                return sorted(int(name[1:]) for name in os.listdir(fd)
                              if re.fullmatch(r"v[0-9]{6}", name))
        except FileNotFoundError:
            return []

    def read(self, kind, cutoff, revision):
        try:
            with self._files(kind, cutoff, revision) as files:
                draft = self._read(files, "draft.json")
                confirmation = self._read(files, "confirmation.json")
                record = self._read(files, "record.json")
        except FileNotFoundError:
            return None
        if draft is None:
            if confirmation is not None or record is not None:
                raise ReportWorkflowError("CORRUPT_REPORT")
            return None
        payload = draft.get("document")
        expected = dict(schema=SCHEMA, portfolio_id=self.portfolio_id, kind=kind,
                        cutoff=cutoff.isoformat(), period=period(kind, cutoff),
                        revision=revision, parent=draft.get("parent"),
                        document=payload)
        if draft != {**expected, "fingerprint": digest(expected)}:
            raise ReportWorkflowError("CORRUPT_REPORT")
        try:
            verify_artifact(kind, cutoff, payload)
        except ValueError as exc:
            raise ReportWorkflowError(str(exc)) from None
        if confirmation is not None and (
                confirmation.get("fingerprint") != draft["fingerprint"]
                or confirmation.get("sha256") != digest(
                    {k: v for k, v in confirmation.items() if k != "sha256"})):
            raise ReportWorkflowError("CORRUPT_CONFIRMATION")
        if record is not None and (confirmation is None or record != {
                "draft": draft, "confirmation": confirmation}):
            raise ReportWorkflowError("CORRUPT_ARCHIVE")
        return {**draft, "status": "ARCHIVED" if record is not None else
                "CONFIRMED" if confirmation is not None else "REVIEWING"}

    def latest(self, kind, cutoff, formal_only=False):
        for revision in reversed(self._revisions(kind, cutoff)):
            entry = self.read(kind, cutoff, revision)
            if entry is not None and (not formal_only or entry["status"] == "ARCHIVED"):
                return entry
        return None

    def natural_parent(self, cutoff):
        """Only the job's own still-unreviewed first investment draft may be supplemented."""
        head = self.latest("investment", cutoff)
        if not head or head["status"] != "REVIEWING" or head["revision"] != 1:
            return None
        with self._files("investment", cutoff, 1) as files:
            if self._read(files, "natural.json") == {"origin": "daily_report_workflow_html",
                                                    "fingerprint": head["fingerprint"]}:
                return head
        return None

    def preview(self, kind, cutoff, document, *, expected_parent=None, natural=False):
        if not isinstance(document, dict) or set(document) != {
                "markdown", "metrics", "charts", "evidence", "template_version"}:
            raise ReportWorkflowError("INVALID_DOCUMENT")
        if (not isinstance(document["markdown"], str) or not document["markdown"].strip()
                or not isinstance(document["template_version"], str)
                or not document["template_version"].strip()
                or not isinstance(document["metrics"], dict)
                or not isinstance(document["charts"], list)
                or not isinstance(document["evidence"], list)):
            raise ReportWorkflowError("INVALID_DOCUMENT")
        if document["template_version"] in HTML_TEMPLATES:
            try:
                document = {**document, "html_artifact": make_artifact(kind, cutoff, document)}
            except ValueError as exc:
                raise ReportWorkflowError(str(exc)) from None
        if len(canonical(document)) > MAX_DOCUMENT:
            raise ReportWorkflowError("REPORT_TOO_LARGE")
        with self.files.locked():
            head = self.latest(kind, cutoff)
            parent = head["fingerprint"] if head else None
            if natural and (kind != "investment" or (head and not self.natural_parent(cutoff))):
                raise ReportWorkflowError("NATURAL_PARENT_PROTECTED")
            self._validate_source(kind, cutoff, document)
            if kind == "plan":
                self._dependencies(kind, cutoff, document)
            if (head and head["document"] == document
                    and expected_parent == head["parent"]):
                return head
            if head and head["status"] == "CONFIRMED":
                raise ReportWorkflowError("CONFIRMED_NOT_ARCHIVED")
            if expected_parent != parent:
                raise ReportWorkflowError("VERSION_CONFLICT")
            revision = head["revision"] + 1 if head else 1
            draft = dict(schema=SCHEMA, portfolio_id=self.portfolio_id, kind=kind,
                         cutoff=cutoff.isoformat(), period=period(kind, cutoff),
                         revision=revision, parent=parent, document=document)
            draft["fingerprint"] = digest(draft)
            with self._files(kind, cutoff, revision, create=True) as files:
                self._write(files, "draft.json", draft)
                if natural and revision == 1:
                    self._write(files, "natural.json", {"origin": "daily_report_workflow_html",
                                                       "fingerprint": draft["fingerprint"]})
            return self.read(kind, cutoff, revision)

    def _dependencies(self, kind, cutoff, document):
        if kind not in {"review", "plan"}:
            return
        def references(doc, formal):
            matching = [
                ref for ref in doc["evidence"]
                if isinstance(ref, dict) and ref.get("kind") == formal["kind"]
                and ref.get("cutoff") == cutoff.isoformat()]
            return (len(matching) == 1
                    and matching[0].get("fingerprint") == formal["fingerprint"])

        investment = self.latest("investment", cutoff, formal_only=True)
        if investment is None or not references(document, investment):
            raise ReportWorkflowError("FORMAL_DEPENDENCY_REQUIRED")
        if kind == "plan":
            review = self.latest("review", cutoff, formal_only=True)
            if (review is None or not references(document, review)
                    or not references(review["document"], investment)):
                raise ReportWorkflowError("FORMAL_DEPENDENCY_REQUIRED")

    def confirm(self, kind, cutoff, revision, fingerprint, *, confirmed, confirmation):
        if confirmed is not True or not isinstance(confirmation, str) or not confirmation.strip():
            raise ReportWorkflowError("EXPLICIT_CONFIRMATION_REQUIRED")
        with self.files.locked():
            entry = self.read(kind, cutoff, revision)
            if entry is None or entry["fingerprint"] != fingerprint:
                raise ReportWorkflowError("CONFIRMATION_MISMATCH")
            text_hash = sha256(confirmation.encode()).hexdigest()
            with self._files(kind, cutoff, revision) as files:
                prior = self._read(files, "confirmation.json")
                if prior is not None:
                    if prior["confirmation_sha256"] != text_hash:
                        raise ReportWorkflowError("CONFIRMATION_MISMATCH")
                    return entry
                if self.latest(kind, cutoff)["fingerprint"] != fingerprint:
                    raise ReportWorkflowError("VERSION_CONFLICT")
                binding = self._validate_source(kind, cutoff, entry["document"])
                self._dependencies(kind, cutoff, entry["document"])
                receipt = dict(fingerprint=fingerprint, confirmation_sha256=text_hash,
                               confirmed_at=datetime.now(BJT).isoformat(),
                               attribution="CLIENT_ATTESTED_EXPLICIT_USER_CONFIRMATION")
                if binding is not None:
                    receipt["source_binding"] = binding
                receipt["sha256"] = digest(receipt)
                self._write(files, "confirmation.json", receipt)
            return self.read(kind, cutoff, revision)

    def publish_confirmed(self, kind, cutoff, revision, fingerprint):
        with self.files.locked():
            entry = self.read(kind, cutoff, revision)
            if (entry is None or entry["fingerprint"] != fingerprint
                    or entry["status"] not in {"CONFIRMED", "ARCHIVED"}):
                raise ReportWorkflowError("CONFIRMATION_REQUIRED")
            if entry["status"] == "ARCHIVED":
                return entry
            with self._files(kind, cutoff, revision) as files:
                draft = self._read(files, "draft.json")
                confirmation = self._read(files, "confirmation.json")
                if kind in SOURCE_KINDS:
                    # A durable, qualified confirmation can be retried after a
                    # storage failure even if newer evidence has since arrived.
                    bindings = [ref for ref in draft["document"]["evidence"]
                                if isinstance(ref, dict) and ref.get("kind") == SOURCE_BINDING]
                    if len(bindings) != 1 or bindings[0] != confirmation.get("source_binding"):
                        raise ReportWorkflowError("REPORT_SOURCE_CONFIRMATION_REQUIRED")
                self._write(files, "record.json", {"draft": draft, "confirmation": confirmation})
            return self.read(kind, cutoff, revision)
