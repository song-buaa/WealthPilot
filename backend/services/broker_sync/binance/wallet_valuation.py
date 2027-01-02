"""Same-sync native inventory for the existing Binance account. No transaction adapter."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from . import valid_asset_code
from .client import WALLET_DETAILS, UM_ACCOUNT, receipt_candidate, verify_spot_identity
from .earn import _page


def _require(ok, code="BINANCE_WALLET_CONFLICT"):
    if not ok:
        raise ValueError(code)


def _value(raw, *, signed=False):
    _require(isinstance(raw, str) and 0 < len(raw) <= 38)
    try:
        qty = Decimal(raw)
    except ArithmeticError:
        raise ValueError("BINANCE_WALLET_AMOUNT_INVALID") from None
    _require(qty.is_finite() and abs(qty) < Decimal("1e12") and qty.as_tuple().exponent >= -18
             and (signed or qty >= 0))
    return qty


def _assets(rows, fields):
    _require(isinstance(rows, list))
    totals = {}
    for row in rows:
        code = row["asset"]
        _require(isinstance(code, str) and code and code not in totals)
        totals[code] = sum(_value(row[k]) for k in fields)
    return {a:q for a,q in totals.items() if q}


def _wallets(payload):
    """Wallet BTC equivalents are discovery hints, never additive holdings."""
    _require(isinstance(payload, list) and payload)
    wallets, active = {}, []
    for entry in payload:
        name = entry["walletName"]
        _require(isinstance(name, str) and name and name not in wallets and type(entry["activate"]) is bool)
        if entry["activate"]:
            active.append(name)
        items = _assets(entry["assetBalances"], ("free", "locked", "freeze", "withdrawing"))
        _require(not any(_value(i["freeze"]) or _value(i["withdrawing"]) for i in entry["assetBalances"]),
                 "BINANCE_WALLET_IN_TRANSIT")
        _require(not (items or _value(entry["balance"])) or
                 (entry["activate"] and items and name in {"Spot", "Earn", "USDⓈ-M Futures"}),
                 "BINANCE_WALLET_OUTSIDE_VALUATION")
        wallets[name] = items
    _require({"Spot", "Earn", "USDⓈ-M Futures"} <= wallets.keys() and "Spot" in active,
             "BINANCE_WALLET_SCOPE_INCOMPLETE")
    return wallets, active


def _um_equity(doc, summary):
    """One margin equity. Never count free margin, initial margin or notional again."""
    _require(isinstance(doc["assets"], list) and isinstance(doc["positions"], list))
    rows = {r["asset"]:r for r in doc["assets"]}
    _require(len(rows) == len(doc["assets"]) and "USDT" in rows)
    for asset, row in rows.items():
        if asset != "USDT":
            _require(not _value(row["walletBalance"], signed=True)
                     and not _value(row["marginBalance"], signed=True)
                     and not _value(row["unrealizedProfit"], signed=True))
    row = rows["USDT"]
    equity = _value(row["marginBalance"])
    balance = _value(row["walletBalance"])
    pnl = _value(row["unrealizedProfit"], signed=True)
    open_position = any(_value(p["positionAmt"], signed=True) for p in doc["positions"])
    _require(equity == balance + pnl == _value(doc["totalMarginBalance"])
             and _value(doc["totalWalletBalance"]) == balance
             and _value(doc["totalUnrealizedProfit"], signed=True) == pnl
             and (open_position or not pnl)
             and set(summary) <= {"USDT"}, "BINANCE_UM_EQUITY_CONFLICT")
    # The directory may mark an open leg including PnL. It is a cross-check,
    # never another balance. Only an exact native witness may supply equity.
    amount = summary.get("USDT", Decimal(0))
    _require(amount == balance or (open_position and amount == equity),
             "BINANCE_UM_DIRECTORY_CONFLICT")
    return equity


def _flexible(asset, page, reference):
    _require(page["status"] == "OBSERVED" and page["total"] == len(page["rows"]) == 1
             and page["identity_coverage"] == "UNIQUE_OBSERVED", "BINANCE_EARN_PRODUCT_UNBOUND")
    row, = page["rows"]
    _require(row["asset"] == asset and isinstance(row["productId"], str) and row["productId"].strip()
             and not _value(row["collateralAmount"]), "BINANCE_EARN_PRODUCT_UNBOUND")
    total = _value(row["totalAmount"])
    # The wallet directory is rounded. The product receipt is authoritative.
    # A single last displayed digit is disclosed, never used as cash or income.
    _require(total > 0 and reference > 0 and abs(total-reference) <= Decimal("0.00000001")
             and min(total.as_tuple().exponent, reference.as_tuple().exponent) >= -8,
             "BINANCE_WALLET_EARN_CONFLICT")
    return total


def inventory(client, balances, received, meta):
    """Bracket the native wallet legs using the same UID and stable Spot inventory."""
    def now():
        return datetime.now(timezone.utc)

    scope = client.get(WALLET_DETAILS, {"needBalanceDetail":"true"})
    wallets, active = _wallets(scope)
    stamp = now()
    native = {k:sum(v) for k,v in balances.items() if sum(v)}
    held = {a for a in native if receipt_candidate(a)}
    earn = wallets["Earn"]
    _require(len(earn) <= 9 and all(valid_asset_code(a) and not receipt_candidate(a) for a in earn)
             and {"LD"+a for a in earn} == held, "BINANCE_EARN_SCOPE_CONFLICT")
    _require(wallets["Spot"] == {k:v for k,v in native.items() if k not in held},
             "BINANCE_SPOT_WALLET_CONFLICT")
    um = Decimal(0)
    if "USDⓈ-M Futures" in active:
        future = client.get(UM_ACCOUNT)
        observed = now()
        directory = wallets["USDⓈ-M Futures"]
        try:
            um = _um_equity(future, directory)
        except ValueError as error:
            if str(error) != "BINANCE_UM_DIRECTORY_CONFLICT":
                raise
            # A moving price can change the mark across two signed GETs.
            # Recheck only that mark, once. No tolerance or other wallet drift.
            _require(any(_value(p["positionAmt"], signed=True) for p in future["positions"]),
                     "BINANCE_UM_DIRECTORY_CONFLICT")
            closing, enabled = _wallets(client.get(WALLET_DETAILS, {"needBalanceDetail":"true"}))
            _require(set(enabled) == set(active) and closing.keys() == wallets.keys()
                     and all(closing[k] == wallets[k] for k in wallets if k != "USDⓈ-M Futures"),
                     "BINANCE_WALLET_CLOCK_OR_MOVEMENT")
            directory = closing["USDⓈ-M Futures"]
            um = _um_equity(future, directory)
            meta["um_directory_rechecked_at"] = now().isoformat()
        meta["um_observation"] = dict(wallet_balance=future["totalWalletBalance"],
            unrealized_pnl=future["totalUnrealizedProfit"], equity=str(um), observed_at=observed.isoformat(),
            directory_value=str(directory.get("USDT", 0)),
            directory_basis="WALLET_BALANCE" if _value(future["totalWalletBalance"]) == directory.get("USDT", 0)
                            else "MARGIN_BALANCE",
            positions_open=any(_value(p["positionAmt"],signed=True) for p in future["positions"]))
        # Preserve the same signed contract units already used above. They
        # explain exposure and P&L, never another instrument or asset value.
        legs = [{k: p[k] for k in ("symbol", "positionSide", "positionAmt", "unrealizedProfit")}
                for p in future["positions"] if _value(p["positionAmt"], signed=True)
                and all(k in p for k in ("symbol", "positionSide", "unrealizedProfit"))]
        if len(legs) == sum(bool(_value(p["positionAmt"], signed=True)) for p in future["positions"]):
            meta["um_observation"]["contracts"] = legs
    positions = {}
    for asset, summary in sorted(earn.items()):
        obs = meta.get(asset.lower()+"_flexible_observation")
        if obs is None:
            page = _page(client, "position", {}, asset=asset)
        else:
            _require(obs.get("qualification") == "OBSERVATION_ONLY" and not obs.get("rate_limited"))
            page = obs["endpoints"]["position"]
            catalog = obs["endpoints"]["list"]
            _require(catalog["status"]=="OBSERVED" and len(catalog["rows"]) == 1
                     and catalog["rows"][0]["asset"]==asset and page["rows"]
                     and catalog["rows"][0]["productId"]==page["rows"][0]["productId"],
                     "BINANCE_EARN_PRODUCT_UNBOUND")
        positions[asset] = _flexible(asset, page, summary)
        meta.setdefault("wallet_flexible_positions", {})[asset] = page
    closing = client.get("/api/v3/account", {"omitZeroBalances":"false"})
    verify_spot_identity(closing, client.config.account_id)
    done = now()
    _require(_assets(closing["balances"], ("free","locked")) == native
             and all(received <= datetime.fromisoformat(p["observed_at"]) <= done
                     for p in meta.get("wallet_flexible_positions", {}).values())
             and timedelta(0) <= done-received <= timedelta(seconds=60), "BINANCE_WALLET_CLOCK_OR_MOVEMENT")
    effective = {k:v for k,v in balances.items() if k not in held}
    facts = dict(schema="wp.binance.valuation.v1", status="RECONCILED", assets={},
                 scope="REGISTERED_WALLETS", active_wallets=active, observed_at=done.isoformat(),
                 wallet_checked_at=stamp.isoformat(), spot_opened_at=received.isoformat(),
                 receipt_basis="REFERENCE_ONLY", positions_counted_once=True)
    for asset in sorted(set(effective)|positions.keys()):
        free, locked = effective.get(asset, (Decimal(0), Decimal(0)))
        product = positions.get(asset, Decimal(0))
        equity = um if asset=="USDT" else Decimal(0)
        qty = free + locked + product + equity
        if qty or asset in {"BTC","USDT","USD"}:
            _require(qty < Decimal("1e12") and qty == qty.quantize(Decimal("0.00000001")),
                     "BINANCE_PRECISION_UNSUPPORTED")
            page = meta.get("wallet_flexible_positions", {}).get(asset)
            facts["assets"][asset] = dict(spot_quantity=str(free+locked), spot_free=str(free),
                earn_quantity=str(product), um_equity=str(equity), quantity=str(qty), observed_at=done.isoformat(),
                source_status="RECONCILED", earn_observed_at=page["observed_at"] if page else None,
                wallet_earn_reference=str(earn.get(asset,0)),
                wallet_rounding_difference=str(product-earn.get(asset,0)))
        effective[asset] = (free, locked+product+equity)
    meta["binance_valuation"] = facts
    facts.update(scope_completeness="REGISTERED_WALLETS_RECONCILED",
                 attribution="UNKNOWN", available_basis="SPOT_FREE_ONLY")
    # source_completeness qualifies balance_inventory for legacy Spot evidence.
    meta["issues"].remove("BINANCE_NON_SPOT_WALLETS_NOT_COVERED")
    # The directory attests zero for the remaining wallet families at this
    # observation. It does not grant authority or a historical boundary.
    facts["zero_wallets"] = sorted(k for k, rows in wallets.items() if not rows)
    meta.update(outside_scope=[], coverage=["SPOT", "SIMPLE_EARN_FLEXIBLE", "USD_M_EQUITY", "WALLET_DIRECTORY"])
    meta["time_evidence"].update(wallet_observation="BOUNDED_API_RECEIPT_INTERVAL")
    return effective, done
