import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection

from fifo_app.catalog_usage import CatalogCreationBasis, ensure_catalog_products
from fifo_app.contracts import (
    MONEY_STEP,
    OrderLineInput,
    OrderSnapshot,
    OrderSyncResult,
)
from fifo_app.cost_replay import report_month
from fifo_app.count_reconciliation import PENDING, Trigger
from fifo_app.database import Tables
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    audit,
    business_calendar,
    lock_products,
    utc_now,
)
from fifo_app.payment_time import (
    INVENTORY_REVIEW,
    REVIEW_CONFLICTS,
    REVIEW_REASON,
    effective_payment_revision,
    finish_payment_change,
    payment_audit,
    supersede_payment_changes,
)
from fifo_app.payment_time import PENDING as PAYMENT_PENDING
from fifo_app.refund_withdrawals import WITHDRAWAL_SUPERSEDED
from fifo_app.refunds import WITHDRAWAL_PENDING, pending_withdrawal, refund_order_query
from fifo_app.report_periods import queue_store_months
from fifo_app.sale_amount_review import REVIEW_REASON as AMOUNT_REVIEW_REASON
from fifo_app.sale_amount_review import observe_amount_conflict
from fifo_app.sale_amounts import change_sale_amount
from fifo_app.sale_details import (
    observe_detail_change,
    order_lines,
    physical_packs,
    supersede_detail_changes,
)
from fifo_app.sale_inventory import (
    COUNT_BLOCKED,
    commit_sale_inventory,
    current_sku_rules,
    write_sales_lines,
)
from fifo_app.store_currency import currency_on_query


@dataclass(frozen=True)
class SourceEvidence:
    source_version: str
    platform_order_no: str | None
    refund_code: str | None
    refund_label: str | None
    attention: str | None = None
    fulfillment_state: str = "unknown"
    merchant: bool = False
    logistics_at: datetime | None = None
    source_lines: tuple[OrderLineInput, ...] | None = None


