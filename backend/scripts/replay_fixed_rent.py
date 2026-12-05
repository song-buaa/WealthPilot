"""Run the configured fixed-rent rule at an explicit clock in an isolated DB."""

import argparse
from datetime import datetime, timezone
import json

from backend.services.consumption.gmail_sync import SyncRuntime
from backend.services.consumption.recurring_rent import run_rent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="Timezone-aware clock for isolated verification.")
    args = parser.parse_args()
    runtime = SyncRuntime.configured()
    if runtime.contract is not None or runtime.fixed_rent is None:
        parser.error("an isolated database and a fixed_rent configuration are required")
    with runtime.session(write=True, recurring_rent=True) as session:
        receipts = run_rent(session, runtime.fixed_rent, args.as_of or datetime.now(timezone.utc))
    print(json.dumps([{key: row[key] for key in ("month", "outcome", "scheduled_at", "executed_at")}
                      for row in receipts], ensure_ascii=False))


if __name__ == "__main__":
    main()
