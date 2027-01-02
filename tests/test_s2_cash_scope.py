"""Isolated role probes. No authentic credentials or Binance requests."""
import json
import time

import pytest

from backend.services.action import s2_cash_scope as scope
from backend.services.broker_sync.binance.client import Configuration
from scripts import s2_cash_check as local

READ = Configuration("123", "R"*36, "r"*36, 4800)
QUANT = Configuration("123", "Q"*36, "q"*36, 4800)
GOOD = dict.fromkeys(scope.DENIED, False) | dict.fromkeys(scope.REQUIRED, True) | {"ipRestrict":True}


@pytest.fixture
def trace(monkeypatch):
    requests = []
    replies = {"/api/v3/account": {"uid":123, "accountType":"SPOT", "balances":[]},
               "/sapi/v1/account/apiRestrictions": GOOD.copy()}

    def send(self, path, query, headers):
        assert self.config.https_connect_port == 4800
        requests.append(path)
        if path == "/api/v3/time":
            return 200, {}, json.dumps(dict(serverTime=int(time.time()*1000))).encode()
        assert headers["X-MBX-APIKEY"] == "K"*44 and "signature=" in query
        return 200, {}, json.dumps(replies[path]).encode()

    monkeypatch.setattr(scope.BinanceReadonlyClient, "_send", send)
    return requests, replies


def check(key="K"*44, secret="s"*44, quant=QUANT):
    return scope.verify_role(key, secret, reader=READ, quant=quant)


def test_readback_uses_existing_signed_reader_and_returns_no_capability(trace):
    requests, replies = trace
    assert check() is None
    assert requests == ["/api/v3/time", "/api/v3/account", "/sapi/v1/account/apiRestrictions"]
    replies["/api/v3/account"]["uid"] = 124
    with pytest.raises(ValueError, match="UID_MISMATCH"):
        check()
    assert requests[-1] == "/api/v3/account"


@pytest.mark.parametrize("edit", [
    {"key": READ.api_key}, {"key": QUANT.api_key}, {"secret": QUANT.api_secret},
    {"secret": READ.api_secret}, {"key": ""}, {"secret": " "},
    {"quant": Configuration("123", "Q"*36, "q"*36, 4801)},
    {"quant": Configuration("234", "Q"*36, "q"*36, 4800)},
])
def test_never_promote_an_existing_role(trace, edit):
    with pytest.raises(ValueError, match="ISOLATED"):
        check(**edit)
    assert not trace[0]


@pytest.mark.parametrize("field", sorted(scope.DENIED | scope.REQUIRED | {"ipRestrict"}))
def test_no_unknown_missing_or_ambiguous_scope(field):
    for wrong in (None, 0, 1, not GOOD[field]):
        with pytest.raises(ValueError):
            scope._check_rights(GOOD | {field:wrong})
    with pytest.raises(ValueError):
        scope._check_rights({k:v for k,v in GOOD.items() if k != field})


@pytest.mark.parametrize("edit", [
    {"enableFixApiTrade":True}, {"enablePortfolioMarginTrading":True},
    {"futureUnknownPermission":True}, {"enableUniversalTransfer":False},
    {"permitsUniversalTransfer":False, "enableInternalTransfer":True},
])
def test_default_deny_additional_power(edit):
    with pytest.raises(ValueError):
        scope._check_rights(GOOD | edit)


def test_private_tty_rejects_overwrite_and_failed_validation(tmp_path, trace, monkeypatch):
    import os
    from backend.services.action.brokers import binance_spot_execution as spot
    from backend.services.broker_sync.binance import client
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(client, "configuration", lambda: READ)
    monkeypatch.setattr(spot, "quant_configuration", lambda: QUANT)
    folder = tmp_path / "config"
    folder.mkdir(mode=0o700)
    cfg = tmp_path / "env.json"
    cfg.write_text(json.dumps(dict(WEALTHPILOT_SQLITE_CONTRACT=str(folder/"db.json"),
                                   BINANCE_UID="123", BINANCE_HTTPS_CONNECT_PORT="4800",
                                   BINANCE_API_KEY="R"*36, BINANCE_API_SECRET="r"*36)))
    cfg.chmod(0o600)
    target = folder / scope.FILE
    prompts = iter(["K"*44, "s"*44]*2)
    monkeypatch.setattr(local.getpass, "getpass", lambda *_: next(prompts))
    trace[1]["/sapi/v1/account/apiRestrictions"]["enableWithdrawals"] = True
    with pytest.raises(ValueError):
        local.install(folder, cfg)
    assert not list(folder.iterdir())
    trace[1]["/sapi/v1/account/apiRestrictions"] = GOOD
    local.install(folder, cfg)
    assert list(folder.iterdir()) == [target]
    assert target.stat().st_mode & 0o777 == 0o600
    assert len(json.loads(target.read_bytes())) == 2
    with pytest.raises(FileExistsError):
        local.install(folder, cfg)
    target.unlink()
    target.symlink_to(folder/"missing")
    with pytest.raises(FileExistsError):
        local.install(folder, cfg)
    folder.chmod(0o755)
    with pytest.raises(ValueError):
        local.install(folder, cfg)


