"""Monthly impairment balances grouped by product or receipt batch."""

from calendar import monthrange
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, exists, func, literal, or_, select, union_all

from fifo_app.access import IMPAIRMENT_COMPANY_READ, IMPAIRMENT_READ
from fifo_app.costs import ZERO, confirmed_adjustment
from fifo_app.fifo import adjustment_removal_facts
from fifo_app.oa_client import month_start
from fifo_app.operations import (
    BusinessError,
    business_calendar,
    has_permission,
    stores_with_permissions,
    utc_now,
)
from fifo_app.provision_ledger import provision_entries

ReportScope = Literal["all", "store", "unallocated", "authorized"]
RESTORATIONS = ("return_restore", "cancel_restore")
MOVEMENT_AMOUNTS = (
    "opening_cny",
    "regular_cny",
    "catchup_cny",
    "writeoff_cny",
    "restored_cny",
    "other_cny",
    "closing_cny",
)


class ImpairmentAmounts(BaseModel):
    opening_cny: Decimal
    regular_cny: Decimal
    catchup_cny: Decimal
    new_cny: Decimal
    writeoff_cny: Decimal
    restored_cny: Decimal
    other_cny: Decimal
    closing_cny: Decimal


class ImpairmentProduct(BaseModel):
    product_id: str
    product_name: str
    local_sku: str | None
    batch_count: int
    youngest_days: int
    oldest_days: int
    remaining_qty: int
    remaining_cost_cny: Decimal | None = None
    book_value_cny: Decimal | None = None
    amounts: ImpairmentAmounts


class ImpairmentBatch(BaseModel):
    batch_id: str
    batch_no: str
    product_id: str
    product_name: str
    local_sku: str | None
    received_on: date
    age_days: int
    remaining_qty: int
    remaining_cost_cny: Decimal | None = None
    book_value_cny: Decimal | None = None
    amounts: ImpairmentAmounts


class ImpairmentStore(BaseModel):
    store_id: str
    store_name: str
    amounts: ImpairmentAmounts


class ImpairmentReport(BaseModel):
    month: str
    as_of: date
    scope: ReportScope
    store_id: str | None
    currency: Literal["CNY"] = "CNY"
    totals: ImpairmentAmounts
    unallocated_totals: ImpairmentAmounts | None
    stores: list[ImpairmentStore] = Field(default_factory=list)
    items: list[ImpairmentProduct | ImpairmentBatch]
    next_after_id: str | None


def authorize_report(connection, tables, actor, entity, scope, store_id):
    if (scope == "store") != (store_id is not None):
        raise BusinessError("impairment_scope_invalid", 422)
    company_read = has_permission(connection, tables, actor, IMPAIRMENT_COMPANY_READ)
    if scope == "authorized":
        codes = () if company_read else (IMPAIRMENT_READ,)
        stores = stores_with_permissions(connection, tables, actor, *codes)
        if not stores:
            raise BusinessError("report_permission_denied", 403)
        return stores
    if scope != "store":
        if not company_read:
            raise BusinessError("report_permission_denied", 403)
        return
    if not company_read and not has_permission(
        connection, tables, actor, IMPAIRMENT_READ, store_id
    ):
        raise BusinessError("report_permission_denied", 403)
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


def batch_candidates(tables, cutoff, product_id, search, *, batch_ids=None, product_ids=None):
    batch, product = tables["inventory_batch"], tables["product"]
    query = (
        select(
            batch.c.id.label("batch_id"),
            batch.c.batch_no,
            batch.c.product_id,
            batch.c.received_at,
            batch.c.quantity,
            batch.c.prior_stock_days,
            batch.c.voided_at,
            product.c.local_sku,
            product.c.name.label("product_name"),
        )
        .join(product, product.c.id == batch.c.product_id)
        .where(batch.c.received_at < cutoff)
    )
    if product_id is not None:
        query = query.where(batch.c.product_id == product_id)
    if product_ids is not None:
        query = query.where(batch.c.product_id.in_(product_ids))
    if batch_ids is not None:
        query = query.where(batch.c.id.in_(batch_ids))
    if search:
        query = query.where(
            or_(
                product.c.local_sku.contains(search, autoescape=True),
                product.c.name.contains(search, autoescape=True),
            )
        )
    return query.cte("impairment_batches")


