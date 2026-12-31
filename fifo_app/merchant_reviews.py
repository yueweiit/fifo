"""Review ambiguous merchant orders within the confirmed shop's permission scope."""

import os
from datetime import UTC
from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select

from fifo_app.access import SYNC_ISSUE_RESOLVE
from fifo_app.contracts import DbId
from fifo_app.jingzhi_client import JingzhiError, content_fingerprint, identifier
from fifo_app.jingzhi_retry import SHOP_RETRY_REASONS, retain_review_retry
from fifo_app.merchant_accounts import can_manage
from fifo_app.merchant_orders import (
    identify,
    normalize_lines,
    observe,
    platform_candidates,
    timestamp,
)
from fifo_app.merchant_shops import resolve_store
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    audit,
    business_calendar,
    has_permission,
    permission_scopes,
    utc_now,
)

HISTORY_CONFLICT = "merchant_order_history_conflict"
SHOP_REVIEW_REASONS = frozenset(
    {
        "shop_unmapped",
        "merchant_identity_missing",
        "merchant_identity_conflict",
        "merchant_shop_reassignment_conflict",
        "merchant_shop_overlap_unverified",
    }
)
REVIEW_REASONS = SHOP_REVIEW_REASONS | frozenset(
    {
        "merchant_order_source_review",
        "merchant_order_identity_conflict",
        "merchant_order_number_missing",
        "source_version_conflict",
        "merchant_posted_changed",
        "merchant_refund_identity_conflict",
    }
)
HEADER_FIELDS = frozenset(
    {
        "id",
        "orderNo",
        "shopUid",
        "shopSource",
        "shopType",
        "shopName",
        "merchantUid",
        "shopOrderNo",
        "payTime",
        "logisticsTime",
        "orderStatus",
        "processStatus",
        "refundStatus",
        "updateAt",
        "modifyTime",
        "payAmount",
        "orderPrice",
    }
)
LINE_FIELDS = frozenset(
    {
        "id",
        "goodsNo",
        "goodNo",
        "skuCode",
        "merchantSKuCode",
        "orderNo",
        "merchantUid",
        "shopUid",
        "shopSource",
        "shopName",
        "labelRefund",
        "status",
        "goodCount",
        "originalGoodNo",
        "originalSkuCode",
        "goodUid",
        "subGoodUid",
        "originalSkuId",
        "refundQty",
        "refundCount",
        "refundNum",
    }
)
PART_FIELDS = frozenset(
    {
        "originalGoodNo",
        "originalSkuCode",
        "count",
        "goodUid",
        "subGoodUid",
        "originalSkuId",
    }
)


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: DbId
    decision: Literal["same_order", "independent", "retry", "record_history"]
    target_order_no: str | None = Field(default=None, min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_target(self):
        if (self.decision == "same_order") != (self.target_order_no is not None):
            raise ValueError("merchant_review_target_invalid")
        return self


def evidence_payload(record):
    def values(row, fields):
        if not isinstance(row, dict):
            return None
        return {
            key: str(value) if type(value) is int else value
            for key, value in row.items()
            if key in fields
            and (
                value is None
                or isinstance(value, (int, bool))
                or isinstance(value, float)
                and isfinite(value)
                or isinstance(value, str)
                and len(value) <= 255
            )
        }

    header = record.get("orderDto")
    fields = HEADER_FIELDS
    refund_time = os.getenv("FIFO_MERCHANT_REFUND_TIME_FIELD")
    if refund_time and isinstance(header, dict):
        value = header.get(refund_time)
        # Store only timestamp-shaped values even when the operator configures a custom field.
        try:
            if timestamp(value):
                fields = fields | {refund_time}
        except (JingzhiError, ValueError, OSError, OverflowError):
            pass
    result = {"orderDto": values(header, fields), "goodDtoList": None}
    rows = record.get("goodDtoList")
    if isinstance(rows, list):
        extra = os.getenv("FIFO_MERCHANT_REFUND_COUNT_FIELD")
        result["goodDtoList"] = []
        for row in rows:
            clean = values(row, LINE_FIELDS)
            if clean is not None:
                if row.get("goodMultiDtos"):
                    clean["goodMultiDtos"] = True
                if extra and extra not in clean and extra in row:
                    value = row[extra]
                    clean[extra] = (
                        value if str(value).isdigit() and len(str(value)) < 22 else None
                    )
            result["goodDtoList"].append(clean)
    parts = record.get("goodMultiDtos")
    if parts is not None:
        result["goodMultiDtos"] = (
            [values(row, PART_FIELDS) for row in parts]
            if isinstance(parts, list)
            else False
        )
    return result


def log_review(conn, tables, account_id, store_id, raw_key, reason, record):
    table = tables["merchant_order_review"]
    account = tables["merchant_account"]
    # Different streams can observe the same source while a review is pending.
    conn.scalar(
        select(account.c.account_id)
        .where(account.c.account_id == account_id)
        .with_for_update()
    )
    key = raw_key.removeprefix("pending:")
    prior = conn.execute(
        select(table)
        .where(table.c.account_id == account_id, table.c.source_key == key)
        .with_for_update()
    ).one_or_none()
    payload = evidence_payload(record)
    if (
        prior
        and prior.resolution is None
        and prior.payload == payload
        and prior.reason_code == reason
        and prior.store_id == store_id
    ):
        return
    now = utc_now()
    data = {
        "account_id": account_id,
        "source_key": key,
        "store_id": store_id,
        "reason_code": reason,
        "payload": payload,
        "updated_at": now,
    }
    if prior:
        conn.execute(
            table.update()
            .where(table.c.id == prior.id)
            .values(
                **data,
                revision=table.c.revision + 1,
                resolution=None,
                resolved_order_no=None,
                resolved_by=None,
                resolved_at=None,
            )
        )
    else:
        conn.execute(table.insert().values(**data, created_at=now))


def finish_review(
    conn,
    tables,
    review_id,
    store_id,
    order_no,
    decision,
    actor,
    request_id,
    *,
    evidence=None,
    actor_type="user",
):
    review = tables["merchant_order_review"]
    now = utc_now()
    conn.execute(
        review.update()
        .where(review.c.id == review_id)
        .values(
            store_id=store_id,
            resolution=decision,
            resolved_order_no=order_no,
            resolved_by=actor,
            resolved_at=now,
            updated_at=now,
            revision=review.c.revision + 1,
        )
    )
    audit(
        conn,
        tables,
        request_id=request_id,
        actor_id=actor,
        actor_type=actor_type,
        action="sales.merchant.review",
        entity_type="merchant_order_review",
        entity_id=review_id,
        recorded_at=now,
        values={
            "store_id": str(store_id),
            "order_no": order_no,
            "decision": decision,
            **(evidence or {}),
        },
    )


def close_shop_review(
    conn, tables, account_id, store_id, raw_key, order_no, actor, request_id
):
    review = tables["merchant_order_review"]
    review_id = conn.scalar(
        select(review.c.id)
        .where(
            review.c.account_id == account_id,
            review.c.source_key == raw_key.removeprefix("pending:"),
            or_(review.c.store_id.is_(None), review.c.store_id == store_id),
            review.c.reason_code.in_(SHOP_REVIEW_REASONS),
            review.c.resolution.is_(None),
        )
        .with_for_update()
    )
    if review_id is not None:
        finish_review(
            conn,
            tables,
            review_id,
            store_id,
            order_no,
            "source_verified",
            actor,
            request_id,
            actor_type="task",
        )


def review_scope(conn, tables, actor):
    review, store = tables["merchant_order_review"], tables["store"]
    ids = select(store.c.id).where(
        store.c.entity_id == business_calendar(conn, tables)[0]
    )
    if can_manage(conn, tables, actor):
        return or_(review.c.store_id.is_(None), review.c.store_id.in_(ids))
    scopes = permission_scopes(conn, tables, actor)
    if SYNC_ISSUE_RESOLVE not in scopes.codes():
        raise BusinessError("workspace_permission_denied", 403)
    if SYNC_ISSUE_RESOLVE not in scopes.all_stores:
        ids = ids.where(
            store.c.id.in_(
                shop
                for shop, grants in scopes.selected.items()
                if SYNC_ISSUE_RESOLVE in grants
            )
        )
    return review.c.store_id.in_(ids)


def review_candidates(conn, tables, review, *, store_id=None):
    header = review.payload.get("orderDto") or {}
    store_id = store_id or review.store_id
    if store_id is None or not header:
        return []
    order, sale = tables["merchant_order"], tables["sales_order"]
    raw_no = identifier(header.get("orderNo"), 160)
    raw_id = identifier(header.get("id"), 160)
    platform_no = identifier(header.get("shopOrderNo"), 160)
    paid = timestamp(header.get("payTime"))
    candidates = {
        row.order_no
        for row in platform_candidates(
            conn,
            tables,
            store_id,
            platform_no,
            account_id=review.account_id,
            paid_at=as_database_time(paid) if paid else None,
        )
    }
    candidates.update(
        conn.scalars(
            select(order.c.order_no).where(
                order.c.store_id == store_id,
                or_(
                    order.c.order_no.in_({raw_no, raw_id} - {None}),
                    order.c.source_order_id.in_({raw_id} - {None}),
                ),
            )
        )
    )
    merchant, source = tables["merchant_account"], tables["source_account"]
    legacy_filter = [sale.c.external_order_no.in_({raw_no, raw_id} - {None})]
    if platform_no:
        legacy_filter.append(sale.c.platform_order_no == platform_no)
    legacy = conn.execute(
        select(sale.c.id, sale.c.external_order_no, sale.c.stock_state, sale.c.paid_at)
        .join(source, source.c.id == sale.c.source_account_id)
        .outerjoin(merchant, merchant.c.account_id == source.c.id)
        .outerjoin(order, order.c.order_id == sale.c.id)
        .where(
            sale.c.store_id == store_id,
            source.c.source_code == "jingzhi",
            merchant.c.account_id.is_(None),
            order.c.order_id.is_(None),
            or_(*legacy_filter),
        )
    ).all()
    rows = conn.execute(
        select(order.c.order_no, order.c.order_id, sale.c.stock_state, sale.c.paid_at)
        .outerjoin(sale, sale.c.id == order.c.order_id)
        .where(
            order.c.store_id == store_id,
            order.c.order_no.in_(candidates),
        )
    ).all()
    return [
        {
            "order_no": row.order_no,
            "order_id": str(row.order_id) if row.order_id else None,
            "stock_state": row.stock_state,
            "paid_at": row.paid_at.replace(tzinfo=UTC) if row.paid_at else None,
            "legacy": False,
        }
        for row in rows
    ] + [
        {
            "order_no": row.external_order_no,
            "order_id": str(row.id),
            "stock_state": row.stock_state,
            "paid_at": row.paid_at.replace(tzinfo=UTC) if row.paid_at else None,
            "legacy": True,
        }
        for row in legacy
    ]


def review_result(row):
    return {
        "id": str(row.id),
        "revision": str(row.revision),
        "resolution": row.resolution,
        "order_no": row.resolved_order_no,
    }


def resolve_review(conn, tables, payload, actor, request_id):
    review_id, command = payload
    review = tables["merchant_order_review"]
    business_calendar(conn, tables, for_update=True)
    key = (review.c.id == review_id) & review_scope(conn, tables, actor)
    before = conn.execute(select(review).where(key)).one_or_none()
    if before is None:
        raise BusinessError("merchant_review_not_found", 404)
    if before.resolution:
        return prior_resolution(before, command)
    if before.reason_code in SHOP_REVIEW_REASONS and command.decision != "retry":
        raise BusinessError("merchant_review_decision_invalid", 422)
    historical = before.reason_code == HISTORY_CONFLICT
    if historical != (command.decision == "record_history"):
        raise BusinessError("merchant_review_decision_invalid", 422)
    header, rows = before.payload.get("orderDto"), before.payload.get("goodDtoList")
    if not isinstance(header, dict) or (
        not historical
        and (
            not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
        )
    ):
        raise BusinessError("merchant_payload_invalid", 422)
    try:
        # Observations lock their configured shop before locking the review row.
        store_id = (
            before.store_id
            if historical
            else resolve_store(conn, tables, before.account_id, header, rows)
        )
        if (
            store_id is None
            or before.store_id not in (None, store_id)
            or (
                not can_manage(conn, tables, actor)
                and not has_permission(
                    conn, tables, actor, SYNC_ISSUE_RESOLVE, store_id
                )
            )
        ):
            raise BusinessError("workspace_permission_denied", 403)
        row = conn.execute(select(review).where(key).with_for_update()).one_or_none()
        if row is None:
            raise BusinessError("merchant_review_not_found", 404)
        if row.resolution:
            return prior_resolution(row, command)
        if row.revision != command.revision or row.revision != before.revision:
            raise BusinessError("merchant_review_revision_conflict")
        if row.reason_code in SHOP_RETRY_REASONS:
            return request_shop_retry(conn, tables, row, actor, request_id, command.reason)
        if historical:
            order_no, outcome, issue = (
                identifier(header.get("orderNo"), 160),
                "history_reviewed",
                None,
            )
        else:
            identity = review_identity(conn, tables, store_id, row, command)
            order_no = identity[1]
            outcome, issue = observe(
                conn,
                tables,
                row.account_id,
                row.payload,
                actor,
                request_id,
                identity=identity,
                resolution=command.decision if command.decision != "retry" else None,
            )
            if issue in REVIEW_REASONS:
                raise BusinessError(issue)
    except JingzhiError as exc:
        raise BusinessError(str(exc)) from None
    if not historical:
        sync_issue, run, checkpoint = (
            tables[k] for k in ("sync_issue", "sync_run", "sync_checkpoint")
        )
        runs = (
            select(run.c.id)
            .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
            .where(checkpoint.c.source_account_id == row.account_id)
        )
        no = identifier(header.get("orderNo"), 160)
        raw_key = f"pending:{row.source_key}"
        retain_review_retry(
            conn, tables, row.account_id, f"s:{store_id}:{order_no}", raw_key,
            issue, content_fingerprint(row.payload),
        )
        conn.execute(
            sync_issue.update()
            .where(
                sync_issue.c.run_id.in_(runs),
                sync_issue.c.reason_code.in_(REVIEW_REASONS),
                sync_issue.c.object_key.in_(
                    (raw_key, f"s:{store_id}:{no}")
                ),
                sync_issue.c.state == "pending",
            )
            .values(state="resolved")
        )
    finish_review(
        conn,
        tables,
        review_id,
        store_id,
        order_no,
        command.decision,
        actor,
        request_id,
        evidence={"reason": command.reason, "outcome": outcome, "attention": issue},
    )
    return review_result(
        conn.execute(select(review).where(review.c.id == review_id)).one()
    )


def request_shop_retry(conn, tables, row, actor, request_id, reason):
    issue, run, checkpoint = (tables[name] for name in ("sync_issue", "sync_run", "sync_checkpoint"))
    ids = (
        select(issue.c.id).join(run, run.c.id == issue.c.run_id)
        .join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        .where(
            checkpoint.c.source_account_id == row.account_id, issue.c.state == "pending",
            issue.c.object_key == f"pending:{row.source_key}", issue.c.reason_code == row.reason_code,
        )
    )
    pending = conn.scalars(ids.with_for_update()).all()
    if not pending:
        raise BusinessError("merchant_review_retry_missing")
    conn.execute(issue.update().where(issue.c.id.in_(pending)).values(next_retry_at=None))
    audit(
        conn, tables, request_id=request_id, actor_id=actor, action="sales.merchant.request_retry",
        entity_type="merchant_order_review", entity_id=row.id, recorded_at=utc_now(),
        values={"reason": reason},
    )
    return {**review_result(row), "queued": True}


def prior_resolution(row, command):
    if row.resolution != command.decision or (
        command.target_order_no is not None
        and row.resolved_order_no != command.target_order_no
    ):
        raise BusinessError("merchant_review_revision_conflict")
    return review_result(row)


def review_identity(conn, tables, store_id, row, command):
    if command.decision == "retry":
        return identify(conn, tables, row.account_id, row.payload, store_id=store_id)
    header = row.payload["orderDto"]
    raw_no = identifier(header.get("orderNo"), 160)
    raw_id = identifier(header.get("id"), 160)
    if not raw_no:
        raise BusinessError("merchant_order_number_missing")
    canonical = tables["merchant_order"]
    if command.decision == "same_order":
        candidates = [
            x
            for x in review_candidates(conn, tables, row, store_id=store_id)
            if x["order_no"] == command.target_order_no
        ]
        if len(candidates) != 1:
            raise BusinessError("merchant_review_target_invalid", 422)
        candidate = candidates[0]
        if candidate["legacy"]:
            conn.execute(
                canonical.insert().values(
                    store_id=store_id,
                    order_no=candidate["order_no"],
                    account_id=row.account_id,
                    order_id=int(candidate["order_id"]),
                    platform_order_no=identifier(header.get("shopOrderNo"), 160),
                )
            )
        return store_id, candidate["order_no"], raw_id
    _, _, issue = normalize_lines(
        row.payload["goodDtoList"], row.payload.get("goodMultiDtos")
    )
    if issue or row.reason_code not in {
        "merchant_order_source_review",
        "merchant_order_identity_conflict",
    }:
        raise BusinessError("merchant_review_independent_unverified", 422)
    if conn.scalar(
        select(canonical.c.order_no).where(
            canonical.c.store_id == store_id, canonical.c.order_no == raw_no
        )
    ):
        raw_no = "source-" + content_fingerprint([row.account_id, store_id, raw_no])
    return store_id, raw_no, raw_id
