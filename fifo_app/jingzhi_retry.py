"""Select and retain Jingzhi orders that need their payment window queried again."""

from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.mysql import insert

from fifo_app.jingzhi_client import JingzhiError
from fifo_app.merchant_orders import db_stamp
from fifo_app.operations import BusinessError

SKU_RETRY = "sku_retry"
ORDER_STREAMS = ("orders", "order_history", SKU_RETRY)
MAPPING_ISSUES = (
    "shop_unmapped",
    "merchant_shop_reassignment_conflict",
    "merchant_shop_overlap_unverified",
    "sku_unmapped",
    "product_unavailable",
    "merchant_order_identity_conflict",
    "merchant_order_source_review",
    "merchant_refund_identity_conflict",
)
RETRY_BATCH_SIZE = 20
RETRY_DELAY = timedelta(hours=1)
SHOP_RETRY_REASONS = ("shop_unmapped", "merchant_shop_reassignment_conflict", "merchant_shop_overlap_unverified")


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


def shop_retry_candidates(connection, tables, account_id, now):
    review, issue, run, checkpoint = (
        tables[name] for name in ("merchant_order_review", "sync_issue", "sync_run", "sync_checkpoint")
    )
    query = (
        select(issue.c.id.label("issue_id"), issue.c.next_retry_at, issue.c.object_key, review.c.payload)
        .select_from(issue)
        .join(run, run.c.id == issue.c.run_id)
        .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        .join(review, (review.c.account_id == checkpoint.c.source_account_id)
              & (issue.c.object_key == func.concat("pending:", review.c.source_key)))
        .where(
            review.c.account_id == account_id, review.c.resolution.is_(None),
            review.c.reason_code.in_(SHOP_RETRY_REASONS), issue.c.reason_code == review.c.reason_code,
            issue.c.state == "pending", checkpoint.c.stream.in_(ORDER_STREAMS),
            or_(issue.c.next_retry_at.is_(None), issue.c.next_retry_at <= now),
        )
        .order_by(issue.c.id)
        .execution_options(yield_per=RETRY_BATCH_SIZE)
    )
    candidates = []
    # Reviews with no usable payment time cannot supply a query window.
    # Read past them before applying the limit for this run.
    with connection.execute(query) as rows:
        for row in rows:
            header = row.payload.get("orderDto") if isinstance(row.payload, dict) else None
            if not isinstance(header, dict):
                continue
            try:
                paid = db_stamp(header.get("payTime"))
            except (JingzhiError, BusinessError, OverflowError, OSError, ValueError):
                continue
            if paid:
                candidates.append((row, paid))
                if len(candidates) == RETRY_BATCH_SIZE:
                    break
    return candidates


def reserve_retries(connection, issue, candidates, now):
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
    return ready


def retain_review_retry(connection, tables, account_id, key, raw_key, reason, version):
    """Transfer a resolved identity problem to its next blocker on the original run."""
    if reason not in ("sku_unmapped", "opening_required"):
        return
    issue, run, checkpoint = (tables[name] for name in ("sync_issue", "sync_run", "sync_checkpoint"))
    run_id = connection.scalar(
        select(run.c.id).join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        .join(issue, issue.c.run_id == run.c.id)
        .where(checkpoint.c.source_account_id == account_id, checkpoint.c.stream.in_(ORDER_STREAMS),
               issue.c.object_key.in_((raw_key, key)))
        .order_by(issue.c.id.desc()).limit(1)
    )
    if run_id is not None:
        statement = insert(issue).values(
            run_id=run_id, object_key=key, source_version=version, reason_code=reason, state="pending",
        )
        connection.execute(statement.on_duplicate_key_update(state="pending", next_retry_at=None))
