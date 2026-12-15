"""The alert can only be resolved by the two independent SEC observations."""
from datetime import datetime, timezone

import pytest

from research_v2 import official_disclosures as official, sec_disclosures as sec

AT = datetime(2026, 12, 14, tzinfo=timezone.utc)


def inputs():
    issuer = dict(symbol="NVDA:US", sec_ticker="NVDA", cik="0001045810",
                  issuer_id="SEC_CIK_0001045810", issuer_type="domestic")
    pairs = [("2026-07-27", "2026-10-25"), ("2026-07-27", "2026-10-25"),
             ("2026-04-27", "2026-07-26"), ("2026-01-26", "2026-04-26"),
             ("2025-10-27", "2026-01-25")]
    rows, filings = [], []
    for i, (start, end) in enumerate(pairs):
        form = "8-K" if i == 1 else "10-Q"
        day = ["2026-12-09", "2026-11-17", "2026-08-26", "2026-05-26", "2026-02-25"][i]
        clock = day + "T20:00:00Z"
        accession, digest = str(i), str(i)*64
        filings.append(dict(form=form, filed=day, report_date=end, accession=accession,
                            published_at=clock, accepted_at=clock, publication_clock_basis="EXACT_SUBMISSIONS_ACCEPTANCE"))
        eps = dict(source_field="dilutedEPSOrdinary", accounting_basis="diluted_eps_ordinary",
                   currency="USD", unit="currency_per_ordinary_share", unit_scale=1,
                   fiscal_period_start=start, fiscal_period_end=end, value=2, period_basis="quarterly")
        if i == 1:
            eps.update(document_type="EX-99.3", period_start_source_refs=["previous"], proof_available_at=clock)
        rows.append(dict(symbol=issuer["symbol"], fetched_at=clock, published_at=clock,
                         official_disclosure=dict(accession=accession, form=form, cik=issuer["cik"],
                                                  issuer_id=issuer["issuer_id"]),
                         record_id=f"official:sec:0001045810:{accession}:{digest}",
                         source_verification=dict(document_sha256=digest), financial_observations=[eps]))
    recent = dict(accessionNumber=[f["accession"] for f in filings], form=[f["form"] for f in filings],
                  filingDate=[f["filed"] for f in filings], items=["", "2.02", "", "", ""])
    alert = dict(fiscalDateEnding="2026-10-31", reportedDate="2026-11-17", reportedEPS="5.20")
    vendor = dict(payload=dict(symbol="NVDA", quarterlyEarnings=[alert]),
                  diagnostics=dict(status="available", fetched_at=AT.isoformat()))
    return issuer, rows, filings, recent, vendor


def run(monkeypatch, data, enabled=True):
    issuer, rows, filings, recent, vendor = data
    monkeypatch.setattr(sec, "_append_original", lambda *a, **kw: None)

    def collect(symbol, *, current):
        sec._collect_current_originals(rows, issuer, filings, {"filings": {"recent": recent}}, "test", current)
        return rows, None

    monkeypatch.setattr(sec, "collect", collect)
    return official.collect_current(issuer["symbol"], at=AT, frozen_fetch=lambda url: None,
                                    frozen_vendor={"EARNINGS": vendor}, nvda_calendar_v1=enabled)[2]


def test_opt_in_only(monkeypatch):
    data = inputs()
    old = run(monkeypatch, data, False)
    new = run(monkeypatch, data)
    assert old["pending_latest_release"] and "nvda_calendar_proof" not in old
    assert not new["pending_latest_release"]
    assert new["nvda_calendar_proof"]["fiscal_period_end"] == "2026-10-25"
    assert old["window"] == new["window"] and old["original_attempts"] == new["original_attempts"]


@pytest.mark.parametrize("case", ["wrong_issuer", "wrong_day", "different_start", "eps_conflict",
                                  "non_gaap", "late", "amendment", "later_release", "wrong_digest",
                                  "missing_10q", "missing_quarter", "not_month_end", "missing_proof"])
def test_refusal(monkeypatch, case):
    data = inputs()
    issuer, rows, filings, recent, vendor = data
    eps = rows[1]["financial_observations"][0]
    alert = vendor["payload"]["quarterlyEarnings"][0]
    if case == "wrong_issuer":
        rows[1]["official_disclosure"]["cik"] = "other"
    elif case == "wrong_day":
        alert["reportedDate"] = "2026-11-18"
    elif case == "different_start":
        eps["fiscal_period_start"] = "2026-07-28"
    elif case == "eps_conflict":
        eps["value"] = 3
    elif case == "non_gaap":
        eps["accounting_basis"] = "adjusted"
    elif case == "late":
        rows[1]["fetched_at"] = "2026-12-15T00:00:00Z"
    elif case in ("amendment", "later_release"):
        for key, item in zip(("form", "filingDate", "accessionNumber", "items"),
                             ("10-Q/A" if case == "amendment" else "8-K", "2026-12-10", "9", "2.02")):
            recent[key].append(item)
    elif case == "wrong_digest":
        rows[1]["source_verification"]["document_sha256"] = "f"*64
    elif case == "missing_10q":
        rows.pop(0)
    elif case == "missing_quarter":
        rows.pop()
    elif case == "not_month_end":
        alert["fiscalDateEnding"] = "2026-10-30"
    else:
        eps.pop("period_start_source_refs")
    receipt = run(monkeypatch, data)
    assert receipt["pending_latest_release"] and "nvda_calendar_proof" not in receipt
