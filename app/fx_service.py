"""
WealthPilot - FX 汇率服务
所有资产以 CNY 为 base currency。
Provider: Frankfurter v1；CNH 使用 v2 Bank Indonesia 同日 USD 交叉报价。
支持 latest 和 historical 两种模式，保留替换 provider 的能力（接口抽象）。
"""

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo
import warnings
import math
import time
from dataclasses import dataclass, asdict, replace
from datetime import date as calendar_date, datetime, timedelta, timezone
from threading import RLock
from typing import Tuple

try:
    import requests as _requests
except ImportError:
    _requests = None  # type: ignore

logger = logging.getLogger(__name__)

# ── 默认 fallback 汇率（2026-06 更新）─────────────────────────────
FALLBACK_RATES = {
    "USD": 7.25,
    "HKD": 0.93,
}

FRANKFURTER_BASE_URL = "https://api.frankfurter.app"
FRANKFURTER_CNH_URL = "https://api.frankfurter.dev/v2/providers/bi/rates"


class FXProvider:
    """汇率 Provider 抽象基类，便于替换数据源"""

    def fetch_rate(self, from_currency: str, to_currency: str, date: str) -> Tuple[float, str]:
        """
        返回 (rate, actual_date)。
        date: 'latest' 或 'YYYY-MM-DD'
        """
        raise NotImplementedError


class FrankfurterProvider(FXProvider):
    """Frankfurter API Provider"""

    def source_for(self, from_currency, to_currency):
        return ("provider_frankfurter_v2_BI_USD_cross"
                if "CNH" in (from_currency.upper(), to_currency.upper()) else "provider")

    def _fetch_cnh_rate(self, from_currency, to_currency, requested):
        # v1/ECB has no CNH. Keep CNH distinct and use one named official
        # source and observation date for BOTH legs, including reverse pairs.
        needed = {from_currency, to_currency} - {"USD"}
        params = {"base": "USD", "quotes": ",".join(sorted(needed))}
        if requested != "latest":
            params["date"] = requested
        response = _requests.get(FRANKFURTER_CNH_URL, params=params, timeout=5)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or len(rows) != len(needed):
            raise ValueError("CNH_FX_INCOMPLETE")
        rates, dates = {"USD": 1.0}, set()
        for row in rows:
            currency = row["quote"]
            if row["base"] != "USD" or currency not in needed or currency in rates:
                raise ValueError("CNH_FX_IDENTITY_MISMATCH")
            actual = calendar_date.fromisoformat(row["date"])
            if actual > calendar_date.today() or (requested != "latest" and actual > calendar_date.fromisoformat(requested)):
                raise ValueError("CNH_FX_FUTURE_DATE")
            dates.add(actual.isoformat())
            rates[currency] = FXService._valid(row["rate"])
        if len(dates) != 1 or set(rates) != needed | {"USD"}:
            raise ValueError("CNH_FX_DATE_MISMATCH")
        return rates[to_currency] / rates[from_currency], dates.pop()

    def fetch_rate(self, from_currency: str, to_currency: str, date: str) -> Tuple[float, str]:
        if _requests is None:
            raise RuntimeError("requests 库未安装")

        # 同货币直接返回
        if from_currency.upper() == to_currency.upper():
            return 1.0, date if date != "latest" else "latest"

        if "CNH" in (from_currency.upper(), to_currency.upper()):
            return self._fetch_cnh_rate(from_currency.upper(), to_currency.upper(), date)

        url_date = "latest" if date == "latest" else date
        url = f"{FRANKFURTER_BASE_URL}/{url_date}"
        params = {"from": from_currency.upper(), "to": to_currency.upper()}

        resp = _requests.get(url, params=params, timeout=5)
        resp.raise_for_status()
        data = resp.json()

        if not isinstance(data, dict) or data.get("base") != from_currency.upper():
            raise ValueError("FX_SOURCE_CURRENCY_MISMATCH")
        rates = data.get("rates")
        if not isinstance(rates, dict) or to_currency.upper() not in rates:
            raise ValueError("FX_SOURCE_RATE_UNAVAILABLE")

        return FXService._valid(rates[to_currency.upper()]), data["date"]


def fx_date_is_current(value, today=None):
    """Freshness policy shared by sync and stored-valuation projections."""
    try:
        age = ((today or calendar_date.today()) - calendar_date.fromisoformat(value)).days
        return 0 <= age <= 4
    except (TypeError, ValueError):
        return False