def snapshot_hash(
    snapshot: OrderSnapshot,
    paid_at: datetime | None,
    evidence: SourceEvidence | None,
    *,
    fulfillment_state: str | None = None,
) -> str:
    amount = snapshot.order_price
    if amount is not None:
        amount = (amount or Decimal(0)).quantize(MONEY_STEP)
    # Merchant aliases are local decisions, not revisions of the upstream order.
    source_lines = (
        evidence.source_lines
        if evidence and evidence.merchant and evidence.source_lines is not None
        else snapshot.lines
    )
    normalized = {
        "store_id": snapshot.store_id,
        "paid_at": paid_at.isoformat(timespec="microseconds")
        if paid_at is not None
        else None,
        "refund_state": snapshot.refund_state,
        "order_price": str(amount) if amount is not None else None,
        "lines": [
            line.model_dump()
            for line in sorted(source_lines, key=lambda item: item.source_line_key)
        ],
    }
    if evidence is not None:
        normalized.update(
            platform_order_no=evidence.platform_order_no,
            refund_code=evidence.refund_code,
            attention=evidence.attention,
        )
        fulfillment = fulfillment_state or evidence.fulfillment_state
        if evidence.merchant:
            normalized["logistics_at"] = (
                evidence.logistics_at.isoformat() if evidence.logistics_at else None
            )
        if fulfillment != "unknown":
            normalized["fulfillment_state"] = fulfillment
    return hashlib.sha256(
        json.dumps(
            normalized, separators=(",", ":"), ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
    ).hexdigest()


def shipment_reference(fulfillment):
    return "jingzhi:orderStatusDesc" if fulfillment != "unknown" else None


def order_result(order, outcome: str) -> OrderSyncResult:
    return OrderSyncResult(
        order_id=str(order["id"]),
        outcome=outcome,
        stock_state=order["stock_state"],
        refund_review_state=order["refund_review_state"],
        reason_code=order["reason_code"],
    )


def trusted_refund_flag(
    snapshot, evidence, current, *, existing, known_prior, current_source, prior_match
):
    flag = snapshot.refund_state
    if flag == "unknown" or current["store_id"] != snapshot.store_id:
        return None
    if evidence is None:
        # A normalized replay cannot displace a versioned Jingzhi observation.
        if known_prior or prior_match is not None:
            return None
    elif (
        not current_source
        or evidence.attention is not None
        or evidence.platform_order_no is None
        or (existing and evidence.platform_order_no != current["platform_order_no"])
    ):
        return None
    return flag


def recorded_amount_observation(connection, revision, order_id, source_version, digest):
    # Earlier builds could record the conflict without creating a finance task.
    previous = connection.execute(
        select(revision.c.content_hash, revision.c.reason_code)
        .where(
            revision.c.order_id == order_id, revision.c.source_version == source_version
        )
        .order_by(revision.c.revision_no.desc())
    ).all()
    return bool(
        previous
        and previous[0].reason_code
        in ("refund_observation_changed", "refund_state_change_requires_review")
        and all(row.content_hash == digest for row in previous)
    )


def observe_payment_change(
    connection,
    tables,
    current,
    frozen,
    snapshot,
    paid_at,
    version,
    source_version,
    digest,
    calendar,
    actor,
    request_id,
    now,
    *,
    from_sync,
    fulfillment,
):
    revision, order = tables["sales_order_revision"], tables["sales_order"]
    order_id = current["id"]
    timezone = calendar[2]
    same_month = report_month(current["paid_at"], timezone) == report_month(
        paid_at, timezone
    )
    supersede_payment_changes(connection, tables, order_id)
    note = None if same_month else REVIEW_REASON
    proposal = {
        key: frozen[key]
        for key in (
            "order_id",
            "store_id",
            "refund_state",
            "fee_state",
            "fulfillment_state",
            "source_order_amount",
            "goods_amount",
            "currency_revision_id",
            "currency",
            "unallocated_revenue",
            "revenue_state",
        )
    } | {
        "revision_no": version,
        "base_revision_no": effective_payment_revision(connection, tables, current),
        "source_version": source_version,
        "content_hash": digest,
        "paid_at": paid_at,
        "observed_at": now,
        "time_change_mode": "same_month" if same_month else "cross_month",
        "state": PAYMENT_PENDING,
        "reason_code": note,
    }
    proposal["fulfillment_state"] = fulfillment
    proposal["evidence_ref"] = shipment_reference(fulfillment)
    connection.execute(revision.insert().values(**proposal))
    write_sales_lines(connection, tables, order_id, version, snapshot.lines, {})
    connection.execute(
        order.update()
        .where(order.c.id == order_id)
        .values(source_version=source_version)
    )
    if same_month:
        try:
            with connection.begin_nested():
                finish_payment_change(
                    connection,
                    tables,
                    current,
                    proposal,
                    calendar,
                    actor,
                    request_id,
                    now,
                    automatic=True,
                    from_sync=from_sync,
                )
        except BusinessError as error:
            if error.code not in REVIEW_CONFLICTS:
                raise
            connection.execute(
                revision.update()
                .where(
                    revision.c.order_id == order_id, revision.c.revision_no == version
                )
                .values(reason_code=error.code)
            )
            note = INVENTORY_REVIEW
        else:
            return order_result({**current, "reason_code": None}, "posted")
    payment_audit(
        connection,
        tables,
        order_id,
        proposal,
        current["paid_at"],
        actor,
        request_id,
        now,
        "observe",
        reason=note,
        from_sync=from_sync,
    )
    return order_result({**current, "reason_code": note}, "review")


def synchronize_order(
    connection: Connection,
    tables: Tables,
    snapshot: OrderSnapshot,
    actor_id: int,
    request_id: str,
    *,
    evidence: SourceEvidence | None = None,
    catalog_items: dict[str, tuple[int, CatalogCreationBasis | None]] | None = None,
    existing_order_id: int | None = None,
    observation_account_id: int | None = None,
) -> OrderSyncResult:
    calendar = business_calendar(connection, tables)
    entity_id, start_at, timezone = calendar
    store = tables["store"]
    account = tables["source_account"]
    merchant = bool(evidence and evidence.merchant)
    observing_account = observation_account_id if merchant and observation_account_id else snapshot.source_account_id
    shop = tables["merchant_shop"]
    managed = tables["merchant_account"]
    if (
        connection.scalar(
            select(store.c.id)
            .where(
                store.c.id == snapshot.store_id,
                store.c.entity_id == entity_id,
                store.c.active == 1,
            )
            .with_for_update(read=True)
        )
        is None
    ):
        raise BusinessError("store_unavailable")
    if merchant:
        if not connection.scalar(
            select(shop.c.store_id).where(
                shop.c.account_id == observing_account,
                shop.c.store_id == snapshot.store_id,
                shop.c.active.is_(True),
            )
        ):
            raise BusinessError("shop_unmapped")
    elif connection.scalar(
        select(shop.c.store_id)
        .where(shop.c.store_id == snapshot.store_id)
        .limit(1)
        .with_for_update(read=True)
    ) or connection.scalar(
        select(managed.c.account_id).where(
            managed.c.account_id == snapshot.source_account_id
        )
    ):
        raise BusinessError("merchant_sync_required", 403)
    if (
        connection.scalar(
            select(account.c.id).where(
                account.c.id == observing_account,
                account.c.source_code == "jingzhi",
                account.c.active == 1,
            )
        )
        is None
    ):
        raise BusinessError("source_account_unavailable")

    paid_at = (
        as_database_time(snapshot.paid_at) if snapshot.paid_at is not None else None
    )
    digest = snapshot_hash(snapshot, paid_at, evidence)
    source_version = (
        evidence.source_version
        if evidence and evidence.source_version.startswith("jz@")
        else digest
    )
    now = utc_now()
    fulfillment = evidence.fulfillment_state if evidence else "unknown"
    event_at = evidence.logistics_at if merchant else paid_at
    before_start = event_at is not None and event_at < start_at
    scope = "refund_reference" if before_start else "sale"
    order = tables["sales_order"]
    revision = tables["sales_order_revision"]

    first_merchant_observation = False
    if existing_order_id is None:
        # The unique source key serializes retries on new orders.
        connection.execute(
            insert(order)
            .values(
                source_account_id=snapshot.source_account_id,
                external_order_no=snapshot.external_order_no,
                store_id=snapshot.store_id,
                source_version=source_version,
                order_scope=scope,
                refund_state=snapshot.refund_state,
                stock_state="pending",
            )
            .on_duplicate_key_update(id=order.c.id)
        )
        identity = (
            order.c.source_account_id == snapshot.source_account_id,
            order.c.external_order_no == snapshot.external_order_no,
        )
    else:
        link = tables["merchant_order"]
        linked = (
            connection.execute(
                select(link.c.line_hash).where(
                    link.c.order_id == existing_order_id,
                    link.c.store_id == snapshot.store_id,
                    link.c.account_id == snapshot.source_account_id,
                )
            ).one_or_none()
            if merchant
            else None
        )
        if linked is None:
            raise BusinessError("merchant_order_identity_conflict")
        first_merchant_observation = linked.line_hash is None
        identity = (order.c.id == existing_order_id,)
    current = (
        connection.execute(
            select(order).where(*identity).with_for_update()
        )
        .mappings()
        .one()
    )
    order_id = current["id"]
    if merchant and current["store_id"] != snapshot.store_id:
        raise BusinessError("merchant_identity_conflict")
    if existing_order_id is not None and current["external_order_no"] != snapshot.external_order_no:
        raise BusinessError("merchant_order_identity_conflict")
    latest_no = connection.scalar(
        select(func.max(revision.c.revision_no)).where(revision.c.order_id == order_id)
    )
    prior_version = (
        current["source_version"]
        if latest_no is not None and not first_merchant_observation
        else ""
    )
    known_prior = prior_version.startswith("jz@")
    known_incoming = source_version.startswith("jz@")
    if known_prior and known_incoming and source_version < prior_version:
        raise BusinessError("stale_source_snapshot")
    prior_match = connection.scalar(
        select(revision.c.revision_no)
        .where(
            revision.c.order_id == order_id,
            revision.c.content_hash == digest,
        )
        .order_by(revision.c.revision_no.desc())
        .limit(1)
    )
    posted = current["stock_revision_no"] is not None
    newer_source = known_incoming and source_version > (
        prior_version if known_prior else ""
    )
    current_refund_source = newer_source
    if (
        evidence is not None
        and known_incoming
        and source_version == prior_version
        and current["source_refund_state"] is None
        and current["refund_review_state"] == "confirmed"
        and snapshot.refund_state == "none"
        and evidence.attention is None
    ):
        # Before the review migration an exact historical match could advance only the cursor.
        seen = connection.execute(
            select(revision.c.content_hash, revision.c.reason_code)
            .where(
                revision.c.order_id == order_id,
                revision.c.source_version == source_version,
            )
            .order_by(revision.c.revision_no.desc())
            .limit(1)
        ).one_or_none()
        current_refund_source = seen is None or seen == (
            digest,
            "refund_state_change_requires_review",
        )
    flag = trusted_refund_flag(
        snapshot,
        evidence,
        current,
        existing=latest_no is not None,
        known_prior=known_prior,
        current_source=current_refund_source,
        prior_match=prior_match,
    )
    previous_flag = current["source_refund_state"] or current["refund_state"]
    withdrawal = (
        flag == "none"
        and previous_flag == "refunded"
        and current["refund_review_state"] == "confirmed"
        and connection.execute(refund_order_query(tables).where(order.c.id == order_id))
        .one()
        .store_id
        == snapshot.store_id
    )
    restored_review = (
        connection.scalar(
            pending_withdrawal(tables, order_id)
            .where(revision.c.store_id == snapshot.store_id)
            .limit(1)
        )
        if flag == "refunded" and previous_flag == "none"
        else None
    )
    withdrawn_observation = (
        flag == "none"
        and previous_flag == "none"
        and current["refund_state"] == "refunded"
    )
    refund_observation = (
        withdrawal or restored_review is not None or withdrawn_observation
    )
    if flag is not None and flag != current["source_refund_state"]:
        connection.execute(
            order.update()
            .where(order.c.id == order_id)
            .values(source_refund_state=flag)
        )
    if (
        posted
        and snapshot.order_price is not None
        and snapshot.store_id == current["store_id"]
        and current["refund_review_state"] in ("confirmed", "reversed")
    ):
        if evidence is None:
            amount_observation_current = not known_prior and prior_match is None
        else:
            amount_observation_current = (
                evidence.attention is None
                and evidence.platform_order_no is not None
                and evidence.platform_order_no == current["platform_order_no"]
                and (
                    newer_source
                    or (
                        known_incoming
                        and source_version == prior_version
                        and prior_match == latest_no
                        and recorded_amount_observation(
                            connection,
                            revision,
                            order_id,
                            source_version,
                            digest,
                        )
                    )
                )
            )
        if amount_observation_current:
            outcome = observe_amount_conflict(
                connection,
                tables,
                current,
                snapshot,
                latest_no + 1,
                source_version,
                digest,
                fulfillment,
                shipment_reference(fulfillment),
                actor_id,
                request_id,
                now,
                from_sync=evidence is not None,
            )
            if outcome is not None and not (withdrawal or restored_review is not None):
                connection.execute(
                    order.update()
                    .where(order.c.id == order_id)
                    .values(
                        source_version=source_version,
                        refund_state="refunded"
                        if snapshot.refund_state == "refunded"
                        else current["refund_state"],
                    )
                )
                return order_result(
                    {
                        **current,
                        "reason_code": AMOUNT_REVIEW_REASON
                        if outcome == "review"
                        else None,
                    },
                    outcome,
                )
            if outcome == "review":
                latest_no += 1
    newer_facts = (
        known_prior and known_incoming and newer_source and prior_match != latest_no
    )
    fresh_facts = prior_match is None or newer_facts
    retry_amount = (
        known_prior
        and newer_source
        and prior_match == latest_no
        and prior_match != current["applied_revision_no"]
    )
    frozen = None
    detail_base = None
    amount_base = None
    if (
        posted
        and (fresh_facts or retry_amount)
        and snapshot.store_id == current["store_id"]
        and (
            evidence is None
            or evidence.platform_order_no == current["platform_order_no"]
        )
        and snapshot.refund_state == current["refund_state"] == "none"
        and current["refund_review_state"] == "none"
        and paid_at is not None
        and start_at <= paid_at <= now
    ):
        original = (
            connection.execute(
                select(revision).where(
                    revision.c.order_id == order_id,
                    revision.c.revision_no == current["applied_revision_no"],
                )
            )
            .mappings()
            .one()
        )
        if (
            fresh_facts
            and paid_at == current["paid_at"]
            and snapshot.lines
            and (
                physical_packs(snapshot.lines)
                != physical_packs(
                    order_lines(
                        connection, tables, order_id, current["stock_revision_no"]
                    )
                )
            )
        ):
            detail_base = original
        elif (not known_prior or newer_source) and (
            evidence is None or (known_incoming and evidence.attention is None)
        ):
            if (
                fresh_facts
                and snapshot_hash(
                    snapshot,
                    original["paid_at"],
                    evidence,
                    fulfillment_state=original["fulfillment_state"],
                )
                == original["content_hash"]
            ):
                frozen = original
            elif (
                paid_at == current["paid_at"]
                and snapshot.order_price is not None
                and original["currency"] is not None
                and snapshot.order_price != original["source_order_amount"]
                and (evidence is None or known_prior)
                and snapshot_hash(
                    snapshot.model_copy(
                        update={"order_price": original["source_order_amount"]}
                    ),
                    original["paid_at"],
                    evidence,
                    fulfillment_state=original["fulfillment_state"],
                )
                == original["content_hash"]
            ):
                amount_base = original
    packed_refund = (
        merchant
        and not posted
        and fulfillment == "shipped"
        and evidence.logistics_at is not None
        and evidence.attention is None
        and snapshot.refund_state == "refunded"
        and current["refund_review_state"] not in ("confirmed", "reversed")
    )
    retry_mapping = (
        prior_match == latest_no
        and current["reason_code"] in ("sku_unmapped", "opening_required")
        and not posted
    )
    if (
        prior_match is not None
        and not retry_mapping
        and not (packed_refund and current["reason_code"] == "refund_review_pending")
        and frozen is None
        and detail_base is None
        and amount_base is None
        and not withdrawal
        and restored_review is None
    ):
        if newer_source:
            if posted and newer_facts:
                supersede_payment_changes(connection, tables, order_id)
                supersede_detail_changes(connection, tables, order_id)
            connection.execute(
                order.update()
                .where(order.c.id == order_id)
                .values(source_version=source_version)
            )
        return order_result(
            {**current, "reason_code": None} if withdrawn_observation else current,
            "duplicate",
        )

    if detail_base is not None:
        issue = evidence.attention if evidence else None
        if issue is None and (known_prior or evidence is not None):
            if not known_prior or not known_incoming:
                issue = "source_version_missing"
            elif not newer_source:
                issue = "source_version_conflict"
        supersede_payment_changes(connection, tables, order_id)
        reason = observe_detail_change(
            connection,
            tables,
            current,
            detail_base,
            snapshot,
            calendar,
            actor_id,
            request_id,
            now,
            number=latest_no + 1,
            source_version=source_version,
            digest=digest,
            fulfillment=fulfillment,
            evidence_ref=shipment_reference(fulfillment),
            source_issue=issue,
            from_sync=evidence is not None,
        )
        return order_result(
            {**current, "reason_code": reason}, "review" if reason else "posted"
        )

    if amount_base is not None:
        supersede_payment_changes(connection, tables, order_id)
        supersede_detail_changes(connection, tables, order_id)
        change_sale_amount(
            connection,
            tables,
            current,
            amount_base,
            snapshot.order_price,
            latest_no + 1,
            source_version,
            digest,
            fulfillment,
            shipment_reference(fulfillment),
            calendar,
            actor_id,
            request_id,
            now,
            from_sync=evidence is not None,
        )
        return order_result({**current, "reason_code": None}, "posted")

    fulfillment_only = False
    if frozen is not None:
        supersede_detail_changes(connection, tables, order_id)
        if paid_at != current["paid_at"]:
            return observe_payment_change(
                connection,
                tables,
                current,
                frozen,
                snapshot,
                paid_at,
                latest_no + 1,
                source_version,
                digest,
                calendar,
                actor_id,
                request_id,
                now,
                from_sync=evidence is not None,
                fulfillment=fulfillment,
            )
        if prior_match is not None:
            supersede_payment_changes(connection, tables, order_id)
            connection.execute(
                order.update()
                .where(order.c.id == order_id)
                .values(source_version=source_version)
            )
            return order_result(current, "duplicate")
        fulfillment_only = True

    rules = {}
    refund_reviewed = current["refund_review_state"] in ("confirmed", "reversed")
    if refund_observation:
        reason = (
            "refund_flag_withdrawn"
            if withdrawal
            else "refund_flag_restored"
            if restored_review is not None
            else None
        )
    elif fulfillment_only:
        reason = current["reason_code"]
    elif merchant and (
        evidence.attention or fulfillment != "shipped" or not evidence.logistics_at
    ):
        reason = evidence.attention or "merchant_waiting_pack"
    elif snapshot.refund_state == "refunded" and not packed_refund:
        reason = (
            "refund_observation_changed" if refund_reviewed else "refund_review_pending"
        )
    elif evidence is not None and evidence.attention:
        reason = evidence.attention
    elif evidence is not None and known_prior and not known_incoming:
        reason = "source_version_missing"
    elif (
        known_prior
        and known_incoming
        and source_version == prior_version
        and prior_match is None
    ):
        reason = "source_version_conflict"
    elif (current["refund_state"] == "refunded" and not packed_refund) or (
        not posted and refund_reviewed
    ):
        reason = "refund_state_change_requires_review"
    elif posted:
        reason = "posted_order_changed"
    elif snapshot.refund_state != "none" and not packed_refund:
        reason = "refund_status_unknown"
    elif paid_at is None:
        reason = "unpaid"
    elif before_start:
        reason = "before_business_start"
    elif not snapshot.lines:
        reason = "missing_order_lines"
    else:
        rules = current_sku_rules(
            connection,
            tables,
            snapshot.store_id,
            snapshot.lines,
            max(start_at, paid_at) if merchant else paid_at,
        )
        reason = (
            "sku_unmapped"
            if any(
                line.line_type == "physical" and line.sales_sku not in rules
                for line in snapshot.lines
            )
            else None
        )
        if reason == "sku_unmapped" and catalog_items:
            items = {}
            for sku, (item_id, basis) in catalog_items.items():
                if sku not in rules and items.get(item_id) != "confirmed_new":
                    items[item_id] = basis or items.get(item_id)
            if items:
                ensure_catalog_products(
                    connection,
                    tables,
                    snapshot.source_account_id,
                    items,
                    actor_id,
                    request_id,
                    trigger="jingzhi_order",
                )
    if merchant and not posted and not reason and rules:
        settings, opening = tables["business_settings"], tables["opening_stock"]
        if connection.scalar(
            select(settings.c.require_opening).where(settings.c.id == entity_id)
        ):
            products = {pid for _, parts in rules.values() for pid, _, _ in parts}
            if products.difference(
                connection.scalars(
                    select(opening.c.product_id).where(
                        opening.c.product_id.in_(products)
                    )
                )
            ):
                reason = "opening_required"
    if retry_mapping and reason == current["reason_code"]:
        return order_result(current, "duplicate")

    if posted and not refund_observation:
        supersede_payment_changes(connection, tables, order_id)
        supersede_detail_changes(connection, tables, order_id)
    new_version = (latest_no or 0) + 1
    can_post = not (posted or refund_observation) and reason is None
    refunds_pending = snapshot.refund_state == "refunded" and not refund_reviewed
    refund_review_state = (
        "pending" if refunds_pending else current["refund_review_state"]
    )
    new_state = {
        "source_version": prior_version
        if known_prior and not known_incoming
        else source_version,
        "stock_state": "posted" if can_post or posted else "pending",
        "refund_state": "refunded"
        if current["refund_state"] == "refunded"
        else snapshot.refund_state,
        "refund_review_state": refund_review_state,
        "reason_code": current["reason_code"] if refund_observation else reason,
    }
    if not (posted or refund_observation):
        new_state.update(order_scope=scope, store_id=snapshot.store_id, paid_at=paid_at)
        if merchant:
            new_state["logistics_at"] = evidence.logistics_at
        if evidence is not None:
            new_state["platform_order_no"] = evidence.platform_order_no
    if can_post:
        new_state.update(applied_revision_no=new_version, stock_revision_no=new_version)

    currency_version = None
    if paid_at is not None:
        paid_on = paid_at.replace(tzinfo=UTC).astimezone(timezone).date()
        currency_version = connection.execute(
            currency_on_query(tables, snapshot.store_id, paid_on)
        ).one_or_none()
    order_price = snapshot.order_price if currency_version is not None else None
    if order_price is not None:
        revenue_state = "unallocated"
    else:
        revenue_state = (
            "pending_currency" if snapshot.order_price is not None else "pending_amount"
        )
    connection.execute(
        revision.insert().values(
            order_id=order_id,
            revision_no=new_version,
            source_version=source_version,
            base_revision_no=latest_no,
            content_hash=digest,
            store_id=snapshot.store_id,
            paid_at=paid_at,
            refund_state=snapshot.refund_state,
            fee_state="unavailable",
            fulfillment_state=fulfillment,
            evidence_ref="shop:processStatus"
            if merchant
            else shipment_reference(fulfillment),
            observed_at=now,
            state=WITHDRAWAL_PENDING
            if withdrawal
            else "applied"
            if can_post
            else "observed"
            if fulfillment_only or refund_observation
            else "pending",
            reason_code=reason,
            source_order_amount=order_price,
            goods_amount=order_price,
            currency_revision_id=currency_version.id if currency_version else None,
            currency=currency_version.currency if currency_version else None,
            unallocated_revenue=order_price,
            revenue_state=revenue_state,
        )
    )

    # Freeze the product mapping and post quantity movements before rebuilding the affected FIFO ledgers.
    product_ids = {
        product_id
        for line in snapshot.lines
        if line.line_type == "physical"
        for product_id, _, _ in rules.get(line.sales_sku, (None, []))[1]
    }
    versions = lock_products(connection, tables, product_ids) if can_post else {}
    write_sales_lines(
        connection,
        tables,
        order_id,
        new_version,
        snapshot.lines,
        rules if can_post else {},
    )
    if can_post:
        trigger = Trigger(
            order_id,
            new_version,
            current["source_account_id"],
            current["external_order_no"],
            evidence.logistics_at if merchant else paid_at,
            actor_id,
            request_id,
            now,
        )
        can_post, reason = commit_sale_inventory(
            connection, tables, trigger, versions, synchronized=evidence is not None
        )
        new_state["reason_code"] = reason
        if not can_post:
            new_state.update(
                stock_state="pending", applied_revision_no=None, stock_revision_no=None
            )
            connection.execute(
                revision.update()
                .where(
                    revision.c.order_id == order_id,
                    revision.c.revision_no == new_version,
                )
                .values(state="pending", reason_code=reason)
            )
    if not (posted or refund_observation):
        count_review = tables["count_review"]
        connection.execute(
            count_review.update()
            .where(
                count_review.c.order_id == order_id,
                count_review.c.order_revision_no < new_version,
                count_review.c.state == PENDING,
            )
            .values(state="superseded", reason_code="count_order_revision_changed")
        )

    if restored_review is not None:
        connection.execute(
            revision.update()
            .where(
                revision.c.order_id == order_id,
                revision.c.revision_no == restored_review,
            )
            .values(state=WITHDRAWAL_SUPERSEDED)
        )
    connection.execute(order.update().where(order.c.id == order_id).values(**new_state))
    report_fields = (
        "order_scope",
        "store_id",
        "paid_at",
        "stock_state",
        "refund_state",
        "reason_code",
    )
    observed = {**current, **new_state}
    if can_post or any(observed[field] != current[field] for field in report_fields):
        months = {
            (
                row["paid_at"]
                .replace(tzinfo=UTC)
                .astimezone(timezone)
                .date()
                .replace(day=1),
                row["store_id"],
            )
            for row in (current, observed)
            if row["order_scope"] == "sale" and row["paid_at"] is not None
        }
        queue_store_months(
            connection,
            tables,
            entity_id,
            "sales_order",
            f"{order_id}:{new_version}",
            new_version,
            months,
        )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action=(
            "sales.refund.withdrawal.observe"
            if withdrawal
            else "sales.refund.withdrawal.restore"
            if restored_review is not None
            else "sales.order.post"
            if can_post
            else "sales.order.observe"
        ),
        entity_type="sales_order",
        entity_id=order_id,
        recorded_at=now,
        actor_type="task" if evidence else "user",
        values={
            "revision": new_version,
            "stock_state": new_state["stock_state"],
            "reason_code": reason,
            "fulfillment_state": fulfillment,
            "source_refund_code": evidence.refund_code if evidence else None,
            "source_refund_label": evidence.refund_label if evidence else None,
            **(
                {"superseded_review_revision": restored_review}
                if restored_review is not None
                else {}
            ),
            "source_amount": str(snapshot.order_price)
            if snapshot.order_price is not None
            else None,
        },
    )
    outcome = (
        "posted"
        if can_post
        else "duplicate"
        if fulfillment_only or withdrawn_observation or restored_review is not None
        else (
            "review"
            if posted or refunds_pending or withdrawal or reason == COUNT_BLOCKED
            else "pending"
        )
    )
    return order_result({"id": order_id, **new_state, "reason_code": reason}, outcome)
