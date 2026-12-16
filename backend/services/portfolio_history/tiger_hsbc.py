"""Reconcile one established route using the existing private broker and Gmail evidence."""
import base64
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .broker_reference import _instant, _ledger_day, _read
from .daily_state import boundary
from .hsbc_evidence import parse_notice
from .models import HistoryImport, PERIOD_NAMESPACE
from .period_events import append_period_evidence, fingerprint
from .sources import dumps, number

CHANNEL = "tiger-hsbc-conditional"
PREFIX = "hsbc-conditional:"
ISSUE = "TIGER_HSBC_CONDITIONAL_MATCH"
SHANGHAI = ZoneInfo("Asia/Shanghai")
NOTICE_LAG = timedelta(minutes=5)
PAYER = re.compile(r"TIGER (?:B\*{6} \(\*{3} L\*{6}|BROKERS \(HK\) LIMITED)", re.IGNORECASE)


def _outgoing(row):
    return (row["currency"] == "HKD" and row["type"] == "出金"
            and row["desc"] in {"出金 汇丰银行", "出金 滙豐銀行"}
            and Decimal(number(row["amount"])) < 0)


def _compatible(ledger, funding):
    return (funding["completed_status"] is True and funding["type_desc"] == "出金"
            and funding["currency"] == ledger["currency"]
            and number(funding["amount"]) == number(ledger["amount"])
            and funding["updated_at"] == ledger["updated_at"]
            and _ledger_day(funding["business_date"]) == _ledger_day(ledger["business_date"])
            and funding["created_at"] == funding["updated_at"]
            and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(funding["id"] or "")) is not None)


def candidates(ledger, funding, notices):
    """Unique in both directions. Mail receipt is corroboration, never a posting clock."""
    pairs = []
    for row in ledger:
        if not _outgoing(row):
            continue
        records = [item for item in funding if _compatible(row, item)]
        if len(records) != 1:
            continue
        record, = records
        when = _instant(record["created_at"], milliseconds=True).astimezone(SHANGHAI)
        for notice in notices:
            event = notice["event"]
            if (event["direction"] == "IN" and event["currency"] == row["currency"]
                    and PAYER.fullmatch(notice["counterparty"])
                    and Decimal(event["native_amount"]) == -Decimal(number(row["amount"]))
                    and event["business_date"] == when.date().isoformat()
                    and abs(datetime.fromisoformat(event["observed_at"]) - when) <= NOTICE_LAG):
                pairs.append((row, record, notice, when))
    for pair in pairs:
        row, record, notice, _ = pair
        if sum(item[0]["id"] == row["id"] or str(item[1]["id"]) == str(record["id"])
               or item[2]["event"]["transfer_ref"] == notice["event"]["transfer_ref"]
               for item in pairs) == 1:
            yield pair


def _notices(session, folder, book, start, end):
    config = json.loads(_read(Path(folder) / "consumption-gmail-sync.json"))
    binding = config["hsbc_source"]
    if (binding.get("enabled") is not True or binding["portfolio_id"] != book.portfolio_id
            or Path(config["production_db"]).resolve() != (Path(folder).parent / "data/wealthpilot.db").resolve()):
        return
    archive = Path(config["archive"]) / "hsbc-evidence"
    receipts = session.query(HistoryImport).filter_by(portfolio_id=book.portfolio_id, broker="HSBC_ONE",
        account_id="wealth:7", source=PERIOD_NAMESPACE + "hsbc-gmail").filter(
            HistoryImport.coverage_start >= boundary(start).isoformat(),
            HistoryImport.coverage_start < boundary(end).isoformat()).all()
    seen = {}
    for receipt in receipts:
        digest = json.loads(receipt.evidence_json)["source_sha256"]
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("HSBC_SOURCE_DIGEST_INVALID")
        source = _read(archive / (digest + ".json"))
        if sha256(source).hexdigest() != digest:
            raise ValueError("HSBC_SOURCE_DIGEST_INVALID")
        item = json.loads(source)
        notice = parse_notice(base64.urlsafe_b64decode(item["raw"] + "==="), item["id"], item["internalDate"],
                              account_mask=binding["account_mask"], recipient=binding["recipient"])
        reference = notice["event"]["transfer_ref"]
        peer = notice["counterparty"]
        if reference in seen:
            if seen[reference] != peer:
                raise ValueError("HSBC_SOURCE_COUNTERPARTY_CONFLICT")
            continue
        seen[reference] = peer
        yield {**notice, "archive_sha256": digest}


