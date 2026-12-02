"""ETF identity admissions supplied by the existing protected Policy Owner.

Admission proves US equity ETF identity and configuration capability only.
Holdings, composition and order eligibility continue to have separate owners.
"""
from datetime import date
import re
from typing import Literal

from pydantic import Field, model_validator

from backend.services.investment_policy.contracts import Contract

from .etf_holdings import ETF_IDENTITIES
from .issuers import IDENTITIES

US_EQUITY_ETF_SOURCES = {
    "SPY": "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-sp-500-etf-trust-spy",
    "QQQ": "https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html",
    "SPMO": "https://www.invesco.com/us/en/financial-products/etfs/invesco-sp-500-momentum-etf.html",
}


class ETFListing(Contract):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,14}:US$")
    product_name: str = Field(pattern=r"^[^\r\n|<>]{1,160}$")
    issuer_name: str = Field(pattern=r"^[^\r\n|<>]{1,160}$")
    listing_market: Literal["NYSE_ARCA", "NASDAQ", "CBOE_BZX", "NYSE"]
    currency: Literal["USD"]
    vehicle: Literal["ETF"]
    asset_capability: Literal["US_EQUITY_ETF"]
    cusip: str = Field(pattern=r"^[A-Z0-9]{8}[0-9]$")
    isin: str = Field(pattern=r"^US[A-Z0-9]{9}[0-9]$")
    evidence_url: str = Field(pattern=r"^https://[A-Za-z0-9.-]+/[^\s]+$")
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    identity_filing_url: str = Field(pattern=r"^https://www\.sec\.gov/Archives/edgar/data/[0-9]+/[0-9]{18}/[A-Za-z0-9_./-]+$")
    valid_from: date
    valid_until: date

    @model_validator(mode="after")
    def identity_consistency(self):
        digits = "".join(str(int(c, 36)) for c in self.isin)
        checksum = sum(sum(map(int, str(int(c) * (1 + i % 2)))) for i, c in enumerate(reversed(digits)))
        if (self.isin[2:-1] != self.cusip or checksum % 10 or self.valid_until < self.valid_from
                or not self.product_name.strip() or not self.issuer_name.strip()):
            raise ValueError("ETF_LISTING_IDENTITY_CONFLICT")
        return self


def owner_etf_listings(values, as_of, *, verify_owner=False):
    result = {}
    seen = set()
    for raw in values:
        item = ETFListing.model_validate(raw)
        live_conflict = verify_owner and (
            (item.symbol, "USD") in IDENTITIES
            or ETF_IDENTITIES.get(item.symbol, item.isin) != item.isin
            or any(symbol != item.symbol and isin == item.isin for symbol, isin in ETF_IDENTITIES.items()))
        if (item.symbol in result or item.isin in seen
                or not item.valid_from <= as_of <= item.valid_until or live_conflict):
            raise ValueError("ETF_LISTING_OWNER_CONFLICT_OR_NOT_EFFECTIVE")
        result[item.symbol] = item
        seen.add(item.isin)
    return result


def etf_owner_inputs(values, as_of):
    admitted = owner_etf_listings(values, as_of, verify_owner=True)
    return [row.model_dump(mode="json") for _, row in sorted(admitted.items())]


def qualify_etf_targets(weights, listings):
    if (len(weights) > 128 or not weights or sum(weights.values()) != 1
            or any(value <= 0 for value in weights.values())):
        raise ValueError("ETF_TARGET_BUDGET_NOT_CLOSED")
    if any(not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", key)
           or (key not in US_EQUITY_ETF_SOURCES and f"{key}:US" not in listings) for key in weights):
        raise ValueError("UNQUALIFIED_US_EQUITY_ETF")
