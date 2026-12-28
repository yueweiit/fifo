"""Live product gross margin by original store and financial month."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date
from decimal import Decimal, localcontext
from itertools import groupby
from operator import attrgetter
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Date, DateTime, and_, cast, func, literal, select, union_all
from sqlalchemy.engine import Connection

from fifo_app.allocations import (
    CENT,
    amount_step,
    apportion,
    product_units,
    round_shares,
)
from fifo_app.costs import (
    ZERO,
    CancellationCosts,
    actual_outbound_facts,
    cancellation_costs,
    monthly_cancellation_costs,
    monthly_return_costs,
    return_costs,
)
from fifo_app.database import Tables
from fifo_app.fx_rates import ExchangeRate, monthly_rates, period_rates
from fifo_app.oa_client import month_start
from fifo_app.operations import (
    BusinessError,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.profit_loss import (
    FifoSubtotal,
    attributed_refund_facts,
    awaiting_sale_count,
    convert_cny,
    fifo_subtotals,
    month_bounds,
    month_order_query,
)

PRODUCT_MARGIN_READ = "reports.product_margin.read"
NO_COST = FifoSubtotal(ZERO, ZERO, 0)
MarginStatus = Literal["calculated", "provisional", "pending"]


class ProductMarginLine(BaseModel):
    product_id: str
    local_sku: str | None
    product_name: str
    sale_units: int
    gift_units: int
    revenue_cny: Decimal | None
    refunds_cny: Decimal | None
    net_revenue_cny: Decimal | None
    actual_fifo_cost_cny: Decimal
    estimated_fifo_cost_cny: Decimal | None
    fifo_sales_cost_cny: Decimal | None
    return_cost_reversal_cny: Decimal | None
    cancel_actual_cost_reversal_cny: Decimal
    cancel_estimated_cost_reversal_cny: Decimal
    cancel_pending_quantity: int
    net_sales_cost_cny: Decimal | None
    gift_cost_cny: Decimal | None
    unmatched_qty: int
    gross_profit_cny: Decimal | None
    status: MarginStatus


class ProductMarginReport(BaseModel):
    month: str
    store_id: str
    currency: Literal["CNY"] = "CNY"
    items: list[ProductMarginLine]
    next_after_product_id: str | None
    unallocated_revenue_cny: Decimal | None
    unallocated_refunds_cny: Decimal | None
    status: MarginStatus
    issues: list[str]


@dataclass
class ProductAmounts:
    sale_units: int = 0
    gift_units: int = 0
    revenue: Decimal | None = ZERO
    refunds: Decimal | None = ZERO
    provisional_fx: bool = False


def add_known(left: Decimal | None, right: Decimal | None) -> Decimal | None:
    return None if left is None or right is None else left + right


def record_amounts(
    totals: dict[int, ProductAmounts],
    amounts: dict[int, Decimal | None],
    currency: str | None,
    rates: dict[str, ExchangeRate],
    kind: Literal["sale", "refund"],
    issues: set[str],
) -> None:
    provisional = set()
    if 0 in amounts and amounts[0] != ZERO:
        issues.add(f"{kind}_allocation_pending")
    if None in amounts.values():
        issues.add(f"{kind}_amount_pending")
    elif currency is None:
        issues.add(f"{kind}_currency_pending")
        amounts = dict.fromkeys(amounts, None)
    elif currency != "CNY":
        positive = {key: value for key, value in amounts.items() if value}
        total = sum(positive.values(), ZERO)
        converted = convert_cny(total, currency, rates, kind, issues)
        if converted is None:
            amounts = {key: None if key in positive else ZERO for key in amounts}
        elif positive:
            rate = rates[currency]
            exact = {key: value * rate.rate for key, value in positive.items()}
            amounts = dict.fromkeys(amounts, ZERO) | round_shares(
                exact, converted, CENT
            )
            if rate.provisional:
                provisional = set(positive)
    for product_id, amount in amounts.items():
        row = totals[product_id]
        row.provisional_fx |= product_id in provisional
        if kind == "sale":
            row.revenue = add_known(row.revenue, amount)
        else:
            row.refunds = add_known(row.refunds, amount)


def product_sales_rows(tables, posted, *dimensions):
    origin, part = tables["sales_order_revision"], tables["sales_component"]
    return (
        select(
            *dimensions,
            posted.c.id.label("transaction_id"),
            origin.c.source_order_amount.label("amount"),
            origin.c.currency,
            part.c.product_id,
            part.c.component_role,
            part.c.units,
        )
        .select_from(
            posted.outerjoin(
                origin,
                and_(
                    origin.c.order_id == posted.c.id,
                    origin.c.revision_no == posted.c.applied_revision_no,
                ),
            ).outerjoin(
                part,
                and_(
                    part.c.order_id == origin.c.order_id,
                    part.c.revision_no == origin.c.revision_no,
                ),
            )
        )
        .order_by(posted.c.id)
        .execution_options(yield_per=500)
    )


def record_product_sales(rows, bucket_for):
    for _, group in groupby(rows, attrgetter("transaction_id")):
        order_rows = list(group)
        totals, rates, issues = bucket_for(order_rows[0])
        amount, currency = order_rows[0].amount, order_rows[0].currency
        paid = product_units(
            item for item in order_rows if item.component_role == "sale"
        )
        gifts = product_units(
            item for item in order_rows if item.component_role == "gift"
        )
        for product_id, units in paid.items():
            totals[product_id].sale_units += units
        for product_id, units in gifts.items():
            totals[product_id].gift_units += units
        # Product id 0 represents the store's amount with no eligible product.
        weights = paid or {0: 1}
        amounts = (
            dict.fromkeys(weights, None)
            if amount is None
            else apportion(amount, weights, amount_step(amount))
        )
        record_amounts(totals, amounts, currency, rates, "sale", issues)


def product_refund_rows(tables, *dimensions):
    refund = tables["sales_refund_revision"]
    allocation, part = tables["refund_allocation"], tables["sales_component"]
    query = attributed_refund_facts(
        tables,
        *dimensions,
        refund.c.refund_id,
        refund.c.amount,
        refund.c.currency,
        part.c.product_id,
        func.sum(allocation.c.amount).label("share"),
    )
    return (
        query.outerjoin(
            allocation,
            and_(
                allocation.c.refund_id == refund.c.refund_id,
                allocation.c.revision_no == refund.c.revision_no,
            ),
        )
        .outerjoin(part, part.c.id == allocation.c.component_id)
        .group_by(
            *dimensions, refund.c.refund_id, refund.c.amount, refund.c.currency, part.c.product_id
        )
        .order_by(refund.c.refund_id)
        .execution_options(yield_per=500)
    )


def record_product_refunds(rows, bucket_for):
    for _, group in groupby(rows, attrgetter("refund_id")):
        refund_rows = list(group)
        totals, rates, issues = bucket_for(refund_rows[0])
        amount, currency = refund_rows[0].amount, refund_rows[0].currency
        amounts = {
            row.product_id: row.share
            for row in refund_rows
            if row.product_id is not None
        }
        unallocated = amount - sum(amounts.values(), ZERO)
        if unallocated < ZERO:
            issues.add("refund_allocation_inconsistent")
            amounts = {0: amount}
        elif unallocated:
            amounts[0] = unallocated
        record_amounts(totals, amounts, currency, rates, "refund", issues)


def margin_amounts(
    product_id,
    amounts: ProductAmounts,
    costs,
    reversed_cost: Decimal | None,
    cancellation: CancellationCosts,
):
    paid = costs.get((product_id, "sale"), NO_COST)
    gift = costs.get((product_id, "gift"), NO_COST)
    actual = paid.actual + gift.actual
    estimated = add_known(paid.estimated, gift.estimated)
    fifo_cost = add_known(actual, estimated)
    net_cost = (
        fifo_cost - reversed_cost - cancellation.total
        if fifo_cost is not None
        and reversed_cost is not None
        and cancellation.total is not None
        else None
    )
    unmatched = paid.unmatched + gift.unmatched
    net = (
        amounts.revenue - amounts.refunds
        if None not in (amounts.revenue, amounts.refunds)
        else None
    )
    gross = net - net_cost if net is not None and net_cost is not None else None
    return dict(
        sale_units=amounts.sale_units,
        gift_units=amounts.gift_units,
        revenue_cny=amounts.revenue,
        refunds_cny=amounts.refunds,
        net_revenue_cny=net,
        actual_fifo_cost_cny=actual,
        estimated_fifo_cost_cny=estimated,
        fifo_sales_cost_cny=fifo_cost,
        return_cost_reversal_cny=reversed_cost,
        cancel_actual_cost_reversal_cny=cancellation.actual,
        cancel_estimated_cost_reversal_cny=cancellation.estimated,
        cancel_pending_quantity=cancellation.pending_quantity,
        net_sales_cost_cny=net_cost,
        gift_cost_cny=gift.total,
        unmatched_qty=unmatched,
        gross_profit_cny=gross,
        status="pending"
        if gross is None
        else "provisional"
        if unmatched or amounts.provisional_fx
        else "calculated",
    )


def margin_line(product, amounts, costs, reversed_cost, cancellation):
    return ProductMarginLine(
        product_id=str(product.id),
        local_sku=product.local_sku,
        product_name=product.name,
        **margin_amounts(product.id, amounts, costs, reversed_cost, cancellation),
    )


def margin_cost_issues(costs, returns, cancellations):
    issues = set()
    if None in returns.values():
        issues.add("return_cost_pending")
    if any(item.pending_quantity for item in cancellations.values()):
        issues.add("cancel_cost_pending")
    if any(cost.total is None for cost in costs.values()):
        issues.add("sales_cost_pending")
    elif any(cost.unmatched for cost in costs.values()):
        issues.add("sales_cost_estimated")
    return issues


def margin_calculation_status(issues) -> MarginStatus:
    if any(issue.endswith(("_pending", "_inconsistent", "_pending_review")) for issue in issues):
        return "pending"
    return "provisional" if issues else "calculated"


def margin_product_ids(totals, costs, returns, cancellations):
    return (set(totals) | {key[0] for key in costs} | returns.keys() | cancellations.keys()) - {0}


def read_product_margin(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    store_id: int,
    month_value: str,
    after_product_id: int,
    limit: int,
) -> ProductMarginReport:
    if not has_permission(connection, tables, actor_id, PRODUCT_MARGIN_READ, store_id):
        raise BusinessError("report_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    store = tables["store"]
    if (
        connection.scalar(
            select(store.c.id).where(
                store.c.id == store_id, store.c.entity_id == entity
            )
        )
        is None
    ):
        raise BusinessError("store_not_found", 404)
    return calculate_product_margin(
        connection,
        tables,
        entity,
        timezone,
        store_id,
        month_value,
        after_product_id=after_product_id,
        limit=limit,
    )


def calculate_product_margin(
    connection,
    tables,
    entity,
    timezone,
    store_id,
    month_value,
    *,
    after_product_id=0,
    limit=None,
) -> ProductMarginReport:
    month = month_start(month_value)
    start, end, month_end = month_bounds(month, timezone)
    today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
    rates = monthly_rates(connection, tables, entity, store_id, month, month_end, today)
    order = tables["sales_order"]
    orders = month_order_query(tables, store_id, start, end)
    posted = orders.where(order.c.stock_state == "posted").cte("posted_month_orders")
    totals = defaultdict(ProductAmounts)
    issues = set()
    if awaiting_sale_count(connection, order, orders):
        issues.add("sales_pending_review")
    with localcontext(prec=48):
        def bucket_for(_):
            return totals, rates, issues

        record_product_sales(connection.execute(product_sales_rows(tables, posted)), bucket_for)
        refund, origin = tables["sales_refund_revision"], tables["sales_order_revision"]
        refund_query = product_refund_rows(tables).where(
            origin.c.store_id == store_id, refund.c.refunded_on >= month, refund.c.refunded_on <= month_end
        )
        record_product_refunds(connection.execute(refund_query), bucket_for)
        costs = fifo_subtotals(connection, tables, posted, by_product=True)
        return_costs = monthly_return_costs(connection, tables, store_id, start, end)
        cancellations = monthly_cancellation_costs(
            connection, tables, store_id, start, end
        )
        issues.update(margin_cost_issues(costs, return_costs, cancellations))
        ids = sorted(margin_product_ids(totals, costs, return_costs, cancellations))
        page = [product_id for product_id in ids if product_id > after_product_id]
        has_more = limit is not None and len(page) > limit
        page = page[:limit]
        items = []
        if page:
            product = tables["product"]
            rows = connection.execute(
                select(product.c.id, product.c.local_sku, product.c.name)
                .where(product.c.id.in_(page))
                .order_by(product.c.id)
            )
            items = [
                margin_line(
                    item,
                    totals[item.id],
                    costs,
                    return_costs.get(item.id, ZERO),
                    cancellations.get(item.id, CancellationCosts()),
                )
                for item in rows
            ]
        return ProductMarginReport(
            month=month_value,
            store_id=str(store_id),
            items=items,
            next_after_product_id=str(page[-1]) if has_more else None,
            unallocated_revenue_cny=totals[0].revenue,
            unallocated_refunds_cny=totals[0].refunds,
            status=margin_calculation_status(issues),
            issues=sorted(issues),
        )


@dataclass
class PeriodMarginFacts:
    amounts: dict[int, ProductAmounts] = field(default_factory=lambda: defaultdict(ProductAmounts))
    costs: dict[tuple[int, str], FifoSubtotal] = field(default_factory=dict)
    returns: dict[int, Decimal | None] = field(default_factory=dict)
    cancellations: dict[int, CancellationCosts] = field(default_factory=dict)
    issues: set[str] = field(default_factory=set)


def read_period_margin_facts(connection, tables, entity, timezone, shops, months):
    bounds = {month: month_bounds(month, timezone) for month in months}
    starts_at, ends_at = bounds[months[0]][0], bounds[months[-1]][1]
    intervals = [
        select(
            cast(literal(month), Date).label("report_month"),
            cast(literal(start), DateTime).label("starts_at"),
            cast(literal(end), DateTime).label("ends_at"),
            cast(literal(last_day), Date).label("last_day"),
        )
        for month, (start, end, last_day) in bounds.items()
    ]
    periods = union_all(*intervals).cte("margin_periods")
    now = utc_now()
    today = now.replace(tzinfo=UTC).astimezone(timezone).date()
    rates = period_rates(
        connection, tables, entity, shops,
        {month: dates[2] for month, dates in bounds.items()}, today,
    )
    order, refund, origin = (
        tables[name] for name in ("sales_order", "sales_refund_revision", "sales_order_revision")
    )
    orders = (
        month_order_query(tables, None, starts_at, ends_at)
        .join(periods, and_(order.c.paid_at >= periods.c.starts_at, order.c.paid_at < periods.c.ends_at))
        .where(order.c.store_id.in_(shops))
    )
    issues = set()
    if awaiting_sale_count(connection, order, orders):
        issues.add("sales_pending_review")
    posted = (
        orders.add_columns(periods.c.report_month)
        .where(order.c.stock_state == "posted")
        .cte("posted_period_orders")
    )
    buckets = defaultdict(PeriodMarginFacts)

    def bucket_for(row):
        key = (row.report_month, row.store_id)
        bucket = buckets[key]
        return bucket.amounts, rates.get(key, {}), bucket.issues

    with localcontext(prec=48):
        sales_query = product_sales_rows(tables, posted, posted.c.report_month, posted.c.store_id)
        record_product_sales(connection.execute(sales_query), bucket_for)
        refund_query = (
            product_refund_rows(tables, periods.c.report_month, origin.c.store_id)
            .join(periods, and_(
                refund.c.refunded_on >= periods.c.report_month,
                refund.c.refunded_on <= periods.c.last_day,
            ))
            .where(
                origin.c.store_id.in_(shops),
                refund.c.refunded_on >= months[0],
                refund.c.refunded_on <= bounds[months[-1]][2],
            )
        )
        record_product_refunds(connection.execute(refund_query), bucket_for)
        for (month, shop, product, role), cost in fifo_subtotals(
            connection, tables, posted, by_product=True, by_period=True
        ).items():
            buckets[month, shop].costs[product, role] = cost
        for (month, shop, product), amount in return_costs(
            connection, tables, periods=periods, shops=shops
        ).items():
            buckets[month, shop].returns[product] = amount
        for (month, shop, product), amount in cancellation_costs(
            connection, tables, periods=periods, shops=shops
        ).items():
            buckets[month, shop].cancellations[product] = amount
        for bucket in buckets.values():
            issues.update(bucket.issues)
            issues.update(margin_cost_issues(bucket.costs, bucket.returns, bucket.cancellations))

    # Take the date of the batch movement, which may be in a different month
    # from the payment and its financial cost.
    outbound = actual_outbound_facts(tables, store_ids=shops, start=starts_at, end=min(now, ends_at))
    shipped = {
        (row.report_month, row.product_id): int(row.quantity)
        for row in connection.execute(
            select(periods.c.report_month, outbound.c.product_id, func.sum(outbound.c.quantity).label("quantity"))
            .select_from(outbound.join(periods, and_(
                outbound.c.effective_at >= periods.c.starts_at,
                outbound.c.effective_at < periods.c.ends_at,
            )))
            .group_by(periods.c.report_month, outbound.c.product_id)
        )
    }
    return buckets, shipped, issues
