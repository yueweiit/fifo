"""Configure who bears inventory impairment for one receipt batch."""

from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import localcontext
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from fifo_app.access import BATCH_ALLOCATION_MANAGE
from fifo_app.batch_provision_allocation import (
    AllocationVersion,
    allocation_versions,
    carry_balance,
    reassign_shares,
)
from fifo_app.cancel_provision import business_day
from fifo_app.contracts import DbId
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh
from fifo_app.warehouse_policy import Reason

AllocationMode = Literal["from_arrival", "from_change_date"]
RECEIPT_ASSIGNMENT = "receipt"


class BatchAllocationChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_ids: Annotated[list[DbId], Field(min_length=1)]
    mode: AllocationMode = "from_change_date"
    revision: Annotated[int, Field(ge=0, le=2_147_483_646, strict=True)]
    request_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
    ]
    reason: Reason


class AllocationItem(BaseModel):
    allocation_id: str
    revision: int
    store_ids: list[str]
    mode: AllocationMode
    effective_on: date
    recorded_at: datetime
    reason: str


class BatchAllocation(BaseModel):
    batch_id: str
    batch_no: str
    arrived_on: date
    business_date: date
    revision: int
    first_assignment: bool
    history: list[AllocationItem]


class BatchAllocationResult(AllocationItem):
    affected_months: list[str]
    duplicate: bool = False
    changed: bool = True


def require_manager(connection, tables, actor):
    if not has_permission(connection, tables, actor, BATCH_ALLOCATION_MANAGE):
        raise BusinessError("batch_allocation_permission_denied", 403)


def normalize_stores(connection, tables, entity, ids):
    requested = tuple(sorted(set(ids)))
    if requested:
        store = tables["store"]
        valid = tuple(
            connection.scalars(
                select(store.c.id)
                .where(
                    store.c.id.in_(requested),
                    store.c.entity_id == entity,
                    store.c.active.is_(True),
                )
                .order_by(store.c.id)
            )
        )
        if valid != requested:
            raise BusinessError("batch_allocation_store_unavailable", 422)
    return requested


def write_version(
    connection,
    tables,
    batch_id,
    revision,
    mode,
    effective_on,
    now,
    actor,
    reason,
    stores,
    request_key,
    signature=None,
):
    identifier = connection.execute(
        tables["batch_allocation"]
        .insert()
        .values(
            batch_id=batch_id,
            revision=revision,
            mode=mode,
            effective_on=effective_on,
            recorded_at=now,
            operator_id=actor,
            reason=reason,
            request_key=request_key,
            request_signature=signature,
        )
    ).inserted_primary_key[0]
    connection.execute(
        tables["batch_allocation_store"].insert(),
        [{"allocation_id": identifier, "store_id": shop} for shop in stores],
    )
    return AllocationVersion(
        identifier,
        batch_id,
        revision,
        mode,
        effective_on,
        now,
        reason,
        request_key,
        signature,
        stores,
    )


def receipt_ownership(
    connection,
    tables,
    batch,
    ids,
    actor,
    request_id,
    entity,
    timezone,
    now,
    *,
    duplicate,
):
    if ids is None:
        return
    if ids:
        require_manager(connection, tables, actor)
    stores = tuple(sorted(set(ids)))
    if duplicate:
        allocation, member = (
            tables["batch_allocation"],
            tables["batch_allocation_store"],
        )
        original = tuple(
            connection.scalars(
                select(member.c.store_id)
                .join(
                    allocation,
                    allocation.c.id == member.c.allocation_id,
                )
                .where(
                    allocation.c.batch_id == batch["id"],
                    allocation.c.request_key == RECEIPT_ASSIGNMENT,
                )
                .order_by(member.c.store_id)
            )
        )
        if original != stores:
            raise BusinessError("receipt_allocation_conflict")
        return
    if stores:
        stores = normalize_stores(connection, tables, entity, stores)
        version = write_version(
            connection,
            tables,
            batch["id"],
            1,
            "from_arrival",
            business_day(batch["received_at"], timezone),
            now,
            actor,
            "receipt",
            stores,
            RECEIPT_ASSIGNMENT,
        )
        log_allocation(connection, tables, version, None, actor, request_id, now, [])


def allocation_item(version):
    return AllocationItem(
        allocation_id=str(version.id),
        revision=version.revision,
        store_ids=[str(shop) for shop in version.stores],
        mode=version.mode,
        effective_on=version.effective_on,
        recorded_at=version.recorded_at.replace(tzinfo=UTC),
        reason=version.reason,
    )


def get_batch(connection, tables, identifier):
    batch = tables["inventory_batch"]
    row = connection.execute(
        select(batch).where(batch.c.id == identifier, batch.c.voided_at.is_(None))
    ).one_or_none()
    if row is None:
        raise BusinessError("batch_not_found", 404)
    return row


