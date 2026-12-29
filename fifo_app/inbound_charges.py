"""Allocate one inbound charge and publish all affected batch costs together."""

import json
from dataclasses import dataclass
from datetime import UTC, date
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.exc import IntegrityError

from fifo_app.allocations import amount_step, apportion
from fifo_app.contracts import DbId, Money, exact_decimal
from fifo_app.fifo import effective_unit_cost
from fifo_app.operations import BusinessError, audit, utc_now
from fifo_app.purchase_costs import (
    CHARGE_CORRECTION_CATEGORY,
    CHARGE_REVERSAL_CATEGORY,
    CHARGE_REVISION_CATEGORIES,
    CHARGE_REVISION_CATEGORY,
    COST_FIELDS,
    KEY,
    PurchaseCostChange,
    apply_purchase_changes,
    current_cost,
    lock_purchase_products,
    price_batch,
    record_purchase_line,
    require_cost_manager,
)

SOURCE_TYPE = "shared_inbound"
MANUAL_BASES = {"weight", "volume"}
BASIS_UNITS = {"quantity": "piece", "weight": "kg", "volume": "m3", "value": "CNY"}
COST_FIELD = {"shipping": "shipping_cost", "other": "other_cost"}
BasisValue = Annotated[
    Decimal,
    BeforeValidator(exact_decimal, json_schema_input_type=str | int),
    Field(gt=0, max_digits=32, decimal_places=8, allow_inf_nan=False),
]
ChargeAmount = Annotated[Money, Field(gt=0)]
AllocationBasis = Literal["quantity", "weight", "volume", "value"]
PreviewToken = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
CHARGE_STATES = {
    CHARGE_REVISION_CATEGORY: "posted",
    CHARGE_CORRECTION_CATEGORY: "corrected",
    CHARGE_REVERSAL_CATEGORY: "reversed",
}


class ChargeBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: DbId
    basis_value: BasisValue | None = None


class InboundChargeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ref: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]
    document_date: Annotated[date, Field(ge=date(1000, 1, 1))]
    category: Literal["shipping", "other"]
    amount: ChargeAmount
    currency: Literal["CNY"] = "CNY"
    allocation_basis: AllocationBasis = "quantity"
    allocations: Annotated[list[ChargeBatchInput], Field(min_length=1)]


class InboundChargePost(InboundChargeInput):
    request_key: KEY
    preview_version: PreviewToken


@dataclass(frozen=True)
class Allocation:
    batch: object
    basis_value: Decimal
    amount: Decimal
    prices: dict[str, Decimal]
    total: Decimal
    unit_cost: Decimal


def selection(command):
    rows = {item.batch_id: item.basis_value for item in command.allocations}
    if len(rows) != len(command.allocations):
        raise BusinessError("inbound_charge_duplicate_batch", 422)
    if command.allocation_basis in MANUAL_BASES:
        if any(value is None for value in rows.values()):
            raise BusinessError("inbound_charge_basis_required", 422)
    elif any(value is not None for value in rows.values()):
        raise BusinessError("inbound_charge_basis_unexpected", 422)
    return rows


def load_batches(connection, tables, selected):
    opening = tables["opening_stock"]
    if connection.scalar(
        select(opening.c.product_id).where(opening.c.batch_id.in_(selected)).limit(1)
    ):
        raise BusinessError("purchase_cost_batch_ineligible", 422)
    batch, product = tables["inventory_batch"], tables["product"]
    rows = (
        connection.execute(
            select(batch, product.c.name.label("product_name"))
            .join(product, product.c.id == batch.c.product_id)
            .where(batch.c.id.in_(selected))
            .order_by(batch.c.id)
        )
        .mappings()
        .all()
    )
    if len(rows) != len(selected):
        raise BusinessError("batch_not_found", 404)
    if any(
        row["voided_at"] is not None
        or row["currency"] != "CNY"
        or row["receipt_type"] != "purchase"
        for row in rows
    ):
        raise BusinessError("purchase_cost_batch_ineligible", 422)
    return rows


def allocate_shares(amount, allocation_basis, selected, batches):
    def basis(batch):
        if allocation_basis == "quantity":
            return Decimal(batch["quantity"])
        if allocation_basis == "value":
            return batch["purchase_price"] * batch["quantity"]
        return selected[batch["id"]]

    with localcontext(prec=56):
        values = {batch["id"]: basis(batch) for batch in batches}
        if not any(values.values()):
            raise BusinessError("inbound_charge_basis_required", 422)
        shares = apportion(
            amount,
            {
                identifier: int(value * 100_000_000)
                for identifier, value in values.items()
            },
            amount_step(amount),
        )
    return values, shares


