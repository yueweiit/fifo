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
    source_observation,
)
from fifo_app.merchant_reviews import REVIEW_REASONS, SHOP_REVIEW_REASONS, close_shop_review, log_review
from fifo_app.merchant_shops import discover_store, resolve_store
from fifo_app.operations import BusinessError, active_actor, business_calendar, write_transaction
from fifo_app.report_periods import REPORT_PERIODS_TO_PUBLISH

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


def unresolved_keys(record):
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
    markers = tuple(dict.fromkeys(
        marker for field in ("id", "orderNo") if (marker := identifier(header.get(field), 160))
    ))
    if not markers:
        return ("pending:" + content_fingerprint(record),)
    scopes = [scope]
    if len(scope[0]) == len(scope[1]) == len(scope[2]) == 1:
        scopes.append([[], *scope[1:]])
    # Preserve the original key while also finding earlier observations
    # made before Jingzhi supplied the source ID or the platform.
    return tuple(
        "pending:" + content_fingerprint([coordinates, marker])
        for coordinates in scopes for marker in markers
    )


def verified_prior_keys(conn, tables, account_id, header, candidates):
    if not candidates:
        return ()
    review = tables["merchant_order_review"]
    fields = ("id", "orderNo")
    current = {field: identifier(header.get(field), 160) for field in fields}
    verified = []
    for key, payload in conn.execute(
        select(review.c.source_key, review.c.payload).where(
            review.c.account_id == account_id,
            review.c.source_key.in_([key.removeprefix("pending:") for key in candidates]),
        )
    ):
        previous = payload.get("orderDto") or {}
        prior = {field: identifier(previous.get(field), 160) for field in fields}
        common = [field for field in fields if prior[field] and current[field]]
        if common and all(prior[field] == current[field] for field in common):
            verified.append("pending:" + key)
    return tuple(verified)


def unresolved_key(record):
    return unresolved_keys(record)[0]


def read_orders(worker, claim, result, heartbeat, targets=None, shop_targets=None):
    start = claim.start
    missing = set(targets or ())
    missing_shops = set(shop_targets or ())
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
            raw_key, *prior_candidates = unresolved_keys(record)
            if shop_targets is not None and not shop_targets.intersection((raw_key, *prior_candidates)):
                continue
            key = raw_key
            verified_store = None
            prior_keys = ()
            request_id = f"jingzhi:{claim.run_id}"

            def apply(conn):
                nonlocal key, verified_store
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
                    request_id,
                    identity=identity,
                )
                if reason:
                    worker.resolve_mapping_issues(conn, raw_key, *prior_keys)
                    worker.issue(conn, claim, key, version, reason)
                else:
                    worker.resolve_mapping_issues(conn, key, raw_key, *prior_keys)
                if reason not in SHOP_REVIEW_REASONS:
                    for review_key in (raw_key, *prior_keys):
                        close_shop_review(
                            conn, worker.tables, worker.account_id, store_id, review_key, order_no,
                            actor, request_id,
                        )
                if reason in REVIEW_REASONS:
                    log_review(conn, worker.tables, worker.account_id, store_id, raw_key, reason, record)
                return outcome, reason

            def record_problem(conn, exc):
                reason = exc.code if isinstance(exc, BusinessError) else str(exc)
                store_id = getattr(exc, "store_id", verified_store)
                if store_id and reason not in SHOP_REVIEW_REASONS:
                    actor = active_actor(conn, worker.tables, worker.login_name)
                    order_no = key.split(":", 2)[2] if key != raw_key else number
                    if key != raw_key:
                        worker.resolve_mapping_issues(conn, raw_key, *prior_keys)
                    for review_key in (raw_key, *prior_keys):
                        close_shop_review(
                            conn, worker.tables, worker.account_id, store_id, review_key, order_no,
                            actor, request_id,
                        )
                worker.issue(conn, claim, key, version, reason)
                if reason in REVIEW_REASONS:
                    log_review(conn, worker.tables, worker.account_id, store_id, raw_key, reason, record)
                return "pending", reason

            def synchronize(conn):
                nonlocal key, verified_store, prior_keys
                key, verified_store = raw_key, None
                entity, _, _ = business_calendar(conn, worker.tables, for_update=True)
                worker.lock_lease(conn, claim)
                prior_keys = verified_prior_keys(conn, worker.tables, worker.account_id, header, prior_candidates)
                if shop_targets is not None and not shop_targets.intersection((raw_key, *prior_keys)):
                    return None, None
                try:
                    return apply(conn)
                except JingzhiError as exc:
                    if str(exc) != "shop_unmapped" or targets is not None:
                        raise
                actor = active_actor(conn, worker.tables, worker.login_name)
                verified_store = discover_store(
                    conn, worker.tables, entity, worker.account_id, header, record["goodDtoList"],
                    actor, request_id,
                )
                # Make shop discovery and the first observation visible together.
                # A rejected order still leaves the verified shop and its review.
                try:
                    with conn.begin_nested():
                        return apply(conn)
                except (JingzhiError, BusinessError) as exc:
                    if str(exc) in {"lease_lost", "source_account_unavailable"}:
                        raise
                    conn.info[REPORT_PERIODS_TO_PUBLISH].clear()
                    return record_problem(conn, exc)

            try:
                outcome, reason = write_transaction(worker.engine, synchronize)
            except (JingzhiError, BusinessError) as exc:
                if str(exc) in {"lease_lost", "source_account_unavailable"}:
                    raise
                if targets is not None and key == raw_key:
                    continue
                with worker.engine.begin() as conn:
                    worker.lock_lease(conn, claim)
                    outcome, reason = record_problem(conn, exc)
            missing_shops.difference_update((raw_key, *prior_keys))
            if outcome is None:
                continue
            result.read_count += 1
            result.outcomes[reason or outcome] += 1
            if outcome == "posted":
                result.applied_count += 1
        start = end + timedelta(seconds=1)
    if missing or missing_shops:
        with worker.engine.begin() as conn:
            worker.lock_lease(conn, claim)
            for store_id, number in sorted(missing):
                worker.issue(
                    conn, claim, f"s:{store_id}:{number}", "not-returned", MISSING_ORDER
                )
        result.outcomes[MISSING_ORDER] += len(missing) + len(missing_shops)
    return len(missing) + len(missing_shops)
