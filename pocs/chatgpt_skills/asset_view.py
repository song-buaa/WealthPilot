"""Capture original service results on one frozen DB in the existing RO worker."""
from datetime import date, datetime
import json

from app.asset_views import VERSION, PIPELINE, now


def time_quality(value, max_age, *, daily=False):
    try:
        if len(value) == 10:
            age = (date.today()-date.fromisoformat(value)).days
            return ("current" if 0 <= age <= 1 else "stale") if daily else "unknown"
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return "unknown"
        age = (now()-stamp).total_seconds()
        return "current" if 0 <= age <= max_age else "stale"
    except (TypeError, ValueError):
        return "unknown"


def capture(path, portfolio_id, internal, *, synthetic=False):
    from pocs.chatgpt_skills.analysis import readonly_business_database
    from pocs.chatgpt_skills.reader import read_details, account_ref
    from pocs.poc02_wealth_mcp.reader import read_overview
    from backend.services.instruments.issuers import exposure
    from backend.services.instruments.classification import inventory_classification
    from backend.services import wealth_service, portfolio_service
    from app.database import get_session
    from app.models import Position, WealthItem
    from services.broker_sync.models import PositionSnapshotRun
    from app.sync_status import _public_quality, public_sync_attempt
    from services.broker_sync.repository import publication_status
    from app.fx_service import use_daily_valuation
    with use_daily_valuation(), readonly_business_database(path):
        overview = read_overview(path, portfolio_id)
        overview["synthetic"] = synthetic
        details = read_details(path, portfolio_id, "get_investment_details", {}, synthetic=synthetic)
        manual = read_details(path, portfolio_id, "get_manual_wealth_items", {}, synthetic=synthetic)
        wealth = wealth_service.get_summary(portfolio_id, record_snapshot=False, include_cashflow=False)
        totals = wealth_service._current_totals(portfolio_id)
        positions = portfolio_service.get_positions(portfolio_id)
        companies = exposure(details["items"])
        issues = set(overview["issues"] + details["issues"] + manual["issues"])
        issues.update(internal.get("prepare_issues", []))
        accounts = []
        investable_accounts = []
        with get_session() as session:
            from app.fill_sync import pending_accounts
            banks = session.query(WealthItem).filter_by(portfolio_id=portfolio_id, kind="ASSET", item_type="bank_cash")
            internal = {**internal, "registered_bank_identities": {
                f"wealth:{item.id}": wealth_service.registered_bank_identity(item) for item in banks
            }}
            unsettled = pending_accounts(session,portfolio_id)
            rows = session.query(Position).filter_by(portfolio_id=portfolio_id, segment="投资").all()
            all_rows = session.query(Position).filter_by(portfolio_id=portfolio_id).all()
            requested = internal.get("owners", [])
            owners = {(p.broker, p.broker_account_id, p.sync_source) for p in rows if p.broker and p.broker_account_id}
            owners.update((o["broker"], o["account"], "api") for o in requested if o["account"])
            owners.update((broker,account,"api") for broker,account in unsettled if account)
            from app.sync_status import guojin_cash_gaps
            owners.update(("guojin", account, "api") for account in guojin_cash_gaps(session.connection(), portfolio_id))
            investment_owners = set(owners)
            owners.update((p.broker,p.broker_account_id,p.sync_source) for p in all_rows if p.broker and p.broker_account_id)
            investment_issues = issues
            for broker, account, source in sorted(owners, key=str):
                # Preserve the original investment analysis quality scope.
                # B2 receives the complete same-DB inventory separately.
                issues = investment_issues if (broker,account,source) in investment_owners else set()
                runs = session.query(PositionSnapshotRun).filter_by(portfolio_id=portfolio_id,
                    broker=broker, account_id=account, sync_source=source).order_by(PositionSnapshotRun.id.desc()).all()
                latest = runs[0] if runs else None
                good = next((r for r in runs if r.status == "success"), None)
                quality = _public_quality(good)
                sample = next((p for p in rows if p.broker == broker and p.broker_account_id == account), None)
                if sample is None:
                    sample = next((p for p in all_rows if p.broker == broker and p.broker_account_id == account), None)
                if sample is not None:
                    ref = account_ref(portfolio_id, sample)
                elif broker == "guojin":
                    from types import SimpleNamespace
                    ref = account_ref(portfolio_id, SimpleNamespace(broker=broker, broker_account_id=account,
                                                                   platform="国金证券"))
                else:
                    import hashlib
                    ref = "account_" + hashlib.sha256(repr((portfolio_id,broker,account)).encode()).hexdigest()[:20]
                entry = dict(account_ref=ref, broker=broker,
                    **public_sync_attempt(latest),
                    last_good_run_id=good.id if good else None,
                    last_good_quality=quality["quality"],
                    account_synced_at=good.finished_at.isoformat() if good and good.finished_at else None,
                    **quality)
                if entry["account_synced_at"]:
                    from datetime import timezone
                    stamp = good.finished_at
                    entry["account_synced_at"] = (stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp).isoformat()
                entry["fill_sync_pending"] = (broker,account) in unsettled
                if entry["fill_sync_pending"]:
                    issues.add("FILL_SYNC_PENDING_OR_UNVERIFIED")
                # Recheck the actual frozen input, not a pre-Backup observation.
                entry["publication_status"] = publication_status(session, good)
                if entry["publication_status"] != "matched":
                    issues.add("SYNC_PUBLICATION_"+entry["publication_status"].upper())
                investable_accounts.append(entry)
                if (broker,account,source) in investment_owners:
                    accounts.append(entry)
                issues.update(quality.get("issues") or [])
                if not good:
                    issues.add("NO_SUCCESSFUL_SYNC")
                if latest and latest.status != "success":
                    issues.add("LATEST_POSITION_SYNC_FAILED" if latest.status == "failed" else "SYNC_IN_PROGRESS")
                if good and good.finished_at:
                    from datetime import timezone, datetime
                    stamp = good.finished_at.replace(tzinfo=timezone.utc) if good.finished_at.tzinfo is None else good.finished_at
                    if not 0 <= (now()-stamp).total_seconds() <= 300:
                        issues.add("STALE_ACCOUNT_SYNC")
                # Source reading time is not the security price/valuation time.
                scoped_rows = rows if (broker,account,source) in investment_owners else all_rows
                owned = [p for p in scoped_rows if p.broker == broker and p.broker_account_id == account]
                entry['time_quality'] = {name:time_quality(quality.get(name), limit, daily=(name=='price_as_of'))
                    for name,limit in [('positions_as_of',300),('cash_as_of',300),('price_as_of',86400)]}
                for relevant,name,code in [(any(p.vehicle_type!='CASH' for p in owned),'positions_as_of','POSITION_TIME'),
                        (any(p.vehicle_type=='CASH' for p in owned),'cash_as_of','CASH_TIME')]:
                    if relevant and entry['time_quality'][name]!='current':
                        issues.add(code+'_'+entry['time_quality'][name].upper())
                if quality.get("quality") != "current":
                    issues.add("SOURCE_QUALITY_PARTIAL")
            issues = investment_issues
            if any(not o["account"] for o in requested):
                issues.add("SYNC_ACCOUNT_UNCONFIGURED")
            for row in rows:
                if row.economic_asset_class in (None, "UNKNOWN"):
                    issues.add("UNCLASSIFIED_HOLDINGS")
        if companies["unmapped_direct_holdings"]:
            issues.add("ISSUER_MAPPING_INCOMPLETE")
        for item in manual["items"]:
            if item["already_investment_accounted"]:
                issues.add("PENSION_HOLDING_LINK_UNVERIFIED")
            if item["currency"] != "CNY":
                from app.fx_service import fx_observation_date_valid
                if not fx_observation_date_valid(item["fx_rate_date"]):
                    issues.add("MANUAL_FX_UNVERIFIED")
        by_ref = {a["account_ref"]:a for a in accounts}
        security_inputs = []
        for item in details["items"]:
            a = by_ref.get(item["account_ref"], {})
            security_inputs.append({**{k:item.get(k) for k in ("id","symbol","ticker","account_ref","security_symbol","broker","broker_security_type",
                "vehicle_type","economic_asset_class","market_value_cny","currency","original_currency","security_currency","fx_rate_date","fx_rate_to_cny",
                "quantity","current_price","price_basis","segment","valuation_fx","stored_market_value_cny")},
                "fx_quality":(item.get("valuation_fx") or (a.get("fx") or {}).get(item.get("original_currency") or item.get("currency"),{})).get("quality","unverified"),
                **{k:a.get(k) for k in ("positions_as_of","cash_as_of","price_as_of","price_time_basis","time_evidence")},
                **({"price_as_of": (a.get("asset_price_times") or {}).get(item.get("symbol"), {}).get("price_as_of"),
                    "price_time_basis": (a.get("asset_price_times") or {}).get(item.get("symbol"), {}).get("price_time_basis")}
                   if item.get("broker") == "binance" and isinstance(a.get("asset_price_times"), dict) else {})})
        quality = dict(status="partial" if issues else "ok", issues=sorted(issues), policy_version="d1.1",
            can_propose_rebalance=not issues, accounts=accounts,
            security_inputs=security_inputs,
            manual_inputs=[{k:item[k] for k in ('id','source_type','sync_mode','value_as_of','last_verified_at',
                'included_in_net_worth','already_investment_accounted')} for item in manual['items']],
            time_contract="account_synced_at / positions_as_of / cash_as_of / price_as_of / fx.rate_date / manual.value_as_of are distinct; captured_at is not a source date")
        # Original Portfolio values, not a second asset store. This superset is
        # only consumed by B2; legacy PEER/security_inputs retain their scope.
        inventory_by_ref = {a['account_ref']:a for a in investable_accounts}
        values_by_id = {p['id']:p for p in positions['items']}
        original_inputs = {p['id']:p for p in security_inputs}
        inventory = []
        for row in all_rows:
            verified_class = inventory_classification(row)
            if row.id in original_inputs:
                inventory.append({**original_inputs[row.id], **verified_class})
                continue
            item = values_by_id[row.id]
            ref = account_ref(portfolio_id,row)
            a = inventory_by_ref.get(ref,{})
            inventory.append({**item, **verified_class, 'account_ref':ref,
                'fx_quality':(item.get('valuation_fx') or (a.get('fx') or {}).get(item.get('original_currency') or item.get('currency'),{})).get('quality','unverified'),
                **{k:a.get(k) for k in ('positions_as_of','cash_as_of','price_as_of','price_time_basis','time_evidence')}})
        quality.update(investable_security_inputs=inventory, investable_accounts=investable_accounts)
        result = dict(schema_version=VERSION, pipeline=PIPELINE, state="ready", portfolio_id=portfolio_id,
            captured_at=internal.get("frozen_at",now().isoformat()), data_quality=quality, issuer_exposure=companies,
            views=dict(get_wealth_overview=overview, get_manual_wealth_items=manual,
                       get_investment_details=details, wealth_summary=wealth,
                       portfolio_summary=details["portfolio_summary"], positions=positions),
            totals={k:totals[k] for k in ("total_assets", "total_liabilities", "net_worth", "investment_assets",
                 "investment_profit_loss", "non_investment_assets", "pension_benefit_value")}, internal=internal)
        from app.asset_views import qualify_view
        qualify_view(result, at=now())
        return result

