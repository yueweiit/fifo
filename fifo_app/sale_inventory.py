"""Publish a frozen sales revision and any resulting count adjustments atomically."""

from sqlalchemy import func, select

from fifo_app.contracts import MAX_QUANTITY
from fifo_app.count_reconciliation import (
    PENDING,
    REPLAY_CONFLICTS,
    Trigger,
    keep_original_count,
    plan_reviews,
    register_evidence,
    relevant_counts,
    save_review,
)
from fifo_app.fifo import rebuild_product_fifo
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    lock_products,
    utc_now,
)
from fifo_app.report_periods import queue_store_months, sales_cost_months

COUNT_PENDING = "count_review_pending"
COUNT_BLOCKED = "count_review_required"
DETAIL_AMENDED = "detail_amended"
DISPATCH_STATES = {"shipped", "partially_shipped", "delivered"}


def dispatch_observed(connection, tables, order_id):
    revision = tables["sales_order_revision"]
    return (
        connection.scalar(
            select(revision.c.revision_no)
            .where(
                revision.c.order_id == order_id,
                revision.c.fulfillment_state.in_(DISPATCH_STATES),
            )
            .limit(1)
        )
        is not None
    )


def write_sales_lines(connection, tables, order_id, revision_no, lines, rules):
    line = tables["sales_order_line"]
    for row in sorted(lines, key=lambda item: item.source_line_key):
        rule_id, parts = (
            rules.get(row.sales_sku, (None, ()))
            if row.line_type == "physical"
            else (None, ())
        )
        line_id = connection.execute(
            line.insert().values(
                order_id=order_id,
                revision_no=revision_no,
                source_line_key=row.source_line_key,
                sales_sku=row.sales_sku,
                packs=row.packs,
                sku_rule_id=rule_id,
                line_type=row.line_type,
                amount_state="unavailable",
            )
        ).inserted_primary_key[0]
        write_sale_parts(
            connection, tables, order_id, revision_no, line_id, row.packs, parts
        )


def write_sale_parts(connection, tables, order_id, revision_no, line_id, packs, parts):
    component = tables["sales_component"]
    entries = []
    for product_id, role, units_per_pack in parts:
        units = packs * units_per_pack
        if units > MAX_QUANTITY:
            raise BusinessError("component_quantity_out_of_range", 422)
        entries.append(
            {
                "line_id": line_id,
                "order_id": order_id,
                "revision_no": revision_no,
                "product_id": product_id,
                "component_role": role,
                "role_source": "sku_rule",
                "units_per_pack": units_per_pack,
                "units": units,
                "revenue_basis_units": 0,
                "amount_source": "gift_excluded" if role == "gift" else "pending",
                "allocated_revenue": 0 if role == "gift" else None,
            }
        )
    if entries:
        connection.execute(component.insert(), entries)


def current_sku_rules(connection, tables, store_id, lines, paid_at):
    skus = {
        line.sales_sku
        for line in lines
        if line.line_type == "physical" and line.sales_sku
    }
    if not skus:
        return {}
    rule, component = tables["sku_rule"], tables["sku_component"]
    candidates = (
        select(
            rule.c.id,
            rule.c.sales_sku,
            rule.c.status,
            func.row_number()
            .over(
                partition_by=rule.c.sales_sku,
                order_by=(rule.c.effective_at.desc(), rule.c.revision.desc()),
            )
            .label("position"),
        )
        .where(
            rule.c.store_id == store_id,
            rule.c.sales_sku.in_(skus),
            rule.c.effective_at <= paid_at,
        )
        .subquery()
    )
    rows = connection.execute(
        select(
            candidates.c.id,
            candidates.c.sales_sku,
            component.c.product_id,
            component.c.component_role,
            component.c.units_per_pack,
        )
        .join(component, candidates.c.id == component.c.rule_id)
        .where(candidates.c.position == 1, candidates.c.status == "active")
        .order_by(
            candidates.c.sales_sku, component.c.product_id, component.c.component_role
        )
    )
    mappings = {}
    for row in rows:
        _, parts = mappings.setdefault(row.sales_sku, (row.id, []))
        parts.append((row.product_id, row.component_role, row.units_per_pack))
    return mappings


def sales_components(connection, tables, order_id, revision_no):
    component = tables["sales_component"]
    return connection.execute(
        select(component.c.id, component.c.product_id, component.c.units)
        .where(
            component.c.order_id == order_id,
            component.c.revision_no == revision_no,
        )
        .order_by(component.c.id)
    ).all()


def write_sale_movements(connection, tables, components, trigger, synchronized):
    if not components:
        return
    connection.execute(
        tables["stock_movement"].insert(),
        [
            {
                "product_id": item.product_id,
                "qty_delta": -item.units,
                "source_type": "sales_component",
                "source_line_id": item.id,
                "action": "sale",
                "posting_key": f"sale:{item.id}",
                "effective_at": trigger.paid_at,
                "recorded_at": trigger.now,
                "actor_type": "task" if synchronized else "user",
                "actor_id": str(trigger.actor),
                "request_id": trigger.request_id,
            }
            for item in components
        ],
    )


def queue_affected_sales(connection, tables, trigger, changed, *, count_related):
    if not changed:
        return
    entity, _, timezone = business_calendar(connection, tables)
    origin = (
        f"review:{trigger.manual_review_id}"
        if trigger.already_posted
        else f"order:{trigger.order_id}"
    )
    queue_store_months(
        connection,
        tables,
        entity,
        "late_order_fifo" if count_related else "sales_fifo",
        f"{origin}:{trigger.revision}",
        trigger.revision,
        sales_cost_months(connection, tables, changed, timezone),
    )


