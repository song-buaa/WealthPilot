"""Spot balances and external fills, through the original fenced U0/B2 stores."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from app.sync_status import SAFE_SYNC_CODES
from . import valid_asset_code
from .client import BinanceReadonlyClient, configuration, receipt_candidate, verify_spot_identity
from backend.services.broker_sync.schema import Position, cash_position
from backend.services.instruments.classification import (
    AssetClassificationEvidence, classify_instrument, broker_position_classification_fields,
)


def valid_balance_identifier(value: object) -> bool:
    return valid_asset_code(value) or (
        isinstance(value, str) and re.fullmatch(r"[\u4e00-\u9fff]{1,20}", value) is not None
    )


class InvalidAmount(ValueError):
    def __init__(self, predicate):
        super().__init__("BINANCE_RESPONSE_INVALID")
        self.predicate = predicate


class PriceUnavailable(ValueError):
    def __init__(self, predicate):
        super().__init__("BINANCE_PRICE_UNAVAILABLE")
        self.predicate = predicate


def amount(value):
    if not isinstance(value, str):
        raise InvalidAmount("AMOUNT_NOT_STRING")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise InvalidAmount("DECIMAL_PARSE") from None
    if not result.is_finite():
        raise InvalidAmount("AMOUNT_NOT_FINITE")
    if result < 0 or result >= Decimal("1e12"):
        raise InvalidAmount("AMOUNT_OUT_OF_RANGE")
    return result


def instant(milliseconds):
    if type(milliseconds) is not int or milliseconds <= 0:
        raise ValueError("BINANCE_RESPONSE_INVALID")
    try:
        return datetime.fromtimestamp(milliseconds / 1000, timezone.utc)
    except (ValueError, OSError, OverflowError):
        raise ValueError("BINANCE_RESPONSE_INVALID") from None


def trade_events(rows):
    events = []
    for row in rows:
        if (row.get("symbol") != "BTCUSDT" or type(row.get("id")) is not int or row["id"] < 0
                or type(row.get("isBuyer")) is not bool
                or not valid_asset_code(row.get("commissionAsset"))):
            raise ValueError("BINANCE_RESPONSE_INVALID")
        qty, price = amount(row.get("qty")), amount(row.get("price"))
        if not qty or not price:
            raise ValueError("BINANCE_RESPONSE_INVALID")
        quote = amount(row.get("quoteQty"))
        if abs(qty * price - quote) > Decimal("0.00000001"):
            raise ValueError("BINANCE_TRADE_VALUE_CONFLICT")
        fee = amount(row.get("commission"))
        if row["commissionAsset"] == "BTC" and row["isBuyer"] and fee >= qty:
            raise ValueError("BINANCE_RESPONSE_INVALID")
        stamp = instant(row.get("time")).isoformat()
        events.append(dict(kind="EXECUTION", external_id="BTCUSDT:" + str(row["id"]),
            instrument_key="listing:BTC:CRYPTO:USD:CRYPTO_SPOT", symbol="BTC:CRYPTO", currency="USD",
            sec_type="CRYPTO_SPOT", executed_at=stamp, time_precision="instant",
            source_time_raw=str(row["time"]), source_timezone="UTC", source_local_date=stamp[:10],
            source_date_semantics="execution", side="BUY" if row["isBuyer"] else "SELL",
            quantity=str(qty), price=str(price), multiplier="1", quote_quantity=str(quote),
            commission=str(fee), commission_currency=row["commissionAsset"], taxes=None,
            broker_realized_pnl=None, broker_cost_basis=None, fx=None,
            source_channel="binance_spot", quote_asset="USDT",
            valuation_convention="USDT_USD_PARITY_APPROVED", source_trade_id=row["id"]))
    return events


# Non-tradable balance references. No ownership/1:1 conversion is inferred.
_EARN_RECEIPTS = frozenset({"LDBTC", "LDUSDT"})


def _bound_product(meta, asset):
    if not asset:
        return False
    obs = meta.get(asset.lower()+"_flexible_observation") or {}
    ids = []
    for endpoint in ("list", "position"):
        page = obs.get("endpoints", {}).get(endpoint, {})
        rows = page.get("rows") or []
        if (page.get("status") != "OBSERVED" or len(rows) != 1 or page["rows"][0].get("asset") != asset
                or not rows[0].get("productId")):
            return False
        ids.append(rows[0]["productId"])
    return ids[0] == ids[1]


def _wallet_archive_eligible(meta):
    """Missing receipt quotes must not starve the existing limited funding archive."""
    if meta.get("complete") is True:
        return True
    history = meta.get("history_query") or {}
    unknown = meta.get("unvalued_assets") or []
    return (meta.get("source") == "binance_spot_account"
            and history.get("terminal_page") is True and history.get("pages_scanned") == 1
            and history.get("status") in {"completed_empty", "completed_with_events"}
            and bool(unknown) and all((row.get("asset") in _EARN_RECEIPTS or
                                         _bound_product(meta, receipt_candidate(row.get("asset"))))
                                     and row.get("reason_code") == "EARN_RECEIPT_REFERENCE_ONLY"
                                     for row in unknown))


class BinanceSyncService:
    def __init__(self, config=None, *, client=None, registered_wallets=None):
        self.config = config or configuration()
        self.account_id = self.config.account_id
        self.client = client or BinanceReadonlyClient(self.config)
        # The account factory owns the full wallet scope. Existing injected
        # Spot-only sources have no implicit additional API capability.
        self.registered_wallets = client is None if registered_wallets is None else registered_wallets
        if self.registered_wallets and self.client.config.account_id != self.account_id:
            raise ValueError("BINANCE_UID_MISMATCH")
        self.metadata = {}
        self.events = []

    def _reject_balance(self, index, field, value_type, predicate, code="BINANCE_RESPONSE_INVALID"):
        self.metadata["balance_validation_error"] = dict(
            row_index=index, field=field, data_type=value_type, predicate=predicate,
        )
        raise ValueError(code) from None

    def _balance_amount(self, index, row, field):
        if field not in row:
            self._reject_balance(index, field, "missing", "REQUIRED_FIELD")
        value = row[field]
        try:
            return amount(value)
        except InvalidAmount as exc:
            self._reject_balance(index, field, type(value).__name__, exc.predicate)

    def _balances(self):
        self.metadata = {}
        self.market_data_limited = False
        self.client.server_time()
        response = self.client.get("/api/v3/account", {"omitZeroBalances": "false"})
        received = datetime.now(timezone.utc)
        verify_spot_identity(response, self.account_id)
        # Account trading groups are not the separately verified API Key scopes.
        groups = response.get("permissions")
        groups = [v for v in groups if isinstance(v, str) and
                  re.fullmatch(r"(?:SPOT|MARGIN|LEVERAGED|TRD_GRP_[0-9]{1,9})", v)] if isinstance(groups, list) else []
        rows = response.get("balances")
        if not isinstance(rows, list) or not rows:
            value_type = type(rows).__name__ if "balances" in response else "missing"
            self._reject_balance(None, "balances", value_type, "NONEMPTY_ARRAY_REQUIRED", "INCOMPLETE_SOURCE")
        balances = {}
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                self._reject_balance(index, "row", type(row).__name__, "ROW_NOT_OBJECT")
            if "asset" not in row:
                self._reject_balance(index, "asset", "missing", "REQUIRED_FIELD")
            asset = row["asset"]
            if not valid_balance_identifier(asset):
                self._reject_balance(index, "asset", type(asset).__name__, "BALANCE_IDENTIFIER_FORMAT")
            if asset in balances:
                self._reject_balance(index, "asset", "str", "DUPLICATE_IDENTIFIER", "DUPLICATE_SNAPSHOT_IDENTITY")
            free = self._balance_amount(index, row, "free")
            locked = self._balance_amount(index, row, "locked")
            if asset in {"BTC", "USDT", "USD"}:
                for field, quantity in (("free", free), ("locked", locked)):
                    if -quantity.as_tuple().exponent > 8:
                        self._reject_balance(
                            index, field, "str", "CORE_ASSET_SCALE", "BINANCE_PRECISION_UNSUPPORTED"
                        )
            balances[asset] = (free, locked)
        if not {"BTC", "USDT"} <= balances.keys():
            raise ValueError("INCOMPLETE_SOURCE")
        self.metadata = dict(source="binance_spot_account", complete=True, empty_confirmed=False,
            coverage=["SPOT_ONLY"], positions_as_of=None, cash_as_of=None, price_as_of=None,
            account_response_at=received.isoformat(), account_update_time=response.get("updateTime"),
            source_completeness="SPOT_RESPONSE_ONLY", outside_scope=["FUNDING", "EARN", "MARGIN", "FUTURES"],
            issues=["BINANCE_SOURCE_EFFECTIVE_TIME_UNKNOWN", "USDT_USD_VALUATION_CONVENTION",
                    "BINANCE_NON_SPOT_WALLETS_NOT_COVERED", "OPENING_COST_AND_TRANSFERS_UNPROVEN"],
            time_evidence=dict(positions_as_of="BINANCE_ACCOUNT_UPDATE_NOT_BALANCE_EFFECTIVE_TIME",
                cash_as_of="BINANCE_ACCOUNT_UPDATE_NOT_BALANCE_EFFECTIVE_TIME"))
        self.metadata.update(account_permission_groups=groups,
            permission_semantics="ACCOUNT_TRADING_GROUPS_NOT_API_KEY_SCOPES",
            balance_inventory=[dict(asset=a, free=str(f), locked=str(l), quantity=str(f+l))
                               for a, (f, l) in sorted(balances.items())],
            unvalued_assets=[], asset_price_times={})
        for asset in sorted(getattr(self, "previous_assets", set()) - balances.keys()):
            self._unvalued(asset, None, None, "PREVIOUS_BALANCE_MISSING")
        return balances, received

    def _parity_reference(self):
        try:
            peg = self.client.get("/api/v3/ticker/price", {"symbol": "USDCUSDT"})
            if peg.get("symbol") != "USDCUSDT":
                raise ValueError("BINANCE_RESPONSE_INVALID")
            reference = amount(peg.get("price"))
            if not reference:
                raise ValueError("BINANCE_RESPONSE_INVALID")
            self.metadata["usdt_relative_reference"] = str(reference)
            if abs(reference - 1) > Decimal("0.01"):
                self.metadata["issues"].append("USDT_RELATIVE_STABLECOIN_DEVIATION")
        except ValueError as exc:
            self.metadata["retry_after_seconds"] = self.client.retry_after
            if str(exc) == "BINANCE_RATE_LIMITED":
                self.market_data_limited = True
            self.metadata["issues"].append("USDT_PARITY_REFERENCE_UNVERIFIED")

    def _unvalued(self, asset, free, locked, reason):
        self.metadata["unvalued_assets"].append(dict(asset=asset, symbol="CASH-USD:US" if asset == "USD" else asset + ":CRYPTO",
            free=str(free) if free is not None else None,
            locked=str(locked) if locked is not None else None,
            quantity=str(free + locked) if free is not None else None,
            valuation="UNKNOWN", market_value=None, market_value_cny=None, reason_code=reason,
            last_good_retained=asset != "BTC" and asset in getattr(self, "valued_assets", set())))
        self.metadata.update(complete=False, publication_mode="observed_rows")
        self.metadata["issues"].append("BINANCE_UNVALUED_ASSETS")

    def _price(self, asset):
        trades = self.client.get("/api/v3/aggTrades", {"symbol": asset + "USDT", "limit": 1})
        if not isinstance(trades, list) or len(trades) != 1 or not isinstance(trades[0], dict):
            raise PriceUnavailable("PRICE_RESPONSE_SHAPE")
        proof = trades[0]
        try:
            price, stamp = amount(proof.get("p")), instant(proof.get("T"))
        except ValueError:
            raise PriceUnavailable("PRICE_FIELDS_INVALID") from None
        age_ms = self.client.exchange_time_ms() - proof["T"]
        if not price:
            raise PriceUnavailable("PRICE_NOT_POSITIVE")
        if age_ms < 0:
            raise PriceUnavailable("PRICE_TIME_FUTURE")
        if age_ms > 300_000:
            raise PriceUnavailable("PRICE_TIME_STALE")
        self.metadata["asset_price_times"][asset + ":CRYPTO"] = dict(
            price_as_of=stamp.isoformat(), price_time_basis="last_trade", pair=asset + "USDT",
            age_at_validation_ms=age_ms, validation_clock="binance_server_offset")
        return price, proof

    def _registered_positions(self, balances, received):
        from .wallet_valuation import inventory
        try:
            if self.market_data_limited:
                raise ValueError("BINANCE_RATE_LIMITED")
            combined, stamp = inventory(self.client, balances, received, self.metadata)
        except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, AttributeError) as exc:
            # A Spot-only run must never overwrite a previous combined row with
            # zero on an Earn timeout. Keep the old publication with its clock.
            code = str(exc) if str(exc) in SAFE_SYNC_CODES else "BINANCE_WALLET_UNVERIFIED"
            self.metadata.update(complete=False, binance_valuation=dict(schema="wp.binance.valuation.v1",
                                 status="PARTIAL", reason=code, assets={}))
            self.metadata["issues"].append("BINANCE_UNVALUED_ASSETS")
            self.metadata["retry_after_seconds"] = self.client.retry_after
            raise ValueError(code) from None
        valuation = self.metadata["binance_valuation"]
        # Missing native rows remain unknown. An LD receipt can disappear
        # when the wallet directory and verified product scope both close.
        gaps = [gap for gap in self.metadata["unvalued_assets"]
                if gap["asset"] not in combined and not receipt_candidate(gap["asset"])]
        self.metadata["unvalued_assets"] = gaps
        if not gaps:
            self.metadata["issues"] = [v for v in self.metadata["issues"] if v != "BINANCE_UNVALUED_ASSETS"]
            self.metadata.update(complete=True)
        # Only a closed inventory can retire a prior symbol.
        positions = self._positions(combined, stamp)
        for index, pos in enumerate(positions):
            asset = pos.raw_data["asset"]
            item = valuation["assets"][asset]
            item.update(price=str(pos.current_price), quote_asset=pos.currency,
                        price_as_of=self.metadata["asset_price_times"].get(pos.symbol, {}).get("price_as_of"),
                        market_value_usdt=str(pos.market_value))
            item["source_status"] = "RECONCILED"
            if asset=="USD":
                item["market_value_usd"] = item.pop("market_value_usdt")
            spot_free, spot_locked = balances.get(asset, (Decimal(0), Decimal(0)))
            position_raw = dict(pos.raw_data, wallet_components=item, account_response_at=received.isoformat(),
                                locked=str(spot_locked), free=str(spot_free))
            updates = {"raw_data": position_raw}
            if Decimal(item["earn_quantity"]) or Decimal(item["um_equity"]):
                updates["name"] = asset + "（钱包合计）"
            if Decimal(item["earn_quantity"]) and not (spot_free + spot_locked) and asset != "USDT":
                reference = dict(pair=asset+"USDT", price=item["price"], price_as_of=item["price_as_of"],
                                 qualification="UNDERLYING_ONLY_NOT_RECEIPT_VALUE")
                if asset == "BTC":
                    self.metadata["btc_underlying_reference"] = reference
                else:
                    self.metadata.setdefault("flexible_underlying_references", {})[asset] = reference
            positions[index] = pos.model_copy(update=updates)
        if not self.metadata["complete"]:
            valuation["status"] = "PARTIAL"
            for gap in self.metadata["unvalued_assets"]:
                if gap["asset"] in valuation["assets"]:
                    valuation["assets"][gap["asset"]]["source_status"] = "UNPRICED"

        valuation["price_complete"] = self.metadata["complete"]
        return positions

    def _positions(self, balances, received):
        result = []
        self.unpriced_btc = None
        extra_quotes = 0
        assets = ["BTC", "USDT"] + sorted(a for a in balances if a not in {"BTC", "USDT"})
        for asset in assets:
            free, locked = balances[asset]
            total = free + locked
            if asset == "USD":
                cash = cash_position("binance", self.account_id, "USD", total, received)
                raw = dict(cash.raw_data, asset="USD", free=str(free), locked=str(locked), quantity=str(total),
                    account_response_at=received.isoformat(), valuation_convention="NATIVE_CURRENCY")
                result.append(cash.model_copy(update={"available_quantity": free, "raw_data": raw}))
                continue
            if asset not in {"BTC", "USDT"} and not total:
                continue
            underlying = receipt_candidate(asset)
            if underlying:
                # Never treat a wallet receipt as another independently traded
                # asset. Reuse one approved underlying market read in place of
                # a non-existent LD pair, without publishing a priced position.
                self._unvalued(asset, free, locked, "EARN_RECEIPT_REFERENCE_ONLY")
                if (underlying == "BTC" and not sum(balances.get(underlying, ()))
                        and not self.market_data_limited and extra_quotes < 8):
                    extra_quotes += 1
                    try:
                        price, trade = self._price(underlying)
                        reference = {
                            "pair": underlying+"USDT", "price": str(price),
                            "price_as_of": instant(trade["T"]).isoformat(),
                            "qualification": "UNDERLYING_ONLY_NOT_RECEIPT_VALUE"}
                        self.metadata["asset_price_times"].pop(underlying+":CRYPTO", None)
                    except ValueError as exc:
                        self.market_data_limited = str(exc) == "BINANCE_RATE_LIMITED"
                        reference = {"qualification": "UNKNOWN"}
                    self.metadata["btc_underlying_reference"] = reference
                continue
            if not valid_asset_code(asset):
                self._unvalued(asset, free, locked, "NO_ASCII_QUOTE_IDENTIFIER")
                continue
            cash = asset == "USDT"
            price, proof = Decimal(1) if cash else Decimal(0), None
            if not cash and total:
                if asset != "BTC":
                    if max(-free.as_tuple().exponent, -locked.as_tuple().exponent) > 8:
                        self._unvalued(asset, free, locked, "PRECISION_UNSUPPORTED")
                        continue
                    if extra_quotes >= 8:
                        self._unvalued(asset, free, locked, "QUOTE_BUDGET_EXHAUSTED")
                        continue
                    extra_quotes += 1
                try:
                    if self.market_data_limited:
                        raise PriceUnavailable("BINANCE_RATE_LIMITED")
                    price, proof = self._price(asset)
                except ValueError as exc:
                    reason = getattr(exc, "predicate", None)
                    if reason is None:
                        reason = str(exc) if str(exc) in SAFE_SYNC_CODES else "QUOTE_UNAVAILABLE"
                    if str(exc) == "BINANCE_RATE_LIMITED":
                        self.market_data_limited = True
                        reason = "BINANCE_RATE_LIMITED"
                    self._unvalued(asset, free, locked, reason)
                    if asset != "BTC":
                        continue
                    price = None
            evidence = AssetClassificationEvidence(broker="binance",
                broker_security_type="STABLECOIN" if cash else "CRYPTO_SPOT" if asset == "BTC" else "SPOT_ASSET",
                vehicle_type_hint="CASH" if cash else "CRYPTO" if asset == "BTC" else "UNKNOWN", currency="USDT",
                listing_symbol=asset + ":CRYPTO", listing_market="CRYPTO")
            classification = classify_instrument(evidence)
            if classification.economic_asset_class.value == "UNKNOWN":
                self.metadata["issues"].append("BINANCE_ASSET_CLASSIFICATION_UNKNOWN")
            position = Position(broker="binance", account_id=self.account_id,
                symbol=asset + ":CRYPTO", raw_symbol=asset,
                name=asset + ("（美元等值交易现金）" if cash else " 现货"),
                **broker_position_classification_fields(classification, evidence=evidence),
                market="CRYPTO", quantity=total, available_quantity=free,
                avg_cost=Decimal(1) if cash else None, cost_method="weighted_average",
                cost_basis=total if cash else None, current_price=price,
                market_value=total * price if price is not None else None,
                currency="USDT", unrealized_pnl=Decimal(0) if cash else None,
                unrealized_pnl_pct=Decimal(0) if cash else None, snapshot_time=received, sync_source="api",
                raw_data=dict(asset=asset, free=str(free), locked=str(locked), quantity=str(total),
                    account_response_at=received.isoformat(), price_quote_asset="USDT",
                    valuation_convention="USDT_USD_PARITY_APPROVED",
                    cost_quality="PARITY_CARRYING_VALUE" if cash else "UNKNOWN", price_evidence=proof))
            if price is None:
                self.unpriced_btc = position
            else:
                result.append(position)
        self.extra_quotes_remaining = 8 - extra_quotes
        times = self.metadata["asset_price_times"].values()
        if times:
            self.metadata.update(price_as_of=min(t["price_as_of"] for t in times), price_time_basis="last_trade")
        if "BTC:CRYPTO" in self.metadata["asset_price_times"]:
            self.metadata.update(price_pair="BTCUSDT", price_quote_asset="USDT")
        return result

    def _collect_held_products(self, balances):
        """Bound work to held receipt candidates. A gap must never become an empty page."""
        from .earn import collect_product

        anchor = self.metadata["usdt_flexible_observation"]
        if anchor.get("qualification") != "OBSERVATION_ONLY":
            return
        candidates = sorted({a for code, qty in balances.items()
                             if sum(qty) and (a := receipt_candidate(code)) and a != "USDT"})
        for index, asset in enumerate(candidates):
            key = asset.lower()+"_flexible_observation"
            if self.market_data_limited or index >= 8:
                self.metadata[key] = dict(scope=asset+"_FLEXIBLE_ONLY", qualification="UNKNOWN",
                    rate_limited=self.market_data_limited,
                    reason="BINANCE_RATE_LIMITED" if self.market_data_limited else "BINANCE_EARN_ASSET_BUDGET")
                continue
            try:
                self.metadata[key] = collect_product(self.client, anchor, asset)
                if self.metadata[key].get("rate_limited"):
                    self.market_data_limited = True
                    continue
                if (not getattr(self, "registered_wallets", False) and asset != "BTC" and _bound_product(self.metadata, asset)
                        and not sum(balances.get(asset, ()))):
                    self._underlying_quote(asset)
            except ValueError as exc:
                self.market_data_limited = str(exc) == "BINANCE_RATE_LIMITED"
                reason = str(exc) if str(exc).startswith("BINANCE_") else "BINANCE_EARN_RESPONSE_INVALID"
                self.metadata[key] = dict(scope=asset+"_FLEXIBLE_ONLY", qualification="UNKNOWN",
                    reason=reason, rate_limited=self.market_data_limited,
                    retry_after_seconds=self.client.retry_after)

    def _underlying_quote(self, asset):
        quotes = self.metadata.setdefault("flexible_underlying_references", {})
        if self.extra_quotes_remaining <= 0:
            quotes[asset] = {"qualification": "UNKNOWN", "reason": "QUOTE_BUDGET_EXHAUSTED"}
            return
        self.extra_quotes_remaining -= 1
        try:
            price, proof = self._price(asset)
            self.metadata["asset_price_times"].pop(asset+":CRYPTO")
            quotes[asset] = {"pair": asset+"USDT", "price": str(price),
                             "price_as_of": instant(proof["T"]).isoformat(),
                             "qualification": "UNDERLYING_ONLY_NOT_RECEIPT_VALUE"}
        except ValueError as exc:
            self.market_data_limited = str(exc) == "BINANCE_RATE_LIMITED"
            quotes[asset] = {"qualification": "UNKNOWN",
                             "reason": getattr(exc, "predicate", "QUOTE_UNAVAILABLE")}

    def _history(self, start_id, *, receipt=None):
        seen = {}
        cursor = start_id
        for _ in range(10):
            page = self.client.get("/api/v3/myTrades", {"symbol": "BTCUSDT", "fromId": cursor, "limit": 1000})
            if not isinstance(page, list) or len(page) > 1000:
                raise ValueError("BINANCE_RESPONSE_INVALID")
            for row in page:
                identifier = row.get("id") if isinstance(row, dict) else None
                if type(identifier) is not int or identifier < cursor:
                    raise ValueError("BINANCE_HISTORY_PAGE_INVALID")
                if identifier in seen and row != seen[identifier]:
                    raise ValueError("HISTORY_EVENT_CONFLICT")
                seen[identifier] = row
            if receipt is not None:
                receipt["pages_scanned"] += 1
            if len(page) < 1000:
                return trade_events(list(seen.values()))
            cursor = max(row["id"] for row in page) + 1
        raise ValueError("BINANCE_HISTORY_LIMIT")

    def sync_and_persist(self, db, triggered_by="manual"):
        from services.broker_sync.repository import PositionSnapshotRepository
        from app.binance_schema import verify
        from backend.services.action.ownership import portfolio_scope
        from backend.services.portfolio_history.models import HistoryEvent
        from backend.services.portfolio_history.imports import import_batch

        verify(db.connection().connection.driver_connection)
        portfolio_id = portfolio_scope(db)
        from app.models import Position as StoredPosition
        self.previous_assets = {p.currency if p.broker_security_type == "CASH" else p.symbol.split(":")[0]
            for p in db.query(StoredPosition).filter_by(portfolio_id=portfolio_id, broker="binance",
                broker_account_id=self.account_id, sync_source="api").all()}
        self.valued_assets = set(self.previous_assets)
        from services.broker_sync.models import PositionSnapshotRun
        previous_run = db.query(PositionSnapshotRun).filter_by(portfolio_id=portfolio_id, broker="binance",
            account_id=self.account_id, status="success", sync_source="api").order_by(PositionSnapshotRun.id.desc()).first()
        if previous_run:
            self.previous_assets.update(a["asset"] for a in json.loads(previous_run.context_json or "{}").get("unvalued_assets", []))
        previous = db.query(HistoryEvent.external_id).filter_by(portfolio_id=portfolio_id,
            broker="binance", account_id=self.account_id, kind="EXECUTION").all()
        ids = [int(row[0].split(":")[1]) for row in previous if re.fullmatch(r"BTCUSDT:[0-9]+", row[0])]
        cursor = max(ids) + 1 if ids else 0
        db.rollback()

        def fetch():
            balances, received = self._balances()
            self.events = []
            self.metadata["history_coverage"] = "BTCUSDT_EXECUTIONS_ONLY_NO_TRANSFERS_OR_OPENING"
            history = self.metadata["history_query"] = dict(pair="BTCUSDT", from_id=cursor,
                terminal_page=False, last_returned_id=None, pages_scanned=0)
            try:
                self.events = self._history(cursor, receipt=history)
                history.update(terminal_page=True,
                    status="completed_with_events" if self.events else "completed_empty",
                    last_returned_id=max((e["source_trade_id"] for e in self.events), default=None))
            except ValueError as exc:
                self.metadata["history_coverage"] = "UNAVAILABLE_FOR_CURRENT_RUN"
                self.metadata["issues"].append("BINANCE_HISTORY_UNAVAILABLE")
                reason = str(exc) if str(exc) in SAFE_SYNC_CODES else "BINANCE_HISTORY_UNAVAILABLE"
                self.metadata["history_reason_code"] = reason
                history.update(status="incomplete" if history["pages_scanned"] else "failed", reason_code=reason)
                self.market_data_limited = reason == "BINANCE_RATE_LIMITED"
            history["finished_at"] = datetime.now(timezone.utc).isoformat()
            self.metadata["history_cursor"] = max([cursor - 1] + [e["source_trade_id"] for e in self.events])
            if self.market_data_limited:
                self.metadata["issues"].append("USDT_PARITY_REFERENCE_UNVERIFIED")
            else:
                self._parity_reference()
            if not self.registered_wallets:
                positions = self._positions(balances, received)
            if triggered_by == "cron" and not self.market_data_limited:
                from .earn import collect
                try:
                    earned = collect(self.client)
                    self.metadata["usdt_flexible_observation"] = earned
                    self.market_data_limited = earned["rate_limited"]
                except ValueError as exc:
                    self.market_data_limited = str(exc) == "BINANCE_RATE_LIMITED"
                    self.metadata["usdt_flexible_observation"] = {
                        "qualification": "UNKNOWN", "reason": str(exc), "scope": "USDT_FLEXIBLE_ONLY",
                        "rate_limited": self.market_data_limited, "retry_after_seconds": self.client.retry_after}
            if triggered_by == "cron" and not self.market_data_limited:
                self._collect_held_products(balances)
            if triggered_by == "cron" and "usdt_flexible_observation" not in self.metadata:
                self.metadata["usdt_flexible_observation"] = {
                    "qualification": "UNKNOWN", "reason": "BINANCE_EARN_SKIPPED_AFTER_RATE_LIMIT",
                    "scope": "USDT_FLEXIBLE_ONLY", "rate_limited": True,
                    "retry_after_seconds": self.client.retry_after}
            if self.registered_wallets:
                return self._registered_positions(balances, received)
            return positions

        def reconcile(session, upsert, snapshots):
            if self.metadata.get("complete") is False:
                # No stale deletion. BTC's verified balance is a current fact even
                # when the priced-snapshot table cannot represent its valuation.
                for snap in snapshots:
                    upsert._upsert_single(snap, allow_legacy_claim=False)
                if self.unpriced_btc is not None:
                    run = session.get(PositionSnapshotRun, snapshots[0].run_id)
                    quantity_only = PositionSnapshotRepository._position_to_snapshot(run, self.unpriced_btc)
                    upsert._upsert_single(quantity_only, allow_legacy_claim=False)
            else:
                report = upsert.upsert_from_snapshots(snapshots, broker="binance", account_id=self.account_id,
                    sync_source="api", commit=False, complete_snapshot=True, run_id=snapshots[0].run_id)
                if report["errors"]:
                    raise ValueError("SYNC_BUSINESS_UPSERT_FAILED")
            if self.events:
                start = min(e["executed_at"] for e in self.events)
                end = (datetime.fromisoformat(max(e["executed_at"] for e in self.events)) + timedelta(milliseconds=1)).isoformat()
                coverage = dict(coverage_start=start, coverage_end=end, source_timezone="UTC",
                    instrument_keys=["listing:BTC:CRYPTO:USD:CRYPTO_SPOT"],
                    evidence_ref="Binance Spot BTCUSDT executions; transfers and opening unproven")
                raw = json.dumps(self.events, sort_keys=True).encode()
                imported = import_batch(session, portfolio_id, "binance", self.account_id,
                    "binance_spot", hashlib.sha256(raw).hexdigest(), self.events, coverage,
                    source_metadata=dict(account_id=self.account_id, source_timezone="UTC",
                        issues=["OPENING_AND_TRANSFERS_UNPROVEN"]), commit=False)
                run = session.get(PositionSnapshotRun, session.info["sync_publish_run_id"])
                meta = json.loads(run.context_json)
                meta["history_import_id"] = imported["import_id"]
                run.context_json = json.dumps(meta)

        def metadata():
            return {**self.metadata, "retry_after_seconds": self.client.retry_after}

        run_id = PositionSnapshotRepository(db).synchronize("binance", self.account_id, fetch,
            triggered_by=triggered_by, metadata=metadata, reconcile=reconcile, retries=0, observed_rows_only=True)
        if triggered_by == "cron" and not self.market_data_limited and _wallet_archive_eligible(self.metadata):
            from backend.services.portfolio_history.estimate_archive import refresh
            refresh(db, "BINANCE_SPOT", self.account_id, self.client)
        return run_id
