from datetime import date
from hashlib import sha256
from types import SimpleNamespace
import base64
import json

import pytest

from backend.services.portfolio_history import spot_wallet_archive as archive
from backend.services.portfolio_history.period_estimates import owner_digest


def test_verified_external_evidence_and_terminal_empty(tmp_path):
    start, end = date(2026, 12, 1), date(2026, 12, 22)
    account = 'fixture'
    book = SimpleNamespace(source='BINANCE_SPOT', portfolio_id=1, account_ref='account-fixture',
                           owner_digest=owner_digest(1, 'BINANCE_SPOT', account, 'account-fixture'))
    receipts = []
    for label, path, transfer in archive._routes():
        page = {'total': 0} if transfer else []
        if label == 'deposit':
            page = [dict(id='123', coin='USDT', amount='360', status=1, walletType=0, transferType=0,
                         insertTime=1797500570000, completeTime=1797500589000)]
        raw = json.dumps(page).encode()
        receipts.append(dict(label=label, path=path, status=200, sha256=sha256(raw).hexdigest(),
                             body_b64=base64.b64encode(raw).decode(), observed_at='2026-12-22T00:00:00+00:00'))
    bundle = dict(start=start.isoformat(), end=end.isoformat(), owner_uid_sha256=sha256(account.encode()).hexdigest(), receipts=receipts)
    assert archive.import_observed_wallet(tmp_path, book, account, bundle)
    assert not archive.import_observed_wallet(tmp_path, book, account, bundle)
    assert archive.read_wallet_window(tmp_path, book, date(2026, 11, 30), end) is None
    window = archive.read_wallet_window(tmp_path, book, date(2026, 12, 13), date(2026, 12, 20))
    funding = archive.spot_account_funding(window, date(2026, 12, 13), date(2026, 12, 20))
    assert len(funding['facts']) == 1 and funding['facts'][0]['native_amount'] == '360'
    assert funding['portfolio_transfer_scope'] == 'UNKNOWN'
    assert window['rows']['MAIN_FUNDING'] == []
    with pytest.raises(ValueError, match='OWNER'):
        archive.import_observed_wallet(tmp_path, book, 'wrong', bundle)
    receipts[0]['sha256'] = '0'*64
    with pytest.raises(ValueError, match='RECEIPT_MISMATCH'):
        archive.import_observed_wallet(tmp_path, book, account, bundle)


def test_partial_pages_and_nonempty_unqualified_routes_fail():
    with pytest.raises(ValueError, match='PAGE_INVALID'):
        archive._rows([{'total': 1}], True)
    with pytest.raises(ValueError, match='TERMINAL'):
        archive._rows([[{}]*1000], False)
    window = dict(start='2026-12-01', end='2026-12-22', rows={'deposit': [], 'withdraw': [{}]})
    assert archive.spot_account_funding(window, date(2026,12,1), date(2026,12,22)) is None
