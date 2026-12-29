"""Read-only Details transport regression using the actual sync status opaque reference."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.asset_views import frozen_result
from backend.services.broker_sync.account_sync import status
from backend.services.broker_sync.binance.sync_service import BinanceSyncService
from pocs.chatgpt_skills.asset_view import capture
from pocs.chatgpt_skills.contracts import AccountSyncQuery, Details
from pocs.chatgpt_skills.reader import ReadError, read_details
from tests.test_binance_spot import CONFIG, cash_source, context, publish  # noqa: F401


def test_opaque_details_partial_live_and_frozen(context):
    source = cash_source()
    source.balances.append(dict(asset="MYSTERY", free="7", locked="0"))
    run = publish(context, source)
    second = cash_source()
    second.uid = "98765"
    second.config = replace(CONFIG, account_id=second.uid)
    second.balances.append(dict(asset="MYSTERY", free="9", locked="0"))
    with context.sessions() as db:
        BinanceSyncService(second.config, client=second.client()).sync_and_persist(db)
        executor = SimpleNamespace(portfolio_id=7, enabled=["binance"], account_resolver=lambda *_: source.uid)
        item, = status(db, executor, AccountSyncQuery(run_id=run))["items"]
    ref = item["account_ref"]
    op = "get_investment_details"
    payload = capture(context.db, 7, {}, synthetic=True)
    payload["snapshot_id"] = "synthetic-only"
    unfiltered = payload["views"][op]
    assert len(unfiltered["unvalued_assets"]) == 2
    assert any(a["account_ref"] == ref for a in unfiltered["accounts"])

    for read in (lambda opts: read_details(context.db, 7, op, opts, synthetic=True),
                 lambda opts: frozen_result(payload, op, opts)):
        for args in ({}, {"account_ref": ref}, {"account_ref": ref, "symbol": "MYSTERY"}):
            result = Details.model_validate(read(args))
            assert result.status == "partial" and result.valuation_complete is False
            assert result.valuation_scope == "STORED_KNOWN_AND_LAST_GOOD_SUBTOTAL"
            assert result.unvalued_assets == result.portfolio_summary["unvalued_assets"]
            if args:
                assert [a["account_ref"] for a in result.accounts] == [ref]
                assert [row["quantity"] for row in result.unvalued_assets] == ["7"]
                assert all(i["account_ref"] == ref for i in result.items)
            else:
                assert len(result.unvalued_assets) == 2
        missing = read({"account_ref": ref, "symbol": "NO_MATCH"})
        assert not missing["portfolio_summary"]["unvalued_assets"] and missing["valuation_complete"] is False
        for invalid in ("", "binance", source.uid, "account_" + "0"*20):
            with pytest.raises((ReadError, ValueError), match="ACCOUNT_NOT_FOUND"):
                read({"account_ref": invalid})
    assert len(unfiltered["unvalued_assets"]) == 2
    assert any(a.get("unvalued_assets") for a in payload["data_quality"]["accounts"])
    for operation, arguments in [("get_wealth_overview", {}), (op, {"account_ref": ref})]:
        scoped = frozen_result(payload, operation, arguments)
        for field in ("accounts", "investable_accounts"):
            assert all("unvalued_assets" not in a for a in scoped["data_quality"][field])
    with pytest.raises(ValidationError):
        Details.model_validate({**unfiltered, "unexpected": True})
