from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from heapq import heappop, heappush, merge

from sqlalchemy import and_, bindparam, case, func, or_, select
from sqlalchemy.engine import Connection

from fifo_app.contracts import MONEY_STEP
from fifo_app.costs import confirmed_adjustment
from fifo_app.database import Tables
from fifo_app.operations import BusinessError


def purchase_total(
    quantity: int, purchase_price: Decimal, shipping_cost: Decimal, other_cost: Decimal
) -> Decimal:
    with localcontext(prec=48):
        return (quantity * purchase_price + shipping_cost + other_cost).quantize(
            MONEY_STEP
        )


def effective_unit_cost(total: Decimal, quantity: int) -> Decimal:
    return prorated_cost(total, 1, quantity)


def prorated_cost(total: Decimal, units: int, quantity: int) -> Decimal:
    with localcontext(prec=48):
        return (total * units / quantity).quantize(MONEY_STEP, rounding=ROUND_HALF_UP)


@dataclass
class Batch:
    id: int
    received_at: datetime
    quantity: int
    old_remaining: int
    total: Decimal
    unit_cost: Decimal
    receipt_type: str = "purchase"
    used: int = 0
    recognized_cost: Decimal = Decimal(0)
    restored_basis_qty: int = 0
    restored_basis_cost: Decimal = Decimal(0)
    old_remaining_cost: Decimal | None = None

    @property
    def remaining(self) -> int:
        return self.quantity - self.used

    @property
    def remaining_cost(self) -> Decimal:
        with localcontext(prec=48):
            return self.total - self.recognized_cost

    def consume(self, quantity: int) -> Decimal:
        self.used += quantity
        with localcontext(prec=48):
            if self.restored_basis_qty:
                cumulative = (
                    self.total
                    - self.restored_basis_cost
                    + prorated_cost(
                        self.restored_basis_cost,
                        self.restored_basis_qty - self.remaining,
                        self.restored_basis_qty,
                    )
                )
            else:
                cumulative = prorated_cost(self.total, self.used, self.quantity)
            amount = cumulative - self.recognized_cost
        self.recognized_cost = cumulative
        return amount

    def restore(self, quantity: int, cost: Decimal) -> None:
        if quantity > self.used or not 0 <= cost <= self.recognized_cost:
            raise BusinessError("fifo_cancel_source_requires_review")
        with localcontext(prec=48):
            self.used -= quantity
            self.recognized_cost -= cost
            self.restored_basis_qty = self.remaining
            self.restored_basis_cost = self.total - self.recognized_cost


@dataclass(frozen=True)
class Allocation:
    batch_id: int
    quantity: int
    unit_cost: Decimal
    cost_amount: Decimal
    matched_at: datetime
    from_shortage: bool

    def signature(self) -> tuple:
        return (
            self.batch_id,
            self.quantity,
            self.unit_cost,
            self.cost_amount,
            self.matched_at,
            self.from_shortage,
        )


@dataclass
class Sale:
    component_id: int
    paid_at: datetime
    units: int
    unmatched: int = field(init=False)
    initial_shortage: int = 0
    estimate: Batch | None = None
    allocations: list[Allocation] = field(default_factory=list)
    restored_by_batch: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    estimated_basis: tuple[int, Decimal] | None = None

    def __post_init__(self) -> None:
        self.unmatched = self.units

    def allocate(self, batch: Batch, *, from_shortage: bool) -> None:
        count = min(self.unmatched, batch.remaining)
        amount = batch.consume(count)
        self.unmatched -= count
        self.allocations.append(
            Allocation(
                batch.id,
                count,
                batch.unit_cost,
                amount,
                max(self.paid_at, batch.received_at),
                from_shortage,
            )
        )

    def shortage_signature(self) -> tuple | None:
        if not self.initial_shortage:
            return None
        estimate = self.estimate
        return (
            self.initial_shortage,
            estimate.id if estimate else None,
            self.estimate_unit_cost(),
        )

    def estimate_unit_cost(self) -> Decimal | None:
        if self.estimate is None:
            return None
        if (
            self.estimated_basis is not None
            and self.estimate.id == self.estimated_basis[0]
        ):
            return self.estimated_basis[1]
        return self.estimate.unit_cost


