"""Conditional opening inventory from the bound observation, never a policy receipt."""

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from backend.services.portfolio_history import daily_state as daily
from backend.services.investment_policy.contracts import REGISTERED_LIQUID_ASSETS

from backend.services.action.ownership import stored_account_ref
from backend.services.broker_sync.position_upsert_service import BROKER_TO_PLATFORM, _closed_wallet_zero
from .render import minor


def _require(ok):
    if not ok:
        raise ValueError("ANNUAL_REFERENCE_UNVERIFIED")


def _value(raw):
    _require(isinstance(raw, (Decimal, int, float, str)) and not isinstance(raw, bool))
    number = Decimal(str(raw))
    _require(number.is_finite())
    return number


def _book(conn, pid, owner, captured):
    """Only the exact successful publication bound to B1, never today's positions."""
    source = owner["source_ref"]
    run_id = int(source.removeprefix("position-sync-run:"))
    _require(run_id>0 and source == f"position-sync-run:{run_id}")
    row = conn.execute(
        """SELECT broker,account_id,finished_at,position_count,context_json
                           FROM position_snapshot_runs WHERE id=? AND portfolio_id=? AND status='success'""",
        (run_id, pid),
    ).fetchone()
    _require(row and row[1] and row[2] and daily._instant(owner["account_synced_at"]) <= captured)
    broker, account, finished, expected, raw = row
    published = datetime.fromisoformat(finished)
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    _require(
        published == daily._instant(owner["account_synced_at"])
        and timedelta(0) <= captured - published <= timedelta(hours=36)
    )
    claimed = SimpleNamespace(broker=broker, broker_account_id=account, platform=BROKER_TO_PLATFORM[broker])
    _require(stored_account_ref(pid, claimed) == owner["account_ref"])
    snaps = conn.execute(
        """SELECT symbol, quantity, current_price, market_value, currency
                            FROM position_snapshots WHERE run_id=? AND broker=? AND account_id=?""",
        (run_id, broker, account),
    ).fetchall()
    marks = {row[0]: row[1:] for row in snaps}
    _require(len(marks) == len(snaps) == expected and marks)
    return broker, marks, json.loads(raw or "{}")


def _value_inventory(rows, marks, meta, broker, day):
    _require(bool(marks))
    by_symbol = {r["symbol"]: r for r in rows}
    _require(len(rows) == len(by_symbol) and set(marks) <= by_symbol.keys())
    removed = by_symbol.keys() - marks.keys()
    if broker == "binance":
        book = meta["binance_valuation"]
        _require(
            book["status"] == "RECONCILED"
            and book["positions_counted_once"] is True
            and book["price_complete"] is True
            and meta["complete"] is True
            and meta["unvalued_assets"] == []
            and book["scope_completeness"] == "REGISTERED_WALLETS_RECONCILED"
            and meta["outside_scope"] == []
        )
        remaining = {asset for asset, leg in book["assets"].items() if _value(leg["quantity"])}
        for sym in removed:
            _require(_closed_wallet_zero(meta, sym, by_symbol[sym]["broker_security_type"]))
    else:
        _require(not removed)
    amount = Decimal(0)
    for symbol, (quantity, price, native, currency) in marks.items():
        row = by_symbol[symbol]
        qty, rate, value = _value(quantity), _value(row["fx_rate_to_cny"]), _value(row["market_value_cny"])
        _require(
            row["currency"] == currency
            and row["broker"] == broker
            and rate > 0
            and row["segment"] == "投资"
            and _value(row["quantity"]) == qty
            and _value(row["current_price"]) == _value(price)
            and abs(_value(native) * rate - value) < Decimal("0.02")
        )
        if qty:
            _require(_value(price) > 0 and abs(qty * _value(price) - _value(native)) < Decimal("0.02"))
        else:
            _require(_value(native) == 0 and value == 0)
        if currency != "CNY":
            _require(daily._before(row["valuation_fx"]["fetched_at"], daily.boundary(day)))
            _require(row["fx_quality"] == "current" and date.fromisoformat(row["fx_rate_date"]) < day)
        if broker == "binance" and symbol != "CASH-USD:US":
            _require(qty and symbol == symbol.partition(":")[0] + ":CRYPTO" and currency == "USDT")
            asset = symbol.partition(":")[0]
            _require(asset in remaining)
            remaining.remove(asset)
            leg = book["assets"][asset]
            _require(
                leg["source_status"] == "RECONCILED"
                and _value(leg["quantity"]) == qty
                and sum(_value(leg[k]) for k in ("spot_quantity", "earn_quantity", "um_equity")) == qty
            )
        if row.get("price_as_of"):
            _require(daily._before(row["price_as_of"], daily.boundary(day)))
        if broker == "binance" and symbol == "CASH-USD:US":
            _require(qty == 0 and _value(native) == 0 and value == 0)
        amount += value
    if broker == "binance":
        _require(not remaining)
    return amount


