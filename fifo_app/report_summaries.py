"""Consolidate current reports across the stores visible to the reader."""

from collections import defaultdict
from datetime import UTC
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel

from fifo_app.access import IMPAIRMENT_COMPANY_READ
from fifo_app.costs import ZERO
from fifo_app.expenses import EXPENSE_PAYROLL
from fifo_app.oa_client import month_start
from fifo_app.operations import (
    BusinessError,
    business_calendar,
    permission_scopes,
    stores_with_permissions,
    utc_now,
)
from fifo_app.product_margin import (
    PRODUCT_MARGIN_READ,
    MarginStatus,
    ProductMarginLine,
    calculate_product_margin,
)
from fifo_app.profit_loss import REPORT_READ, calculate_profit_loss, month_bounds
from fifo_app.provision_ledger import unallocated_accrual

Amount = Decimal | int | None
PROFIT_FIELDS = (
    "revenue_cny",
    "refunds_cny",
    "net_revenue_cny",
    "fifo_sales_cost_cny",
    "return_cost_reversal_cny",
    "cancel_actual_cost_reversal_cny",
    "cancel_estimated_cost_reversal_cny",
    "net_sales_cost_cny",
    "gross_profit_cny",
    "inventory_impairment_cny",
    "regular_impairment_cny",
    "cancel_impairment_catchup_cny",
    "operating_expenses_cny",
    "operating_profit_cny",
)
MARGIN_QUANTITIES = (
    "sale_units",
    "gift_units",
    "cancel_pending_quantity",
    "unmatched_qty",
)
MARGIN_AMOUNTS = (
    "revenue_cny",
    "refunds_cny",
    "net_revenue_cny",
    "actual_fifo_cost_cny",
    "estimated_fifo_cost_cny",
    "fifo_sales_cost_cny",
    "return_cost_reversal_cny",
    "cancel_actual_cost_reversal_cny",
    "cancel_estimated_cost_reversal_cny",
    "net_sales_cost_cny",
    "gift_cost_cny",
    "gross_profit_cny",
)
UNALLOCATED_AMOUNTS = ("unallocated_revenue_cny", "unallocated_refunds_cny")
STATUSES = ("calculated", "provisional", "pending")


class StoreSubtotal(BaseModel):
    store_id: str
    store_name: str
    amounts: dict[str, Amount]
    status: MarginStatus
    issues: list[str]


class ProfitLossSummary(BaseModel):
    month: str
    currency: Literal["CNY"] = "CNY"
    totals: dict[str, Amount]
    stores: list[StoreSubtotal]
    status: MarginStatus
    issues: list[str]
    unallocated_impairment_cny: Decimal | None = None
    totals_including_unallocated: dict[str, Amount] | None = None


class ProductMarginSummary(ProfitLossSummary):
    items: list[ProductMarginLine]
    next_after_product_id: str | None


def combined_status(statuses):
    return max(statuses, key=STATUSES.index, default="calculated")


def totals_for(rows, amount_fields, quantity_fields=()):
    amounts = dict.fromkeys(amount_fields, ZERO)
    quantities = dict.fromkeys(quantity_fields, 0)
    with localcontext(prec=48):
        for row in rows:
            for key, total in amounts.items():
                value = row[key]
                amounts[key] = None if total is None or value is None else total + value
            for key in quantities:
                quantities[key] += row[key]
    return {**amounts, **quantities}


def read_profit_loss_summary(connection, tables, actor_id, month_value):
    shops = stores_with_permissions(
        connection, tables, actor_id, REPORT_READ, EXPENSE_PAYROLL
    )
    if not shops:
        raise BusinessError("report_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    month = month_start(month_value)
    stores = []
    issues = set()
    for shop in shops:
        report = calculate_profit_loss(
            connection, tables, entity, shop.id, shop.name, month, timezone
        )
        stores.append(
            StoreSubtotal(
                store_id=str(shop.id),
                store_name=shop.name,
                amounts={key: getattr(report, key) for key in PROFIT_FIELDS},
                status=report.status,
                issues=report.issues,
            )
        )
        issues.update(report.issues)
    totals = totals_for((row.amounts for row in stores), PROFIT_FIELDS)
    unallocated = None
    expanded = None
    scopes = permission_scopes(connection, tables, actor_id)
    if {REPORT_READ, EXPENSE_PAYROLL} <= scopes.all_stores and IMPAIRMENT_COMPANY_READ in scopes.global_codes:
        _, _, month_end = month_bounds(month, timezone)
        today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
        unallocated = unallocated_accrual(connection, tables, month, min(month_end, today))
        if unallocated:
            expanded = totals.copy()
            with localcontext(prec=48):
                for key, change in (
                    ("inventory_impairment_cny", unallocated),
                    ("operating_profit_cny", -unallocated),
                ):
                    if expanded[key] is not None:
                        expanded[key] += change
    return ProfitLossSummary(
        month=month_value,
        stores=stores,
        totals=totals,
        status=combined_status(row.status for row in stores),
        issues=sorted(issues),
        unallocated_impairment_cny=unallocated,
        totals_including_unallocated=expanded,
    )


def read_product_margin_summary(
    connection, tables, actor_id, month_value, after_id, limit
):
    shops = stores_with_permissions(connection, tables, actor_id, PRODUCT_MARGIN_READ)
    if not shops:
        raise BusinessError("report_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    by_product = defaultdict(list)
    stores = []
    issues = set()
    for shop in shops:
        report = calculate_product_margin(
            connection, tables, entity, timezone, shop.id, month_value
        )
        lines = [item.model_dump() for item in report.items]
        for line in lines:
            by_product[int(line["product_id"])].append(line)
        issues.update(report.issues)
        stores.append(
            StoreSubtotal(
                store_id=str(shop.id),
                store_name=shop.name,
                amounts={
                    **totals_for(lines, MARGIN_AMOUNTS, MARGIN_QUANTITIES),
                    **{key: getattr(report, key) for key in UNALLOCATED_AMOUNTS},
                },
                status=report.status,
                issues=report.issues,
            )
        )
    product_ids = sorted(
        product_id for product_id in by_product if product_id > after_id
    )[: limit + 1]
    items = []
    for product_id in product_ids[:limit]:
        lines = by_product[product_id]
        first = lines[0]
        items.append(
            ProductMarginLine(
                product_id=first["product_id"],
                local_sku=first["local_sku"],
                product_name=first["product_name"],
                **totals_for(lines, MARGIN_AMOUNTS, MARGIN_QUANTITIES),
                status=combined_status(line["status"] for line in lines),
            )
        )
    return ProductMarginSummary(
        month=month_value,
        stores=stores,
        items=items,
        totals=totals_for(
            (row.amounts for row in stores), MARGIN_AMOUNTS + UNALLOCATED_AMOUNTS,
            MARGIN_QUANTITIES,
        ),
        status=combined_status(row.status for row in stores),
        issues=sorted(issues),
        next_after_product_id=str(product_ids[limit - 1])
        if len(product_ids) > limit
        else None,
    )
