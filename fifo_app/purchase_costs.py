"""Apply auditable purchase cost changes without posting a quantity movement."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import Decimal, localcontext
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from fifo_app.access import BATCH_COST_MANAGE
from fifo_app.contracts import MAX_UNIT_COST, DbId, Money
from fifo_app.cost_replay import CostReplay, report_month, reprice_fifo
from fifo_app.fifo import effective_unit_cost, load_fifo_history, purchase_total, replay
from fifo_app.inbound_charge_queries import (
    CHARGE_REVISION_CATEGORIES,
    batch_allocated_fees,
)
from fifo_app.opening_costs import settle_opening_estimates
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.provision_restatement import ProvisionRestatement, original_checkpoint
from fifo_app.report_periods import lock_report_month, queue_report_refresh
from fifo_app.warehouse_policy import Reason

COST_FIELDS = ("purchase_price", "shipping_cost", "other_cost")
REVISION_CATEGORY = "purchase_batch"
KEY = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


class PurchaseCostInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purchase_price: Money
    shipping_cost: Money
    other_cost: Money
    expected_revision: DbId | None
    request_key: KEY
    reason: Reason


@dataclass(frozen=True)
class PurchaseCostChange:
    batch: object
    prices: dict[str, Decimal]
    before: dict
    total: Decimal
    unit_cost: Decimal


def require_cost_manager(connection, tables, actor):
    if not has_permission(connection, tables, actor, BATCH_COST_MANAGE):
        raise BusinessError("purchase_cost_permission_denied", 403)


def cost_revisions(tables, batch_id):
    revision, line = tables["cost_revision"], tables["cost_revision_line"]
    return (
        select(revision, line.c.change_context, line.c.old_amount, line.c.new_amount)
        .join(
            line,
            line.c.revision_id == revision.c.id,
        )
        .where(
            line.c.batch_id == batch_id,
            revision.c.category.in_((REVISION_CATEGORY, *CHARGE_REVISION_CATEGORIES)),
            line.c.change_context.is_not(None),
        )
    )


def initial_purchase_costs(connection, tables, batch_id):
    """Check receipt retries against the original amounts even after a correction."""
    revision, line = tables["cost_revision"], tables["cost_revision_line"]
    first = connection.scalar(
        cost_revisions(tables, batch_id)
        .with_only_columns(line.c.change_context)
        .order_by(revision.c.id)
        .limit(1)
    )
    return (
        {name: Decimal(first["before"][name]) for name in COST_FIELDS}
        if first is not None
        else {}
    )


def purchase_batch(connection, tables, batch_id):
    batch = tables["inventory_batch"]
    row = (
        connection.execute(
            select(batch).where(batch.c.id == batch_id, batch.c.voided_at.is_(None))
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise BusinessError("batch_not_found", 404)
    if row["receipt_type"] != "purchase" or row["currency"] != "CNY":
        raise BusinessError("purchase_cost_batch_ineligible", 422)
    return row


def current_cost(connection, tables, batch, legacy_values=None):
    total = purchase_total(batch["quantity"], *(batch[name] for name in COST_FIELDS))
    remaining = batch["remaining_cost"]
    if remaining is None:
        cache = {} if legacy_values is None else legacy_values
        product = batch["product_id"]
        if product not in cache:
            history = load_fifo_history(connection, tables, product)
            replay(
                history.batches, history.sales, history.removals, history.cancellations
            )
            cache[product] = {item.id: item for item in history.batches}
        item = cache[product][batch["id"]]
        if item.remaining != batch["remaining_qty"]:
            raise BusinessError("purchase_cost_source_requires_review")
        remaining = item.remaining_cost
    return {
        **{name: format(batch[name], ".6f") for name in COST_FIELDS},
        "unit_cost": format(batch["unit_cost"], ".6f"),
        "total_cost": format(total, ".6f"),
        "remaining_cost": format(remaining, ".6f"),
        "quantity": batch["quantity"],
        "remaining_qty": batch["remaining_qty"],
        "currency": batch["currency"],
    }


def read_purchase_cost(connection, tables, actor, batch_id):
    require_cost_manager(connection, tables, actor)
    batch = purchase_batch(connection, tables, batch_id)
    opening = tables["opening_stock"]
    if connection.scalar(
        select(opening.c.product_id).where(
            opening.c.batch_id == batch_id, opening.c.unit_cost.is_(None)
        )
    ):
        raise BusinessError("opening_price_required")
    revision = tables["cost_revision"]
    history = connection.execute(
        cost_revisions(tables, batch_id).order_by(revision.c.id.desc()).limit(25)
    ).all()
    allocated = batch_allocated_fees(connection, tables, batch_id)
    return {
        "batch_id": str(batch_id),
        "batch_no": batch["batch_no"],
        "latest_revision": str(history[0].id) if history else None,
        "current": current_cost(connection, tables, batch),
        "allocated_fees": {
            field: format(amount, ".6f") for field, amount in allocated.items()
        },
        "history": [
            {
                "revision_id": str(row.id),
                "recorded_at": row.recorded_at.replace(tzinfo=UTC).isoformat(),
                "reason": row.reason,
                "before": row.change_context["before"],
                "after": row.change_context["after"],
                "affected_months": row.change_context["affected_months"],
            }
            for row in history
        ],
    }


def publish_refreshes(connection, tables, entity, revision, changes):
    months = []
    for month, shops in sorted(changes.items()):
        if shops:
            month_text = month.strftime("%Y-%m")
            months.append(month_text)
            period_id = lock_report_month(connection, tables, entity, month)
            for shop in sorted(shops, key=lambda value: value or 0):
                scope = f"store:{shop}" if shop is not None else "company"
                queue_report_refresh(
                    connection,
                    tables,
                    period_id,
                    "purchase_cost",
                    f"{revision}:{month_text}:{scope}",
                    revision,
                    scope,
                )
    return months


def mark_inventory_months(changes, pricing, history, start, now, timezone):
    last = max((month for month, shops in changes.items() if shops), default=start)
    for removal in history.removals:
        if removal.batch_id in pricing.changed:
            last = max(last, report_month(removal.effective_at, timezone))
    if any(pricing.batches[identifier].remaining for identifier in pricing.changed):
        last = max(last, report_month(now, timezone))
    month = start
    while month <= last:
        changes[month].add(None)
        month = (month + timedelta(days=32)).replace(day=1)


def lock_purchase_products(connection, tables, product_ids):
    product = tables["product"]
    versions = {}
    for identifier in sorted(product_ids):
        version = connection.scalar(
            select(product.c.input_version)
            .where(product.c.id == identifier)
            .with_for_update()
        )
        if not version:
            raise BusinessError("purchase_cost_source_requires_review")
        versions[identifier] = version
    return versions


def price_batch(batch, prices):
    total = purchase_total(batch["quantity"], *(prices[name] for name in COST_FIELDS))
    unit_cost = effective_unit_cost(total, batch["quantity"])
    if unit_cost > MAX_UNIT_COST or any(
        prices[name] > MAX_UNIT_COST for name in COST_FIELDS
    ):
        raise BusinessError("unit_cost_out_of_range", 422)
    return total, unit_cost


def apply_purchase_changes(
    connection, tables, edits, versions, revision_id, actor, request_id, now,
    *, settle_opening=False,
):
    calendar = business_calendar(connection, tables)
    entity, _, timezone = calendar
    all_changes = defaultdict(set)
    by_product = defaultdict(list)
    for edit in edits:
        if any(edit.batch[name] != edit.prices[name] for name in COST_FIELDS):
            by_product[edit.batch["product_id"]].append(edit)
    batch_table, product, fifo_revision = (
        tables[name] for name in ("inventory_batch", "product", "fifo_revision")
    )
    for product_id, items in sorted(by_product.items()):
        changes = defaultdict(set)
        for edit in items:
            changes[report_month(edit.batch["received_at"], timezone)].add(None)
        totals = {
            edit.batch["id"]: edit.total
            for edit in items
            if edit.total != Decimal(edit.before["total_cost"])
        }
        if totals:
            version = versions[product_id] + 1
            with localcontext(prec=48):
                first, through = original_checkpoint(
                    connection, tables, product_id, timezone
                )
                history = load_fifo_history(connection, tables, product_id)
                pricing = CostReplay(connection, tables, product_id, totals)
                start = min(
                    edit.batch["received_at"]
                    for edit in items
                    if edit.batch["id"] in totals
                )
                connection.execute(
                    fifo_revision.insert().values(
                        product_id=product_id,
                        rev_no=version,
                        source_key=f"purchase-cost:{revision_id}",
                        from_at=start,
                        input_version=version,
                        state="applied",
                        created_at=now,
                    )
                )
                from_at = reprice_fifo(
                    connection, tables, history, pricing, version, timezone, changes
                )
                if settle_opening:
                    for paid_at, store_id in settle_opening_estimates(
                        connection, tables, product_id,
                        {batch: pricing.batches[batch].unit_cost for batch in pricing.changed},
                    ):
                        changes[report_month(paid_at, timezone)].add(store_id)
                if from_at < start:
                    connection.execute(
                        fifo_revision.update()
                        .where(
                            fifo_revision.c.product_id == product_id,
                            fifo_revision.c.rev_no == version,
                        )
                        .values(from_at=from_at)
                    )
                write_purchase_prices(connection, batch_table, items)
                connection.execute(
                    product.update()
                    .where(product.c.id == product_id)
                    .values(input_version=version)
                )
                ProvisionRestatement(
                    connection,
                    tables,
                    product_id,
                    pricing,
                    version,
                    calendar,
                    now,
                    actor,
                    request_id,
                    changes,
                ).run(first, through)
                mark_inventory_months(
                    changes,
                    pricing,
                    history,
                    report_month(from_at, timezone),
                    now,
                    timezone,
                )
        else:
            write_purchase_prices(connection, batch_table, items)
        for month, shops in changes.items():
            all_changes[month].update(shops)
    return publish_refreshes(connection, tables, entity, revision_id, all_changes)


def write_purchase_prices(connection, batch_table, edits):
    for edit in edits:
        connection.execute(
            batch_table.update()
            .where(batch_table.c.id == edit.batch["id"])
            .values(**edit.prices, unit_cost=edit.unit_cost)
        )


def record_purchase_line(
    connection,
    tables,
    revision_id,
    edit,
    months,
    *,
    submission=None,
    legacy_values=None,
    charge_allocation=None,
):
    batch = purchase_batch(connection, tables, edit.batch["id"])
    after = current_cost(connection, tables, batch, legacy_values)
    context = {"before": edit.before, "after": after, "affected_months": months}
    if submission is not None:
        context["submission"] = submission
    if charge_allocation is not None:
        context["charge_allocation"] = charge_allocation
    connection.execute(
        tables["cost_revision_line"]
        .insert()
        .values(
            revision_id=revision_id,
            batch_id=batch["id"],
            basis_qty=batch["quantity"],
            old_amount=Decimal(edit.before["total_cost"]),
            new_amount=edit.total,
            currency=batch["currency"],
            change_context=context,
        )
    )
    return after


def revise_purchase_cost(
    connection, tables, command, actor, request_id, batch_id, *, opening=False
):
    # Only price_opening can request this path, after checking scope and locking the count.
    if not opening:
        require_cost_manager(connection, tables, actor)
        counts = tables["opening_stock"]
        if connection.scalar(
            select(counts.c.product_id).where(counts.c.batch_id == batch_id)
        ):
            raise BusinessError("opening_price_required")
    batch = purchase_batch(connection, tables, batch_id)
    versions = lock_purchase_products(connection, tables, {batch["product_id"]})
    batch = purchase_batch(connection, tables, batch_id)
    revision = tables["cost_revision"]
    request_key = f"purchase:{batch_id}:{command.request_key}"
    prices = {name: getattr(command, name) for name in COST_FIELDS}
    submission = {
        **{name: format(value, ".6f") for name, value in prices.items()},
        "reason": command.reason,
        "expected_revision": str(command.expected_revision)
        if command.expected_revision
        else None,
    }
    existing = connection.execute(
        cost_revisions(tables, batch_id).where(revision.c.request_key == request_key)
    ).one_or_none()
    if existing is not None:
        if existing.change_context["submission"] != submission:
            raise BusinessError("purchase_cost_request_conflict")
        return {
            "revision_id": str(existing.id),
            "current": existing.change_context["after"],
            "affected_months": existing.change_context["affected_months"],
            "duplicate": True,
            "changed": True,
        }
    latest = connection.scalar(
        cost_revisions(tables, batch_id)
        .with_only_columns(revision.c.id)
        .order_by(revision.c.id.desc())
        .limit(1)
    )
    if latest != command.expected_revision:
        raise BusinessError("purchase_cost_revision_conflict")
    if not opening:
        allocated = batch_allocated_fees(connection, tables, batch_id)
        if any(prices[field] < amount for field, amount in allocated.items()):
            raise BusinessError("purchase_cost_below_allocated_fee", 422)
    before = current_cost(connection, tables, batch)
    if opening:
        before["pending"] = True
    if all(batch[name] == value for name, value in prices.items()):
        return {
            "revision_id": str(latest) if latest is not None else None,
            "current": before,
            "affected_months": [],
            "duplicate": False,
            "changed": False,
        }

    edit = PurchaseCostChange(batch, prices, before, *price_batch(batch, prices))
    now = utc_now()
    revision_id = connection.execute(
        revision.insert().values(
            category=REVISION_CATEGORY,
            request_key=request_key,
            reason=command.reason,
            operator_id=actor,
            recorded_at=now,
        )
    ).inserted_primary_key[0]
    months = apply_purchase_changes(
        connection, tables, [edit], versions, revision_id, actor, request_id, now,
        settle_opening=opening,
    )
    after = record_purchase_line(
        connection, tables, revision_id, edit, months, submission=submission
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.purchase_cost.update",
        entity_type="inventory_batch",
        entity_id=batch_id,
        before_values=before,
        recorded_at=now,
        values={
            **after,
            "reason": command.reason,
            "revision_id": str(revision_id),
            "affected_months": months,
        },
    )
    return {
        "revision_id": str(revision_id),
        "current": after,
        "affected_months": months,
        "duplicate": False,
        "changed": True,
    }