def commit_sale_inventory(connection, tables, trigger, versions, *, synchronized=False):
    components = sales_components(
        connection, tables, trigger.order_id, trigger.revision
    )
    counts = relevant_counts(connection, tables, trigger, versions)
    decisions = []
    try:
        with connection.begin_nested():
            if not trigger.already_posted:
                write_sale_movements(
                    connection, tables, components, trigger, synchronized
                )
            decisions = plan_reviews(connection, tables, trigger, counts, components)
            rebuild_ids = (
                {
                    item.count["product_id"]
                    for item in decisions
                    if item.state == "applied"
                }
                if trigger.already_posted
                else versions.keys()
            )
            for item in decisions:
                product_id = item.count["product_id"]
                save_review(
                    connection,
                    tables,
                    trigger,
                    item,
                    versions[product_id] + (product_id in rebuild_ids),
                    components,
                )
            changed = set()
            for product_id in sorted(rebuild_ids):
                key = (
                    f"count-review-post:{trigger.manual_review_id}"
                    if trigger.already_posted
                    else f"sale-order:{trigger.order_id}:{trigger.revision}"
                )
                changed.update(
                    rebuild_product_fifo(
                        connection,
                        tables,
                        product_id=product_id,
                        old_version=versions[product_id],
                        source_key=key,
                        effective_at=trigger.paid_at,
                        recorded_at=trigger.now,
                    )
                )
            queue_affected_sales(
                connection, tables, trigger, changed, count_related=bool(counts)
            )
    except BusinessError as error:
        if not decisions or error.code not in REPLAY_CONFLICTS:
            raise
        for item in decisions:
            save_review(
                connection,
                tables,
                trigger,
                item,
                versions[item.count["product_id"]],
                components,
                blocked=True,
            )
        if not trigger.already_posted:
            return False, COUNT_BLOCKED
    return True, COUNT_PENDING if order_has_pending_reviews(
        connection, tables, trigger.order_id
    ) else None


def order_has_pending_reviews(connection, tables, order_id):
    review = tables["count_review"]
    return (
        connection.scalar(
            select(review.c.id)
            .where(review.c.order_id == order_id, review.c.state == PENDING)
            .limit(1)
        )
        is not None
    )


def close_count_sync_issues(connection, tables, order_id):
    if order_has_pending_reviews(connection, tables, order_id):
        return
    order, issue, run, checkpoint = (
        tables[key]
        for key in (
            "sales_order",
            "sync_issue",
            "sync_run",
            "sync_checkpoint",
        )
    )
    identity = connection.execute(
        select(order.c.source_account_id, order.c.external_order_no).where(
            order.c.id == order_id
        )
    ).one()
    connection.execute(
        issue.update()
        .where(
            issue.c.object_key == identity.external_order_no,
            issue.c.reason_code.in_((COUNT_PENDING, COUNT_BLOCKED)),
            issue.c.state == "pending",
            issue.c.run_id.in_(
                select(run.c.id)
                .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
                .where(checkpoint.c.source_account_id == identity.source_account_id)
            ),
        )
        .values(state="resolved")
    )


def record_warehouse_evidence(connection, tables, count_id, body, actor, request_id):
    identifier, order, changed = register_evidence(
        connection, tables, count_id, body, actor, request_id
    )
    if (
        not changed
        or not order
        or (
            order["stock_revision_no"] is None and order["reason_code"] != COUNT_BLOCKED
        )
    ):
        return identifier
    revision = tables["sales_order_revision"]
    revision_no = order["stock_revision_no"] or connection.scalar(
        select(func.max(revision.c.revision_no)).where(
            revision.c.order_id == order["id"]
        )
    )
    if order["stock_revision_no"] is None and order["refund_state"] != "none":
        raise BusinessError("count_review_order_unavailable")
    trigger = Trigger(
        order["id"],
        revision_no,
        order["source_account_id"],
        order["external_order_no"],
        order["logistics_at"] or order["paid_at"],
        actor,
        request_id,
        utc_now(),
        order["stock_revision_no"] is not None,
        manual_review_id=identifier,
    )
    components = sales_components(connection, tables, trigger.order_id, revision_no)
    versions = lock_products(
        connection, tables, {item.product_id for item in components}
    )
    posted, reason = commit_sale_inventory(connection, tables, trigger, versions)
    order_table = tables["sales_order"]
    if posted and not trigger.already_posted:
        connection.execute(
            revision.update()
            .where(
                revision.c.order_id == trigger.order_id,
                revision.c.revision_no == revision_no,
            )
            .values(state="applied", reason_code=None)
        )
        connection.execute(
            order_table.update()
            .where(order_table.c.id == trigger.order_id)
            .values(
                stock_state="posted",
                stock_revision_no=revision_no,
                applied_revision_no=revision_no,
                reason_code=reason,
            )
        )
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor,
            action="sales.order.post",
            entity_type="sales_order",
            entity_id=trigger.order_id,
            values={
                "revision": revision_no,
                "stock_state": "posted",
                "reason_code": reason,
            },
            recorded_at=trigger.now,
        )
    elif (
        trigger.already_posted
        and order["reason_code"] == COUNT_PENDING
        and reason is None
    ):
        connection.execute(
            order_table.update()
            .where(order_table.c.id == trigger.order_id)
            .values(reason_code=None)
        )
    close_count_sync_issues(connection, tables, trigger.order_id)
    return identifier


def retain_warehouse_count(connection, tables, identifier, actor, request_id, body):
    order_id = keep_original_count(
        connection, tables, identifier, actor, request_id, body.reason
    )
    if not order_has_pending_reviews(connection, tables, order_id):
        order = tables["sales_order"]
        connection.execute(
            order.update()
            .where(order.c.id == order_id, order.c.reason_code == COUNT_PENDING)
            .values(reason_code=None)
        )
        close_count_sync_issues(connection, tables, order_id)
    return identifier
