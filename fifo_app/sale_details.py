"""Review and post non-refund changes to the goods on an already booked order."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from fifo_app.access import SALE_DETAIL_REVIEW
from fifo_app.cost_replay import report_month
from fifo_app.costs import return_usage
from fifo_app.count_reconciliation import (
    REPLAY_CONFLICTS,
    confirmed_count_balances,
    review_key,
)
from fifo_app.daily_provision import HISTORY_REVIEW
from fifo_app.fifo import close_sale_allocations, rebuild_product_fifo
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
    DETAIL_AMENDED,
    DISPATCH_STATES,
    current_sku_rules,
    dispatch_observed,
    order_has_pending_reviews,
    sales_components,
    write_sale_parts,
    write_sales_lines,
)

PENDING = "detail_pending"
KEPT = "detail_kept"
SUPERSEDED = "detail_superseded"
DETAIL_STATES = (PENDING, DETAIL_AMENDED, KEPT, SUPERSEDED)
SHIPMENT_UNKNOWN = "sale_detail_shipment_unknown"
DISPATCHED = "sale_detail_dispatched"
COUNT_CONFLICT = "sale_detail_count_conflict"
WAREHOUSE_CONFLICT = "sale_detail_warehouse_conflict"
PROVISION_CONFLICT = "sale_detail_provision_conflict"
UNMAPPED = "sale_detail_sku_unmapped"
BLOCKED_REASON = "sale_detail_review_required"
SOURCE_CONFLICTS = {
    "source_version_missing",
    "source_version_conflict",
    "sale_detail_amount_missing",
    "detail_quantity_mismatch",
    "detail_refund_conflict",
}
REVIEW_CONFLICTS = REPLAY_CONFLICTS | {
    COUNT_CONFLICT,
    WAREHOUSE_CONFLICT,
    PROVISION_CONFLICT,
    UNMAPPED,
    DISPATCHED,
    HISTORY_REVIEW,
    "purchase_cost_provision_requires_review",
    "purchase_cost_source_requires_review",
    "product_unavailable",
    "component_quantity_out_of_range",
}


class DetailReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm_unshipped", "keep_original"]
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]


class DetailReviewResult(BaseModel):
    revision: int
    state: str
    duplicate: bool


class SourceLine(BaseModel):
    source_line_key: str
    sales_sku: str | None
    packs: int
    line_type: str


class DetailChange(BaseModel):
    revision: int
    base_revision: int
    state: str
    source_version: str
    fulfillment_state: str
    evidence_ref: str | None
    reason_code: str | None
    observed_at: datetime
    old_lines: list[SourceLine]
    new_lines: list[SourceLine]
    can_confirm_unshipped: bool


class DetailHistory(BaseModel):
    items: list[DetailChange]
    can_review: bool
    next_before_revision: int | None


def supersede_detail_changes(connection, tables, order_id):
    revision = tables["sales_order_revision"]
    connection.execute(
        revision.update()
        .where(
            revision.c.order_id == order_id,
            revision.c.state == PENDING,
        )
        .values(state=SUPERSEDED, reason_code="sale_detail_source_changed")
    )


def order_lines(connection, tables, order_id, revision):
    line = tables["sales_order_line"]
    return connection.execute(
        select(line)
        .where(
            line.c.order_id == order_id,
            line.c.revision_no == revision,
        )
        .order_by(line.c.source_line_key)
    ).all()


def physical_packs(lines):
    totals = Counter()
    for line in lines:
        if line.line_type == "physical":
            totals[line.sales_sku] += line.packs
    return totals


def frozen_rules(connection, tables, order_id, revision_no):
    line, component = tables["sales_order_line"], tables["sales_component"]
    by_line = defaultdict(list)
    for row in connection.execute(
        select(
            line.c.id,
            line.c.sales_sku,
            line.c.sku_rule_id,
            component.c.product_id,
            component.c.component_role,
            component.c.units_per_pack,
        )
        .join(component, component.c.line_id == line.c.id)
        .where(line.c.order_id == order_id, line.c.revision_no == revision_no)
        .order_by(line.c.id, component.c.product_id, component.c.component_role)
    ):
        by_line[(row.id, row.sales_sku, row.sku_rule_id)].append(
            (row.product_id, row.component_role, row.units_per_pack)
        )
    result = {}
    for (_, sku, rule_id), parts in by_line.items():
        rule = (rule_id, parts)
        if sku in result and result[sku] != rule:
            raise BusinessError(UNMAPPED)
        result[sku] = rule
    return result


def write_detail_delta(
    connection, tables, order, revision, old, new, actor, request_id, now, from_sync
):
    delta = Counter()
    for item in old:
        delta[item.product_id] += item.units
    for item in new:
        delta[item.product_id] -= item.units
    quantities = {product: units for product, units in sorted(delta.items()) if units}
    if quantities:
        connection.execute(
            tables["stock_movement"].insert(),
            [
                {
                    "product_id": product,
                    "qty_delta": units,
                    "source_type": "sales_order",
                    "source_line_id": order["id"],
                    "action": "sale_detail_delta",
                    "posting_key": f"sale-detail:{order['id']}:{revision}:{product}",
                    "effective_at": order["paid_at"],
                    "recorded_at": now,
                    "actor_type": "task" if from_sync else "user",
                    "actor_id": str(actor),
                    "request_id": request_id,
                }
                for product, units in quantities.items()
            ],
        )
    return quantities


def ensure_revisable(connection, tables, order, old):
    if dispatch_observed(connection, tables, order["id"]):
        raise BusinessError(DISPATCHED)
    if order_has_pending_reviews(connection, tables, order["id"]) or return_usage(
        connection, tables, {item.id for item in old}
    ):
        raise BusinessError(WAREHOUSE_CONFLICT)
    review, proof = tables["count_review"], tables["count_review_evidence"]
    if (
        connection.scalar(
            select(proof.c.review_id)
            .join(review, review.c.id == proof.c.review_id)
            .where(
                review.c.source_key
                == review_key(order["source_account_id"], order["external_order_no"])
            )
            .limit(1)
        )
        is not None
    ):
        raise BusinessError(WAREHOUSE_CONFLICT)


def apply_detail_change(
    connection,
    tables,
    order,
    proposal,
    calendar,
    actor,
    request_id,
    now,
    *,
    from_sync,
    review_reason=None,
):
    number, paid_at = proposal["revision_no"], order["paid_at"]
    old = sales_components(connection, tables, order["id"], order["stock_revision_no"])
    ensure_revisable(connection, tables, order, old)
    lines = order_lines(connection, tables, order["id"], number)
    rules = frozen_rules(connection, tables, order["id"], order["stock_revision_no"])
    introduced = [
        line
        for line in lines
        if line.line_type == "physical" and line.sales_sku not in rules
    ]
    rules.update(
        current_sku_rules(connection, tables, order["store_id"], introduced, paid_at)
    )
    if any(line.sales_sku not in rules for line in introduced):
        raise BusinessError(UNMAPPED)

    retiring = defaultdict(list)
    for part in old:
        retiring[part.product_id].append(part.id)
    product_ids = set(retiring) | {
        product
        for row in lines
        if row.line_type == "physical"
        for product, _, _ in rules[row.sales_sku][1]
    }
    versions = lock_products(connection, tables, product_ids)
    entity, _, timezone = calendar
    counts = confirmed_count_balances(connection, tables, versions, paid_at)
    checkpoints = provision_checkpoints(connection, tables, versions, paid_at, timezone)
    line_table, header, revision = (
        tables[name]
        for name in ("sales_order_line", "sales_order", "sales_order_revision")
    )
    for row in lines:
        if row.line_type == "physical":
            rule_id, parts = rules[row.sales_sku]
            connection.execute(
                line_table.update()
                .where(line_table.c.id == row.id)
                .values(sku_rule_id=rule_id)
            )
            write_sale_parts(
                connection, tables, order["id"], number, row.id, row.packs, parts
            )
    connection.execute(
        header.update()
        .where(header.c.id == order["id"])
        .values(
            applied_revision_no=number,
            stock_revision_no=number,
            reason_code=None,
        )
    )
    if counts != confirmed_count_balances(connection, tables, versions, paid_at):
        raise BusinessError(COUNT_CONFLICT)
    new = sales_components(connection, tables, order["id"], number)
    delta = write_detail_delta(
        connection, tables, order, number, old, new, actor, request_id, now, from_sync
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
                source_key=f"sale-detail:{order['id']}:{number}",
                effective_at=paid_at,
                recorded_at=now,
                record_sources=partial(
                    close_sale_allocations,
                    connection,
                    tables,
                    product,
                    retiring[product],
                ),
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
    months.add((report_month(paid_at, timezone), order["store_id"]))
    months.update((month, shop) for month, shops in changes.items() for shop in shops)
    updates = {"state": DETAIL_AMENDED, "reason_code": None}
    if review_reason:
        updates.update(
            evidence_ref="warehouse_review",
            reviewed_by=actor,
            reviewed_at=now,
        )
    connection.execute(
        revision.update()
        .where(
            revision.c.order_id == order["id"],
            revision.c.revision_no == number,
        )
        .values(**updates)
    )
    queue_store_months(
        connection,
        tables,
        entity,
        "sales_detail_change",
        f"{order['id']}:{number}",
        number,
        months,
    )
    detail_audit(
        connection,
        tables,
        order,
        proposal,
        actor,
        request_id,
        now,
        "apply",
        from_sync=from_sync,
        reason=review_reason,
        delta=delta,
    )


def detail_audit(
    connection,
    tables,
    order,
    proposal,
    actor,
    request_id,
    now,
    action,
    *,
    from_sync,
    reason=None,
    delta=None,
):
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        actor_type="task" if from_sync else "user",
        action=f"sales.detail_change.{action}",
        entity_type="sales_order",
        entity_id=order["id"],
        recorded_at=now,
        before_values={"revision": proposal["base_revision_no"]},
        values={
            "revision": proposal["revision_no"],
            "fulfillment_state": proposal["fulfillment_state"],
            "evidence_ref": proposal["evidence_ref"],
            "reason": reason,
            "quantity_delta": delta,
        },
    )


def observe_detail_change(
    connection,
    tables,
    order,
    fiscal,
    snapshot,
    calendar,
    actor,
    request_id,
    now,
    *,
    number,
    source_version,
    digest,
    fulfillment,
    evidence_ref,
    source_issue,
    from_sync,
):
    revision, header = tables["sales_order_revision"], tables["sales_order"]
    amount = snapshot.order_price if fiscal["currency"] else None
    issue = source_issue
    if issue is None:
        if fulfillment in DISPATCH_STATES or dispatch_observed(
            connection, tables, order["id"]
        ):
            issue = DISPATCHED
        elif fiscal["source_order_amount"] is not None and snapshot.order_price is None:
            issue = "sale_detail_amount_missing"
        elif fulfillment != "unshipped":
            issue = SHIPMENT_UNKNOWN
    proposal = {
        "order_id": order["id"],
        "revision_no": number,
        "base_revision_no": order["stock_revision_no"],
        "source_version": source_version,
        "content_hash": digest,
        "store_id": order["store_id"],
        "paid_at": order["paid_at"],
        "refund_state": "none",
        "fee_state": fiscal["fee_state"],
        "fulfillment_state": fulfillment,
        "evidence_ref": evidence_ref,
        "observed_at": now,
        "state": PENDING,
        "reason_code": issue,
        "source_order_amount": amount,
        "goods_amount": amount,
        "currency_revision_id": fiscal["currency_revision_id"],
        "currency": fiscal["currency"],
        "unallocated_revenue": amount,
        "revenue_state": (
            "unallocated"
            if amount is not None
            else "pending_currency"
            if snapshot.order_price is not None
            else "pending_amount"
        ),
    }
    supersede_detail_changes(connection, tables, order["id"])
    connection.execute(revision.insert().values(**proposal))
    write_sales_lines(connection, tables, order["id"], number, snapshot.lines, {})
    if not order["source_version"].startswith("jz@") or source_version.startswith(
        "jz@"
    ):
        connection.execute(
            header.update()
            .where(header.c.id == order["id"])
            .values(source_version=source_version)
        )
    if issue is None:
        try:
            with connection.begin_nested():
                apply_detail_change(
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
        except BusinessError as error:
            if error.code not in REVIEW_CONFLICTS:
                raise
            issue = error.code
            connection.execute(
                revision.update()
                .where(
                    revision.c.order_id == order["id"],
                    revision.c.revision_no == number,
                )
                .values(reason_code=issue)
            )
        else:
            return None
    detail_audit(
        connection,
        tables,
        order,
        proposal,
        actor,
        request_id,
        now,
        "observe",
        from_sync=from_sync,
        reason=issue,
    )
    return BLOCKED_REASON


def detail_scope(connection, tables, actor, order_id, *, write=False):
    calendar = business_calendar(connection, tables)
    header, shop = tables["sales_order"], tables["store"]
    query = select(header).where(header.c.id == order_id)
    shop_query = select(shop.c.id).where(
        shop.c.id
        == select(header.c.store_id).where(header.c.id == order_id).scalar_subquery(),
        shop.c.entity_id == calendar[0],
    )
    # Keep the store-before-order lock order used by Jingzhi order posting.
    store_id = connection.scalar(
        shop_query.with_for_update(read=True) if write else shop_query
    )
    if store_id is None:
        raise BusinessError("order_not_found", 404)
    query = query.where(header.c.store_id == store_id)
    order = (
        connection.execute(query.with_for_update() if write else query)
        .mappings()
        .one_or_none()
    )
    if order is None:
        raise BusinessError("order_not_found", 404)
    permission = SALE_DETAIL_REVIEW if write else "sales.orders.read"
    if not has_permission(connection, tables, actor, permission, store_id):
        raise BusinessError("sale_detail_permission_denied", 403)
    return order, calendar


def can_confirm(connection, tables, order, proposal):
    return (
        proposal["state"] == PENDING
        and proposal["reason_code"] not in SOURCE_CONFLICTS | {DISPATCHED}
        and order["stock_state"] == "posted"
        and order["stock_revision_no"] == proposal["base_revision_no"]
        and order["refund_state"] == "none"
        and order["refund_review_state"] == "none"
        and order["paid_at"] == proposal["paid_at"]
        and not dispatch_observed(connection, tables, order["id"])
    )


def detail_history(connection, tables, actor, order_id, before, limit):
    order, _ = detail_scope(connection, tables, actor, order_id)
    revision = tables["sales_order_revision"]
    query = select(revision).where(
        revision.c.order_id == order_id, revision.c.state.in_(DETAIL_STATES)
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
    can_review = has_permission(
        connection, tables, actor, SALE_DETAIL_REVIEW, order["store_id"]
    )
    numbers = {
        row[key] for row in rows[:limit] for key in ("revision_no", "base_revision_no")
    }
    lines = defaultdict(list)
    if numbers:
        line = tables["sales_order_line"]
        for row in connection.execute(
            select(line)
            .where(line.c.order_id == order_id, line.c.revision_no.in_(numbers))
            .order_by(line.c.source_line_key)
        ):
            lines[row.revision_no].append(
                SourceLine(
                    source_line_key=row.source_line_key,
                    sales_sku=row.sales_sku,
                    packs=row.packs,
                    line_type=row.line_type,
                )
            )
    return DetailHistory(
        can_review=can_review,
        items=[
            DetailChange(
                revision=row["revision_no"],
                base_revision=row["base_revision_no"],
                state=row["state"],
                source_version=row["source_version"],
                fulfillment_state="unshipped"
                if row["evidence_ref"] == "warehouse_review"
                else row["fulfillment_state"],
                evidence_ref=row["evidence_ref"],
                reason_code=row["reason_code"],
                observed_at=row["observed_at"].replace(tzinfo=UTC),
                old_lines=lines[row["base_revision_no"]],
                new_lines=lines[row["revision_no"]],
                can_confirm_unshipped=can_review
                and can_confirm(connection, tables, order, row),
            )
            for row in rows[:limit]
        ],
        next_before_revision=rows[limit - 1]["revision_no"]
        if len(rows) > limit
        else None,
    )


def review_detail_change(
    connection, tables, order_id, number, command, actor, request_id
):
    order, calendar = detail_scope(connection, tables, actor, order_id, write=True)
    revision = tables["sales_order_revision"]
    scope = (revision.c.order_id == order_id, revision.c.revision_no == number)
    proposal = (
        connection.execute(
            select(revision).where(*scope, revision.c.state.in_(DETAIL_STATES))
        )
        .mappings()
        .one_or_none()
    )
    if proposal is None:
        raise BusinessError("sale_detail_proposal_not_found", 404)
    target = DETAIL_AMENDED if command.action == "confirm_unshipped" else KEPT
    if proposal["state"] == target:
        return DetailReviewResult(revision=number, state=target, duplicate=True)
    if proposal["state"] != PENDING:
        raise BusinessError("sale_detail_revision_conflict")
    now = utc_now()
    if target == DETAIL_AMENDED:
        if not can_confirm(connection, tables, order, proposal):
            raise BusinessError("sale_detail_confirmation_blocked")
        apply_detail_change(
            connection,
            tables,
            order,
            proposal,
            calendar,
            actor,
            request_id,
            now,
            from_sync=False,
            review_reason=command.reason,
        )
    else:
        connection.execute(
            revision.update()
            .where(*scope)
            .values(state=KEPT, reviewed_by=actor, reviewed_at=now)
        )
        detail_audit(
            connection,
            tables,
            order,
            proposal,
            actor,
            request_id,
            now,
            "keep",
            from_sync=False,
            reason=command.reason,
        )
    return DetailReviewResult(revision=number, state=target, duplicate=False)
