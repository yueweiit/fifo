"""Select previously observed Jingzhi orders that now have usable SKU rules."""

from datetime import timedelta

from sqlalchemy import func, or_, select

SKU_RETRY = "sku_retry"
ORDER_STREAMS = ("orders", "order_history", SKU_RETRY)
MAPPING_ISSUES = (
    "shop_unmapped",
    "merchant_shop_reassignment_conflict",
    "sku_unmapped",
    "product_unavailable",
    "merchant_order_identity_conflict",
    "merchant_order_source_review",
    "merchant_refund_identity_conflict",
)
RETRY_BATCH_SIZE = 20
RETRY_DELAY = timedelta(hours=1)


def sku_retry_candidates(connection, tables, account_id, now):
    order, shop, store = (tables[name] for name in ("sales_order", "merchant_order", "store"))
    issue, run, checkpoint = (
        tables[name] for name in ("sync_issue", "sync_run", "sync_checkpoint")
    )
    alias, link = tables["merchant_order_source"], tables["merchant_shop"]
    source = order.join(store, store.c.id == order.c.store_id).join(
        shop, shop.c.order_id == order.c.id
    ).join(alias, (alias.c.store_id == shop.c.store_id) & (alias.c.order_no == shop.c.order_no)).join(
        link, (link.c.store_id == shop.c.store_id) & (link.c.account_id == alias.c.account_id)
    )
    issue_key = func.concat("s:", shop.c.store_id, ":", shop.c.order_no)
    # A closed sale can retain merchant_closed while its refund needs an SKU.
    waiting_for_rule = or_(
        (order.c.stock_state == "pending")
        & order.c.stock_revision_no.is_(None)
        & order.c.reason_code.in_(("sku_unmapped", "opening_required")),
        (shop.c.refund_incomplete == 1) & (shop.c.attention == "sku_unmapped"),
    )
    # Use the most recent discovery window for each order.
    # Rank before applying the retry delay so duplicate observations share one schedule.
    windows = (
        select(
            issue.c.id.label("issue_id"),
            issue.c.next_retry_at,
            alias.c.external_order_no,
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
            alias.c.account_id == account_id,
            link.c.active.is_(True),
            checkpoint.c.stream.in_(ORDER_STREAMS),
            store.c.active.is_(True),
            waiting_for_rule,
            order.c.paid_at.is_not(None),
            issue.c.reason_code.in_(("sku_unmapped", "opening_required")),
            issue.c.state == "pending",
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


def reserve_sku_retries(connection, issue, candidates, now):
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
    return {
        (row.store_id, row.external_order_no)
        for row in candidates
        if row.issue_id in ready
    }