def append_matches(session, book, account, ledger, funding, notices, *, ledger_sha, funding_sha):
    """Append only the corroborated broker leg. The bank event remains immutable."""
    receipts = []
    for row, record, notice, when in candidates(ledger, funding, notices):
        identity = fingerprint([book.owner_digest, "funding", str(record["id"])])
        reference = PREFIX + notice["event"]["transfer_ref"].split(":", 1)[1]
        # Keep the economic identity stable and retain each immutable source receipt.
        evidence = dumps(dict(account=book.owner_digest, ledger_id=fingerprint(row["id"]),
                              funding_id=fingerprint(str(record["id"])), bank_sha=notice["archive_sha256"],
                              ledger_sha=ledger_sha, funding_sha=funding_sha)).encode()
        event = dict(kind="CASH_TRANSFER", direction="OUT", economic_id=identity,
                     source_event_id=identity, business_date=when.date().isoformat(),
                     observed_at=when.isoformat(), currency="HKD", native_amount=number(row["amount"]),
                     transfer_scope="UNKNOWN", transfer_ref=reference)
        receipts.append(append_period_evidence(
            session, book.portfolio_id, "tiger", account, channel=CHANNEL,
            source_sha256=sha256(evidence).hexdigest(), start=when.date(),
            end=when.date() + timedelta(days=1), events=[event], source_document=evidence))
    return receipts


def refresh(session, folder, book, account, provider, end):
    """Use the already archived full SEC page. Only seek corroboration for enrolled routes."""
    from tigeropen.common.consts import SegmentType
    from .estimate_archive import _check_page, _ledger_path, _replace

    data = json.loads(_read(_ledger_path(folder, book.owner_digest, end)))
    ledger_sha = sha256(data["payload"].encode()).hexdigest()
    ledger = json.loads(data["payload"])
    if (ledger_sha != data["sha256"] or ledger["owner"] != book.owner_digest
            or ledger["end"] != end.isoformat()):
        raise ValueError("TIGER_LEDGER_BINDING_INVALID")
    rows = ledger["rows"]
    _check_page(rows, end)
    if not any(_outgoing(row) for row in rows):
        return
    with Session(bind=session.get_bind()) as reader:
        notices = list(_notices(reader, folder, book, end - timedelta(days=14), end + timedelta(days=2)))
    if not any(notice["event"]["direction"] == "IN" and PAYER.fullmatch(notice["counterparty"])
               and any(_outgoing(row) and Decimal(number(row["amount"])) == -Decimal(notice["event"]["native_amount"])
                       and abs((date.fromisoformat(notice["event"]["business_date"])
                                - _ledger_day(row["business_date"])).days) <= 1 for row in rows)
               for notice in notices):
        return
    path = Path(folder) / f"tiger-funding-{book.owner_digest}-{end.isoformat()}.json"
    if not path.exists():
        frame = provider.get_funding_history(seg_type=SegmentType.SEC)
        funding = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
        payload = dumps(dict(owner=book.owner_digest, day=end.isoformat(), rows=funding))
        _replace(path, dumps(dict(payload=payload, sha256=sha256(payload.encode()).hexdigest())))
    raw = json.loads(_read(path))
    digest = sha256(raw["payload"].encode()).hexdigest()
    funding = json.loads(raw["payload"])
    if digest != raw["sha256"] or funding["owner"] != book.owner_digest or funding["day"] != end.isoformat():
        raise ValueError("TIGER_FUNDING_BINDING_INVALID")
    with Session(bind=session.get_bind()) as writer:
        append_matches(writer, book, account, rows, funding["rows"], notices, ledger_sha=ledger_sha, funding_sha=digest)
