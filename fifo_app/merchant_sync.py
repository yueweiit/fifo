"""Shop-specific readers using the existing worker leases, checkpoint and issue tables."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, or_, select

from fifo_app.jingzhi_client import (
    JingzhiError,
    content_fingerprint,
    identifier,
    utc_field,
)
from fifo_app.merchant_orders import (
    identify,
    observe,
    resolve_store,
    source_observation,
)
from fifo_app.merchant_reviews import REVIEW_REASONS, close_shop_review, log_review
from fifo_app.operations import BusinessError, active_actor, write_transaction

MISSING_ORDER = "merchant_recheck_missing"


def existing_issue(worker, conn, key, reason):
    """Keep the first discovery and retry timer across runs and order streams."""
    account, issue, run, checkpoint = (
        worker.tables[name]
        for name in ("merchant_account", "sync_issue", "sync_run", "sync_checkpoint")
    )
    # Different streams own different leases. Serialize discovery per merchant.
    conn.execute(
        select(account.c.account_id)
        .where(account.c.account_id == worker.account_id)
        .with_for_update()
    ).one()
    rows = conn.execute(
        select(issue.c.id, issue.c.reason_code)
        .join(run, run.c.id == issue.c.run_id)
        .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        .where(
            checkpoint.c.source_account_id == worker.account_id,
            issue.c.object_key == key,
            issue.c.state == "pending",
            issue.c.reason_code == MISSING_ORDER if reason == MISSING_ORDER else True,
        )
        .order_by(issue.c.id.desc())
    ).all()
    if not rows:
        return False
    # Retain history when a previously blocked observation changes reason.
    keep = next((row.id for row in rows if row.reason_code == reason), None)
    obsolete = [row.id for row in rows if row.id != keep]
    if obsolete:
        conn.execute(
            issue.update().where(issue.c.id.in_(obsolete)).values(state="resolved")
        )
    return keep is not None


def refresh_catalog(worker, claim, result, heartbeat):
    table = worker.tables["catalog_item"]
    records = {}
    issues = []
    for row in worker.client.catalog(heartbeat):
        result.read_count += 1
        original = identifier(row.get("originalSkuCode"))
        mapped = identifier(row.get("mappingSkuCode"))
        owner = identifier(row.get("merchantUid"))
        if not original or not mapped or not owner:
            issues.append((content_fingerprint(row), "catalog_field_invalid"))
            continue
        key = content_fingerprint([owner, original])
        if key in records and records[key]["code"] != mapped:
            raise JingzhiError("merchant_mapping_conflict")
        title = (
            identifier(row.get("mappingSkuTitle"), 255)
            or identifier(row.get("skuName"), 255)
            or identifier(row.get("goodName"), 255)
            or mapped
        )
        identity = {
            "merchantUid": owner,
            "originalSkuCode": original,
            "parentSkuCode": identifier(row.get("parentSkuCode")),
            "childCount": identifier(row.get("childCount")),
        }
        records[key] = {
            "source_account_id": worker.account_id,
            "source_key": key,
            "name": title,
            "original_sku": original,
            "code": mapped,
            "source_identity": identity,
            "content_hash": content_fingerprint([mapped, title, identity]),
            "source_modified_at": utc_field(row.get("modifyTime")),
            "status": "active",
            "match_conflict": False,
            "match_conflict_details": None,
        }
    with worker.engine.begin() as conn:
        worker.lock_lease(conn, claim)
        existing = {
            r.source_key: r
            for r in conn.execute(
                select(table)
                .where(table.c.source_account_id == worker.account_id)
                .with_for_update()
            )
        }
        # Retire absent aliases only after every page and every row were readable.
        # The original catalog row and its confirmed historic links remain intact.
        if not issues:
            removed = [
                row.id
                for key, row in existing.items()
                if key not in records and row.original_sku and row.status != "inactive"
            ]
            if removed:
                conn.execute(
                    table.update()
                    .where(table.c.id.in_(removed))
                    .values(status="inactive")
                )
                result.applied_count += len(removed)
                result.outcomes["merchant_mapping_inactive"] += len(removed)
        for key, values in records.items():
            old = existing.get(key)
            if (
                old
                and old.content_hash == values["content_hash"]
                and old.status == "active"
                and not old.match_conflict
            ):
                continue
            if old and old.code != values["code"]:
                # Keep the last verified link, never transfer it to a new code silently.
                issues.append((key, "merchant_mapping_conflict"))
                conn.execute(
                    table.update()
                    .where(table.c.id == old.id)
                    .values(
                        match_conflict=True,
                        match_conflict_details={"incoming": values["code"]},
                        status="conflict",
                    )
                )
                continue
            if old:
                conn.execute(
                    table.update().where(table.c.id == old.id).values(**values)
                )
                if old.match_conflict or old.status == "conflict":
                    worker.resolve_mapping_issues(conn, key)
            else:
                conn.execute(table.insert().values(**values))
            result.applied_count += 1
        for key, reason in issues:
            worker.issue(conn, claim, key, "unknown", reason)
            result.outcomes[reason] += 1


def recheck_older_orders(worker, claim, result, heartbeat):
    """Rotate three older payment dates per daily run, limited to observed orders."""
    checkpoint, shop, sale, alias, link = (
        worker.tables[k] for k in ("sync_checkpoint", "merchant_order", "sales_order", "merchant_order_source", "merchant_shop")
    )
    pending = (
        select(sale.c.paid_at, alias.c.external_order_no)
        .select_from(shop)
        .join(sale, sale.c.id == shop.c.order_id)
        .join(alias, (alias.c.store_id == shop.c.store_id) & (alias.c.order_no == shop.c.order_no))
        .join(link, (link.c.store_id == shop.c.store_id) & (link.c.account_id == alias.c.account_id))
        .where(
            alias.c.account_id == worker.account_id,
            link.c.active.is_(True),
            sale.c.paid_at.is_not(None),
            sale.c.paid_at < claim.start,
            or_(
                shop.c.order_status.in_(("10", "30", "40")),
                shop.c.refund_status == "2",
                shop.c.refund_incomplete == 1,
            ),
        )
    )
    with worker.engine.connect() as conn:
        cursor = conn.scalar(
            select(checkpoint.c.cursor_value).where(
                checkpoint.c.id == claim.checkpoint_id
            )
        )
        days = (
            pending.with_only_columns(func.date(sale.c.paid_at).label("paid_day"))
            .distinct()
            .subquery()
        )
        day = days.c.paid_day
        dates = conn.scalars(
            select(day)
            .order_by(
                day <= (date.fromisoformat(cursor) if cursor else date(1000, 1, 1)), day
            )
            .limit(3)
        ).all()
    missing = 0
    for day in dates:
        start = datetime.combine(day, time())
        end = min(start + timedelta(days=1), claim.start)
        with worker.engine.connect() as conn:
            targets = set(
                conn.execute(
                    pending.with_only_columns(shop.c.store_id, alias.c.external_order_no).where(
                        sale.c.paid_at >= start, sale.c.paid_at < end
                    )
                )
            )
        if targets:
            window = replace(
                claim,
                start=start,
                end=end - timedelta(seconds=1),
            )
            missing += read_orders(worker, window, result, heartbeat, targets)
        result.review_cursor = day.isoformat()
    if missing:
        raise JingzhiError(MISSING_ORDER)


def unresolved_key(record):
    """Keep unbound observations separate until a confirmed shop identity is available."""
    header = record.get("orderDto")
    header = header if isinstance(header, dict) else {}
    rows = record.get("goodDtoList")
    rows = (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )
    scope = [
        sorted({v for row in [header, *rows] if (v := identifier(row.get(field)))})
        for field in ("shopSource", "shopUid", "merchantUid")
    ]
    marker = identifier(header.get("id"), 160) or identifier(header.get("orderNo"), 160)
    return "pending:" + content_fingerprint([scope, marker] if marker else record)


def read_orders(worker, claim, result, heartbeat, targets=None):
    start = claim.start
    missing = set(targets or ())
    numbers = {number for _, number in targets} if targets is not None else None
    while start <= claim.end:
        end = min(start + timedelta(days=1, seconds=-1), claim.end)
        for record in worker.client.orders(start, end, heartbeat):
            heartbeat()
            header = record.get("orderDto")
            header = header if isinstance(header, dict) else {}
            number = identifier(header.get("orderNo"), 160)
            if numbers is not None and number and number not in numbers:
                continue
            version = content_fingerprint(record)
            raw_key = unresolved_key(record)
            key = raw_key
            verified_store = None

            def apply(conn, record=record, version=version, raw_key=raw_key, number=number, header=header):
                nonlocal key, verified_store
                worker.lock_lease(conn, claim)
                identity = identify(
                    conn,
                    worker.tables,
                    worker.account_id,
                    record,
                    remember=targets is None,
                )
                store_id, order_no, _ = identity
                verified_store = store_id
                target_no = number
                if targets is not None:
                    if not target_no:
                        alias = source_observation(conn, worker.tables, worker.account_id, store_id, header)
                        target_no = alias.external_order_no if alias else order_no
                    if (store_id, target_no) not in targets:
                        return None, None
                    resolve_store(conn, worker.tables, worker.account_id, header, record["goodDtoList"])
                key = f"s:{store_id}:{order_no}"
                missing.discard((store_id, target_no))
                actor = active_actor(conn, worker.tables, worker.login_name)
                outcome, reason = observe(
                    conn,
                    worker.tables,
                    worker.account_id,
                    record,
                    actor,
                    f"jingzhi:{claim.run_id}",
                    identity=identity,
                )
                if reason:
                    worker.resolve_mapping_issues(conn, raw_key)
                    worker.issue(conn, claim, key, version, reason)
                    if reason in REVIEW_REASONS:
                        log_review(conn, worker.tables, worker.account_id, store_id, raw_key, reason, record)
                else:
                    worker.resolve_mapping_issues(conn, key, raw_key)
                if reason not in REVIEW_REASONS:
                    close_shop_review(
                        conn, worker.tables, worker.account_id, store_id, raw_key, order_no,
                        actor, f"jingzhi:{claim.run_id}",
                    )
                return outcome, reason

            try:
                outcome, reason = write_transaction(worker.engine, apply)
            except (JingzhiError, BusinessError) as exc:
                reason = exc.code if isinstance(exc, BusinessError) else str(exc)
                if reason in {"lease_lost", "source_account_unavailable"}:
                    raise
                if targets is not None and key == raw_key:
                    continue
                with worker.engine.begin() as conn:
                    worker.lock_lease(conn, claim)
                    worker.issue(conn, claim, key, version, reason)
                    if reason in REVIEW_REASONS:
                        log_review(conn, worker.tables, worker.account_id,
                                   getattr(exc, "store_id", verified_store), raw_key, reason, record)
                outcome = "pending"
            if outcome is None:
                continue
            result.read_count += 1
            result.outcomes[reason or outcome] += 1
            if outcome == "posted":
                result.applied_count += 1
        start = end + timedelta(seconds=1)
    if missing:
        with worker.engine.begin() as conn:
            worker.lock_lease(conn, claim)
            for store_id, number in sorted(missing):
                worker.issue(
                    conn, claim, f"s:{store_id}:{number}", "not-returned", MISSING_ORDER
                )
        result.outcomes[MISSING_ORDER] += len(missing)
    return len(missing)