def test_asymmetric_existing_route_only_get_and_signed_owner(trace, monkeypatch):
    import base64
    from urllib.parse import parse_qs
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    signer = Ed25519PrivateKey.generate()
    requests, replies = trace
    replies["/sapi/v1/account/apiRestrictions"]["ipRestrict"] = False
    with pytest.raises(ValueError):
        check()

    def get(config, method, path, query, headers, timeout):
        assert method == "GET" and config.https_connect_port == 4800
        assert headers["X-MBX-APIKEY"] == "K"*44
        data, _ = query.split("&signature=")
        signer.public_key().verify(base64.b64decode(parse_qs(query)["signature"][0]), data.encode())
        requests.append(path)
        return 200, {}, json.dumps(replies[path]).encode()

    monkeypatch.setattr(scope, "connect_spot_transport", get)
    scope.verify_role("K"*44, None, reader=READ, quant=QUANT, signer=signer)
    assert requests[-2:] == ["/api/v3/account", "/sapi/v1/account/apiRestrictions"]
    with pytest.raises(ValueError):
        scope._signed_get(READ, signer, 1, "/sapi/v1/asset/transfer")
    replies["/sapi/v1/account/apiRestrictions"]["enableFutures"] = True
    with pytest.raises(ValueError):
        scope.verify_role("K"*44, None, reader=READ, quant=QUANT, signer=signer)


def test_pair_kept_local_on_retry_and_no_symlink(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    a = local._public(root).public_key().public_bytes_raw()
    assert a == local._public(root).public_key().public_bytes_raw()
    pending = root/"s8-cash.pending"
    assert pending.stat().st_mode & 0o777 == 0o600
    pending.rename(root/"old")
    pending.symlink_to(root/"old")
    with pytest.raises(ValueError):
        local._public(root)


def test_operator_pair_end_to_end_no_terminal_secret(tmp_path, trace, monkeypatch, capsys):
    import os
    from backend.services.action.brokers import binance_spot_execution as spot
    from backend.services.broker_sync.binance import client
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(client, "configuration", lambda: READ)
    monkeypatch.setattr(spot, "quant_configuration", lambda: QUANT)
    folder = tmp_path / "config"
    folder.mkdir(mode=0o700)
    config = tmp_path / "env.json"
    config.write_text(json.dumps(dict(WEALTHPILOT_SQLITE_CONTRACT=str(folder/"test.json"),
                                     BINANCE_UID="123", BINANCE_HTTPS_CONNECT_PORT="4800",
                                     BINANCE_API_KEY="R"*36, BINANCE_API_SECRET="r"*36)))
    config.chmod(0o600)
    monkeypatch.setattr(local.getpass,"getpass",lambda *_: "K"*44)
    def get(config, method, path, query, headers, timeout):
        assert method == "GET"
        return 200, {}, json.dumps(trace[1][path]).encode()
    monkeypatch.setattr(scope,"connect_spot_transport",get)
    local.install(folder, config, existing=False)
    out = capsys.readouterr()
    assert "BEGIN PUBLIC KEY" in out.out and "PRIVATE" not in out.out and "K"*44 not in out.out
    assert not out.err
    assert [path.name for path in folder.iterdir()] == [scope.FILE]
    assert (folder/scope.FILE).stat().st_mode & 0o777 == 0o600
    assert "BEGIN PRIVATE KEY" in json.loads((folder/scope.FILE).read_bytes())["private_key"]
