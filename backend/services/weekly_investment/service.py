"""Three operations over one weekly archive. Reports are data, never commands."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import islice
from pathlib import Path
import re
import secrets
from threading import Lock
import time
from zoneinfo import ZoneInfo

from .archive import (Archive, HEX, HUMAN_TYPES, MAX_BODY, PERFORMANCE, SCHEMA, Slot,
                      WeeklyError, decode_id, iso_monday, valid_body)
from pocs.chatgpt_skills.position_store import StoreError, encode

TTL = 900
CAPACITY = 32
PAGE_BYTES = 24 * 1024
RECENT_BYTES = 8 * 1024
PERIOD_BYTES = 4 * 1024
BEIJING = ZoneInfo("Asia/Shanghai")
GUIDANCE_VERSION = "1.1"
PERIOD_ROW = re.compile(
    r"^[ 	]*\|[ 	]*统计周期（北京时间）[ 	]*\|[ 	]*"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})[ 	]+至[ 	]+([0-9]{4}-[0-9]{2}-[0-9]{2})[ 	]*\|[ 	]*\r?$",
    re.MULTILINE,
)


@lru_cache(maxsize=1)
def _guidance():
    assets = Path(__file__).with_name("assets")
    return {key: (assets / name).read_text(encoding="utf-8") for key, name in
            (("sop", "SOP.md"), ("plan", "plan-template.md"), ("review", "review-template.md"))}


def _business_period(iso_week_monday):
    return {
        "start_date": (iso_week_monday - timedelta(days=1)).isoformat(),
        "end_date_inclusive": (iso_week_monday + timedelta(days=5)).isoformat(),
    }


def _period_match(body, expected):
    ranges = PERIOD_ROW.findall(body.decode("utf-8"))
    if len(ranges) != 1:
        return "UNVERIFIED"
    return "MATCH" if ranges[0] == (expected["start_date"], expected["end_date_inclusive"]) else "MISMATCH"


def _sha(raw):
    return sha256(raw).hexdigest()


def _result(**values):
    return dict(execution_authorized=False, **values)


def _public(metadata):
    return {name: value for name, value in metadata.items()
            if name not in {"token_sha256", "confirmation_sha256", "preview_fingerprint"}}


def _chunk(metadata, body, offset=0, size=PAGE_BYTES):
    if not 0 <= offset < len(body) or body[offset] & 0xC0 == 0x80:
        raise WeeklyError("INVALID_BODY_OFFSET")
    end = min(offset + size, len(body))
    while end < len(body) and body[end] & 0xC0 == 0x80:
        end -= 1
    cursor = None if end == len(body) else {
        **{key: metadata[key] for key in ("year", "week", "record_type", "version")},
        "view": "record", "offset": end, "expected_sha256": metadata["sha256"],
    }
    return dict(metadata=_public(metadata), markdown=body[offset:end].decode("utf-8"),
                offset=offset, next_offset=end, continuation=cursor,
                status="OK" if cursor is None else "PARTIAL_BODY", full_body=offset == 0 and cursor is None)


class WeeklyInvestment:
    def __init__(self, archive: Archive, *, clock=time.monotonic):
        self.archive = archive
        self.clock = clock
        self.pending = {}
        self.lock = Lock()

    def _sweep(self):
        now = self.clock()
        self.pending = {token: value for token, value in self.pending.items() if value[0] > now}

    def _read(self, slot, version=None):
        try:
            pair = self.archive.read(slot, version)
        except WeeklyError as exc:
            if str(exc) != "CORRUPT":
                raise
            return None, "CORRUPT"
        except (StoreError, OSError):
            return None, "UNAVAILABLE"
        return pair, "OK" if pair is not None else "MISSING"

    def read_period_record(self, slot, *, full=False):
        """Return an exact-period slot. An older calendar remains a reference."""
        expected = _business_period(iso_monday(slot.year, slot.week))
        result = dict(year=slot.year, week=slot.week, record_type=slot.record_type,
                      expected_period=expected)
        saved, status = self._read(slot)
        if not saved:
            return dict(**result, status=status)
        metadata, body = saved
        alignment = "MATCH" if slot.record_type == PERFORMANCE else _period_match(body, expected)
        if alignment != "MATCH":
            return dict(**result, status="MISSING", period_match=alignment,
                        historical_reference=_public(metadata))
        if full:
            return dict(**result, status="OK", period_match=alignment,
                        metadata=_public(metadata), markdown=body.decode("utf-8"), full_body=True)
        return dict(**result, period_match=alignment, **_chunk(metadata, body, size=PERIOD_BYTES))

    def get(self, *, view, year=None, week=None, record_type=None, version=None, limit=None,
            after=None, offset=None, expected_sha256=None):
        if year is not None:
            iso_monday(year, week if week is not None else 1)
        guidance = _guidance()
        response = dict(sop_version=GUIDANCE_VERSION, sop_markdown=guidance["sop"],
                        template_version=GUIDANCE_VERSION,
                        templates={"plan": guidance["plan"], "review": guidance["review"]},
                        archive_authority="HISTORICAL_REFERENCE_ONLY")
        if view == "list":
            if any(v is not None for v in (version, offset, expected_sha256)) or (week is not None and year is None):
                raise WeeklyError("INVALID_QUERY_FIELDS")
            return _result(**response, **self._list(year, week, record_type, limit or 20, after))
        if limit is not None or after is not None or year is None or week is None:
            raise WeeklyError("INVALID_QUERY_FIELDS")
        if view in {"recent_reviews", "period"} and any(
                v is not None for v in (record_type, version, offset, expected_sha256)):
            raise WeeklyError("INVALID_QUERY_FIELDS")
        if view == "period":
            return _result(**response, target_year=year, target_week=week,
                           target_period=_business_period(iso_monday(year, week)),
                           **{kind: self.read_period_record(Slot(year, week, kind))
                              for kind in (*HUMAN_TYPES, PERFORMANCE)})
        if view == "recent_reviews":
            reviews, performances = [], []
            target = iso_monday(year, week)
            for weeks_ago in (4, 3, 2, 1):
                monday = target - timedelta(weeks=weeks_ago)
                iso = monday.isocalendar()
                slot = Slot(iso.year, iso.week, "review")
                saved, status = self._read(slot)
                expected = _business_period(monday)
                row = _chunk(*saved, size=RECENT_BYTES) if saved else {"status": status}
                if saved:
                    row["period_match"] = _period_match(saved[1], expected)
                reviews.append(dict(year=iso.year, week=iso.week, expected_period=expected, **row))
                performances.append(self.read_period_record(Slot(iso.year, iso.week, PERFORMANCE)))
            return _result(**response, target_year=year, target_week=week,
                           target_period=_business_period(target), reviews=reviews, performances=performances,
                           reports_available=sum("metadata" in row for row in reviews),
                           full_reports_returned=sum(bool(row.get("full_body")) for row in reviews),
                           previous_plan=dict(view="record", year=reviews[-1]["year"],
                                              week=reviews[-1]["week"], record_type="plan"))
        if view != "record" or record_type is None:
            raise WeeklyError("INVALID_QUERY_FIELDS")
        if (offset is None) != (expected_sha256 is None) or (offset is not None and version is None):
            raise WeeklyError("BOUND_CONTINUATION_REQUIRED")
        slot = Slot(year, week, record_type)
        saved, status = self._read(slot, version)
        expected = _business_period(iso_monday(year, week))
        if not saved:
            return _result(**response, status=status, expected_period=expected)
        if expected_sha256 is not None and expected_sha256 != saved[0]["sha256"]:
            raise WeeklyError("CONTINUATION_MISMATCH")
        return _result(**response, expected_period=expected, period_match="MATCH" if record_type == PERFORMANCE else _period_match(saved[1], expected),
                       **_chunk(*saved, offset=offset or 0))

    def _list(self, year, week, kind, limit, after):
        try:
            records = self.archive.keys(year, week, kind)
            if after is not None:
                decode_id(after)
                for slot, version in records:
                    if slot.record_id(version) == after:
                        break
                else:
                    raise WeeklyError("INVALID_LIST_CURSOR")
            page = list(islice(records, limit + 1))
        except (OSError, StoreError):
            return dict(status="UNAVAILABLE", records=[], next_after=None)
        rows = []
        for slot, version in page[:limit]:
            saved, status = self._read(slot, version)
            rows.append(dict(record_id=slot.record_id(version), status=status,
                             metadata=_public(saved[0]) if saved else None))
        return dict(status="OK", records=rows, next_after=rows[-1]["record_id"] if len(page) > limit else None)

    def preview(self, slot, markdown, revision_reason=None):
        if slot.record_type not in HUMAN_TYPES:
            raise WeeklyError("INVALID_RECORD_TYPE")
        try:
            body = markdown.encode("utf-8")
        except UnicodeError:
            raise WeeklyError("INVALID_MARKDOWN") from None
        valid_body(body)
        baseline, status = self._read(slot)
        if status not in {"OK", "MISSING"}:
            raise WeeklyError("BASELINE_" + status)
        expected = _business_period(iso_monday(slot.year, slot.week))
        alignment = _period_match(body, expected)
        if alignment == "MISMATCH":
            raise WeeklyError("WEEKLY_REPORT_PERIOD_MISMATCH")
        if baseline and alignment != _period_match(baseline[1], expected):
            raise WeeklyError("WEEKLY_HISTORICAL_PERIOD_CONFLICT")
        head = baseline[0] if baseline else None
        version = head["version"] + 1 if head else 1
        if (head is not None) != bool(revision_reason and revision_reason.strip()):
            raise WeeklyError("REVISION_REASON_REQUIRED" if head else "REVISION_REASON_NOT_APPLICABLE")
        identity = slot.record_id(version)
        token = f"{identity}.{secrets.token_urlsafe(32)}"
        frozen = dict(schema=SCHEMA, portfolio_id=self.archive.portfolio_id, record_id=identity,
                      year=slot.year, week=slot.week, record_type=slot.record_type, version=version,
                      parent_version=version - 1 or None, parent_sha256=head["sha256"] if head else None,
                      revision_reason=revision_reason, bytes=len(body), sha256=_sha(body),
                      token_sha256=_sha(token.encode()))
        fingerprint = _sha(encode(frozen))
        with self.lock:
            self._sweep()
            if len(self.pending) >= CAPACITY:
                raise WeeklyError("PREVIEW_CAPACITY")
            self.pending[token] = self.clock() + TTL, frozen, body, fingerprint
        return _result(status="PREVIEW_ONLY", **_public(frozen), preview_token=token,
                       preview_fingerprint=fingerprint, expires_in_seconds=TTL,
                       markdown=markdown, full_body=True)

    @staticmethod
    def _receipt(metadata):
        return _result(status="SAVED_AND_READ_BACK", **_public(metadata))

    def commit(self, token, fingerprint, *, confirmed=False, confirmation=None):
        if confirmed is not True or not confirmation or not confirmation.strip():
            raise WeeklyError("EXPLICIT_CONFIRMATION_REQUIRED")
        record_id, dot, nonce = token.partition(".")
        if not dot or not re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce) or not re.fullmatch(HEX, fingerprint):
            raise WeeklyError("INVALID_PREVIEW_REFERENCE")
        slot, version = decode_id(record_id)
        if slot.record_type not in HUMAN_TYPES:
            raise WeeklyError("INVALID_RECORD_TYPE")
        confirmation_hash = _sha(confirmation.encode("utf-8"))
        with self.lock, self.archive.files.locked():
            self._sweep()
            prior = self.archive.read(slot, version)
            if prior is not None:
                metadata = prior[0]
                if (metadata.get("token_sha256") != _sha(token.encode())
                        or not secrets.compare_digest(metadata.get("preview_fingerprint", ""), fingerprint)):
                    raise WeeklyError("VERSION_CONFLICT")
                if metadata.get("confirmation_sha256") != confirmation_hash:
                    raise WeeklyError("CONFIRMATION_MISMATCH")
                return self._receipt(metadata)
            item = self.pending.get(token)
            if item is None:
                raise WeeklyError("PREVIEW_EXPIRED_OR_UNKNOWN")
            _, frozen, body, expected = item
            if not secrets.compare_digest(expected, fingerprint):
                raise WeeklyError("PREVIEW_FINGERPRINT_MISMATCH")
            latest = self.archive.read(slot)
            actual = (latest[0]["version"], latest[0]["sha256"]) if latest else (None, None)
            if actual != (frozen["parent_version"], frozen["parent_sha256"]):
                raise WeeklyError("VERSION_CONFLICT")
            now = datetime.now(timezone.utc)
            metadata = dict(**frozen, preview_fingerprint=expected, confirmation_sha256=confirmation_hash,
                            confirmation_source="CLIENT_ATTESTED_EXPLICIT_USER_CONFIRMATION",
                            confirmed_on=now.astimezone(BEIJING).date().isoformat(),
                            archived_at=now.isoformat())
            saved, _ = self.archive.publish(slot, version, metadata, body)
            del self.pending[token]
            return self._receipt(saved)
