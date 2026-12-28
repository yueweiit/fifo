"""Stock and provision facts for the financial attachments."""

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext

from pydantic import BaseModel
from sqlalchemy import case, func, select

from fifo_app.batch_provision_allocation import TRANSFER, allocation_on, allocation_versions
from fifo_app.costs import ZERO, actual_outbound_facts, confirmed_adjustment
from fifo_app.fifo import effective_unit_cost, prorated_cost, purchase_total
from fifo_app.impairment_report import (
    ImpairmentAmounts,
    authorize_report,
    batch_age,
    batch_amounts,
    batch_candidates,
    report_batches,
    row_amounts,
)
from fifo_app.operations import BusinessError, business_calendar, has_permission, utc_now
from fifo_app.provision_ledger import provision_entries
from fifo_app.report_statements import sum_known


class FinancialStockLine(BaseModel):
    batch_id: str
    batch_no: str
    product_id: str
    product_name: str
    local_sku: str | None
    owner_name: str
    owner_ids: tuple[int, ...]
    received_on: date
    age_days: int
    voided: bool
    original_qty: int | None
    sold_qty: int | None
    remaining_qty: int | None
    unit_cost: Decimal | None
    original_cost: Decimal | None
    sold_cost: Decimal | None
    remaining_cost: Decimal | None
    book_value: Decimal | None
    book_value_difference: Decimal | None
    transfer_in: Decimal
    transfer_out: Decimal
    amounts: ImpairmentAmounts


def outbound_costs(tables, batch_ids, cutoff):
    outbound = actual_outbound_facts(tables, batch_ids=batch_ids, end=cutoff)
    return (
        select(
            outbound.c.batch_id,
            func.sum(outbound.c.quantity).label("sold_qty"),
            case(
                (func.count(outbound.c.cost) == func.count(), func.sum(outbound.c.cost)),
                else_=None,
            ).label("sold_cost"),
            func.max(outbound.c.cancelled).label("cancelled"),
        )
        .group_by(outbound.c.batch_id)
        .subquery()
    )


