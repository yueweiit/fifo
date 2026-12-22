"""Warehouse confirmation of quantities cancelled before dispatch."""

from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from functools import partial
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from fifo_app.cancel_provision import (
    book_cancellation_provision,
    cancellation_provision_totals,
)
from fifo_app.contracts import DbId, Quantity
from fifo_app.costs import ZERO, return_usage
from fifo_app.fifo import rebuild_product_fifo
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh
from fifo_app.returns import ReturnInput, pick_return_sources, record_issue_part
from fifo_app.sale_inventory import dispatch_observed
from fifo_app.warehouse_policy import (
    Reason,
    active_policy,
    insert_policy,
    next_policy_revision,
)

CANCEL = "unshipped_cancel"
CANCEL_CONFIRM = "inventory.cancel.confirm"
CANCEL_COST_READ = "inventory.cancel.cost.read"
Reference = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
]


class CancellationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: DbId
    component_id: DbId
    quantity: Quantity
    warehouse_reference: Reference
    not_shipped: StrictBool
    evidence: Reason


class CancellationConfirmation(CancellationInput):
    request_key: Reference
    preview_version: DbId


class CancellationPart(BaseModel):
    shortage_id: str | None = None
    batch_id: str | None = None
    batch_no: str | None = None
    quantity: int
    cost_state: Literal["actual", "estimated", "pending"]
    reversed_cost: Decimal | None


class CancellationPreview(BaseModel):
    preview_version: str
    quantity: int
    parts: list[CancellationPart]


class CancellationResult(BaseModel):
    adjustment_id: str
    order_id: str
    component_id: str
    warehouse_reference: str
    confirmed_at: datetime
    confirmation_month: str
    quantity: int
    parts: list[CancellationPart]
    impairment_catchup_cny: Decimal | None
    restored_provision_cny: Decimal | None
    unallocated_catchup_cny: Decimal | None
    duplicate: bool


def scoped_component(connection, tables, command, entity, actor, *, lock=False):
    order, component = tables["sales_order"], tables["sales_component"]
    revision, store = tables["sales_order_revision"], tables["store"]
    query = select(order).where(order.c.id == command.order_id)
    original = connection.execute(
        query.with_for_update() if lock else query
    ).one_or_none()
    if original is None:
        raise BusinessError("order_not_found", 404)
    store_id = connection.scalar(
        select(store.c.id).where(
            store.c.id == original.store_id, store.c.entity_id == entity
        )
    )
    if store_id is None or not has_permission(
        connection, tables, actor, CANCEL_CONFIRM, store_id
    ):
        raise BusinessError("cancel_permission_denied", 403)
    if original.order_scope != "sale" or original.stock_state != "posted":
        raise BusinessError("cancel_original_sale_required")
    row = connection.execute(
        select(component.c.product_id, component.c.units, revision.c.fulfillment_state)
        .join(
            revision,
            and_(
                revision.c.order_id == component.c.order_id,
                revision.c.revision_no == component.c.revision_no,
            ),
        )
        .where(
            component.c.id == command.component_id,
            component.c.order_id == original.id,
            component.c.revision_no == original.stock_revision_no,
            revision.c.store_id == store_id,
        )
    ).one_or_none()
    if row is None:
        raise BusinessError("cancel_original_sale_required")
    return original, row, store_id


