"""Manual return evidence, inventory posting, and original-sale attribution."""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Connection

from fifo_app.contracts import MAX_QUANTITY, MONEY_STEP, DbId, Money, Quantity
from fifo_app.costs import (
    ZERO,
    confirmed_adjustment,
    dispatch_batch_costs,
    return_usage,
)
from fifo_app.database import Tables
from fifo_app.fifo import purchase_total, rebuild_product_fifo
from fifo_app.oa_client import month_start
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.profit_loss import month_bounds
from fifo_app.report_periods import lock_report_month, queue_report_refresh
from fifo_app.returns import (
    ReturnPosting,
    inherited_owners,
    insert_return_adjustment,
    restore_return_provision,
    return_policy,
    return_received_at,
    scoped_return_order,
    write_return_inventory,
)

MANUAL_RETURN_CONFIRM = "inventory.return.manual.confirm"
UNATTRIBUTED_RETURN_READ = "reports.returns.unattributed.read"
Reference = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
]
Evidence = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ManualReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: DbId
    quantity: Quantity
    received_at: AwareDatetime
    original_unit_cost: Money
    prior_stock_days: Annotated[int, Field(ge=0, le=MAX_QUANTITY, strict=True)]
    restored_provision: Money
    return_reference: Reference
    evidence: Evidence
    request_key: Reference
    order_id: DbId | None = None
    component_id: DbId | None = None
    origin_batch_id: DbId | None = None


class ManualReturnAttribution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    component_id: DbId
    evidence: Evidence


class ManualReturnResult(BaseModel):
    adjustment_id: str
    batch_id: str
    batch_no: str
    product_id: str
    component_id: str | None
    origin_batch_id: str | None
    return_reference: str
    received_at: datetime
    confirmed_at: datetime
    return_month: str
    quantity: int
    original_unit_cost: Decimal
    prior_stock_days: int
    restored_provision: Decimal
    inventory_cost_cny: Decimal
    reversed_cost: Decimal | None
    attribution_state: Literal["attributed", "unattributed"]
    duplicate: bool = False


class UnattributedReturnItem(ManualReturnResult):
    evidence: str
    local_sku: str | None
    product_name: str


class UnattributedReturnReport(BaseModel):
    month: str
    currency: Literal["CNY"] = "CNY"
    pending_count: int
    pending_quantity: int
    pending_cost_cny: Decimal
    items: list[UnattributedReturnItem]
    next_after_adjustment_id: str | None


def require_manual_return(
    connection: Connection, tables: Tables, actor_id: int
) -> None:
    if not has_permission(connection, tables, actor_id, MANUAL_RETURN_CONFIRM):
        raise BusinessError("manual_return_permission_denied", 403)


def verified_component(
    connection, tables, component_id: int, product_id: int, entity: int, actor_id: int
):
    component = tables["sales_component"]
    row = connection.execute(
        select(component.c.order_id, component.c.revision_no, component.c.units).where(
            component.c.id == component_id, component.c.product_id == product_id
        )
    ).one_or_none()
    if row is None:
        raise BusinessError("manual_return_sale_evidence_invalid")
    revision, store_id = scoped_return_order(
        connection, tables, row.order_id, entity, actor_id, lock=True
    )
    if row.revision_no != revision:
        raise BusinessError("manual_return_sale_evidence_invalid")
    return row, store_id


def check_sale_balance(
    connection,
    tables,
    component_id: int,
    sale_units: int,
    origin_batch_id: int | None,
    quantity: int,
    cost: Decimal,
    received_at: datetime,
) -> None:
    component, order = tables["sales_component"], tables["sales_order"]
    dispatched_at = connection.scalar(
        select(func.coalesce(order.c.logistics_at, order.c.paid_at))
        .join(component, component.c.order_id == order.c.id)
        .where(
            component.c.id == component_id,
            component.c.revision_no == order.c.stock_revision_no,
        )
    )
    if dispatched_at is None or dispatched_at >= received_at:
        raise BusinessError("manual_return_sale_evidence_invalid")
    used = return_usage(connection, tables, {component_id})[component_id]
    if used.quantity + quantity > sale_units:
        raise BusinessError("return_quantity_exceeds_source")
    batches = dispatch_batch_costs(connection, tables, {component_id})[component_id]
    product_id = connection.scalar(
        select(component.c.product_id).where(component.c.id == component_id)
    )
    unpriced = pending_batches(connection, tables, {product_id}).intersection(batches)
    if unpriced and (origin_batch_id is None or origin_batch_id in unpriced):
        raise BusinessError("manual_return_use_matched")
    with localcontext(prec=48):
        fully_costed = sum(row.quantity for row in batches.values()) == sale_units
        if fully_costed and used.amount + cost > sum(
            (row.amount for row in batches.values()), ZERO
        ):
            raise BusinessError("return_cost_requires_review")
        if origin_batch_id is not None and fully_costed:
            basis = batches.get(origin_batch_id)
            if (
                basis is None
                or used.batch_quantity[origin_batch_id] + quantity > basis.quantity
            ):
                raise BusinessError("return_quantity_exceeds_source")
            if used.batch_amount[origin_batch_id] + cost > basis.amount:
                raise BusinessError("return_cost_requires_review")


