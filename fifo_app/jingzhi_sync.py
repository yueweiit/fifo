"""Jingzhi catalog refresh and order windows on the shared inventory ledger."""

import argparse
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import sleep
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection, Engine

from fifo_app import merchant_sync
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.jingzhi_client import JingzhiError, JingzhiSettings
from fifo_app.jingzhi_retry import (
    MAPPING_ISSUES,
    ORDER_STREAMS,
    SKU_RETRY,
    reserve_retries,
    shop_retry_candidates,
    sku_retry_candidates,
)
from fifo_app.merchant_client import MerchantClient
from fifo_app.operations import (
    BusinessError,
    active_actor,
    business_calendar,
    utc_now,
)

LEASE = timedelta(minutes=5)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)
STREAMS = ("catalog", *ORDER_STREAMS)


@dataclass(frozen=True)
class Claim:
    checkpoint_id: int
    run_id: int
    revision: int
    stream: str
    start: datetime
    end: datetime
    scheduled: bool


@dataclass
class RunResult:
    stream: str
    run_id: int
    read_count: int = 0
    applied_count: int = 0
    outcomes: Counter = field(default_factory=Counter)
    error: str | None = None
    review_cursor: str | None = None

    def summary(self) -> str:
        counts = ", ".join(
            f"{key}={count}" for key, count in sorted(self.outcomes.items())
        )
        return (
            f"{self.stream} run={self.run_id} read={self.read_count} applied={self.applied_count} "
            f"status={self.error or 'succeeded'} {counts}".rstrip()
        )


