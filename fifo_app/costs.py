from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, localcontext

from sqlalchemy import and_, case, exists, func, literal, select, union_all
from sqlalchemy.engine import Connection

from fifo_app.contracts import (
    ComponentCost,
    CostAllocation,
    OrderCostResult,
    OrderSourceLine,
)
from fifo_app.database import Tables
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import BusinessError

ZERO = Decimal("0.000000")


def confirmed_adjustment(adjustment):
    reversal = adjustment.alias("confirmed_reversal")
    return and_(
        adjustment.c.confirmed_at.is_not(None),
        ~exists(
            select(reversal.c.id).where(reversal.c.reversed_once == adjustment.c.id)
        ),
    )


def actual_outbound_facts(tables, *, batch_ids=None, store_ids=None, start=None, end=None):
    """Physical batch matches and confirmed releases of matched units."""
    sale, cancel, adjustment = (
        tables[name] for name in ("sale_cost_detail", "cancel_source", "inventory_adjustment")
    )
    sold = select(
        sale.c.batch_id,
        sale.c.product_id,
        sale.c.matched_at.label("effective_at"),
        sale.c.quantity,
        func.coalesce(sale.c.cost_amount, sale.c.unit_cost * sale.c.quantity).label("cost"),
        literal(0).label("cancelled"),
    ).where(sale.c.valid_to_rev.is_(None))
    released = (
        select(
            cancel.c.batch_id, cancel.c.product_id, adjustment.c.confirmed_at,
            -cancel.c.quantity, -cancel.c.cost_amount, literal(1),
        )
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .where(
            cancel.c.batch_id.is_not(None),
            cancel.c.valid_to_rev.is_(None),
            adjustment.c.kind == "unshipped_cancel",
            confirmed_adjustment(adjustment),
        )
    )
    if batch_ids is not None:
        sold = sold.where(sale.c.batch_id.in_(batch_ids))
        released = released.where(cancel.c.batch_id.in_(batch_ids))
    if start is not None:
        sold = sold.where(sale.c.matched_at >= start)
        released = released.where(adjustment.c.confirmed_at >= start)
    if end is not None:
        sold = sold.where(sale.c.matched_at < end)
        released = released.where(adjustment.c.confirmed_at < end)
    if store_ids is not None:
        component, origin = tables["sales_component"], tables["sales_order_revision"]

        def for_stores(query, detail):
            return (
                query.join(component, component.c.id == detail.c.component_id)
                .join(origin, and_(origin.c.order_id == component.c.order_id,
                                   origin.c.revision_no == component.c.revision_no))
                .where(origin.c.store_id.in_(store_ids))
            )

        sold, released = for_stores(sold, sale), for_stores(released, cancel)
    return union_all(sold, released).subquery()


@dataclass
class ReturnUsage:
    quantity: int = 0
    amount: Decimal = ZERO
    has_ungrouped: bool = False
    batch_quantity: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    batch_amount: dict[int, Decimal] = field(
        default_factory=lambda: defaultdict(lambda: ZERO)
    )
    ungrouped_quantity: dict[int, int] = field(default_factory=lambda: defaultdict(int))


