"""Live store-month profit and loss from sales, refunds, FIFO costs and OA expenses."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.engine import Connection

from fifo_app.allocations import CENT
from fifo_app.costs import ZERO, monthly_cancellation_costs, monthly_return_costs
from fifo_app.database import Tables
from fifo_app.expenses import EXPENSE_PAYROLL, ExpenseValue, store_values
from fifo_app.fx_rates import ExchangeRate, monthly_rates
from fifo_app.oa_client import month_start
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.provision_ledger import monthly_store_provision
from fifo_app.refunds import active_refund_facts

REPORT_READ = "reports.profit_loss.read"
REPORT_CONFIRM = "reports.profit_loss.confirm"


class RevenueByCurrency(BaseModel):
    currency: str
    order_count: int
    known_original_amount: Decimal
    amount_cny: Decimal | None
    rate_to_cny: Decimal | None = None
    rate_revision: int | None = None
    rate_source: str | None = None
    rate_quote_date: date | None = None
    rate_is_provisional: bool | None = None
    pending_order_count: int


class RefundsByCurrency(BaseModel):
    currency: str
    refund_count: int
    original_amount: Decimal
    amount_cny: Decimal | None
    rate_to_cny: Decimal | None = None
    rate_revision: int | None = None
    rate_source: str | None = None
    rate_quote_date: date | None = None
    rate_is_provisional: bool | None = None
    pending_refund_count: int


class StoreProfitLoss(BaseModel):
    month: str
    store_id: str
    store_name: str
    currency: Literal["CNY"] = "CNY"
    basis: Literal["sales_fifo_oa"] = "sales_fifo_oa"
    posted_order_count: int
    pending_order_count: int
    revenue_cny: Decimal | None
    revenue_by_currency: list[RevenueByCurrency]
    confirmed_refund_count: int
    refunds_cny: Decimal | None
    refunds_by_currency: list[RefundsByCurrency]
    net_revenue_cny: Decimal | None
    actual_fifo_cost_cny: Decimal
    estimated_fifo_cost_cny: Decimal | None
    fifo_sales_cost_cny: Decimal | None
    return_cost_reversal_cny: Decimal | None
    cancel_actual_cost_reversal_cny: Decimal
    cancel_estimated_cost_reversal_cny: Decimal
    cancel_pending_quantity: int
    net_sales_cost_cny: Decimal | None
    unmatched_qty: int
    gross_profit_cny: Decimal | None
    known_expenses_cny: Decimal
    operating_expenses_cny: Decimal | None
    expense_items: list[ExpenseValue]
    inventory_impairment_cny: Decimal
    regular_impairment_cny: Decimal
    cancel_impairment_catchup_cny: Decimal
    operating_profit_cny: Decimal | None
    status: Literal["calculated", "provisional", "pending"]
    issues: list[str]


@dataclass
class CurrencySubtotal:
    count: int = 0
    pending: int = 0
    original: Decimal = ZERO
    converted: Decimal = ZERO


@dataclass(frozen=True)
class FifoSubtotal:
    actual: Decimal
    estimated: Decimal | None
    unmatched: int

    @property
    def total(self) -> Decimal | None:
        return None if self.estimated is None else self.actual + self.estimated


def month_bounds(month: date, timezone: ZoneInfo) -> tuple[datetime, datetime, date]:
    if month.year == 9999 and month.month == 12:
        raise BusinessError("report_month_out_of_range", 422)
    next_month = (
        date(month.year + 1, 1, 1)
        if month.month == 12
        else date(month.year, month.month + 1, 1)
    )
    return (
        as_database_time(datetime.combine(month, time.min, tzinfo=timezone)),
        as_database_time(datetime.combine(next_month, time.min, tzinfo=timezone)),
        next_month - timedelta(days=1),
    )


def rate_evidence(rate: ExchangeRate | None):
    if rate is None:
        return {}
    return {
        "rate_to_cny": rate.rate,
        "rate_revision": rate.revision,
        "rate_source": rate.source,
        "rate_quote_date": rate.quote_date,
        "rate_is_provisional": rate.provisional if rate.source else None,
    }


def currency_subtotals(rows, rates: dict[str, ExchangeRate], kind: str):
    buckets = defaultdict(CurrencySubtotal)
    issues = set()
    count = 0
    unresolved = False
    for row in rows:
        count += 1
        if row.currency is None:
            issues.add(f"{kind}_currency_pending")
            unresolved = True
            continue
        subtotal = buckets[row.currency]
        subtotal.count += 1
        amount = row.amount
        if amount is None:
            subtotal.pending += 1
            unresolved = True
            issues.add(f"{kind}_amount_pending")
            continue
        subtotal.original += amount
        converted = convert_cny(amount, row.currency, rates, kind, issues)
        if converted is None:
            subtotal.pending += 1
            unresolved = True
            continue
        subtotal.converted += converted

    total = (
        None if unresolved else sum((item.converted for item in buckets.values()), ZERO)
    )
    return count, total, buckets, issues


def convert_cny(
    amount: Decimal,
    currency: str,
    rates: dict[str, ExchangeRate],
    kind: str,
    issues: set[str],
) -> Decimal | None:
    if not amount or currency == "CNY":
        return amount
    rate = rates.get(currency)
    if rate is None:
        issues.add(f"{kind}_fx_pending")
        return None
    if rate.provisional:
        issues.add(f"{kind}_fx_provisional")
    return (amount * rate.rate).quantize(CENT, rounding=ROUND_HALF_UP)


def order_revenue(
    connection: Connection, tables: Tables, posted, rates: dict[str, ExchangeRate]
) -> tuple[int, Decimal | None, list[RevenueByCurrency], set[str]]:
    revision = tables["sales_order_revision"]
    rows = connection.execute(
        select(revision.c.source_order_amount.label("amount"), revision.c.currency)
        .select_from(
            posted.outerjoin(
                revision,
                and_(
                    revision.c.order_id == posted.c.id,
                    revision.c.revision_no == posted.c.applied_revision_no,
                ),
            )
        )
        .execution_options(yield_per=500)
    )
    count, total, buckets, issues = currency_subtotals(rows, rates, "sale")
    lines = []
    for currency, subtotal in sorted(buckets.items()):
        rate = rates.get(currency)
        lines.append(
            RevenueByCurrency(
                currency=currency,
                order_count=subtotal.count,
                known_original_amount=subtotal.original,
                amount_cny=None if subtotal.pending else subtotal.converted,
                pending_order_count=subtotal.pending,
                **rate_evidence(rate),
            )
        )
    return count, total, lines, issues


def attributed_refund_facts(tables: Tables, *columns):
    refund, origin = tables["sales_refund_revision"], tables["sales_order_revision"]
    return active_refund_facts(tables, *columns).join(
        origin,
        and_(
            origin.c.order_id == refund.c.order_id,
            origin.c.revision_no == refund.c.order_revision_no,
            origin.c.currency == refund.c.currency,
        )
    )


def refund_month_facts(
    tables: Tables, store_id: int | None, month: date, end: date, *columns
):
    refund, origin = tables["sales_refund_revision"], tables["sales_order_revision"]
    query = attributed_refund_facts(tables, *columns).where(
        refund.c.refunded_on >= month,
        refund.c.refunded_on <= end,
    )
    return query.where(origin.c.store_id == store_id) if store_id is not None else query


def monthly_refunds(
    connection: Connection,
    tables: Tables,
    store_id: int,
    month: date,
    month_end: date,
    rates: dict[str, ExchangeRate],
) -> tuple[int, Decimal | None, list[RefundsByCurrency], set[str]]:
    refund = tables["sales_refund_revision"]
    rows = connection.execute(
        refund_month_facts(
            tables, store_id, month, month_end, refund.c.amount, refund.c.currency
        ).execution_options(yield_per=500)
    )
    count, total, buckets, issues = currency_subtotals(rows, rates, "refund")
    lines = []
    for currency, subtotal in sorted(buckets.items()):
        rate = rates.get(currency)
        lines.append(
            RefundsByCurrency(
                currency=currency,
                refund_count=subtotal.count,
                original_amount=subtotal.original,
                amount_cny=None if subtotal.pending else subtotal.converted,
                pending_refund_count=subtotal.pending,
                **rate_evidence(rate),
            )
        )
    return count, total, lines, issues


def fifo_subtotals(connection: Connection, tables: Tables, posted, *, by_product=False, by_period=False):
    component = tables["sales_component"]
    detail, batch = tables["sale_cost_detail"], tables["inventory_batch"]
    shortage, open_shortage = tables["stock_shortage"], tables["open_shortage"]
    selected = (
        select(
            component.c.id,
            component.c.units,
            component.c.product_id,
            component.c.component_role,
            *([posted.c.report_month, posted.c.store_id] if by_period else []),
        )
        .select_from(
            posted.join(
                component,
                and_(
                    component.c.order_id == posted.c.id,
                    component.c.revision_no == posted.c.stock_revision_no,
                ),
            )
        )
        .cte("month_components")
    )
    # A provisional opening value must never become an actual zero-cost sale.
    unpriced = pending_batches(connection, tables)
    unknown_cost = batch.c.currency != "CNY"
    if unpriced:
        unknown_cost = or_(unknown_cost, batch.c.id.in_(unpriced))
    # Aggregate cost allocations to the component before joining shortages.
    allocations = (
        select(
            detail.c.component_id,
            func.sum(detail.c.quantity).label("matched"),
            func.sum(
                case((batch.c.currency == "CNY", detail.c.cost_amount), else_=ZERO)
            ).label("actual"),
            func.max(case((unknown_cost, 1), else_=0)).label(
                "unknown_cost"
            ),
        )
        .select_from(
            selected.join(detail, detail.c.component_id == selected.c.id).join(
                batch, batch.c.id == detail.c.batch_id
            )
        )
        .where(detail.c.valid_to_rev.is_(None))
        .group_by(detail.c.component_id)
        .subquery()
    )
    live_unmatched = func.coalesce(open_shortage.c.unmatched_qty, 0)
    # Cancelled units keep their original sale-month estimate. The reversal is a separate later event.
    unmatched = live_unmatched + func.coalesce(open_shortage.c.cancelled_qty, 0)
    matched = func.coalesce(allocations.c.matched, 0)
    trustworthy_estimate = and_(
        shortage.c.estimate_currency == "CNY",
        shortage.c.estimate_unit_cost.is_not(None),
    )
    if unpriced:
        trustworthy_estimate = and_(
            trustworthy_estimate,
            func.coalesce(shortage.c.estimate_batch_id, 0).not_in(unpriced),
        )
    unknown = or_(
        func.coalesce(allocations.c.unknown_cost, 0) == 1,
        live_unmatched < 0,
        matched + unmatched != selected.c.units,
        and_(
            unmatched > 0,
            or_(shortage.c.estimate_currency.is_(None), ~trustworthy_estimate),
        ),
    )
    dimensions = (selected.c.report_month, selected.c.store_id) if by_period else ()
    if by_product:
        dimensions += (selected.c.product_id, selected.c.component_role)
    totals = connection.execute(
        select(
            *dimensions,
            func.coalesce(func.sum(allocations.c.actual), ZERO).label("actual"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(unmatched > 0, trustworthy_estimate),
                            unmatched * shortage.c.estimate_unit_cost,
                        ),
                        else_=ZERO,
                    )
                ),
                ZERO,
            ).label("estimated"),
            func.coalesce(func.sum(func.greatest(unmatched, 0)), 0).label("unmatched"),
            func.coalesce(func.max(case((unknown, 1), else_=0)), 0).label("unknown"),
        )
        .select_from(
            selected.outerjoin(allocations, allocations.c.component_id == selected.c.id)
            .outerjoin(open_shortage, open_shortage.c.component_id == selected.c.id)
            .outerjoin(shortage, shortage.c.id == open_shortage.c.shortage_id)
        )
        .group_by(*dimensions)
    )
    return {
        tuple(row[: len(dimensions)]): FifoSubtotal(
            row.actual, None if row.unknown else row.estimated, int(row.unmatched)
        )
        for row in totals
    }


def monthly_fifo(connection: Connection, tables: Tables, posted) -> FifoSubtotal:
    return fifo_subtotals(connection, tables, posted)[()]


def month_order_query(
    tables: Tables, store_id: int | None, start: datetime, end: datetime
):
    order, account = tables["sales_order"], tables["source_account"]
    query = (
        select(
            order.c.id,
            order.c.applied_revision_no,
            order.c.stock_revision_no,
            order.c.store_id,
        )
        .select_from(order.join(account, account.c.id == order.c.source_account_id))
        .where(
            account.c.source_code == "jingzhi",
            order.c.order_scope == "sale",
            order.c.paid_at >= start,
            order.c.paid_at < end,
        )
    )
    return query.where(order.c.store_id == store_id) if store_id is not None else query


def awaiting_sale_count(connection: Connection, order, orders) -> int:
    return connection.scalar(
        orders.with_only_columns(func.count()).where(
            or_(
                order.c.stock_state != "posted",
                order.c.reason_code == "count_review_pending",
            ),
            order.c.refund_state != "refunded",
        )
    )


def profit_loss_scope(connection, tables, actor_id, store_id, *, confirm=False):
    permissions = (REPORT_READ, EXPENSE_PAYROLL)
    if confirm:
        permissions += (REPORT_CONFIRM,)
    if not all(
        has_permission(connection, tables, actor_id, code, store_id)
        for code in permissions
    ):
        raise BusinessError("report_permission_denied", 403)
    entity_id, _, timezone = business_calendar(connection, tables)
    store = tables["store"]
    name = connection.scalar(
        select(store.c.name).where(
            store.c.id == store_id, store.c.entity_id == entity_id
        )
    )
    if name is None:
        raise BusinessError("store_not_found", 404)
    return entity_id, name, timezone


def read_profit_loss(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    store_id: int,
    month_value: str,
) -> StoreProfitLoss:
    entity, name, timezone = profit_loss_scope(connection, tables, actor_id, store_id)
    return calculate_profit_loss(
        connection, tables, entity, store_id, name, month_start(month_value), timezone
    )


def calculate_profit_loss(
    connection, tables, entity_id, store_id, name, month, timezone
) -> StoreProfitLoss:
    start, end, month_end = month_bounds(month, timezone)
    today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
    order = tables["sales_order"]
    orders = month_order_query(tables, store_id, start, end)
    posted = orders.where(order.c.stock_state == "posted").cte("posted_month_orders")
    awaiting = awaiting_sale_count(connection, order, orders)
    rates = monthly_rates(
        connection, tables, entity_id, store_id, month, month_end, today
    )

    with localcontext(prec=48):
        order_count, revenue, by_currency, issues = order_revenue(
            connection, tables, posted, rates
        )
        refund_count, refunds, refund_lines, refund_issues = monthly_refunds(
            connection, tables, store_id, month, month_end, rates
        )
        issues.update(refund_issues)
        net_revenue = (
            revenue - refunds if revenue is not None and refunds is not None else None
        )
        if awaiting:
            issues.add("sales_pending_review")
        costs = monthly_fifo(connection, tables, posted)
        cost_total = costs.total
        return_costs = monthly_return_costs(connection, tables, store_id, start, end)
        reversed_cost = (
            None if None in return_costs.values() else sum(return_costs.values(), ZERO)
        )
        cancellations = monthly_cancellation_costs(
            connection, tables, store_id, start, end
        )
        cancel_actual = sum((item.actual for item in cancellations.values()), ZERO)
        cancel_estimated = sum(
            (item.estimated for item in cancellations.values()), ZERO
        )
        cancel_pending = sum(item.pending_quantity for item in cancellations.values())
        net_cost = (
            cost_total - reversed_cost - cancel_actual - cancel_estimated
            if cost_total is not None
            and reversed_cost is not None
            and not cancel_pending
            else None
        )
        if cancel_pending:
            issues.add("cancel_cost_pending")
        if reversed_cost is None:
            issues.add("return_cost_pending")
        if cost_total is None:
            issues.add("sales_cost_pending")
        elif costs.unmatched:
            issues.add("sales_cost_estimated")

        expense_items = store_values(connection, tables, store_id, month)
        known_expenses = sum(
            (
                item.effective_amount
                for item in expense_items
                if item.effective_amount is not None
            ),
            ZERO,
        )
        expense_total = known_expenses
        for item in expense_items:
            if item.effective_source == "override":
                continue
            if item.sync_state in {"pending", "review", "stale"}:
                issues.add(f"oa_expenses_{item.sync_state}")
            if item.effective_amount is None and item.sync_state != "empty":
                expense_total = None
        gross = (
            net_revenue - net_cost
            if net_revenue is not None and net_cost is not None
            else None
        )
        impairment, cancel_catchup = monthly_store_provision(
            connection, tables, store_id, month, min(month_end, today)
        )
        profit = (
            gross - expense_total - impairment
            if gross is not None and expense_total is not None
            else None
        )
        return StoreProfitLoss(
            store_id=str(store_id),
            store_name=name,
            month=month.isoformat()[:7],
            posted_order_count=order_count,
            pending_order_count=awaiting,
            revenue_cny=revenue,
            revenue_by_currency=by_currency,
            confirmed_refund_count=refund_count,
            refunds_cny=refunds,
            refunds_by_currency=refund_lines,
            net_revenue_cny=net_revenue,
            actual_fifo_cost_cny=costs.actual,
            estimated_fifo_cost_cny=costs.estimated,
            fifo_sales_cost_cny=cost_total,
            return_cost_reversal_cny=reversed_cost,
            cancel_actual_cost_reversal_cny=cancel_actual,
            cancel_estimated_cost_reversal_cny=cancel_estimated,
            cancel_pending_quantity=cancel_pending,
            net_sales_cost_cny=net_cost,
            unmatched_qty=costs.unmatched,
            gross_profit_cny=gross,
            known_expenses_cny=known_expenses,
            operating_expenses_cny=expense_total,
            expense_items=expense_items,
            inventory_impairment_cny=impairment,
            regular_impairment_cny=impairment - cancel_catchup,
            cancel_impairment_catchup_cny=cancel_catchup,
            operating_profit_cny=profit,
            status="pending"
            if profit is None
            else ("provisional" if issues else "calculated"),
            issues=sorted(issues),
        )