def manual_return_facts(tables: Tables):
    adjustment, line, source, batch, product = (
        tables[name]
        for name in (
            "inventory_adjustment",
            "inventory_adjustment_line",
            "return_source",
            "inventory_batch",
            "product",
        )
    )
    return (
        select(
            adjustment.c.id.label("adjustment_id"),
            adjustment.c.effective_at,
            adjustment.c.confirmed_at,
            source.c.id.label("source_id"),
            source.c.product_id,
            source.c.component_id,
            source.c.origin_batch_id,
            source.c.manual_ref,
            source.c.manual_note,
            source.c.quantity,
            source.c.unit_cost,
            source.c.reversed_cost,
            source.c.restored_provision,
            source.c.preview_version,
            batch.c.id.label("batch_id"),
            batch.c.batch_no,
            batch.c.prior_stock_days,
            product.c.local_sku,
            product.c.name.label("product_name"),
        )
        .select_from(
            adjustment.join(line, line.c.adjustment_id == adjustment.c.id)
            .join(source, source.c.adjustment_line_id == line.c.id)
            .join(batch, batch.c.id == source.c.batch_id)
            .join(product, product.c.id == source.c.product_id)
        )
        .where(
            adjustment.c.kind == "return",
            source.c.match_method == "manual_history",
            confirmed_adjustment(adjustment),
        )
    )


def return_result(
    row, timezone: ZoneInfo, *, duplicate: bool = False
) -> ManualReturnResult:
    local_time = row.effective_at.replace(tzinfo=UTC).astimezone(timezone)
    return ManualReturnResult(
        adjustment_id=str(row.adjustment_id),
        batch_id=str(row.batch_id),
        batch_no=row.batch_no,
        product_id=str(row.product_id),
        component_id=str(row.component_id) if row.component_id is not None else None,
        origin_batch_id=str(row.origin_batch_id)
        if row.origin_batch_id is not None
        else None,
        return_reference=row.manual_ref,
        received_at=row.effective_at.replace(tzinfo=UTC),
        confirmed_at=row.confirmed_at.replace(tzinfo=UTC),
        return_month=local_time.strftime("%Y-%m"),
        quantity=row.quantity,
        original_unit_cost=row.unit_cost,
        prior_stock_days=row.prior_stock_days,
        restored_provision=row.restored_provision,
        inventory_cost_cny=purchase_total(row.quantity, row.unit_cost, ZERO, ZERO),
        reversed_cost=row.reversed_cost,
        attribution_state="attributed"
        if row.component_id is not None
        else "unattributed",
        duplicate=duplicate,
    )


def manual_input_version(command: ManualReturnInput, received_at: datetime) -> int:
    fields = command.model_dump(
        mode="json",
        exclude={
            "order_id",  # The component already identifies the sale in existing requests.
            "request_key",
            "received_at",
            "original_unit_cost",
            "restored_provision",
        },
    )
    fields.update(
        received_at=received_at.isoformat(),
        original_unit_cost=str(
            (command.original_unit_cost or ZERO).quantize(MONEY_STEP)
        ),
        restored_provision=str(
            (command.restored_provision or ZERO).quantize(MONEY_STEP)
        ),
    )
    data = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    return int.from_bytes(hashlib.sha256(data).digest()[:8], "big") or 1


