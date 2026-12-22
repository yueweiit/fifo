"""Move a booked sale's effective time while keeping its original quantity and currency facts."""

from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select

from fifo_app.access import PAYMENT_TIME_REVIEW
from fifo_app.cost_replay import report_month
from fifo_app.costs import confirmed_adjustment
from fifo_app.count_reconciliation import REPLAY_CONFLICTS, confirmed_count_balances
from fifo_app.daily_provision import HISTORY_REVIEW
from fifo_app.fifo import rebuild_product_fifo
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.provision_restatement import provision_checkpoints, refresh_provision
from fifo_app.report_periods import queue_store_months, sales_cost_months
from fifo_app.sale_inventory import (
    COUNT_PENDING,
    DETAIL_AMENDED,
    order_has_pending_reviews,
    sales_components,
)

PENDING = "pending_finance"
REVIEW_REASON = "payment_time_review_pending"
INVENTORY_REVIEW = "payment_time_inventory_review"
COUNT_CONFLICT = "payment_time_count_conflict"
STOCK_CONFLICT = "payment_time_stock_conflict"
PROVISION_CONFLICT = "payment_time_provision_conflict"
REVIEW_CONFLICTS = REPLAY_CONFLICTS | {
    COUNT_CONFLICT,
    STOCK_CONFLICT,
    PROVISION_CONFLICT,
    HISTORY_REVIEW,
    "purchase_cost_provision_requires_review",
    "purchase_cost_source_requires_review",
}


class PaymentReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "reject"]
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]


class PaymentChange(BaseModel):
    revision: int
    mode: str
    state: str
    reason_code: str | None
    old_paid_at: datetime
    new_paid_at: datetime
    old_month: date
    new_month: date
    observed_at: datetime
    reviewed_by: str | None
    reviewed_at: datetime | None


class PaymentHistory(BaseModel):
    items: list[PaymentChange]
    can_review: bool
    next_before_revision: int | None


class PaymentReviewResult(BaseModel):
    revision: int
    state: str
    duplicate: bool


def open_payment_changes(revision):
    return (revision.c.time_change_mode.is_not(None), revision.c.state == PENDING)


def supersede_payment_changes(connection, tables, order_id):
    revision = tables["sales_order_revision"]
    connection.execute(
        revision.update()
        .where(revision.c.order_id == order_id, *open_payment_changes(revision))
        .values(state="superseded", reason_code="payment_time_source_changed")
    )


def effective_payment_revision(connection, tables, order):
    revision = tables["sales_order_revision"]
    return max(
        connection.scalar(
            select(func.max(revision.c.revision_no)).where(
                revision.c.order_id == order["id"],
                revision.c.time_change_mode.is_not(None),
                revision.c.state.in_(("applied", "approved")),
            )
        )
        or 0,
        order["applied_revision_no"],
    )


def payment_scope(connection, tables, actor, order_id, *, write=False):
    calendar = business_calendar(connection, tables)
    order, store = tables["sales_order"], tables["store"]
    query = select(order).where(order.c.id == order_id)
    row = (
        connection.execute(query.with_for_update() if write else query)
        .mappings()
        .one_or_none()
    )
    if (
        row is None
        or connection.scalar(
            select(store.c.id).where(
                store.c.id == row["store_id"], store.c.entity_id == calendar[0]
            )
        )
        is None
    ):
        raise BusinessError("order_not_found", 404)
    permission = PAYMENT_TIME_REVIEW if write else "sales.orders.read"
    if not has_permission(connection, tables, actor, permission, row["store_id"]):
        raise BusinessError("payment_time_permission_denied", 403)
    return row, calendar


def payment_history(connection, tables, actor, order_id, before, limit):
    order, (_, _, timezone) = payment_scope(connection, tables, actor, order_id)
    revision = tables["sales_order_revision"]
    base = revision.alias("previous_payment")
    query = (
        select(revision, base.c.paid_at.label("old_paid_at"))
        .join(
            base,
            (base.c.order_id == revision.c.order_id)
            & (base.c.revision_no == revision.c.base_revision_no),
        )
        .where(
            revision.c.order_id == order_id, revision.c.time_change_mode.is_not(None)
        )
    )
    if before:
        query = query.where(revision.c.revision_no < before)
    rows = connection.execute(
        query.order_by(revision.c.revision_no.desc()).limit(limit + 1)
    ).all()
    return PaymentHistory(
        items=[
            PaymentChange(
                revision=row.revision_no,
                mode=row.time_change_mode,
                state=row.state,
                reason_code=row.reason_code,
                old_paid_at=row.old_paid_at.replace(tzinfo=UTC),
                new_paid_at=row.paid_at.replace(tzinfo=UTC),
                old_month=report_month(row.old_paid_at, timezone),
                new_month=report_month(row.paid_at, timezone),
                observed_at=row.observed_at.replace(tzinfo=UTC),
                reviewed_by=str(row.reviewed_by) if row.reviewed_by else None,
                reviewed_at=row.reviewed_at.replace(tzinfo=UTC)
                if row.reviewed_at
                else None,
            )
            for row in rows[:limit]
        ],
        can_review=has_permission(
            connection, tables, actor, PAYMENT_TIME_REVIEW, order["store_id"]
        ),
        next_before_revision=rows[limit - 1].revision_no if len(rows) > limit else None,
    )