def return_usage(
    connection: Connection, tables: Tables, component_ids: set[int]
) -> dict[int, ReturnUsage]:
    totals = defaultdict(ReturnUsage)
    if not component_ids:
        return totals
    source, line = tables["return_source"], tables["inventory_adjustment_line"]
    adjustment, cancel = tables["inventory_adjustment"], tables["cancel_source"]
    facts = union_all(
        select(
            source.c.component_id,
            source.c.origin_batch_id.label("batch_id"),
            source.c.issue_part_id,
            source.c.quantity,
            source.c.reversed_cost.label("amount"),
        )
        .join(line, line.c.id == source.c.adjustment_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(
            source.c.component_id.in_(component_ids), confirmed_adjustment(adjustment)
        ),
        select(
            cancel.c.component_id,
            cancel.c.batch_id,
            cancel.c.issue_part_id,
            cancel.c.quantity,
            case((cancel.c.cost_state == "actual", cancel.c.cost_amount), else_=ZERO),
        )
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .where(
            cancel.c.component_id.in_(component_ids),
            cancel.c.valid_to_rev.is_(None),
            confirmed_adjustment(adjustment),
        ),
    ).subquery()
    with localcontext(prec=48):
        for row in connection.execute(
            select(
                facts.c.component_id,
                facts.c.batch_id,
                facts.c.issue_part_id.is_(None).label("ungrouped"),
                func.sum(facts.c.quantity).label("quantity"),
                func.sum(facts.c.amount).label("amount"),
            ).group_by(
                facts.c.component_id, facts.c.batch_id, facts.c.issue_part_id.is_(None)
            )
        ):
            used = totals[row.component_id]
            quantity, amount = int(row.quantity), row.amount or ZERO
            used.quantity += quantity
            used.amount += amount
            used.has_ungrouped |= bool(row.ungrouped)
            if row.batch_id is not None:
                used.batch_quantity[row.batch_id] += quantity
                used.batch_amount[row.batch_id] += amount
                if row.ungrouped:
                    used.ungrouped_quantity[row.batch_id] += quantity
    return totals


def dispatch_batch_costs(
    connection: Connection, tables: Tables, component_ids: set[int]
) -> dict:
    detail = tables["sale_cost_detail"]
    batches = defaultdict(dict)
    for row in connection.execute(
        select(
            detail.c.component_id,
            detail.c.batch_id,
            func.sum(detail.c.quantity).label("quantity"),
            func.sum(detail.c.cost_amount).label("amount"),
        )
        .where(
            detail.c.component_id.in_(component_ids), detail.c.valid_to_rev.is_(None)
        )
        .group_by(detail.c.component_id, detail.c.batch_id)
    ):
        batches[row.component_id][row.batch_id] = row
    return batches


def grouped_cost_facts(facts, amounts, *, window=None, periods=None, shops=None):
    if window is not None:
        store_id, start, end = window
        return (
            select(facts.c.product_id, *amounts)
            .where(
                facts.c.store_id == store_id,
                facts.c.effective_at >= start,
                facts.c.effective_at < end,
            )
            .group_by(facts.c.product_id)
        )
    keys = (periods.c.report_month, facts.c.store_id, facts.c.product_id)
    return (
        select(*keys, *amounts)
        .select_from(facts.join(periods, and_(
            facts.c.effective_at >= periods.c.starts_at,
            facts.c.effective_at < periods.c.ends_at,
        )))
        .where(facts.c.store_id.in_(shops))
        .group_by(*keys)
    )


def return_costs(connection, tables, **scope):
    source, line = tables["return_source"], tables["inventory_adjustment_line"]
    adjustment = tables["inventory_adjustment"]
    component, origin = tables["sales_component"], tables["sales_order_revision"]
    valid_cost = and_(source.c.currency == "CNY", source.c.reversed_cost.is_not(None))
    unpriced = pending_batches(connection, tables)
    if unpriced:
        valid_cost = and_(
            valid_cost,
            func.coalesce(source.c.origin_batch_id, 0).not_in(unpriced),
        )
    facts = (
        select(
            source.c.product_id,
            origin.c.store_id,
            adjustment.c.effective_at,
            case((valid_cost, source.c.reversed_cost), else_=ZERO).label("amount"),
            case((valid_cost, 0), else_=1).label("pending"),
        )
        .select_from(
            adjustment.join(line, line.c.adjustment_id == adjustment.c.id)
            .join(source, source.c.adjustment_line_id == line.c.id)
            .join(component, component.c.id == source.c.component_id)
            .join(
                origin,
                and_(
                    origin.c.order_id == component.c.order_id,
                    origin.c.revision_no == component.c.revision_no,
                ),
            )
        )
        .where(adjustment.c.kind == "return", confirmed_adjustment(adjustment))
        .subquery()
    )
    query = grouped_cost_facts(
        facts, (func.sum(facts.c.amount).label("amount"), func.max(facts.c.pending).label("pending")), **scope
    )
    return {
        tuple(row[:-2]): None if row.pending else row.amount
        for row in connection.execute(query)
    }


def monthly_return_costs(
    connection: Connection, tables: Tables, store_id: int, start: datetime, end: datetime
) -> dict[int, Decimal | None]:
    return {
        product: amount
        for (product,), amount in return_costs(connection, tables, window=(store_id, start, end)).items()
    }


@dataclass(frozen=True)
class CancellationCosts:
    actual: Decimal = ZERO
    estimated: Decimal = ZERO
    pending_quantity: int = 0

    @property
    def total(self) -> Decimal | None:
        return None if self.pending_quantity else self.actual + self.estimated


def cancellation_costs(connection, tables, **scope):
    source, adjustment = tables["cancel_source"], tables["inventory_adjustment"]
    component, origin = tables["sales_component"], tables["sales_order_revision"]
    known = source.c.currency == "CNY"
    facts = (
        select(
            source.c.product_id,
            origin.c.store_id,
            adjustment.c.confirmed_at.label("effective_at"),
            case((and_(known, source.c.cost_state == "actual"), source.c.cost_amount), else_=ZERO).label("actual"),
            case((and_(known, source.c.cost_state == "estimated"), source.c.cost_amount), else_=ZERO).label("estimated"),
            case((known, 0), else_=source.c.quantity).label("pending"),
        )
        .select_from(
            source.join(adjustment, adjustment.c.id == source.c.adjustment_id)
            .join(component, component.c.id == source.c.component_id)
            .join(
                origin,
                and_(
                    origin.c.order_id == component.c.order_id,
                    origin.c.revision_no == component.c.revision_no,
                ),
            )
        )
        .where(
            adjustment.c.kind == "unshipped_cancel",
            confirmed_adjustment(adjustment),
            source.c.valid_to_rev.is_(None),
        )
        .subquery()
    )
    query = grouped_cost_facts(
        facts,
        tuple(func.sum(facts.c[key]).label(key) for key in ("actual", "estimated", "pending")),
        **scope,
    )
    return {
        tuple(row[:-3]): CancellationCosts(row.actual, row.estimated, int(row.pending))
        for row in connection.execute(query)
    }


def monthly_cancellation_costs(connection, tables, store_id, start, end):
    return {
        product: amount
        for (product,), amount in cancellation_costs(connection, tables, window=(store_id, start, end)).items()
    }


def read_order_cost(
    connection: Connection,
    tables: Tables,
    order_id: int,
    *,
    include_product_labels: bool = False,
) -> OrderCostResult:
    order = tables["sales_order"]
    merchant = tables["merchant_order"]
    revision = tables["sales_order_revision"]
    component = tables["sales_component"]
    product = tables["product"]
    line = tables["sales_order_line"]
    detail = tables["sale_cost_detail"]
    batch = tables["inventory_batch"]
    shortage = tables["stock_shortage"]
    open_shortage = tables["open_shortage"]
    head = connection.execute(
        select(
            order.c.id,
            func.coalesce(merchant.c.order_no, order.c.external_order_no).label(
                "external_order_no"
            ),
            merchant.c.shipping_at,
            merchant.c.order_status,
            merchant.c.attention,
            order.c.store_id,
            order.c.stock_state,
            order.c.reason_code,
            order.c.refund_review_state,
            order.c.stock_revision_no,
            order.c.paid_at,
            func.coalesce(revision.c.source_order_amount, merchant.c.reported_amount).label(
                "source_order_amount"
            ),
            revision.c.currency,
        )
        .select_from(
            order.outerjoin(merchant, merchant.c.order_id == order.c.id).outerjoin(
                revision,
                and_(
                    order.c.id == revision.c.order_id,
                    order.c.applied_revision_no == revision.c.revision_no,
                ),
            )
        )
        .where(order.c.id == order_id)
    ).one_or_none()
    if head is None:
        raise BusinessError("order_not_found", 404)

    waiting_for_stock = head.stock_state == "pending" and head.stock_revision_no is None
    source_lines = []
    if waiting_for_stock:
        latest = (
            select(func.max(revision.c.revision_no))
            .where(revision.c.order_id == order_id)
            .scalar_subquery()
        )
        source_lines = [
            OrderSourceLine(
                source_line_key=row.source_line_key,
                sales_sku=row.sales_sku,
                packs=row.packs,
            )
            for row in connection.execute(
                select(line.c.source_line_key, line.c.sales_sku, line.c.packs)
                .where(line.c.order_id == order_id, line.c.revision_no == latest)
                .order_by(line.c.id)
            )
        ]

    components = []
    if head.stock_revision_no is not None:
        rows = connection.execute(
            select(
                component.c.id,
                component.c.product_id,
                product.c.name.label("product_name"),
                product.c.local_sku,
                component.c.units,
                component.c.component_role,
                line.c.source_line_key,
                open_shortage.c.unmatched_qty,
                open_shortage.c.cancelled_qty,
                shortage.c.estimate_batch_id,
                shortage.c.estimate_unit_cost,
            )
            .select_from(
                component.join(line, line.c.id == component.c.line_id)
                .join(product, product.c.id == component.c.product_id)
                .outerjoin(
                    open_shortage, open_shortage.c.component_id == component.c.id
                )
                .outerjoin(shortage, shortage.c.id == open_shortage.c.shortage_id)
            )
            .where(
                component.c.order_id == order_id,
                component.c.revision_no == head.stock_revision_no,
            )
            .order_by(
                line.c.source_line_key,
                component.c.product_id,
                component.c.component_role,
            )
        ).all()
        unpriced = pending_batches(connection, tables, {r.product_id for r in rows})
        allocations = defaultdict(list)
        if rows:
            for row in connection.execute(
                select(
                    detail.c.component_id,
                    detail.c.batch_id,
                    batch.c.batch_no,
                    detail.c.quantity,
                    detail.c.unit_cost,
                    detail.c.cost_amount,
                    detail.c.matched_at,
                    detail.c.shortage_id,
                )
                .join(batch, detail.c.batch_id == batch.c.id)
                .where(
                    detail.c.component_id.in_([row.id for row in rows]),
                    detail.c.valid_to_rev.is_(None),
                )
                .order_by(detail.c.component_id, detail.c.issue_seq)
            ):
                allocations[row.component_id].append(
                    CostAllocation(
                        batch_id=str(row.batch_id),
                        batch_no=row.batch_no,
                        quantity=row.quantity,
                        unit_cost=None if row.batch_id in unpriced else row.unit_cost,
                        cost_amount=None
                        if row.batch_id in unpriced
                        else row.cost_amount,
                        matched_at=row.matched_at.replace(tzinfo=UTC),
                        from_shortage=row.shortage_id is not None,
                    )
                )
        with localcontext(prec=48):
            for row in rows:
                current = allocations[row.id]
                unmatched_qty = int(row.unmatched_qty or 0)
                booked_shortage_qty = unmatched_qty + int(row.cancelled_qty or 0)
                actual = (
                    None
                    if any(item.cost_amount is None for item in current)
                    else sum((item.cost_amount for item in current), ZERO)
                )
                estimated = ZERO
                state = "actual"
                if booked_shortage_qty:
                    if row.estimate_unit_cost is None or row.estimate_batch_id in unpriced:
                        estimated, state = None, "pending"
                    else:
                        estimated, state = (
                            row.estimate_unit_cost * booked_shortage_qty,
                            "estimated",
                        )
                if actual is None:
                    estimated, state = None, "pending"
                components.append(
                    ComponentCost(
                        component_id=str(row.id),
                        product_id=str(row.product_id),
                        product_name=row.product_name
                        if include_product_labels
                        else None,
                        local_sku=row.local_sku if include_product_labels else None,
                        source_line_key=row.source_line_key,
                        component_role=row.component_role,
                        quantity=row.units,
                        actual_cost=actual,
                        estimated_cost=estimated,
                        total_cost=actual + estimated
                        if estimated is not None
                        else None,
                        unmatched_qty=unmatched_qty,
                        cost_state=state,
                        allocations=current,
                    )
                )
    with localcontext(prec=48):
        actual_cost = (
            None
            if any(c.actual_cost is None for c in components)
            else sum((component.actual_cost for component in components), ZERO)
        )
        pending = head.stock_revision_no is None or any(
            component.cost_state == "pending" for component in components
        )
        unmatched_qty = sum(component.unmatched_qty for component in components)
        estimated_cost = (
            None if pending else sum((item.estimated_cost for item in components), ZERO)
        )
        return OrderCostResult(
            order_id=str(order_id),
            store_id=str(head.store_id) if head.store_id is not None else None,
            external_order_no=head.external_order_no,
            logistics_at=head.shipping_at.replace(tzinfo=UTC)
            if head.shipping_at
            else None,
            merchant_status=head.order_status,
            merchant_attention=head.attention,
            stock_state=head.stock_state,
            refund_review_state=head.refund_review_state,
            order_amount=head.source_order_amount,
            paid_at=head.paid_at.replace(tzinfo=UTC)
            if head.paid_at is not None
            else None,
            order_currency=head.currency,
            actual_cost=actual_cost,
            estimated_cost=estimated_cost,
            total_cost=actual_cost + estimated_cost
            if estimated_cost is not None
            else None,
            unmatched_qty=unmatched_qty,
            cost_state="pending"
            if pending
            else (
                "estimated"
                if any(item.cost_state == "estimated" for item in components)
                else "actual"
            ),
            components=components,
            reason_code=head.reason_code if waiting_for_stock else None,
            source_lines=source_lines,
        )