def fx_observation_date_valid(value, today=None):
    """A published reference rate remains usable until replaced by a successful update."""
    try:
        return calendar_date.fromisoformat(value) <= (today or calendar_date.today())
    except (TypeError, ValueError):
        return False


class FXRateUnavailable(ValueError):
    """No defensible conversion exists; callers must retain/label last-good."""


@dataclass(frozen=True)
class FXQuote:
    rate: float | None
    rate_date: str | None
    fetched_at: str
    source: str
    quality: str
    issues: tuple[str, ...] = ()

    def to_dict(self):
        return asdict(self)


class FXService:
    """One FX authority, bounded latest/failure cache and explicit evidence."""

    def __init__(self, provider=None, *, ttl=300, failure_ttl=15, clock=None, daily_path=None):
        self._provider = provider or FrankfurterProvider()
        self._cache = {}
        self._expires = {}
        self._last_good = {}
        self._clock = clock or time.monotonic
        self.ttl, self.failure_ttl = ttl, failure_ttl
        self._lock = RLock()
        self._daily_path = daily_path

    def get_rate(self, from_currency, to_currency="CNY", date="latest"):
        return self._get_rate_with_date(from_currency, to_currency, date)[0]

    def convert(self, amount, from_currency, to_currency="CNY", date="latest"):
        rate, actual_date = self._get_rate_with_date(from_currency, to_currency, date)
        return amount * rate, rate, actual_date

    def _get_rate_with_date(self, from_currency, to_currency, date):
        quote = self.get_quote(from_currency, to_currency, date)
        if quote.rate is None:
            raise FXRateUnavailable("FX_RATE_UNAVAILABLE")
        # The legacy tuple API must not disguise stale/fallback values as fresh.
        actual = quote.rate_date if quote.quality in {"current", "historical", "legacy"} else quote.quality
        if date == "latest" and self._daily_path and self._daily_path() is not None and quote.rate_date:
            actual = quote.rate_date
        return quote.rate, actual

    @staticmethod
    def _valid(rate):
        if isinstance(rate, bool):
            raise ValueError("INVALID_FX_RATE")
        rate = float(rate)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("INVALID_FX_RATE")
        return rate

    def get_quote(self, from_currency, to_currency="CNY", date="latest"):
        key = (from_currency.upper(), to_currency.upper(), date)
        path = self._daily_path() if self._daily_path else None
        if path is not None and date == "latest":
            return self._daily_quote(path, *key[:2])
        return self._fetch_quote(key)

    def _fetch_quote(self, key):
        date = key[2]
        with self._lock:
            now = self._clock()
            cached = self._cache.get(key)
            # Preserve the old private test/cache injection contract, never call
            # an unversioned tuple a newly verified provider observation.
            if isinstance(cached, tuple):
                value, actual = cached
                quote = FXQuote(self._valid(value), actual, "", "legacy_cache",
                                "fallback" if actual == "fallback" else "legacy", ("FX_LEGACY_CACHE",))
                self._cache[key], self._expires[key] = quote, now+self.failure_ttl
                return quote
            if cached and now < self._expires.get(key, 0):
                return cached
            stamp = datetime.now(timezone.utc).isoformat()
            if key[0] == key[1]:
                quote = FXQuote(1.0, calendar_date.today().isoformat() if date == "latest" else date,
                                stamp, "same_currency", "current" if date == "latest" else "historical")
            else:
                try:
                    rate, actual = self._provider.fetch_rate(*key)
                    source = getattr(self._provider, "source_for", lambda *_: "provider")(*key[:2])
                    quote = self._provider_quote(rate, actual, date, stamp, source)
                except Exception:
                    quote = None
                    # The CNH provider already performs a same-source/date cross.
                    # Do not salvage a rejected pair with mismatched v1/v2 legs.
                    if "CNH" not in key[:2] and key[0] != "USD" and key[1] != "USD":
                        try:
                            first, d1 = self._provider.fetch_rate(key[0], "USD", date)
                            second, d2 = self._provider.fetch_rate("USD", key[1], date)
                            quote = self._provider_quote(self._valid(first)*self._valid(second),
                                min(d1, d2), date, stamp, "provider_cross")
                        except Exception:
                            pass
                    if quote is None:
                        old = self._last_good.get(key)
                        if old:
                            quote = replace(old, quality="stale", issues=("FX_REFRESH_FAILED", "FX_STALE"))
                        else:
                            rates = {"CNY": 1.0, **FALLBACK_RATES}
                            rate = rates[key[0]]/rates[key[1]] if key[0] in rates and key[1] in rates else None
                            quote = FXQuote(rate, None, stamp, "hardcoded" if rate else "unavailable",
                                            "fallback" if rate else "unavailable", ("FX_FALLBACK" if rate else "FX_UNKNOWN",))
                            if rate:
                                warnings.warn(f"FX fallback: {key[0]}->{key[1]}", RuntimeWarning, stacklevel=2)
                        logger.warning("[FX degraded] %s->%s: %s", key[0], key[1], quote.quality)
            if quote.quality in {"current", "historical", "stale"} and quote.source.startswith("provider"):
                self._last_good[key] = quote
            self._cache[key] = quote
            self._expires[key] = now + (self.ttl if quote.quality in {"current", "historical"} else self.failure_ttl)
            return quote

    @staticmethod
    def _read_daily(path):
        try:
            with path.open(encoding="utf-8") as handle:
                data = json.load(handle)
            if data.get("schema") == 1 and isinstance(data.get("rates"), dict):
                return data
        except (OSError, ValueError, AttributeError):
            pass
        return {"schema": 1, "rates": {}}

    def _daily_quote(self, path, origin, destination):
        status = _valuation_rates.get()
        if status is None:
            status = self._read_daily(path)
        return self._daily_quote_from(status, origin, destination)

    def _daily_quote_from(self, status, origin, destination):
        stamp = status.get("attempted_at", "")
        if origin == destination:
            return FXQuote(1.0, stamp[:10] or calendar_date.today().isoformat(), stamp, "same_currency", "current")
        rows = status["rates"]
        now = datetime.now(ZoneInfo("Asia/Shanghai"))

        def leg(currency):
            if currency == "CNY":
                return FXQuote(1.0, None, stamp, "same_currency", "current")
            raw = rows.get(currency)
            if (not isinstance(raw, dict) or not fx_observation_date_valid(raw.get("rate_date"), now.date())
                    or raw.get("quality") not in {"current", "stale"}
                    or not str(raw.get("source", "")).startswith("provider")):
                raise FXRateUnavailable("FX_RATE_UNAVAILABLE")
            fetched = datetime.fromisoformat(raw["fetched_at"])
            if fetched.tzinfo is None or fetched > now:
                raise FXRateUnavailable("FX_RATE_UNAVAILABLE")
            return FXQuote(self._valid(raw["rate"]), raw["rate_date"], raw["fetched_at"], raw["source"],
                           raw["quality"], tuple(raw.get("issues", ())))
        try:
            first, second = leg(origin), leg(destination)
        except (ValueError, TypeError, KeyError):
            return FXQuote(None, None, stamp, "unavailable", "unavailable", ("FX_UNKNOWN",))
        observations = [q for q in (first, second) if q.rate_date]
        source = observations[0].source if len(observations) == 1 else "provider_daily_cny_cross"
        issues = list(dict.fromkeys(issue for q in observations for issue in q.issues))
        if {origin, destination} & set(status.get("failed_currencies", ())):
            issues.append("FX_REFRESH_FAILED")
        expected_day = now.date() if now.hour >= 8 else now.date() - timedelta(days=1)
        if status.get("attempt_day", "") < expected_day.isoformat():
            issues.append("FX_DAILY_UPDATE_MISSED")
        if len({q.rate_date for q in observations}) > 1:
            issues.append("FX_CROSS_MIXED_SOURCE_DATES")
        try:
            rate = self._valid(first.rate / second.rate)
        except ValueError:
            return FXQuote(None, None, stamp, "unavailable", "unavailable", ("FX_UNKNOWN",))
        return FXQuote(rate, min(q.rate_date for q in observations),
                       min(q.fetched_at for q in observations), source, "stale" if issues else "current", tuple(issues))

    def refresh_daily(self, currencies, *, at=None):
        """The existing scheduler is the sole live-rate writer; readers do no Provider I/O."""
        path = self._daily_path() if self._daily_path else None
        if path is None:
            raise RuntimeError("FX_DAILY_CACHE_NOT_CONFIGURED")
        at = at or datetime.now(timezone.utc)
        day = at.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        # Existing private runtime directory. flock also guards overlapping workers.
        with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = self._read_daily(path)
            if previous.get("attempt_day") == day:
                return previous
            stamp = at.isoformat()
            rates = dict(previous["rates"])
            failed = []
            for currency in sorted(set(currencies) - {"CNY", "USDT"}):
                try:
                    rate, actual = self._provider.fetch_rate(currency, "CNY", "latest")
                    source = getattr(self._provider, "source_for", lambda *_: "provider")(currency, "CNY")
                    quote = self._provider_quote(rate, actual, "latest", stamp, source)
                    if actual < rates.get(currency, {}).get("rate_date", ""):
                        raise ValueError("FX_PROVIDER_DATE_REGRESSED")
                    rates[currency] = {**quote.to_dict(), "issues": list(quote.issues)}
                except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                    failed.append(currency)
            result = {"schema": 1, "attempt_day": day, "attempted_at": stamp, "rates": rates,
                      "failed_currencies": failed}
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as handle:
                staged = Path(handle.name)
                try:
                    json.dump(result, handle, sort_keys=True, allow_nan=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.replace(staged, path)
                finally:
                    staged.unlink(missing_ok=True)
            return result

    def _provider_quote(self, rate, actual, requested, stamp, source):
        actual_date = calendar_date.fromisoformat(actual)
        today = calendar_date.today()
        if actual_date > today:
            raise ValueError("FX_FUTURE_DATE")
        quality = "historical" if requested != "latest" else "current" if fx_date_is_current(actual, today) else "stale"
        return FXQuote(self._valid(rate), actual, stamp, source, quality,
                       ("FX_STALE",) if quality == "stale" else ())


def configured_daily_path():
    if path := os.environ.get("WEALTHPILOT_FX_DAILY_CACHE"):
        return Path(path)
    if contract := os.environ.get("WEALTHPILOT_SQLITE_CONTRACT"):
        return Path(contract).parent.parent / "run" / "fx-daily.json"
    return None


def refresh_configured_rates():
    from app.database import get_session
    from app.models import Position, WealthItem
    from backend.utils.symbol import position_security_identity

    with get_session() as session:
        currencies = ({row[0] for row in session.query(Position.currency).distinct()}
                      | {row[0] for row in session.query(Position.original_currency).distinct()}
                      | {row[0] for row in session.query(WealthItem.currency).distinct()})
        # Native Stock Connect rows store CNY valuation even though the listing trades in HKD.
        native = session.query(Position.symbol, Position.original_currency, Position.currency).filter(
            Position.broker == "guojin", Position.broker_security_type == "QNX_NATIVE_POSITION").distinct()
        for symbol, original, currency in native:
            _, listing_currency = position_security_identity(symbol, "guojin", "QNX_NATIVE_POSITION",
                                                             original or currency)
            currencies.add(listing_currency)
    # USD also covers the existing explicit USDT/USD account valuation convention.
    result = fx_service.refresh_daily({"USD", *(c for c in currencies if isinstance(c, str) and c.isalpha())})
    logger.info("FX daily attempt=%s failed=%s", result["attempt_day"], result["failed_currencies"])


fx_service = FXService(daily_path=configured_daily_path)


_valuation_rates = ContextVar("wealthpilot_valuation_rates", default=None)


@contextmanager
def use_daily_valuation():
    """Pin one rates version for a current response or a new frozen view."""
    path = configured_daily_path()
    if path is None or _valuation_rates.get() is not None:
        yield
        return
    token = _valuation_rates.set(fx_service._read_daily(path))
    try:
        yield
    finally:
        _valuation_rates.reset(token)


def projected_valuation(stored_value, native_value, currency, stored_rate):
    """Project only amounts with a coherent stored native/CNY value pair."""
    if _valuation_rates.get() is None or not currency or currency == "CNY":
        return stored_value, None
    try:
        native = float(native_value)
        stored = float(stored_value)
        if not (math.isfinite(native) and math.isfinite(stored)
                and math.isclose(native * FXService._valid(stored_rate), stored, rel_tol=1e-8, abs_tol=0.02)):
            return stored_value, None
    except (ValueError, TypeError, OverflowError):
        return stored_value, None
    # USDT parity is the existing Binance-account valuation convention.
    if currency == "USDT":
        return stored_value, None
    quote = fx_service.get_quote(currency)
    if quote.rate is None:
        return stored_value, None
    projected = native * quote.rate
    return (projected, quote) if math.isfinite(projected) else (stored_value, None)


@contextmanager
def use_stored_valuation():
    """Preserve the legacy stored-amount basis for unresolved linked aggregates."""
    token = _valuation_rates.set(None)
    try:
        yield
    finally:
        _valuation_rates.reset(token)
