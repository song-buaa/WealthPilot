"""Apply reviewed native-bank baselines through the existing wealth receipt service."""
import argparse
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.models import WealthItem
from app.shared_sqlite import private_file, verify, writer_connection
from backend.services.manual_wealth import _version
from backend.services.portfolio_history.native_bank_binding import confirm_baseline
from backend.services.wealth_service import registered_bank_identity


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    item_id: int = Field(gt=0)
    expected_identity: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    amount: str
    confirmed_at: str
    confirmation_ref: str
    scope: str


def run(database, contract, approval_path, *, apply):
    config = json.loads(private_file(Path(approval_path)).read_bytes())
    if set(config) != {"portfolio_id", "approvals"}:
        raise ValueError("NATIVE_BANK_APPROVAL_INVALID")
    pid = verify(database, contract)["portfolio_id"]
    approvals = [Approval.model_validate(row) for row in config["approvals"]]
    if pid != config["portfolio_id"] or not approvals or len(approvals) != len({a.item_id for a in approvals}):
        raise ValueError("NATIVE_BANK_SCOPE_UNVERIFIED")
    engine = create_engine("sqlite://", poolclass=NullPool, creator=lambda: writer_connection(database, contract))
    results = []
    try:
        # Preflight every approved row before any mutation; each later write
        # independently rechecks identity and version inside its transaction.
        with Session(engine) as db:
            for row in approvals:
                item = db.get(WealthItem, row.item_id)
                if (item is None or item.portfolio_id != pid or item.currency != "CNY"
                        or item.already_investment_accounted
                        or registered_bank_identity(item) != row.expected_identity
                        or _version(item) != row.expected_version):
                    raise ValueError("NATIVE_BANK_APPROVAL_CONFLICT")
                if row.scope != "LOAN_ESTIMATE" and Decimal(row.amount) != Decimal(str(item.current_value)):
                    raise ValueError("NATIVE_BANK_APPROVAL_AMOUNT_CONFLICT")
                if datetime.fromisoformat(row.confirmed_at).utcoffset() is None:
                    raise ValueError("NATIVE_BANK_APPROVAL_CLOCK_UNVERIFIED")
        if apply:
            for row in approvals:
                with Session(engine) as db:
                    results.append(confirm_baseline(db, portfolio_id=pid, item_id=row.item_id,
                    expected_identity=row.expected_identity, expected_version=row.expected_version,
                    amount=Decimal(row.amount), confirmed_at=datetime.fromisoformat(row.confirmed_at),
                    confirmation_ref=row.confirmation_ref, scope=row.scope))
        return {"state": "APPLIED" if apply else "PREFLIGHT_ONLY",
                "matched": len(approvals), "receipts": len(results),
                "replayed": sum(r["replayed"] for r in results)}
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--approval-file", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    result = run(args.database, args.contract, args.approval_file, apply=args.apply)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