def record_payment_movements(
    connection,
    tables,
    components,
    before,
    after,
    revision,
    actor,
    request_id,
    now,
    from_sync,
    *,
    amended,
):
    if not components:
        return
    movement = tables["stock_movement"]
    ids = [item.id for item in components]
    latest = (
        select(func.max(movement.c.id))
        .where(
            movement.c.source_line_id.in_(ids),
            movement.c.source_type.in_(("sales_component", "sales_payment_time")),
            movement.c.action.in_(("sale", "sale_time_repost")),
        )
        .group_by(movement.c.source_line_id)
    )
    previous = {
        row.source_line_id: row
        for row in connection.execute(select(movement).where(movement.c.id.in_(latest)))
    }
    entries = []
    for item in components:
        original = previous.get(item.id)
        if (original is None and not amended) or (
            original is not None
            and (original.product_id, original.qty_delta, original.effective_at)
            != (item.product_id, -item.units, before)
        ):
            raise BusinessError(STOCK_CONFLICT)
        common = {
            "product_id": item.product_id,
            "source_type": "sales_payment_time",
            "source_line_id": item.id,
            "recorded_at": now,
            "actor_type": "task" if from_sync else "user",
            "actor_id": str(actor),
            "request_id": request_id,
        }
        key = f"sale-time:{item.id}:{revision}"
        entries.extend(
            (
                {
                    **common,
                    "qty_delta": item.units,
                    "action": "sale_time_reverse",
                    "posting_key": key + ":reverse",
                    "effective_at": before,
                    "reverses_id": original.id if original else None,
                },
                {
                    **common,
                    "qty_delta": -item.units,
                    "action": "sale_time_repost",
                    "posting_key": key + ":repost",
                    "effective_at": after,
                    "reverses_id": None,
                },
            )
        )
    connection.execute(movement.insert(), entries)


def apply_payment_change(
    connection, tables, order, proposal, calendar, actor, request_id, now, *, from_sync
):
    before, after = order["paid_at"], proposal["paid_at"]
    start = min(before, after)
    timezone = calendar[2]
    components = sales_components(
        connection, tables, order["id"], order["stock_revision_no"]
    )
    versions = lock_products(
        connection, tables, {item.product_id for item in components}
    )
    if components:
        source, line, adjustment = (
            tables[key]
            for key in (
                "return_source",
                "inventory_adjustment_line",
                "inventory_adjustment",
            )
        )
        if (
            connection.scalar(
                select(source.c.id)
                .join(line, line.c.id == source.c.adjustment_line_id)
                .join(adjustment, adjustment.c.id == line.c.adjustment_id)
                .where(
                    source.c.component_id.in_([item.id for item in components]),
                    confirmed_adjustment(adjustment),
                    adjustment.c.effective_at <= after,
                )
                .limit(1)
            )
            is not None
        ):
            raise BusinessError(STOCK_CONFLICT)
    before_counts = confirmed_count_balances(connection, tables, versions, start)
    checkpoints = provision_checkpoints(connection, tables, versions, start, timezone)
    header = tables["sales_order"]
    connection.execute(
        header.update().where(header.c.id == order["id"]).values(paid_at=after)
    )
    if before_counts != confirmed_count_balances(connection, tables, versions, start):
        raise BusinessError(COUNT_CONFLICT)
    # The original sale components are retained. Book the date transfer as two offsetting movements.
    number = proposal["revision_no"]
    revision = tables["sales_order_revision"]
    amended = (
        connection.scalar(
            select(revision.c.state).where(
                revision.c.order_id == order["id"],
                revision.c.revision_no == order["stock_revision_no"],
            )
        )
        == DETAIL_AMENDED
    )
    record_payment_movements(
        connection,
        tables,
        components,
        before,
        after,
        number,
        actor,
        request_id,
        now,
        from_sync,
        amended=amended,
    )
    changes = defaultdict(set)
    changed_components = set()
    for product, version in sorted(versions.items()):
        changed_components.update(
            rebuild_product_fifo(
                connection,
                tables,
                product_id=product,
                old_version=version,
                source_key=f"sale-payment:{order['id']}:{number}",
                effective_at=start,
                recorded_at=now,
                restate_provision=product in checkpoints,
            )
        )
        if product in checkpoints:
            refresh_provision(
                connection,
                tables,
                product,
                version + 1,
                checkpoints[product],
                calendar,
                actor,
                request_id,
                now,
                changes,
                conflict_code=PROVISION_CONFLICT,
            )
    months = sales_cost_months(connection, tables, changed_components, timezone)
    months.update((month, store) for month, shops in changes.items() for store in shops)
    months.update(
        (report_month(value, timezone), order["store_id"]) for value in (before, after)
    )
    return months