def _deposit(item, fact, day):
    amount = _value(fact["boundary_cny_amount"])
    _require(
        item["item_type"] == "bank_cash"
        and item["kind"].lower() == "asset"
        and item["included_in_net_worth"]
        and not item["already_investment_accounted"]
        and amount >= 0
        and amount == _value(item["current_value"])
        and fact["boundary_quality"] in ("ESTIMATE", "VERIFIED")
        and daily._before(item["bank_balance"]["confirmed_at"], daily.boundary(day))
    )
    if item["currency"] != "CNY":
        components = item["bank_balance"]["components"]
        _require(
            item["currency"] == "MULTI"
            and components
            and len({k["ref"] for k in components}) == len(components)
        )
        for leg in components:
            _require(_value(leg["amount"]) >= 0 and _value(leg["cny_amount"]) >= 0)
            if leg["currency"] == "CNY":
                _require(_value(leg["amount"]) == _value(leg["cny_amount"]))
            elif _value(leg["amount"]) == 0:
                _require(_value(leg["cny_amount"]) == 0)
            if leg["currency"] != "CNY" and _value(leg["amount"]):
                fx = leg["fx"]
                _require(
                    date.fromisoformat(fx["rate_date"]) < day
                    and _value(fx["rate"]) > 0
                    and daily._before(fx["fetched_at"], daily.boundary(day))
                    and minor(_value(leg["amount"]) * _value(fx["rate"])) == minor(leg["cny_amount"])
                )
        _require(sum(_value(leg["cny_amount"]) for leg in components) == amount)
    return amount


