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
    from backend.services import wealth_service, portfolio_service
    from app.database import get_session
    from app.models import Position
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
            unsettled = pending_accounts(session,portfolio_id)
            rows = session.query(Position).filter_by(portfolio_id=portfolio_id, segment="投资").all()
            all_rows = session.query(Position).filter_by(portfolio_id=portfolio_id).all()
            requested = internal.get("owners", [])
            owners = {(p.broker, p.broker_account_id, p.sync_source) for p in rows if p.broker and p.broker_account_id}
            owners.update((o["broker"], o["account"], "api") for o in requested if o["account"])
            owners.update((broker,account,"api") for broker,account in unsettled if account)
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
            verified_class = {k:getattr(row,k) for k in ('economic_asset_class', 'classification_source',
                'classification_verification_status','classification_version')}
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
    """Add current reference values to a new U1 without replacing broker facts."""
    from math import isfinite

    from app.asset_views import _stored_fx_current
    from backend.services.market_data.quote_service import market_quotes, quote_symbol

    quality = view["data_quality"]
    groups = {}
    for row in quality["security_inputs"]:
        if row.get("vehicle_type") not in {"COMMON_STOCK", "STOCK", "EQUITY", "ETF", "ADR"}:
            continue
        if not row.get("account_ref"):
            continue
        try:
            symbol, _ = quote_symbol(row.get("security_symbol") or row.get("symbol") or "")
        except ValueError:
            continue
        groups.setdefault(symbol, []).append(row)
    if not groups:
        return
    # One allocation-sized batch, with the existing quote budget and provider admission.
    def exposure(symbol):
        return sum(abs(row["market_value_cny"]) for row in groups[symbol]
                   if isinstance(row.get("market_value_cny"), (int, float)) and isfinite(row["market_value_cny"]))
    symbols = sorted(groups, key=lambda symbol: (-exposure(symbol), symbol))[:20]
    result = market_quotes(symbols, allow_network=True)
    quotes = result["quotes"]
    observed = now()
    refs = {}
    for quote in quotes:
        if quote["status"] != "AVAILABLE" or quote.get("freshness") not in {"REALTIME", "DELAYED", "RECENT_CLOSE"}:
            continue
        stamp = quote.get("quote_time")
        if not stamp and quote.get("freshness") == "RECENT_CLOSE":
            stamp = quote.get("trading_date")
        price = quote.get("price")
        if not stamp or not isinstance(price, (int, float)) or not isfinite(price) or price <= 0:
            continue
        for row in groups[quote["symbol"]]:
            currency = row.get("security_currency") or row.get("original_currency") or row.get("currency")
            stored_fx_currency = row.get("original_currency") or row.get("currency")
            if (not currency or currency != quote.get("currency") or currency != stored_fx_currency
                    or not _stored_fx_current(row, observed)):
                continue
            quantity = row.get("quantity")
            if not isinstance(quantity, (int, float)) or not isfinite(quantity):
                continue
            rate = 1 if currency == "CNY" else row["fx_rate_to_cny"]
            converted = quantity * price * float(rate)
            if isfinite(converted):
                refs[row["id"]] = dict(reference_value_cny=converted, price=price, currency=currency,
                    price_as_of=stamp, source=quote["provider"], fetched_at=quote.get("fetched_at"),
                    time_precision=quote.get("time_precision"), price_type=quote["price_type"],
                    freshness=quote["freshness"], fx_rate_date=row.get("fx_rate_date"),
                    original_value_basis="FROZEN_QUANTITY")
    for row in (*quality["security_inputs"], *quality["investable_security_inputs"],
                *view["views"]["get_investment_details"]["items"]):
        if row["id"] in refs:
            row["market_valuation"] = refs[row["id"]]
    quality["market_valuation_coverage"] = dict(requested_symbols=len(symbols), eligible_symbols=len(groups),
        valued_rows=len(refs), observed_at=observed.isoformat(), scope="REFERENCE_ONLY",
        status="AVAILABLE" if set(refs) == {row["id"] for rows in groups.values() for row in rows}
        else "PARTIAL" if refs else "UNAVAILABLE")
