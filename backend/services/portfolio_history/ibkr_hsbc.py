"""Append an evidence-bound HSBC-to-IBKR association without editing either source."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from .period_events import append_period_evidence
from .provider_performance import parse_ibkr_performance
from .sources import dumps

CHANNEL = "ibkr-hsbc-conditional"
PREFIX = "hsbc-ibkr-conditional:"
ISSUE = "HSBC_IBKR_CONDITIONAL_MATCH"
PAYEE = re.compile(r"INTERACTIVE (?:B\*{6} L\*{2}|BROKERS LLC)", re.I)


def append_matches(session, portfolio_id, account, body, notices, *, start, end):
    report = parse_ibkr_performance(body, account, zone="America/New_York",
                                    requested_start=start, requested_end=end)
    pairs = []
    for event in report["events"]:
        if (event["kind"], event["direction"], event["currency"]) != ("EXTERNAL_CASH", "IN", "HKD"):
            continue
        posted = datetime.fromisoformat(event["event_at"])
        for notice in notices:
            bank = notice["event"]
            if (bank["direction"] == "OUT" and bank["currency"] == "HKD"
                    and PAYEE.fullmatch(notice["counterparty"])
                    and Decimal(bank["native_amount"]) == -Decimal(event["native_amount"])
                    and bank["business_date"] == posted.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
                    and timedelta() <= posted - datetime.fromisoformat(bank["observed_at"]) <= timedelta(hours=1)):
                pairs.append((event, notice))
    receipts = []
    for event, notice in pairs:
        bank = notice["event"]
        if sum(other["economic_id"] == event["economic_id"] or n["event"]["transfer_ref"] == bank["transfer_ref"]
               for other, n in pairs) != 1:
            continue
        proof = dumps({"bank_sha": notice["archive_sha256"], "flex_sha": report["source_sha256"]}).encode()
        marker = dict(event, kind="CASH_TRANSFER", transfer_scope="UNKNOWN",
                      transfer_ref=PREFIX + bank["transfer_ref"].split(":", 1)[1])
        day = date.fromisoformat(event["business_date"])
        receipts.append(append_period_evidence(
            session, portfolio_id, "ibkr", account, channel=CHANNEL, source_sha256=sha256(proof).hexdigest(),
            start=day, end=day + timedelta(days=1), events=[marker], source_document=proof))
    return receipts
