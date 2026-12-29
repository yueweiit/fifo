"""Warehouse receipt of goods traced to their original FIFO allocations."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from functools import partial
from itertools import groupby
from operator import attrgetter
from typing import Annotated
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, func, or_, select, union_all
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from fifo_app.allocations import amount_step, apportion
from fifo_app.contracts import MAX_UNIT_COST, DbId, Quantity
from fifo_app.costs import (
    ZERO,
    ReturnUsage,
    confirmed_adjustment,
    dispatch_batch_costs,
    return_usage,
)
from fifo_app.database import Tables
from fifo_app.fifo import effective_unit_cost, prorated_cost, rebuild_product_fifo
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh

RETURN_CONFIRM = "inventory.return.confirm"
RETURN_COST_READ = "inventory.return.cost.read"


class ReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: DbId
    product_id: DbId
    quantity: Quantity
    received_at: AwareDatetime
    origin_batch_id: DbId | None = None


class ReturnConfirmation(ReturnInput):
    preview_version: DbId
    request_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
    ]
    return_reference: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
    ]
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ] = "matched_return"


class ReturnPreviewPart(BaseModel):
    cost_detail_id: str
    origin_batch_id: str
    origin_batch_no: str
    available_quantity: int
    quantity: int
    original_unit_cost: Decimal | None
    reversed_cost: Decimal | None
    prior_stock_days: int


class ReturnPreview(BaseModel):
    preview_version: str
    currency: str = "CNY"
    quantity: int
    reversed_cost: Decimal | None
    parts: list[ReturnPreviewPart]


class ReturnReceiptPart(BaseModel):
    batch_id: str
    batch_no: str
    origin_batch_id: str
    issue_part_id: str
    quantity: int
    reversed_cost: Decimal | None
    prior_stock_days: int


class ReturnResult(BaseModel):
    adjustment_id: str
    order_id: str
    product_id: str
    return_reference: str
    received_at: datetime
    confirmed_at: datetime
    return_month: str
    currency: str = "CNY"
    quantity: int
    reversed_cost: Decimal | None
    parts: list[ReturnReceiptPart]
    duplicate: bool = False


@dataclass(frozen=True)
class ReturnPick:
    detail_id: int
    issue_part_id: int | None
    component_id: int
    origin_batch_id: int
    origin_batch_no: str
    cost_revision: int
    issued_quantity: int
    available_quantity: int
    quantity: int
    original_unit_cost: Decimal
    reversed_cost: Decimal
    prior_stock_days: int
    allocation_id: int | None
    owner_ids: tuple[int, ...]
    restored_provision: Decimal


@dataclass(frozen=True)
class ReturnPosting:
    adjustment_id: int
    product_id: int
    received_at: datetime
    now: datetime
    day: date
    actor_id: int
    request_id: str


def scoped_return_order(
    connection: Connection,
    tables: Tables,
    order_id: int,
    entity: int,
    actor_id: int,
    *,
    lock: bool,
):
    order, origin, store = (
        tables["sales_order"],
        tables["sales_order_revision"],
        tables["store"],
    )
    query = select(
        order.c.id, order.c.order_scope, order.c.stock_revision_no, order.c.stock_state
    ).where(order.c.id == order_id)
    row = connection.execute(query.with_for_update() if lock else query).one_or_none()
    if row is None:
        raise BusinessError("order_not_found", 404)
    store_id = connection.scalar(
        select(origin.c.store_id)
        .join(store, store.c.id == origin.c.store_id)
        .where(
            origin.c.order_id == row.id,
            origin.c.revision_no == row.stock_revision_no,
            store.c.entity_id == entity,
        )
    )
    if store_id is None or row.order_scope != "sale" or row.stock_state != "posted":
        raise BusinessError("return_original_dispatch_required")
    if not has_permission(connection, tables, actor_id, RETURN_CONFIRM, store_id):
        raise BusinessError("return_permission_denied", 403)
    return row.stock_revision_no, store_id


def return_policy(connection: Connection, tables: Tables, now: datetime):
    policy = tables["warehouse_policy"]
    row = connection.execute(
        select(policy.c.id, policy.c.approval_mode)
        .where(policy.c.kind == "return", policy.c.effective_at <= now)
        .order_by(policy.c.effective_at.desc(), policy.c.revision.desc())
        .limit(1)
    ).one_or_none()
    if row is None:
        raise BusinessError("return_policy_missing")
    return row


def used_issue_parts(
    connection: Connection, tables: Tables, part_ids: set[int], *, through=None
) -> dict:
    if not part_ids:
        return {}
    source, line = tables["return_source"], tables["inventory_adjustment_line"]
    adjustment, cancel = tables["inventory_adjustment"], tables["cancel_source"]
    confirmed = confirmed_adjustment(adjustment)
    if through is not None:
        at, identifier = through
        confirmed = and_(
            confirmed,
            or_(
                adjustment.c.confirmed_at < at,
                and_(adjustment.c.confirmed_at == at, adjustment.c.id <= identifier),
            ),
        )
    used = union_all(
        select(
            source.c.issue_part_id,
            source.c.quantity,
            source.c.reversed_cost.label("amount"),
        )
        .join(line, line.c.id == source.c.adjustment_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(source.c.issue_part_id.in_(part_ids), confirmed),
        select(cancel.c.issue_part_id, cancel.c.quantity, cancel.c.cost_amount)
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .where(
            cancel.c.issue_part_id.in_(part_ids),
            cancel.c.valid_to_rev.is_(None),
            confirmed,
        ),
    ).subquery()
    return {
        row.issue_part_id: (int(row.quantity), row.amount)
        for row in connection.execute(
            select(
                used.c.issue_part_id,
                func.sum(used.c.quantity).label("quantity"),
                func.sum(used.c.amount).label("amount"),
            ).group_by(used.c.issue_part_id)
        )
    }


def inherited_owners(
    connection: Connection, tables: Tables, batch_ids: set[int], day: date, entity: int
) -> dict:
    allocation, share, store = (
        tables[name] for name in ("batch_allocation", "batch_allocation_store", "store")
    )
    ranked = (
        select(
            allocation.c.id,
            allocation.c.batch_id,
            func.row_number()
            .over(
                partition_by=allocation.c.batch_id,
                order_by=allocation.c.revision.desc(),
            )
            .label("position"),
        )
        .where(allocation.c.batch_id.in_(batch_ids), allocation.c.effective_on <= day)
        .subquery()
    )
    rows = connection.execute(
        select(
            ranked.c.id,
            ranked.c.batch_id,
            share.c.store_id,
            store.c.active,
            store.c.entity_id,
        )
        .outerjoin(share, share.c.allocation_id == ranked.c.id)
        .outerjoin(store, store.c.id == share.c.store_id)
        .where(ranked.c.position == 1)
        .order_by(ranked.c.batch_id, share.c.store_id)
    )
    result = {}
    for batch_id, group in groupby(rows, attrgetter("batch_id")):
        owners = list(group)
        ids = (
            tuple(row.store_id for row in owners)
            if all(row.active and row.entity_id == entity for row in owners)
            else ()
        )
        result[batch_id] = owners[0].id, ids
    return result


def check_ungrouped_return_costs(
    connection: Connection,
    tables: Tables,
    picks: list[ReturnPick],
    usage: dict[int, ReturnUsage],
    component_units: dict[int, int],
) -> None:
    picked = defaultdict(lambda: defaultdict(lambda: ZERO))
    for pick in picks:
        if usage[pick.component_id].has_ungrouped:
            picked[pick.component_id][pick.origin_batch_id] += pick.reversed_cost
    if not picked:
        return
    dispatches = dispatch_batch_costs(connection, tables, set(picked))
    for component_id, by_batch in picked.items():
        batches = dispatches[component_id]
        used = usage[component_id]
        if any(
            used.batch_amount[batch_id] + cost > batches[batch_id].amount
            for batch_id, cost in by_batch.items()
        ):
            raise BusinessError("return_cost_requires_review")
        if sum(row.quantity for row in batches.values()) == component_units[
            component_id
        ] and (
            used.amount + sum(by_batch.values(), ZERO)
            > sum((row.amount for row in batches.values()), ZERO)
        ):
            raise BusinessError("return_cost_requires_review")


def pick_return_sources(
    connection: Connection,
    tables: Tables,
    command: ReturnInput,
    order_revision: int,
    received_at: datetime,
    timezone: ZoneInfo,
    entity: int,
    *,
    cancel_component_id: int | None = None,
) -> list[ReturnPick]:
    detail, part, batch = (
        tables[name] for name in ("sale_cost_detail", "issue_part", "inventory_batch")
    )
    component, line = tables["sales_component"], tables["sales_order_line"]
    query = (
        select(
            detail.c.id,
            detail.c.component_id,
            detail.c.batch_id,
            detail.c.quantity,
            detail.c.cost_amount,
            detail.c.unit_cost,
            detail.c.issued_at,
            detail.c.valid_from_rev,
            component.c.units.label("component_units"),
            part.c.id.label("part_id"),
            part.c.quantity.label("part_quantity"),
            part.c.prior_stock_days.label("part_stock_days"),
            part.c.writeoff_amount,
            batch.c.batch_no,
            batch.c.received_at,
            batch.c.prior_stock_days,
            batch.c.currency,
        )
        .select_from(
            detail.join(component, component.c.id == detail.c.component_id)
            .join(line, line.c.id == component.c.line_id)
            .join(batch, batch.c.id == detail.c.batch_id)
            .outerjoin(part, part.c.cost_detail_id == detail.c.id)
        )
        .where(
            component.c.order_id == command.order_id,
            component.c.revision_no == order_revision,
            detail.c.product_id == command.product_id,
            detail.c.valid_to_rev.is_(None),
            detail.c.matched_at <= received_at
            if cancel_component_id is not None
            else detail.c.matched_at < received_at,
            batch.c.voided_at.is_(None),
        )
        .order_by(
            line.c.source_line_key,
            component.c.component_role,
            detail.c.issue_seq.desc()
            if cancel_component_id is not None
            else detail.c.issue_seq,
            detail.c.id,
            part.c.part_no,
        )
    )
    if cancel_component_id is not None:
        query = query.where(component.c.id == cancel_component_id)
    if command.origin_batch_id is not None:
        query = query.where(detail.c.batch_id == command.origin_batch_id)
    rows = connection.execute(query).all()
    used = used_issue_parts(
        connection, tables, {row.part_id for row in rows if row.part_id is not None}
    )
    usage = return_usage(connection, tables, {row.component_id for row in rows})
    component_units = {row.component_id: row.component_units for row in rows}
    component_left = {
        component_id: units - usage[component_id].quantity
        for component_id, units in component_units.items()
    }
    day = received_at.replace(tzinfo=UTC).astimezone(timezone).date()
    ownership = (
        inherited_owners(
            connection, tables, {row.batch_id for row in rows}, day, entity
        )
        if rows and cancel_component_id is None
        else {}
    )
    remaining = command.quantity
    picks = []
    with localcontext(prec=48):
        for _, portions in groupby(rows, attrgetter("id")):
            group = list(portions)
            cumulative = 0
            total_for_previous_parts = ZERO
            if (
                group[0].part_id is not None
                and sum(row.part_quantity for row in group) != group[0].quantity
            ):
                raise BusinessError("return_source_requires_review")
            part_costs = []
            for row in group:
                original_qty = row.part_quantity or row.quantity
                cumulative += original_qty
                cumulative_cost = prorated_cost(
                    row.cost_amount, cumulative, row.quantity
                )
                part_cost = cumulative_cost - total_for_previous_parts
                total_for_previous_parts = cumulative_cost
                part_costs.append((row, original_qty, part_cost))
            if cancel_component_id is not None:
                part_costs.reverse()
            for row, original_qty, part_cost in part_costs:
                used_qty, used_cost = used.get(row.part_id, (0, ZERO))
                available = original_qty - used_qty
                if available < 0:
                    raise BusinessError("return_source_requires_review")
                # A manually documented batch consumes its quantity even without a FIFO group.
                ungrouped = usage[row.component_id].ungrouped_quantity
                if cancel_component_id is not None and ungrouped[row.batch_id]:
                    raise BusinessError("cancel_source_requires_review")
                reserved = min(available, ungrouped[row.batch_id])
                ungrouped[row.batch_id] -= reserved
                available = min(
                    available - reserved, max(0, component_left[row.component_id])
                )
                if available == 0:
                    continue
                if (
                    row.currency != "CNY"
                    or used_cost is None
                    or (row.writeoff_amount and reserved)
                ):
                    raise BusinessError("return_source_requires_review")
                quantity = min(remaining, available)
                reversed_cost = (
                    prorated_cost(
                        part_cost, used_qty + reserved + quantity, original_qty
                    )
                    - prorated_cost(part_cost, used_qty + reserved, original_qty)
                    + prorated_cost(part_cost, used_qty, original_qty)
                    - used_cost
                )
                if (
                    reversed_cost < ZERO
                    or effective_unit_cost(reversed_cost, quantity) > MAX_UNIT_COST
                ):
                    raise BusinessError("return_cost_requires_review")
                writeoff = row.writeoff_amount or ZERO
                restored = prorated_cost(
                    writeoff, used_qty + quantity, original_qty
                ) - prorated_cost(writeoff, used_qty, original_qty)
                if restored > reversed_cost:
                    raise BusinessError("return_provision_exceeds_cost")
                stock_days = row.part_stock_days
                if stock_days is None:
                    issue_day = (
                        row.issued_at.replace(tzinfo=UTC).astimezone(timezone).date()
                    )
                    arrival_day = (
                        row.received_at.replace(tzinfo=UTC).astimezone(timezone).date()
                    )
                    stock_days = row.prior_stock_days + max(
                        0, (issue_day - arrival_day).days
                    )
                allocation_id, owner_ids = ownership.get(row.batch_id, (None, ()))
                picks.append(
                    ReturnPick(
                        row.id,
                        row.part_id,
                        row.component_id,
                        row.batch_id,
                        row.batch_no,
                        row.valid_from_rev,
                        original_qty,
                        available,
                        quantity,
                        row.unit_cost,
                        reversed_cost,
                        stock_days,
                        allocation_id,
                        owner_ids,
                        restored,
                    )
                )
                remaining -= quantity
                component_left[row.component_id] -= quantity
                if remaining == 0:
                    check_ungrouped_return_costs(
                        connection, tables, picks, usage, component_units
                    )
                    return picks
    raise BusinessError("return_quantity_exceeds_source")


def preview_basis(
    command: ReturnInput, received_at: datetime, policy_id: int, picks: list[ReturnPick]
) -> int:
    data = (
        command.order_id,
        command.product_id,
        command.origin_batch_id,
        received_at.isoformat(),
        policy_id,
        [
            (
                pick.detail_id,
                pick.issue_part_id,
                pick.cost_revision,
                pick.available_quantity,
                pick.quantity,
                pick.prior_stock_days,
                pick.allocation_id,
                pick.owner_ids,
                str(pick.restored_provision),
            )
            for pick in picks
        ],
    )
    raw = json.dumps(data, separators=(",", ":")).encode("ascii")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big") or 1


def return_received_at(
    actual_time: datetime, start: datetime, now: datetime
) -> datetime:
    received_at = as_database_time(actual_time)
    if not start <= received_at <= now:
        raise BusinessError("return_date_invalid", 422)
    return received_at


def preview_return(
    connection: Connection, tables: Tables, command: ReturnInput, actor_id: int
) -> ReturnPreview:
    entity, start, timezone = business_calendar(connection, tables)
    now = utc_now()
    received_at = return_received_at(command.received_at, start, now)
    revision, store_id = scoped_return_order(
        connection, tables, command.order_id, entity, actor_id, lock=False
    )
    show_cost = has_permission(connection, tables, actor_id, RETURN_COST_READ, store_id)
    policy = return_policy(connection, tables, now)
    picks = pick_return_sources(
        connection, tables, command, revision, received_at, timezone, entity
    )
    if show_cost:
        unpriced = pending_batches(connection, tables, {command.product_id})
        show_cost = not any(pick.origin_batch_id in unpriced for pick in picks)
    with localcontext(prec=48):
        return ReturnPreview(
            preview_version=str(preview_basis(command, received_at, policy.id, picks)),
            quantity=command.quantity,
            reversed_cost=sum((pick.reversed_cost for pick in picks), ZERO)
            if show_cost
            else None,
            parts=[
                ReturnPreviewPart(
                    cost_detail_id=str(pick.detail_id),
                    origin_batch_id=str(pick.origin_batch_id),
                    origin_batch_no=pick.origin_batch_no,
                    available_quantity=pick.available_quantity,
                    quantity=pick.quantity,
                    original_unit_cost=pick.original_unit_cost if show_cost else None,
                    reversed_cost=pick.reversed_cost if show_cost else None,
                    prior_stock_days=pick.prior_stock_days,
                )
                for pick in picks
            ],
        )


def write_return_inventory(
    connection: Connection,
    tables: Tables,
    posting: ReturnPosting,
    *,
    quantity: int,
    unit_cost: Decimal,
    prior_stock_days: int,
    owner_ids: tuple[int, ...],
    restored_provision: Decimal = ZERO,
) -> tuple[int, int, int | None]:
    batch_id = connection.execute(
        tables["inventory_batch"]
        .insert()
        .values(
            product_id=posting.product_id,
            batch_no=f"RT-{uuid4().hex}",
            receipt_type="return",
            received_at=posting.received_at,
            created_at=posting.now,
            quantity=quantity,
            remaining_qty=quantity,
            unit_cost=unit_cost,
            currency="CNY",
            prior_stock_days=prior_stock_days,
        )
    ).inserted_primary_key[0]
    line_id = connection.execute(
        tables["inventory_adjustment_line"]
        .insert()
        .values(
            adjustment_id=posting.adjustment_id,
            product_id=posting.product_id,
            batch_id=batch_id,
            qty_delta=quantity,
            unit_cost=unit_cost,
            currency="CNY",
            provision_delta=restored_provision,
        )
    ).inserted_primary_key[0]
    owner_id = None
    if owner_ids:
        owner_id = connection.execute(
            tables["batch_allocation"]
            .insert()
            .values(
                batch_id=batch_id,
                revision=1,
                mode="from_arrival",
                effective_on=posting.day,
                recorded_at=posting.now,
                operator_id=posting.actor_id,
                reason="inherited_on_return",
            )
        ).inserted_primary_key[0]
        connection.execute(
            tables["batch_allocation_store"].insert(),
            [
                {"allocation_id": owner_id, "store_id": store_id}
                for store_id in owner_ids
            ],
        )
    connection.execute(
        tables["stock_movement"]
        .insert()
        .values(
            product_id=posting.product_id,
            qty_delta=quantity,
            source_type="inventory_adjustment_line",
            source_line_id=line_id,
            action="return",
            posting_key=f"return:{line_id}",
            effective_at=posting.received_at,
            recorded_at=posting.now,
            actor_type="user",
            actor_id=str(posting.actor_id),
            request_id=posting.request_id,
        )
    )
    return batch_id, line_id, owner_id


def write_return_part(
    connection: Connection,
    tables: Tables,
    command: ReturnConfirmation,
    pick: ReturnPick,
    posting: ReturnPosting,
    version: int,
) -> None:
    part_id = record_issue_part(connection, tables, pick, posting.product_id)
    batch_id, line_id, allocation_id = write_return_inventory(
        connection,
        tables,
        posting,
        quantity=pick.quantity,
        unit_cost=effective_unit_cost(pick.reversed_cost, pick.quantity),
        prior_stock_days=pick.prior_stock_days,
        owner_ids=pick.owner_ids,
        restored_provision=pick.restored_provision,
    )
    movement = restore_return_provision(
        connection,
        tables,
        posting,
        batch_id,
        allocation_id,
        pick.owner_ids,
        version,
        pick.restored_provision,
    )
    connection.execute(
        tables["return_source"]
        .insert()
        .values(
            adjustment_line_id=line_id,
            product_id=posting.product_id,
            batch_id=batch_id,
            issue_part_id=part_id,
            component_id=pick.component_id,
            origin_batch_id=pick.origin_batch_id,
            quantity=pick.quantity,
            unit_cost=pick.original_unit_cost,
            reversed_cost=pick.reversed_cost,
            restored_provision=pick.restored_provision,
            restore_movement_id=movement,
            currency="CNY",
            cost_revision=pick.cost_revision,
            match_method="batch_selected"
            if command.origin_batch_id is not None
            else "recommended",
            preview_version=command.preview_version,
            suggested_allocation_id=pick.allocation_id,
            owner_choice="inherited" if pick.owner_ids else "unallocated",
        )
    )


def restore_return_provision(
    connection, tables, posting, batch_id, allocation_id, owner_ids, version, amount
):
    if not amount:
        return None
    movement_id = connection.execute(
        tables["provision_movement"]
        .insert()
        .values(
            batch_id=batch_id,
            product_id=posting.product_id,
            business_date=posting.day,
            movement_type="return_restore",
            amount=amount,
            source_key=f"return:{posting.adjustment_id}",
            calc_revision=version,
            policy_revision=None,
            rule_revision=None,
        )
    ).inserted_primary_key[0]
    if allocation_id is not None:
        with localcontext(prec=48):
            shares = apportion(amount, dict.fromkeys(owner_ids, 1), amount_step(amount))
        connection.execute(
            tables["provision_share"].insert(),
            [
                {
                    "movement_id": movement_id,
                    "allocation_id": allocation_id,
                    "batch_id": batch_id,
                    "store_id": store,
                    "amount": share,
                }
                for store, share in shares.items()
            ],
        )
    return movement_id


def write_return_parts(connection, tables, command, posting, picks, version):
    for pick in picks:
        write_return_part(connection, tables, command, pick, posting, version)


def record_issue_part(connection, tables, pick: ReturnPick, product_id: int) -> int:
    if pick.issue_part_id is not None:
        return pick.issue_part_id
    return connection.execute(
        tables["issue_part"]
        .insert()
        .values(
            cost_detail_id=pick.detail_id,
            component_id=pick.component_id,
            product_id=product_id,
            batch_id=pick.origin_batch_id,
            part_no=1,
            quantity=pick.issued_quantity,
            prior_stock_days=pick.prior_stock_days,
            writeoff_amount=ZERO,
        )
    ).inserted_primary_key[0]


def return_result(
    connection: Connection,
    tables: Tables,
    result,
    command: ReturnConfirmation,
    timezone: ZoneInfo,
    action_key: str,
    received_at: datetime,
    *,
    duplicate: bool,
    show_cost: bool,
) -> ReturnResult:
    if (
        result["kind"] != "return"
        or result["confirmed_at"] is None
        or result["source_action_key"] != action_key
        or result["effective_at"] != received_at
        or result["reason"] != command.reason
        or result["product_id"] != command.product_id
    ):
        raise BusinessError("return_request_conflict")
    batch, source, line = (
        tables[name]
        for name in ("inventory_batch", "return_source", "inventory_adjustment_line")
    )
    parts = connection.execute(
        select(
            source.c.issue_part_id,
            source.c.origin_batch_id,
            source.c.quantity,
            source.c.reversed_cost,
            source.c.match_method,
            source.c.preview_version,
            batch.c.id,
            batch.c.batch_no,
            batch.c.prior_stock_days,
        )
        .select_from(
            line.join(source, source.c.adjustment_line_id == line.c.id).join(
                batch, batch.c.id == source.c.batch_id
            )
        )
        .where(line.c.adjustment_id == result["id"])
        .order_by(line.c.id)
    ).all()
    expected_method = (
        "batch_selected" if command.origin_batch_id is not None else "recommended"
    )
    if sum(part.quantity for part in parts) != command.quantity or any(
        part.preview_version != command.preview_version
        or part.match_method != expected_method
        or (
            command.origin_batch_id is not None
            and part.origin_batch_id != command.origin_batch_id
        )
        for part in parts
    ):
        raise BusinessError("return_request_conflict")
    if show_cost:
        unpriced = pending_batches(connection, tables, {command.product_id})
        show_cost = not any(part.origin_batch_id in unpriced for part in parts)
    with localcontext(prec=48):
        return ReturnResult(
            adjustment_id=str(result["id"]),
            order_id=str(command.order_id),
            product_id=str(command.product_id),
            return_reference=command.return_reference,
            received_at=received_at.replace(tzinfo=UTC),
            confirmed_at=result["confirmed_at"].replace(tzinfo=UTC),
            return_month=received_at.replace(tzinfo=UTC)
            .astimezone(timezone)
            .strftime("%Y-%m"),
            quantity=command.quantity,
            reversed_cost=sum((part.reversed_cost for part in parts), ZERO)
            if show_cost
            else None,
            duplicate=duplicate,
            parts=[
                ReturnReceiptPart(
                    batch_id=str(part.id),
                    batch_no=part.batch_no,
                    origin_batch_id=str(part.origin_batch_id),
                    issue_part_id=str(part.issue_part_id),
                    quantity=part.quantity,
                    reversed_cost=part.reversed_cost if show_cost else None,
                    prior_stock_days=part.prior_stock_days,
                )
                for part in parts
            ],
        )


def insert_return_adjustment(
    connection: Connection, tables: Tables, values: dict
) -> int:
    try:
        return connection.execute(
            tables["inventory_adjustment"].insert().values(**values)
        ).inserted_primary_key[0]
    except IntegrityError as error:
        if error.orig.args[0] == 1062:
            raise BusinessError("return_request_conflict") from error
        raise


def confirm_return(
    connection: Connection,
    tables: Tables,
    command: ReturnConfirmation,
    actor_id: int,
    request_id: str,
) -> ReturnResult:
    entity, start, timezone = business_calendar(connection, tables)
    now = utc_now()
    received_at = return_received_at(command.received_at, start, now)
    revision, store = scoped_return_order(
        connection, tables, command.order_id, entity, actor_id, lock=True
    )
    show_cost = has_permission(connection, tables, actor_id, RETURN_COST_READ, store)
    adjustment = tables["inventory_adjustment"]
    action_key = (
        f"return:{command.order_id}:{command.product_id}:{command.return_reference}"
    )
    existing = (
        connection.execute(
            select(adjustment).where(
                or_(
                    adjustment.c.request_key == command.request_key,
                    adjustment.c.source_action_key == action_key,
                )
            )
        )
        .mappings()
        .all()
    )
    if existing:
        if len(existing) > 1:
            raise BusinessError("return_request_conflict")
        return return_result(
            connection,
            tables,
            existing[0],
            command,
            timezone,
            action_key,
            received_at,
            duplicate=True,
            show_cost=show_cost,
        )

    version = lock_products(connection, tables, {command.product_id})[
        command.product_id
    ]
    if (
        connection.scalar(
            select(adjustment.c.id).where(
                adjustment.c.source_action_key
                == f"return_manual:{command.return_reference}"
            )
        )
        is not None
    ):
        raise BusinessError("return_request_conflict")
    policy = return_policy(connection, tables, now)
    if policy.approval_mode != "direct":
        raise BusinessError("return_dual_approval_required")
    picks = pick_return_sources(
        connection, tables, command, revision, received_at, timezone, entity
    )
    if preview_basis(command, received_at, policy.id, picks) != command.preview_version:
        raise BusinessError("return_preview_stale")
    values = {
        "product_id": command.product_id,
        "kind": "return",
        "request_key": command.request_key,
        "source_action_key": action_key,
        "confirmed_at": now,
        "effective_at": received_at,
        "recorded_at": now,
        "actor_id": actor_id,
        "policy_id": policy.id,
        "approval_mode": policy.approval_mode,
        "confirmed_by": actor_id,
        "reason": command.reason,
    }
    adjustment_id = insert_return_adjustment(connection, tables, values)
    day = received_at.replace(tzinfo=UTC).astimezone(timezone).date()
    posting = ReturnPosting(
        adjustment_id, command.product_id, received_at, now, day, actor_id, request_id
    )
    rebuild_product_fifo(
        connection,
        tables,
        product_id=command.product_id,
        old_version=version,
        source_key=f"return:{adjustment_id}",
        effective_at=received_at,
        recorded_at=now,
        record_sources=partial(
            write_return_parts, connection, tables, command, posting, picks
        ),
    )
    period = lock_report_month(connection, tables, entity, day.replace(day=1))
    queue_report_refresh(
        connection,
        tables,
        period,
        "inventory_return",
        adjustment_id,
        1,
        f"store:{store}",
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="inventory.return.confirm",
        entity_type="inventory_adjustment",
        entity_id=adjustment_id,
        recorded_at=now,
        values={
            "product_id": str(command.product_id),
            "order_id": str(command.order_id),
            "quantity": command.quantity,
            "return_reference": command.return_reference,
            "source_count": len(picks),
        },
    )
    return return_result(
        connection,
        tables,
        {**values, "id": adjustment_id},
        command,
        timezone,
        action_key,
        received_at,
        duplicate=False,
        show_cost=show_cost,
    )
