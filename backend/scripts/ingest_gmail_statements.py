"""One-shot P2 Gmail synchronization and import into a dedicated sandbox."""

import argparse
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import stat

from google.auth.transport.requests import AuthorizedSession
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.database import Base
from backend.services.consumption.analytics import ConsumptionAnalyticsService
from backend.services.consumption.gmail_auth import private_directory, refresh
from backend.services.consumption.gmail_collector import CCB, CMB, Gmail, GmailRequestError, collect
from backend.services.consumption.gmail_ingest import RECEIPTS, ingest_archive


def _snapshot(session):
    points = ConsumptionAnalyticsService(session).summary(months=12).months
    return {
        "latest_month": points[-1].month.strftime("%Y-%m"),
        "rolling_12_net_cny": str(sum((p.total_spending_cny for p in points), Decimal(0))),
        "monthly_net_cny": {p.month.strftime("%Y-%m"): str(p.total_spending_cny) for p in points},
    }


def import_sandbox(archive: Path, *, ccb_enabled=False):
    directory = private_directory(archive / "p2-sandbox")
    path = directory / "gmail-consumption.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
            raise ValueError("A private standalone sandbox file is required")
    finally:
        os.close(fd)
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    try:
        # Never adopt an unrelated existing DB, even if it has this filename.
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            names = set(connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).scalars())
            if names and RECEIPTS.name not in names:
                raise ValueError("Existing file is not a Gmail sandbox")
            domain_tables = [table for table in Base.metadata.sorted_tables if table.name.startswith("consumption_")]
            Base.metadata.create_all(connection, tables=domain_tables)
            RECEIPTS.create(connection, checkfirst=True)
            connection.commit()
        with sessionmaker(bind=engine).begin() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            before = _snapshot(session)
            result = ingest_archive(session, archive, ccb_enabled=ccb_enabled)
            after = _snapshot(session)
        return {"import": result, "before": before, "after": after}
    finally:
        engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", required=True, type=Path)
    parser.add_argument("--oauth-state", type=Path, help="If set, fetch live mail before importing")
    parser.add_argument("--manual-cmb", type=Path, nargs="*", default=[])
    parser.add_argument("--manual-ccb", type=Path, nargs="*", default=[])
    parser.add_argument("--enable-ccb-sandbox", action="store_true")
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        archive = private_directory(args.archive_dir)
        reports = {}
        failed = False
        if args.oauth_state:
            manual = [(CMB, path) for path in args.manual_cmb] + [(CCB, path) for path in args.manual_ccb]
            with AuthorizedSession(refresh(private_directory(args.oauth_state))) as session:
                for kind in (CMB, CCB):
                    try:
                        reports.update(collect(Gmail(session), archive, (kind,), manual))
                    except GmailRequestError as exc:
                        reports[kind.value] = {"gmail_http_error": exc.status_code}
                        failed = True
        print(json.dumps({"collection": reports, **import_sandbox(archive, ccb_enabled=args.enable_ccb_sandbox)},
                         ensure_ascii=False, indent=2))
        return int(failed)
    except Exception as exc:
        print(f"Gmail sandbox sync failed ({type(exc).__name__}).")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