def physical_batch_changes(tables, candidates, cutoff):
    sale, cancel, adjustment = (
        tables[name]
        for name in ("sale_cost_detail", "cancel_source", "inventory_adjustment")
    )
    loss = adjustment_removal_facts(tables).subquery()
    batch_ids = select(candidates.c.batch_id)
    changes = union_all(
        select(
            sale.c.batch_id,
            (-sale.c.quantity).label("quantity"),
            sale.c.matched_at.label("exit_at"),
        ).where(
            sale.c.batch_id.in_(batch_ids),
            sale.c.matched_at < cutoff,
            sale.c.valid_to_rev.is_(None),
        ),
        select(loss.c.batch_id, -loss.c.quantity, loss.c.effective_at).where(
            loss.c.batch_id.in_(batch_ids),
            loss.c.effective_at < cutoff,
            loss.c.quantity != 0,
        ),
        select(cancel.c.batch_id, cancel.c.quantity, literal(None))
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .where(
            cancel.c.batch_id.in_(batch_ids),
            cancel.c.valid_to_rev.is_(None),
            adjustment.c.kind == "unshipped_cancel",
            confirmed_adjustment(adjustment),
            adjustment.c.confirmed_at < cutoff,
        ),
    ).subquery()
    return (
        select(
            changes.c.batch_id,
            func.sum(changes.c.quantity).label("quantity"),
            func.max(changes.c.exit_at).label("last_exit"),
        )
        .group_by(changes.c.batch_id)
        .subquery()
    )


def has_batch_owner(tables, candidates, through, entity, store_id, store_ids):
    allocation, member, store = (
        tables[name] for name in ("batch_allocation", "batch_allocation_store", "store")
    )
    ranked = (
        select(
            allocation.c.id,
            allocation.c.batch_id,
            func.row_number()
            .over(
                partition_by=allocation.c.batch_id,
                order_by=allocation.c.revision.desc(),
            )
            .label("position"),
        )
        .where(
            allocation.c.batch_id.in_(select(candidates.c.batch_id)),
            allocation.c.effective_on <= through,
        )
        .subquery()
    )
    owner = (
        select(ranked.c.id)
        .select_from(
            ranked.join(member, member.c.allocation_id == ranked.c.id).join(
                store, store.c.id == member.c.store_id
            )
        )
        .where(
            ranked.c.batch_id == candidates.c.batch_id,
            ranked.c.position == 1,
            store.c.entity_id == entity,
        )
    )
    if store_id is not None:
        owner = owner.where(member.c.store_id == store_id)
    elif store_ids is not None:
        owner = owner.where(member.c.store_id.in_(store_ids))
    return exists(owner).correlate(candidates)


def batch_amounts(
    tables,
    month,
    through,
    candidates,
    *,
    store_id=None,
    store_ids=None,
    unallocated=False,
):
    entries = provision_entries(
        tables, through, store_id=store_id, store_ids=store_ids, unallocated=unallocated
    ).subquery()
    keys = (
        (entries.c.batch_id, entries.c.store_id)
        if store_ids is not None
        else (entries.c.batch_id,)
    )
    amount = entries.c.amount
    during = entries.c.business_date >= month
    kind = entries.c.movement_type
    accrual = and_(during, kind == "accrual")
    return (
        select(
            *keys,
            func.sum(case((~during, amount), else_=ZERO)).label("opening_cny"),
            func.sum(
                case((and_(accrual, ~entries.c.from_cancel), amount), else_=ZERO)
            ).label("regular_cny"),
            func.sum(
                case((and_(accrual, entries.c.from_cancel), amount), else_=ZERO)
            ).label("catchup_cny"),
            func.sum(
                case((and_(during, kind == "sale_writeoff"), -amount), else_=ZERO)
            ).label("writeoff_cny"),
            func.sum(
                case((and_(during, kind.in_(RESTORATIONS)), amount), else_=ZERO)
            ).label("restored_cny"),
            func.sum(
                case(
                    (
                        and_(
                            during,
                            kind.not_in(("accrual", "sale_writeoff", *RESTORATIONS)),
                        ),
                        amount,
                    ),
                    else_=ZERO,
                )
            ).label("other_cny"),
            func.sum(amount).label("closing_cny"),
            func.max(case((during, 1), else_=0)).label("month_activity"),
        )
        .where(amount != ZERO, entries.c.batch_id.in_(select(candidates.c.batch_id)))
        .group_by(*keys)
    )


