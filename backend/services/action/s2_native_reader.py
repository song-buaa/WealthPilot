"""4.1 private read-only projection for S2 manual prefunding.

Bind only a trusted in-process reader of an already captured, verified GET batch.
No transport, credentials, scheduler, settlement or runtime activation here.
"""
from copy import deepcopy
from decimal import Decimal

from backend.services.broker_sync.binance.client import EARN_PREFIX, verify_spot_identity
from backend.services.broker_sync.binance.flexible_evidence import _check_body
from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_SOURCE, ORDER_OPERATIONS, POOL
from .s2_owner_inputs import _bind, _digest, _require_authority
from .spot_sizing import fingerprint, number


# No individual-symbol filters on account/order legs. The bound source attests
# the account-wide scope and one complete USDT flexible page in its manifest.
_ROUTES = {
    "spot": "/api/v3/account", "orders": "/api/v3/openOrders",
    "earn": EARN_PREFIX + "position", "um": "/fapi/v3/account",
    "um_orders": "/fapi/v1/openOrders", "algo": "/fapi/v1/openAlgoOrders",
    "rights": "/sapi/v1/account/apiRestrictions", "mode": "/fapi/v1/accountConfig",
    "venue": "/fapi/v1/exchangeInfo", "config": "/fapi/v1/symbolConfig",
}


def _require(ok):
    if not ok:
        raise ValueError("S2_NATIVE_UNVERIFIED")


def _usdt(rows):
    _require(isinstance(rows, list))
    row, = [r for r in rows if r["asset"] == "USDT"]
    return row


def quant_transfer_bit(rights, owner, authority, at, *, legacy=False):
    """A same-account Quant capability is a venue fact, never a wallet mandate."""
    primary = rights.get("permitsUniversalTransfer")
    alias = rights.get("enableUniversalTransfer", primary)
    if legacy and "permitsUniversalTransfer" not in rights and alias is False:
        return False
    _require(type(primary) is bool and alias is primary)
    if not primary:
        return False
    from .s2_runtime import read_authority
    from .s2_wallet_roll import _scope

    # R07.3 only: the exact active host authority, same UID, unchanged trading scope.
    # No IP condition and no account-wide promotion for another module.
    _scope(owner, at, authority)
    _require(read_authority(*owner, at) == authority)
    _require(all(rights[k] is True for k in (
        "enableReading", "enableSpotAndMarginTrading", "enableFutures")))
    _require(rights["enableWithdrawals"] is False and rights["enableInternalTransfer"] is False)
    _require(type(rights["ipRestrict"]) is bool)
    for field, value in rights.items():
        if field not in {"enableReading", "enableSpotAndMarginTrading", "enableFutures",
                         "permitsUniversalTransfer", "enableUniversalTransfer", "ipRestrict",
                         "createTime", "tradingAuthorityExpirationTime"}:
            _require(value is False)
    return True


def _wallets(data):
    spot = _usdt(data["spot"]["balances"])
    _require(not number(spot["locked"]) and data["spot"]["canTrade"] is True)
    page = data["earn"]
    rows = page["rows"]
    _require(isinstance(rows, list) and type(page["total"]) is int and page["total"] == len(rows) <= 1)
    earn = "0"
    if rows:
        row = _usdt(rows)
        _require(row["canRedeem"] is True and not number(row["collateralAmount"]))
        earn = row["totalAmount"]
    um = _usdt(data["um"]["assets"])
    balance, available = number(um["walletBalance"]), number(um["availableBalance"])
    _require(available <= balance and not number(um["initialMargin"])
             and not number(data["um"]["totalInitialMargin"]))
    return {"spot": str(number(spot["free"])), "earn": str(number(earn)), "um": str(balance)}, str(available)


