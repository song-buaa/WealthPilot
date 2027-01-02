"""Private S8 wallet-role qualification. Only signed GETs, no broker registration."""
import base64
import json
import re
from urllib.parse import urlencode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from backend.services.broker_sync.binance.client import (
    BinanceReadonlyClient, Configuration, connect_spot_transport, verify_spot_identity,
)

FILE = "binance-s8-cash-credentials.json"
REQUIRED = {"enableReading", "permitsUniversalTransfer"}
DENIED = {"enableWithdrawals", "enableInternalTransfer", "enableSpotAndMarginTrading",
          "enableFutures", "enableMargin", "enableVanillaOptions"}


def _check_rights(rights, *, asymmetric=False):
    if (not isinstance(rights, dict) or type(rights.get("ipRestrict")) is not bool
            or (not asymmetric and not rights["ipRestrict"])
            or any(rights.get(k) is not True for k in REQUIRED)):
        raise ValueError("S2_CASH_READING_IP_OR_UNIVERSAL_MISSING")
    if any(rights.get(k) is not False for k in DENIED):
        raise ValueError("S2_CASH_SCOPE_UNSAFE")
    # No inference from the label or from a successful GET. Refuse unknown grants too.
    for name, value in rights.items():
        if name in REQUIRED or name in ("ipRestrict", "createTime", "tradingAuthorityExpirationTime"):
            continue
        if name == "enableUniversalTransfer" and value is True:
            continue
        if value is not False or name == "enableUniversalTransfer":
            raise ValueError("S2_CASH_UNEXPECTED_RIGHT")


def _signed_get(config, signer, stamp, path, **params):
    if path not in {"/api/v3/account", "/sapi/v1/account/apiRestrictions"}:
        raise ValueError("S2_CASH_GET_ONLY")
    query = urlencode(sorted(dict(params, timestamp=stamp, recvWindow=5000).items()))
    signature = base64.b64encode(signer.sign(query.encode("ascii"))).decode("ascii")
    status, _, raw = connect_spot_transport(
        config, "GET", path, query + "&" + urlencode({"signature": signature}),
        {"X-MBX-APIKEY": config.api_key, "Accept": "application/json"}, timeout=5,
    )
    if status != 200:
        raise ValueError("S2_CASH_GET_REJECTED")
    return json.loads(raw)


def verify_role(key, secret, *, reader, quant, signer=None):
    if (not reader.https_connect_port or reader.https_connect_port != quant.https_connect_port
            or reader.account_id != quant.account_id or not reader.account_id
            or not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9]{16,256}", v)
                       for v in ((key,) if signer is not None else (key, secret)))
            or len({reader.api_key, quant.api_key, key}) != 3
            or not reader.api_secret or not quant.api_secret
            or len({reader.api_secret, quant.api_secret, secret}) != 3):
        raise ValueError("S2_CASH_ROLE_NOT_ISOLATED")
    if signer is not None:
        if not isinstance(signer, Ed25519PrivateKey) or secret is not None:
            raise ValueError("S2_CASH_SOURCE_NOT_BOUND")
        public = Configuration(reader.account_id, "", "", reader.https_connect_port)
        candidate = Configuration(reader.account_id, key, "", reader.https_connect_port)
        stamp = BinanceReadonlyClient(public, attempts=1, timeout=5).server_time()
        account = _signed_get(candidate, signer, stamp, "/api/v3/account", omitZeroBalances="true")
        verify_spot_identity(account, reader.account_id)
        _check_rights(_signed_get(candidate, signer, stamp, "/sapi/v1/account/apiRestrictions"),
                      asymmetric=True)
        return
    candidate = Configuration(reader.account_id, key, secret, reader.https_connect_port)
    client = BinanceReadonlyClient(candidate, attempts=1, timeout=5)
    client.get("/api/v3/account", {"omitZeroBalances": "true"})
    if client.owner_verified is not True:
        raise ValueError("S2_CASH_OWNER_UNVERIFIED")
    _check_rights(client.get("/sapi/v1/account/apiRestrictions"))
