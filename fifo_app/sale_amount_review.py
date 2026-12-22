"""Review a Jingzhi order amount that conflicts with confirmed refunds."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, select

from fifo_app.contracts import DbId
from fifo_app.operations import BusinessError, audit, business_calendar, utc_now
from fifo_app.refund_corrections import RefundReason, RefundRevisionNumber
from fifo_app.refunds import (
    RefundItem,
    RefundRequestKey,
    active_refunds_for_store,
    lock_refund_order,
    refund_item,
    refund_totals,
    require_order_refund_scope,
)
from fifo_app.sale_amounts import change_sale_amount

PENDING = "refund_amount_pending"
REVIEWED = "refund_amount_reviewed"
SUPERSEDED = "refund_amount_superseded"
STATES = {PENDING: "pending", REVIEWED: "reviewed", SUPERSEDED: "superseded"}
REVIEW_REASON = "refund_amount_review_pending"
AmountDecision = Literal["adopt", "keep"]


class RefundVersionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refund_id: DbId
    revision: RefundRevisionNumber


class AmountReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: AmountDecision
    reason: RefundReason
    request_key: RefundRequestKey
    refunds: list[RefundVersionCheck]


class AmountReview(BaseModel):
    revision: int
    state: Literal["pending", "reviewed", "superseded"]
    observed_at: datetime
    old_amount: Decimal | None
    proposed_amount: Decimal
    currency: str
    observed_refund_total: Decimal
    reviewed_refund_total: Decimal | None
    action: AmountDecision | None
    reason: str | None
    applied_revision: int | None
    duplicate: bool = False


class AmountReviewHistory(BaseModel):
    items: list[AmountReview]
    refunds: list[RefundItem]
    confirmed_refund_total: Decimal | None
    can_adopt: bool
    next_before_revision: int | None


def pending_amount_review(tables, order_id):
    revision = tables["sales_order_revision"]
    return select(revision.c.revision_no).where(
        revision.c.order_id == order_id, revision.c.state == PENDING
    )


def observe_amount_conflict(
    connection,
    tables,
    order,
    snapshot,
    number,
    source_version,
    digest,
    fulfillment,
    evidence_ref,
    actor,
    request_id,
    now,
    *,
    from_sync,
):
    order_id, applied = order["id"], order["applied_revision_no"]
    revision = tables["sales_order_revision"]
    latest = (
        connection.execute(
            select(revision)
            .where(revision.c.order_id == order_id, revision.c.state.in_(tuple(STATES)))
            .order_by(revision.c.revision_no.desc())
            .limit(1)
        )
        .mappings()
        .one_or_none()
    )
    amount = snapshot.order_price
    pending = latest is not None and latest["state"] == PENDING
    if (
        latest is not None
        and latest["state"] in (PENDING, REVIEWED)
        and latest["base_revision_no"] == applied
        and latest["source_order_amount"] == amount
    ):
        return "duplicate"

    basis = (
        connection.execute(
            select(revision).where(
                revision.c.order_id == order_id,
                revision.c.revision_no == applied,
            )
        )
        .mappings()
        .one()
    )
    _, confirmed = refund_totals(connection, tables, order_id)
    if pending:
        connection.execute(
            revision.update()
            .where(
                revision.c.order_id == order_id,
                revision.c.revision_no == latest["revision_no"],
            )
            .values(state=SUPERSEDED)
        )
    if amount == basis["source_order_amount"] or basis["currency"] is None:
        return "duplicate" if pending else None
    if not pending and amount >= confirmed:
        return None

    # A pending conflict stays with finance if Jingzhi replaces it with a different proposal.
    connection.execute(
        revision.insert().values(
            order_id=order_id,
            revision_no=number,
            base_revision_no=applied,
            source_version=source_version,
            content_hash=digest,
            store_id=order["store_id"],
            paid_at=order["paid_at"],
            refund_state=snapshot.refund_state,
            fee_state=basis["fee_state"],
            fulfillment_state=fulfillment,
            evidence_ref=evidence_ref,
            observed_at=now,
            state=PENDING,
            reason_code=REVIEW_REASON,
            source_order_amount=amount,
            goods_amount=amount,
            unallocated_revenue=amount,
            currency_revision_id=basis["currency_revision_id"],
            currency=basis["currency"],
            revenue_state="unallocated",
            refund_review_context={"observed_total": str(confirmed)},
        )
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        actor_type="task" if from_sync else "user",
        action="sales.order.amount_conflict.observe",
        entity_type="sales_order",
        entity_id=order_id,
        recorded_at=now,
        before_values={
            "order_amount": str(basis["source_order_amount"])
            if basis["source_order_amount"] is not None
            else None,
            "order_currency": basis["currency"],
        },
        values={
            "revision": number,
            "order_amount": str(amount),
            "order_currency": basis["currency"],
            "confirmed_refund_total": str(confirmed),
            "source_version": source_version,
        },
    )
    return "review"


def amount_review_view(row, *, duplicate=False):
    context = row["refund_review_context"]
    return AmountReview(
        revision=row["revision_no"],
        state=STATES[row["state"]],
        observed_at=row["observed_at"].replace(tzinfo=UTC),
        old_amount=row["old_amount"],
        proposed_amount=row["source_order_amount"],
        currency=row["currency"],
        observed_refund_total=context["observed_total"],
        reviewed_refund_total=context.get("reviewed_total"),
        action=context.get("action"),
        reason=context.get("reason"),
        applied_revision=context.get("applied_revision"),
        duplicate=duplicate,
    )


def amount_reviews_query(tables, order_id, store_id):
    revision = tables["sales_order_revision"]
    basis = revision.alias("amount_review_basis")
    return (
        select(revision, basis.c.source_order_amount.label("old_amount"))
        .join(
            basis,
            and_(
                basis.c.order_id == revision.c.order_id,
                basis.c.revision_no == revision.c.base_revision_no,
            ),
        )
        .where(
            revision.c.order_id == order_id,
            revision.c.store_id == store_id,
            revision.c.state.in_(tuple(STATES)),
        )
    )


def read_amount_reviews(connection, tables, actor_id, order_id, before, limit):
    entity, _, _ = business_calendar(connection, tables)
    store_id = require_order_refund_scope(
        connection, tables, entity, actor_id, order_id
    )
    revision = tables["sales_order_revision"]
    query = amount_reviews_query(tables, order_id, store_id)
    if before:
        query = query.where(revision.c.revision_no < before)
    rows = (
        connection.execute(
            query.order_by(revision.c.revision_no.desc()).limit(limit + 1)
        )
        .mappings()
        .all()
    )
    pending = rows[0] if rows and rows[0]["state"] == PENDING else None
    refunds = (
        active_refunds_for_store(connection, tables, order_id, store_id)
        if pending is not None
        else []
    )
    total = (
        refund_totals(connection, tables, order_id)[1] if pending is not None else None
    )
    return AmountReviewHistory(
        items=[amount_review_view(row) for row in rows[:limit]],
        refunds=[refund_item(row) for row in refunds],
        confirmed_refund_total=total,
        can_adopt=total is not None and total <= pending["source_order_amount"],
        next_before_revision=rows[limit - 1]["revision_no"]
        if len(rows) > limit
        else None,
    )


def finish_amount_review(
    connection, tables, order_id, number, command, actor_id, request_id
):
    calendar = business_calendar(connection, tables)
    lock_refund_order(connection, tables, order_id)
    store_id = require_order_refund_scope(
        connection, tables, calendar[0], actor_id, order_id
    )
    order, revision = tables["sales_order"], tables["sales_order_revision"]
    row = (
        connection.execute(
            amount_reviews_query(tables, order_id, store_id).where(
                revision.c.revision_no == number,
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise BusinessError("sale_amount_review_not_found", 404)

    expected = [
        [str(item.refund_id), item.revision]
        for item in sorted(command.refunds, key=lambda item: item.refund_id)
    ]
    context = row["refund_review_context"]
    if row["state"] == REVIEWED:
        if (
            row["reviewed_by"],
            context["request_key"],
            context["reason"],
            context["action"],
            context["refunds"],
        ) == (
            actor_id,
            command.request_key,
            command.reason,
            command.action,
            expected,
        ):
            return amount_review_view(row, duplicate=True)
        raise BusinessError("sale_amount_review_conflict")
    current = (
        connection.execute(select(order).where(order.c.id == order_id)).mappings().one()
    )
    if (
        row["state"] != PENDING
        or row["base_revision_no"] != current["applied_revision_no"]
    ):
        raise BusinessError("sale_amount_review_conflict")

    refunds = active_refunds_for_store(connection, tables, order_id, store_id)
    if expected != [
        [str(refund["refund_id"]), refund["revision_no"]] for refund in refunds
    ]:
        raise BusinessError("sale_amount_review_refunds_changed")
    _, confirmed = refund_totals(connection, tables, order_id)
    now, applied = utc_now(), None
    if command.action == "adopt":
        if confirmed > row["source_order_amount"]:
            raise BusinessError("sale_amount_below_refunds")
        previous = (
            connection.execute(
                select(revision).where(
                    revision.c.order_id == order_id,
                    revision.c.revision_no == row["base_revision_no"],
                )
            )
            .mappings()
            .one()
        )
        applied = (
            connection.scalar(
                select(revision.c.revision_no)
                .where(
                    revision.c.order_id == order_id,
                )
                .order_by(revision.c.revision_no.desc())
                .limit(1)
            )
            + 1
        )
        change_sale_amount(
            connection,
            tables,
            current,
            previous,
            row["source_order_amount"],
            applied,
            row["source_version"],
            row["content_hash"],
            row["fulfillment_state"],
            row["evidence_ref"],
            calendar,
            actor_id,
            request_id,
            now,
            from_sync=False,
            advance_source=False,
        )
    reviewed = {
        **context,
        "request_key": command.request_key,
        "reason": command.reason,
        "action": command.action,
        "refunds": expected,
        "reviewed_total": str(confirmed),
        "applied_revision": applied,
    }
    values = {
        "state": REVIEWED,
        "reviewed_by": actor_id,
        "reviewed_at": now,
        "refund_review_context": reviewed,
    }
    connection.execute(
        revision.update()
        .where(
            revision.c.order_id == order_id,
            revision.c.revision_no == number,
        )
        .values(**values)
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action="sales.order.amount_conflict.review",
        entity_type="sales_order",
        entity_id=order_id,
        recorded_at=now,
        before_values={"revision": number, "state": "pending"},
        values={
            "revision": number,
            "decision": command.action,
            "reason": command.reason,
            "confirmed_refund_total": str(confirmed),
            "applied_revision": applied,
        },
    )
    return amount_review_view({**row, **values})