def _opening(conn, frozen, receipt, payload, day):
    """Independently reconcile only registered liquid rows; preserve the original U1."""
    pid = frozen["portfolio_id"]
    q = frozen["data_quality"]
    securities = q.get("investable_security_inputs") or q["security_inputs"]
    accounts = q.get("investable_accounts") or q["accounts"]
    owners = {a["account_ref"]: a for a in accounts}
    _require(
        frozen["portfolio_id"] == receipt.policy_assets.portfolio_id
        and receipt.policy_assets.snapshot_id == frozen["snapshot_id"]
    )
    _require(len(owners) == len(accounts) == len(set(daily.BROKERS.values())))
    by_ref = {f"position:{r['id']}": r for r in securities}
    _require(len(by_ref) == len(securities))
    manual = frozen["views"]["get_manual_wealth_items"]["items"]
    by_ref.update({f"wealth:{m['id']}": m for m in manual})
    scope = frozen["internal"]["registered_bank_scope"]
    _require(scope["portfolio_id"] == pid and scope["snapshot_id"] == frozen["snapshot_id"])
    facts = {it["source_ref"]: it for it in frozen["annual_registered_wealth"]["items"]}
    _require(
        receipt.policy_assets.denominator_basis == REGISTERED_LIQUID_ASSETS
        and receipt.policy_assets.deduplication_verified
        and receipt.policy_assets.pension_exclusion_verified
    )
    eligible = {a.source_ref: a for a in receipt.assets if a.state != "EXCLUDED"}
    _require(
        len(eligible) == sum(a.state != "EXCLUDED" for a in receipt.assets)
        and all(a.reason in {"PENSION", "HOUSING_FUND"} for a in receipt.assets if a.state == "EXCLUDED")
    )
    seen = set()
    components = []
    total = Decimal(0)
    observed = daily._instant(frozen["captured_at"])
    _require(observed and daily.boundary(day) <= observed < daily.boundary(day) + timedelta(hours=1))
    sources = payload["sources"]
    _require(
        len(sources) == len(daily.SOURCES) and {side["source"] for side in sources} == set(daily.SOURCES)
    )
    for side in sources:
        source = side["source"]
        (anchor,) = side["accounts"]
        if source in daily.BANK_ITEMS:
            (item_id,) = daily.BANK_ITEMS[source]
            key = f"wealth:{item_id}"
            _require(
                key == anchor["source_ref"]
                and key not in seen
                and scope["dispositions"][key]["evidence_refs"]
            )
            amount = _deposit(by_ref[key], facts[key], day)
            _require(
                eligible[key].amount_cny == amount
                and eligible[key].reason
                in {"LIVING_CASH", "EMERGENCY_RESERVE", "DEBT_RESERVE", "FREE_INVESTMENT"}
            )
            seen.add(key)
        else:
            ref = anchor["account_ref"]
            owner = owners.pop(ref)
            _require(
                owner["complete"] is True
                and not owner.get("fill_sync_pending")
                and owner["publication_status"] == "matched"
                and not owner.get("unvalued_assets")
                and f"position-sync-run:{owner['last_good_run_id']}" == anchor["source_ref"]
            )
            broker, marks, meta = _book(conn, pid, anchor, observed)
            _require(
                daily.BROKERS[broker] == source
                and owner["broker"] == broker
                and len(marks) == owner["row_count"]
            )
            refs = {
                k for k, v in by_ref.items() if k.startswith("position:") and v.get("account_ref") == ref
            }
            _require(
                len(refs) == len(anchor["components"])
                and refs == {x["component_ref"] for x in anchor["components"]}
                and not refs.intersection(seen)
                and all(eligible[k].reason == "FREE_INVESTMENT" for k in refs)
            )
            rows = [by_ref[k] for k in sorted(refs)]
            amount = _value_inventory(rows, marks, meta, broker, day)
            seen.update(refs)
        total += amount
        components.append(dict(source=source, amount_cny_minor=minor(amount)))
    _require(not owners and seen == set(eligible) and total > 0)
    book = sum(_value(a.amount_cny) for a in eligible.values())
    # Keep the displayed gap relative to the untouched observation.
    _require(
        abs(
            book
            - _value(frozen["totals"]["investment_assets"])
            - sum(
                _value(facts[f"wealth:{i}"]["boundary_cny_amount"])
                for ids in daily.BANK_ITEMS.values()
                for i in ids
            )
        )
        < Decimal("0.01")
    )
    _require(minor(total) == sum(row["amount_cny_minor"] for row in components))
    return dict(
        reference_amount_cny_minor=minor(total),
        reference_components=components,
        reference_basis="年初同一冻结六户登记流动资产条件估计（人民币），不含公积金及独立养老，不扣贷款与卡债。",
        reference_wealth_gap_cny_minor=minor(total) - minor(book),
        reference_limitations=[
            "按冻结绑定的成功批次核对数量、原币价格与汇率。完整钱包证明已退出且为零的旧行剔除，原观察与核心净资产保留。分项按分展示，合计按原精度取整。",
            "由各户最后成功的持仓及现金估算。IBKR 于零点后数秒返回，老虎缺精确业务时钟；国金沿人工数量估值，券商融资与未交收待核。",
            "Binance 观察晚间持仓，末次成功到日界仍有成交；USDT 按美元折算，活期只取底层，合约仅取净权益。未以日界后余额回填。",
            "银行沿用原确认与分币种参考，流水覆盖不完整。按住房、养老排除后的登记范围给出有条件年初值，仅作绩效跟踪起点，不能直接用作正式收益或策略分母。",
        ],
    )


