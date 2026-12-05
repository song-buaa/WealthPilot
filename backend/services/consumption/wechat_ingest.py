"""Source-proven wallet admission and order-level overlap handling."""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

from sqlalchemy import Column, MetaData, String, Table, select

from app.consumption_schema import WECHAT_TABLE
from backend.services.consumption.contracts import canonical_json, source_file_hash
from backend.services.consumption.gmail_collector import WECHAT, archive_artifacts, wechat_mime_payloads
from backend.services.consumption.import_runner import (
    BootstrapError, BootstrapSource, bootstrap_prepared_sources, prepare_sources,
)
from backend.services.consumption.models import Account, RawTransaction

WECHAT_RECEIPTS = Table(
    WECHAT_TABLE, MetaData(),
    Column("source_hash", String(64), primary_key=True),
    Column("period_start", String(10)),
    Column("period_end", String(10)),
    Column("accepted_at", String(32)),
    Column("reason", String(160), nullable=False),
)
STATE_FIELDS = {"exported_at", "status", "status_history", "wechat_event"}


def _immutable(provenance):
    return {key: value for key, value in provenance.items() if key not in STATE_FIELDS}


def _unresolved_orders(staged, existing_orders):
    groups = defaultdict(list)
    for _, prepared in staged:
        for row in prepared.parsed_statement.transactions:
            if row.source_row_identity not in existing_orders:
                groups[row.source_row_identity].append(row)
    conflicts = set()
    for identity, rows in groups.items():
        if len(rows) < 2:
            continue
        core = {(row.amount, canonical_json(_immutable(row.parser_provenance)), row.raw_description) for row in rows}
        observations = sorted((row.parser_provenance["exported_at"], row.parser_provenance["status"]) for row in rows)
        if len(core) > 1:
            conflicts.add(identity)
        elif len({status for _, status in observations}) > 1:
            amounts = [_merchant_status(status, abs(rows[0].amount)) for _, status in observations]
            if (rows[0].parser_provenance["transaction_type"] != "商户消费"
                    or rows[0].parser_provenance["direction"] != "支出"
                    or None in amounts or amounts != sorted(amounts)
                    or any(a < 0 < b for a, b in zip(amounts, amounts[1:]))
                    or len(set(observations)) != len({when for when, _ in observations})):
                conflicts.add(identity)
    return conflicts


def _merchant_status(value, gross):
    if value in {"支付中", "待支付", "处理中"}:
        return Decimal(-1)
    if value == "支付成功":
        return Decimal(0)
    if value == "已全额退款":
        return gross
    partial = re.fullmatch(r"已退款\s*\([¥￥]?([0-9]+(?:\.[0-9]{1,2})?)\)", value)
    if partial:
        total = Decimal(partial[1])
        if 0 < total <= gross:
            return total
    return None


def _status_update(old, row, source_hash):
    before, after = json.loads(old.parser_provenance), row.parser_provenance
    if (old.amount != row.amount or old.currency != row.currency or old.transaction_date != row.transaction_date
            or old.raw_counterparty != row.counterparty or old.raw_description != row.raw_description
            or _immutable(before) != _immutable(after)):
        raise ValueError("WECHAT_ORDER_FACT_CONFLICT")
    if before["status"] == after["status"]:
        return None
    if after["transaction_type"] != "商户消费" or after["direction"] != "支出":
        raise ValueError("WECHAT_ORDER_STATUS_CONFLICT")
    previous, current = (_merchant_status(p["status"], abs(row.amount)) for p in (before, after))
    if previous is None or current is None or before["exported_at"] == after["exported_at"]:
        raise ValueError("WECHAT_ORDER_STATUS_CONFLICT")
    newer = after["exported_at"] > before["exported_at"]
    earlier, later = (previous, current) if newer else (current, previous)
    if later < earlier or earlier < 0 < later:
        raise ValueError("WECHAT_ORDER_STATUS_CONFLICT")
    entry = {"status": after["status"], "exported_at": after["exported_at"], "source_hash": source_hash}
    history = before.get("status_history", [
        {"status": before["status"], "exported_at": before["exported_at"],
         "source_hash": old.import_batch.source_file_hash},
    ])
    if entry not in history:
        history.append(entry)
    latest = after if newer else before
    # Status evidence is metadata. Only an independently linked Refund Event changes net amount.
    return canonical_json(latest | {"status_history": sorted(history, key=lambda evidence: evidence["exported_at"])})


