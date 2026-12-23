import base64
from contextlib import closing
from datetime import date
import sqlite3
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session
from backend.services.portfolio_history import hsbc_evidence as hs, daily_state
from backend.services.portfolio_history.period_inputs import read_period_inputs
from tests.test_daily_asset_state import database, _view  # noqa: F401
from pocs.poc02_wealth_mcp.reader import readonly_snapshot

MASK = "123-456XXX-XXX"
BINDING = dict(account_mask=MASK, recipient="fixture@example.org")
IDS = ["a"*16, "b"*16]


def sample(index):
    title = (hs.CREDIT, hs.DEBIT)[index]
    body = ("We've credited your account 交易編號： FPS123456 付款日期： 2026-12-16 "
            "付款人： Example Payer bank/payment service provider: XYZ 付款金額： HKD13.71 "
            f"存款戶口號碼： {MASK}(SAV)" if not index else
            "We've debited your account successfully been transferred Payment date: 2026-12-16 "
            f"Payee name: Example Payment amount: HKD13.00 Debit account no.: {MASK} "
            f"付款日期： 2026-12-16 付款金額： HKD13.00 付款戶口號碼： {MASK} end")
    return (f"From: {hs.SENDER}\r\nTo: fixture@example.org\r\n"
            "Authentication-Results: mx.google.com; dkim=pass header.i=@hsbc.com.hk; "
            "dmarc=pass header.from=hsbc.com.hk\r\n"
            f"Subject: {title} Ref: [DCG0000000{index}]\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n\r\n<html>{body}</html>").encode()


def gmail():
    def get(path, **args):
        if not path:
            return {"messages": [{"id": mid} for mid in IDS]}
        raw = sample(IDS.index(path[1:]))
        return dict(id=path[1:], internalDate="1797500000000", raw=base64.urlsafe_b64encode(raw).decode())
    return Mock(get=Mock(side_effect=get))


@pytest.mark.parametrize("old,new", [("dkim=pass", "dkim=fail"), (MASK, "888-999XXX-XXX"),
                                     ("fixture@", "wrong@"), ("HKD13.00 Debit", "HKD12.00 Debit")])
def test_identity_and_bilingual_conflicts(old, new):
    with pytest.raises(ValueError):
        hs.parse_notice(sample(1).replace(old.encode(), new.encode()), IDS[1], 1797500000000, **BINDING)


def setup_bank(database):
    path, contract, _ = database
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO wealth_items (id,portfolio_id,kind,name,item_type,category,source_type,
                   sync_mode,current_value,currency,fx_rate_to_cny,included_in_net_worth,
                   already_investment_accounted,value_as_of,last_verified_at,updated_at,created_at)
                   VALUES (7,7,'ASSET','fixture','bank_cash','bank','MANUAL','MANUAL',500,'HKD',
                   1,1,0,'2026-12-14','2026-12-14','2026-12-14','2026-12-14')""")
    for day in (date(2026,12,16), date(2026,12,17)):
        daily_state.publish(path, contract, 7, daily_state.project(day, _view(day)), reason="DAILY_CAPTURE")


def test_repeat_and_projection(database, tmp_path):
    setup_bank(database)
    path, contract, _ = database
    cfg = dict(**BINDING, enabled=True, portfolio_id=7, message_ids=IDS, discover_after_ms=1700000000000)
    client = gmail()
    for _ in range(2):
        result = hs.scheduled_hsbc(client, tmp_path, path, contract, cfg)
        assert result == dict(state="OK", verified=2, rejected=0)
    with readonly_snapshot(path, contract) as conn, Session(bind=conn) as db:
        assert conn.exec_driver_sql("select current_value from wealth_items where id=7").scalar() == 500
        assert conn.exec_driver_sql("select count(*) from portfolio_history_events").scalar() == 2
        inputs = read_period_inputs(db,7,date(2026,12,16),date(2026,12,17))
        events = inputs["events"]
        assert sorted(e["native_amount"] for e in events) == ["-13","13.71"]
        assert all(e["date_precision"] == "DATE" and not e.get("event_at") and e["observed_at"]
                   and e["transfer_scope"] == "UNKNOWN" and e["kind"] == "CASH_TRANSFER"
                   and e["account_ref"] == "wealth:7" for e in events)
    assert client.get.call_count == 4


def test_approved_only_and_archive_tamper(database, tmp_path):
    setup_bank(database)
    path, contract, _ = database
    cfg = dict(**BINDING, enabled=True, portfolio_id=7, message_ids=IDS, discover_after_ms=1700000000000)
    client = gmail()
    assert hs.scheduled_hsbc(client, tmp_path, path, contract, cfg, approved_only=True)["verified"] == 2
    assert [call.args[0] for call in client.get.call_args_list] == ["/" + x for x in IDS]
    folder = tmp_path / "hsbc-evidence"
    next(folder.glob("*.sha256")).write_text("a"*64)
    assert hs.scheduled_hsbc(client, tmp_path, path, contract, cfg, approved_only=True)["rejected"] == 1
    assert client.get.call_count == 2
    with closing(sqlite3.connect(path)) as conn:
        conn.set_authorizer(hs._insert_only)
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE wealth_items SET current_value=0")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM portfolio_history_events")


@pytest.mark.parametrize('index,separator,reference', [(0, ' ', 'DCL00000000'), (1, '', 'DCL00000001'), (0, ' ', 'DCM00000002'), (1, '', 'DCN00000003')])
def test_actual_dcl_notice_subject_variants_preserve_identity(index, separator, reference):
    original=sample(index)
    raw=original.replace(f'Ref: [DCG0000000{index}]'.encode(),f'Ref:{separator}[{reference}]'.encode())
    parsed=hs.parse_notice(raw, IDS[index], 1797500000000, **BINDING)
    assert parsed['notice_reference']==reference
    assert parsed['event']['direction']==('IN' if index==0 else 'OUT')
    assert parsed['event']['transfer_scope']=='UNKNOWN'
    old=hs.parse_notice(original,IDS[index],1797500000000,**BINDING)
    if index:
        assert parsed['event']['transfer_ref'] != old['event']['transfer_ref']
    else:
        # Credit identity still uses the authoritative body FPS reference.
        assert parsed['event']['transfer_ref'] == old['event']['transfer_ref']
    for invalid in ('DXA00000001','DCL0000001','DCL000000001','dcl00000001'):
        with pytest.raises(ValueError):
            hs.parse_notice(raw.replace(reference.encode(),invalid.encode()),IDS[index],1797500000000,**BINDING)
    with pytest.raises(ValueError):
        hs.parse_notice(raw.replace(MASK.encode(),b'888-999XXX-XXX'),IDS[index],1797500000000,**BINDING)
