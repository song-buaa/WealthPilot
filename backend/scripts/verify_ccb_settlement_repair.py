"""Verify the narrowly proven CCB BYN settlement correction on an isolated copy."""

import argparse
from decimal import Decimal
from pathlib import Path

from backend.services.consumption.adapters.ccb_credit_card_eml import parse_ccb_credit_card_eml
from backend.services.consumption.contracts import canonical_json, raw_row_fingerprint
from backend.services.consumption.economic_events import RuleSource
from backend.services.consumption.gmail_sync import SyncRuntime
from backend.services.consumption.import_service import _match_fingerprint
from backend.services.consumption.models import EconomicEvent, EventRawLink, ImportBatch, RawTransaction
from backend.services.consumption.normalization.service import EconomicEventNormalizer, _fx


def repair(session, statements):
    updated = 0
    for statement in statements:
        for source in statement.transactions:
            if source.parser_provenance.get("source_currency_code") != "933":
                continue
            raw = session.query(RawTransaction).join(ImportBatch).filter(
                ImportBatch.institution == "CCB",
                ImportBatch.source_file_hash == statement.metadata.source_file_hash,
                RawTransaction.source_row_identity == source.source_row_identity,
                RawTransaction.is_active.is_(True),
            ).one()
            links = [link for link in raw.event_links if link.is_active]
            if len(links) != 1 or session.query(EventRawLink).filter_by(
                event_id=links[0].event_id, is_active=True,
            ).count() != 1:
                raise ValueError("Repair requires one unambiguous active event")
            event = session.get(EconomicEvent, links[0].event_id)
            if (
                not event.is_active or event.event_type != "CONSUMPTION"
                or event.amount != abs(source.amount) or event.event_date != source.transaction_date
                or raw.amount != source.amount or source.currency != "BYN"
                or source.settlement_currency != "CNY" or source.settlement_amount is None
                or session.query(EconomicEvent).filter_by(original_event_id=event.id, is_active=True).first()
            ):
                raise ValueError("Repair source or refund precondition failed")
            if (
                raw.currency == "BYN" and raw.settlement_currency == "CNY"
                and raw.settlement_amount == source.settlement_amount
                and event.currency == "BYN" and event.fx_source == "BANK_SETTLEMENT"
            ):
                continue
            if (
                raw.currency != "CNY" or raw.settlement_currency is not None
                or raw.settlement_amount != source.settlement_amount
            ):
                raise ValueError("Unexpected before-image for BYN repair")
            raw.currency = source.currency
            raw.settlement_currency = source.settlement_currency
            raw.settlement_amount = source.settlement_amount
            raw.parser_provenance = canonical_json(source.parser_provenance)
            raw.source_field_availability = canonical_json({
                "transaction_date": source.transaction_date_availability.value,
                "posting_date": source.posting_date_availability.value,
                **{key: value.value for key, value in source.field_availability.items()},
            })
            raw.source_row_fingerprint_candidate = raw_row_fingerprint(institution="CCB", transaction=source)
            raw.match_fingerprint = _match_fingerprint(
                account_id=raw.account_id, payment_instrument_id=raw.payment_instrument_id,
                institution="CCB", transaction=source,
            )
            event.currency = raw.currency
            event.base_amount, event.fx_rate, fx_source = _fx(raw)
            event.fx_source = fx_source.value
            updated += EconomicEventNormalizer._append_projection_if_changed(
                session, event, "BANK_SETTLEMENT_SOURCE_CORRECTION", RuleSource.DESCRIPTION_RULE,
            )
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("eml", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        runtime = SyncRuntime.configured()
        if runtime.contract:
            raise ValueError("Isolated verification requires an isolated database")
        statements = tuple(parse_ccb_credit_card_eml(path.read_bytes()) for path in args.eml)
        with runtime.session(write=True) as session:
            before = runtime._net(session)
            corrected = repair(session, statements)
            delta = runtime._net(session) - before
        print(f"Corrected projections: {corrected}; Net CNY change: {delta.quantize(Decimal('0.01'))}")
    except Exception as exc:
        print(f"Isolated settlement verification failed ({type(exc).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
