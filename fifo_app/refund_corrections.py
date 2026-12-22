"""Versioned corrections and reversals of confirmed refunds."""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from fifo_app.contracts import MAX_QUANTITY, MONEY_STEP
from fifo_app.operations import BusinessError, audit, business_calendar, utc_now
from fifo_app.refunds import (
    RefundAmount,
    RefundDate,
    RefundItem,
    RefundRequestKey,
    allocate_refund_parts,
    lock_refund_order,
    pending_withdrawal,
    recorded_refund_request,
    refund_allocation_values,
    refund_head_for_order,
    refund_item,
    refund_totals,
    replace_refund_revision,
    require_refund_scope,
    validate_refund_date,
    validate_refund_precision,
)
from fifo_app.report_periods import queue_store_months

RefundRevisionNumber = Annotated[int, Field(gt=0, le=MAX_QUANTITY, strict=True)]
RefundReason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class RefundRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: RefundRevisionNumber
    reason: RefundReason
    request_key: RefundRequestKey


class RefundCorrection(RefundRevisionRequest):
    amount: RefundAmount
    refunded_on: RefundDate


class RefundVersion(RefundItem):
    correction_reason: str | None


class RefundHistory(BaseModel):
    current: RefundItem
    items: list[RefundVersion]
    next_before_revision: int | None


def read_refund_history(
    connection, tables, actor_id, order_id, refund_id, before, limit
):
    entity, _, _ = business_calendar(connection, tables)
    current = refund_head_for_order(connection, tables, order_id, refund_id)
    require_refund_scope(connection, tables, entity, actor_id, current["store_id"])
    header, revision = tables["sales_refund"], tables["sales_refund_revision"]
    query = (
        select(revision, header.c.source_refund_key)
        .join(header, header.c.id == revision.c.refund_id)
        .where(revision.c.order_id == order_id, revision.c.refund_id == refund_id)
    )
    if before:
        query = query.where(revision.c.revision_no < before)
    rows = (
        connection.execute(
            query.order_by(revision.c.revision_no.desc()).limit(limit + 1)
        )
        .mappings()
        .all()
    )
    return RefundHistory(
        current=refund_item(current),
        items=[
            RefundVersion(
                **refund_item(row).model_dump(),
                correction_reason=row["correction_reason"],
            )
            for row in rows[:limit]
        ],
        next_before_revision=rows[limit - 1]["revision_no"]
        if len(rows) > limit
        else None,
    )


def correct_refund(
    connection, tables, order_id, refund_id, command, actor_id, request_id
):
    entity, business_start, timezone = business_calendar(connection, tables)
    lock_refund_order(connection, tables, order_id)
    current = refund_head_for_order(connection, tables, order_id, refund_id)
    store_id = current["store_id"]
    require_refund_scope(connection, tables, entity, actor_id, store_id)

    # A retry still receives its original result after newer revisions have posted.
    recorded = recorded_refund_request(
        connection, tables, order_id, command.request_key
    )
    if recorded is not None:
        if recorded["state"] == "reversed" or (
            recorded["refund_id"],
            recorded["revision_no"],
            recorded["amount"],
            recorded["refunded_on"],
            recorded["confirmed_by"],
            recorded["correction_reason"],
        ) != (
            refund_id,
            command.expected_revision + 1,
            command.amount,
            command.refunded_on,
            actor_id,
            command.reason,
        ):
            raise BusinessError("refund_request_conflict")
        return refund_item(recorded, duplicate=True)

    if current["state"] == "reversed":
        raise BusinessError("refund_already_reversed")
    old_number = current["revision_no"]
    if old_number != command.expected_revision:
        raise BusinessError("refund_revision_conflict")
    if (command.amount, command.refunded_on) == (
        current["amount"],
        current["refunded_on"],
    ):
        raise BusinessError("refund_correction_no_change", 422)
    now = utc_now()
    validate_refund_precision(command.amount, current["currency"])
    validate_refund_date(
        command.refunded_on, current["paid_at"], business_start, now, timezone
    )
    amount = command.amount.quantize(MONEY_STEP)
    _, confirmed_total = refund_totals(connection, tables, order_id)
    if (
        current["refund_limit"] is not None
        and confirmed_total - current["amount"] + amount > current["refund_limit"]
    ):
        raise BusinessError("refund_amount_requires_review")

    units, allocations = allocate_refund_parts(
        connection, tables, order_id, current["order_revision_no"], amount
    )
    values = replace_refund_revision(
        connection,
        tables,
        current,
        {
            **refund_allocation_values(amount, units, allocations),
            "request_key": command.request_key,
            "confirmed_by": actor_id,
            "confirmed_at": now,
            "amount": amount,
            "refunded_on": command.refunded_on,
            "correction_reason": command.reason,
        },
        allocations,
    )
    number = values["revision_no"]
    queue_store_months(
        connection,
        tables,
        entity,
        "refund_correction",
        f"{refund_id}:{number}",
        number,
        {
            (day.replace(day=1), store_id)
            for day in (current["refunded_on"], command.refunded_on)
        },
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.refund.correct",
        entity_type="sales_refund",
        entity_id=refund_id,
        recorded_at=now,
        before_values={
            "revision": old_number,
            "refund_amount": str(current["amount"]),
            "refunded_on": current["refunded_on"].isoformat(),
            "currency": current["currency"],
        },
        values={
            "revision": number,
            "order_id": str(order_id),
            "refund_no": current["source_refund_key"],
            "refund_amount": str(amount),
            "refunded_on": command.refunded_on.isoformat(),
            "currency": current["currency"],
            "reason": command.reason,
            "allocation_rows": len(allocations),
        },
    )
    return refund_item({**values, "source_refund_key": current["source_refund_key"]})


