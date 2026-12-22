"""Finance confirmation of refunds observed on Jingzhi orders."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, case, func, select
from sqlalchemy.engine import Connection

from fifo_app.allocations import CENT, apportion_order_components
from fifo_app.contracts import MAX_QUANTITY, Money
from fifo_app.database import Tables
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh

REFUND_CONFIRM = "sales.refund.confirm"
REFUND_ALLOCATED = "actual_units"
WITHDRAWAL_PENDING = "refund_flag_pending"


def refund_date_input(value: object) -> object:
    if (
        type(value) is date
        or isinstance(value, str)
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
    ):
        return value
    raise ValueError("Use an actual refund date in YYYY-MM-DD format")


RefundAmount = Annotated[Money, Field(gt=0)]
RefundDate = Annotated[
    date, BeforeValidator(refund_date_input, json_schema_input_type=str)
]
RefundRequestKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
]


class RefundInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: RefundAmount
    refunded_on: RefundDate
    order_revision_no: Annotated[int, Field(gt=0, le=MAX_QUANTITY, strict=True)]
    expected_refund_count: Annotated[int, Field(ge=0, le=MAX_QUANTITY, strict=True)]
    request_key: RefundRequestKey


class RefundItem(BaseModel):
    refund_id: str
    refund_no: str
    order_id: str
    revision: int
    order_revision_no: int
    currency: str
    amount: Decimal
    refunded_on: date
    refund_month: str
    received_at: datetime
    confirmed_at: datetime
    confirmed_by: str
    allocation_basis: str
    total_units: int | None
    allocated_amount: Decimal
    unallocated_amount: Decimal
    state: Literal["confirmed", "superseded", "reversed"]
    duplicate: bool = False


class RefundOrder(BaseModel):
    order_id: str
    external_order_no: str
    store_id: str
    order_scope: str
    refund_state: str
    refund_review_state: str
    order_revision_no: int | None
    currency: str | None
    original_amount: Decimal | None
    paid_at: datetime | None


class RefundContext(RefundOrder):
    expected_refund_count: int
    confirmed_amount: Decimal
    refunds: list[RefundItem]


class RefundQueue(BaseModel):
    items: list[RefundOrder]
    next_after_id: str | None


def refund_order_query(tables: Tables):
    order, origin = tables["sales_order"], tables["sales_order_revision"]
    first_paid = (
        select(func.min(origin.c.revision_no))
        .where(
            origin.c.order_id == order.c.id,
            origin.c.paid_at.is_not(None),
            origin.c.store_id.is_not(None),
        )
        .correlate(order)
        .scalar_subquery()
    )
    return select(
        order.c.id,
        order.c.external_order_no,
        order.c.order_scope,
        order.c.refund_state,
        order.c.refund_review_state,
        origin.c.revision_no,
        origin.c.currency,
        origin.c.source_order_amount,
        case(
            (order.c.applied_revision_no.is_not(None), order.c.paid_at),
            else_=origin.c.paid_at,
        ).label("paid_at"),
        origin.c.source_version,
        func.coalesce(origin.c.store_id, order.c.store_id).label("store_id"),
    ).select_from(
        order.outerjoin(
            origin,
            and_(
                origin.c.order_id == order.c.id,
                origin.c.revision_no
                == func.coalesce(order.c.applied_revision_no, first_paid),
            ),
        )
    )


def refund_order_model(row) -> RefundOrder:
    return RefundOrder(
        order_id=str(row.id),
        external_order_no=row.external_order_no,
        store_id=str(row.store_id),
        order_scope=row.order_scope,
        refund_state=row.refund_state,
        refund_review_state=row.refund_review_state,
        order_revision_no=row.revision_no,
        currency=row.currency,
        original_amount=row.source_order_amount,
        paid_at=row.paid_at.replace(tzinfo=UTC) if row.paid_at is not None else None,
    )


def require_refund_scope(
    connection: Connection,
    tables: Tables,
    entity: int,
    actor: int,
    store_id: int | None,
) -> None:
    store = tables["store"]
    if store_id is None or not has_permission(
        connection, tables, actor, REFUND_CONFIRM, store_id
    ):
        raise BusinessError("refund_permission_denied", 403)
    if (
        connection.scalar(
            select(store.c.id).where(
                store.c.id == store_id, store.c.entity_id == entity
            )
        )
        is None
    ):
        raise BusinessError("store_not_found", 404)


def require_order_refund_scope(connection, tables, entity, actor_id, order_id):
    order = tables["sales_order"]
    row = connection.execute(
        refund_order_query(tables).where(order.c.id == order_id)
    ).one_or_none()
    if row is None:
        raise BusinessError("order_not_found", 404)
    require_refund_scope(connection, tables, entity, actor_id, row.store_id)
    return row.store_id


def read_refund_queue(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    store_id: int,
    state: Literal["pending", "confirmed"],
    after_id: int,
    limit: int,
) -> RefundQueue:
    entity, _, _ = business_calendar(connection, tables)
    require_refund_scope(connection, tables, entity, actor_id, store_id)
    orders = refund_order_query(tables).subquery()
    rows = connection.execute(
        select(orders)
        .where(
            orders.c.store_id == store_id,
            orders.c.refund_review_state == state,
            orders.c.id > after_id,
        )
        .order_by(orders.c.id)
        .limit(limit + 1)
    ).all()
    return RefundQueue(
        items=[refund_order_model(row) for row in rows[:limit]],
        next_after_id=str(rows[limit - 1].id) if len(rows) > limit else None,
    )


def refund_heads(tables: Tables, *columns):
    refund, revision = tables["sales_refund"], tables["sales_refund_revision"]
    return select(*columns).select_from(
        refund.join(
            revision,
            and_(
                refund.c.id == revision.c.refund_id,
                refund.c.order_id == revision.c.order_id,
                refund.c.applied_revision_no == revision.c.revision_no,
            ),
        )
    )


def active_refund_facts(tables: Tables, *columns):
    return refund_heads(tables, *columns).where(
        tables["sales_refund_revision"].c.state == "confirmed"
    )


def active_refunds_for_store(connection, tables, order_id, store_id):
    refund, revision, origin = (
        tables[name]
        for name in ("sales_refund", "sales_refund_revision", "sales_order_revision")
    )
    return (
        connection.execute(
            active_refund_facts(tables, revision, refund.c.source_refund_key)
            .join(
                origin,
                and_(
                    origin.c.order_id == revision.c.order_id,
                    origin.c.revision_no == revision.c.order_revision_no,
                ),
            )
            .where(revision.c.order_id == order_id, origin.c.store_id == store_id)
            .order_by(refund.c.id)
        )
        .mappings()
        .all()
    )


def pending_withdrawal(tables: Tables, order_id):
    revision = tables["sales_order_revision"]
    return select(revision.c.revision_no).where(
        revision.c.order_id == order_id, revision.c.state == WITHDRAWAL_PENDING
    )


def lock_refund_order(connection, tables, order_id):
    order = tables["sales_order"]
    if (
        connection.scalar(
            select(order.c.id).where(order.c.id == order_id).with_for_update()
        )
        is None
    ):
        raise BusinessError("order_not_found", 404)


def refund_head_for_order(connection, tables, order_id, refund_id):
    refund, revision, origin, order = (
        tables[name]
        for name in (
            "sales_refund",
            "sales_refund_revision",
            "sales_order_revision",
            "sales_order",
        )
    )
    effective = origin.alias("current_refund_sale")
    row = (
        connection.execute(
            refund_heads(
                tables,
                revision,
                refund.c.source_refund_key,
                origin.c.store_id,
                case(
                    (
                        order.c.applied_revision_no.is_not(None),
                        effective.c.source_order_amount,
                    ),
                    else_=origin.c.source_order_amount,
                ).label("refund_limit"),
                case(
                    (order.c.applied_revision_no.is_not(None), order.c.paid_at),
                    else_=origin.c.paid_at,
                ).label("paid_at"),
            )
            .join(
                origin,
                and_(
                    origin.c.order_id == revision.c.order_id,
                    origin.c.revision_no == revision.c.order_revision_no,
                ),
            )
            .join(order, order.c.id == revision.c.order_id)
            .outerjoin(
                effective,
                and_(
                    effective.c.order_id == order.c.id,
                    effective.c.revision_no == order.c.applied_revision_no,
                ),
            )
            .where(revision.c.order_id == order_id, revision.c.refund_id == refund_id)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise BusinessError("refund_not_found", 404)
    return row


def recorded_refund_request(connection, tables, order_id, request_key):
    refund, revision = tables["sales_refund"], tables["sales_refund_revision"]
    return (
        connection.execute(
            select(revision, refund.c.source_refund_key)
            .join(refund, refund.c.id == revision.c.refund_id)
            .where(
                revision.c.order_id == order_id, revision.c.request_key == request_key
            )
        )
        .mappings()
        .one_or_none()
    )


def validate_refund_precision(amount, currency):
    if currency in {"CNY", "MXN", "USD"} and amount != amount.quantize(CENT):
        raise BusinessError("refund_amount_precision", 422)


def validate_refund_date(day, paid_at, business_start, now, timezone):
    if paid_at is None:
        raise BusinessError("refund_original_payment_pending")
    paid_day = paid_at.replace(tzinfo=UTC).astimezone(timezone).date()
    start_day = business_start.replace(tzinfo=UTC).astimezone(timezone).date()
    today = now.replace(tzinfo=UTC).astimezone(timezone).date()
    if not max(paid_day, start_day) <= day <= today:
        raise BusinessError("refund_date_invalid", 422)


def refund_totals(
    connection: Connection, tables: Tables, order_id: int
) -> tuple[int, Decimal]:
    revision = tables["sales_refund_revision"]
    count, amount = connection.execute(
        active_refund_facts(tables, func.count(), func.sum(revision.c.amount)).where(
            revision.c.order_id == order_id
        )
    ).one()
    return count, amount if amount is not None else Decimal(0)


def refund_item(row, *, duplicate: bool = False) -> RefundItem:
    unallocated = row["unallocated_amount"] or Decimal(0)
    reversed_refund = row["state"] == "reversed"
    return RefundItem(
        refund_id=str(row["refund_id"]),
        refund_no=row["source_refund_key"],
        order_id=str(row["order_id"]),
        revision=row["revision_no"],
        order_revision_no=row["order_revision_no"],
        currency=row["currency"],
        amount=row["amount"],
        refunded_on=row["refunded_on"],
        refund_month=row["refunded_on"].isoformat()[:7],
        received_at=row["received_at"].replace(tzinfo=UTC),
        confirmed_at=row["confirmed_at"].replace(tzinfo=UTC),
        confirmed_by=str(row["confirmed_by"]),
        allocation_basis=row["allocation_basis"],
        total_units=row["total_units"],
        allocated_amount=Decimal(0) if reversed_refund else row["amount"] - unallocated,
        unallocated_amount=Decimal(0) if reversed_refund else unallocated,
        state=row["state"],
        duplicate=duplicate,
    )


def read_refund_context(
    connection: Connection, tables: Tables, actor_id: int, order_id: int
) -> RefundContext:
    entity, _, _ = business_calendar(connection, tables)
    order, refund, revision = (
        tables[name]
        for name in ("sales_order", "sales_refund", "sales_refund_revision")
    )
    row = connection.execute(
        refund_order_query(tables).where(order.c.id == order_id)
    ).one_or_none()
    if row is None:
        raise BusinessError("order_not_found", 404)
    require_refund_scope(connection, tables, entity, actor_id, row.store_id)
    count, amount = refund_totals(connection, tables, order_id)
    items = connection.execute(
        refund_heads(tables, revision, refund.c.source_refund_key)
        .where(revision.c.order_id == order_id)
        .order_by((revision.c.state == "confirmed").desc(), refund.c.id.desc())
        .limit(100)
    ).mappings()
    return RefundContext(
        **refund_order_model(row).model_dump(),
        expected_refund_count=count,
        confirmed_amount=amount,
        refunds=[refund_item(item) for item in items],
    )


def allocate_refund_parts(
    connection: Connection,
    tables: Tables,
    order_id: int,
    order_revision: int,
    amount: Decimal,
) -> tuple[int, list[dict]]:
    part, line = tables["sales_component"], tables["sales_order_line"]
    paid = connection.execute(
        select(part.c.id, part.c.product_id, part.c.units, line.c.source_line_key)
        .join(line, line.c.id == part.c.line_id)
        .where(
            part.c.order_id == order_id,
            part.c.revision_no == order_revision,
            part.c.component_role == "sale",
        )
    ).all()
    units = {item.id: item.units for item in paid}
    shares = apportion_order_components(amount, paid)
    return sum(units.values()), [
        {"component_id": part, "basis_units": units[part], "amount": value}
        for part, value in shares.items()
    ]


def refund_allocation_values(amount, units, allocations):
    return {
        "allocation_basis": REFUND_ALLOCATED if allocations else "unallocated",
        "total_units": units if 0 < units <= MAX_QUANTITY else None,
        "unallocated_amount": Decimal(0) if allocations else amount,
        "reason_code": None if allocations else "product_allocation_pending",
    }


def post_refund_revision(
    connection: Connection, tables: Tables, values, allocations
) -> None:
    refund = tables["sales_refund"]
    connection.execute(tables["sales_refund_revision"].insert().values(**values))
    if allocations:
        reference = {
            key: values[key]
            for key in ("refund_id", "revision_no", "order_id", "order_revision_no")
        }
        connection.execute(
            tables["refund_allocation"].insert(),
            [{**item, **reference, "component_role": "sale"} for item in allocations],
        )
    connection.execute(
        refund.update()
        .where(refund.c.id == values["refund_id"])
        .values(applied_revision_no=values["revision_no"])
    )


def replace_refund_revision(connection, tables, current, changes, allocations):
    revision = tables["sales_refund_revision"]
    values = {column.name: current[column.name] for column in revision.c}
    values.update(changes, revision_no=current["revision_no"] + 1)
    post_refund_revision(connection, tables, values, allocations)
    connection.execute(
        revision.update()
        .where(
            revision.c.refund_id == current["refund_id"],
            revision.c.revision_no == current["revision_no"],
        )
        .values(state="superseded")
    )
    return values


def confirm_refund(
    connection: Connection,
    tables: Tables,
    order_id: int,
    command: RefundInput,
    actor_id: int,
    request_id: str,
) -> RefundItem:
    entity, business_start, timezone = business_calendar(connection, tables)
    settings = tables["business_settings"]
    connection.execute(
        select(settings.c.id).where(settings.c.id == entity).with_for_update(read=True)
    ).scalar_one()
    order, refund, original = (
        tables[name]
        for name in (
            "sales_order",
            "sales_refund",
            "sales_order_revision",
        )
    )
    lock_refund_order(connection, tables, order_id)
    row = connection.execute(
        refund_order_query(tables).where(order.c.id == order_id)
    ).one()
    require_refund_scope(connection, tables, entity, actor_id, row.store_id)
    recorded = recorded_refund_request(
        connection, tables, order_id, command.request_key
    )
    if recorded is not None:
        if (
            recorded["revision_no"],
            recorded["amount"],
            recorded["refunded_on"],
            recorded["order_revision_no"],
            recorded["confirmed_by"],
        ) != (
            1,
            command.amount,
            command.refunded_on,
            command.order_revision_no,
            actor_id,
        ):
            raise BusinessError("refund_request_conflict")
        return refund_item(recorded, duplicate=True)

    if row.revision_no is None or row.paid_at is None:
        raise BusinessError("refund_original_payment_pending")
    if row.revision_no != command.order_revision_no:
        raise BusinessError("refund_revision_conflict")
    if row.currency is None:
        raise BusinessError("refund_currency_pending")
    validate_refund_precision(command.amount, row.currency)
    count, confirmed_amount = refund_totals(connection, tables, order_id)
    if count != command.expected_refund_count:
        raise BusinessError("refund_revision_conflict")
    if (
        row.source_order_amount is not None
        and confirmed_amount + command.amount > row.source_order_amount
    ):
        raise BusinessError("refund_amount_requires_review")

    now = utc_now()
    day = command.refunded_on
    validate_refund_date(day, row.paid_at, business_start, now, timezone)

    # Jingzhi has no individual refund identity. Use the first observed flag
    # for the first confirmation, and receipt time for separately entered refunds.
    observed = (
        None
        if count
        else connection.scalar(
            select(func.min(original.c.observed_at)).where(
                original.c.order_id == order_id, original.c.refund_state == "refunded"
            )
        )
    )
    received_at = (
        observed
        if observed and observed.replace(tzinfo=UTC).astimezone(timezone).date() >= day
        else now
    )
    refund_no = f"RF-{uuid4().hex}"
    refund_id = connection.execute(
        refund.insert().values(order_id=order_id, source_refund_key=refund_no)
    ).inserted_primary_key[0]
    units, allocations = allocate_refund_parts(
        connection, tables, order_id, row.revision_no, command.amount
    )
    values = {
        "refund_id": refund_id,
        "order_id": order_id,
        "revision_no": 1,
        "order_revision_no": row.revision_no,
        "source_version": row.source_version,
        "refunded_on": day,
        "received_at": received_at,
        "confirmed_by": actor_id,
        "confirmed_at": now,
        "request_key": command.request_key,
        "amount": command.amount,
        "currency": row.currency,
        **refund_allocation_values(command.amount, units, allocations),
        "state": "confirmed",
    }
    post_refund_revision(connection, tables, values, allocations)
    connection.execute(
        order.update()
        .where(order.c.id == order_id)
        .values(
            refund_review_state="confirmed",
            reason_code=func.nullif(order.c.reason_code, "refund_review_pending"),
        )
    )
    period_id = lock_report_month(connection, tables, entity, day.replace(day=1))
    queue_report_refresh(
        connection,
        tables,
        period_id,
        "sales_refund",
        refund_id,
        1,
        f"store:{row.store_id}",
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.refund.confirm",
        entity_type="sales_refund",
        entity_id=refund_id,
        recorded_at=now,
        values={
            "order_id": str(order_id),
            "refund_no": refund_no,
            "amount": str(command.amount),
            "currency": row.currency,
            "refunded_on": day.isoformat(),
            "order_revision_no": row.revision_no,
            "allocation_basis": values["allocation_basis"],
            "allocation_rows": len(allocations),
        },
    )
    return refund_item({**values, "source_refund_key": refund_no})


def backfill_refund_allocation(
    connection: Connection,
    tables: Tables,
    order_id: int,
    refund_id: int,
    actor_id: int,
    request_id: str,
) -> RefundItem:
    """Apply an allocation to an existing confirmed refund with a frozen basis."""
    entity, _, _ = business_calendar(connection, tables)
    lock_refund_order(connection, tables, order_id)
    row = refund_head_for_order(connection, tables, order_id, refund_id)
    require_refund_scope(connection, tables, entity, actor_id, row["store_id"])
    if row["state"] == "reversed":
        raise BusinessError("refund_already_reversed")
    if not row["unallocated_amount"]:
        return refund_item(row, duplicate=True)
    units, allocations = allocate_refund_parts(
        connection, tables, order_id, row["order_revision_no"], row["amount"]
    )
    if (
        not allocations
        or row["allocation_basis"] != "unallocated"
        or row["unallocated_amount"] != row["amount"]
    ):
        raise BusinessError("refund_allocation_requires_review")
    values = replace_refund_revision(
        connection,
        tables,
        row,
        {
            **refund_allocation_values(row["amount"], units, allocations),
            "request_key": f"allocation-{uuid4().hex}",
            "correction_reason": None,
        },
        allocations,
    )
    period_id = lock_report_month(
        connection, tables, entity, row["refunded_on"].replace(day=1)
    )
    queue_report_refresh(
        connection,
        tables,
        period_id,
        "refund_allocation",
        refund_id,
        values["revision_no"],
        f"store:{row['store_id']}",
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.refund.allocate",
        entity_type="sales_refund",
        entity_id=refund_id,
        recorded_at=utc_now(),
        values={"revision": values["revision_no"], "allocation_rows": len(allocations)},
    )
    return refund_item({**values, "source_refund_key": row["source_refund_key"]})