def cancellation_picks(
    connection, tables, command, order, component, now, entity, timezone
):
    if (
        not command.not_shipped
        or dispatch_observed(connection, tables, order.id)
        or component.fulfillment_state
        in {
            "shipped",
            "delivered",
        }
    ):
        raise BusinessError("cancel_unshipped_evidence_required")
    if order.paid_at is None or order.paid_at > now:
        raise BusinessError("cancel_original_sale_required")
    used = return_usage(connection, tables, {command.component_id})[
        command.component_id
    ]
    if command.quantity > component.units - used.quantity:
        raise BusinessError("cancel_quantity_exceeds_source")

    shortage, current = tables["stock_shortage"], tables["open_shortage"]
    gap = connection.execute(
        select(shortage, current.c.unmatched_qty)
        .join(current, current.c.shortage_id == shortage.c.id)
        .where(current.c.component_id == command.component_id)
    ).one_or_none()
    if gap is not None and gap.unmatched_qty < 0:
        raise BusinessError("cancel_source_requires_review")
    missing = min(command.quantity, int(gap.unmatched_qty)) if gap else 0
    picks = []
    if missing < command.quantity:
        try:
            picks = pick_return_sources(
                connection,
                tables,
                ReturnInput(
                    order_id=command.order_id,
                    product_id=component.product_id,
                    quantity=command.quantity - missing,
                    received_at=now.replace(tzinfo=UTC),
                ),
                order.stock_revision_no,
                now,
                timezone,
                entity,
                cancel_component_id=command.component_id,
            )
        except BusinessError as error:
            if error.code == "return_quantity_exceeds_source":
                raise BusinessError("cancel_quantity_exceeds_source") from error
            if error.code in {
                "return_cost_requires_review",
                "return_source_requires_review",
            }:
                raise BusinessError("cancel_source_requires_review") from error
            raise
    if (
        missing
        and gap.estimate_unit_cost is not None
        and gap.estimate_currency != "CNY"
    ):
        raise BusinessError("cancel_source_requires_review")
    return gap, missing, picks


def preview_key(command, version, policy, gap, missing, picks):
    content = (
        command.model_dump_json(exclude={"request_key", "preview_version"}),
        version,
        policy["id"] if policy else None,
        (gap.id, gap.revision, gap.estimate_unit_cost, missing) if missing else None,
        [
            (
                item.detail_id,
                item.issue_part_id,
                item.quantity,
                item.reversed_cost,
                item.restored_provision,
            )
            for item in picks
        ],
    )
    return int.from_bytes(sha256(repr(content).encode()).digest()[:8], "big") or 1


def shortage_cost(gap, quantity):
    if gap.estimate_unit_cost is None:
        return None
    with localcontext(prec=48):
        return gap.estimate_unit_cost * quantity


def check_policy(connection, tables, now):
    policy = active_policy(connection, tables, CANCEL, now)
    if policy is not None and policy["approval_mode"] != "direct":
        raise BusinessError("cancel_dual_approval_required")
    return policy


def preview_cancellation(connection, tables, command, actor):
    entity, start, timezone = business_calendar(connection, tables)
    order, component, store = scoped_component(
        connection, tables, command, entity, actor
    )
    now = utc_now()
    if now < start:
        raise BusinessError("cancel_original_sale_required")
    policy = check_policy(connection, tables, now)
    product = tables["product"]
    version = connection.scalar(
        select(product.c.input_version).where(
            product.c.id == component.product_id, product.c.status == "active"
        )
    )
    if version is None:
        raise BusinessError("product_unavailable")
    gap, missing, picks = cancellation_picks(
        connection, tables, command, order, component, now, entity, timezone
    )
    show_cost = has_permission(connection, tables, actor, CANCEL_COST_READ, store)
    parts = []
    if missing:
        parts.append(
            CancellationPart(
                shortage_id=str(gap.id),
                quantity=missing,
                cost_state="estimated"
                if gap.estimate_unit_cost is not None
                else "pending",
                reversed_cost=shortage_cost(gap, missing) if show_cost else None,
            )
        )
    parts.extend(
        CancellationPart(
            batch_id=str(pick.origin_batch_id),
            batch_no=pick.origin_batch_no,
            quantity=pick.quantity,
            cost_state="actual",
            reversed_cost=pick.reversed_cost if show_cost else None,
        )
        for pick in picks
    )
    return CancellationPreview(
        preview_version=str(preview_key(command, version, policy, gap, missing, picks)),
        quantity=command.quantity,
        parts=parts,
    )