def confirm_manual_return(
    connection: Connection,
    tables: Tables,
    command: ManualReturnInput,
    actor_id: int,
    request_id: str,
) -> ManualReturnResult:
    require_manual_return(connection, tables, actor_id)
    entity, start, timezone = business_calendar(connection, tables)
    now = utc_now()
    received_at = return_received_at(command.received_at, start, now)
    sale, store_id = (
        (None, None)
        if command.component_id is None
        else verified_component(
            connection,
            tables,
            command.component_id,
            command.product_id,
            entity,
            actor_id,
        )
    )
    if command.order_id is not None and (
        sale is None or sale.order_id != command.order_id
    ):
        raise BusinessError("manual_return_order_mismatch")
    version = lock_products(connection, tables, {command.product_id})[
        command.product_id
    ]
    input_version = manual_input_version(command, received_at)
    adjustment, source = tables["inventory_adjustment"], tables["return_source"]
    action_key = f"return_manual:{command.return_reference}"
    action = adjustment.c.source_action_key
    matched_reference = and_(
        adjustment.c.product_id == command.product_id,
        action.startswith("return:"),
        func.substring(
            action, func.char_length(func.substring_index(action, ":", 3)) + 2
        )
        == command.return_reference,
    )
    prior = connection.scalars(
        select(adjustment.c.id).where(
            or_(
                adjustment.c.request_key == command.request_key,
                action == action_key,
                matched_reference,
            )
        )
    ).all()
    if prior:
        if len(prior) != 1:
            raise BusinessError("return_request_conflict")
        row = connection.execute(
            manual_return_facts(tables).where(adjustment.c.id == prior[0])
        ).one_or_none()
        if (
            row is None
            or row.manual_ref != command.return_reference
            or row.product_id != command.product_id
            or row.preview_version != input_version
        ):
            raise BusinessError("return_request_conflict")
        return return_result(row, timezone, duplicate=True)

    policy = return_policy(connection, tables, now)
    if policy.approval_mode != "direct":
        raise BusinessError("return_dual_approval_required")
    total = purchase_total(command.quantity, command.original_unit_cost, ZERO, ZERO)
    if command.restored_provision > total:
        raise BusinessError("return_provision_exceeds_cost", 422)
    if sale is not None:
        check_sale_balance(
            connection,
            tables,
            command.component_id,
            sale.units,
            command.origin_batch_id,
            command.quantity,
            total,
            received_at,
        )
    day = received_at.replace(tzinfo=UTC).astimezone(timezone).date()
    original_allocation, owners = None, ()
    if command.origin_batch_id is not None:
        if sale is None and command.origin_batch_id in pending_batches(
            connection, tables, {command.product_id}
        ):
            raise BusinessError("manual_return_use_matched")
        batch = tables["inventory_batch"]
        exists = connection.scalar(
            select(batch.c.id).where(
                batch.c.id == command.origin_batch_id,
                batch.c.product_id == command.product_id,
                batch.c.received_at < received_at,
            )
        )
        if exists is None:
            raise BusinessError("manual_return_origin_batch_invalid")
        original_allocation, owners = inherited_owners(
            connection, tables, {command.origin_batch_id}, day, entity
        ).get(command.origin_batch_id, (None, ()))
    adjustment_id = insert_return_adjustment(
        connection,
        tables,
        {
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
            "reason": "manual_history",
        },
    )
    posting = ReturnPosting(
        adjustment_id, command.product_id, received_at, now, day, actor_id, request_id
    )
    batch_id, line_id, allocation_id = write_return_inventory(
        connection,
        tables,
        posting,
        quantity=command.quantity,
        unit_cost=command.original_unit_cost,
        prior_stock_days=command.prior_stock_days,
        owner_ids=owners,
        restored_provision=command.restored_provision,
    )
    rebuild_product_fifo(
        connection,
        tables,
        product_id=command.product_id,
        old_version=version,
        source_key=f"return:{adjustment_id}",
        effective_at=received_at,
        recorded_at=now,
    )
    movement_id = restore_return_provision(
        connection,
        tables,
        posting,
        batch_id,
        allocation_id,
        owners,
        version + 1,
        command.restored_provision,
    )
    connection.execute(
        source.insert().values(
            adjustment_line_id=line_id,
            product_id=command.product_id,
            batch_id=batch_id,
            component_id=command.component_id,
            origin_batch_id=command.origin_batch_id,
            manual_ref=command.return_reference,
            manual_note=command.evidence,
            quantity=command.quantity,
            unit_cost=command.original_unit_cost,
            reversed_cost=total if sale is not None else None,
            restored_provision=command.restored_provision,
            currency="CNY",
            match_method="manual_history",
            preview_version=input_version,
            suggested_allocation_id=original_allocation,
            owner_choice="inherited" if owners else "unallocated",
            restore_movement_id=movement_id,
        )
    )
    period = lock_report_month(connection, tables, entity, day.replace(day=1))
    queue_report_refresh(
        connection,
        tables,
        period,
        "inventory_return",
        adjustment_id,
        1,
        f"store:{store_id}" if store_id is not None else "global",
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="inventory.return.manual.confirm",
        entity_type="inventory_adjustment",
        entity_id=adjustment_id,
        recorded_at=now,
        values={
            "product_id": str(command.product_id),
            "return_reference": command.return_reference,
            "component_id": command.component_id,
            "quantity": command.quantity,
            "prior_stock_days": command.prior_stock_days,
            "unit_cost": str(command.original_unit_cost),
            "restored_provision": str(command.restored_provision),
        },
    )
    row = connection.execute(
        manual_return_facts(tables).where(adjustment.c.id == adjustment_id)
    ).one()
    return return_result(row, timezone)


