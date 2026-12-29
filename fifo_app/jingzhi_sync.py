"""Jingzhi catalog refresh and order windows on the shared inventory ledger."""

import argparse
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep
from uuid import uuid4

import httpx
from sqlalchemy import bindparam, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection, Engine

from fifo_app import merchant_sync
from fifo_app.catalog_auto_link import (
    auto_link_enabled,
    catalog_matches,
    write_auto_links,
)
from fifo_app.catalog_match_evidence import record_catalog_origin
from fifo_app.catalog_seed_matching import (
    FIRST_CATALOG_FILE,
    first_catalog_origins,
    read_catalog_seed,
)
from fifo_app.catalog_usage import order_catalog_items
from fifo_app.contracts import OrderSnapshot
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.jingzhi_client import (
    JingzhiClient,
    JingzhiError,
    JingzhiSettings,
    OrderHeader,
    catalog_page_key,
    identifier,
    normalize_catalog,
    normalize_details,
)
from fifo_app.jingzhi_retry import (
    MAPPING_ISSUES,
    ORDER_STREAMS,
    SKU_RETRY,
    reserve_sku_retries,
    sku_retry_candidates,
)
from fifo_app.merchant_client import MerchantClient
from fifo_app.operations import (
    BusinessError,
    active_actor,
    as_database_time,
    business_calendar,
    utc_now,
    write_transaction,
)
from fifo_app.sales import SourceEvidence, synchronize_order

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
        client: JingzhiClient | MerchantClient,
        settings: JingzhiSettings,
        login_name: str,
        *,
        first_catalog_path: Path | None = None,
    ) -> None:
        self.engine = engine
        self.tables = tables
        self.client = client
        self.settings = settings
        self.login_name = login_name
        self.first_catalog_path = first_catalog_path
        self.interval = timedelta(minutes=settings.interval_minutes)
        self.history = timedelta(days=settings.history_days)
        self.merchant = isinstance(client, MerchantClient)
        self.activation = datetime.min
        self.account_id = write_transaction(engine, self.prepare_account)

    def prepare_account(self, connection: Connection) -> int:
        active_actor(connection, self.tables, self.login_name)
        business_calendar(connection, self.tables)
        account = self.tables["source_account"]
        if self.merchant:
            # Account creation is not an order boundary. Discover older payment days
            # around go-live and let logistics/refund evidence decide their effects.
            self.activation = (
                business_calendar(connection, self.tables)[1].replace(microsecond=0)
                - self.history
            )
            return self.client.account_id
        connection.execute(
            insert(account)
            .values(source_code="jingzhi", account_key=self.settings.account)
            .on_duplicate_key_update(id=account.c.id)
        )
        info = connection.execute(
            select(account.c.id, account.c.active).where(
                account.c.source_code == "jingzhi",
                account.c.account_key == self.settings.account,
            )
        ).one()
        if not info.active:
            raise BusinessError("source_account_unavailable")
        return info.id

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
                _, business_start, _ = business_calendar(connection, self.tables)
                business_start = (
                    self.activation
                    if self.merchant
                    else business_start.replace(microsecond=0)
                )
                completed = state["completed_until"]
                start = (
                    max(business_start, completed - self.interval)
                    if completed
                    else business_start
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
        if self.merchant and merchant_sync.existing_issue(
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
            .on_duplicate_key_update(
                **({"state": "pending"} if self.merchant else {"id": issue.c.id})
            )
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
        if stream == SKU_RETRY:
            with self.engine.connect() as connection:
                candidates = sku_retry_candidates(
                    connection,
                    self.tables,
                    self.account_id,
                    utc_now(),
                    merchant=self.merchant,
                )
            if not candidates:
                return None
            manual = candidates[0].window_start, candidates[0].window_end
            candidates = [
                row
                for row in candidates
                if (row.window_start, row.window_end) == manual
            ]
            if self.merchant:
                # History rechecks may have discovered this order outside the run's main window.
                start = candidates[0].paid_at.replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                manual = start, start + DAY - SECOND
                candidates = [
                    row for row in candidates if start <= row.paid_at < start + DAY
                ]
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
                self.refresh_catalog(claim, result, heartbeat)
            elif stream == SKU_RETRY:
                with self.engine.begin() as connection:
                    self.lock_lease(connection, claim)
                    targets = reserve_sku_retries(
                        connection,
                        self.tables["sync_issue"],
                        candidates,
                        utc_now(),
                        merchant=self.merchant,
                    )
                if targets:
                    self.sync_order_windows(claim, result, heartbeat, targets=targets)
            else:
                self.sync_order_windows(claim, result, heartbeat)
                if self.merchant and claim.scheduled and stream == "order_history":
                    merchant_sync.recheck_older_orders(self, claim, result, heartbeat)
        except (JingzhiError, BusinessError) as exc:
            result.error = exc.code if isinstance(exc, BusinessError) else str(exc)
        except Exception:
            result.error = "sync_failed"
            self.finish(claim, result)
            raise
        self.finish(claim, result)
        return result

    def refresh_catalog(self, claim: Claim, result: RunResult, heartbeat) -> None:
        if self.merchant:
            return merchant_sync.refresh_catalog(self, claim, result, heartbeat)
        catalog = self.tables["catalog_item"]
        records = []
        issues = []
        code_counts = Counter()
        for row in self.client.catalog(heartbeat):
            result.read_count += 1
            code = identifier(row.get("productCode"))
            if code is not None:
                code_counts[code] += 1
            try:
                records.append(normalize_catalog(row))
            except JingzhiError as exc:
                issues.append(
                    (catalog_page_key(row), "unknown", str(exc), {"error": str(exc)})
                )
        clear_codes = {row["code"] for row in records if code_counts[row["code"]] == 1}
        with self.engine.begin() as connection:
            self.lock_lease(connection, claim)
            calendar = business_calendar(connection, self.tables, for_update=True)
            current = {
                row["source_key"]: row
                for row in connection.execute(
                    select(catalog).where(
                        catalog.c.source_account_id == self.account_id,
                    )
                ).mappings()
            }
            additions = []
            updates = []
            for row in records:
                row["match_conflict"] = False
                row["match_conflict_details"] = None
                old = current.get(row["source_key"])
                if old is None:
                    additions.append({"source_account_id": self.account_id, **row})
                    result.outcomes["catalog_inserted"] += 1
                    continue
                modified, previous = (
                    row["source_modified_at"],
                    old["source_modified_at"],
                )
                same = row["content_hash"] == old["content_hash"] and (
                    old["match_specification"] is None
                    or row["match_specification"] == old["match_specification"]
                )
                needs_backfill = (
                    old["match_specification"] is None or old["source_identity"] is None
                )
                newer = modified is not None and (
                    previous is None or modified > previous
                )
                if not newer:
                    if not same:
                        version = modified.isoformat() if modified else "unknown"
                        issues.append(
                            (
                                row["source_key"],
                                version,
                                "catalog_source_version_conflict",
                                {
                                    "name": row["name"],
                                    "specification": row["specification"],
                                    "fields": row["match_specification"],
                                    "status": row["status"],
                                    "source_version": version,
                                },
                            )
                        )
                    elif needs_backfill and modified == previous:
                        updates.append(
                            {
                                "record_id": old["id"],
                                **row,
                                "match_conflict": old["match_conflict"],
                                "match_conflict_details": old["match_conflict_details"],
                            }
                        )
                        result.outcomes["catalog_updated"] += 1
                    continue
                updates.append({"record_id": old["id"], **row})
                if not same or needs_backfill or old["match_conflict"]:
                    result.outcomes["catalog_updated"] += 1
            if additions:
                connection.execute(catalog.insert(), additions)
            if updates:
                connection.execute(
                    catalog.update().where(catalog.c.id == bindparam("record_id")),
                    updates,
                )
            if issues:
                connection.execute(
                    catalog.update()
                    .where(
                        catalog.c.source_account_id == self.account_id,
                        catalog.c.source_key == bindparam("conflict_key"),
                    )
                    .values(match_conflict=True),
                    [
                        {"conflict_key": key, "match_conflict_details": details}
                        for key, _, _, details in issues
                    ],
                )
            for key, version, reason, _ in issues:
                self.issue(connection, claim, key, version, reason)
                result.outcomes[reason] += 1
            self.update_catalog_code_ambiguity(
                connection, catalog, set(code_counts) - clear_codes, clear_codes
            )
            if records:
                self.refresh_catalog_links(connection, result, calendar, records)
        result.applied_count = (
            result.outcomes["catalog_inserted"] + result.outcomes["catalog_updated"]
        )

    def update_catalog_code_ambiguity(self, connection, catalog, ambiguous, clear):
        for codes, value in ((ambiguous, True), (clear, False)):
            if codes:
                connection.execute(
                    catalog.update()
                    .where(
                        catalog.c.source_account_id == self.account_id,
                        catalog.c.code.in_(codes),
                        catalog.c.code_ambiguous.is_(not value),
                    )
                    .values(code_ambiguous=value)
                )

    def refresh_catalog_links(self, connection, result, calendar, records):
        entity, business_start, timezone = calendar
        enabled = auto_link_enabled(connection, self.tables, entity)
        seed, path = None, self.first_catalog_path
        if path is not None:
            try:
                seed = read_catalog_seed(
                    path,
                    account=self.settings.account,
                    business_start=business_start,
                    timezone=timezone,
                )
            except BusinessError as error:
                result.outcomes[error.code] += 1
        if not enabled and seed is None:
            return

        observed = {row["source_key"] for row in records}
        matches = catalog_matches(connection, self.tables, account_id=self.account_id)
        request_id = f"jingzhi:{result.run_id}"
        actor = None
        if seed is not None:
            try:
                origins = first_catalog_origins(
                    connection,
                    self.tables,
                    seed,
                    account_id=self.account_id,
                    matches=matches,
                    observed=observed,
                    reference=path.name,
                )
            except BusinessError as error:
                result.outcomes[error.code] += 1
                origins = []
            if origins:
                actor = active_actor(connection, self.tables, self.login_name)
                now = utc_now()
                for origin in origins:
                    record_catalog_origin(
                        connection,
                        self.tables,
                        actor,
                        request_id,
                        origin,
                        now,
                        actor_type="task",
                    )
                result.outcomes["catalog_seed_evidence_added"] = len(origins)
                if enabled:
                    matches = catalog_matches(
                        connection, self.tables, account_id=self.account_id
                    )

        if not enabled:
            return
        ready = [
            match
            for match in matches
            if match.status == "auto" and match.item.source_key in observed
        ]
        if ready:
            if actor is None:
                actor = active_actor(connection, self.tables, self.login_name)
            result.outcomes["catalog_linked"] = write_auto_links(
                connection, self.tables, actor, request_id, ready, actor_type="task"
            )

    def sync_order_windows(
        self,
        claim: Claim,
        result: RunResult,
        heartbeat,
        *,
        targets: dict[str, int] | set[tuple[int, str]] | None = None,
    ) -> None:
        if self.merchant:
            if merchant_sync.read_orders(self, claim, result, heartbeat, targets):
                raise JingzhiError(merchant_sync.MISSING_ORDER)
            return
        start = claim.start
        while start <= claim.end:
            end = min(start + DAY - SECOND, claim.end)
            headers = self.client.headers(start, end, heartbeat)
            if targets is not None:
                headers = [header for header in headers if header.order_no in targets]
            result.read_count += len(headers)
            for header in sorted(
                headers,
                key=lambda h: (
                    h.paid_at or datetime.max.replace(tzinfo=UTC),
                    h.order_no,
                ),
            ):
                heartbeat()
                self.sync_order(
                    claim,
                    header,
                    result,
                    retry_store=targets.pop(header.order_no)
                    if targets is not None
                    else None,
                )
            if targets is not None and not targets:
                break
            start = end + SECOND
        if targets:
            result.outcomes["sku_retry_not_found"] += len(targets)

    def sync_order(
        self,
        claim: Claim,
        header: OrderHeader,
        result: RunResult,
        *,
        retry_store: int | None = None,
    ) -> None:
        detail_issue = None
        try:
            details = normalize_details(header, self.client.details(header.order_no))
        except JingzhiError as exc:
            reason = str(exc)
            if not reason.startswith("detail_"):
                raise
            if header.refund_state != "refunded" or reason not in {
                "detail_identity_missing",
                "detail_field_invalid",
            }:
                self.record_issue(claim, result, header, reason)
                return
            detail_issue = reason
            details = None

        def store_order(connection: Connection):
            self.lock_lease(connection, claim)
            actor = active_actor(connection, self.tables, self.login_name)
            entity, start_at, _ = business_calendar(connection, self.tables)
            store, order = self.tables["store"], self.tables["sales_order"]
            paid_at = header.paid_at
            store_id = None
            catalog_items = {}
            if details is not None:
                store_id = connection.scalar(
                    select(store.c.id).where(
                        store.c.entity_id == entity,
                        store.c.platform == header.platform,
                        store.c.external_store_id == details.shop_uid,
                        store.c.active == 1,
                    )
                )
                if (
                    store_id is not None
                    and retry_store in (None, store_id)
                    and paid_at is not None
                    and as_database_time(paid_at) >= start_at
                    and header.refund_state == "none"
                    and details.attention is None
                    and order_catalog_items(
                        connection,
                        self.tables,
                        self.account_id,
                        store_id,
                        details.lines,
                        details.catalog_specifications,
                    )
                ):
                    # Match catalog and SKU management: lock settings before
                    # the store, the order, and any inventory product.
                    business_calendar(connection, self.tables, for_update=True)
                    catalog_items = order_catalog_items(
                        connection,
                        self.tables,
                        self.account_id,
                        store_id,
                        details.lines,
                        details.catalog_specifications,
                    )
            if retry_store is not None:
                # Match the normal store-before-order lock order and skip work that
                # another stream already posted or moved out of mapping review.
                locked_store = connection.scalar(
                    select(store.c.id)
                    .where(
                        store.c.id == retry_store,
                        store.c.entity_id == entity,
                        store.c.active.is_(True),
                    )
                    .with_for_update(read=True)
                )
                if locked_store is None:
                    return None
                pending_order = connection.scalar(
                    select(order.c.id)
                    .where(
                        order.c.source_account_id == self.account_id,
                        order.c.external_order_no == header.order_no,
                        order.c.store_id == retry_store,
                        order.c.stock_state == "pending",
                        order.c.stock_revision_no.is_(None),
                        order.c.reason_code == "sku_unmapped",
                    )
                    .with_for_update()
                )
                if pending_order is None:
                    return None
            if details is None:
                # A known original order can be flagged even after Jingzhi removes its goods rows.
                if header.platform is None or header.platform_order_no is None:
                    raise BusinessError(detail_issue)
                known = connection.execute(
                    select(order.c.store_id, order.c.paid_at)
                    .join(store, store.c.id == order.c.store_id)
                    .where(
                        order.c.source_account_id == self.account_id,
                        order.c.external_order_no == header.order_no,
                        order.c.platform_order_no == header.platform_order_no,
                        store.c.platform == header.platform,
                        store.c.entity_id == entity,
                        store.c.active == 1,
                        order.c.paid_at.is_not(None),
                    )
                    .with_for_update()
                ).one_or_none()
                if known is None:
                    raise BusinessError(detail_issue)
                store_id = known.store_id
                paid_at = known.paid_at.replace(tzinfo=UTC)
                self.issue(
                    connection, claim, header.order_no, header.version, detail_issue
                )
            if store_id is None:
                raise BusinessError("shop_unmapped")
            if retry_store is not None and store_id != retry_store:
                return None
            snapshot = OrderSnapshot(
                source_account_id=self.account_id,
                external_order_no=header.order_no,
                store_id=store_id,
                paid_at=paid_at,
                refund_state=header.refund_state,
                order_price=header.order_price,
                lines=details.lines if details is not None else [],
            )
            posted = synchronize_order(
                connection,
                self.tables,
                snapshot,
                actor,
                f"jingzhi:{claim.run_id}",
                evidence=SourceEvidence(
                    header.version,
                    header.platform_order_no,
                    header.refund_code,
                    header.refund_label,
                    details.attention if details is not None else detail_issue,
                    details.fulfillment_state if details is not None else "unknown",
                ),
                catalog_items=catalog_items,
            )
            if (
                posted.reason_code
                and not (
                    posted.outcome == "duplicate"
                    and posted.reason_code
                    in {"count_review_pending", "count_review_required"}
                )
                and not (
                    retry_store is not None
                    and posted.outcome == "duplicate"
                    and posted.reason_code == "sku_unmapped"
                )
                and posted.reason_code
                not in {
                    "unpaid",
                    "before_business_start",
                    "refund_review_pending",
                    "refund_amount_review_pending",
                    "refund_flag_withdrawn",
                    "refund_flag_restored",
                    "payment_time_review_pending",
                    "payment_time_inventory_review",
                    "sale_detail_review_required",
                }
            ):
                self.issue(
                    connection,
                    claim,
                    header.order_no,
                    header.version,
                    posted.reason_code,
                )
            if posted.outcome == "posted" or posted.reason_code in {
                "refund_review_pending",
                "refund_observation_changed",
                "before_business_start",
                "unpaid",
            }:
                self.resolve_mapping_issues(connection, header.order_no)
            return posted

        try:
            outcome = write_transaction(self.engine, store_order)
        except BusinessError as exc:
            if exc.code not in {
                "shop_unmapped",
                "stale_source_snapshot",
                "product_unavailable",
                "component_quantity_out_of_range",
                "fifo_adjustment_requires_review",
                "fifo_return_source_requires_review",
                "detail_identity_missing",
                "detail_field_invalid",
            }:
                raise
            self.record_issue(claim, result, header, exc.code)
            return
        if outcome is None:
            result.outcomes["sku_retry_skipped"] += 1
            return
        result.outcomes[outcome.outcome] += 1
        if outcome.outcome == "posted":
            result.applied_count += 1
        elif outcome.reason_code:
            result.outcomes[outcome.reason_code] += 1

    def record_issue(
        self, claim: Claim, result: RunResult, header: OrderHeader, reason: str
    ) -> None:
        with self.engine.begin() as connection:
            self.lock_lease(connection, claim)
            self.issue(connection, claim, header.order_no, header.version, reason)
        result.outcomes[reason] += 1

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
                (
                    issue.c.reason_code.in_(MAPPING_ISSUES)
                    if not self.merchant
                    else issue.c.reason_code.in_(
                        MAPPING_ISSUES
                        + (
                            "merchant_posted_changed",
                            "merchant_lines_unverified",
                            "merchant_identity_missing",
                            "merchant_identity_conflict",
                            "merchant_order_identity_conflict",
                            "merchant_order_number_missing",
                            "merchant_mapping_conflict",
                            "source_version_conflict",
                            "merchant_shipping_unverified",
                            "merchant_refund_unverified",
                            "merchant_refund_time_unknown",
                            "opening_required",
                            merchant_sync.MISSING_ORDER,
                        )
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
        .where(source.c.active == 1)
        .order_by(account.c.account_id)
    )
    if args.account_id:
        query = query.where(account.c.account_id == args.account_id)
    settings = JingzhiSettings(
        authorization="",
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
        description="Read Jingzhi into the configured FIFO database"
    )
    parser.add_argument(
        "--legacy-env",
        type=Path,
        help="Read Jingzhi settings from the legacy project's .env",
    )
    parser.add_argument(
        "--first-catalog",
        type=Path,
        default=FIRST_CATALOG_FILE,
        help="Original first catalog JSON for verified source identity recovery",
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
            if args.legacy_env is None:
                return run_merchants(engine, tables, args, manual)
            if args.account_id:
                parser.error("--account-id requires shop mode")
            with engine.connect() as conn:
                if conn.scalar(
                    select(tables["merchant_account"].c.account_id).limit(1)
                ):
                    raise JingzhiError("merchant_sync_required")
            settings = JingzhiSettings.load(args.legacy_env)
            with JingzhiClient(settings) as client:
                worker = JingzhiWorker(
                    engine,
                    tables,
                    client,
                    settings,
                    os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev"),
                    first_catalog_path=args.first_catalog,
                )
                streams = STREAMS
                if manual:
                    streams = ("orders",)
                elif args.stream:
                    streams = (
                        ("orders", SKU_RETRY)
                        if args.stream == "orders"
                        else (args.stream,)
                    )
                while True:
                    failed = False
                    for stream in streams:
                        try:
                            result = worker.run(stream, manual)
                            if result is not None:
                                print(result.summary(), flush=True)
                                failed |= result.error is not None
                            elif manual:
                                print("orders status=sync_busy", flush=True)
                                failed = True
                        except (BusinessError, JingzhiError) as exc:
                            print(f"{stream} status={exc}", flush=True)
                            failed = True
                        except Exception:  # noqa: BLE001 - Keep third-party payloads out of worker logs.
                            print(f"{stream} status=sync_failed", flush=True)
                            failed = True
                    if args.once or manual:
                        return int(failed)
                    sleep(30)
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