def priced_allocation(
    batch, basis_value, amount, category, *, previous_amount=Decimal(0)
):
    field = COST_FIELD[category]
    prices = {name: batch[name] for name in COST_FIELDS}
    prices[field] += amount - previous_amount
    if prices[field] < 0:
        raise BusinessError("inbound_charge_negative_batch_fee", 422)
    return Allocation(batch, basis_value, amount, prices, *price_batch(batch, prices))


def calculate_allocations(command, selected, batches):
    values, shares = allocate_shares(
        command.amount, command.allocation_basis, selected, batches
    )
    return [
        priced_allocation(
            batch, values[batch["id"]], shares[batch["id"]], command.category
        )
        for batch in batches
    ]


def allocation_view(allocation, basis):
    batch = allocation.batch
    return {
        "batch_id": str(batch["id"]),
        "batch_no": batch["batch_no"],
        "product_name": batch["product_name"],
        "receipt_qty": batch["quantity"],
        "basis_value": format(allocation.basis_value, ".8f"),
        "basis_unit": BASIS_UNITS[basis],
        "allocated_amount": format(allocation.amount, ".6f"),
        "unit_fee": format(
            effective_unit_cost(allocation.amount, batch["quantity"]), ".6f"
        ),
        "old_unit_cost": format(batch["unit_cost"], ".6f"),
        "new_unit_cost": format(allocation.unit_cost, ".6f"),
        "new_total_cost": format(allocation.total, ".6f"),
    }


def charge_header(command):
    return {
        "source_ref": command.source_ref,
        "document_date": command.document_date.isoformat(),
        "category": command.category,
        "allocation_basis": command.allocation_basis,
        "currency": command.currency,
        "amount": format(command.amount, ".6f"),
    }


def preview_version(connection, tables, header, allocations):
    line = tables["cost_revision_line"]
    revisions = dict(
        connection.execute(
            select(line.c.batch_id, func.max(line.c.revision_id))
            .where(
                line.c.batch_id.in_([item.batch["id"] for item in allocations]),
            )
            .group_by(line.c.batch_id)
        )
        .tuples()
        .all()
    )
    snapshot = []
    for item in allocations:
        batch = item.batch
        identifier = batch["id"]
        snapshot.append(
            (
                identifier,
                batch["quantity"],
                batch["remaining_qty"],
                revisions.get(identifier),
                tuple(format(batch[name], ".6f") for name in COST_FIELDS),
                format(item.basis_value, ".8f"),
            )
        )
    body = json.dumps((header, snapshot), sort_keys=True, ensure_ascii=False)
    return sha256(body.encode()).hexdigest()


def preview_inbound_charge(connection, tables, actor, command):
    require_cost_manager(connection, tables, actor)
    selected = selection(command)
    allocations = calculate_allocations(
        command, selected, load_batches(connection, tables, selected)
    )
    return {
        **charge_header(command),
        "preview_version": preview_version(
            connection, tables, charge_header(command), allocations
        ),
        "allocated_total": format(
            sum((item.amount for item in allocations), Decimal(0)), ".6f"
        ),
        "lines": [
            allocation_view(item, command.allocation_basis) for item in allocations
        ],
    }


def shared_charge_query(tables):
    charge = tables["inbound_charge"]
    return select(charge).where(charge.c.source_type == SOURCE_TYPE)


def charge_versions(tables, charge_id):
    revision = tables["cost_revision"]
    return select(revision).where(
        revision.c.charge_id == charge_id,
        revision.c.category.in_(CHARGE_REVISION_CATEGORIES),
    )


