"""Select previously observed Jingzhi orders that now have usable SKU rules."""

from datetime import timedelta

from sqlalchemy import func, or_, select

from fifo_app.catalog_usage import unlinked_catalog_order_skus

SKU_RETRY = "sku_retry"
ORDER_STREAMS = ("orders", "order_history", SKU_RETRY)
MAPPING_ISSUES = ("shop_unmapped", "sku_unmapped", "product_unavailable")
RETRY_BATCH_SIZE = 20
RETRY_DELAY = timedelta(hours=1)


def sku_retry_candidates(connection, tables, account_id, now, *, merchant=False):
    order, revision, line, store = (
        tables[name]
        for name in ("sales_order", "sales_order_revision", "sales_order_line", "store")
    )
    issue, run, checkpoint = (
        tables[name] for name in ("sync_issue", "sync_run", "sync_checkpoint")
    )
    rule, component = tables["sku_rule"], tables["sku_component"]
    latest_revision = (
        select(func.max(revision.c.revision_no))
        .where(revision.c.order_id == order.c.id)
        .correlate(order)
        .scalar_subquery()
    )
    version = rule.alias("retry_effective_sku")
    effective_rule_id = (
        select(version.c.id)
        .where(
            version.c.store_id == order.c.store_id,
            version.c.sales_sku == line.c.sales_sku,
            version.c.effective_at <= order.c.paid_at,
        )
        .order_by(version.c.effective_at.desc(), version.c.revision.desc())
        .limit(1)
        .correlate(order, line)
        .scalar_subquery()
    )
    usable_rule = (
        select(rule.c.id)
        .join(component, component.c.rule_id == rule.c.id)
        .where(rule.c.id == effective_rule_id, rule.c.status == "active")
        .correlate(order, line)
        .exists()
    )
    still_unmapped = (
        select(line.c.id)
        .where(
            line.c.order_id == order.c.id,
            line.c.revision_no == latest_revision,
            line.c.line_type == "physical",
            ~usable_rule,
        )
        .correlate(order)
        .exists()
    )
    binding = tables["catalog_order_sku"]
    can_create_catalog_product = (
        unlinked_catalog_order_skus(tables)
        .where(
            binding.c.source_account_id == order.c.source_account_id,
            binding.c.store_id == order.c.store_id,
            binding.c.sales_sku == line.c.sales_sku,
        )
        .correlate(order, line)
        .exists()
    )
    needs_catalog_product = (
        select(line.c.id)
        .where(
            line.c.order_id == order.c.id,
            line.c.revision_no == latest_revision,
            line.c.line_type == "physical",
            ~usable_rule,
            can_create_catalog_product,
        )
        .correlate(order)
        .exists()
    )
    source = order.join(store, store.c.id == order.c.store_id)
    number = order.c.external_order_no
    issue_key = number
    waiting_for_rule = (
        (order.c.stock_state == "pending")
        & order.c.stock_revision_no.is_(None)
        & (order.c.reason_code == "sku_unmapped")
    )
    if merchant:
        shop = tables["merchant_order"]
        source = source.join(shop, shop.c.order_id == order.c.id)
        number = shop.c.order_no
        issue_key = func.concat("s:", shop.c.store_id, ":", number)
        # A closed sale keeps merchant_closed even when its refund needs a SKU.
        waiting_for_rule = or_(
            waiting_for_rule,
            (order.c.reason_code == "opening_required")
            & order.c.stock_revision_no.is_(None),
            (shop.c.refund_incomplete == 1) & (shop.c.attention == "sku_unmapped"),
        )
    # Use the most recent discovery window for each order.
    # Rank before applying the retry delay so duplicate observations share one schedule.
    windows = (
        select(
            issue.c.id.label("issue_id"),
            issue.c.next_retry_at,
            number.label("external_order_no"),
            order.c.store_id,
            order.c.paid_at,
            run.c.window_start,
            run.c.window_end,
            func.row_number()
            .over(partition_by=order.c.id, order_by=issue.c.id.desc())
            .label("position"),
        )
        .select_from(
            source.join(issue, issue.c.object_key == issue_key)
            .join(run, run.c.id == issue.c.run_id)
            .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        )
        .where(
            order.c.source_account_id == account_id,
            checkpoint.c.source_account_id == account_id,
            checkpoint.c.stream.in_(ORDER_STREAMS),
            store.c.active.is_(True),
            waiting_for_rule,
            order.c.paid_at.is_not(None) if merchant else True,
            issue.c.reason_code.in_(("sku_unmapped", "opening_required"))
            if merchant
            else issue.c.reason_code == "sku_unmapped",
            issue.c.state == "pending",
            # A new merchant alias can resolve a raw SKU without a rule under its old name.
            True if merchant else or_(~still_unmapped, needs_catalog_product),
        )
        .subquery()
    )
    return connection.execute(
        select(windows)
        .where(
            windows.c.position == 1,
            or_(windows.c.next_retry_at.is_(None), windows.c.next_retry_at <= now),
        )
        .order_by(windows.c.next_retry_at, windows.c.issue_id)
        .limit(RETRY_BATCH_SIZE)
    ).all()


def reserve_sku_retries(connection, issue, candidates, now, *, merchant=False):
    due = (
        issue.c.id.in_([row.issue_id for row in candidates]),
        issue.c.state == "pending",
        or_(issue.c.next_retry_at.is_(None), issue.c.next_retry_at <= now),
    )
    ready = set(connection.scalars(select(issue.c.id).where(*due).with_for_update()))
    if ready:
        connection.execute(
            issue.update()
            .where(issue.c.id.in_(ready))
            .values(attempts=issue.c.attempts + 1, next_retry_at=now + RETRY_DELAY)
        )
    if merchant:
        return {
            (row.store_id, row.external_order_no)
            for row in candidates
            if row.issue_id in ready
        }
    return {
        row.external_order_no: row.store_id
        for row in candidates
        if row.issue_id in ready
    }