def record_sources(
    connection, tables, command, identifier, product_id, gap, missing, picks, version
):
    source, line = tables["cancel_source"], tables["inventory_adjustment_line"]
    values = {
        "adjustment_id": identifier,
        "component_id": command.component_id,
        "product_id": product_id,
        "evidence_ref": command.warehouse_reference,
        "valid_from_rev": version,
    }
    if missing:
        amount = shortage_cost(gap, missing)
        connection.execute(
            source.insert().values(
                **values,
                shortage_id=gap.id,
                quantity=missing,
                cost_state="pending" if amount is None else "estimated",
                cost_amount=amount,
                unit_cost=gap.estimate_unit_cost,
                currency=gap.estimate_currency,
                cost_revision=gap.valid_from_rev if amount is not None else None,
            )
        )
    quantities = Counter()
    for pick in picks:
        quantities[pick.origin_batch_id] += pick.quantity
    lines = {}
    for pick in picks:
        batch_id = pick.origin_batch_id
        if batch_id not in lines:
            lines[batch_id] = connection.execute(
                line.insert().values(
                    adjustment_id=identifier,
                    product_id=product_id,
                    batch_id=batch_id,
                    qty_delta=quantities[batch_id],
                    unit_cost=pick.original_unit_cost,
                    currency="CNY",
                    provision_delta=ZERO,
                )
            ).inserted_primary_key[0]
        part_id = record_issue_part(connection, tables, pick, product_id)
        connection.execute(
            source.insert().values(
                **values,
                issue_part_id=part_id,
                batch_id=batch_id,
                adjustment_line_id=lines[batch_id],
                quantity=pick.quantity,
                cost_state="actual",
                unit_cost=pick.original_unit_cost,
                cost_amount=pick.reversed_cost,
                currency="CNY",
                cost_revision=pick.cost_revision,
            )
        )


def cancellation_result(
    connection, tables, command, identifier, now, timezone, show_cost, *, duplicate
):
    source, batch = tables["cancel_source"], tables["inventory_batch"]
    parts = [
        CancellationPart(
            shortage_id=str(row.shortage_id) if row.shortage_id else None,
            batch_id=str(row.batch_id) if row.batch_id else None,
            batch_no=row.batch_no,
            quantity=row.quantity,
            cost_state=row.cost_state,
            reversed_cost=row.cost_amount if show_cost else None,
        )
        for row in connection.execute(
            select(source, batch.c.batch_no)
            .outerjoin(batch, batch.c.id == source.c.batch_id)
            .where(
                source.c.adjustment_id == identifier, source.c.valid_to_rev.is_(None)
            )
            .order_by(source.c.id)
        )
    ]
    confirmed = now.replace(tzinfo=UTC)
    catchup, restored, unallocated = (
        cancellation_provision_totals(connection, tables, identifier)
        if show_cost
        else (None, None, None)
    )
    return CancellationResult(
        adjustment_id=str(identifier),
        order_id=str(command.order_id),
        component_id=str(command.component_id),
        warehouse_reference=command.warehouse_reference,
        confirmed_at=confirmed,
        confirmation_month=confirmed.astimezone(timezone).strftime("%Y-%m"),
        quantity=command.quantity,
        parts=parts,
        impairment_catchup_cny=catchup,
        restored_provision_cny=restored,
        unallocated_catchup_cny=unallocated,
        duplicate=duplicate,
    )


