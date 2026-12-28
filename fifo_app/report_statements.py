"""Period comparisons built from the existing live monthly calculations."""

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import chain

from pydantic import BaseModel
from sqlalchemy import select

from fifo_app.costs import ZERO, CancellationCosts
from fifo_app.oa_client import month_start
from fifo_app.operations import BusinessError, business_calendar, stores_with_permissions
from fifo_app.product_margin import (
    PRODUCT_MARGIN_READ,
    MarginStatus,
    add_known,
    margin_amounts,
    margin_calculation_status,
    margin_product_ids,
    read_period_margin_facts,
)
from fifo_app.profit_loss import StoreProfitLoss, calculate_profit_loss, profit_loss_scope
from fifo_app.report_summaries import PROFIT_FIELDS, combined_status


def comparison_months(month: date) -> tuple[date | None, tuple[date, ...]]:
    first = date(1000, 1, 1)
    if month < first:
        raise BusinessError("report_month_out_of_range", 422)
    previous = (month - timedelta(days=1)).replace(day=1) if month > first else None
    year = tuple(date(month.year, number, 1) for number in range(1, month.month + 1))
    return previous, year


def sum_known(values):
    with localcontext(prec=48):
        total = ZERO
        for value in values:
            if value is None:
                return None
            total += value
        return total


def margin_rate(profit, revenue):
    if profit is None or not revenue:
        return None
    with localcontext(prec=48):
        return profit / revenue


def profit_values(report: StoreProfitLoss) -> dict[str, Decimal | None]:
    return {
        **{field: getattr(report, field) for field in PROFIT_FIELDS},
        **{
            f"expense_{item.category}": (
                ZERO if item.sync_state == "empty" and item.effective_amount is None
                else item.effective_amount
            )
            for item in report.expense_items
        },
        "gross_margin": margin_rate(report.gross_profit_cny, report.net_revenue_cny),
    }


class PeriodAmount(BaseModel):
    current: Decimal | None
    previous: Decimal | None
    year_to_date: Decimal | None


class ProfitLossStatement(BaseModel):
    report: StoreProfitLoss
    previous_month: str | None
    previous_status: MarginStatus | None
    year_to_date_status: MarginStatus
    amounts: dict[str, PeriodAmount]


def profit_statement(connection, tables, entity, store_id, name, month, timezone):
    previous, year = comparison_months(month)
    months = sorted(set(year) | ({previous} if previous else set()))
    reports = {
        day: calculate_profit_loss(connection, tables, entity, store_id, name, day, timezone)
        for day in months
    }
    monthly_values = {day: profit_values(report) for day, report in reports.items()}
    current = monthly_values[month]
    past = monthly_values.get(previous, {})
    cumulative = {
        key: sum_known(monthly_values[day].get(key) for day in year)
        for key in current
        if key != "gross_margin"
    }
    cumulative["gross_margin"] = margin_rate(
        cumulative["gross_profit_cny"], cumulative["net_revenue_cny"]
    )
    return ProfitLossStatement(
        report=reports[month],
        previous_month=previous.isoformat()[:7] if previous else None,
        previous_status=reports[previous].status if previous else None,
        year_to_date_status=combined_status(reports[day].status for day in year),
        amounts={
            key: PeriodAmount(current=value, previous=past.get(key), year_to_date=cumulative[key])
            for key, value in current.items()
        },
    )


def read_profit_statement(connection, tables, actor, store_id, month_value):
    entity, name, timezone = profit_loss_scope(connection, tables, actor, store_id)
    return profit_statement(
        connection, tables, entity, store_id, name, month_start(month_value), timezone
    )


class MarginAmounts(BaseModel):
    sales: int = 0
    gifts: int = 0
    shipped: int = 0
    revenue: Decimal | None = ZERO
    cost: Decimal | None = ZERO
    profit: Decimal | None = ZERO
    rate: Decimal | None = None


class MarginPeriodAmounts(BaseModel):
    current: MarginAmounts
    previous: MarginAmounts
    year_to_date: MarginAmounts


class MarginPeriodLine(MarginPeriodAmounts):
    product_id: str
    product_name: str
    local_sku: str | None
    status: MarginStatus


class MarginPeriodReport(BaseModel):
    month: str
    previous_month: str | None
    items: list[MarginPeriodLine]
    next_after_product_id: str | None
    totals: dict[str, MarginAmounts]
    unallocated_refunds: MarginPeriodAmounts | None = None
    status: MarginStatus
    issues: list[str]