def charge_list_query(tables):
    charge, revision = tables["inbound_charge"], tables["cost_revision"]
    candidate = revision.alias("charge_history")
    latest = (
        select(candidate.c.id)
        .where(
            candidate.c.charge_id == charge.c.id,
            candidate.c.category.in_(CHARGE_REVISION_CATEGORIES),
        )
        .order_by(candidate.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        shared_charge_query(tables)
        .join(revision, revision.c.id == latest)
        .with_only_columns(
            charge.c.id,
            charge.c.source_ref,
            charge.c.document_date,
            charge.c.category,
            charge.c.currency,
            case(
                (
                    revision.c.category == CHARGE_REVISION_CATEGORY,
                    cast(charge.c.amount, String),
                ),
                else_=revision.c.charge_context["amount"].as_string(),
            ).label("amount"),
            case(
                (
                    revision.c.category == CHARGE_REVISION_CATEGORY,
                    charge.c.allocation_basis,
                ),
                else_=revision.c.charge_context["allocation_basis"].as_string(),
            ).label("allocation_basis"),
            case(CHARGE_STATES, value=revision.c.category).label("state"),
        )
    )


def read_inbound_charge(connection, tables, actor, charge_id, revision_id=None):
    require_cost_manager(connection, tables, actor)
    return charge_version_result(connection, tables, charge_id, revision_id)


def charge_version_result(
    connection, tables, charge_id, revision_id=None, *, duplicate=False
):
    revision = tables["cost_revision"]
    query = charge_versions(tables, charge_id)
    if revision_id is not None:
        query = query.where(revision.c.id == revision_id)
    version = connection.execute(
        query.order_by(revision.c.id.desc()).limit(1)
    ).one_or_none()
    if version is None:
        raise BusinessError("inbound_charge_not_found", 404)
    original = charge_result(connection, tables, charge_id, duplicate=duplicate)
    if version.category == CHARGE_REVISION_CATEGORY:
        return original

    line = tables["cost_revision_line"]
    rows = connection.scalars(
        select(line.c.change_context)
        .where(line.c.revision_id == version.id)
        .order_by(line.c.batch_id)
    ).all()
    changes = [row["charge_allocation"] for row in rows]
    present = [row for row in changes if row["included"]]
    lines = [
        {
            key: value
            for key, value in row.items()
            if key not in {"previous_amount", "difference", "included"}
        }
        for row in present
    ]
    history = []
    for prior in connection.execute(
        charge_versions(tables, charge_id)
        .where(revision.c.id <= version.id)
        .order_by(revision.c.id)
    ):
        history.append(
            {
                "revision_id": str(prior.id),
                "state": CHARGE_STATES[prior.category],
                "recorded_at": prior.recorded_at.replace(tzinfo=UTC).isoformat(),
                "amount": original["amount"]
                if prior.charge_context is None
                else prior.charge_context["amount"],
                "reason": None if prior.charge_context is None else prior.reason,
            }
        )
    return {
        **original,
        "revision_id": str(version.id),
        "recorded_at": version.recorded_at.replace(tzinfo=UTC).isoformat(),
        "amount": version.charge_context["amount"],
        "allocation_basis": version.charge_context["allocation_basis"],
        "allocated_total": format(
            sum((Decimal(row["allocated_amount"]) for row in lines), Decimal(0)), ".6f"
        ),
        "state": CHARGE_STATES[version.category],
        "reason": version.reason,
        "lines": lines,
        "affected_months": version.charge_context["affected_months"],
        "changes": changes,
        "history": history,
    }


def charge_result(connection, tables, charge_id, *, duplicate=False):
    charge, revision, cost, line, batch, product = (
        tables[name]
        for name in (
            "inbound_charge",
            "cost_revision",
            "cost_revision_line",
            "inbound_charge_line",
            "inventory_batch",
            "product",
        )
    )
    item = connection.execute(
        shared_charge_query(tables)
        .add_columns(revision.c.id.label("revision_id"), revision.c.recorded_at)
        .join(
            revision,
            and_(
                revision.c.charge_id == charge.c.id,
                revision.c.category == CHARGE_REVISION_CATEGORY,
            ),
        )
        .where(charge.c.id == charge_id)
    ).one_or_none()
    if item is None:
        raise BusinessError("inbound_charge_not_found", 404)
    records = connection.execute(
        select(
            line,
            batch.c.batch_no,
            product.c.name.label("product_name"),
            cost.c.change_context,
        )
        .join(batch, batch.c.id == line.c.batch_id)
        .join(product, product.c.id == batch.c.product_id)
        .join(
            cost,
            and_(
                cost.c.batch_id == line.c.batch_id,
                cost.c.revision_id == item.revision_id,
            ),
        )
        .where(line.c.charge_id == item.id)
        .order_by(line.c.batch_id)
    ).all()
    return {
        "id": str(item.id),
        "revision_id": str(item.revision_id),
        "recorded_at": item.recorded_at.replace(tzinfo=UTC).isoformat(),
        "state": "posted",
        "changes": [],
        "history": [
            {
                "revision_id": str(item.revision_id),
                "recorded_at": item.recorded_at.replace(tzinfo=UTC).isoformat(),
                "amount": format(item.amount, ".6f"),
                "state": "posted",
                "reason": None,
            }
        ],
        "source_ref": item.source_ref,
        "document_date": item.document_date.isoformat(),
        "category": item.category,
        "amount": format(item.amount, ".6f"),
        "currency": item.currency,
        "allocation_basis": item.allocation_basis,
        "allocated_total": format(
            sum((row.allocated_amount for row in records), Decimal(0)), ".6f"
        ),
        "duplicate": duplicate,
        "affected_months": records[0].change_context["affected_months"]
        if records
        else [],
        "lines": [
            {
                "batch_id": str(row.batch_id),
                "batch_no": row.batch_no,
                "product_name": row.product_name,
                "receipt_qty": row.receipt_qty,
                "basis_value": format(row.basis_value, ".8f"),
                "basis_unit": row.basis_unit,
                "allocated_amount": format(row.allocated_amount, ".6f"),
                "unit_fee": format(
                    effective_unit_cost(row.allocated_amount, row.receipt_qty), ".6f"
                ),
                "old_unit_cost": row.change_context["before"]["unit_cost"],
                "new_unit_cost": row.change_context["after"]["unit_cost"],
                "new_total_cost": row.change_context["after"]["total_cost"],
            }
            for row in records
        ],
    }


def posted_charge(connection, tables, command, selected, key):
    charge = tables["inbound_charge"]
    rows = connection.execute(
        shared_charge_query(tables).where(
            or_(
                charge.c.request_key == key,
                and_(
                    charge.c.source_ref == command.source_ref,
                    charge.c.category == command.category,
                ),
            )
        )
    ).all()
    if not rows:
        return None
    existing = charge_result(connection, tables, rows[0].id, duplicate=True)
    recorded = {
        int(line["batch_id"]): Decimal(line["basis_value"])
        if command.allocation_basis in MANUAL_BASES
        else None
        for line in existing["lines"]
    }
    if (
        len(rows) != 1
        or any(
            existing[name] != value for name, value in charge_header(command).items()
        )
        or recorded != selected
    ):
        raise BusinessError("inbound_charge_request_conflict")
    return existing


def post_inbound_charge(connection, tables, command, actor, request_id):
    require_cost_manager(connection, tables, actor)
    selected = selection(command)
    key = f"inbound-charge:{command.request_key}"
    existing = posted_charge(connection, tables, command, selected, key)
    if existing is not None:
        return existing
    batches = load_batches(connection, tables, selected)
    versions = lock_purchase_products(
        connection, tables, {batch["product_id"] for batch in batches}
    )
    # An identical concurrent submission may have committed while we waited for the product locks.
    existing = posted_charge(connection, tables, command, selected, key)
    if existing is not None:
        return existing
    allocations = calculate_allocations(
        command, selected, load_batches(connection, tables, selected)
    )
    if command.preview_version != preview_version(
        connection, tables, charge_header(command), allocations
    ):
        raise BusinessError("charge_preview_stale")

    charge, line, revision = (
        tables[name]
        for name in ("inbound_charge", "inbound_charge_line", "cost_revision")
    )
    try:
        with connection.begin_nested():
            charge_id = connection.execute(
                charge.insert().values(
                    **command.model_dump(include=set(charge_header(command))),
                    source_type=SOURCE_TYPE,
                    operator_id=actor,
                    request_key=key,
                )
            ).inserted_primary_key[0]
    except IntegrityError as error:
        if error.orig.args[0] != 1062:
            raise
        existing = posted_charge(connection, tables, command, selected, key)
        if existing is not None:
            return existing
        raise BusinessError("inbound_charge_request_conflict") from error
    now = utc_now()
    revision_id = connection.execute(
        revision.insert().values(
            category=CHARGE_REVISION_CATEGORY,
            charge_id=charge_id,
            request_key=key,
            reason=command.source_ref,
            operator_id=actor,
            recorded_at=now,
        )
    ).inserted_primary_key[0]
    connection.execute(
        line.insert(),
        [
            {
                "charge_id": charge_id,
                "batch_id": item.batch["id"],
                "receipt_qty": item.batch["quantity"],
                "basis_value": item.basis_value,
                "basis_unit": BASIS_UNITS[command.allocation_basis],
                "allocated_amount": item.amount,
            }
            for item in allocations
        ],
    )
    months = publish_charge_costs(
        connection, tables, allocations, versions, revision_id, actor, request_id, now
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.inbound_charge.post",
        entity_type="inbound_charge",
        entity_id=charge_id,
        recorded_at=now,
        values={
            **charge_header(command),
            "revision_id": str(revision_id),
            "affected_months": months,
            "allocations": [
                {
                    "batch_id": str(item.batch["id"]),
                    "amount": format(item.amount, ".6f"),
                }
                for item in allocations
            ],
        },
    )
    return charge_result(connection, tables, charge_id)


def publish_charge_costs(
    connection,
    tables,
    allocations,
    versions,
    revision_id,
    actor,
    request_id,
    now,
    *,
    changes=None,
):
    cache = {}
    edits = [
        PurchaseCostChange(
            item.batch,
            item.prices,
            current_cost(connection, tables, item.batch, cache),
            item.total,
            item.unit_cost,
        )
        for item in allocations
    ]
    months = apply_purchase_changes(
        connection, tables, edits, versions, revision_id, actor, request_id, now
    )
    cache = {}
    for edit in edits:
        record_purchase_line(
            connection,
            tables,
            revision_id,
            edit,
            months,
            legacy_values=cache,
            charge_allocation=changes[edit.batch["id"]]
            if changes is not None
            else None,
        )
    return months
