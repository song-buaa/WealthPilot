"""Exact M6-owned BTC from the original, reconciled account order ledger."""
from decimal import Decimal
import json
import re

from .m6_monthly import METHOD
from .models import OrderRecord
from .spot_sizing import fingerprint, number
from .state_machine import OrderStatus


def inventory(session, portfolio_id, account):
    """Never allocate ordinary account BTC to M6; start with zero at inception.

    Trade IDs are symbol/account-wide. Reconstruct quantities from the immutable
    receipts rather than trusting stored aggregate deltas or integer stock lots.
    All prior M6 orders must have a final, stable reconciliation before another
    monthly decision may consume the ledger.
    """
    rows = session.query(OrderRecord).filter_by(broker_name="binance",
        portfolio_id=portfolio_id, broker_account_id=account).all()
    trades = {}
    order_refs = set()
    for row in rows:
        if not row.is_exact_spot_order:
            continue
        payload = json.loads(row.submission_payload_json)
        intent = payload["intent"]
        if intent.get("strategy") != "M6":
            continue
        claim = payload["spot"]
        state = json.loads(row.fill_sync_json)
        if (intent.get("strategy_method") != METHOD or intent.get("account") != account
                or claim["account"] != account or claim["side"] != row.side
                or row.side not in {"BUY", "SELL"} or row.status not in OrderStatus.TERMINAL
                or state.get("reconciliation_pending") is not False
                or state.get("terminal_followup") is not False
                or not row.broker_order_id or row.broker_order_id in order_refs):
            raise ValueError("M6_INVENTORY_RECONCILIATION_REQUIRED")
        order_refs.add(row.broker_order_id)
        sign = Decimal(1) if row.side == "BUY" else Decimal(-1)
        filled = quote_total = Decimal(0)
        deltas = {asset: Decimal(0) for asset in ("BTC", "USDT", "BNB")}
        for ref, fill in state["trades"].items():
            if not re.fullmatch(r"0|[1-9][0-9]*", ref) or ref in trades:
                raise ValueError("M6_INVENTORY_TRADE_CONFLICT")
            qty = number(fill["qty"], positive=True)
            quote = number(fill["quoteQty"], positive=True)
            fee = number(fill["commission"])
            asset = fill["commissionAsset"]
            if asset not in deltas:
                raise ValueError("M6_INVENTORY_FEE_UNQUALIFIED")
            filled += qty
            quote_total += quote
            movement = {"BTC": sign*qty, "USDT": -sign*quote, "BNB": Decimal(0)}
            movement[asset] -= fee
            for key, value in movement.items():
                deltas[key] += value
            trades[ref] = {"order": row.broker_order_id, "fill": fill, "side": row.side,
                           "btc": movement["BTC"], "usdt": movement["USDT"], "bnb": movement["BNB"]}
        if (filled != number(state["filled"]) or quote_total != number(state["quote_total"])
                or filled > number(claim["quantity"], positive=True)
                or any(Decimal(state["asset_deltas"][key]) != value for key, value in deltas.items())):
            raise ValueError("M6_INVENTORY_FILL_CONFLICT")
    btc = usdt = bnb = Decimal(0)
    ordered = []
    for ref in sorted(trades, key=int):
        trade = trades[ref]
        btc += trade["btc"]
        usdt += trade["usdt"]
        bnb += trade["bnb"]
        if btc < 0:
            raise ValueError("M6_INVENTORY_NEGATIVE")
        ordered.append({"trade_id": ref, **trade})
    return {"allocated_btc": btc, "net_trade_usdt": usdt, "net_fee_bnb": bnb,
            "trade_count": len(ordered), "receipt_sha256": fingerprint(ordered)}