@dataclass(frozen=True)
class BatchRemoval:
    batch_id: int
    quantity: int
    effective_at: datetime
    movement_id: int
    adjustment_id: int
    unit_cost: Decimal
    currency: str


@dataclass(frozen=True)
class Cancellation:
    component_id: int
    quantity: int
    confirmed_at: datetime
    batch_id: int | None
    cost: Decimal | None
    source_id: int


@dataclass
class FifoHistory:
    batches: list[Batch]
    sales: list[Sale]
    removals: list[BatchRemoval]
    cancellations: list[Cancellation]

    def preview(self, cutoff: datetime, *, exclude=(), releases=None):
        batches = [
            replace(batch) for batch in self.batches if batch.received_at < cutoff
        ]
        sales = [
            Sale(sale.component_id, sale.paid_at, sale.units)
            for sale in self.sales
            if sale.paid_at < cutoff and sale.component_id not in exclude
        ]
        releases = releases or {}
        removals = [
            replace(item, quantity=item.quantity - releases.get(item.movement_id, 0))
            for item in self.removals
            if item.effective_at < cutoff
        ]
        cancellations = [
            item
            for item in self.cancellations
            if item.confirmed_at < cutoff and item.component_id not in exclude
        ]
        replay(batches, sales, removals, cancellations)
        return (
            {batch.id: batch.remaining for batch in batches if batch.remaining},
            sum(sale.unmatched for sale in sales),
            sales,
        )


def replay(
    batches: list[Batch],
    sales: list[Sale],
    removals: list[BatchRemoval],
    cancellations: list[Cancellation],
    *,
    restatement=None,
) -> None:
    in_stock: list[tuple[datetime, int]] = []
    queued: set[int] = set()
    open_sales: deque[Sale] = deque()
    arrived: dict[int, Batch] = {}
    sold = {sale.component_id: sale for sale in sales}
    last_receipt = None
    receipts = ((batch.received_at, 0, batch) for batch in batches)
    payments = ((sale.paid_at, 1, sale) for sale in sales)
    adjustments = ((removal.effective_at, 2, removal) for removal in removals)
    restorations = ((item.confirmed_at, 3, item) for item in cancellations)

    for _, _, event in merge(
        receipts, payments, adjustments, restorations, key=lambda item: item[:2]
    ):
        if isinstance(event, Batch):
            if restatement is not None:
                restatement.receive(event, sold)
            arrived[event.id] = event
            if event.receipt_type in {"purchase", "return"}:
                last_receipt = event
            while event.receipt_type == "purchase" and event.remaining and open_sales:
                sale = open_sales[0]
                if sale.unmatched:
                    sale.allocate(event, from_shortage=True)
                if not sale.unmatched:
                    open_sales.popleft()
            if event.remaining:
                heappush(in_stock, (event.received_at, event.id))
                queued.add(event.id)
        elif isinstance(event, BatchRemoval):
            if event.quantity == 0:
                continue
            batch = arrived.get(event.batch_id)
            if batch is None or not 0 <= event.quantity <= batch.remaining:
                raise BusinessError("fifo_adjustment_requires_review")
            batch.consume(event.quantity)
        elif isinstance(event, Cancellation):
            sale = sold.get(event.component_id)
            if sale is None:
                raise BusinessError("fifo_cancel_source_requires_review")
            if event.batch_id is None:
                if sale.unmatched < event.quantity or not sale.initial_shortage:
                    raise BusinessError("fifo_cancel_source_requires_review")
                sale.unmatched -= event.quantity
                continue
            batch = arrived.get(event.batch_id)
            issued = sum(
                item.quantity
                for item in sale.allocations
                if item.batch_id == event.batch_id
            )
            previous = sale.restored_by_batch[event.batch_id]
            if (
                batch is None
                or event.cost is None
                or previous + event.quantity > issued
            ):
                raise BusinessError("fifo_cancel_source_requires_review")
            cost = (
                restatement.cancel(event, sale)
                if restatement is not None
                else event.cost
            )
            batch.restore(event.quantity, cost)
            sale.restored_by_batch[batch.id] += event.quantity
            if batch.id not in queued:
                heappush(in_stock, (batch.received_at, batch.id))
                queued.add(batch.id)
        else:
            while event.unmatched and in_stock:
                batch = arrived[in_stock[0][1]]
                if batch.remaining:
                    event.allocate(batch, from_shortage=False)
                if not batch.remaining:
                    heappop(in_stock)
                    queued.remove(batch.id)
            if event.unmatched:
                event.initial_shortage = event.unmatched
                event.estimate = last_receipt
                open_sales.append(event)


