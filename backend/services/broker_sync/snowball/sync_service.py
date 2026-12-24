"""雪盈证券持仓同步服务（只读）。"""
import os
from datetime import datetime, timezone
from typing import Optional


from core.config import settings
from services.broker_sync.schema import Position
from services.broker_sync.snowball.adapter import IBKRPortfolioAdapter, SnowballAdapter


WRITE_METHOD_KEYWORDS = ("place_order", "cancel_order", "modify_order", "submit_order", "replace_order")


class ReadOnlySnowballClient:
    """SnbHttpClient 只读包装器。"""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name: str):
        for kw in WRITE_METHOD_KEYWORDS:
            if kw in name.lower():
                raise RuntimeError(
                    f"SNOWBALL_READ_ONLY_MODE 已开启,拒绝调用: {name}"
                )
        return getattr(self._inner, name)


class SnowballSyncService:
    """雪盈持仓同步主服务。"""

    MAX_RETRIES = 2
    RETRY_DELAY_SECONDS = 5

    def __init__(self, ibkr_client=None):
        self._source_channel = (
            "ibkr" if (ibkr_client is not None
                       or "ibkr" in os.environ.get("BROKER_MODE", "").lower()
                       or (settings.ibkr_account and not settings.snowball_secret_key))
            else "snowball"
        )
        if self._source_channel == "ibkr":
            if not settings.ibkr_account:
                raise RuntimeError("IBKR_ACCOUNT 未配置")
            self.account_id = settings.ibkr_account
            self.adapter = IBKRPortfolioAdapter(account_id=self.account_id)
            if ibkr_client is None:
                from backend.api.action import _get_ibkr_adapter
                ibkr_client = _get_ibkr_adapter()
            self._client = ibkr_client
            if self._client.broker_name != "ibkr":
                raise RuntimeError("BROKER_MODE=ibkr 但未取得 IBKRBrokerAdapter")
            return

        if not settings.snowball_account:
            raise RuntimeError("SNOWBALL_ACCOUNT 未配置")
        if not settings.snowball_secret_key:
            raise RuntimeError("SNOWBALL_SECRET_KEY 未配置")

        self.account_id = settings.snowball_account
        self.adapter = SnowballAdapter(account_id=self.account_id)
        self._client = self._build_client()

    def _build_client(self) -> ReadOnlySnowballClient:
        from snbpy.common.domain.snb_config import SnbConfig
        from snbpy.snb_api_client import SnbHttpClient

        config = SnbConfig()
        config.account = settings.snowball_account
        config.key = settings.snowball_secret_key
        config.sign_type = "None"
        config.snb_server = "openapi.snbsecurities.com"
        config.snb_port = "443"
        config.timeout = 10000
        config.schema = "https"

        client = SnbHttpClient(config)
        client.login()
        return ReadOnlySnowballClient(client)

    def fetch_positions(self) -> list[Position]:
        """拉取持仓 → 转换为统一 Position 列表。"""
        snapshot_time = datetime.now(timezone.utc)
        if self._source_channel == "ibkr":
            from backend.services.action.brokers import ibkr_diagnostics as diagnostic
            diagnostic.mark("ACCOUNT_SUBSCRIBE")
            self._source_metadata = {"ibkr_fetch_stage": "account_download"}
            account_info = self._client.get_account_info()
            self._source_metadata["ibkr_fetch_stage"] = "validation"
            if account_info.get("account_id") != self.account_id:
                diagnostic.mark("MANAGED_ACCOUNT_UNVERIFIED", account_bound=False)
                raise RuntimeError("IBKR_SYNC_ACCOUNT_MISMATCH")
            diagnostic.mark("POSITION_READ", account_bound=True)
            self._source_metadata["ibkr_fetch_stage"] = "position_read"
            raw_positions = self._client.get_positions()
            diagnostic.mark("VALIDATION")
            self._source_metadata["ibkr_fetch_stage"] = "validation"
            if raw_positions is None:
                raise ValueError("INCOMPLETE_SOURCE")
            if not raw_positions and not account_info.get("account_snapshot_complete"):
                raise ValueError("EMPTY_SOURCE_REQUIRES_REVIEW")
            if not account_info.get("cash_balances"):
                raise ValueError("INCOMPLETE_SOURCE")
            self._source_metadata = {"ibkr_fetch_stage":"validation", "complete":True, "source":"ibkr_account_download",
                "positions_as_of":None, "cash_as_of":account_info.get("cash_as_of"),
                "queried_at":account_info.get("account_queried_at"),
                "time_evidence":{"positions_as_of":"IBKR_PORTFOLIO_TIME_UNSUPPORTED",
                    "price_as_of":"IBKR_PORTFOLIO_PRICE_TIME_UNSUPPORTED",
                    "cash_as_of":"IBKR_ACCOUNT_VALUE_TIME_UNSUPPORTED"},
                "price_as_of":None, "issues":["BROKER_VALUATION_TIME_UNKNOWN"] if raw_positions else []}
            if account_info.get("native_net_liquidation"):
                self._source_metadata["native_net_liquidation"] = account_info["native_net_liquidation"]
            if account_info.get("native_account_observations"):
                self._source_metadata["native_account_observations"] = account_info["native_account_observations"]
            positions = self.adapter.to_positions(
                raw_positions,
                account_info.get("cash_balances", []),
                snapshot_time,
            )
            self._source_metadata.pop("ibkr_fetch_stage")
            return positions

        resp = self._client.get_position_list()

        # SDK 数据通过 _data 私有属性访问
        items = None
        if hasattr(resp, "_data") and resp._data:
            items = resp._data
        elif hasattr(resp, "result_data") and resp.result_data:
            items = resp.result_data

        if not items:
            return []

        if not isinstance(items, list):
            items = [items]

        return self.adapter.items_to_positions(items, snapshot_time)

    def sync_and_persist(self, db_session, triggered_by="manual"):
        from services.broker_sync.repository import PositionSnapshotRepository
        if self._source_channel != "ibkr":
            return PositionSnapshotRepository(db_session).synchronize(
                "snowball", self.account_id, self.fetch_positions, triggered_by=triggered_by,
                metadata=lambda:getattr(self, "_source_metadata", {}),
                retries=self.MAX_RETRIES, retry_delay=self.RETRY_DELAY_SECONDS)

        from decimal import DecimalException
        from time import monotonic
        from zoneinfo import ZoneInfo

        from sqlalchemy import text
        from services.broker_sync.models import PositionSnapshotRun
        from services.broker_sync.snowball.confirmation_gap import confirmation_gap
        from services.broker_sync.snowball.execution_history import ExecutionHistory
        from services.broker_sync.repository import context
        from services.broker_sync.snowball.flex_history import (
            CONFIRMATION_QUERY_ENV, FLEX_BUDGET_SECONDS, SYNC_FLEX_BUDGET_SECONDS, FlexHistory,
        )

        from services.broker_sync.snowball.performance_history import (
            PERFORMANCE_BUDGET_SECONDS, PERFORMANCE_QUERY_ENV, PerformanceHistory,
        )

        repo = PositionSnapshotRepository(db_session)
        from services.broker_sync.snowball.midnight import (
            TRIGGER, ATTEMPT_RESERVE, PUBLICATION_WINDOW, LATE, MAX_RETRIES, RETRY_DELAY_SECONDS,
        )
        if triggered_by == TRIGGER:
            execution = None

            def fetch_boundary():
                nonlocal execution
                self._source_metadata = {}
                run = db_session.get(PositionSnapshotRun, db_session.info.get("sync_run_id"))
                if run is None:
                    raise ValueError("SYNC_RUN_BINDING_INVALID")
                cutoff = datetime.fromisoformat(context(run)["ibkr_midnight"]["boundary_at"])
                db_session.rollback()
                if datetime.now(timezone.utc) + ATTEMPT_RESERVE >= cutoff + PUBLICATION_WINDOW:
                    raise ValueError(LATE)
                positions = self.fetch_positions()
                position_observed_at = datetime.now(timezone.utc).isoformat()
                execution = ExecutionHistory(self._client, self.account_id)
                execution.fetch(positions)
                self._source_metadata.update(history_query=execution.receipt,
                    history_coverage="IBKR_RECENT_OBSERVED_EXECUTIONS_ONLY",
                    history_reason_code=execution.receipt.get("reason_code"),
                    position_observed_at=position_observed_at,
                    principal_coverage="UNVERIFIED_BY_GATEWAY")
                return positions

            return repo.synchronize("snowball", self.account_id, fetch_boundary, triggered_by=TRIGGER,
                metadata=lambda: self._source_metadata,
                after_upsert=lambda session, run_id: execution.publish(session, run_id),
                retries=MAX_RETRIES, retry_delay=RETRY_DELAY_SECONDS, ibkr_diagnostics=True)

        history = flex = confirmation = performance = None
        attempted_confirmation = False
        confirmation_enabled = bool(os.getenv(CONFIRMATION_QUERY_ENV))
        flex_deadline = None

        def fetch_core():
            nonlocal history, flex, confirmation, attempted_confirmation, flex_deadline
            self._source_metadata = {}
            positions = self.fetch_positions()
            history = ExecutionHistory(self._client, self.account_id)
            self._source_metadata.update(history_query=history.receipt,
                                         history_coverage="IBKR_RECENT_OBSERVED_EXECUTIONS_ONLY")
            history.fetch(positions)
            self._source_metadata["history_reason_code"] = history.receipt.get("reason_code")
            if flex is None or not confirmation_enabled:
                flex = FlexHistory(self.account_id)
                flex_deadline = monotonic() + SYNC_FLEX_BUDGET_SECONDS
                flex.fetch()
            self._source_metadata["flex_history_query"] = flex.receipt
            if not confirmation_enabled:
                return positions

            if not attempted_confirmation:
                confirmation = FlexHistory(self.account_id, confirmation=True)
                confirmation.receipt.update(status="not_attempted", attempted=False)
            self._source_metadata["trade_confirmation_query"] = confirmation.receipt
            try:
                zone = ZoneInfo(os.getenv("IBKR_FLEX_SOURCE_TIMEZONE", "America/New_York"))
            except (KeyError, ValueError):
                confirmation.receipt["reason_code"] = "IBKR_FLEX_CONFIG_INVALID"
                return positions
            # One SQLite read view for the prior snapshot, Activity watermark
            # and recent B2 facts. Release it before any provider call.
            if not db_session.connection().connection.driver_connection.in_transaction:
                db_session.execute(text("BEGIN"))
            try:
                baseline = repo.get_latest_successful_run("snowball", self.account_id)
                baseline_id = baseline.id if baseline else None
                try:
                    through, reason = confirmation_gap(db_session, baseline, positions, history, flex, zone)
                except (ValueError, TypeError, KeyError, AttributeError, DecimalException):
                    through, reason = None, "IBKR_CONFIRMATION_RECONCILIATION_UNKNOWN"
            finally:
                db_session.rollback()
            if attempted_confirmation:
                if not through or confirmation.receipt.get("requested_through") != through.isoformat():
                    confirmation.events, confirmation.coverage = [], None
                    confirmation.receipt.update(status="not_used_after_retry",
                                                reason_code="IBKR_CONFIRMATION_TRIGGER_CHANGED")
                return positions

            confirmation.receipt.update(baseline_run_id=baseline_id, gap_reason_code=reason)
            if through is None:
                confirmation.receipt["reason_code"] = reason
                return positions
            remaining = min(FLEX_BUDGET_SECONDS, flex_deadline - monotonic())
            if remaining < 8:
                confirmation.receipt.update(reason_code="IBKR_FLEX_BUDGET_EXHAUSTED",
                                            candidate_report_date=through.isoformat())
                return positions
            attempted_confirmation = True
            confirmation.receipt["attempted"] = True
            confirmation.fetch(days=1, through=through, budget=remaining)
            return positions

        def fetch():
            nonlocal performance
            positions = fetch_core()
            if os.getenv(PERFORMANCE_QUERY_ENV):
                if performance is None:
                    performance = PerformanceHistory(self.account_id)
                    remaining = min(PERFORMANCE_BUDGET_SECONDS, flex_deadline - monotonic())
                    performance.fetch(budget=remaining)
                self._source_metadata["performance_flex_query"] = performance.receipt
            return positions

        def publish(session, run_id):
            history.publish(session, run_id)
            flex.publish(session, run_id)
            if confirmation:
                run = session.get(PositionSnapshotRun, run_id)
                observed = context(run)
                if not attempted_confirmation and confirmation.receipt.get("reason_code") in {
                    "IBKR_CONFIRMATION_DELTA_EXPLAINED", "IBKR_CONFIRMATION_ACTIVITY_ALREADY_COVERS_DATE",
                } and any(observed[key]["persistence_status"] == "evidence_rejected"
                          for key in ("history_query", "flex_history_query")):
                    confirmation.receipt.update(reason_code="IBKR_CONFIRMATION_PRELIMINARY_HISTORY_NOT_COMMITTED",
                                                gap_reason_code="IBKR_CONFIRMATION_RECONCILIATION_UNKNOWN")
                confirmation.publish(session, run_id)
            if performance:
                performance.publish(session, run_id)
            if triggered_by == "cron":
                from services.broker_sync.snowball.flex_retry import arm
                arm(session.get(PositionSnapshotRun, run_id))

        try:
            run_id = repo.synchronize(
                "snowball", self.account_id, fetch, triggered_by=triggered_by,
                metadata=lambda:self._source_metadata, after_upsert=publish,
                retries=self.MAX_RETRIES, retry_delay=self.RETRY_DELAY_SECONDS, ibkr_diagnostics=True)
        except ValueError as exc:
            if (triggered_by == "cron" and str(exc) == "SYNC_SOURCE_FAILED"
                    and self._source_metadata.get("ibkr_fetch_stage") == "account_download"
                    and performance is None and os.getenv(PERFORMANCE_QUERY_ENV)):
                from backend.services.portfolio_history.estimate_archive import refresh
                refresh(db_session, "IBKR", self.account_id, None, archived_reference_only=True)
            raise
        if triggered_by == "cron":
            from backend.services.portfolio_history.estimate_archive import refresh
            refresh(db_session, "IBKR", self.account_id, performance)
        return run_id
