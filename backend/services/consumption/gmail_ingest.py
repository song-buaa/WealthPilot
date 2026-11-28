"""P2 quality gate and transactionally recorded Gmail source identity."""

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from sqlalchemy import Column, MetaData, String, Table, select

from app.consumption_schema import TABLE
from backend.services.consumption.contracts import canonical_json, source_file_hash
from backend.services.consumption.gmail_collector import CCB, CMB, parsed_statement_facts
from backend.services.consumption.import_runner import (
    BootstrapError, BootstrapSource, bootstrap_prepared_sources, prepare_sources,
)
from backend.services.consumption.models import ImportBatch

RECEIPTS = Table(
    TABLE, MetaData(),
    Column("cycle_key", String(64), primary_key=True),
    Column("facts_hash", String(64), nullable=False),
)


def _hash(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def _approved(prepared):
    """Fail closed on unknown fields required for unattended consumption."""
    parsed = prepared.parsed_statement
    meta = parsed.metadata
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


def _candidate(path):
    if path.is_symlink() or not path.is_file():
        return None
    content = path.read_bytes()
    digest = source_file_hash(content)
    if path.stem != digest or not content.startswith(b"%PDF-"):
        return None
    try:
        prepared, = prepare_sources((BootstrapSource(CMB, content, "gmail-original"),))
    except BootstrapError:
        return None
    if prepared.parsed_statement.metadata.source_file_hash != digest:
        return None
    identity, facts, _ = parsed_statement_facts(CMB, prepared.parsed_statement)
    if not identity:
        return None
    bank, account, cycle = identity
    return prepared, _hash((bank, account, cycle.isoformat())), _hash(facts)


def ingest_archive(session, archive: Path):
    """Import only accepted collector originals. The caller owns the transaction."""
    counts = Counter(new=0, duplicate=0, review=0, inserted_raw=0)
    seen_cycles = dict(session.execute(select(RECEIPTS.c.cycle_key, RECEIPTS.c.facts_hash)).all())
    imported_hashes = set(session.scalars(select(ImportBatch.source_file_hash)))
    proposed = defaultdict(list)
    review_fingerprints = defaultdict(set)
    # CCB is held here until a direct Gmail original and reconciliation pass
    # acceptance. Forwarded-validation is never a discovery directory.
    for kind, suffix in ((CMB, ".pdf"), (CCB, ".eml")):
        root = archive / kind.value
        for path in (root / "review").glob("*" + suffix):
            counts["review"] += 1
            if kind == CMB and (candidate := _candidate(path)):
                _, key, fingerprint = candidate
                review_fingerprints[key].add(fingerprint)
        counts["duplicate"] += len(list((root / "duplicates").glob("*" + suffix)))
        for path in sorted((root / "originals").glob("*" + suffix)):
            if kind == CCB or path.is_symlink() or not path.is_file():
                counts["review"] += 1
                continue
            candidate = _candidate(path)
            if candidate is None:
                counts["review"] += 1
                continue
            prepared, key, fingerprint = candidate
            if prepared.parsed_statement.metadata.source_file_hash in imported_hashes:
                counts["duplicate"] += 1
                continue
            if not _approved(prepared):
                counts["review"] += 1
                review_fingerprints[key].add(fingerprint)
                continue
            if key in seen_cycles:
                counts["duplicate" if seen_cycles[key] == fingerprint else "review"] += 1
                continue
            proposed[key].append((prepared, fingerprint))
    staged = []
    receipts = []
    for key, versions in proposed.items():
        # If the first observation of a cycle already disagrees with another
        # version, hold the whole cycle rather than promote a search-order winner.
        fingerprints = {fingerprint for _, fingerprint in versions} | review_fingerprints[key]
        if len(fingerprints) != 1:
            counts["review"] += len(versions)
            continue
        prepared, fingerprint = versions[0]
        staged.append(prepared)
        receipts.append({"cycle_key": key, "facts_hash": fingerprint})
        counts["duplicate"] += len(versions) - 1
    if staged:
        result = bootstrap_prepared_sources(session, tuple(staged), match_refunds=True)
        if not result.invariant_passed or result.new_batch_count != len(staged):
            raise BootstrapError("Gmail import invariant failed")
        session.execute(RECEIPTS.insert(), receipts)
        counts["new"] = result.new_batch_count
        counts["inserted_raw"] = result.inserted_raw_row_count
    return dict(counts)
