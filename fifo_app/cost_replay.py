"""Reprice FIFO money while keeping physical allocations and source documents fixed."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC

from sqlalchemy import select

from fifo_app.contracts import MAX_UNIT_COST
from fifo_app.costs import ZERO, confirmed_adjustment, return_usage
from fifo_app.fifo import (
    effective_unit_cost,
    persist_batch_balances,
    prorated_cost,
    purchase_total,
    replay,
)
from fifo_app.operations import BusinessError


@dataclass(frozen=True)
class Claim:
    row: object
    part_quantity: int
    part_start: int
    claimed: int

    def portion(self, amount):
        return prorated_cost(
            amount, self.claimed + self.row.quantity, self.part_quantity
        ) - prorated_cost(amount, self.claimed, self.part_quantity)


class CostReplay:
    def __init__(self, connection, tables, product_id, totals):
        self.totals = totals
        self.batches = {}
        detail, component, order = (
            tables[name]
            for name in ("sale_cost_detail", "sales_component", "sales_order")
        )
        self.details = defaultdict(dict)
        for row in connection.execute(
            select(detail, order.c.store_id)
            .join(component, component.c.id == detail.c.component_id)
            .join(order, order.c.id == component.c.order_id)
            .where(detail.c.product_id == product_id, detail.c.valid_to_rev.is_(None))
            .order_by(detail.c.component_id, detail.c.issue_seq)
        ):
            self.details[row.component_id][row.batch_id] = row
        self.returns, self.cancellations = read_claims(connection, tables, product_id)
        line, adjustment = (
            tables["inventory_adjustment_line"],
            tables["inventory_adjustment"],
        )
        self.linked_gains = dict(
            connection.execute(
                select(line.c.batch_id, line.c.source_batch_id)
                .join(adjustment, adjustment.c.id == line.c.adjustment_id)
                .where(
                    line.c.product_id == product_id,
                    line.c.qty_delta > 0,
                    line.c.source_batch_id.is_not(None),
                    adjustment.c.kind.in_(("count_delta", "adjustment_in")),
                    confirmed_adjustment(adjustment),
                )
            )
            .tuples()
            .all()
        )
        self.changed = set(totals)
        self.return_batches = {}
        self.cancel_costs = {}
        self.revised_cancels = {}

    def claim_cost(self, sale, claim):
        row = claim.row
        original = self.details[row.component_id][row.origin_batch_id]
        allocated = next(
            (item for item in sale.allocations if item.batch_id == row.origin_batch_id),
            None,
        )
        if allocated is None or allocated.quantity != original.quantity:
            raise BusinessError("purchase_cost_source_requires_review")
        part_cost = prorated_cost(
            allocated.cost_amount,
            claim.part_start + claim.part_quantity,
            allocated.quantity,
        ) - prorated_cost(allocated.cost_amount, claim.part_start, allocated.quantity)
        return claim.portion(part_cost), allocated.unit_cost

    def receive(self, batch, sales):
        value = batch.total
        claims = self.returns.get(batch.id, ())
        gain_source = self.linked_gains.get(batch.id)
        if batch.id in self.totals:
            value = self.totals[batch.id]
        elif claims and any(
            claim.row.origin_batch_id in self.changed for claim in claims
        ):
            if sum(claim.row.quantity for claim in claims) != batch.quantity:
                raise BusinessError("purchase_cost_source_requires_review")
            amounts = [
                (claim, *self.claim_cost(sales[claim.row.component_id], claim))
                for claim in claims
            ]
            self.return_batches[batch.id] = amounts
            value = sum((cost for _, cost, _ in amounts), ZERO)
            self.changed.add(batch.id)
        elif gain_source in self.changed:
            if gain_source not in self.batches:
                raise BusinessError("purchase_cost_source_requires_review")
            value = purchase_total(
                batch.quantity, self.batches[gain_source].unit_cost, ZERO, ZERO
            )
            self.changed.add(batch.id)
        if batch.id in self.changed:
            batch.total = value
            batch.unit_cost = effective_unit_cost(value, batch.quantity)
            if batch.unit_cost > MAX_UNIT_COST:
                raise BusinessError("unit_cost_out_of_range", 422)
        self.batches[batch.id] = batch

    def cancel(self, cancellation, sale):
        if cancellation.batch_id not in self.changed:
            return cancellation.cost
        claim = self.cancellations[cancellation.source_id]
        amount, unit_cost = self.claim_cost(sale, claim)
        self.cancel_costs[cancellation.source_id] = (claim, amount, unit_cost)
        return amount


def read_claims(connection, tables, product_id):
    detail, part, adjustment, returned, line, cancelled = (
        tables[name]
        for name in (
            "sale_cost_detail",
            "issue_part",
            "inventory_adjustment",
            "return_source",
            "inventory_adjustment_line",
            "cancel_source",
        )
    )
    offsets, quantities = {}, defaultdict(int)
    for row in connection.execute(
        select(part.c.id, part.c.cost_detail_id, part.c.quantity)
        .join(detail, detail.c.id == part.c.cost_detail_id)
        .where(detail.c.product_id == product_id, detail.c.valid_to_rev.is_(None))
        .order_by(part.c.cost_detail_id, part.c.part_no)
    ):
        offsets[row.id] = (quantities[row.cost_detail_id], row.quantity)
        quantities[row.cost_detail_id] += row.quantity
    returns = connection.execute(
        select(
            returned.c.id,
            returned.c.component_id,
            returned.c.origin_batch_id,
            returned.c.batch_id,
            returned.c.quantity,
            returned.c.issue_part_id,
            returned.c.adjustment_line_id,
            adjustment.c.id.label("adjustment_id"),
            adjustment.c.confirmed_at,
        )
        .join(line, line.c.id == returned.c.adjustment_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(
            returned.c.product_id == product_id,
            returned.c.issue_part_id.is_not(None),
            confirmed_adjustment(adjustment),
        )
    ).all()
    cancellations = connection.execute(
        select(
            cancelled.c.id,
            cancelled.c.component_id,
            cancelled.c.batch_id.label("origin_batch_id"),
            cancelled.c.batch_id,
            cancelled.c.quantity,
            cancelled.c.issue_part_id,
            cancelled.c.adjustment_line_id,
            cancelled.c.adjustment_id,
            adjustment.c.confirmed_at,
        )
        .join(adjustment, adjustment.c.id == cancelled.c.adjustment_id)
        .where(
            cancelled.c.product_id == product_id,
            cancelled.c.issue_part_id.is_not(None),
            cancelled.c.valid_to_rev.is_(None),
            confirmed_adjustment(adjustment),
        )
    ).all()
    events = sorted(
        [*((row, True) for row in returns), *((row, False) for row in cancellations)],
        key=lambda entry: (entry[0].confirmed_at, entry[0].adjustment_id, entry[0].id),
    )
    by_batch, by_cancel = defaultdict(list), {}
    consumed = Counter()
    for row, is_return in events:
        if row.issue_part_id not in offsets:
            raise BusinessError("purchase_cost_source_requires_review")
        start, quantity = offsets[row.issue_part_id]
        claim = Claim(row, quantity, start, consumed[row.issue_part_id])
        consumed[row.issue_part_id] += row.quantity
        if consumed[row.issue_part_id] > quantity:
            raise BusinessError("purchase_cost_source_requires_review")
        if is_return:
            by_batch[row.batch_id].append(claim)
        else:
            by_cancel[row.id] = claim
    return by_batch, by_cancel


def reprice_fifo(connection, tables, history, pricing, version, timezone, changes):
    replay(
        history.batches,
        history.sales,
        history.removals,
        history.cancellations,
        restatement=pricing,
    )
    if any(batch.remaining != batch.old_remaining for batch in history.batches):
        raise BusinessError("purchase_cost_source_requires_review")
    details, parts = tables["sale_cost_detail"], tables["issue_part"]
    affected_sales = {}
    for sale in history.sales:
        previous = pricing.details[sale.component_id]
        if len(previous) != len(sale.allocations):
            raise BusinessError("purchase_cost_source_requires_review")
        for seq, (old, priced) in enumerate(
            zip(previous.values(), sale.allocations, strict=True), start=1
        ):
            if (
                old.batch_id,
                old.quantity,
                old.matched_at,
                old.shortage_id is not None,
                old.issue_seq,
            ) != (
                priced.batch_id,
                priced.quantity,
                priced.matched_at,
                priced.from_shortage,
                seq,
            ):
                raise BusinessError("purchase_cost_source_requires_review")
            if (old.unit_cost, old.cost_amount) == (
                priced.unit_cost,
                priced.cost_amount,
            ):
                continue
            if priced.batch_id not in pricing.changed:
                raise BusinessError("purchase_cost_source_requires_review")
            values = {
                column.name: old._mapping[column.name]
                for column in details.c
                if column.name != "id"
            }
            identifier = connection.execute(
                details.insert().values(
                    **{
                        **values,
                        "unit_cost": priced.unit_cost,
                        "cost_amount": priced.cost_amount,
                        "valid_from_rev": version,
                    }
                )
            ).inserted_primary_key[0]
            connection.execute(
                parts.update()
                .where(parts.c.cost_detail_id == old.id)
                .values(cost_detail_id=identifier)
            )
            connection.execute(
                details.update()
                .where(details.c.id == old.id)
                .values(valid_to_rev=version)
            )
            changes[report_month(old.issued_at, timezone)].add(old.store_id)
            affected_sales[sale.component_id] = sale

    batch_table, line = tables["inventory_batch"], tables["inventory_adjustment_line"]
    for identifier in pricing.changed:
        unit_cost = pricing.batches[identifier].unit_cost
        connection.execute(
            batch_table.update()
            .where(batch_table.c.id == identifier)
            .values(unit_cost=unit_cost)
        )
        connection.execute(
            line.update()
            .where(line.c.batch_id == identifier)
            .values(unit_cost=unit_cost)
        )
    persist_batch_balances(connection, batch_table, history.batches)
    replace_claim_costs(connection, tables, pricing, version, timezone, changes)
    for component, used in return_usage(
        connection, tables, set(affected_sales)
    ).items():
        if used.has_ungrouped:
            sale = affected_sales[component]
            allocations = {item.batch_id: item.cost_amount for item in sale.allocations}
            if any(
                cost > allocations.get(batch, ZERO)
                for batch, cost in used.batch_amount.items()
            ) or (
                sum(item.quantity for item in sale.allocations) == sale.units
                and used.amount > sum(allocations.values(), ZERO)
            ):
                raise BusinessError("purchase_cost_manual_return_requires_review")
    return min(
        [
            *(pricing.batches[batch].received_at for batch in pricing.totals),
            *(sale.paid_at for sale in affected_sales.values()),
        ]
    )


def replace_claim_costs(connection, tables, pricing, version, timezone, changes):
    returned, cancelled = tables["return_source"], tables["cancel_source"]
    for identifier, amounts in pricing.return_batches.items():
        for claim, cost, unit_cost in amounts:
            row = claim.row
            connection.execute(
                returned.update()
                .where(returned.c.id == row.id)
                .values(
                    reversed_cost=cost,
                    unit_cost=unit_cost,
                    cost_revision=version,
                )
            )
            store = pricing.details[row.component_id][row.origin_batch_id].store_id
            changes[
                report_month(pricing.batches[identifier].received_at, timezone)
            ].add(store)
    revised = {}
    for source_id, (claim, cost, unit_cost) in pricing.cancel_costs.items():
        old = (
            connection.execute(select(cancelled).where(cancelled.c.id == source_id))
            .mappings()
            .one()
        )
        payload = {key: value for key, value in old.items() if key != "id"}
        connection.execute(
            cancelled.update()
            .where(cancelled.c.id == source_id)
            .values(valid_to_rev=version)
        )
        identifier = connection.execute(
            cancelled.insert().values(
                **{
                    **payload,
                    "cost_amount": cost,
                    "unit_cost": unit_cost,
                    "cost_revision": version,
                    "valid_from_rev": version,
                    "provision_layers": None,
                }
            )
        ).inserted_primary_key[0]
        revised[identifier] = claim
        store = pricing.details[claim.row.component_id][
            claim.row.origin_batch_id
        ].store_id
        changes[report_month(claim.row.confirmed_at, timezone)].add(store)
    pricing.revised_cancels = revised


def report_month(timestamp, timezone):
    return timestamp.replace(tzinfo=UTC).astimezone(timezone).date().replace(day=1)