def attach_market_valuations(view):
    """Add reference valuations and measure coverage on the original CNY basis."""
    from collections import Counter, defaultdict
    from decimal import Decimal
    from math import isfinite

    from app.asset_views import _stored_fx_current
    from app.fx_service import configured_daily_path, fx_observation_date_valid, fx_service
    from backend.services.market_data.quote_service import market_quotes, quote_symbol
    from backend.utils.symbol import parse_symbol, position_security_identity

    def finite(value):
        return type(value) in (int, float) and isfinite(value)

    def original_exposure(row):
        stored = row.get("stored_market_value_cny")
        value = row.get("market_value_cny") if stored is None else stored
        return abs(Decimal(str(value))) if finite(value) else None

    quality = view["data_quality"]
    supported = defaultdict(list)
    eligible, reasons, refs = {}, {}, {}
    for row in quality["security_inputs"]:
        if row.get("vehicle_type") not in {"COMMON_STOCK", "STOCK", "EQUITY", "ETF", "ADR", "ETN", "REIT"}:
            continue
        if not row.get("account_ref"):
            continue
        holding = row.get("symbol")
        identity = row.get("security_symbol") or holding
        rid = row["id"]
        eligible[rid] = (identity or holding or f"unknown:{rid}", original_exposure(row))
        native = row.get("broker") == "guojin" and row.get("broker_security_type") == "QNX_NATIVE_POSITION"
        if native:
            security, currency = position_security_identity(holding, row.get("broker"),
                row.get("broker_security_type"), row.get("original_currency") or row.get("currency"))
            if security != identity or currency != row.get("security_currency"):
                reasons[rid] = "SECURITY_IDENTITY_UNVERIFIED"
                continue
        market = None
        try:
            _, market = parse_symbol(identity or "")
            symbol, _ = quote_symbol(identity or "")
        except (ValueError, AttributeError):
            reasons[rid] = "MARKET_UNSUPPORTED" if market in {"SH", "SZ", "CN"} else "SECURITY_IDENTITY_UNVERIFIED"
            continue
        eligible[rid] = (symbol, eligible[rid][1])
        supported[symbol].append(row)

    def exposure(symbol):
        return sum((eligible[row["id"]][1] or Decimal(0)) for row in supported[symbol])

    symbols = sorted(supported, key=lambda symbol: (-exposure(symbol), symbol))[:20]
    try:
        quotes = {row.get("symbol"): row for row in market_quotes(symbols, allow_network=True)["quotes"]} if symbols else {}
    except (OSError, ValueError, RuntimeError, ImportError):
        quotes = {}
    observed = now()
    admitted = set()
    hkd = fx_service.get_quote("HKD") if "HKD" in {
        row.get("security_currency") for rows in supported.values() for row in rows if row.get("broker") == "guojin"
    } and configured_daily_path() is not None else None
    for symbol, rows in supported.items():
        quote = quotes.get(symbol, {})
        stamp = quote.get("quote_time") or (quote.get("trading_date") if quote.get("freshness") == "RECENT_CLOSE" else None)
        price = quote.get("price")
        qualified = (quote.get("status") == "AVAILABLE" and quote.get("freshness") in {"REALTIME", "DELAYED", "RECENT_CLOSE"}
                     and stamp and finite(price) and price > 0)
        for row in rows:
            rid = row["id"]
            if not qualified:
                reasons[rid] = "REQUEST_LIMIT" if symbol not in symbols else "SOURCE_NO_QUALIFIED_QUOTE"
                continue
            currency = row.get("security_currency") or row.get("original_currency") or row.get("currency")
            original = row.get("original_currency") or row.get("currency")
            if not currency or currency != quote.get("currency"):
                reasons[rid] = "QUOTE_CURRENCY_MISMATCH"
                continue
            admitted.add(symbol)
            cross = (currency == "HKD" and original == "CNY" and row.get("broker") == "guojin"
                     and row.get("broker_security_type") == "QNX_NATIVE_POSITION" and row.get("symbol") != symbol
                     and row.get("price_basis") == "BROKER_CNY_VALUE_PER_UNIT")
            if currency != original and not cross:
                reasons[rid] = "VALUATION_CURRENCY_UNVERIFIED"
                continue
            if cross:
                if (hkd is None or not finite(hkd.rate) or hkd.rate <= 0
                        or hkd.quality not in {"current", "stale"} or not hkd.source.startswith("provider")
                        or not fx_observation_date_valid(hkd.rate_date, observed.date())):
                    reasons[rid] = "FX_UNAVAILABLE"
                    continue
                rate, fx_date = hkd.rate, hkd.rate_date
            elif not _stored_fx_current(row, observed):
                reasons[rid] = "FX_UNAVAILABLE"
                continue
            else:
                rate, fx_date = (1 if currency == "CNY" else row["fx_rate_to_cny"]), row.get("fx_rate_date")
            quantity = row.get("quantity")
            if not finite(quantity):
                reasons[rid] = "QUANTITY_UNVERIFIED"
                continue
            converted = quantity * price * float(rate)
            if not isfinite(converted):
                reasons[rid] = "VALUATION_INVALID"
                continue
            refs[rid] = dict(reference_value_cny=converted, price=price, currency=currency,
                price_as_of=stamp, source=quote["provider"], fetched_at=quote.get("fetched_at"),
                time_precision=quote.get("time_precision"), price_type=quote["price_type"],
                freshness=quote["freshness"], fx_rate_date=fx_date, fx_rate_to_cny=rate,
                original_value_basis="FROZEN_QUANTITY",
                **({"valuation_fx": hkd.to_dict(), "broker_valuation_currency": original,
                    "broker_market_value_cny": row.get("market_value_cny"),
                    "broker_current_price": row.get("current_price")} if cross else {}))

    for row in (*quality["security_inputs"], *quality["investable_security_inputs"],
                *view["views"]["get_investment_details"]["items"]):
        if row["id"] in refs:
            row["market_valuation"] = refs[row["id"]]
    covered = sum((amount or Decimal(0) for rid, (_, amount) in eligible.items() if rid in refs), Decimal(0))
    uncovered = sum((amount or Decimal(0) for rid, (_, amount) in eligible.items() if rid not in refs), Decimal(0))
    unknown_amounts = sum(amount is None for _, amount in eligible.values())
    quality["market_valuation_coverage"] = dict(
        eligible_symbols=len({symbol for symbol, _ in eligible.values()}), requested_symbols=len(symbols),
        qualified_quote_symbols=len(admitted), valued_symbols=len({eligible[rid][0] for rid in refs}),
        valued_rows=len(refs), eligible_rows=len(eligible), observed_at=observed.isoformat(), scope="REFERENCE_ONLY",
        covered_original_value_cny=float(covered), uncovered_original_value_cny=float(uncovered),
        original_value_basis="GROSS_FROZEN_BROKER_CNY", original_value_unknown_rows=unknown_amounts,
        value_coverage_ratio=float(covered / (covered + uncovered)) if covered + uncovered and not unknown_amounts else None,
        uncovered_rows_by_reason=dict(Counter(reasons.values())),
        crypto_scope="EXCLUDED_USE_EXISTING_NATIVE_SPOT_VALUATION",
        status="AVAILABLE" if refs and len(refs) == len(eligible) else "PARTIAL" if refs else "UNAVAILABLE")
