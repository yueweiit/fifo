"""Freeze a warehouse proposal before it can change the shared inventory ledger."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError

from fifo_app.contracts import (
    MAX_ID,
    MAX_QUANTITY,
    MONEY_STEP,
    BatchNumber,
    DbId,
    Money,
    Quantity,
)
from fifo_app.fifo import rebuild_product_fifo
from fifo_app.inventory import read_balance
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.warehouse_policy import (
    ADJUST_IN,
    ADJUST_OUT,
    COUNT,
    WAREHOUSE_KINDS,
    Reason,
    ensure_correction_policies,
    posting_policy,
)

COUNT_SUBMIT = "inventory.count.submit"
COUNT_REVIEW = "inventory.count.review"
ADJUST_SUBMIT = "inventory.adjustment.submit"
ADJUST_REVIEW = "inventory.adjustment.review"
INVENTORY_READ = "inventory.read"
COST_READ = "inventory.cost.read"
BasisVersion = Annotated[int, Field(ge=0, le=MAX_ID)]
Units = Annotated[int, Field(ge=0, le=MAX_QUANTITY, strict=True)]
Cost = Annotated[Money, Field(decimal_places=4)]
RequestKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=72)
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WarehouseInput(Input):
    product_id: DbId
    basis_version: BasisVersion
    request_key: RequestKey


class BatchCount(Input):
    batch_id: DbId
    actual_qty: Units


class CountInput(WarehouseInput):
    batches: list[BatchCount]
    untraced_qty: Units = 0
    unit_cost: Cost | None = None
    cost_reference: Reason | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def validate_counts(self):
        if len(self.batches) != len({line.batch_id for line in self.batches}):
            raise ValueError("Use one count per batch")
        if bool(self.untraced_qty) != (
            self.unit_cost is not None and self.cost_reference is not None
        ):
            raise ValueError("Unidentified gains need a unit cost and cost reference")
        if not self.untraced_qty and (
            self.unit_cost is not None or self.cost_reference is not None
        ):
            raise ValueError(
                "No cost fields are needed when there are no unidentified gains"
            )
        return self


class Increase(WarehouseInput):
    kind: Literal["adjustment_in"]
    quantity: Quantity
    reason: Reason
    cost_reference: Reason
    origin_batch_id: DbId | None = None
    prior_stock_days: Units | None = None
    unit_cost: Cost | None = None

    @model_validator(mode="after")
    def validate_source(self):
        if self.origin_batch_id is None:
            if self.unit_cost is None or self.prior_stock_days is not None:
                raise ValueError("Unidentified stock needs a unit cost")
        elif self.prior_stock_days is None or self.unit_cost is not None:
            raise ValueError("Stock with a verified source needs its prior stock days")
        return self


class Decrease(WarehouseInput):
    kind: Literal["adjustment_out"]
    batch_id: DbId
    quantity: Quantity
    reason: Reason


AdjustmentInput = Annotated[Increase | Decrease, Field(discriminator="kind")]


class Rejection(Input):
    reason: Reason


def require_inventory(connection, tables, actor, code):
    if not has_permission(connection, tables, actor, code):
        raise BusinessError("warehouse_permission_denied", 403)


def public(row) -> dict:
    values = row._mapping if hasattr(row, "_mapping") else row
    return {
        key: value.replace(tzinfo=UTC).isoformat()
        if isinstance(value, datetime)
        else str(value)
        if value is not None and (key in {"id", "basis_version"} or key.endswith("_id"))
        else value
        for key, value in values.items()
    }


def active_batches(connection, tables, product_id, *, extra_ids=(), batch_no=None):
    batch = tables["inventory_batch"]
    selected = or_(batch.c.remaining_qty > 0, batch.c.id.in_(extra_ids))
    if batch_no is not None:
        selected = or_(selected, batch.c.batch_no == batch_no)
    return (
        connection.execute(
            select(batch)
            .where(
                batch.c.product_id == product_id,
                batch.c.voided_at.is_(None),
                selected,
            )
            .order_by(batch.c.received_at, batch.c.id)
        )
        .mappings()
        .all()
    )


def current_balance(connection, tables, product_id, now):
    movement = tables["stock_movement"]
    future = connection.scalar(
        select(movement.c.id)
        .where(
            movement.c.product_id == product_id,
            movement.c.effective_at > now,
        )
        .limit(1)
    )
    if future is not None:
        raise BusinessError("warehouse_future_stock_movement")
    balance = read_balance(connection, tables, product_id)
    if balance.difference_qty or balance.unmatched_qty < 0:
        raise BusinessError("warehouse_balance_mismatch")
    return balance


def stock_basis(connection, tables, actor, product_id, batch_no: BatchNumber | None):
    require_inventory(connection, tables, actor, INVENTORY_READ)
    product = tables["product"]
    version = connection.scalar(
        select(product.c.input_version).where(
            product.c.id == product_id,
            product.c.status == "active",
        )
    )
    if version is None:
        raise BusinessError("product_unavailable", 404)
    balance = current_balance(connection, tables, product_id, utc_now())
    batches = active_batches(connection, tables, product_id, batch_no=batch_no)
    if batch_no and not any(row["batch_no"] == batch_no for row in batches):
        raise BusinessError("warehouse_batch_not_found", 404)
    return {
        **balance.model_dump(),
        "basis_version": str(version),
        "batches": [
            public(
                {
                    key: row[key]
                    for key in (
                        "id",
                        "batch_no",
                        "remaining_qty",
                        "received_at",
                        "prior_stock_days",
                    )
                }
            )
            for row in batches
        ],
    }


def normalized_input(body):
    values = body.model_dump(mode="json", exclude={"request_key"})
    if values.get("unit_cost") is not None:
        values["unit_cost"] = str(body.unit_cost.quantize(MONEY_STEP))
    if "batches" in values:
        values["batches"].sort(key=lambda item: item["batch_id"])
    return values


def find_batch(batches, identifier):
    row = next((row for row in batches if row["id"] == identifier), None)
    if row is None:
        raise BusinessError("warehouse_batch_not_found", 422)
    return row


def stock_days(batch, now, timezone):
    start = batch["received_at"].replace(tzinfo=UTC).astimezone(timezone).date()
    end = now.replace(tzinfo=UTC).astimezone(timezone).date()
    return batch["prior_stock_days"] + (end - start).days


def proposed_line(quantity, batch=None, *, unit_cost=None, prior_stock_days=0):
    return {
        "batch_id": batch["id"] if batch else None,
        "batch_no": batch["batch_no"] if batch else None,
        "qty_delta": quantity,
        "unit_cost": str(
            batch["unit_cost"] if batch else unit_cost.quantize(MONEY_STEP)
        ),
        "currency": batch["currency"] if batch else "CNY",
        "prior_stock_days": prior_stock_days,
    }


def count_proposal(connection, tables, body, balance, now, timezone):
    amounts = {line.batch_id: line.actual_qty for line in body.batches}
    batches = active_batches(
        connection, tables, body.product_id, extra_ids=amounts.keys()
    )
    available = {row["id"]: row for row in batches}
    if not amounts.keys() <= available.keys():
        raise BusinessError("warehouse_batch_not_found", 422)
    if any(row["remaining_qty"] > 0 and row["id"] not in amounts for row in batches):
        raise BusinessError("warehouse_count_incomplete", 422)
    snapshot, lines = [], []
    for row in batches:
        if row["id"] not in amounts:
            continue
        actual = amounts[row["id"]]
        delta = actual - row["remaining_qty"]
        snapshot.append(
            {
                "batch_id": str(row["id"]),
                "batch_no": row["batch_no"],
                "batch_remaining_qty": row["remaining_qty"],
                "actual_qty": actual,
                "qty_delta": delta,
            }
        )
        if delta:
            lines.append(
                proposed_line(
                    delta,
                    row,
                    prior_stock_days=stock_days(row, now, timezone) if delta > 0 else 0,
                )
            )
    if body.untraced_qty:
        lines.append(proposed_line(body.untraced_qty, unit_cost=body.unit_cost))
    actual_qty = sum(amounts.values()) + body.untraced_qty
    if actual_qty - balance.batch_remaining_qty != sum(
        line["qty_delta"] for line in lines
    ):
        raise BusinessError("warehouse_balance_mismatch")
    return snapshot, lines, actual_qty


def adjustment_proposal(connection, tables, body, now, timezone):
    if isinstance(body, Decrease):
        batch = find_batch(
            active_batches(
                connection, tables, body.product_id, extra_ids=(body.batch_id,)
            ),
            body.batch_id,
        )
        if batch["remaining_qty"] < body.quantity:
            raise BusinessError("warehouse_insufficient_batch")
        return [proposed_line(-body.quantity, batch)]
    if body.origin_batch_id is not None:
        batch = find_batch(
            active_batches(
                connection, tables, body.product_id, extra_ids=(body.origin_batch_id,)
            ),
            body.origin_batch_id,
        )
        if (
            not batch["prior_stock_days"]
            <= body.prior_stock_days
            <= stock_days(batch, now, timezone)
        ):
            raise BusinessError("warehouse_stock_days_out_of_range", 422)
        return [
            proposed_line(body.quantity, batch, prior_stock_days=body.prior_stock_days)
        ]
    return [proposed_line(body.quantity, unit_cost=body.unit_cost)]


def insert_once(connection, table, values):
    try:
        return connection.execute(table.insert().values(**values)).inserted_primary_key[
            0
        ]
    except IntegrityError as error:
        if error.orig.args[0] == 1062:
            raise BusinessError("warehouse_request_conflict") from error
        raise


def draft_adjustment(
    connection, tables, actor, request_id, body, now, lines, *, count_id=None
):
    kind = COUNT if count_id is not None else body.kind
    policy = posting_policy(connection, tables, kind, now, actor)
    proposal = {
        "input": normalized_input(body),
        "lines": lines,
        "qty_delta": sum(line["qty_delta"] for line in lines),
    }
    identifier = insert_once(
        connection,
        tables["inventory_adjustment"],
        {
            "kind": kind,
            "product_id": body.product_id,
            "stock_count_id": count_id,
            "request_key": f"warehouse:count:{uuid4().hex}"
            if count_id is not None
            else f"warehouse:manual:{body.request_key}",
            "actor_id": actor,
            "effective_at": now,
            "recorded_at": now,
            "approval_mode": policy["approval_mode"],
            "policy_id": policy["id"],
            "basis_version": body.basis_version,
            "proposal": proposal,
            "reason": body.reason or "stock_count",
            "cost_reference": getattr(body, "cost_reference", None),
        },
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.adjustment.submit",
        entity_type="inventory_adjustment",
        entity_id=identifier,
        recorded_at=now,
        values={
            "kind": kind,
            "product_id": str(body.product_id),
            "qty_delta": proposal["qty_delta"],
            "approval_mode": policy["approval_mode"],
            "reason": body.reason,
        },
    )
    if policy["approval_mode"] == "direct":
        header = get_adjustment(connection, tables, identifier)
        apply_adjustment(connection, tables, header, actor, request_id, now)
    return identifier


def submit_count(connection, tables, body, actor, request_id):
    _, start, timezone = business_calendar(connection, tables, for_update=True)
    require_inventory(connection, tables, actor, COUNT_SUBMIT)
    version = lock_products(connection, tables, {body.product_id})[body.product_id]
    count = tables["stock_count"]
    existing = (
        connection.execute(select(count).where(count.c.request_key == body.request_key))
        .mappings()
        .one_or_none()
    )
    if existing is not None:
        snapshot = existing["batch_snapshot"]
        if (
            existing["actor_id"] != actor
            or not snapshot
            or snapshot["input"] != normalized_input(body)
        ):
            raise BusinessError("warehouse_request_conflict")
        return {
            **read_count(connection, tables, existing["id"], actor),
            "duplicate": True,
        }
    if version != body.basis_version:
        raise BusinessError("warehouse_basis_changed")
    now = utc_now()
    if now < start:
        raise BusinessError("warehouse_before_business_start")
    balance = current_balance(connection, tables, body.product_id, now)
    snapshot, lines, actual_qty = count_proposal(
        connection, tables, body, balance, now, timezone
    )
    ensure_correction_policies(connection, tables, actor, now)
    identifier = insert_once(
        connection,
        count,
        {
            "product_id": body.product_id,
            "counted_at": now,
            "revision": 1,
            "actual_qty": actual_qty,
            "book_qty": balance.book_qty,
            "batch_remaining_qty": balance.batch_remaining_qty,
            "unmatched_qty": balance.unmatched_qty,
            "basis_version": version,
            "request_key": body.request_key,
            "actor_id": actor,
            "batch_snapshot": {"input": normalized_input(body), "counts": snapshot},
        },
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.count.submit",
        entity_type="stock_count",
        entity_id=identifier,
        recorded_at=now,
        values={
            "product_id": str(body.product_id),
            "actual_qty": actual_qty,
            "batch_remaining_qty": balance.batch_remaining_qty,
            "unmatched_qty": balance.unmatched_qty,
            "reason": body.reason,
        },
    )
    if lines:
        draft_adjustment(
            connection, tables, actor, request_id, body, now, lines, count_id=identifier
        )
    return {**read_count(connection, tables, identifier, actor), "duplicate": False}


def submit_adjustment(connection, tables, body, actor, request_id):
    _, start, timezone = business_calendar(connection, tables, for_update=True)
    require_inventory(connection, tables, actor, ADJUST_SUBMIT)
    version = lock_products(connection, tables, {body.product_id})[body.product_id]
    adjustment = tables["inventory_adjustment"]
    existing = (
        connection.execute(
            select(adjustment).where(
                adjustment.c.request_key == f"warehouse:manual:{body.request_key}",
            )
        )
        .mappings()
        .one_or_none()
    )
    if existing is not None:
        if (
            existing["actor_id"] != actor
            or not existing["proposal"]
            or existing["proposal"]["input"] != normalized_input(body)
        ):
            raise BusinessError("warehouse_request_conflict")
        return {
            **read_adjustment(connection, tables, existing["id"], actor),
            "duplicate": True,
        }
    if version != body.basis_version:
        raise BusinessError("warehouse_basis_changed")
    now = utc_now()
    if now < start:
        raise BusinessError("warehouse_before_business_start")
    current_balance(connection, tables, body.product_id, now)
    lines = adjustment_proposal(connection, tables, body, now, timezone)
    identifier = draft_adjustment(
        connection, tables, actor, request_id, body, now, lines
    )
    return {
        **read_adjustment(connection, tables, identifier, actor),
        "duplicate": False,
    }


def get_adjustment(connection, tables, identifier, *, for_update=False):
    adjustment = tables["inventory_adjustment"]
    query = select(adjustment).where(
        adjustment.c.id == identifier,
        adjustment.c.kind.in_(WAREHOUSE_KINDS),
        adjustment.c.basis_version.is_not(None),
    )
    if for_update:
        query = query.with_for_update()
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise BusinessError("warehouse_adjustment_not_found", 404)
    return row


def apply_adjustment(connection, tables, header, actor, request_id, now):
    product_id = header["product_id"]
    adjustment_id = header["id"]
    before = current_balance(connection, tables, product_id, now)
    batch, line, adjustment, movement = (
        tables[key]
        for key in (
            "inventory_batch",
            "inventory_adjustment_line",
            "inventory_adjustment",
            "stock_movement",
        )
    )
    receipt_type = "count_gain" if header["kind"] == COUNT else ADJUST_IN
    removal_type = "count_loss" if header["kind"] == COUNT else ADJUST_OUT
    waiting_days = 0
    if header["kind"] == COUNT:
        _, _, timezone = business_calendar(connection, tables)
        counted_on = (
            header["recorded_at"].replace(tzinfo=UTC).astimezone(timezone).date()
        )
        posted_on = now.replace(tzinfo=UTC).astimezone(timezone).date()
        waiting_days = max(0, (posted_on - counted_on).days)
    for entry in header["proposal"]["lines"]:
        quantity = entry["qty_delta"]
        cost = Decimal(entry["unit_cost"])
        reference_id, batch_id = None, entry["batch_id"]
        if quantity > 0:
            reference_id = batch_id
            prior_days = entry["prior_stock_days"] + (
                waiting_days if reference_id is not None else 0
            )
            if prior_days > MAX_QUANTITY:
                raise BusinessError("warehouse_stock_days_out_of_range", 422)
            batch_id = connection.execute(
                batch.insert().values(
                    product_id=product_id,
                    batch_no=f"ADJ-{uuid4().hex}",
                    receipt_type=receipt_type,
                    received_at=now,
                    created_at=now,
                    quantity=quantity,
                    remaining_qty=quantity,
                    unit_cost=cost,
                    currency=entry["currency"],
                    prior_stock_days=prior_days,
                )
            ).inserted_primary_key[0]
        line_id = connection.execute(
            line.insert().values(
                adjustment_id=adjustment_id,
                product_id=product_id,
                batch_id=batch_id,
                source_batch_id=reference_id,
                qty_delta=quantity,
                unit_cost=cost,
                currency=entry["currency"],
                provision_delta=0,
            )
        ).inserted_primary_key[0]
        connection.execute(
            movement.insert().values(
                product_id=product_id,
                qty_delta=quantity,
                source_type="inventory_adjustment_line",
                source_line_id=line_id,
                action=receipt_type if quantity > 0 else removal_type,
                posting_key=f"warehouse-adjustment:{line_id}",
                effective_at=now,
                recorded_at=now,
                actor_type="user",
                actor_id=str(actor),
                request_id=request_id,
            )
        )
    connection.execute(
        adjustment.update()
        .where(adjustment.c.id == adjustment_id)
        .values(
            confirmed_at=now,
            confirmed_by=actor,
            effective_at=now,
        )
    )
    rebuild_product_fifo(
        connection,
        tables,
        product_id=product_id,
        old_version=header["basis_version"],
        source_key=f"warehouse-adjustment:{adjustment_id}",
        effective_at=now,
        recorded_at=now,
    )
    after = current_balance(connection, tables, product_id, now)
    if after.unmatched_qty != before.unmatched_qty:
        raise BusinessError("warehouse_shortage_changed")
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.adjustment.post",
        entity_type="inventory_adjustment",
        entity_id=adjustment_id,
        recorded_at=now,
        before_values=before.model_dump(),
        values={
            **after.model_dump(),
            "local_sku": connection.scalar(
                select(tables["product"].c.local_sku).where(
                    tables["product"].c.id == product_id
                )
            ),
            "reason": header["reason"],
            "qty_delta": header["proposal"]["qty_delta"],
            "maker_id": str(header["actor_id"]),
        },
    )


def review_adjustment(
    connection, tables, identifier, actor, request_id, rejection=None
):
    header = get_adjustment(connection, tables, identifier)
    permission = COUNT_REVIEW if header["kind"] == COUNT else ADJUST_REVIEW
    require_inventory(connection, tables, actor, permission)
    if header["actor_id"] == actor:
        raise BusinessError("warehouse_self_review_denied", 403)
    version = None
    if (
        rejection is None
        and header["confirmed_at"] is None
        and header["rejected_at"] is None
    ):
        version = lock_products(connection, tables, {header["product_id"]})[
            header["product_id"]
        ]
    header = get_adjustment(connection, tables, identifier, for_update=True)
    require_inventory(connection, tables, actor, permission)
    if header["confirmed_at"] or header["rejected_at"]:
        if bool(header["rejected_at"]) != (rejection is not None):
            raise BusinessError("warehouse_review_already_closed")
        return {
            **read_adjustment(connection, tables, identifier, actor),
            "duplicate": True,
        }
    now = utc_now()
    if rejection is None:
        if version != header["basis_version"]:
            raise BusinessError("warehouse_basis_changed")
        apply_adjustment(connection, tables, header, actor, request_id, now)
    else:
        adjustment = tables["inventory_adjustment"]
        connection.execute(
            adjustment.update()
            .where(adjustment.c.id == identifier)
            .values(
                rejected_at=now,
                rejected_by=actor,
                rejection_reason=rejection.reason,
            )
        )
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor,
            action="inventory.adjustment.reject",
            entity_type="inventory_adjustment",
            entity_id=identifier,
            recorded_at=now,
            values={"reason": rejection.reason},
        )
    return {
        **read_adjustment(connection, tables, identifier, actor),
        "duplicate": False,
    }


def require_reader(connection, tables, actor, permissions):
    if not any(
        has_permission(connection, tables, actor, code)
        for code in (INVENTORY_READ, *permissions)
    ):
        raise BusinessError("warehouse_permission_denied", 403)


def review_state(adjustment, product):
    return case(
        (adjustment.c.id.is_(None), "no_change"),
        (adjustment.c.rejected_at.is_not(None), "rejected"),
        (adjustment.c.confirmed_at.is_not(None), "posted"),
        (adjustment.c.basis_version != product.c.input_version, "stale"),
        else_="pending",
    )


def counts_query(tables):
    count, product, adjustment = (
        tables[key] for key in ("stock_count", "product", "inventory_adjustment")
    )
    maker = tables["app_user"].alias("maker")
    return select(
        count.c.id,
        count.c.product_id,
        count.c.counted_at,
        count.c.actor_id,
        count.c.actual_qty,
        count.c.book_qty,
        count.c.batch_remaining_qty,
        count.c.unmatched_qty,
        count.c.basis_version,
        (count.c.actual_qty - count.c.batch_remaining_qty).label("qty_delta"),
        product.c.name.label("product_name"),
        product.c.local_sku,
        maker.c.display_name.label("maker_name"),
        case(
            (adjustment.c.basis_version.is_not(None), adjustment.c.id), else_=None
        ).label("adjustment_id"),
        review_state(adjustment, product).label("state"),
    ).select_from(
        count.join(product, product.c.id == count.c.product_id)
        .join(maker, maker.c.id == count.c.actor_id)
        .outerjoin(adjustment, adjustment.c.stock_count_id == count.c.id)
    )


def adjustments_query(tables):
    adjustment, product, user = (
        tables[key] for key in ("inventory_adjustment", "product", "app_user")
    )
    maker, reviewer = user.alias("maker"), user.alias("reviewer")
    reviewer_id = func.coalesce(adjustment.c.confirmed_by, adjustment.c.rejected_by)
    return (
        select(
            adjustment.c.id,
            adjustment.c.product_id,
            adjustment.c.kind,
            adjustment.c.actor_id,
            adjustment.c.stock_count_id.label("count_id"),
            adjustment.c.basis_version,
            adjustment.c.recorded_at,
            adjustment.c.confirmed_at,
            adjustment.c.rejected_at,
            adjustment.c.approval_mode,
            adjustment.c.reason,
            adjustment.c.rejection_reason,
            adjustment.c.proposal["qty_delta"].as_integer().label("qty_delta"),
            reviewer_id.label("reviewer_id"),
            reviewer.c.display_name.label("reviewer_name"),
            maker.c.display_name.label("maker_name"),
            product.c.name.label("product_name"),
            product.c.local_sku,
            review_state(adjustment, product).label("state"),
        )
        .select_from(
            adjustment.join(product, product.c.id == adjustment.c.product_id)
            .join(maker, maker.c.id == adjustment.c.actor_id)
            .outerjoin(reviewer, reviewer.c.id == reviewer_id)
        )
        .where(
            adjustment.c.kind.in_(WAREHOUSE_KINDS),
            adjustment.c.basis_version.is_not(None),
        )
    )


def warehouse_page(connection, query, key, before, limit):
    if before:
        query = query.where(key < before)
    rows = connection.execute(query.order_by(key.desc()).limit(limit + 1)).all()
    return {
        "items": [public(row) for row in rows[:limit]],
        "next_before_id": str(rows[limit - 1].id) if len(rows) > limit else None,
    }


def product_search(query, tables, search):
    product = tables["product"]
    return query.where(
        or_(
            product.c.name.contains(search, autoescape=True),
            product.c.local_sku.contains(search, autoescape=True),
        )
    )


def counts_list(connection, tables, actor, before, limit, search):
    require_reader(connection, tables, actor, (COUNT_SUBMIT, COUNT_REVIEW))
    query = counts_query(tables)
    if search.strip():
        query = product_search(query, tables, search.strip())
    return warehouse_page(connection, query, tables["stock_count"].c.id, before, limit)


def adjustments_list(connection, tables, actor, before, limit, search, state):
    require_reader(
        connection,
        tables,
        actor,
        (COUNT_SUBMIT, COUNT_REVIEW, ADJUST_SUBMIT, ADJUST_REVIEW),
    )
    query = adjustments_query(tables)
    adjustment, product = tables["inventory_adjustment"], tables["product"]
    if state != "all":
        query = query.where(review_state(adjustment, product) == state)
    if search.strip():
        query = product_search(query, tables, search.strip())
    return warehouse_page(connection, query, adjustment.c.id, before, limit)


def read_count(connection, tables, identifier, actor):
    require_reader(connection, tables, actor, (COUNT_SUBMIT, COUNT_REVIEW))
    count = tables["stock_count"]
    row = connection.execute(
        counts_query(tables)
        .add_columns(count.c.batch_snapshot)
        .where(count.c.id == identifier)
    ).one_or_none()
    if row is None:
        raise BusinessError("warehouse_count_not_found", 404)
    data = public(row)
    snapshot = data.pop("batch_snapshot") or {}
    submitted = snapshot.get("input", {})
    data.update(
        {
            "batches": snapshot.get("counts", []),
            "untraced_qty": submitted.get("untraced_qty"),
            "reason": submitted.get("reason"),
        }
    )
    return data


def recorded_lines(connection, tables, identifier):
    line, batch = tables["inventory_adjustment_line"], tables["inventory_batch"]
    source = batch.alias("origin_batch")
    return (
        connection.execute(
            select(
                line.c.batch_id,
                line.c.source_batch_id,
                batch.c.batch_no,
                source.c.batch_no.label("source_batch_no"),
                line.c.qty_delta,
                line.c.unit_cost,
                line.c.currency,
                batch.c.prior_stock_days,
            )
            .join(batch, batch.c.id == line.c.batch_id)
            .outerjoin(source, source.c.id == line.c.source_batch_id)
            .where(line.c.adjustment_id == identifier)
            .order_by(line.c.id)
        )
        .mappings()
        .all()
    )


def read_adjustment(connection, tables, identifier, actor):
    require_reader(
        connection,
        tables,
        actor,
        (COUNT_SUBMIT, COUNT_REVIEW, ADJUST_SUBMIT, ADJUST_REVIEW),
    )
    adjustment = tables["inventory_adjustment"]
    row = connection.execute(
        adjustments_query(tables)
        .add_columns(adjustment.c.proposal, adjustment.c.cost_reference)
        .where(adjustment.c.id == identifier)
    ).one_or_none()
    if row is None:
        raise BusinessError("warehouse_adjustment_not_found", 404)
    data = public(row)
    proposal = data.pop("proposal")
    approved = data["state"] == "posted"
    review_permission = COUNT_REVIEW if row.kind == COUNT else ADJUST_REVIEW
    show_cost = has_permission(connection, tables, actor, COST_READ)
    show_submitted_cost = (
        show_cost
        or row.actor_id == actor
        or has_permission(connection, tables, actor, review_permission)
    )
    if not show_submitted_cost:
        data.pop("cost_reference", None)
    rows = (
        recorded_lines(connection, tables, identifier)
        if approved
        else proposal["lines"]
    )
    details = []
    for entry in rows:
        result = public(entry)
        untraced = (
            result["qty_delta"] > 0
            and (result.get("source_batch_id") if approved else result["batch_id"])
            is None
        )
        if show_cost or (show_submitted_cost and untraced):
            result["unit_cost"] = str(result["unit_cost"])
        else:
            result.pop("unit_cost", None)
        details.append(result)
    data["lines"] = details
    return data