def assign_manual_return(
    connection: Connection,
    tables: Tables,
    adjustment_id: int,
    command: ManualReturnAttribution,
    actor_id: int,
    request_id: str,
) -> ManualReturnResult:
    require_manual_return(connection, tables, actor_id)
    entity, _, timezone = business_calendar(connection, tables)
    adjustment, source = tables["inventory_adjustment"], tables["return_source"]
    query = manual_return_facts(tables).where(adjustment.c.id == adjustment_id)
    row = connection.execute(query).one_or_none()
    if row is None:
        raise BusinessError("manual_return_not_found", 404)
    sale, store_id = verified_component(
        connection, tables, command.component_id, row.product_id, entity, actor_id
    )
    product = tables["product"]
    connection.execute(
        select(product.c.id).where(product.c.id == row.product_id).with_for_update()
    ).scalar_one()
    row = connection.execute(query).one_or_none()
    if row is None:
        raise BusinessError("manual_return_not_found", 404)
    if row.component_id is not None:
        if row.component_id == command.component_id:
            return return_result(row, timezone, duplicate=True)
        raise BusinessError("manual_return_attribution_conflict")
    total = purchase_total(row.quantity, row.unit_cost, ZERO, ZERO)
    check_sale_balance(
        connection,
        tables,
        command.component_id,
        sale.units,
        row.origin_batch_id,
        row.quantity,
        total,
        row.effective_at,
    )
    connection.execute(
        source.update()
        .where(source.c.id == row.source_id)
        .values(component_id=command.component_id, reversed_cost=total)
    )
    month = (
        row.effective_at.replace(tzinfo=UTC).astimezone(timezone).date().replace(day=1)
    )
    period = lock_report_month(connection, tables, entity, month)
    queue_report_refresh(
        connection,
        tables,
        period,
        "inventory_return_attribution",
        adjustment_id,
        1,
        f"store:{store_id}",
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="inventory.return.attribute",
        entity_type="inventory_adjustment",
        entity_id=adjustment_id,
        recorded_at=utc_now(),
        values={
            "component_id": command.component_id,
            "evidence": command.evidence,
            "reversed_cost": str(total),
        },
    )
    return return_result(connection.execute(query).one(), timezone)


def read_unattributed_returns(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    month_value: str,
    after_adjustment_id: int,
    limit: int,
) -> UnattributedReturnReport:
    if not has_permission(connection, tables, actor_id, UNATTRIBUTED_RETURN_READ):
        raise BusinessError("report_permission_denied", 403)
    _, _, timezone = business_calendar(connection, tables)
    start, end, _ = month_bounds(month_start(month_value), timezone)
    adjustment, source = tables["inventory_adjustment"], tables["return_source"]
    pending = manual_return_facts(tables).where(
        source.c.component_id.is_(None),
        adjustment.c.effective_at >= start,
        adjustment.c.effective_at < end,
    )
    facts = pending.subquery()
    count, quantity, amount = connection.execute(
        select(
            func.count(),
            func.coalesce(func.sum(facts.c.quantity), 0),
            func.coalesce(func.sum(facts.c.quantity * facts.c.unit_cost), ZERO),
        )
    ).one()
    page = connection.execute(
        pending.where(adjustment.c.id > after_adjustment_id)
        .order_by(adjustment.c.id)
        .limit(limit + 1)
    ).all()
    return UnattributedReturnReport(
        month=month_value,
        pending_count=count,
        pending_quantity=int(quantity),
        pending_cost_cny=amount,
        items=[
            UnattributedReturnItem(
                **return_result(row, timezone).model_dump(),
                evidence=row.manual_note,
                local_sku=row.local_sku,
                product_name=row.product_name,
            )
            for row in page[:limit]
        ],
        next_after_adjustment_id=str(page[limit - 1].adjustment_id)
        if len(page) > limit
        else None,
    )