def bound_scope(database, contract, pid, day, view):
    """Read the archived policy decision and the verified late wealth revision separately."""
    from app import asset_views
    from backend.services.investable_assets import project_investable_assets
    from backend.services.investment_policy.contracts import digest

    base = view.get("annual_report_scope") or {}
    if not (day == daily.ANNUAL_BOUNDARY_DAY and database and contract and base.get("revision") == 1):
        return {}
    with daily._reader(database, contract) as (conn, owner):
        _require(owner == pid)
        first = daily.read_boundary(conn, pid, day, revision=1)
        _require(first and first["evidence_sha256"] == base["evidence_sha256"])
        link = first["payload"]["reference"]
        _require(link.get("wealth_binding") == daily.ANNUAL_BINDING)
        _require(view["daily_wealth_annual_u1"] == {k: link[k] for k in ("u1_ref", "u1_payload_sha256")})

        def read(ref):
            (raw,) = conn.execute(
                "SELECT payload_json FROM wealth_snapshots WHERE id=? AND portfolio_id=?",
                (asset_views.snapshot_number(ref["u1_ref"]), pid),
            ).fetchone()
            return asset_views.decode(raw)

        frozen = read(link)
        _require(view["totals"] == frozen["totals"] and view["captured_at"] == frozen["captured_at"])
        extra = {
            "investment_anchor_revision": 1,
            "revision": 1,
            "evidence_sha256": first["evidence_sha256"],
            "reviewed_pensions": [],
        }
        if (
            base.get("policy_sha256")
            and base.get("denominator") == REGISTERED_LIQUID_ASSETS
            and base.get("qualified") is False
        ):
            try:
                receipt = project_investable_assets(
                    frozen,
                    portfolio_id=pid,
                    snapshot_id=link["u1_ref"],
                    snapshot_sha256=digest(frozen),
                    at=datetime.fromisoformat(frozen["captured_at"]),
                    denominator_basis=REGISTERED_LIQUID_ASSETS,
                )
                extra.update(_opening(conn, frozen, receipt, first["payload"], day))
            except (
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                IndexError,
                ArithmeticError,
                sqlite3.Error,
            ):
                extra.update(
                    reference_basis="原六户冻结、汇率或已发布行缺少独立勾稽",
                    reference_amount_cny_minor=None,
                )
        latest = daily.read_boundary(conn, pid, day)
        if latest["revision"] > 1:
            ref = latest["payload"]["reference"]
            _require(
                ref.get("investment_anchor_sha256") == first["evidence_sha256"]
                and ref.get("investment_anchor_revision") == "1"
            )
            revised = read(ref)
            _require(revised["views"] == frozen["views"] and revised["totals"] == frozen["totals"])
            extra.update(
                revision=latest["revision"],
                evidence_sha256=latest["evidence_sha256"],
                reviewed_pensions=_supplements(frozen, revised),
            )
            for reviewed in extra["reviewed_pensions"]:
                retained = reviewed.pop("retained")
                number = asset_views.snapshot_number(retained["u1_ref"])
                source_view = daily._annual_source_view(
                    conn,
                    pid,
                    number,
                    retained["u1_payload_sha256"],
                    daily._instant(retained["captured_at"]),
                )
                target = reviewed.pop("target_ref")
                (item,) = [
                    row
                    for row in source_view["views"]["get_manual_wealth_items"]["items"]
                    if f"wealth:{row['id']}" == target
                ]
                _require(
                    item["item_type"] == "basic_pension"
                    and not item["included_in_net_worth"]
                    and not item["already_investment_accounted"]
                    and item["currency"] == "CNY"
                    and minor(item["current_value"]) == reviewed["value"]
                    and item["value_as_of"] == reviewed["effective_at"]
                )
                reviewed["scope_row"] = {key: item.get(key) for key in (
                    "id", "kind", "item_type", "category", "included_in_net_worth",
                    "already_investment_accounted", "effective_included_in_net_worth")}
                reviewed["label"] = item["name"] + "（期后补登）"
        return extra


