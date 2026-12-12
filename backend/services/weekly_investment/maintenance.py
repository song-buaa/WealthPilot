"""Operator-only private backup/restore and the single approved W50 import."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path

from .archive import Archive, ReportFiles, SCHEMA, Slot, WeeklyError, valid_body
from pocs.chatgpt_skills.position_store import encode

W50_SHA = "ebd482f3787258d9de5ce1272daa4e4c937618662ebbdbfd208f6e852c794410"
W50_NAME = "2026-W50-review.md"
MANIFEST = "backup.json"


class MaintenanceFiles(ReportFiles):
    NAME_PATTERN = ReportFiles.NAME_PATTERN[:-1] + r"|backup\.json|2026-W50-review\.md)"


def onboard_w50(archive, source):
    path = Path(source)
    if path.name != W50_NAME:
        raise WeeklyError("W50_APPROVED_FILENAME_REQUIRED")
    with closing(MaintenanceFiles(path.parent, 20983)) as files:
        body = files.bounded_read(path.name, 20983)
    if len(body) != 20983 or sha256(body).hexdigest() != W50_SHA:
        raise WeeklyError("W50_APPROVED_BYTES_REQUIRED")
    valid_body(body)
    slot = Slot(2026, 50, "review")
    with archive.files.locked():
        prior = archive.read(slot, 1)
        if prior is not None:
            if (prior[0].get("confirmation_source") != "PO_APPROVED_ORIGINAL_IMPORT"
                    or prior[1] != body):
                raise WeeklyError("W50_VERSION_CONFLICT")
            return prior[0]
        if archive.versions(slot):
            raise WeeklyError("W50_VERSION_CONFLICT")
        metadata = dict(schema=SCHEMA, portfolio_id=archive.portfolio_id, record_id=slot.record_id(1),
                        year=2026, week=50, record_type="review", version=1, parent_version=None,
                        parent_sha256=None, revision_reason=None, bytes=len(body), sha256=W50_SHA,
                        confirmation_source="PO_APPROVED_ORIGINAL_IMPORT", confirmed_on="2026-12-12",
                        archived_at=datetime.now(timezone.utc).isoformat(), historical_policy_version=8)
        saved, _ = archive.publish(slot, 1, metadata, body)
        return saved


def _manifest(archive):
    digests = []
    counts = {}
    for slot, version in archive.keys():
        saved = archive.read(slot, version)
        if saved is None:
            raise WeeklyError("BACKUP_RECORD_MISSING")
        metadata, _ = saved
        counts.setdefault(slot, []).append(version)
        digests.append(sha256(encode(metadata)).hexdigest())
    if any(versions != list(range(versions[0], 0, -1)) for versions in counts.values()):
        raise WeeklyError("BACKUP_VERSIONS_INCOMPLETE")
    return dict(schema="wealthpilot.weekly-backup.v1", portfolio_id=archive.portfolio_id,
                records=len(digests), sha256=sha256(encode(digests)).hexdigest())


def copy_archive(source, destination, portfolio_id, *, restore=False):
    """Verify before and after copying. A completed backup carries a manifest."""
    src_path, dst_path = Path(source), Path(destination)
    if src_path == dst_path or src_path in dst_path.parents or dst_path in src_path.parents:
        raise WeeklyError("BACKUP_PATHS_MUST_BE_DISTINCT")
    with (closing(Archive(source, portfolio_id)) as src, closing(Archive(destination, portfolio_id)) as dst,
          ExitStack() as locks):
        for archive in sorted((src, dst), key=lambda value: str(value.root)):
            locks.enter_context(archive.files.locked())
        if set(os.listdir(dst.files.fd)) - {"receipts.lock"}:
            raise WeeklyError("EMPTY_BACKUP_DESTINATION_REQUIRED")
        manifest = _manifest(src)
        if restore:
            with src.directory((".backup",)) as fd:
                if src._at(fd, MaintenanceFiles).read(MANIFEST) != manifest:
                    raise WeeklyError("BACKUP_MANIFEST_MISMATCH")
        for slot, version in src.keys():
            meta, raw = src.read(slot, version)
            dst.publish(slot, version, meta, raw)
        if _manifest(dst) != manifest:
            raise WeeklyError("BACKUP_READBACK_MISMATCH")
        if not restore:
            with dst.directory((".backup",), create=True) as fd:
                dst._at(fd, MaintenanceFiles).write(MANIFEST, manifest, immutable=True)
        return manifest
