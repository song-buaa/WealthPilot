"""P2 quality gate and transactionally recorded Gmail source identity."""

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from sqlalchemy import Column, MetaData, String, Table, and_, or_, select
from sqlalchemy.dialects.sqlite import insert

from app.consumption_schema import QUALITY_TABLE, REVIEW_TABLE, TABLE
from backend.services.consumption.contracts import canonical_json, source_file_hash
from backend.services.consumption.ccb_quality import QualityStatus, assess_ccb
from backend.services.consumption.gmail_collector import CCB, CMB, archive_artifacts, ccb_mime_payloads, parsed_statement_facts
from backend.services.consumption.import_runner import (
    BootstrapError, BootstrapSource, bootstrap_prepared_sources, prepare_sources,
)
from backend.services.consumption.models import Account, ImportBatch

RECEIPTS = Table(
    TABLE, MetaData(),
    Column("cycle_key", String(64), primary_key=True),
    Column("facts_hash", String(64), nullable=False),
)
CCB_REVIEWS = Table(
    REVIEW_TABLE, MetaData(),
    Column("source_hash", String(64), primary_key=True),
    Column("statement_date", String(10)),
    Column("reason", String(160), nullable=False),
)
CCB_QUALITY_DECISIONS = Table(
    QUALITY_TABLE, MetaData(),
    Column("source_hash", String(64), primary_key=True),
    Column("statement_date", String(10), nullable=False),
    Column("status", String(24), nullable=False),
    Column("reason", String(160), nullable=False),
    Column("evidence", String, nullable=False),
)


