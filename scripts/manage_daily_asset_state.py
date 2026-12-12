#!/usr/bin/env python3
"""Bootstrap, enable and inspect B-1 without starting a service or invoking the job."""
import argparse
from datetime import date
import hashlib
import json
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.shared_sqlite import private_file, verify
from backend.services.portfolio_history import daily_state as daily
from scripts.migrate_b0_safety import write_private


def _read_wealth_review(path, evidence_paths):
    """Bind explicitly reviewed source rows to independently retained source documents."""
    if path is None:
        return None
    review = json.loads(private_file(path, 0o600).read_text())
    documents = set()
    for name in evidence_paths:
        document = private_file(name, 0o600)
        if not 0 < document.stat().st_size <= 32 * 1024 * 1024:
            raise ValueError("ANNUAL_WEALTH_REVIEW_INVALID")
        documents.add(hashlib.sha256(document.read_bytes()).hexdigest())
    items = review.get("items")
    if (review.get("schema") != "wealthpilot.reviewed-annual-wealth.v1" or not isinstance(items, list)
            or not 1 <= len(items) <= 100
            or any(not isinstance(row, dict) or set(row) != {
                "source_ref", "source_sha256", "effective_at", "observed_at", "amount_cny",
            } or not isinstance(row["source_ref"], str) or row["source_sha256"] not in documents for row in items)
            or len({row["source_ref"] for row in items}) != len(items)):
        raise ValueError("ANNUAL_WEALTH_REVIEW_INVALID")
    return review



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("seed-opening", "enable", "status", "revise-annual"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--day", type=date.fromisoformat, default=daily.OPENING_DAY)
    parser.add_argument("--snapshot-id", type=int)
    parser.add_argument("--evidence-sha256")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--investment-boundary", action="store_true")
    parser.add_argument("--reviewed-wealth-evidence")
    parser.add_argument("--source-document", action="append", default=[])
    args = parser.parse_args()
    if args.operation == "revise-annual":
        if (not args.snapshot_id or not re.fullmatch(r"[0-9a-f]{64}", args.evidence_sha256 or "")
                or not args.expected_revision or args.expected_revision < 1):
            parser.error("revise-annual requires --snapshot-id, --evidence-sha256 and --expected-revision")
        if bool(args.reviewed_wealth_evidence) != bool(args.source_document) or (
                args.investment_boundary and args.reviewed_wealth_evidence):
            parser.error("Separate investment revisions and reviewed wealth source documents")
    elif any((args.snapshot_id, args.evidence_sha256, args.expected_revision, args.apply,
              args.investment_boundary, args.reviewed_wealth_evidence, args.source_document)):
        parser.error("Revision arguments require revise-annual")
    db, contract_file = Path(args.database), Path(args.contract)
    contract = verify(db, contract_file)
    if args.operation == "revise-annual":
        outcome, revision = daily.retain_late_annual_evidence(
            db, contract_file, snapshot_id=args.snapshot_id, evidence_sha256=args.evidence_sha256,
            expected_revision=args.expected_revision, dry_run=not args.apply, investment=args.investment_boundary,
            wealth_review=_read_wealth_review(args.reviewed_wealth_evidence, args.source_document))
        print(json.dumps({"outcome": outcome, "revision": revision, "evidence_sha256": args.evidence_sha256,
                          "business_date": daily.ANNUAL_BOUNDARY_DAY.isoformat(), "dry_run": not args.apply}))
        return
    if args.operation == "seed-opening":
        outcome, revision = daily.retain_opening(db, contract_file)
        if outcome == "REVISION_CONFLICT":
            raise ValueError("DAILY_STATE_OPENING_EXISTS_WITH_DIFFERENT_EVIDENCE")
        print(json.dumps({"outcome": outcome, "revision": revision}))
        return
    if args.operation == "enable":
        receipt_path = contract.get("daily_state_migration_receipt")
        if not receipt_path:
            raise ValueError("DAILY_STATE_MIGRATION_RECEIPT_REQUIRED")
        receipt = json.loads(private_file(receipt_path, 0o600).read_text())
        if (receipt.get("schema") != "wealthpilot.daily_state-migration.v1"
                or receipt.get("status") != "VERIFIED" or receipt.get("business_writes_reenabled") is not True
                or receipt.get("target_schema_sha256") != contract["schema_sha256"]
                or receipt.get("portfolio_id") != contract["portfolio_id"]):
            raise ValueError("DAILY_STATE_MIGRATION_RECEIPT_UNVERIFIED")
        opening = daily.read_latest(db, contract_file, daily.OPENING_DAY)
        if not opening or opening["revision"] != 1 or opening["revision_reason"] != "PO_APPROVED_U1_100":
            raise ValueError("DAILY_STATE_OPENING_REQUIRED")
        write_private(daily._gate_path(contract_file), {"portfolio_id": contract["portfolio_id"],
                      "opening_evidence_sha256": opening["evidence_sha256"]})
    record = daily.read_latest(db, contract_file, args.day)
    print(json.dumps({"enabled": daily.enabled(db, contract_file), "day": args.day.isoformat(),
                      "record": {**{k: record[k] for k in ("revision", "status", "evidence_sha256", "revision_reason")},
                                 "captured_at_utc": record["payload"]["captured_at_utc"],
                                 "sources": {s["source"]: {"coverage": s["coverage"], "quality": s["quality"],
                                                            "accounts": len(s["accounts"])}
                                             for s in record["payload"]["sources"]}} if record else None}))


if __name__ == "__main__":
    main()