def report_batches(
    tables,
    candidates,
    amounts,
    start,
    cutoff,
    through,
    entity,
    scope,
    store_id,
    store_ids,
    *,
    include_history=False,
):
    movements = physical_batch_changes(tables, candidates, cutoff)
    voided = candidates.c.voided_at < cutoff
    remaining = case(
        (voided, 0),
        else_=candidates.c.quantity + func.coalesce(movements.c.quantity, 0),
    )
    present = literal(True) if include_history else or_(
        remaining > 0, candidates.c.received_at >= start, movements.c.last_exit >= start
    )
    if scope != "all":
        owner = has_batch_owner(
            tables, candidates, through, entity, store_id, store_ids
        )
        present = and_(present, ~owner if scope == "unallocated" else owner)
    return (
        select(
            candidates.c.batch_id,
            candidates.c.batch_no,
            candidates.c.product_id,
            candidates.c.product_name,
            candidates.c.local_sku,
            candidates.c.received_at,
            candidates.c.prior_stock_days,
            case((voided, candidates.c.voided_at), else_=movements.c.last_exit).label(
                "last_exit"
            ),
            remaining.label("remaining_qty"),
            *(
                func.coalesce(amounts.c[name], ZERO).label(name)
                for name in MOVEMENT_AMOUNTS
            ),
        )
        .select_from(
            candidates.outerjoin(
                amounts, amounts.c.batch_id == candidates.c.batch_id
            ).outerjoin(movements, movements.c.batch_id == candidates.c.batch_id)
        )
        .where(
            or_(
                present,
                amounts.c.month_activity == 1,
                amounts.c.opening_cny != ZERO,
                amounts.c.closing_cny != ZERO,
            )
        )
        .cte("report_batches")
    )


def amount_sums(entries):
    return [
        func.coalesce(func.sum(entries.c[name]), ZERO).label(name)
        for name in MOVEMENT_AMOUNTS
    ]


def row_amounts(row):
    return ImpairmentAmounts(
        **{name: getattr(row, name) for name in MOVEMENT_AMOUNTS},
        new_cny=row.regular_cny + row.catchup_cny,
    )


def batch_age(row, through, timezone):
    received = row.received_at.replace(tzinfo=UTC).astimezone(timezone).date()
    last = (
        through
        if row.remaining_qty > 0 or row.last_exit is None
        else row.last_exit.replace(tzinfo=UTC).astimezone(timezone).date()
    )
    return received, row.prior_stock_days + (last - received).days


def product_rows(connection, batches, after_id, limit, through, timezone):
    identity = (batches.c.product_id, batches.c.product_name, batches.c.local_sku)
    rows = connection.execute(
        select(
            *identity,
            func.count().label("batch_count"),
            func.sum(batches.c.remaining_qty).label("remaining_qty"),
            *amount_sums(batches),
        )
        .where(batches.c.product_id > after_id)
        .group_by(*identity)
        .order_by(batches.c.product_id)
        .limit(limit + 1)
    ).all()
    page = rows[:limit]
    ages = defaultdict(list)
    if page:
        for batch in connection.execute(
            select(
                batches.c.product_id,
                batches.c.received_at,
                batches.c.last_exit,
                batches.c.remaining_qty,
                batches.c.prior_stock_days,
            ).where(batches.c.product_id.in_([row.product_id for row in page]))
        ):
            ages[batch.product_id].append(batch_age(batch, through, timezone)[1])
    return [
        ImpairmentProduct(
            product_id=str(row.product_id),
            product_name=row.product_name,
            local_sku=row.local_sku,
            batch_count=row.batch_count,
            youngest_days=min(ages[row.product_id]),
            oldest_days=max(ages[row.product_id]),
            remaining_qty=int(row.remaining_qty),
            amounts=row_amounts(row),
        )
        for row in page
    ], str(page[-1].product_id) if len(rows) > limit else None