def _project(owner, authority, batch, now):
    proof = batch["coverage"]
    _bind(proof, "4.1", owner, now, authority["policy_ref"], authority["authorization_ref"])
    cut = proof["observed_at"]
    _require(type(now) is int and cut >= authority["approved_at"] and proof["credential_source"] == "BINANCE_QUANT"
             and type(proof["owner"][0]) is int and type(proof["settled_at"]) is int)
    # Coverage comes from the independent private source, never from absence
    # of rows in a page. In particular, a pending M6 journal is not settled.
    for field in ("credential_source_verified", "connect_reachable", "region_product_eligible",
                  "orders_complete", "position_complete", "history_complete", "settled_complete"):
        _require(proof[field] is True)
    _require(proof["inflight"] is False and _digest(proof["history_digest"])
             and _digest(proof["batch_id"]) and proof["settled_at"] == cut)
    receipts = batch["receipts"]
    _require(set(receipts) == set(_ROUTES) and proof["receipts_digest"] == fingerprint(receipts))
    data = {}
    for name, route in _ROUTES.items():
        row = receipts[name]
        _require(row["owner"] == owner and type(row["owner"][0]) is int and row["batch_id"] == proof["batch_id"]
                 and row["method"] == "GET" and row["unfiltered"] is True
                 and type(row["start"]) is int and type(row["end"]) is int
                 and cut <= row["start"] <= row["end"] <= now)
        data[name] = _check_body(row, route)
    verify_spot_identity(data["spot"], owner[1])
    rights, mode = data["rights"], data["mode"]
    universal = quant_transfer_bit(rights, owner, authority, now, legacy=True)
    _require(rights["enableReading"] is True and rights["enableWithdrawals"] is False
             and rights["enableFutures"] is True
             and rights["enableInternalTransfer"] is False and mode["canTrade"] is True
             and mode["dualSidePosition"] is True and mode["multiAssetsMargin"] is False)
    # Flat-book entry only. Never guess attribution of an order or another
    # strategy's position. Existing position servicing uses its own reader.
    _require(all(data[key] == [] for key in ("orders", "um_orders", "algo")))
    positions = data["um"]["positions"]
    _require(isinstance(positions, list))
    for pos in positions:
        _require(isinstance(pos["positionAmt"], str))
        qty = Decimal(pos["positionAmt"])
        _require(qty.is_zero() and not number(pos["isolatedWallet"]))
    wallets, free = _wallets(data)
    symbols, configs = data["venue"]["symbols"], data["config"]
    _require(isinstance(symbols, list) and isinstance(configs, list))
    pool = {asset + "USDT" for asset in POOL}
    symbols = [s for s in symbols if s["symbol"] in pool]
    configs = [c for c in configs if c["symbol"] in pool]
    _require(symbols and len(symbols) == len(configs) == len({s["symbol"] for s in symbols})
             and {s["symbol"] for s in symbols} == {c["symbol"] for c in configs})
    result = dict(schema=proof["schema"], issuer="4.1", owner=owner, method=proof["method"],
                policy_ref=proof["policy_ref"], authority_ref=proof["authority_ref"],
                observed_at=cut, venue_observed_at=cut, complete=True, denomination="USDT",
                receipts_digest=proof["receipts_digest"], history_digest=proof["history_digest"],
                wallet_settled=wallets, um_available=free,
                identity_verified=True, credential_source="BINANCE_QUANT", credential_source_verified=True,
                connect_reachable=True, region_product_eligible=True, withdrawals_enabled=False,
                futures_allowed=True, transfer_allowed=universal, hedge=True, multi_asset=False,
                orders_complete=True, position_complete=True, history_complete=True, inflight=False,
                occupied_s2={}, non_s2_um_excluded=True, non_s2_um_positions=[],
                symbols=symbols, configurations=configs)
    if universal:
        from .s2_owner_inputs import quant_receipt_ref
        result["quant_scope_ref"] = quant_receipt_ref(result)
    return result


def bind_native_reader(owner, *, clock, read_once):
    """Return native_read(owner, authority) for s2_host.assemble_runtime.

    read_once() is a private, owner-bound local snapshot accessor, never a
    request from the strategy. Its coverage binds the receipt digest, batch
    start (observed_at), actual history and venue eligibility to the approval.
    Old diagnostic bundles lack these proofs and cannot be upgraded here.
    """
    if (type(owner) is not list or len(owner) != 2 or type(owner[0]) is not int or owner[0] <= 0
            or not isinstance(owner[1], str) or not owner[1] or not callable(clock) or not callable(read_once)):
        raise ValueError("S2_NATIVE_BINDING_INVALID")
    bound = owner.copy()

    def native_read(owner, authority):
        try:
            _require(owner == bound and type(owner[0]) is int)
            approval = deepcopy(authority)
            start = clock()
            _require(type(start) is int and type(approval["portfolio_id"]) is int)
            _require_authority(bound, approval, start)
            _require(approval["funding_mode"] == MANUAL_PREFUND and approval["source"] == MANUAL_PREFUND_SOURCE
                     and approval["operations"] == list(ORDER_OPERATIONS))
            batch = deepcopy(read_once())
            at = clock()
            _require(at >= start)
            result = _project(bound.copy(), approval, batch, at)
            done = clock()
            _require(type(done) is int and done >= at and owner == bound and authority == approval)
            _require_authority(bound, approval, done)
            _bind(result, "4.1", bound, done, approval["policy_ref"], approval["authorization_ref"])
            return result
        except (LookupError, TypeError, ArithmeticError, AttributeError, OSError, ValueError):
            raise ValueError("S2_NATIVE_UNVERIFIED") from None

    return native_read