def _hash(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _approved(prepared):
    """Fail closed on unknown fields required for unattended consumption."""
    parsed = prepared.parsed_statement
    meta = parsed.metadata
    if meta.source_format == "EML":
        from backend.services.consumption.adapters.cmb_credit_card_eml import cmb_eml_errors

        return not cmb_eml_errors(parsed)
    if not meta.statement_date or not meta.account_masked:
        return False
    ids = set()
    for row in parsed.transactions:
        section = row.parser_provenance.get("statement_section")
        if (
            row.source_row_identity in ids
            or not row.transaction_date or not row.instrument_masked
            or not row.amount.is_finite()
            or row.settlement_amount is None or not row.settlement_amount.is_finite()
            or row.currency != "CNY" or row.settlement_currency != "CNY"
            or section not in {"CONSUMPTION", "REFUND", "CREDIT_CARD_REPAYMENT", "INSTALLMENT", "FEE_INTEREST"}
            or (row.transaction_date > meta.statement_date and section != "INSTALLMENT")
            or (section in {"REFUND", "CREDIT_CARD_REPAYMENT"} and row.amount > 0)
            or (section == "CONSUMPTION" and row.amount < 0)
        ):
            return False
        ids.add(row.source_row_identity)
    return True


def _candidate(path, kind=CMB):
    if path.is_symlink() or not path.is_file():
        return None
    content = path.read_bytes()
    digest = source_file_hash(content)
    if path.stem != digest or (path.suffix == ".pdf") != content.startswith(b"%PDF-"):
        return None
    try:
        prepared, = prepare_sources((BootstrapSource(kind, content, "gmail-original"),))
    except BootstrapError:
        return None
    if prepared.parsed_statement.metadata.source_file_hash != digest:
        return None
    identity, facts, _ = parsed_statement_facts(kind, prepared.parsed_statement)
    if not identity:
        return None
    bank, account, cycle = identity
    return prepared, _hash((bank, account, cycle.isoformat())), _hash(facts)


def ingest_archive(session, archive: Path, *, ccb_enabled=False, bank_insertions=None, schema_provisioned=False):
    """Import only accepted collector originals. The caller owns the transaction."""
    counts = Counter(new=0, duplicate=0, review=0, inserted_raw=0)
    seen_cycles = dict(session.execute(select(RECEIPTS.c.cycle_key, RECEIPTS.c.facts_hash)).all())
    imported_hashes = set(session.scalars(select(ImportBatch.source_file_hash)))
    proposed = defaultdict(list)
    review_fingerprints = defaultdict(set)
    # An old manually loaded CCB cycle without a proof of equality is held
    # rather than overwritten. Receipts still identify automated exact facts.
    historical_ccb = {
        _hash((CCB, masked, cycle.isoformat()))
        for masked, cycle in session.query(Account.masked_account_identifier, ImportBatch.statement_period_end)
        .join(ImportBatch, ImportBatch.account_id == Account.id)
        .filter(ImportBatch.institution == "CCB", ImportBatch.status == "COMPLETED")
        if masked and cycle
    } if ccb_enabled else set()
    held = {}
    warning_evidence = {}
    accepted_warnings = []

    def hold(path, candidate, reason):
        if len(path.stem) != 64 or any(char not in "0123456789abcdef" for char in path.stem):
            return
        cycle = candidate[0].parsed_statement.metadata.statement_date if candidate else None
        held[path.stem] = {"source_hash": path.stem, "statement_date": cycle.isoformat() if cycle else None,
                           "reason": reason}

    for kind in (CMB, CCB):
        root = archive / kind.value
        direct = set()
        witnesses = defaultdict(list)
        if kind == CCB and ccb_enabled:
            for envelope in (root / "source-messages").glob("*.eml"):
                if envelope.is_file() and not envelope.is_symlink():
                    direct.update(source_file_hash(body) for body, _ in ccb_mime_payloads(envelope.read_bytes()))
            for path in sorted(archive_artifacts(root / "review-evidence", kind)):
                candidate = _candidate(path, kind)
                if candidate:
                    prepared, key, fingerprint = candidate
                    witnesses[key, fingerprint].append(prepared.parsed_statement)
        counts["duplicate"] += len(archive_artifacts(root / "duplicates", kind))
        paths = archive_artifacts(root / "originals", kind) + archive_artifacts(root / "review", kind)
        for path in sorted(paths):
            was_held = path.parent.name == "review"
            if (kind == CCB and (not ccb_enabled or path.stem not in direct)) or path.is_symlink() or not path.is_file():
                counts["review"] += 1
                if kind == CCB and ccb_enabled:
                    hold(path, None, "CCB_DIRECT_ENVELOPE_REQUIRED")
                continue
            candidate = _candidate(path) if kind == CMB else _candidate(path, kind)
            if candidate is None:
                counts["review"] += 1
                if kind == CCB:
                    hold(path, None, "CCB_PARSER_VALIDATION_FAILED")
                continue
            prepared, key, fingerprint = candidate
            if not was_held and prepared.parsed_statement.metadata.source_file_hash in imported_hashes:
                counts["duplicate"] += 1
                continue
            if kind == CMB:
                approved = not was_held and _approved(prepared)
            else:
                statement = prepared.parsed_statement
                assessment = assess_ccb(statement)
                for witness in witnesses[key, fingerprint]:
                    proven = assess_ccb(statement, witness)
                    if proven.status == QualityStatus.PASS_WITH_WARNING:
                        assessment = proven
                        warning_evidence[path] = {
                            "source_hash": path.stem, "statement_date": statement.metadata.statement_date.isoformat(),
                            "status": assessment.status, "reason": assessment.reasons[0],
                            "evidence": canonical_json({
                                "witness_hash": witness.metadata.source_file_hash,
                                "source_row_identity": assessment.source_row_identity,
                                "difference_cny": str(assessment.difference),
                            }),
                        }
                        break
                approved = assessment.status == QualityStatus.PASS_WITH_WARNING or (
                    assessment.status == QualityStatus.PASS and not was_held
                )
                if was_held and seen_cycles.get(key) == fingerprint:
                    counts["duplicate"] += 1
                    continue
            if not approved:
                counts["review"] += 1
                review_fingerprints[key].add(fingerprint)
                if kind == CCB:
                    hold(path, candidate, ",".join(assessment.reasons)[:160] or "CCB_CYCLE_DIFFERENT_FACTS")
                continue
            if key in seen_cycles:
                counts["duplicate" if seen_cycles[key] == fingerprint else "review"] += 1
                if kind == CCB and seen_cycles[key] != fingerprint:
                    hold(path, candidate, "CCB_CYCLE_DIFFERENT_FACTS")
                continue
            if kind == CCB and key in historical_ccb:
                counts["review"] += 1
                hold(path, candidate, "CCB_IMPORTED_CYCLE_WITHOUT_MATCHING_SOURCE_PROOF")
                continue
            if kind == CMB and prepared.parsed_statement.metadata.source_format == "EML":
                from email import policy
                from email.parser import BytesParser
                from backend.services.consumption.gmail_collector import is_statement

                meta = prepared.parsed_statement.metadata
                envelope = BytesParser(policy=policy.default).parsebytes(path.read_bytes(), headersonly=True)
                if not is_statement(CMB, str(envelope.get("From", "")), str(envelope.get("Subject", ""))):
                    counts["review"] += 1
                    continue
                legacy_overlap = session.query(ImportBatch).filter(
                    ImportBatch.institution == "CMB", ImportBatch.statement_type == "CREDIT_CARD",
                    ImportBatch.status == "COMPLETED",
                    or_(
                        ImportBatch.statement_period_end == meta.statement_period_end,
                        and_(
                            ImportBatch.statement_period_end.is_(None),
                            ImportBatch.observed_transaction_end >= meta.statement_period_start,
                            ImportBatch.observed_transaction_start <= meta.statement_period_end,
                        ),
                    ),
                ).first()
                if legacy_overlap:
                    counts["review"] += 1
                    continue
            proposed[key].append((prepared, fingerprint, path))
    staged = []
    receipts = []
    for key, versions in proposed.items():
        # If the first observation of a cycle already disagrees with another
        # version, hold the whole cycle rather than promote a search-order winner.
        fingerprints = {fingerprint for _, fingerprint, _ in versions} | review_fingerprints[key]
        if len(fingerprints) != 1:
            counts["review"] += len(versions)
            for prepared, _, path in versions:
                if prepared.kind == CCB:
                    hold(path, (prepared,), "CCB_CYCLE_DIFFERENT_FACTS")
            continue
        prepared, fingerprint, _ = versions[0]
        staged.append(prepared)
        receipts.append({"cycle_key": key, "facts_hash": fingerprint})
        accepted_warnings.extend(warning_evidence[path] for _, _, path in versions if path in warning_evidence)
        counts["duplicate"] += len(versions) - 1
    if staged:
        result = bootstrap_prepared_sources(session, tuple(staged), match_refunds=True)
        if not result.invariant_passed or result.new_batch_count != len(staged):
            raise BootstrapError("Gmail import invariant failed")
        session.execute(RECEIPTS.insert(), receipts)
        counts["new"] = result.new_batch_count
        counts["inserted_raw"] = result.inserted_raw_row_count
        if bank_insertions is not None:
            for item in staged:
                bucket = bank_insertions.setdefault(item.kind.value, {"statements": 0, "transactions": 0})
                bucket["statements"] += 1
                bucket["transactions"] += len(item.parsed_statement.transactions)
    if held:
        if not schema_provisioned:
            CCB_REVIEWS.create(session.connection(), checkfirst=True)
        session.execute(insert(CCB_REVIEWS).on_conflict_do_nothing(), list(held.values()))
    if accepted_warnings:
        if not schema_provisioned:
            CCB_QUALITY_DECISIONS.create(session.connection(), checkfirst=True)
        session.execute(insert(CCB_QUALITY_DECISIONS).on_conflict_do_nothing(), accepted_warnings)
    return dict(counts)