def ingest_wechat(session, archive, *, sender, profile, schema_provisioned=False):
    counts = Counter(new=0, duplicate=0, review=0, inserted_raw=0, repeated_orders=0, status_updates=0)
    root = archive / WECHAT.value
    if not schema_provisioned:
        WECHAT_RECEIPTS.create(session.connection(), checkfirst=True)
    receipts = dict(session.execute(select(WECHAT_RECEIPTS.c.source_hash, WECHAT_RECEIPTS.c.accepted_at)).all())
    known_profiles = set(session.scalars(select(Account.masked_account_identifier)
                                         .where(Account.institution == "WECHAT")))
    direct = {source_file_hash(content) for envelope in (root / "source-messages").glob("*.eml")
              if envelope.is_file() and not envelope.is_symlink()
              for content, _ in wechat_mime_payloads(envelope.read_bytes(), sender)}
    orders = {}
    for raw in session.scalars(select(RawTransaction).join(Account)
                              .where(Account.institution == "WECHAT",
                                     Account.masked_account_identifier == profile)).all():
        orders.setdefault(raw.source_row_identity, []).append(raw)

    counts["review"] = len(archive_artifacts(root / "review", WECHAT))
    staged = []

    def receipt(digest, reason, *, statement=None, accepted_at=None):
        meta = statement.metadata if statement else None
        session.execute(WECHAT_RECEIPTS.insert().values(
            source_hash=digest, period_start=meta.statement_period_start.isoformat() if meta else None,
            period_end=meta.statement_period_end.isoformat() if meta else None,
            accepted_at=accepted_at, reason=reason,
        ))

    for path in sorted(archive_artifacts(root / "originals", WECHAT)):
        digest = path.stem
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            counts["review"] += 1
            continue
        if digest in receipts:
            counts["duplicate" if receipts[digest] else "review"] += 1
            continue
        if digest not in direct or not path.is_file() or path.is_symlink():
            receipt(digest, "WECHAT_AUTHENTICATED_ENVELOPE_REQUIRED")
            counts["review"] += 1
            continue
        source = path.read_bytes()
        if source_file_hash(source) != digest:
            receipt(digest, "WECHAT_ARCHIVE_HASH_MISMATCH")
            counts["review"] += 1
            continue
        try:
            prepared, = prepare_sources((BootstrapSource(WECHAT, source, "gmail-original"),))
        except BootstrapError:
            receipt(digest, "WECHAT_ADAPTER_VALIDATION_FAILED")
            counts["review"] += 1
            continue
        statement = prepared.parsed_statement
        if statement.metadata.account_masked != profile or known_profiles - {profile}:
            receipt(digest, "WECHAT_PROFILE_MISMATCH", statement=statement)
            counts["review"] += 1
            continue
        staged.append((digest, prepared))

    conflicts = _unresolved_orders(staged, orders)
    for digest, prepared in sorted(staged, key=lambda item: (
        item[1].parsed_statement.transactions[0].parser_provenance["exported_at"]
        if item[1].parsed_statement.transactions else "", item[0],
    )):
        statement = prepared.parsed_statement
        additions, updates = [], []
        try:
            for row in statement.transactions:
                existing = orders.get(row.source_row_identity, ())
                if row.source_row_identity in conflicts:
                    raise ValueError("WECHAT_CONFLICTING_NEW_EXPORTS")
                elif not existing:
                    additions.append(row)
                elif len(existing) != 1 or not existing[0].is_active:
                    raise ValueError("WECHAT_ORDER_IDENTITY_AMBIGUOUS")
                elif updated := _status_update(existing[0], row, digest):
                    updates.append((existing[0], updated))
        except ValueError as exc:
            receipt(digest, str(exc), statement=statement)
            counts["review"] += 1
            continue
        reproject = []
        for raw, provenance in updates:
            if json.loads(raw.parser_provenance)["wechat_event"] != json.loads(provenance)["wechat_event"]:
                reproject.append(raw)
            raw.parser_provenance = provenance
        item = replace(prepared, parsed_statement=replace(statement, transactions=tuple(additions)))
        result = bootstrap_prepared_sources(session, (item,), match_refunds=True, reproject_raws=tuple(reproject))
        if not result.invariant_passed or result.inserted_raw_row_count != len(additions):
            raise BootstrapError("WECHAT_IMPORT_INVARIANT_FAILED")
        if additions:
            for raw in session.scalars(select(RawTransaction).join(Account)
                .where(Account.institution == "WECHAT", Account.masked_account_identifier == profile,
                       RawTransaction.source_row_identity.in_([row.source_row_identity for row in additions]))):
                orders[raw.source_row_identity] = [raw]
        counts["status_updates"] += len(updates)
        counts["repeated_orders"] += len(statement.transactions) - len(additions)
        counts["new" if additions or updates else "duplicate"] += 1
        counts["inserted_raw"] += len(additions)
        receipt(digest, "PASS", statement=statement, accepted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return dict(counts)