def margin_totals(rows):
    sales = gifts = shipped = 0
    revenue = cost = profit = ZERO
    with localcontext(prec=48):
        for row in rows:
            sales += row.sales
            gifts += row.gifts
            shipped += row.shipped
            revenue = add_known(revenue, row.revenue)
            cost = add_known(cost, row.cost)
            profit = add_known(profit, row.profit)
    return MarginAmounts(
        sales=sales,
        gifts=gifts,
        shipped=shipped,
        revenue=revenue,
        cost=cost,
        profit=profit,
        rate=margin_rate(profit, revenue),
    )


def margin_statement(connection, tables, entity, timezone, shops, month, *, after_id=0, limit=None):
    previous, year = comparison_months(month)
    months = sorted(set(year) | ({previous} if previous else set()))
    spans = {"current": (month,), "previous": (previous,) if previous else (), "year_to_date": year}
    buckets, shipped, issues = read_period_margin_facts(
        connection, tables, entity, timezone, [shop.id for shop in shops], months
    )
    monthly = defaultdict(lambda: defaultdict(list))
    statuses = defaultdict(list)
    refunds = defaultdict(list)
    with localcontext(prec=48):
        for (day, _), bucket in buckets.items():
            if 0 in bucket.amounts:
                refunds[day].append(bucket.amounts[0].refunds)
            for product_id in margin_product_ids(
                bucket.amounts, bucket.costs, bucket.returns, bucket.cancellations
            ):
                item = margin_amounts(
                    product_id, bucket.amounts[product_id], bucket.costs,
                    bucket.returns.get(product_id, ZERO), bucket.cancellations.get(product_id, CancellationCosts()),
                )
                statuses[product_id].append(item["status"])
                monthly[product_id][day].append(
                    MarginAmounts(
                        sales=item["sale_units"], gifts=item["gift_units"],
                        revenue=item["net_revenue_cny"], cost=item["net_sales_cost_cny"],
                        profit=item["gross_profit_cny"],
                    )
                )
        for (day, product_id), quantity in shipped.items():
            if quantity:
                monthly[product_id][day].append(MarginAmounts(shipped=quantity))

        adjustment = {}
        for key, days in spans.items():
            amount = sum_known(amount for day in days for amount in refunds[day])
            value = -amount if amount is not None else None
            adjustment[key] = MarginAmounts(revenue=value, profit=value)
        unallocated = (
            MarginPeriodAmounts(**adjustment)
            if any(row.revenue != ZERO for row in adjustment.values()) else None
        )

    ids = sorted(monthly)
    first = bisect_right(ids, after_id)
    page_end = len(ids) if limit is None else first + limit
    page = ids[first:page_end]
    items = []
    if page:
        product = tables["product"]
        for row in connection.execute(
            select(product.c.id, product.c.local_sku, product.c.name)
            .where(product.c.id.in_(page))
            .order_by(product.c.id)
        ):
            amounts = monthly[row.id]
            items.append(MarginPeriodLine(
                product_id=str(row.id), product_name=row.name, local_sku=row.local_sku,
                **{key: margin_totals(item for day in days for item in amounts.get(day, ()))
                   for key, days in spans.items()},
                status=combined_status(statuses[row.id]),
            ))
    totals = {
        key: margin_totals(chain(
            (item for product_values in monthly.values() for day in days for item in product_values.get(day, ())),
            (adjustment[key],),
        ))
        for key, days in spans.items()
    }
    return MarginPeriodReport(
        month=month.isoformat()[:7],
        previous_month=previous.isoformat()[:7] if previous else None,
        items=items,
        next_after_product_id=str(page[-1]) if page_end < len(ids) else None,
        totals=totals,
        unallocated_refunds=unallocated,
        status=margin_calculation_status(issues),
        issues=sorted(issues),
    )


def read_margin_statement(connection, tables, actor, store_id, month_value, after_id, limit):
    shops = stores_with_permissions(connection, tables, actor, PRODUCT_MARGIN_READ)
    if store_id is not None:
        shops = [shop for shop in shops if shop.id == store_id]
    if not shops:
        raise BusinessError("report_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    return margin_statement(
        connection, tables, entity, timezone, shops, month_start(month_value),
        after_id=after_id, limit=limit,
    )
