"""One-shot operator CLI for Gmail authorization and file-only collection."""

import argparse
import json
import logging
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession

from backend.services.consumption.gmail_auth import authorize, private_directory, refresh
from backend.services.consumption.gmail_collector import CCB, CMB, Gmail, GmailRequestError, collect


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("authorize")
    auth.add_argument("--client-json", type=Path, required=True)
    run = commands.add_parser("collect")
    run.add_argument("--bank", choices=("all", "cmb", "ccb"), default="all")
    run.add_argument("--manual-cmb", type=Path, nargs="*", default=[])
    run.add_argument("--manual-ccb", type=Path, nargs="*", default=[])
    args = parser.parse_args(argv)
    # Third-party errors and HTTP traces can contain private source details.
    logging.disable(logging.CRITICAL)
    phase = args.command
    try:
        state = private_directory(args.state_dir)
        if args.command == "authorize":
            authorize(args.client_json, state)
            print("GMAIL_OAUTH_AUTHORIZATION=PASS")
            return 0
        phase = "token refresh"
        credentials = refresh(state)
        print("TOKEN_REFRESH=PASS", flush=True)
        phase = "Gmail acquisition"
        kinds = {"all": (CMB, CCB), "cmb": (CMB,), "ccb": (CCB,)}[args.bank]
        manual = [(CMB, path) for path in args.manual_cmb] + [(CCB, path) for path in args.manual_ccb]
        reports = {}
        failed = False
        with AuthorizedSession(credentials) as session:
            for kind in kinds:
                try:
                    reports[kind.value] = collect(Gmail(session), state, (kind,), manual)[kind.value]
                except GmailRequestError as exc:
                    reports[kind.value] = {"gmail_http_error": exc.status_code}
                    failed = True
        if any("messages" in result for result in reports.values()):
            print("GMAIL_READONLY_ACCESS=PASS")
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return int(failed or any(r.get("parse_failed") or r.get("missing_payload") for r in reports.values()))
    except Exception as exc:
        print(f"Collector failed during {phase} ({type(exc).__name__}).")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