def payment_audit(
    connection,
    tables,
    order_id,
    proposal,
    before,
    actor,
    request_id,
    now,
    action,
    *,
    reason=None,
    from_sync=False,
):
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=f"sales.payment_time.{action}",
        entity_type="sales_order",
        entity_id=order_id,
        actor_type="task" if from_sync else "user",
        recorded_at=now,
        before_values={"paid_at": before.replace(tzinfo=UTC).isoformat()},
        values={
            "paid_at": proposal["paid_at"].replace(tzinfo=UTC).isoformat(),
            "revision": proposal["revision_no"],
            "mode": proposal["time_change_mode"],
            "reason": reason,
        },
    )


def finish_payment_change(
    connection,
    tables,
    order,
    proposal,
    calendar,
    actor,
    request_id,
    now,
    *,
    automatic,
    from_sync=False,
    reason=None,
):
    months = apply_payment_change(
        connection,
        tables,
        order,
        proposal,
        calendar,
        actor,
        request_id,
        now,
        from_sync=from_sync,
    )
    revision, order_table = tables["sales_order_revision"], tables["sales_order"]
    number = proposal["revision_no"]
    state = "applied" if automatic else "approved"
    review = {} if automatic else {"reviewed_by": actor, "reviewed_at": now}
    connection.execute(
        revision.update()
        .where(revision.c.order_id == order["id"], revision.c.revision_no == number)
        .values(state=state, reason_code=None, **review)
    )
    connection.execute(
        order_table.update()
        .where(order_table.c.id == order["id"])
        .values(
            reason_code=COUNT_PENDING
            if order_has_pending_reviews(connection, tables, order["id"])
            else None,
        )
    )
    queue_store_months(
        connection,
        tables,
        calendar[0],
        "sales_payment_time",
        f"{order['id']}:{number}",
        number,
        months,
    )
    payment_audit(
        connection,
        tables,
        order["id"],
        proposal,
        order["paid_at"],
        actor,
        request_id,
        now,
        "apply",
        reason=reason,
        from_sync=from_sync,
    )
    return state


def review_payment_change(
    connection, tables, order_id, revision_no, command, actor, request_id
):
    order, calendar = payment_scope(connection, tables, actor, order_id, write=True)
    revision = tables["sales_order_revision"]
    proposal = (
        connection.execute(
            select(revision).where(
                revision.c.order_id == order_id,
                revision.c.revision_no == revision_no,
                revision.c.time_change_mode.is_not(None),
            )
        )
        .mappings()
        .one_or_none()
    )
    if proposal is None:
        raise BusinessError("payment_time_proposal_not_found", 404)
    target = "approved" if command.action == "approve" else "rejected"
    if proposal["state"] == target:
        return PaymentReviewResult(revision=revision_no, state=target, duplicate=True)
    if (
        proposal["state"] != PENDING
        or order["stock_state"] != "posted"
        or order["refund_state"] != "none"
        or order["refund_review_state"] != "none"
        or proposal["base_revision_no"]
        != effective_payment_revision(connection, tables, order)
    ):
        raise BusinessError("payment_time_revision_conflict")
    now = utc_now()
    if target == "approved":
        finish_payment_change(
            connection,
            tables,
            order,
            proposal,
            calendar,
            actor,
            request_id,
            now,
            automatic=False,
            reason=command.reason,
        )
    else:
        connection.execute(
            revision.update()
            .where(
                revision.c.order_id == order_id, revision.c.revision_no == revision_no
            )
            .values(state=target, reason_code=None, reviewed_by=actor, reviewed_at=now)
        )
        payment_audit(
            connection,
            tables,
            order_id,
            proposal,
            order["paid_at"],
            actor,
            request_id,
            now,
            "reject",
            reason=command.reason,
        )
    return PaymentReviewResult(revision=revision_no, state=target, duplicate=False)
