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

BJT = ZoneInfo("Asia/Shanghai")
SCHEMA = "wealthpilot.report-workflow.v2"
MAX_DOCUMENT = 1024 * 1024
KINDS = {"investment", "wealth", "review", "plan"}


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


class WorkflowFiles(ReportFiles):
    NAME_PATTERN = r"(?:draft\.json|confirmation\.json|record\.json|\.pending-[a-f0-9]{32})"


class ReportWorkflow(Archive):
    """Descriptor-anchored, immutable versions with a durable confirmation receipt.

    The surrounding application supplies a pre-provisioned private archive root
    and decides whether writes are allowed. No scheduler or data access lives here.
    """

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

    def preview(self, kind, cutoff, document, *, expected_parent=None):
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
        if len(canonical(document)) > MAX_DOCUMENT:
            raise ReportWorkflowError("REPORT_TOO_LARGE")
        with self.files.locked():
            head = self.latest(kind, cutoff)
            parent = head["fingerprint"] if head else None
            if (head and head["document"] == document
                    and expected_parent in (parent, head["parent"])):
                return head
            if head and head["status"] == "CONFIRMED":
                raise ReportWorkflowError("CONFIRMED_NOT_ARCHIVED")
            if expected_parent != parent:
                raise ReportWorkflowError("VERSION_CONFLICT")
            if kind == "plan":
                self._dependencies(kind, cutoff, document)
            revision = head["revision"] + 1 if head else 1
            draft = dict(schema=SCHEMA, portfolio_id=self.portfolio_id, kind=kind,
                         cutoff=cutoff.isoformat(), period=period(kind, cutoff),
                         revision=revision, parent=parent, document=document)
            draft["fingerprint"] = digest(draft)
            with self._files(kind, cutoff, revision, create=True) as files:
                self._write(files, "draft.json", draft)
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
                self._dependencies(kind, cutoff, entry["document"])
                receipt = dict(fingerprint=fingerprint, confirmation_sha256=text_hash,
                               confirmed_at=datetime.now(BJT).isoformat(),
                               attribution="CLIENT_ATTESTED_EXPLICIT_USER_CONFIRMATION")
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
                self._write(files, "record.json", {"draft": draft, "confirmation": confirmation})
            return self.read(kind, cutoff, revision)
