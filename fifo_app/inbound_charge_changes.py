"""Correct or reverse the active allocation of an existing inbound charge."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from fifo_app.contracts import DbId
from fifo_app.inbound_charge_queries import (
    CHARGE_CORRECTION_CATEGORY,
    CHARGE_REVERSAL_CATEGORY,
    shared_charge_query,
)
from fifo_app.inbound_charges import (
    AllocationBasis,
    ChargeAmount,
    ChargeBatchInput,
    PreviewToken,
    allocate_shares,
    allocation_view,
    charge_version_result,
    load_batches,
    preview_version,
    priced_allocation,
    publish_charge_costs,
    selection,
)
from fifo_app.operations import BusinessError, audit, utc_now
from fifo_app.purchase_costs import (
    KEY,
    lock_purchase_products,
    require_cost_manager,
)
from fifo_app.warehouse_policy import Reason


class ChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: DbId
    reason: Reason


class ChargeCorrection(ChangeInput):
    action: Literal["correct"]
    amount: ChargeAmount
    allocation_basis: AllocationBasis = "quantity"
    allocations: Annotated[list[ChargeBatchInput], Field(min_length=1)]


class ChargeReversal(ChangeInput):
    action: Literal["reverse"]


class CorrectionPost(ChargeCorrection):
    request_key: KEY
    preview_version: PreviewToken


class ReversalPost(ChargeReversal):
    request_key: KEY
    preview_version: PreviewToken


ChargeChangeInput = Annotated[
    ChargeCorrection | ChargeReversal, Field(discriminator="action")
]
ChargeChangePost = Annotated[
    CorrectionPost | ReversalPost, Field(discriminator="action")
]


def previous_allocations(current, command):
    if current["state"] == "reversed":
        raise BusinessError("inbound_charge_already_reversed")
    if current["revision_id"] != str(command.expected_revision):
        raise BusinessError("inbound_charge_revision_conflict")
    return {int(row["batch_id"]): row for row in current["lines"]}


def change_submission(command, selected):
    values = {
        "action": command.action,
        "expected_revision": str(command.expected_revision),
        "reason": command.reason,
    }
    if isinstance(command, ChargeCorrection):
        values.update(
            amount=format(command.amount, ".6f"),
            allocation_basis=command.allocation_basis,
            allocations=[
                {
                    "batch_id": str(batch),
                    "basis_value": None if basis is None else format(basis, ".8f"),
                }
                for batch, basis in sorted(selected.items())
            ],
        )
    return values


def prepare_change(
    connection, tables, current, command, selected, previous, batches, submission
):
    if isinstance(command, ChargeCorrection):
        basis = command.allocation_basis
        amount = command.amount
        values, shares = allocate_shares(
            amount,
            basis,
            selected,
            [batch for batch in batches if batch["id"] in selected],
        )
    else:
        basis = current["allocation_basis"]
        amount = Decimal(0)
        values, shares = {}, {}
    allocations, changes = [], {}
    for batch in batches:
        identifier = batch["id"]
        included = identifier in shares
        old = previous.get(identifier)
        before = Decimal(old["allocated_amount"]) if old is not None else Decimal(0)
        after = shares.get(identifier, Decimal(0))
        weight = values[identifier] if included else Decimal(old["basis_value"])
        item = priced_allocation(
            batch, weight, after, current["category"], previous_amount=before
        )
        allocations.append(item)
        changes[identifier] = {
            **allocation_view(item, basis if included else current["allocation_basis"]),
            "previous_amount": format(before, ".6f"),
            "difference": format(after - before, ".6f"),
            "included": included,
        }
    version = preview_version(
        connection, tables, {"charge_id": current["id"], **submission}, allocations
    )
    detail = {
        **{
            key: current[key]
            for key in ("id", "source_ref", "document_date", "category", "currency")
        },
        "action": command.action,
        "reason": command.reason,
        "allocation_basis": basis,
        "previous_amount": current["amount"],
        "amount": format(amount, ".6f"),
        "allocated_total": format(sum(shares.values(), Decimal(0)), ".6f"),
        "preview_version": version,
        "changes": list(changes.values()),
    }
    return detail, allocations, changes


def preview_charge_change(connection, tables, actor, charge_id, command):
    require_cost_manager(connection, tables, actor)
    current = charge_version_result(connection, tables, charge_id)
    previous = previous_allocations(current, command)
    selected = selection(command) if isinstance(command, ChargeCorrection) else {}
    batches = load_batches(connection, tables, selected.keys() | previous.keys())
    return prepare_change(
        connection,
        tables,
        current,
        command,
        selected,
        previous,
        batches,
        change_submission(command, selected),
    )[0]


def post_charge_change(connection, tables, command, actor, request_id, charge_id):
    require_cost_manager(connection, tables, actor)
    charge, revision = tables["inbound_charge"], tables["cost_revision"]
    original = connection.scalar(
        shared_charge_query(tables)
        .with_only_columns(charge.c.id)
        .where(charge.c.id == charge_id)
        .with_for_update()
    )
    if original is None:
        raise BusinessError("inbound_charge_not_found", 404)
    selected = selection(command) if isinstance(command, ChargeCorrection) else {}
    submission = change_submission(command, selected)
    key = f"charge:{charge_id}:{command.request_key}"
    existing = connection.execute(
        select(revision.c.id, revision.c.charge_context).where(
            revision.c.charge_id == charge_id,
            revision.c.request_key == key,
        )
    ).one_or_none()
    if existing is not None:
        if existing.charge_context["submission"] != submission:
            raise BusinessError("inbound_charge_request_conflict")
        return charge_version_result(
            connection, tables, charge_id, existing.id, duplicate=True
        )

    current = charge_version_result(connection, tables, charge_id)
    previous = previous_allocations(current, command)
    ids = selected.keys() | previous.keys()
    batches = load_batches(connection, tables, ids)
    versions = lock_purchase_products(
        connection, tables, {batch["product_id"] for batch in batches}
    )
    detail, allocations, changes = prepare_change(
        connection,
        tables,
        current,
        command,
        selected,
        previous,
        load_batches(connection, tables, ids),
        submission,
    )
    if command.preview_version != detail["preview_version"]:
        raise BusinessError("charge_preview_stale")

    now = utc_now()
    is_reversal = isinstance(command, ChargeReversal)
    context = {
        "submission": submission,
        "amount": detail["amount"],
        "allocation_basis": detail["allocation_basis"],
    }
    revision_id = connection.execute(
        revision.insert().values(
            category=CHARGE_REVERSAL_CATEGORY
            if is_reversal
            else CHARGE_CORRECTION_CATEGORY,
            charge_id=charge_id,
            previous_revision_id=command.expected_revision,
            reverses_id=command.expected_revision if is_reversal else None,
            charge_context=context,
            request_key=key,
            reason=command.reason,
            operator_id=actor,
            recorded_at=now,
        )
    ).inserted_primary_key[0]
    months = publish_charge_costs(
        connection,
        tables,
        allocations,
        versions,
        revision_id,
        actor,
        request_id,
        now,
        changes=changes,
    )
    connection.execute(
        revision.update()
        .where(revision.c.id == revision_id)
        .values(charge_context={**context, "affected_months": months})
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.inbound_charge.reverse"
        if is_reversal
        else "inventory.inbound_charge.correct",
        entity_type="inbound_charge",
        entity_id=charge_id,
        recorded_at=now,
        before_values={
            key: current[key]
            for key in (
                "source_ref",
                "category",
                "amount",
                "allocation_basis",
                "revision_id",
            )
        },
        values={
            **{
                key: detail[key]
                for key in (
                    "source_ref",
                    "category",
                    "amount",
                    "allocation_basis",
                    "reason",
                )
            },
            "revision_id": str(revision_id),
            "affected_months": months,
            "allocations": [
                {
                    "batch_id": row["batch_id"],
                    "amount": row["allocated_amount"],
                    "difference": row["difference"],
                }
                for row in changes.values()
            ],
        },
    )
    return charge_version_result(connection, tables, charge_id, revision_id)