def reverse_refund(
    connection,
    tables,
    order_id,
    refund_id,
    command,
    actor_id,
    request_id,
    *,
    from_withdrawal_review=False,
):
    entity, _, _ = business_calendar(connection, tables)
    lock_refund_order(connection, tables, order_id)
    current = refund_head_for_order(connection, tables, order_id, refund_id)
    store_id = current["store_id"]
    require_refund_scope(connection, tables, entity, actor_id, store_id)

    recorded = recorded_refund_request(
        connection, tables, order_id, command.request_key
    )
    if recorded is not None:
        if (
            recorded["refund_id"],
            recorded["revision_no"],
            recorded["state"],
            recorded["confirmed_by"],
            recorded["correction_reason"],
        ) != (
            refund_id,
            command.expected_revision + 1,
            "reversed",
            actor_id,
            command.reason,
        ):
            raise BusinessError("refund_request_conflict")
        return refund_item(recorded, duplicate=True)

    if current["state"] == "reversed":
        raise BusinessError("refund_already_reversed")
    old_number = current["revision_no"]
    if old_number != command.expected_revision:
        raise BusinessError("refund_revision_conflict")
    if (
        not from_withdrawal_review
        and connection.scalar(pending_withdrawal(tables, order_id).limit(1)) is not None
    ):
        raise BusinessError("refund_withdrawal_review_required")

    now = utc_now()
    # The new head records the reversal. The old amount and its original
    # allocations remain in history while active refund queries omit them.
    values = replace_refund_revision(
        connection,
        tables,
        current,
        {
            "request_key": command.request_key,
            "confirmed_by": actor_id,
            "confirmed_at": now,
            "allocation_basis": "reversed",
            "total_units": None,
            "unallocated_amount": Decimal(0),
            "state": "reversed",
            "reason_code": None,
            "correction_reason": command.reason,
        },
        (),
    )
    count, _ = refund_totals(connection, tables, order_id)
    if count == 0:
        order = tables["sales_order"]
        connection.execute(
            order.update()
            .where(order.c.id == order_id)
            .values(
                refund_review_state="reversed",
                reason_code=func.nullif(order.c.reason_code, "refund_review_pending"),
            )
        )
    number = values["revision_no"]
    day = current["refunded_on"]
    queue_store_months(
        connection,
        tables,
        entity,
        "refund_reversal",
        f"{refund_id}:{number}",
        number,
        {(day.replace(day=1), store_id)},
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.refund.reverse",
        entity_type="sales_refund",
        entity_id=refund_id,
        recorded_at=now,
        before_values={
            "revision": old_number,
            "refund_amount": str(current["amount"]),
            "refunded_on": day.isoformat(),
            "currency": current["currency"],
        },
        values={
            "revision": number,
            "order_id": str(order_id),
            "refund_no": current["source_refund_key"],
            "refund_amount": "0",
            "refunded_on": day.isoformat(),
            "currency": current["currency"],
            "reason": command.reason,
            "state": "reversed",
        },
    )
    return refund_item({**values, "source_refund_key": current["source_refund_key"]})
