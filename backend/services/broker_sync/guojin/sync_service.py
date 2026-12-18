"""国金原生文件来源，复用原 SnapshotRun/Upsert 原子发布。

生产构造器只接受私有原生来源配置。旧 MiniQMT HTTP 拉取已退出，
文件生成方式（按需 GUI/未来定时导出）不在该服务内。
"""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from services.broker_sync.guojin.adapter import GuojinAdapter
from services.broker_sync.guojin.native_exports import load_batch, read_config, require, reviewed_scope, newer_batch, stamp
from services.broker_sync.repository import PositionSnapshotRepository, context
from services.broker_sync.models import PositionSnapshotRun
from services.broker_sync.schema import cash_position


class GuojinSyncService:
    MAX_RETRIES = 0  # native files are a sealed batch, never poll a stale export
    RETRY_DELAY_SECONDS = 0

    def __init__(self, config_path=None):
        path = config_path or os.environ.get("GUOJIN_NATIVE_CONFIG")
        require(bool(path), "NATIVE_BATCH_INCOMPLETE")
        self.config = read_config(Path(path))
        self.adapter = GuojinAdapter(self.config["account_id"])

    def fetch_positions(self):
        parsed, metadata = load_batch(self.config)
        now = datetime.now(timezone.utc)
        positions = [self.adapter.from_native_export(row, now) for row in parsed.rows]
        positions.append(cash_position("guojin", self.adapter.account_id, "CNY", parsed.cash, now))
        if metadata.get("complete") is False:
            # An explicit channel-specific HK zero is distinct from absence.
            metadata["native_zero_symbols"] = [p.symbol for p in positions
                if p.symbol.endswith((".HGT:HK", ".SGT:HK")) and p.quantity == 0 and p.market_value == 0]
            metadata["observed_symbols"] = [p.symbol for p in positions]
            positions = [p for p in positions if p.quantity > 0 and p.market_value > 0]
        return positions, metadata

    def sync_and_persist(self, db_session, triggered_by="manual"):
        account = db_session.info.get("sync_account_id") or getattr(self.adapter, "account_id", None)
        if hasattr(self, "config"):
            from backend.services.action.ownership import portfolio_scope
            require((portfolio_scope(db_session), account) ==
                    (self.config["portfolio_id"], self.config["account_id"]), "NATIVE_ACCOUNT_UNPROVEN")
        metadata = {}
        def fetch():
            positions, evidence = self.fetch_positions()
            metadata.clear()
            metadata.update(evidence)
            return positions
        def reconcile(db, upsert, snapshots):
            from backend.services.broker_sync.guojin.manual_management import active
            if active(db, upsert.portfolio_id, account):
                raise ValueError("GUOJIN_MANUAL_AUTHORITY_ACTIVE")
            native = metadata.get("native_batch")
            if native:
                self._validate_publication(db, upsert, native, metadata, complete=metadata.get("complete") is not False)
            # Preserve the normalized injection contract used by existing
            # restricted/backend integration callers; no HTTP source remains.
            for snap in snapshots:
                upsert._upsert_single(snap, allow_legacy_claim=not bool(native))
            if metadata.get("complete") is not False:
                self._remove_qmt_stale_positions(db, upsert, snapshots)
        return PositionSnapshotRepository(db_session).synchronize("guojin", account, fetch,
            triggered_by=triggered_by, metadata=lambda:metadata, reconcile=reconcile,
            retries=self.MAX_RETRIES, retry_delay=self.RETRY_DELAY_SECONDS, observed_rows_only=True)

    def _validate_publication(self, db, upsert, native, metadata, *, complete=True):
        """Under original write lock: reject old batches and ambiguous legacy rows."""
        previous = db.query(PositionSnapshotRun).filter_by(portfolio_id=upsert.portfolio_id,
            broker="guojin", account_id=self.config["account_id"], sync_source="api", status="success").order_by(
                PositionSnapshotRun.id.desc()).all()
        old = next((context(r)["native_batch"] for r in previous if context(r).get("native_batch")), None)
        if old and old["id"] != native["id"]:
            require(newer_batch(native["queries"], {k: stamp(t) for k,t in old["queries"].items()}),
                    "NATIVE_BATCH_STALE")
        owned, candidates = [], {}
        for row in upsert._business_query().all():
            if row.broker not in {None, "guojin"}:
                continue
            if row.broker != "guojin" and row.platform != "国金证券":
                continue
            if row.broker == "guojin" and row.broker_account_id and row.broker_account_id != self.config["account_id"]:
                continue
            if row.broker == "guojin" and row.broker_account_id == self.config["account_id"] and row.sync_source == "api":
                owned.append(row)
            else:
                candidates[row.id] = row
        require(len({p.symbol for p in owned}) == len(owned), "NATIVE_LEGACY_REVIEW_REQUIRED")
        decisions = self.config.get("legacy_positions", [])
        require(len({d.get("position_id") for d in decisions}) == len(decisions), "NATIVE_LEGACY_REVIEW_REQUIRED")
        decided = set()
        retired = {}
        for item in decisions:
            key = item.get("position_id")
            row = candidates.get(key)
            if row is None:
                # A deletion is reusable only when this exact decision was
                # committed in a prior successful native publication.
                require(item.get("action") == "retire" and any(
                    context(run).get("native_retired_rows", {}).get(str(key)) == item.get("fingerprint")
                    for run in previous), "NATIVE_LEGACY_REVIEW_REQUIRED")
                # SQLite may reuse a deleted highest row ID for a new owned
                # holding. This committed receipt retires the OLD fingerprint,
                # never authorizes deleting a later row with the same integer.
                retired[str(key)] = item["fingerprint"]
                continue
            require(item.get("evidence") and item.get("action") in {"retire", "retain"}, "NATIVE_LEGACY_REVIEW_REQUIRED")
            require(position_fingerprint(row) == item.get("fingerprint"), "NATIVE_LEGACY_REVIEW_REQUIRED")
            decided.add(key)
            if item["action"] == "retire":
                require(complete, "NATIVE_LEGACY_REVIEW_REQUIRED")
                retired[str(key)] = item["fingerprint"]
                db.delete(row)
        require(decided == set(candidates), "NATIVE_LEGACY_REVIEW_REQUIRED")
        if not complete:
            scope = reviewed_scope(self.config)
            require((scope or {}).get("digest") == metadata.get("sgt_exit_sha256"), "NATIVE_ACCOUNT_UNPROVEN")
            exits = self._apply_exits(db, owned, previous, scope, metadata)
        db.flush()
        run = db.get(PositionSnapshotRun, db.info["sync_publish_run_id"])
        meta = context(run)
        if not complete:
            meta["native_confirmed_exits"] = exits
        meta["native_retired_rows"] = retired
        run.context_json = json.dumps(meta)

    def _apply_exits(self, db, owned, previous, scope, metadata):
        """Only retire exact API projections under the existing account write fence."""
        exits = {}
        by_symbol = {p.symbol:p for p in owned}
        for symbol in metadata.get("native_zero_symbols", ()):
            row = by_symbol.get(symbol)
            if row is not None:
                exits[symbol] = position_fingerprint(row)
                db.delete(row)
        if scope is None:
            return exits
        prior = next((context(r) for r in previous if context(r).get("native_batch")), {})
        decided = prior.get("sgt_exit_sha256") == scope["digest"]
        if not decided and prior:
            require(max(map(stamp, prior["native_batch"]["queries"].values())) < stamp(scope["observed_at"]),
                    "NATIVE_BATCH_STALE")
        from backend.utils.symbol import normalize_symbol
        decisions = {normalize_symbol(code, "HK").split(":")[0]+".SGT:HK": item
                     for code,item in scope["sgt"].items()}
        require(set(s for s in by_symbol if s.endswith(".SGT:HK")) <= set(decisions),
                "NATIVE_LEGACY_REVIEW_REQUIRED")
        if decided:
            # Re-entry must never be retired by an old review.
            require(not set(by_symbol).intersection(decisions), "NATIVE_LEGACY_REVIEW_REQUIRED")
            return exits
        for symbol,item in scope.get("stock_sales", {}).items():
            require(symbol.endswith((":SH", ":SZ")) and symbol not in metadata["observed_symbols"] and
                    item["side"] == "SELL" and item["shareholder"] in self.config["shareholder_accounts"] and
                    re.fullmatch("[0-9a-f]{64}", item["source_sha256"]), "NATIVE_ACCOUNT_UNPROVEN")
            decisions[symbol] = item
        for symbol,item in decisions.items():
            row = by_symbol.get(symbol)
            require(row is not None and row.id == item["position_id"] and row.quantity == item["quantity"]
                    and position_fingerprint(row) == item["fingerprint"], "NATIVE_LEGACY_REVIEW_REQUIRED")
            exits[symbol] = item["fingerprint"]
            db.delete(row)
        return exits

    @staticmethod
    def _remove_qmt_stale_positions(db_session, upsert_service, snapshots):
        """Full validated account snapshot replaces only that owner's API scope.

        Historical method name kept for existing callers; native ingestion no
        longer relies on a ticker-shape heuristic or preserves sold HK rows.
        """
        if not snapshots:
            return 0
        return upsert_service._remove_stale_positions(snapshots, broker="guojin",
            account_id=snapshots[0].account_id, sync_source="api")


def position_fingerprint(row):
    """CAS over every stored field, including identity, ownership and values."""
    facts = {c.name:getattr(row,c.name) for c in row.__table__.columns}
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()