def confirmed_return_costs(tables, batch_ids):
    source, line, adjustment = (
        tables[name] for name in ("return_source", "inventory_adjustment_line", "inventory_adjustment")
    )
    return (
        select(source.c.batch_id, func.sum(source.c.reversed_cost).label("returned_cost"))
        .join(line, line.c.id == source.c.adjustment_line_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(source.c.batch_id.in_(batch_ids), confirmed_adjustment(adjustment))
        .group_by(source.c.batch_id)
        .subquery()
    )


def stock_snapshot(
    connection, tables, entity, timezone, now, through, store_id, *,
    batch_ids=None, product_ids=None,
):
    month = through.replace(day=1)
    start = datetime.combine(month, time.min, timezone).astimezone(UTC).replace(tzinfo=None)
    cutoff = (
        min(now, datetime.combine(through + timedelta(days=1), time.min, timezone))
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    scope = "store" if store_id is not None else "all"
    candidates = batch_candidates(
        tables, cutoff, None, "", batch_ids=batch_ids, product_ids=product_ids
    )
    provisions = batch_amounts(tables, month, through, candidates, store_id=store_id).subquery()
    batches = report_batches(
        tables, candidates, provisions, start, cutoff, through, entity, scope, store_id, None,
        include_history=True,
    )
    batch_ids = select(batches.c.batch_id)
    outbound = outbound_costs(tables, batch_ids, cutoff)
    returned = confirmed_return_costs(tables, batch_ids)
    batch = tables["inventory_batch"]
    return connection.execute(
        select(
            batches,
            batch.c.quantity.label("original_qty"),
            batch.c.remaining_qty.label("live_qty"),
            batch.c.remaining_cost.label("live_cost"),
            batch.c.receipt_type,
            batch.c.purchase_price,
            batch.c.shipping_cost,
            batch.c.other_cost,
            batch.c.unit_cost,
            batch.c.currency,
            (batch.c.voided_at < cutoff).label("voided"),
            func.coalesce(outbound.c.sold_qty, 0).label("sold_qty"),
            case((outbound.c.batch_id.is_(None), ZERO), else_=outbound.c.sold_cost).label("sold_cost"),
            func.coalesce(outbound.c.cancelled, 0).label("cancelled"),
            returned.c.returned_cost,
        )
        .join(batch, batch.c.id == batches.c.batch_id)
        .outerjoin(outbound, outbound.c.batch_id == batches.c.batch_id)
        .outerjoin(returned, returned.c.batch_id == batches.c.batch_id)
        .order_by(batches.c.product_id, batches.c.received_at, batches.c.batch_id)
    ).all()


def stock_cost(row, is_today):
    if row.currency != "CNY":
        return None, None
    original = row.returned_cost if row.receipt_type == "return" else None
    if original is None:
        price = row.unit_cost if row.purchase_price is None else row.purchase_price
        original = purchase_total(row.original_qty, price, row.shipping_cost, row.other_cost)
    if row.remaining_qty == 0:
        return original, ZERO
    if not 0 < row.remaining_qty <= row.original_qty:
        return original, None
    if is_today and row.live_qty == row.remaining_qty and row.live_cost is not None:
        return original, row.live_cost
    if not row.cancelled:
        # Replay uses the cumulative rounded cost of consumed units.
        used = row.original_qty - row.remaining_qty
        return original, original - prorated_cost(original, used, row.original_qty)
    if row.sold_cost is not None and row.original_qty - row.sold_qty == row.remaining_qty:
        return original, original - row.sold_cost
    # Cancellation resets the cost basis. Where adjustments are also present,
    # a current balance cannot stand in for a historical cost balance.
    return original, None


def transfer_amounts(connection, tables, report_date, batch_ids, shop_names, store_id):
    entries = provision_entries(
        tables, report_date, store_id=store_id,
        store_ids=list(shop_names) if store_id is None else None,
    ).subquery()
    amount = entries.c.amount
    rows = connection.execute(
        select(
            entries.c.batch_id,
            func.sum(case((amount > ZERO, amount), else_=ZERO)),
            func.sum(case((amount < ZERO, -amount), else_=ZERO)),
        )
        .where(
            entries.c.batch_id.in_(batch_ids),
            entries.c.business_date >= report_date.replace(day=1),
            entries.c.movement_type == TRANSFER,
        )
        .group_by(entries.c.batch_id)
    )
    return {batch_id: (incoming, outgoing) for batch_id, incoming, outgoing in rows}


def read_financial_stock(connection, tables, actor, report_date, store_id):
    entity, _, timezone = business_calendar(connection, tables)
    now = utc_now().replace(tzinfo=UTC)
    today = now.astimezone(timezone).date()
    if report_date > today:
        raise BusinessError("financial_attachment_date_in_future", 422)
    if report_date.year < 1000:
        raise BusinessError("report_month_out_of_range", 422)
    company = store_id is None
    authorize_report(connection, tables, actor, entity, "all" if company else "store", store_id)
    can_see_stock = has_permission(connection, tables, actor, "inventory.read")
    can_see_cost = can_see_stock and has_permission(connection, tables, actor, "inventory.cost.read")
    store = tables["store"]
    shops = select(store.c.id, store.c.name).where(store.c.entity_id == entity)
    if not company:
        shops = shops.where(store.c.id == store_id)
    shop_names = dict(connection.execute(shops).tuples().all())
    rows = stock_snapshot(connection, tables, entity, timezone, now, report_date, store_id)
    if not rows:
        return []
    ids = [row.batch_id for row in rows]
    allocations = allocation_versions(connection, tables, ids, entity) if company else {}
    transfers = transfer_amounts(connection, tables, report_date, ids, shop_names, store_id)
    previous = {}
    with localcontext(prec=48):
        if company and can_see_cost:
            previous_date = report_date.replace(day=1) - timedelta(days=1)
            if previous_date.year >= 1000:
                for row in stock_snapshot(
                    connection, tables, entity, timezone, now, previous_date, None, batch_ids=ids
                ):
                    _, cost = stock_cost(row, False)
                    previous[row.batch_id] = None if cost is None else cost - row.closing_cny
        result = []
        for row in rows:
            allocation = allocation_on(allocations.get(row.batch_id, ()), report_date)
            owners = allocation.stores if allocation else (() if company else (store_id,))
            owner = "、".join(shop_names[key] for key in owners if key in shop_names) or "未分配"
            received, age = batch_age(row, report_date, timezone)
            original, remaining = stock_cost(row, report_date == today) if can_see_cost else (None, None)
            book = remaining - row.closing_cny if company and remaining is not None else None
            earlier = previous.get(row.batch_id, ZERO)
            incoming, outgoing = transfers.get(row.batch_id, (ZERO, ZERO))
            result.append(
                FinancialStockLine(
                    batch_id=str(row.batch_id),
                    batch_no=row.batch_no,
                    product_id=str(row.product_id),
                    local_sku=row.local_sku,
                    product_name=row.product_name,
                    owner_name=owner,
                    owner_ids=owners,
                    received_on=received,
                    age_days=age,
                    voided=bool(row.voided),
                    original_qty=row.original_qty if can_see_stock else None,
                    sold_qty=int(row.sold_qty) if can_see_stock else None,
                    remaining_qty=int(row.remaining_qty) if can_see_stock else None,
                    unit_cost=effective_unit_cost(original, row.original_qty) if original is not None else None,
                    original_cost=original,
                    sold_cost=row.sold_cost if can_see_cost and row.currency == "CNY" else None,
                    remaining_cost=remaining,
                    book_value=book,
                    book_value_difference=book - earlier if book is not None and earlier is not None else None,
                    transfer_in=incoming,
                    transfer_out=outgoing,
                    amounts=row_amounts(row),
                )
            )
    return result


def include_impairment_stock_values(connection, tables, actor, report, store_id, *, by_batch):
    if report.scope not in {"all", "store"} or not report.items:
        return report
    if not (
        has_permission(connection, tables, actor, "inventory.read")
        and has_permission(connection, tables, actor, "inventory.cost.read")
    ):
        return report
    entity, _, timezone = business_calendar(connection, tables)
    now = utc_now().replace(tzinfo=UTC)
    filters = (
        {"batch_ids": [int(item.batch_id) for item in report.items]} if by_batch
        else {"product_ids": [int(item.product_id) for item in report.items]}
    )
    grouped = defaultdict(list)
    is_today = report.as_of == now.astimezone(timezone).date()
    with localcontext(prec=48):
        for row in stock_snapshot(
            connection, tables, entity, timezone, now, report.as_of, store_id, **filters
        ):
            identifier = str(row.batch_id if by_batch else row.product_id)
            _, remaining = stock_cost(row, is_today)
            grouped[identifier].append(remaining)
        for item in report.items:
            costs = grouped.get(item.batch_id if by_batch else item.product_id)
            item.remaining_cost_cny = sum_known(costs) if costs else None
            if report.scope == "all" and item.remaining_cost_cny is not None:
                item.book_value_cny = item.remaining_cost_cny - item.amounts.closing_cny
    return report
