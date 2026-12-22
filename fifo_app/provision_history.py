"""Physical batch events used by the daily provision ledger."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import and_, func, select

from fifo_app.cancel_provision import business_day
from fifo_app.costs import ZERO, confirmed_adjustment
from fifo_app.fifo import load_fifo_history
from fifo_app.provision_values import ProvisionLayer, provision_layers, unpack_layers


@dataclass(frozen=True)
class ProvisionEvent:
    at: datetime
    kind: str
    batch_id: int
    source_id: int
    quantity: int
    layers: tuple[ProvisionLayer, ...] = ()
    issue_part_id: int | None = None
    matched_at: datetime | None = None


def inventory_digest(days, through):
    digest = sha256()
    for day in sorted(days):
        if day > through:
            break
        for event in days[day]:
            digest.update(repr(event).encode() + b"\n")
    return digest.hexdigest()


def cancellation_balances(connection, tables, product_id, cutoff):
    cancel, adjustment, part, detail, movement = (
        tables[name]
        for name in (
            "cancel_source",
            "inventory_adjustment",
            "issue_part",
            "sale_cost_detail",
            "provision_movement",
        )
    )
    restored = dict(
        connection.execute(
            select(movement.c.cancel_source_id, func.sum(movement.c.amount))
            .where(
                movement.c.product_id == product_id,
                movement.c.cancel_source_id.is_not(None),
                movement.c.valid_to_rev.is_(None),
                movement.c.movement_type.in_(("cancel_restore", "accrual")),
            )
            .group_by(movement.c.cancel_source_id)
        )
        .tuples()
        .all()
    )
    return connection.execute(
        select(
            cancel.c.id,
            cancel.c.batch_id,
            cancel.c.quantity,
            cancel.c.cost_amount,
            cancel.c.provision_layers,
            cancel.c.issue_part_id,
            adjustment.c.confirmed_at,
            detail.c.matched_at,
        )
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .join(part, part.c.id == cancel.c.issue_part_id)
        .join(detail, detail.c.id == part.c.cost_detail_id)
        .where(
            cancel.c.product_id == product_id,
            cancel.c.valid_to_rev.is_(None),
            adjustment.c.kind == "unshipped_cancel",
            confirmed_adjustment(adjustment),
            adjustment.c.confirmed_at < cutoff,
        )
        .order_by(adjustment.c.confirmed_at, adjustment.c.id, cancel.c.id)
    ).all(), restored


def physical_history(connection, tables, product_id, cutoff, timezone):
    history = load_fifo_history(connection, tables, product_id)
    batch, movement = tables["inventory_batch"], tables["provision_movement"]
    receipt_days = {
        row.id: (business_day(row.received_at, timezone), row.prior_stock_days)
        for row in connection.execute(
            select(batch.c.id, batch.c.received_at, batch.c.prior_stock_days).where(
                batch.c.product_id == product_id,
                batch.c.voided_at.is_(None),
                batch.c.received_at < cutoff,
            )
        )
    }
    return_values = dict(
        connection.execute(
            select(movement.c.batch_id, func.sum(movement.c.amount))
            .where(
                movement.c.product_id == product_id,
                movement.c.movement_type == "return_restore",
                movement.c.valid_to_rev.is_(None),
            )
            .group_by(movement.c.batch_id)
        )
        .tuples()
        .all()
    )
    batches = {item.id: item for item in history.batches if item.id in receipt_days}
    events = [
        ProvisionEvent(
            item.received_at,
            "receipt",
            item.id,
            item.id,
            item.quantity,
            tuple(
                provision_layers(
                    item.quantity,
                    item.total,
                    return_values.get(item.id, ZERO),
                )
            ),
        )
        for item in batches.values()
    ]
    detail, component, line, order = (
        tables[name]
        for name in (
            "sale_cost_detail",
            "sales_component",
            "sales_order_line",
            "sales_order",
        )
    )
    for row in connection.execute(
        select(
            detail.c.id,
            detail.c.batch_id,
            detail.c.quantity,
            detail.c.matched_at,
            detail.c.shortage_id,
        )
        .join(component, component.c.id == detail.c.component_id)
        .join(line, line.c.id == component.c.line_id)
        .join(order, order.c.id == component.c.order_id)
        .where(
            detail.c.product_id == product_id,
            detail.c.valid_to_rev.is_(None),
            detail.c.matched_at < cutoff,
        )
        .order_by(
            detail.c.matched_at,
            detail.c.issued_at,
            order.c.source_account_id,
            order.c.external_order_no,
            line.c.source_line_key,
            component.c.component_role,
            detail.c.issue_seq,
        )
    ):
        events.append(
            ProvisionEvent(
                row.matched_at,
                "shortage" if row.shortage_id else "sale",
                row.batch_id,
                row.id,
                row.quantity,
            )
        )
    events.extend(
        ProvisionEvent(
            item.effective_at,
            "adjustment",
            item.batch_id,
            item.movement_id,
            item.quantity,
        )
        for item in history.removals
        if item.quantity and item.effective_at < cutoff
    )
    cancelled, recorded = cancellation_balances(connection, tables, product_id, cutoff)
    for item in cancelled:
        layers = (
            unpack_layers(item.provision_layers)
            if item.provision_layers
            else provision_layers(
                item.quantity,
                item.cost_amount,
                recorded.get(item.id, ZERO),
            )
        )
        events.append(
            ProvisionEvent(
                item.confirmed_at,
                "cancel",
                item.batch_id,
                item.id,
                item.quantity,
                tuple(layers),
                item.issue_part_id,
                item.matched_at,
            )
        )
    priority = {"receipt": 0, "shortage": 1, "sale": 2, "adjustment": 3, "cancel": 4}
    events.sort(key=lambda event: (event.at, priority[event.kind]))
    days = defaultdict(list)
    for event in events:
        days[business_day(event.at, timezone)].append(event)
    batch_order = sorted(
        batches, key=lambda key: (batches[key].received_at, key), reverse=True
    )
    return days, receipt_days, batch_order


def accrued_share_balances(connection, tables, product_id):
    movement, share = tables["provision_movement"], tables["provision_share"]
    return defaultdict(
        Decimal,
        {
            (row.allocation_id, "accrual"): row.amount
            for row in connection.execute(
                select(share.c.allocation_id, func.sum(share.c.amount).label("amount"))
                .join(
                    movement,
                    and_(
                        movement.c.id == share.c.movement_id,
                        movement.c.batch_id == share.c.batch_id,
                    ),
                )
                .where(
                    share.c.superseded_by_allocation_id.is_(None),
                    movement.c.product_id == product_id,
                    movement.c.movement_type == "accrual",
                    movement.c.source_key.like("daily:accrual:%"),
                    movement.c.valid_to_rev.is_(None),
                )
                .group_by(share.c.allocation_id)
            )
        },
    )
