"""Read the same active provision facts for balances and operating profit."""

from sqlalchemy import and_, case, func, or_, select

from fifo_app.costs import ZERO, confirmed_adjustment


def active_provision(movement, cancel, adjustment):
    return or_(
        movement.c.cancel_source_id.is_(None),
        and_(cancel.c.valid_to_rev.is_(None), confirmed_adjustment(adjustment)),
    )


def provision_entries(
    tables, through, *, store_id=None, store_ids=None, unallocated=False
):
    movement, share, cancel, adjustment = (
        tables[name]
        for name in (
            "provision_movement",
            "provision_share",
            "cancel_source",
            "inventory_adjustment",
        )
    )
    source = movement.outerjoin(
        cancel, cancel.c.id == movement.c.cancel_source_id
    ).outerjoin(
        adjustment,
        adjustment.c.id == cancel.c.adjustment_id,
    )
    amount = movement.c.amount
    if store_id is not None or store_ids is not None:
        source = source.join(
            share,
            and_(
                share.c.movement_id == movement.c.id,
                share.c.superseded_by_allocation_id.is_(None),
            ),
        )
        amount = share.c.amount
    elif unallocated:
        assigned = (
            select(func.sum(share.c.amount))
            .where(
                share.c.movement_id == movement.c.id,
                share.c.superseded_by_allocation_id.is_(None),
            )
            .correlate(movement)
        )
        amount -= func.coalesce(assigned.scalar_subquery(), ZERO)
    query = (
        select(
            movement.c.batch_id,
            movement.c.business_date,
            movement.c.movement_type,
            movement.c.cancel_source_id.is_not(None).label("from_cancel"),
            amount.label("amount"),
            *([share.c.store_id] if store_ids is not None else []),
        )
        .select_from(source)
        .where(
            movement.c.valid_to_rev.is_(None),
            movement.c.business_date <= through,
            active_provision(movement, cancel, adjustment),
        )
    )
    if store_id is not None:
        query = query.where(share.c.store_id == store_id)
    elif store_ids is not None:
        query = query.where(share.c.store_id.in_(store_ids))
    return query


def monthly_store_provision(connection, tables, store_id, month, month_end):
    entries = provision_entries(tables, month_end, store_id=store_id).subquery()
    return connection.execute(
        select(
            func.coalesce(func.sum(entries.c.amount), ZERO),
            func.coalesce(
                func.sum(case((entries.c.from_cancel, entries.c.amount), else_=ZERO)),
                ZERO,
            ),
        ).where(entries.c.business_date >= month, entries.c.movement_type == "accrual")
    ).one()


def unallocated_accrual(connection, tables, month, through):
    entries = provision_entries(tables, through, unallocated=True).subquery()
    return connection.scalar(
        select(func.coalesce(func.sum(entries.c.amount), ZERO))
        .where(entries.c.business_date >= month, entries.c.movement_type == "accrual")
    )
