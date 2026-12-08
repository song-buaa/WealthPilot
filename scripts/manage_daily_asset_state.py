#!/usr/bin/env python3
"""Bootstrap, enable and inspect B-1 without starting a service or invoking the job."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.shared_sqlite import private_file, verify
from backend.services.portfolio_history import daily_state as daily
from scripts.migrate_b0_safety import write_private


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("seed-opening", "enable", "status"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--day", type=date.fromisoformat, default=daily.OPENING_DAY)
    args = parser.parse_args()
    db, contract_file = Path(args.database), Path(args.contract)
    contract = verify(db, contract_file)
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
