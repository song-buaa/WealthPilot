"""Read the native collector's private spool for explicitly bound accounts."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.shared_sqlite import private_file
from .native_bank_binding import record_fact
from .native_card_payment import apply_card_payment
from .native_bank_notices import (
    cmb_payment, observe_credit_card, parse_ccb_draw, parse_cmb_cash, parse_cmb_purchase, parse_loan_notice,
)
from backend.services.consumption.gmail_auth import private_directory, write_private
from .hang_seng_cn import apply_sms
from .hang_seng_cn_sms import Template, parse_sms

BJT = ZoneInfo("Asia/Shanghai")
APPLE_EPOCH = 978307200


class SpoolRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rowid: int = Field(gt=0)
    guid: str = Field(min_length=1, max_length=128)
    sender: str = Field(min_length=1, max_length=180)
    appleNS: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=8192)


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bank: str
    sender: str
    account_ref: str
    portfolio_id: int = Field(gt=0)
    baseline_ref: str | None = None
    contract: str | None = None
    card: str | None = None
    hang_seng_template: Template | None = None
    bank_marker: str | None = None


def _parse(row, rule, at, source):
    if rule.bank == "CMB" and rule.card:
        return parse_cmb_cash(row.body, at, source, rule.account_ref, rule.card)
    if rule.bank == "CMB_CARD" and rule.card and rule.bank_marker == "【招商银行】":
        return parse_cmb_purchase(row.body, at, source, rule.account_ref, rule.card)
    if rule.bank == "CCB" and rule.contract:
        return parse_ccb_draw(row.body, at, source, rule.account_ref, rule.contract)
    return parse_loan_notice(row.body, at, source, rule.account_ref,
                             bank=rule.bank, contract=rule.contract, card=rule.card)


def poll_spool(engine, path, rules, *, now=None, archive=None, installment=None, statements=None):
    """One bounded pass. Source receipts handle retries after partial commits.

    Invalid or ambiguous messages remain visible in the private spool. A
    failed read never advances a separate ingestion cursor.
    """
    path = private_file(Path(path))
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("NATIVE_BANK_SPOOL_LIMIT")
    payload = json.loads(path.read_bytes())
    if not isinstance(payload, list) or len(payload) > 10000:
        raise ValueError("NATIVE_BANK_SPOOL_LIMIT")
    now = now or datetime.now(BJT)
    stale = now.timestamp() - path.stat().st_mtime > 900
    folder = private_directory(Path(archive)) if archive else None
    counts = dict(recorded=0, replayed=0, unmatched=0, rejected=0, credit_observed=0)
    for value in payload:
        try:
            row = SpoolRow.model_validate(value)
            received = datetime.fromtimestamp(APPLE_EPOCH + row.appleNS / 1_000_000_000,
                                              timezone.utc).astimezone(BJT)
            if received > now:
                raise ValueError("NATIVE_BANK_FUTURE_MESSAGE")
            if any(word in row.body for word in ("验证码", "动态密码", "校验码", "短信密码", "一次性密码")):
                raise ValueError("NATIVE_BANK_NON_BUSINESS_MESSAGE")
            source = sha256(row.guid.encode()).hexdigest()
            choices = []
            for rule in rules:
                if row.sender != rule.sender:
                    continue
                if rule.bank == "HANG_SENG_CN" and rule.hang_seng_template:
                    try:
                        binding, fact = parse_sms(row.body, [rule.hang_seng_template])
                    except ValueError:
                        continue
                    if (binding.portfolio_id == rule.portfolio_id
                            and f"wealth:{binding.item_id}" == rule.account_ref):
                        choices.append((rule, (binding, fact)))
                elif rule.bank == "CREDIT_OBSERVATION" and rule.card and rule.bank_marker:
                    if observed := observe_credit_card(row.body, bank_marker=rule.bank_marker, suffix=rule.card):
                        choices.append((rule, observed))
                elif rule.baseline_ref and (fact := _parse(row, rule, received, source)):
                    choices.append((rule, fact))
            if not choices:
                # Unclassified real card alerts are kept by the original spool;
                # never infer direction, account, fees, category or principal.
                for rule in rules:
                    if (rule.bank == "CMB_CARD" and rule.sender == row.sender and rule.card
                            and rule.bank_marker == "【招商银行】" and "信用卡" in row.body):
                        if observe_credit_card(row.body, bank_marker=rule.bank_marker, suffix=rule.card):
                            counts["card_review_only"] = counts.get("card_review_only", 0) + 1
                            break
                counts["unmatched"] += 1
                continue
            if len(choices) != 1:
                raise ValueError("NATIVE_BANK_AMBIGUOUS_SOURCE")
            rule, fact = choices[0]
            # Keep GUID conflict checking. Only posted notices with an explicit
            # running balance have an extra retransmission discriminator.
            proof = None
            if ((rule.bank == "CMB" and rule.card and cmb_payment(row.body, rule.card))
                    or (rule.bank == "NJ" and fact.kind == "DRAW" and "摘要：贷款发放" in row.body)):
                proof = sha256(json.dumps([rule.bank, fact.business_at.isoformat(), row.body]).encode()).hexdigest()
            if rule.bank == "CMB_CARD" and (not rule.baseline_ref or not rule.account_ref.startswith("wealth:")):
                raise ValueError("CARD_BINDING_REQUIRED")
            if folder is not None:
                raw = json.dumps(row.model_dump(), ensure_ascii=False, sort_keys=True).encode()
                digest = sha256(raw).hexdigest()
                archived = folder / (digest + ".json")
                if not archived.exists():
                    write_private(archived, raw)
                if sha256(private_file(archived).read_bytes()).hexdigest() != digest:
                    raise ValueError("NATIVE_BANK_ARCHIVE_CONFLICT")
            if rule.bank == "CREDIT_OBSERVATION":
                counts["credit_observed"] += 1
                continue
            with Session(engine) as db:
                if rule.bank == "HANG_SENG_CN":
                    binding, notice = fact
                    if notice.event_at > received + timedelta(minutes=5):
                        raise ValueError("NATIVE_BANK_SOURCE_CLOCK_UNVERIFIED")
                    result = apply_sms(db, binding, notice, received_at=now,
                                       message_sha256=sha256(row.body.strip().encode()).hexdigest())
                else:
                    identity = sha256(json.dumps([rule.account_ref, rule.bank, rule.contract],
                                                 sort_keys=True).encode()).hexdigest()
                    fact = replace(fact, observed_at=received, obligation_ref=identity)
                    result = record_fact(db, portfolio_id=rule.portfolio_id,
                                         baseline_ref=rule.baseline_ref, fact=fact, posting_proof=proof)
                    if rule.bank == "CMB" and rule.card and cmb_payment(row.body, rule.card):
                        link = apply_card_payment(db, rules, rule, fact, row.body, result,
                                                  installment=installment, folder=statements)
                        if link:
                            counts[link] = counts.get(link, 0) + 1
            counts["replayed" if result["replayed"] else "recorded"] += 1
        except (ValueError, KeyError, TypeError, OverflowError, OSError, ArithmeticError):
            counts["rejected"] += 1
    return dict(counts, spool_stale=stale,
                state="PARTIAL" if stale or counts["rejected"] or counts["unmatched"] or counts.get("pending") else "OK")