def batch_rows(connection, batches, after_id, limit, through, timezone):
    rows = connection.execute(
        select(batches)
        .where(batches.c.batch_id > after_id)
        .order_by(batches.c.batch_id)
        .limit(limit + 1)
    ).all()
    items = []
    for row in rows[:limit]:
        received, age = batch_age(row, through, timezone)
        items.append(
            ImpairmentBatch(
                batch_id=str(row.batch_id),
                batch_no=row.batch_no,
                product_id=str(row.product_id),
                product_name=row.product_name,
                local_sku=row.local_sku,
                received_on=received,
                age_days=age,
                remaining_qty=int(row.remaining_qty),
                amounts=row_amounts(row),
            )
        )
    return items, items[-1].batch_id if len(rows) > limit else None


def read_impairment(
    connection,
    tables,
    actor,
    month_value,
    scope,
    store_id,
    product_id,
    search,
    after_id,
    limit,
    *,
    by_batch=False,
):
    entity, _, timezone = business_calendar(connection, tables)
    shops = authorize_report(connection, tables, actor, entity, scope, store_id)
    store_ids = [shop.id for shop in shops] if shops is not None else None
    now = utc_now().replace(tzinfo=UTC)
    local_day = now.astimezone(timezone).date()
    month = month_start(month_value)
    if month > local_day:
        raise BusinessError("impairment_month_in_future", 422)
    through = min(local_day, month.replace(day=monthrange(month.year, month.month)[1]))
    start = (
        datetime.combine(month, time.min, timezone).astimezone(UTC).replace(tzinfo=None)
    )
    cutoff = (
        min(now, datetime.combine(through + timedelta(days=1), time.min, timezone))
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    candidates = batch_candidates(tables, cutoff, product_id, search)
    amounts = batch_amounts(
        tables,
        month,
        through,
        candidates,
        store_id=store_id,
        store_ids=store_ids,
        unallocated=scope == "unallocated",
    ).subquery()
    store_amounts = amounts if shops is not None else None
    if store_amounts is not None:
        amounts = (
            select(
                store_amounts.c.batch_id,
                *(
                    func.sum(store_amounts.c[key]).label(key)
                    for key in MOVEMENT_AMOUNTS
                ),
                func.max(store_amounts.c.month_activity).label("month_activity"),
            )
            .group_by(store_amounts.c.batch_id)
            .subquery()
        )
    batches = report_batches(
        tables,
        candidates,
        amounts,
        start,
        cutoff,
        through,
        entity,
        scope,
        store_id,
        store_ids,
    )
    with localcontext(prec=48):
        totals = row_amounts(connection.execute(select(*amount_sums(batches))).one())
        unallocated = None
        if scope == "all":
            pending = batch_amounts(
                tables, month, through, candidates, unallocated=True
            ).subquery()
            unallocated = row_amounts(
                connection.execute(select(*amount_sums(pending))).one()
            )
        rows = batch_rows if by_batch or product_id is not None else product_rows
        items, next_id = rows(connection, batches, after_id, limit, through, timezone)
        subtotals = []
        if store_amounts is not None:
            by_shop = {
                row.store_id: row_amounts(row)
                for row in connection.execute(
                    select(
                        store_amounts.c.store_id, *amount_sums(store_amounts)
                    ).group_by(store_amounts.c.store_id)
                )
            }
            zero = ImpairmentAmounts(
                **{key: ZERO for key in (*MOVEMENT_AMOUNTS, "new_cny")}
            )
            subtotals = [
                ImpairmentStore(
                    store_id=str(shop.id),
                    store_name=shop.name,
                    amounts=by_shop.get(shop.id, zero),
                )
                for shop in shops
            ]
    return ImpairmentReport(
        month=month_value,
        as_of=through,
        scope=scope,
        store_id=str(store_id) if store_id is not None else None,
        totals=totals,
        unallocated_totals=unallocated,
        stores=subtotals,
        items=items,
        next_after_id=next_id,
    )
