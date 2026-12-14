"""Data-driven economic classifications verified by stable instrument IDs.

The main lookup uses durable conId/ISIN evidence. The source-qualified Tiger
listing corrections handle known STK wrappers and preserve stable-ID conflicts.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VerifiedAssetClassification:
    con_id: int | None
    isin: str | None
    vehicle_type: str
    economic_asset_class: str
    economic_asset_subclass: str | None
    verification_source: str
    verified_at: str


_VERIFIED_AT = "2026-08-18T00:00:00+00:00"

VERIFIED_ASSET_CLASSIFICATIONS = (
    VerifiedAssetClassification(
        con_id=272686955,
        isin="IE00BYXPSP02",
        vehicle_type="ETF",
        economic_asset_class="FIXED_INCOME",
        economic_asset_subclass="SHORT_TERM_TREASURY",
        verification_source="issuer_verified_case1_instrument",
        verified_at=_VERIFIED_AT,
    ),
    VerifiedAssetClassification(
        con_id=354532794,
        isin="IE00BGYWSV06",
        vehicle_type="ETF",
        economic_asset_class="FIXED_INCOME",
        economic_asset_subclass="SHORT_TERM_CORPORATE_BOND",
        verification_source="issuer_verified_case1_instrument",
        verified_at=_VERIFIED_AT,
    ),
    VerifiedAssetClassification(
        con_id=79000139,
        isin="IE00B3VWN518",
        vehicle_type="ETF",
        economic_asset_class="FIXED_INCOME",
        economic_asset_subclass="GOVERNMENT_BOND",
        verification_source="issuer_verified_case1_instrument",
        verified_at=_VERIFIED_AT,
    ),
    VerifiedAssetClassification(
        con_id=79000224,
        isin="IE00B3VWN179",
        vehicle_type="ETF",
        economic_asset_class="FIXED_INCOME",
        economic_asset_subclass="SHORT_TERM_TREASURY",
        verification_source="issuer_verified_case1_instrument",
        verified_at=_VERIFIED_AT,
    ),
    VerifiedAssetClassification(
        con_id=354802220,
        isin="IE00BGSF1X88",
        vehicle_type="ETF",
        economic_asset_class="FIXED_INCOME",
        economic_asset_subclass="SHORT_TERM_TREASURY",
        verification_source="issuer_verified_case1_instrument",
        verified_at=_VERIFIED_AT,
    ),
    VerifiedAssetClassification(
        con_id=756733,
        isin="US78462F1030",
        vehicle_type="ETF",
        economic_asset_class="EQUITY",
        economic_asset_subclass="EQUITY_LARGE_CAP",
        verification_source="verified_equity_etf_fixture",
        verified_at=_VERIFIED_AT,
    ),
)

BY_CON_ID = {
    item.con_id: item
    for item in VERIFIED_ASSET_CLASSIFICATIONS
    if item.con_id is not None
}
BY_ISIN = {
    item.isin.upper(): item
    for item in VERIFIED_ASSET_CLASSIFICATIONS
    if item.isin
}


# Public issuer evidence for a hypothetical listed gold holding. This is not
# a broker contract, an account attestation, or a mapping for stored positions.
RESEARCH_GOLD_LISTINGS = {
    "GLDM:US": VerifiedAssetClassification(
        None, "US98149E3036", "OTHER", "COMMODITY", "GOLD_EXPOSURE",
        "https://www.ssga.com/us/en/intermediary/etfs/spdr-gold-minishares-gldm",
        "2026-12-14",
    ),
}


_USD_LISTINGS = {
    "QQQ:US": VerifiedAssetClassification(
        None, "US46090E1038", "ETF", "EQUITY", "EQUITY_LARGE_CAP",
        "https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html",
        "2026-10-20",
    ),
    "LI:US": VerifiedAssetClassification(
        None, "US50202M1027", "ADR", "EQUITY", None,
        "https://adr.db.com/drwebrebrand/dr-universe/dr_details.html?identifier=11703",
        "2026-11-12",
    ),
    "PDD:US": VerifiedAssetClassification(
        None, "US7223041028", "ADR", "EQUITY", None,
        "https://adr.db.com/drwebrebrand/dr-universe/dr_details.html?identifier=11378",
        "2026-11-12",
    ),
}


def find_verified_listing(evidence):
    """Resolve broker-qualified USD listings, preserving conflicting stable IDs."""
    if evidence.broker == "snowball":
        # IBKR STK is a trading wrapper. Require the full catalog binding,
        # including the publisher ISIN and the actual primary listing.
        product = _USD_LISTINGS["QQQ:US"]
        con_id = str(evidence.con_id)
        if con_id != "320227571" and evidence.isin != product.isin:
            return None, False
        if (con_id != "320227571" or evidence.isin != product.isin
                or evidence.listing_symbol != "QQQ:US" or evidence.listing_market != "US"
                or evidence.primary_exchange != "NASDAQ" or evidence.currency != "USD"
                or evidence.broker_security_type != "STK" or evidence.stock_type != "ETF"
                or evidence.vehicle_type_hint not in (None, "ETF")):
            return None, True
        return product, False
    if (evidence.broker, evidence.currency) != ("tiger", "USD"):
        return None, False
    listing = _USD_LISTINGS.get(evidence.listing_symbol)
    if listing is None:
        return None, False

    security_type = str(evidence.broker_security_type or "").strip().upper()
    vehicle_hint = str(evidence.vehicle_type_hint or "").strip().upper()
    if listing.vehicle_type == "ADR":
        stock_type = str(evidence.stock_type or "").strip().upper()
        compatible = {"", "COMMON", "COMMON_STOCK", "ADR"}
        if security_type != "STK" or vehicle_hint not in compatible or stock_type not in compatible:
            return None, False

        market = str(evidence.listing_market or "").strip().upper()
        if market and market != "US":
            return None, True
        if not market and not (evidence.con_id or evidence.isin):
            return None, False

    if evidence.con_id or evidence.isin and evidence.isin.strip().upper() != listing.isin:
        return None, True
    if listing.vehicle_type == "ETF" and (
        security_type not in {"STK", "ETF"} or vehicle_hint not in {"", "COMMON", "COMMON_STOCK", "ETF"}
    ):
        return None, False
    return listing, False


def find_verified_classification(
    *,
    con_id: int | str | None = None,
    isin: str | None = None,
) -> tuple[VerifiedAssetClassification | None, bool]:
    """Return ``(record, identity_conflict)`` for stable identifiers.

    When both identifiers are supplied they must resolve to the same record.
    Conflicting evidence fails closed instead of silently choosing one source.
    """
    try:
        normalized_con_id = int(con_id) if con_id not in (None, "") else None
    except (TypeError, ValueError):
        normalized_con_id = None
    normalized_isin = str(isin or "").strip().upper() or None

    by_con_id = BY_CON_ID.get(normalized_con_id) if normalized_con_id else None
    by_isin = BY_ISIN.get(normalized_isin) if normalized_isin else None
    if by_con_id and by_isin and by_con_id != by_isin:
        return None, True
    matched = by_con_id or by_isin
    if matched is None:
        return None, False
    if normalized_con_id and matched.con_id and normalized_con_id != matched.con_id:
        return None, True
    if normalized_isin and matched.isin and normalized_isin != matched.isin.upper():
        return None, True
    return matched, False