class JingzhiWorker:
    def __init__(
        self,
        engine: Engine,
        tables: Tables,
        client: MerchantClient,
        settings: JingzhiSettings,
        login_name: str,
    ) -> None:
        self.engine = engine
        self.tables = tables
        self.client = client
        self.login_name = login_name
        self.interval = timedelta(minutes=settings.interval_minutes)
        self.history = timedelta(days=settings.history_days)
        self.account_id = client.account_id
        with engine.connect() as connection:
            active_actor(connection, tables, login_name)
            # Use shipping and refund evidence across the go-live boundary.
            start = business_calendar(connection, tables)[1]
        self.activation = start.replace(microsecond=0) - self.history

    def claim(
        self, stream: str, manual: tuple[datetime, datetime] | None = None
    ) -> Claim | None:
        if stream not in STREAMS or (
            manual is not None and stream not in ("orders", SKU_RETRY)
        ):
            raise ValueError("Unsupported Jingzhi stream")
        if stream == "order_history" and not self.history:
            return None
        checkpoint, run = self.tables["sync_checkpoint"], self.tables["sync_run"]
        now = utc_now().replace(microsecond=0)
        with self.engine.begin() as connection:
            active_actor(connection, self.tables, self.login_name)
            account = self.tables["source_account"]
            if not connection.scalar(
                select(account.c.active).where(account.c.id == self.account_id)
            ):
                raise BusinessError("source_account_unavailable")
            connection.execute(
                insert(checkpoint)
                .values(source_account_id=self.account_id, stream=stream)
                .on_duplicate_key_update(id=checkpoint.c.id)
            )
            state = (
                connection.execute(
                    select(checkpoint)
                    .where(
                        checkpoint.c.source_account_id == self.account_id,
                        checkpoint.c.stream == stream,
                    )
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            if state["lease_until"] is not None and state["lease_until"] > now:
                return None
            if (
                manual is None
                and state["next_run_at"] is not None
                and state["next_run_at"] > now
            ):
                return None
            if manual is not None:
                start, end = manual
            elif stream == "catalog":
                start, end = now - self.interval, now
            elif stream == "order_history":
                start, end = max(now - self.history, self.activation), now
                if end <= start:
                    return None
            else:
                completed = state["completed_until"]
                start = (
                    max(self.activation, completed - self.interval)
                    if completed
                    else self.activation
                )
                end = min(start + DAY - SECOND, now)
                if end <= start or (completed is not None and end <= completed):
                    return None
            if end <= start:
                raise JingzhiError("sync_window_invalid")
            revision = state["lease_version"] + 1
            connection.execute(
                run.update()
                .where(run.c.checkpoint_id == state["id"], run.c.status == "running")
                .values(status="failed", ended_at=now, error_code="lease_expired")
            )
            connection.execute(
                checkpoint.update()
                .where(checkpoint.c.id == state["id"])
                .values(lease_until=now + LEASE, lease_version=revision)
            )
            run_id = connection.execute(
                run.insert().values(
                    checkpoint_id=state["id"],
                    window_start=start,
                    window_end=end,
                    run_mode="scheduled" if manual is None else "backfill",
                    request_key=uuid4().hex,
                    lease_version=revision,
                    started_at=now,
                    status="running",
                )
            ).inserted_primary_key[0]
            return Claim(
                state["id"], run_id, revision, stream, start, end, manual is None
            )

    def lock_lease(self, connection: Connection, claim: Claim) -> None:
        checkpoint = self.tables["sync_checkpoint"]
        now = utc_now()
        result = connection.execute(
            checkpoint.update()
            .where(
                checkpoint.c.id == claim.checkpoint_id,
                checkpoint.c.lease_version == claim.revision,
                checkpoint.c.lease_until > now,
            )
            .values(lease_until=now + LEASE)
        )
        if not result.rowcount:
            raise JingzhiError("lease_lost")

    def issue(
        self, connection: Connection, claim: Claim, key: str, version: str, reason: str
    ) -> None:
        issue = self.tables["sync_issue"]
        if merchant_sync.existing_issue(
            self, connection, key, reason
        ):
            return
        connection.execute(
            insert(issue)
            .values(
                run_id=claim.run_id,
                object_key=key,
                source_version=version,
                reason_code=reason,
                state="pending",
            )
            .on_duplicate_key_update(state="pending")
        )

    def finish(self, claim: Claim, result: RunResult) -> None:
        checkpoint, run = self.tables["sync_checkpoint"], self.tables["sync_run"]
        now = utc_now()
        with self.engine.begin() as connection:
            self.lock_lease(connection, claim)
            values = {"lease_until": None}
            if claim.scheduled:
                interval = DAY if claim.stream == "order_history" else self.interval
                if claim.stream == "order_history" and result.error == merchant_sync.MISSING_ORDER:
                    # All selected dates were queried. Preserve per-order gaps
                    # while letting the next rotation cover other paid days.
                    values["cursor_value"] = result.review_cursor
                elif result.error:
                    interval = min(self.interval, timedelta(minutes=5))
                else:
                    values["completed_until"] = claim.end
                    if result.review_cursor is not None:
                        values["cursor_value"] = result.review_cursor
                values["next_run_at"] = now + interval
            connection.execute(
                checkpoint.update()
                .where(checkpoint.c.id == claim.checkpoint_id)
                .values(**values)
            )
            connection.execute(
                run.update()
                .where(run.c.id == claim.run_id)
                .values(
                    ended_at=now,
                    status="failed" if result.error else "succeeded",
                    error_code=result.error,
                    read_count=result.read_count,
                    applied_count=result.applied_count,
                )
            )

    def run(
        self, stream: str, manual: tuple[datetime, datetime] | None = None
    ) -> RunResult | None:
        candidates = []
        shop_retries = []
        if stream == SKU_RETRY:
            now = utc_now()
            with self.engine.connect() as connection:
                candidates = sku_retry_candidates(connection, self.tables, self.account_id, now)
                shop_retries = shop_retry_candidates(connection, self.tables, self.account_id, now)
            if not (candidates or shop_retries):
                return None
            due = [(row.issue_id, row.paid_at) for row in candidates]
            due.extend((row.issue_id, paid) for row, paid in shop_retries)
            _, paid_at = min(due)
            # A history recheck may find an order outside the run's main window.
            start = paid_at.replace(hour=0, minute=0, second=0, microsecond=0)
            manual = start, start + DAY - SECOND
            candidates = [row for row in candidates if start <= row.paid_at < start + DAY]
            shop_retries = [row for row, paid in shop_retries if start <= paid < start + DAY]
        claim = self.claim(stream, manual=manual)
        if claim is None:
            return None
        result = RunResult(stream, claim.run_id)
        renewed_at = utc_now()

        def heartbeat() -> None:
            nonlocal renewed_at
            if utc_now() >= renewed_at + LEASE / 3:
                with self.engine.begin() as connection:
                    self.lock_lease(connection, claim)
                renewed_at = utc_now()

        try:
            if stream == "catalog":
                merchant_sync.refresh_catalog(self, claim, result, heartbeat)
            elif stream == SKU_RETRY:
                with self.engine.begin() as connection:
                    self.lock_lease(connection, claim)
                    ready = reserve_retries(
                        connection,
                        self.tables["sync_issue"],
                        [*candidates, *shop_retries],
                        utc_now(),
                    )
                targets = {(row.store_id, row.external_order_no) for row in candidates if row.issue_id in ready}
                shop_targets = {row.object_key for row in shop_retries if row.issue_id in ready}
                missing = 0
                if targets:
                    missing += merchant_sync.read_orders(self, claim, result, heartbeat, targets=targets)
                if shop_targets:
                    missing += merchant_sync.read_orders(self, claim, result, heartbeat, shop_targets=shop_targets)
                if missing:
                    raise JingzhiError(merchant_sync.MISSING_ORDER)
            else:
                self.sync_order_windows(claim, result, heartbeat)
                if claim.scheduled and stream == "order_history":
                    merchant_sync.recheck_older_orders(self, claim, result, heartbeat)
        except (JingzhiError, BusinessError) as exc:
            result.error = exc.code if isinstance(exc, BusinessError) else str(exc)
        except Exception:
            result.error = "sync_failed"
            self.finish(claim, result)
            raise
        self.finish(claim, result)
        return result

    def sync_order_windows(self, claim, result, heartbeat, *, targets=None) -> None:
        if merchant_sync.read_orders(self, claim, result, heartbeat, targets):
            raise JingzhiError(merchant_sync.MISSING_ORDER)

    def resolve_mapping_issues(
        self, connection: Connection, order_no: str, *other_keys: str
    ) -> None:
        issue, run, checkpoint = (
            self.tables[name] for name in ("sync_issue", "sync_run", "sync_checkpoint")
        )
        connection.execute(
            issue.update()
            .where(
                issue.c.object_key.in_((order_no, *other_keys)),
                issue.c.state == "pending",
                issue.c.reason_code.in_(
                    MAPPING_ISSUES
                    + (
                        "merchant_posted_changed",
                        "merchant_lines_unverified",
                        "merchant_identity_missing",
                        "merchant_identity_conflict",
                        "merchant_order_number_missing",
                        "merchant_mapping_conflict",
                        "source_version_conflict",
                        "merchant_shipping_unverified",
                        "merchant_refund_unverified",
                        "merchant_refund_time_unknown",
                        "opening_required",
                        merchant_sync.MISSING_ORDER,
                    )
                ),
                issue.c.run_id.in_(
                    select(run.c.id)
                    .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
                    .where(checkpoint.c.source_account_id == self.account_id)
                ),
            )
            .values(state="resolved")
        )


def parse_window_time(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            raise ValueError
        stamp = stamp.astimezone(UTC).replace(tzinfo=None)
        if stamp.microsecond:
            raise ValueError
        return stamp
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(
            "Use an ISO timestamp with offset and whole seconds"
        ) from None


def run_merchants(engine, tables, args, manual):
    source, account = tables["source_account"], tables["merchant_account"]
    query = (
        select(account.c.account_id)
        .join(source, source.c.id == account.c.account_id)
        .where(source.c.active == 1, source.c.source_code == "jingzhi")
        .order_by(account.c.account_id)
    )
    if args.account_id:
        query = query.where(account.c.account_id == args.account_id)
    settings = JingzhiSettings(
        interval_minutes=int(os.getenv("JINGZHI_INTERVAL_MINUTES", "15")),
        history_days=int(os.getenv("FIFO_JINGZHI_HISTORY_DAYS", "3")),
    )
    if (
        not 1 <= settings.interval_minutes <= 1440
        or not 0 <= settings.history_days <= 30
    ):
        raise JingzhiError("configuration_invalid")
    streams = STREAMS
    if manual:
        streams = ("orders",)
    elif args.stream:
        streams = ("orders", SKU_RETRY) if args.stream == "orders" else (args.stream,)
    while True:
        with engine.connect() as conn:
            ids = list(conn.scalars(query))
        failed = False
        if not ids:
            print("status=merchant_not_configured", flush=True)
            failed = True
        for account_id in ids:
            try:
                with httpx.Client(timeout=20, trust_env=False) as http:
                    client = MerchantClient(engine, tables, account_id, http)
                    worker = JingzhiWorker(
                        engine,
                        tables,
                        client,
                        settings,
                        os.getenv("FIFO_ACTOR_LOGIN", "fifo-dev"),
                    )
                    for stream in streams:
                        result = worker.run(stream, manual)
                        if result:
                            print(
                                f"account={account_id} {result.summary()}", flush=True
                            )
                            failed |= result.error is not None
                            if result.error in {
                                "merchant_unauthorized",
                                "merchant_credentials_invalid",
                            }:
                                break
                        elif manual:
                            print(f"account={account_id} status=sync_busy", flush=True)
                            failed = True
            except (BusinessError, JingzhiError) as exc:
                print(f"account={account_id} status={exc}", flush=True)
                failed = True
            except Exception:  # noqa: BLE001 - redact third-party errors and isolate each merchant
                print(f"account={account_id} status=sync_failed", flush=True)
                failed = True
        if args.once or manual:
            return int(failed)
        sleep(30)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync Jingzhi merchant accounts into the configured FIFO database"
    )
    parser.add_argument("--once", action="store_true", help="Execute due streams once")
    parser.add_argument(
        "--account-id", type=int, help="Only this merchant source account"
    )
    parser.add_argument(
        "--stream", choices=STREAMS, help="Limit execution to one stream"
    )
    parser.add_argument(
        "--from-time",
        type=parse_window_time,
        help="Manual order window start (inclusive)",
    )
    parser.add_argument(
        "--to-time", type=parse_window_time, help="Manual order window end (inclusive)"
    )
    args = parser.parse_args()
    if (args.from_time is None) != (args.to_time is None):
        parser.error("Supply both --from-time and --to-time for order backfill")
    manual = (args.from_time, args.to_time) if args.from_time is not None else None
    if manual and (args.stream not in (None, "orders") or manual[0] >= manual[1]):
        parser.error("Backfill is an increasing time window for the orders stream")
    try:
        engine = create_db_engine(database_url())
        try:
            tables = Tables(engine)
            return run_merchants(engine, tables, args, manual)
        finally:
            engine.dispose()
    except KeyboardInterrupt:
        return 0
    except (BusinessError, JingzhiError) as exc:
        print(f"status={exc}", flush=True)
        return 1
    except Exception:  # noqa: BLE001 - Connection errors may carry private settings.
        print("status=worker_start_failed", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