def _supplements(frozen, revised):
    old = {item["source_ref"]: item for item in frozen["annual_registered_wealth"]["items"]}
    updates = []
    for item in revised["annual_registered_wealth"]["items"]:
        key = item["source_ref"]
        if key in old:
            _require(old.pop(key) == item)
            continue
        _require(
            item["item_type"] == "basic_pension"
            and item["scope"] == "RETIREMENT"
            and item["boundary_quality"] == "ESTIMATE"
            and item["currency"] == "CNY"
            and not item["included_in_core_wealth"]
            and not item["already_investment_accounted"]
            and item["reviewed_source_sha256"]
            and item["amendment_source"]
            and item["amount_semantics"] == "personal_account_balance"
        )
        _require(
            _value(item["boundary_cny_amount"]) > 0
            and item["boundary_cny_amount"] == item["registered_cny_amount"]
            and daily._instant(item["source_effective_at"]) == daily.boundary(daily.ANNUAL_BOUNDARY_DAY)
            and daily._instant(item["source_observed_at"])
            <= daily._instant(item["amendment_source"]["captured_at"])
        )
        updates.append(
            dict(
                target_ref=key,
                retained=item["amendment_source"],
                label="基本养老个人账户补登",
                value=minor(item["boundary_cny_amount"]),
                semantics=item["amount_semantics"],
                effective_at=item["effective_at"],
            )
        )
    _require(
        not old
        and len(updates)
        == len({m["source_ref"] for m in revised["annual_registered_wealth"]["items"]})
        - len(frozen["annual_registered_wealth"]["items"])
    )
    return updates


def apply_review(observation, scope):
    """Overlay the approved difference once on the review draft, never on the daily archive."""
    if not scope:
        return
    source = observation["reference"]
    _require("annual_evidence_sha256" not in source)
    source["annual_evidence_sha256"] = scope["evidence_sha256"]
    source["annual_revision"] = scope["revision"]
    if scope.get("reference_amount_cny_minor") is not None:
        observation["summary"]["annual_reference_cny_minor"] = scope["reference_amount_cny_minor"]
    added = scope["reviewed_pensions"]
    if not added:
        return
    summary = observation["summary"]
    change = sum(row["value"] for row in added)
    pension = summary["pension_benefit_cny_minor"]
    extended = summary["extended_net_worth_cny_minor"]
    _require(
        change > 0
        and type(pension) is int
        and type(extended) is int
        and extended == summary["core_net_worth_cny_minor"] + pension
    )
    summary["pension_benefit_cny_minor"] += change
    summary["extended_net_worth_cny_minor"] += change
    source["late_pension_cny_minor"] = change
    if "html_presentation" in observation:
        show = observation["html_presentation"]
        (pillar,) = [row for row in show["pension"] if row["label"] == "第1支柱"]
        _require(
            sum(row["value"] for row in show["pension"]) == show["pension_registered"] == pension
            and sum(x["value"] for x in pillar["items"]) == pillar["value"]
        )
        pillar["value"] += change
        pillar["items"].extend(added)
        show["pension_registered"] += change
        show["late_pension_cny_minor"] = change
        for chart in show.get("charts", []):
            if chart.get("title") == "养老三支柱登记":
                (point,) = [v for v in chart["points"] if v["label"] == "第1支柱"]
                point["value"] = pillar["value"]