def read_batch_allocation(connection, tables, identifier, actor):
    require_manager(connection, tables, actor)
    entity, _, timezone = business_calendar(connection, tables)
    batch = get_batch(connection, tables, identifier)
    versions = allocation_versions(connection, tables, {identifier}, entity)[identifier]
    return BatchAllocation(
        batch_id=str(batch.id),
        batch_no=batch.batch_no,
        arrived_on=business_day(batch.received_at, timezone),
        business_date=business_day(utc_now(), timezone),
        revision=versions[0].revision if versions else 0,
        first_assignment=not any(version.stores for version in versions),
        history=[allocation_item(version) for version in versions],
    )


def log_allocation(
    connection, tables, version, previous, actor, request_id, now, months
):
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.batch_allocation.update",
        entity_type="inventory_batch",
        entity_id=version.batch_id,
        recorded_at=now,
        before_values=allocation_item(previous).model_dump(mode="json")
        if previous
        else None,
        values={
            **allocation_item(version).model_dump(mode="json"),
            "affected_months": months,
        },
    )


def prior_refresh_months(connection, tables, identifier):
    refresh, period = tables["report_refresh"], tables["report_period"]
    return [
        day.strftime("%Y-%m")
        for day in connection.scalars(
            select(period.c.report_month)
            .distinct()
            .join(refresh, refresh.c.period_id == period.c.id)
            .where(
                refresh.c.source_type == "batch_allocation",
                refresh.c.source_id.like(f"{identifier}:%"),
            )
            .order_by(period.c.report_month)
        )
    ]


def version_result(version, months, *, duplicate=False, changed=True):
    return BatchAllocationResult(
        **allocation_item(version).model_dump(),
        affected_months=months,
        duplicate=duplicate,
        changed=changed,
    )


def change_batch_allocation(connection, tables, identifier, command, actor, request_id):
    require_manager(connection, tables, actor)
    entity, _, timezone = business_calendar(connection, tables)
    batch = get_batch(connection, tables, identifier)
    product = tables["product"]
    stock_revision = connection.scalar(
        select(product.c.input_version)
        .where(product.c.id == batch.product_id)
        .with_for_update()
    )
    if not stock_revision:
        raise BusinessError("batch_not_found", 404)
    batch = get_batch(connection, tables, identifier)
    versions = allocation_versions(connection, tables, {identifier}, entity)[identifier]
    previous = versions[0] if versions else None
    stores = tuple(sorted(set(command.store_ids)))
    key = f"edit:{command.request_key}"
    signature = sha256(
        repr((actor, command.revision, command.mode, command.reason, stores)).encode()
    ).hexdigest()
    original = next(
        (version for version in versions if version.request_key == key), None
    )
    if original is not None:
        if original.request_signature != signature:
            raise BusinessError("batch_allocation_request_conflict")
        return version_result(
            original,
            prior_refresh_months(connection, tables, original.id),
            duplicate=True,
        )

    current_revision = previous.revision if previous else 0
    if current_revision != command.revision:
        raise BusinessError("batch_allocation_revision_conflict")
    stores = normalize_stores(connection, tables, entity, stores)
    now = utc_now()
    arrival = business_day(batch.received_at, timezone)
    mode = (
        command.mode if any(version.stores for version in versions) else "from_arrival"
    )
    effective = (
        arrival if mode == "from_arrival" else max(arrival, business_day(now, timezone))
    )
    if (
        previous
        and previous.stores == stores
        and (mode == "from_change_date" or previous.effective_on == arrival)
    ):
        return version_result(previous, [], changed=False)

    version = write_version(
        connection,
        tables,
        identifier,
        current_revision + 1,
        mode,
        effective,
        now,
        actor,
        command.reason,
        stores,
        key,
        signature,
    )
    changes = defaultdict(set)
    with localcontext(prec=48):
        reassign_shares(connection, tables, version, changes)
        if mode == "from_change_date":
            carry_balance(
                connection,
                tables,
                version,
                batch.product_id,
                stock_revision,
                effective,
                changes,
            )
    months = []
    for month, shops in sorted(changes.items()):
        if not shops:
            continue
        months.append(month.strftime("%Y-%m"))
        period = lock_report_month(connection, tables, entity, month)
        for shop in sorted(shops, key=lambda value: value or 0):
            scope = f"store:{shop}" if shop is not None else "company"
            queue_report_refresh(
                connection,
                tables,
                period,
                "batch_allocation",
                f"{version.id}:{month}:{scope}",
                version.revision,
                scope,
            )
    log_allocation(
        connection, tables, version, previous, actor, request_id, now, months
    )
    return version_result(version, months)