def confirm_cancellation(connection, tables, command, actor, request_id):
    entity, start, timezone = business_calendar(connection, tables, for_update=True)
    order, component, store = scoped_component(
        connection, tables, command, entity, actor, lock=True
    )
    product_id = component.product_id
    show_cost = has_permission(connection, tables, actor, CANCEL_COST_READ, store)
    action_key = f"cancel:{command.order_id}:{command.component_id}:{command.warehouse_reference}"
    proposal = command.model_dump(exclude={"request_key", "preview_version"})
    adjustment = tables["inventory_adjustment"]
    existing = connection.execute(
        select(adjustment).where(
            or_(
                adjustment.c.request_key == command.request_key,
                adjustment.c.source_action_key == action_key,
            )
        )
    ).all()
    if existing:
        entry = existing[0]
        if (
            len(existing) != 1
            or entry.kind != CANCEL
            or entry.source_action_key != action_key
            or entry.proposal != proposal
            or entry.confirmed_at is None
        ):
            raise BusinessError("cancel_request_conflict")
        return cancellation_result(
            connection,
            tables,
            command,
            entry.id,
            entry.confirmed_at,
            timezone,
            show_cost,
            duplicate=True,
        )

    version = lock_products(connection, tables, {product_id})[product_id]
    now = utc_now()
    if now < start:
        raise BusinessError("cancel_original_sale_required")
    policy = check_policy(connection, tables, now)
    gap, missing, picks = cancellation_picks(
        connection, tables, command, order, component, now, entity, timezone
    )
    if (
        preview_key(command, version, policy, gap, missing, picks)
        != command.preview_version
    ):
        raise BusinessError("cancel_preview_stale")
    if policy is None:
        policy = insert_policy(
            connection,
            tables,
            CANCEL,
            "direct",
            actor,
            now,
            "warehouse_unshipped_confirmation",
            next_policy_revision(connection, tables, CANCEL),
        )
    try:
        identifier = connection.execute(
            adjustment.insert().values(
                product_id=product_id,
                kind=CANCEL,
                request_key=command.request_key,
                source_action_key=action_key,
                actor_id=actor,
                policy_id=policy["id"],
                approval_mode=policy["approval_mode"],
                confirmed_by=actor,
                effective_at=now,
                recorded_at=now,
                confirmed_at=now,
                reason=command.evidence,
                basis_version=version,
                proposal=proposal,
            )
        ).inserted_primary_key[0]
    except IntegrityError as error:
        if error.orig.args[0] == 1062:
            raise BusinessError("cancel_request_conflict") from error
        raise
    movement = tables["stock_movement"]
    original_movement = connection.scalar(
        select(movement.c.id).where(
            movement.c.posting_key == f"sale:{command.component_id}"
        )
    )
    if original_movement is None:
        raise BusinessError("cancel_source_requires_review")
    posting_key = f"cancel:{identifier}"
    connection.execute(
        movement.insert().values(
            product_id=product_id,
            qty_delta=command.quantity,
            source_type="inventory_adjustment",
            source_line_id=identifier,
            action=CANCEL,
            posting_key=posting_key,
            reverses_id=original_movement,
            effective_at=now,
            recorded_at=now,
            actor_type="user",
            actor_id=str(actor),
            request_id=request_id,
        )
    )
    rebuild_product_fifo(
        connection,
        tables,
        product_id=product_id,
        old_version=version,
        source_key=posting_key,
        effective_at=now,
        recorded_at=now,
        record_sources=partial(
            record_sources,
            connection,
            tables,
            command,
            identifier,
            product_id,
            gap,
            missing,
            picks,
        ),
    )
    with localcontext(prec=48):
        provision_stores = (
            book_cancellation_provision(
                connection,
                tables,
                identifier,
                product_id,
                version + 1,
                now,
                timezone,
                entity,
            )
            if picks
            else set()
        )
    month = now.replace(tzinfo=UTC).astimezone(timezone).date().replace(day=1)
    period = lock_report_month(connection, tables, entity, month)
    queue_report_refresh(
        connection, tables, period, "inventory_cancel", identifier, 1, f"store:{store}"
    )
    for affected_store in sorted(provision_stores - {store}):
        queue_report_refresh(
            connection,
            tables,
            period,
            "inventory_cancel_provision",
            f"{identifier}:{affected_store}",
            1,
            f"store:{affected_store}",
        )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=CANCEL_CONFIRM,
        entity_type="inventory_adjustment",
        entity_id=identifier,
        recorded_at=now,
        values={
            "order_id": str(command.order_id),
            "component_id": str(command.component_id),
            "warehouse_reference": command.warehouse_reference,
            "quantity": command.quantity,
            "shortage_quantity": missing,
            "restored_quantity": command.quantity - missing,
        },
    )
    return cancellation_result(
        connection,
        tables,
        command,
        identifier,
        now,
        timezone,
        show_cost,
        duplicate=False,
    )
