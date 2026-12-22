"""Publish the store shares and balance transfers for batch ownership changes."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched
from uuid import uuid4

from sqlalchemy import and_, func, or_, select

from fifo_app.allocations import equal_provision_shares
from fifo_app.costs import ZERO
from fifo_app.provision_ledger import active_provision

TRANSFER = "allocation_transfer"


@dataclass(frozen=True)
class AllocationVersion:
    id: int
    batch_id: int
    revision: int
    mode: str
    effective_on: date
    recorded_at: datetime
    reason: str
    request_key: str | None
    request_signature: str | None
    stores: tuple[int, ...]


def allocation_versions(connection, tables, batch_ids, entity):
    allocation, member, store = (
        tables[name] for name in ("batch_allocation", "batch_allocation_store", "store")
    )
    groups = {}
    for row in connection.execute(
        select(allocation, store.c.id.label("shop_id"))
        .outerjoin(member, member.c.allocation_id == allocation.c.id)
        .outerjoin(
            store, and_(store.c.id == member.c.store_id, store.c.entity_id == entity)
        )
        .where(allocation.c.batch_id.in_(batch_ids))
        .order_by(allocation.c.batch_id, allocation.c.revision.desc(), store.c.id)
    ):
        _, shops = groups.setdefault(row.id, (row, []))
        if row.shop_id is not None:
            shops.append(row.shop_id)
    history = defaultdict(list)
    for row, shops in groups.values():
        history[row.batch_id].append(
            AllocationVersion(
                row.id,
                row.batch_id,
                row.revision,
                row.mode,
                row.effective_on,
                row.recorded_at,
                row.reason,
                row.request_key,
                row.request_signature,
                tuple(shops),
            )
        )
    return history


def allocation_on(versions, day):
    return next((version for version in versions if version.effective_on <= day), None)


def movement_facts(tables, batch_id):
    movement, cancel, adjustment = (
        tables[name]
        for name in ("provision_movement", "cancel_source", "inventory_adjustment")
    )
    return (
        select(
            movement.c.id,
            movement.c.business_date,
            movement.c.basis_date,
            movement.c.movement_type,
            movement.c.amount,
            movement.c.source_key,
            cancel.c.adjustment_id.label("cancellation_id"),
        )
        .outerjoin(cancel, cancel.c.id == movement.c.cancel_source_id)
        .outerjoin(
            adjustment,
            adjustment.c.id == cancel.c.adjustment_id,
        )
        .where(
            movement.c.batch_id == batch_id,
            movement.c.valid_to_rev.is_(None),
            active_provision(movement, cancel, adjustment),
        )
    )


def rounding_period(row):
    if row.cancellation_id is not None:
        return row.movement_type, "cancel", row.cancellation_id
    if row.source_key.startswith("daily:"):
        return row.movement_type, "daily", None
    return row.movement_type, "movement", row.id


def insert_shares(connection, share, rows):
    for chunk in batched(rows, 1000):
        connection.execute(share.insert(), list(chunk))


def affected_scope(changes, day, before, after):
    scopes = changes[day.replace(day=1)]
    scopes.update(
        shop
        for shop in before.keys() | after.keys()
        if before.get(shop, ZERO) != after.get(shop, ZERO)
    )
    if sum(before.values(), ZERO) != sum(after.values(), ZERO):
        scopes.add(None)


def reassign_shares(connection, tables, version, changes):
    share = tables["provision_share"]
    facts = movement_facts(tables, version.batch_id).subquery()
    attribution_day = func.coalesce(facts.c.basis_date, facts.c.business_date)
    affected = select(facts).where(attribution_day >= version.effective_on).subquery()
    before = defaultdict(Counter)
    for row in connection.execute(
        select(share.c.movement_id, share.c.store_id, share.c.amount)
        .join(affected, affected.c.id == share.c.movement_id)
        .where(share.c.superseded_by_allocation_id.is_(None))
    ):
        before[row.movement_id][row.store_id] += row.amount
    connection.execute(
        share.update()
        .where(
            share.c.movement_id.in_(select(affected.c.id)),
            share.c.superseded_by_allocation_id.is_(None),
        )
        .values(superseded_by_allocation_id=version.id)
    )
    totals = defaultdict(lambda: ZERO)
    rows = []
    for fact in connection.execute(
        select(affected).order_by(
            affected.c.business_date,
            func.coalesce(affected.c.basis_date, affected.c.business_date),
            affected.c.id,
        )
    ):
        after = {}
        # A handover is rebuilt from the opening balance at its effective date.
        if fact.amount:
            period = rounding_period(fact)
            previous = equal_provision_shares(totals[period], version.stores)
            totals[period] += fact.amount
            cumulative = equal_provision_shares(totals[period], version.stores)
            after = {shop: cumulative[shop] - previous[shop] for shop in version.stores}
            rows.extend(
                {
                    "movement_id": fact.id,
                    "batch_id": version.batch_id,
                    "allocation_id": version.id,
                    "store_id": shop,
                    "amount": amount,
                }
                for shop, amount in after.items()
                if amount
            )
        affected_scope(changes, fact.business_date, before[fact.id], after)
    insert_shares(connection, share, rows)


def carry_balance(
    connection, tables, version, product_id, stock_revision, day, changes
):
    """Transfer the still-carried provision without adding company provision or expense."""
    ledger = movement_facts(tables, version.batch_id).subquery()
    on_day = ledger.c.business_date == day
    # A same-day catch-up may recognize earlier held days under the old owners.
    relevant = (
        select(ledger)
        .where(
            or_(
                ledger.c.business_date < day,
                and_(
                    on_day,
                    or_(
                        and_(
                            ledger.c.movement_type == TRANSFER,
                            ledger.c.source_key.like("allocation:%"),
                            ledger.c.amount == ZERO,
                        ),
                        and_(
                            ledger.c.movement_type == "accrual",
                            ledger.c.basis_date < day,
                        ),
                    ),
                ),
            )
        )
        .subquery()
    )
    total = connection.scalar(select(func.coalesce(func.sum(relevant.c.amount), ZERO)))
    share = tables["provision_share"]
    carried = {
        (row.allocation_id, row.store_id): row.amount
        for row in connection.execute(
            select(
                share.c.allocation_id,
                share.c.store_id,
                func.sum(share.c.amount).label("amount"),
            )
            .join(relevant, relevant.c.id == share.c.movement_id)
            .where(share.c.superseded_by_allocation_id.is_(None))
            .group_by(share.c.allocation_id, share.c.store_id)
        )
    }
    target = {
        (version.id, shop): amount
        for shop, amount in equal_provision_shares(total, version.stores).items()
    }
    offsets = {
        key: target.get(key, ZERO) - carried.get(key, ZERO)
        for key in carried.keys() | target.keys()
    }
    if not any(offsets.values()):
        return
    movement = tables["provision_movement"]
    identifier = connection.execute(
        movement.insert().values(
            batch_id=version.batch_id,
            product_id=product_id,
            business_date=day,
            movement_type=TRANSFER,
            amount=ZERO,
            source_key=f"allocation:{version.id}:{uuid4().hex}",
            calc_revision=stock_revision,
        )
    ).inserted_primary_key[0]
    insert_shares(
        connection,
        share,
        [
            {
                "movement_id": identifier,
                "batch_id": version.batch_id,
                "allocation_id": allocation_id,
                "store_id": shop,
                "amount": amount,
            }
            for (allocation_id, shop), amount in sorted(offsets.items())
            if amount
        ],
    )
    delta = Counter()
    for (_, shop), amount in offsets.items():
        delta[shop] += amount
    affected_scope(changes, day, {}, delta)


def reconcile_later_carries(
    connection, tables, batch_ids, product_id, stock_revision, after, entity, changes
):
    if not batch_ids:
        return
    histories = allocation_versions(connection, tables, batch_ids, entity)
    movement = tables["provision_movement"]
    transfer_days = defaultdict(set)
    for row in connection.execute(
        select(movement.c.batch_id, movement.c.business_date)
        .distinct()
        .where(
            movement.c.batch_id.in_(batch_ids),
            movement.c.movement_type == TRANSFER,
            movement.c.business_date > after,
            movement.c.valid_to_rev.is_(None),
            movement.c.source_key.like("allocation:%"),
            movement.c.amount == ZERO,
        )
    ):
        transfer_days[row.batch_id].add(row.business_date)
    for batch, versions in histories.items():
        dates = transfer_days[batch] | {
            rule.effective_on
            for rule in versions
            if rule.effective_on > after and rule.mode == "from_change_date"
        }
        for day in sorted(dates):
            version = allocation_on(versions, day)
            if (
                version is not None
                and version.mode == "from_change_date"
                and version.stores
            ):
                carry_balance(
                    connection,
                    tables,
                    version,
                    product_id,
                    stock_revision,
                    day,
                    changes,
                )