def adjustment_removal_facts(tables: Tables, product_id: int | None = None):
    movement = tables["stock_movement"]
    line = tables["inventory_adjustment_line"]
    adjustment = tables["inventory_adjustment"]
    released = (
        select(movement.c.reverses_id, func.sum(movement.c.qty_delta).label("quantity"))
        .join(line, line.c.id == movement.c.source_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(
            movement.c.source_type == "inventory_adjustment_line",
            movement.c.action == "count_correction",
            movement.c.reverses_id.is_not(None),
            adjustment.c.kind == "count_correction",
            confirmed_adjustment(adjustment),
        )
        .group_by(movement.c.reverses_id)
    )
    if product_id is not None:
        released = released.where(movement.c.product_id == product_id)
    correction = released.subquery()
    query = (
        select(
            line.c.batch_id,
            (-movement.c.qty_delta - func.coalesce(correction.c.quantity, 0)).label(
                "quantity"
            ),
            movement.c.effective_at,
            movement.c.id.label("movement_id"),
            line.c.adjustment_id,
            line.c.unit_cost,
            line.c.currency,
        )
        .join(line, line.c.id == movement.c.source_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .outerjoin(correction, correction.c.reverses_id == movement.c.id)
        .where(
            movement.c.source_type == "inventory_adjustment_line",
            movement.c.action.in_(("count_loss", "adjustment_out")),
            confirmed_adjustment(adjustment),
        )
    )
    return (
        query.where(movement.c.product_id == product_id)
        if product_id is not None
        else query
    )


def adjustment_removals(
    connection: Connection, tables: Tables, product_id: int
) -> list[BatchRemoval]:
    facts = adjustment_removal_facts(tables, product_id).subquery()
    return [
        BatchRemoval(
            row.batch_id,
            int(row.quantity),
            row.effective_at,
            row.movement_id,
            row.adjustment_id,
            row.unit_cost,
            row.currency,
        )
        for row in connection.execute(
            select(facts).order_by(facts.c.effective_at, facts.c.movement_id)
        )
    ]


def return_batch_costs(connection: Connection, tables: Tables, product_id: int) -> dict:
    source, line = tables["return_source"], tables["inventory_adjustment_line"]
    adjustment = tables["inventory_adjustment"]
    return dict(
        connection.execute(
            select(source.c.batch_id, func.sum(source.c.reversed_cost))
            .join(line, line.c.id == source.c.adjustment_line_id)
            .join(adjustment, adjustment.c.id == line.c.adjustment_id)
            .where(line.c.product_id == product_id, confirmed_adjustment(adjustment))
            .group_by(source.c.batch_id)
        )
        .tuples()
        .all()
    )


def allocation_signature(row) -> tuple:
    return (
        row.batch_id,
        row.quantity,
        row.unit_cost,
        row.cost_amount,
        row.matched_at,
        row.shortage_id is not None,
    )


def retain_confirmed_sources(
    connection: Connection,
    tables: Tables,
    changed: list[Sale],
    *,
    restate_provision=False,
) -> dict[int, tuple[int, int | None]]:
    source, line = tables["return_source"], tables["inventory_adjustment_line"]
    adjustment, cancel = tables["inventory_adjustment"], tables["cancel_source"]
    component_ids = [sale.component_id for sale in changed]
    returned = set(
        connection.scalars(
            select(source.c.component_id)
            .distinct()
            .join(line, line.c.id == source.c.adjustment_line_id)
            .join(adjustment, adjustment.c.id == line.c.adjustment_id)
            .where(
                source.c.component_id.in_(component_ids),
                source.c.issue_part_id.is_not(None),
                confirmed_adjustment(adjustment),
            )
        )
    )
    cancelled = set(
        connection.scalars(
            select(cancel.c.component_id)
            .distinct()
            .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
            .where(
                cancel.c.component_id.in_(component_ids),
                cancel.c.valid_to_rev.is_(None),
                confirmed_adjustment(adjustment),
            )
        )
    )
    detail, shortage = tables["sale_cost_detail"], tables["stock_shortage"]
    part, provision = tables["issue_part"], tables["provision_movement"]
    provisioned = (
        set()
        if restate_provision
        else set(
            connection.scalars(
                select(part.c.component_id)
                .distinct()
                .join(detail, detail.c.id == part.c.cost_detail_id)
                .join(provision, provision.c.id == part.c.movement_id)
                .where(
                    part.c.component_id.in_(component_ids),
                    detail.c.valid_to_rev.is_(None),
                    provision.c.valid_to_rev.is_(None),
                    provision.c.source_key.like("daily:sale:%"),
                ),
            )
        )
    )
    used = returned | cancelled | provisioned
    if not used:
        return {}
    allocations = defaultdict(list)
    paid_times = {}
    for row in connection.execute(
        select(detail)
        .where(detail.c.component_id.in_(used), detail.c.valid_to_rev.is_(None))
        .order_by(detail.c.component_id, detail.c.issue_seq)
    ):
        allocations[row.component_id].append(allocation_signature(row))
        paid_times[row.component_id] = row.issued_at
    shortages = {
        row.component_id: row
        for row in connection.execute(
            select(shortage).where(
                shortage.c.component_id.in_(used), shortage.c.valid_to_rev.is_(None)
            )
        )
    }
    retained = {}
    for sale in changed:
        if sale.component_id not in used:
            continue
        current = allocations[sale.component_id]
        open_shortage = shortages.get(sale.component_id)
        shortage_signature = (
            (
                open_shortage.initial_qty,
                open_shortage.estimate_batch_id,
                open_shortage.estimate_unit_cost,
            )
            if open_shortage
            else None
        )
        new_prefix = [item.signature() for item in sale.allocations[: len(current)]]
        if (
            new_prefix != current
            or sale.shortage_signature() != shortage_signature
            or sale.paid_at != paid_times.get(sale.component_id, sale.paid_at)
            or (open_shortage is not None and sale.paid_at != open_shortage.paid_at)
        ):
            raise BusinessError(
                "fifo_cancel_source_requires_review"
                if sale.component_id in cancelled
                else "fifo_return_source_requires_review"
                if sale.component_id in returned
                else "fifo_provision_source_requires_review"
            )
        # Later purchases can append matches without replacing any confirmed source rows.
        retained[sale.component_id] = (
            len(current),
            open_shortage.id if open_shortage else None,
        )
    return retained


def active_cancellations(connection: Connection, tables: Tables, product_id: int):
    cancel, adjustment = tables["cancel_source"], tables["inventory_adjustment"]
    return [
        Cancellation(*row)
        for row in connection.execute(
            select(
                cancel.c.component_id,
                cancel.c.quantity,
                adjustment.c.confirmed_at,
                cancel.c.batch_id,
                cancel.c.cost_amount,
                cancel.c.id,
            )
            .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
            .where(
                cancel.c.product_id == product_id,
                cancel.c.valid_to_rev.is_(None),
                adjustment.c.kind == "unshipped_cancel",
                confirmed_adjustment(adjustment),
            )
            .order_by(adjustment.c.confirmed_at, adjustment.c.id, cancel.c.id)
        )
    ]


def load_fifo_history(
    connection: Connection, tables: Tables, product_id: int
) -> FifoHistory:
    batch_table = tables["inventory_batch"]
    movement = tables["stock_movement"]
    component = tables["sales_component"]
    line = tables["sales_order_line"]
    order = tables["sales_order"]

    batch_rows = (
        connection.execute(
            select(batch_table)
            .where(
                batch_table.c.product_id == product_id,
                batch_table.c.voided_at.is_(None),
            )
            .order_by(batch_table.c.received_at, batch_table.c.id)
        )
        .mappings()
        .all()
    )
    returned = (
        return_batch_costs(connection, tables, product_id)
        if any(row["receipt_type"] == "return" for row in batch_rows)
        else {}
    )
    batches = [
        Batch(
            row["id"],
            row["received_at"],
            row["quantity"],
            row["remaining_qty"],
            returned[row["id"]]
            if returned.get(row["id"]) is not None
            else purchase_total(
                row["quantity"],
                row["purchase_price"]
                if row["purchase_price"] is not None
                else row["unit_cost"],
                row["shipping_cost"],
                row["other_cost"],
            ),
            row["unit_cost"],
            receipt_type=row["receipt_type"],
            old_remaining_cost=row["remaining_cost"],
        )
        for row in batch_rows
    ]
    paid_at = case(
        (
            order.c.stock_revision_no == component.c.revision_no,
            func.coalesce(order.c.logistics_at, order.c.paid_at),
        ),
        else_=movement.c.effective_at,
    )
    sale_rows = connection.execute(
        select(component.c.id, paid_at.label("paid_at"), component.c.units)
        .select_from(
            component.join(line, line.c.id == component.c.line_id)
            .join(order, order.c.id == component.c.order_id)
            .outerjoin(
                movement,
                and_(
                    order.c.stock_revision_no.is_(None),
                    movement.c.source_line_id == component.c.id,
                    movement.c.product_id == component.c.product_id,
                    movement.c.source_type == "sales_component",
                    movement.c.action == "sale",
                ),
            )
        )
        .where(
            component.c.product_id == product_id,
            or_(
                component.c.revision_no == order.c.stock_revision_no,
                movement.c.id.is_not(None),
            ),
        )
        .order_by(
            paid_at,
            order.c.source_account_id,
            order.c.external_order_no,
            line.c.source_line_key,
            component.c.component_role,
        )
    )
    sales = [Sale(row.id, row.paid_at, row.units) for row in sale_rows]
    shortage = tables["stock_shortage"]
    estimates = {
        row.component_id: (row.estimate_batch_id, row.estimate_unit_cost)
        for row in connection.execute(
            select(
                shortage.c.component_id,
                shortage.c.estimate_batch_id,
                shortage.c.estimate_unit_cost,
            ).where(
                shortage.c.product_id == product_id,
                shortage.c.valid_to_rev.is_(None),
                shortage.c.estimate_batch_id.is_not(None),
                shortage.c.estimate_unit_cost.is_not(None),
            )
        )
    }
    for sale in sales:
        sale.estimated_basis = estimates.get(sale.component_id)
    return FifoHistory(
        batches,
        sales,
        adjustment_removals(connection, tables, product_id),
        active_cancellations(connection, tables, product_id),
    )


def rebuild_product_fifo(
    connection: Connection,
    tables: Tables,
    *,
    product_id: int,
    old_version: int,
    source_key: str,
    effective_at: datetime,
    recorded_at: datetime,
    record_sources=None,
    restate_provision=False,
) -> list[int]:
    """Replay inventory events under the product row lock."""
    batch_table = tables["inventory_batch"]
    revision = tables["fifo_revision"]
    version = old_version + 1
    revision_values = {
        "product_id": product_id,
        "rev_no": version,
        "source_key": source_key,
        "from_at": effective_at,
        "input_version": version,
        "state": "applied",
        "created_at": recorded_at,
    }
    if record_sources is not None:
        connection.execute(revision.insert().values(**revision_values))
        record_sources(version)
    history = load_fifo_history(connection, tables, product_id)
    batches, sales = history.batches, history.sales
    replay(batches, sales, history.removals, history.cancellations)

    changed = changed_allocations(connection, tables, product_id, sales)
    retained = (
        retain_confirmed_sources(
            connection, tables, changed, restate_provision=restate_provision
        )
        if changed
        else {}
    )
    from_at = min([effective_at, *(sale.paid_at for sale in changed)])
    if record_sources is None:
        connection.execute(
            revision.insert().values(**{**revision_values, "from_at": from_at})
        )
    elif from_at != effective_at:
        connection.execute(
            revision.update()
            .where(revision.c.product_id == product_id, revision.c.rev_no == version)
            .values(from_at=from_at)
        )
    persist_batch_balances(connection, batch_table, batches)
    if changed:
        persist_changed_allocations(
            connection, tables, product_id, version, changed, recorded_at, retained
        )
    product = tables["product"]
    connection.execute(
        product.update().where(product.c.id == product_id).values(input_version=version)
    )
    return [sale.component_id for sale in changed]


def persist_batch_balances(connection, batch_table, batches):
    updates = [
        {
            "batch_id": batch.id,
            "remaining": batch.remaining,
            "value": batch.remaining_cost,
        }
        for batch in batches
        if batch.remaining != batch.old_remaining
        or batch.remaining_cost != batch.old_remaining_cost
    ]
    if updates:
        connection.execute(
            batch_table.update()
            .where(batch_table.c.id == bindparam("batch_id"))
            .values(
                remaining_qty=bindparam("remaining"), remaining_cost=bindparam("value")
            ),
            updates,
        )


def changed_allocations(
    connection: Connection, tables: Tables, product_id: int, sales: list[Sale]
) -> list[Sale]:
    detail = tables["sale_cost_detail"]
    shortage = tables["stock_shortage"]
    current_allocations: dict[int, list[tuple]] = defaultdict(list)
    current_payments = {}
    for row in connection.execute(
        select(
            detail.c.component_id,
            detail.c.batch_id,
            detail.c.quantity,
            detail.c.unit_cost,
            detail.c.cost_amount,
            detail.c.matched_at,
            detail.c.shortage_id,
            detail.c.issued_at,
        )
        .where(detail.c.product_id == product_id, detail.c.valid_to_rev.is_(None))
        .order_by(detail.c.component_id, detail.c.issue_seq)
    ):
        current_allocations[row.component_id].append(allocation_signature(row))
        current_payments[row.component_id] = row.issued_at
    current_shortages = {}
    for row in connection.execute(
        select(
            shortage.c.component_id,
            shortage.c.initial_qty,
            shortage.c.estimate_batch_id,
            shortage.c.estimate_unit_cost,
            shortage.c.paid_at,
        ).where(shortage.c.product_id == product_id, shortage.c.valid_to_rev.is_(None))
    ):
        current_shortages[row.component_id] = (
            row.initial_qty,
            row.estimate_batch_id,
            row.estimate_unit_cost,
        )
        current_payments[row.component_id] = row.paid_at
    return [
        sale
        for sale in sales
        if [allocated.signature() for allocated in sale.allocations]
        != current_allocations.get(sale.component_id, [])
        or sale.shortage_signature() != current_shortages.get(sale.component_id)
        or sale.paid_at != current_payments.get(sale.component_id, sale.paid_at)
    ]


def persist_changed_allocations(
    connection: Connection,
    tables: Tables,
    product_id: int,
    version: int,
    sales: list[Sale],
    recorded_at: datetime,
    retained: dict[int, tuple[int, int | None]],
) -> None:
    detail = tables["sale_cost_detail"]
    shortage = tables["stock_shortage"]
    changed_ids = [
        sale.component_id for sale in sales if sale.component_id not in retained
    ]
    close_sale_allocations(connection, tables, product_id, changed_ids, version)
    details = []
    for sale in sales:
        prefix, shortage_id = retained.get(sale.component_id, (0, None))
        if shortage_id is None and sale.initial_shortage:
            estimate = sale.estimate
            shortage_id = connection.execute(
                shortage.insert().values(
                    component_id=sale.component_id,
                    product_id=product_id,
                    valid_from_rev=version,
                    initial_qty=sale.initial_shortage,
                    paid_at=sale.paid_at,
                    created_at=recorded_at,
                    estimate_batch_id=estimate.id if estimate else None,
                    estimate_unit_cost=sale.estimate_unit_cost(),
                    estimate_currency="CNY" if estimate else None,
                    estimate_source="last_receipt" if estimate else "unavailable",
                    estimated_at=recorded_at if estimate else None,
                )
            ).inserted_primary_key[0]
        for seq, allocated in enumerate(sale.allocations[prefix:], start=prefix + 1):
            details.append(
                {
                    "component_id": sale.component_id,
                    "product_id": product_id,
                    "batch_id": allocated.batch_id,
                    "quantity": allocated.quantity,
                    "unit_cost": allocated.unit_cost,
                    "cost_amount": allocated.cost_amount,
                    "issued_at": sale.paid_at,
                    "issue_seq": seq,
                    "matched_at": allocated.matched_at,
                    "shortage_id": shortage_id if allocated.from_shortage else None,
                    "posting_key": f"sale:{sale.component_id}",
                    "valid_from_rev": version,
                }
            )
    if details:
        connection.execute(detail.insert(), details)


def close_sale_allocations(connection, tables, product_id, component_ids, version):
    if component_ids:
        for table in (tables["sale_cost_detail"], tables["stock_shortage"]):
            connection.execute(
                table.update()
                .where(
                    table.c.product_id == product_id,
                    table.c.component_id.in_(component_ids),
                    table.c.valid_to_rev.is_(None),
                )
                .values(valid_to_rev=version)
            )
