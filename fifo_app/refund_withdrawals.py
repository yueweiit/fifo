"""Finance review of a withdrawn Jingzhi refund flag."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from fifo_app.contracts import DbId
from fifo_app.operations import BusinessError, audit, business_calendar, utc_now
from fifo_app.refund_corrections import (
    RefundReason,
    RefundRevisionNumber,
    RefundRevisionRequest,
    reverse_refund,
)
from fifo_app.refunds import (
    WITHDRAWAL_PENDING,
    RefundItem,
    RefundRequestKey,
    active_refunds_for_store,
    lock_refund_order,
    refund_item,
    require_order_refund_scope,
)

WITHDRAWAL_REVIEWED = "refund_flag_reviewed"
WITHDRAWAL_SUPERSEDED = "refund_flag_superseded"
STATES = {
    WITHDRAWAL_PENDING: "pending",
    WITHDRAWAL_REVIEWED: "reviewed",
    WITHDRAWAL_SUPERSEDED: "superseded",
}
RefundAction = Literal["keep", "reverse"]


class RefundWithdrawalChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refund_id: DbId
    expected_revision: RefundRevisionNumber
    action: RefundAction


class RefundWithdrawalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choices: Annotated[list[RefundWithdrawalChoice], Field(min_length=1)]
    reason: RefundReason
    request_key: RefundRequestKey


class RefundWithdrawalOutcome(BaseModel):
    refund_id: str
    refund_no: str
    expected_revision: int
    action: RefundAction


class RefundWithdrawalReview(BaseModel):
    revision: int
    state: Literal["pending", "reviewed", "superseded"]
    observed_at: datetime
    reviewed_at: datetime | None
    reviewed_by: str | None
    reason: str | None
    decisions: list[RefundWithdrawalOutcome]
    duplicate: bool = False


class RefundWithdrawalHistory(BaseModel):
    items: list[RefundWithdrawalReview]
    refunds: list[RefundItem]
    next_before_revision: int | None


def withdrawal_review(row, *, duplicate=False):
    context = row["refund_review_context"] or {}
    reviewed_at = row["reviewed_at"]
    return RefundWithdrawalReview(
        revision=row["revision_no"],
        state=STATES[row["state"]],
        observed_at=row["observed_at"].replace(tzinfo=UTC),
        reviewed_at=reviewed_at.replace(tzinfo=UTC)
        if reviewed_at is not None
        else None,
        reviewed_by=str(row["reviewed_by"]) if row["reviewed_by"] is not None else None,
        reason=context.get("reason"),
        decisions=context.get("decisions", []),
        duplicate=duplicate,
    )


def read_withdrawal_reviews(connection, tables, actor_id, order_id, before, limit):
    entity, _, _ = business_calendar(connection, tables)
    store_id = require_order_refund_scope(
        connection, tables, entity, actor_id, order_id
    )
    revision = tables["sales_order_revision"]
    query = select(revision).where(
        revision.c.order_id == order_id,
        revision.c.store_id == store_id,
        revision.c.state.in_(tuple(STATES)),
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
    refunds = (
        active_refunds_for_store(connection, tables, order_id, store_id)
        if rows and rows[0]["state"] == WITHDRAWAL_PENDING
        else []
    )
    return RefundWithdrawalHistory(
        items=[withdrawal_review(row) for row in rows[:limit]],
        refunds=[refund_item(row) for row in refunds],
        next_before_revision=rows[limit - 1]["revision_no"]
        if len(rows) > limit
        else None,
    )


def finish_withdrawal_review(
    connection, tables, order_id, number, command, actor_id, request_id
):
    lock_refund_order(connection, tables, order_id)
    entity, _, _ = business_calendar(connection, tables)
    store_id = require_order_refund_scope(
        connection, tables, entity, actor_id, order_id
    )
    revision = tables["sales_order_revision"]
    target = (revision.c.order_id == order_id, revision.c.revision_no == number)
    row = (
        connection.execute(
            select(revision).where(
                *target,
                revision.c.store_id == store_id,
                revision.c.state.in_(tuple(STATES)),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise BusinessError("refund_withdrawal_not_found", 404)

    choices = sorted(command.choices, key=lambda item: item.refund_id)
    if row["state"] == WITHDRAWAL_REVIEWED:
        context = row["refund_review_context"]
        previous = [
            (item["refund_id"], item["expected_revision"], item["action"])
            for item in context["decisions"]
        ]
        if (
            context["request_key"],
            row["reviewed_by"],
            context["reason"],
            previous,
        ) == (
            command.request_key,
            actor_id,
            command.reason,
            [
                (str(item.refund_id), item.expected_revision, item.action)
                for item in choices
            ],
        ):
            return withdrawal_review(row, duplicate=True)
        raise BusinessError("refund_withdrawal_review_conflict")
    if row["state"] != WITHDRAWAL_PENDING:
        raise BusinessError("refund_withdrawal_review_conflict")

    refunds = active_refunds_for_store(connection, tables, order_id, store_id)
    if [(item.refund_id, item.expected_revision) for item in choices] != [
        (refund["refund_id"], refund["revision_no"]) for refund in refunds
    ]:
        raise BusinessError("refund_withdrawal_refunds_changed")

    decisions = []
    for item, refund in zip(choices, refunds, strict=True):
        if item.action == "reverse":
            reverse_refund(
                connection,
                tables,
                order_id,
                item.refund_id,
                RefundRevisionRequest(
                    expected_revision=item.expected_revision,
                    reason=command.reason,
                    request_key=f"refund-flag-{uuid4().hex}",
                ),
                actor_id,
                request_id,
                from_withdrawal_review=True,
            )
        decisions.append(
            {
                "refund_id": str(item.refund_id),
                "refund_no": refund["source_refund_key"],
                "expected_revision": item.expected_revision,
                "action": item.action,
            }
        )
    now = utc_now()
    values = {
        "state": WITHDRAWAL_REVIEWED,
        "reviewed_by": actor_id,
        "reviewed_at": now,
        "refund_review_context": {
            "request_key": command.request_key,
            "reason": command.reason,
            "decisions": decisions,
        },
    }
    connection.execute(revision.update().where(*target).values(**values))
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.refund.withdrawal.review",
        entity_type="sales_order",
        entity_id=order_id,
        recorded_at=now,
        before_values={"revision": number, "state": "pending"},
        values={
            "revision": number,
            "state": "reviewed",
            "reason": command.reason,
            "store_id": str(store_id),
            "decisions": decisions,
        },
    )
    return withdrawal_review({**row, **values})
