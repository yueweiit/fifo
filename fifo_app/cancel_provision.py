"""Accrue the held days of stock restored by a warehouse cancellation."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import and_, case, func, select

from fifo_app.allocations import equal_provision_shares
from fifo_app.batch_provision_allocation import (
    allocation_on,
    allocation_versions,
    carry_balance,
)
from fifo_app.contracts import MONEY_STEP
from fifo_app.costs import ZERO, confirmed_adjustment
from fifo_app.fifo import adjustment_removals, prorated_cost
from fifo_app.operations import BusinessError
from fifo_app.provision_ledger import active_provision
from fifo_app.provision_rules import provision_rules, provision_terms
from fifo_app.provision_values import provision_layers
from fifo_app.returns import used_issue_parts

DAY = timedelta(days=1)


def business_day(value, timezone) -> date:
    return value.replace(tzinfo=UTC).astimezone(timezone).date()


@dataclass
class RestoredStock:
    source_id: int
    batch_id: int
    line_id: int
    quantity: int
    cost: Decimal
    restored: Decimal
    starts_on: date
    # A group may split when the shared safe quantity protects only some of its units.
    layers: list[tuple[int, Decimal]]
    unrounded_accrual: Decimal = ZERO
    accrued: Decimal = ZERO

    def accrue(self, eligible: int, rate: Decimal, cap: Decimal) -> Decimal:
        if eligible <= 0 or not rate or not self.cost:
            return ZERO
        unit_cost = self.cost / self.quantity
        limit, daily = unit_cost * cap, unit_cost * rate
        layers: list[tuple[int, Decimal]] = []

        def append(quantity, provision):
            if quantity and layers and layers[-1][1] == provision:
                layers[-1] = (layers[-1][0] + quantity, provision)
            elif quantity:
                layers.append((quantity, provision))

        for quantity, provision in self.layers:
            count = min(quantity, eligible)
            increment = min(daily, max(ZERO, limit - provision))
            append(count, provision + increment)
            append(quantity - count, provision)
            self.unrounded_accrual += count * increment
            eligible -= count
        self.layers = layers
        rounded = self.unrounded_accrual.quantize(MONEY_STEP, rounding=ROUND_HALF_UP)
        amount = rounded - self.accrued
        self.accrued = rounded
        return amount


def physical_cancel_sources(connection, tables, product_id, now):
    cancel, part, detail, adjustment = (
        tables[name]
        for name in (
            "cancel_source",
            "issue_part",
            "sale_cost_detail",
            "inventory_adjustment",
        )
    )
    return connection.execute(
        select(
            cancel.c.id,
            cancel.c.adjustment_id,
            cancel.c.batch_id,
            cancel.c.adjustment_line_id,
            cancel.c.quantity,
            cancel.c.cost_amount,
            cancel.c.issue_part_id,
            adjustment.c.confirmed_at,
            detail.c.matched_at,
            part.c.quantity.label("part_quantity"),
            part.c.writeoff_amount,
            part.c.movement_id,
        )
        .join(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .join(part, part.c.id == cancel.c.issue_part_id)
        .join(detail, detail.c.id == part.c.cost_detail_id)
        .where(
            cancel.c.product_id == product_id,
            cancel.c.valid_to_rev.is_(None),
            adjustment.c.kind == "unshipped_cancel",
            confirmed_adjustment(adjustment),
            adjustment.c.confirmed_at <= now,
        )
        .order_by(cancel.c.id)
    ).all()


def daily_inventory_changes(connection, tables, product_id, sources, now, timezone):
    batch, detail = tables["inventory_batch"], tables["sale_cost_detail"]
    arrivals, exits = defaultdict(Counter), defaultdict(Counter)
    batches = {}
    for row in connection.execute(
        select(batch.c.id, batch.c.received_at, batch.c.quantity)
        .where(
            batch.c.product_id == product_id,
            batch.c.voided_at.is_(None),
            batch.c.received_at <= now,
        )
        .order_by(batch.c.received_at.desc(), batch.c.id.desc())
    ):
        batches[row.id] = row.received_at
        arrivals[business_day(row.received_at, timezone)][row.id] += row.quantity
    for row in connection.execute(
        select(
            detail.c.batch_id,
            detail.c.quantity,
            detail.c.matched_at,
            detail.c.shortage_id,
        ).where(
            detail.c.product_id == product_id,
            detail.c.valid_to_rev.is_(None),
            detail.c.matched_at <= now,
        )
    ):
        # Purchases cover prior shortages immediately. Same-day sales follow the daily provision.
        changes = arrivals if row.shortage_id is not None else exits
        changes[business_day(row.matched_at, timezone)][row.batch_id] -= row.quantity
    for removal in adjustment_removals(connection, tables, product_id):
        if removal.effective_at <= now:
            exits[business_day(removal.effective_at, timezone)][removal.batch_id] -= (
                removal.quantity
            )
    for item in sources:
        exits[business_day(item.confirmed_at, timezone)][item.batch_id] += item.quantity
    return batches, arrivals, exits


def previously_protected_units(batches, balance, held, safe):
    """Reserve the safe-stock slots used by earlier confirmed holds on this date."""
    reserved = 0
    for batch_id in batches:
        safe = max(0, safe - balance[batch_id])
        protected = min(safe, held[batch_id])
        reserved += protected
        safe -= protected
        if not safe:
            break
    return reserved


def check_original_provision(connection, tables, sources, now, timezone):
    settings = tables["business_settings"]
    first_daily = connection.scalar(select(settings.c.provision_start_on).limit(1))
    today = business_day(now, timezone)
    untraced = [
        item
        for item in sources
        if item.movement_id is None
        and not (
            first_daily is not None
            and first_daily <= today
            and business_day(item.matched_at, timezone) == today
        )
    ]
    if not untraced:
        return
    movement, cancel, adjustment = (
        tables[name]
        for name in ("provision_movement", "cancel_source", "inventory_adjustment")
    )
    existing = defaultdict(list)
    for row in connection.execute(
        select(
            movement.c.batch_id,
            movement.c.business_date,
            movement.c.amount,
            adjustment.c.confirmed_at,
        )
        .outerjoin(cancel, cancel.c.id == movement.c.cancel_source_id)
        .outerjoin(adjustment, adjustment.c.id == cancel.c.adjustment_id)
        .where(
            movement.c.batch_id.in_({item.batch_id for item in untraced}),
            movement.c.valid_to_rev.is_(None),
            active_provision(movement, cancel, adjustment),
            movement.c.business_date
            <= max(business_day(item.matched_at, timezone) for item in untraced),
        )
    ):
        existing[row.batch_id].append(row)
    for item in untraced:
        issue_day = business_day(item.matched_at, timezone)
        balance = sum(
            (
                row.amount
                for row in existing[item.batch_id]
                if row.business_date <= issue_day
                and (row.confirmed_at is None or row.confirmed_at < item.matched_at)
            ),
            ZERO,
        )
        if balance:
            raise BusinessError("cancel_provision_source_requires_review")


def batch_owners(connection, tables, batch_ids, end, entity):
    allocation, membership, store = (
        tables[name] for name in ("batch_allocation", "batch_allocation_store", "store")
    )
    owners = defaultdict(dict)
    for row in connection.execute(
        select(
            allocation.c.batch_id,
            allocation.c.id,
            allocation.c.effective_on,
            store.c.id.label("store_id"),
        )
        .outerjoin(membership, membership.c.allocation_id == allocation.c.id)
        .outerjoin(
            store,
            and_(store.c.id == membership.c.store_id, store.c.entity_id == entity),
        )
        .where(allocation.c.batch_id.in_(batch_ids), allocation.c.effective_on <= end)
        .order_by(allocation.c.batch_id, allocation.c.revision.desc(), store.c.id)
    ):
        _, ids = owners[row.batch_id].setdefault(row.id, (row.effective_on, []))
        if row.store_id is not None:
            ids.append(row.store_id)
    return owners


def share_provision(
    connection, tables, movement_id, batch_id, kind, day, amount, owners, totals
):
    for allocation_id, (start, shops) in owners[batch_id].items():
        if start > day:
            continue
        if not shops:
            break
        key = allocation_id, kind
        previous = totals[key]
        totals[key] += amount
        before = equal_provision_shares(previous, shops)
        after = equal_provision_shares(totals[key], shops)
        rows = [
            {
                "movement_id": movement_id,
                "batch_id": batch_id,
                "allocation_id": allocation_id,
                "store_id": shop,
                "amount": after[shop] - before[shop],
            }
            for shop in shops
            if before[shop] != after[shop]
        ]
        if rows:
            connection.execute(tables["provision_share"].insert(), rows)
        return {row["store_id"] for row in rows}
    return set()


def insert_provision(
    connection,
    tables,
    *,
    item,
    amount,
    day,
    basis_day,
    version,
    policy,
    rule,
    owners,
    totals,
):
    movement = tables["provision_movement"]
    kind = "cancel_restore" if basis_day is None else "accrual"
    identifier = connection.execute(
        movement.insert().values(
            batch_id=item.batch_id,
            product_id=version[0],
            business_date=day,
            movement_type=kind,
            amount=amount,
            source_key=f"cancel:{item.source_id}:{basis_day or 'restore'}",
            calc_revision=version[1],
            policy_revision=policy.id if policy else None,
            rule_revision=rule.id if rule else None,
            cancel_source_id=item.source_id,
            basis_date=basis_day,
        )
    ).inserted_primary_key[0]
    stores = share_provision(
        connection,
        tables,
        identifier,
        item.batch_id,
        kind,
        basis_day or day,
        amount,
        owners,
        totals,
    )
    return stores if basis_day is not None else set()


def book_cancellation_provision(
    connection,
    tables,
    adjustment_id,
    product_id,
    version,
    now,
    timezone,
    entity,
    *,
    batch_ids=None,
):
    sources = physical_cancel_sources(connection, tables, product_id, now)
    if batch_ids is not None:
        sources = [
            source
            for source in sources
            if (source.confirmed_at, source.adjustment_id) <= (now, adjustment_id)
        ]
    current = [
        source
        for source in sources
        if source.adjustment_id == adjustment_id
        and (batch_ids is None or source.batch_id in batch_ids)
    ]
    if not current:
        return set()
    check_original_provision(connection, tables, current, now, timezone)
    used = used_issue_parts(
        connection,
        tables,
        {item.issue_part_id for item in current},
        through=(now, adjustment_id) if batch_ids is not None else None,
    )
    lots = defaultdict(list)
    for item in current:
        through, _ = used[item.issue_part_id]
        previous = through - item.quantity
        if previous < 0 or through > item.part_quantity:
            raise BusinessError("cancel_provision_source_requires_review")
        restored = prorated_cost(
            item.writeoff_amount, through, item.part_quantity
        ) - prorated_cost(item.writeoff_amount, previous, item.part_quantity)
        if restored > item.cost_amount:
            raise BusinessError("cancel_provision_source_requires_review")
        lots[item.batch_id].append(
            RestoredStock(
                item.id,
                item.batch_id,
                item.adjustment_line_id,
                item.quantity,
                item.cost_amount,
                restored,
                business_day(item.matched_at, timezone) + DAY,
                [(item.quantity, restored / item.quantity)],
            )
        )

    end = business_day(now, timezone)
    rules, policies = provision_rules(connection, tables, product_id, end)
    rule_days = [row.effective_on for row in rules]
    policy_days = [row.effective_on for row in policies]
    owners = batch_owners(connection, tables, set(lots), end, entity)
    totals, line_deltas = defaultdict(Decimal), defaultdict(Decimal)
    affected = set()

    def post(item, amount, basis_day, rule, policy):
        affected.update(
            insert_provision(
                connection,
                tables,
                item=item,
                amount=amount,
                day=end,
                basis_day=basis_day,
                version=(product_id, version),
                rule=rule,
                policy=policy,
                owners=owners,
                totals=totals,
            )
        )
        line_deltas[item.line_id] += amount

    for items in lots.values():
        for item in items:
            if item.restored:
                post(item, item.restored, None, None, None)

    first = min(item.starts_on for items in lots.values() for item in items)
    if first <= end:
        batches, arrivals, exits = daily_inventory_changes(
            connection, tables, product_id, sources, now, timezone
        )
        daily_held = defaultdict(Counter)
        for item in sources:
            if item.adjustment_id == adjustment_id:
                continue
            start = business_day(item.matched_at, timezone) + DAY
            stop = business_day(item.confirmed_at, timezone) + DAY
            if start < stop and stop > first:
                daily_held[max(start, first)][item.batch_id] += item.quantity
                daily_held[stop][item.batch_id] -= item.quantity
        balance, held = Counter(), Counter()
        for changes in (arrivals, exits):
            for day, quantities in changes.items():
                if day < first:
                    balance.update(quantities)
        day = first
        while day <= end:
            balance.update(arrivals.get(day, {}))
            held.update(daily_held.get(day, {}))
            rule_position = bisect_right(rule_days, day)
            policy_position = bisect_right(policy_days, day)
            rule = rules[rule_position - 1] if rule_position else None
            policy = policies[policy_position - 1] if policy_position else None
            safe, rate, cap = provision_terms(rule, policy)
            if rate:
                if safe and any(held.values()):
                    safe -= previously_protected_units(batches, balance, held, safe)
                for batch_id in batches:
                    safe = max(0, safe - balance[batch_id])
                    for item in lots.get(batch_id, ()):
                        if item.starts_on > day:
                            continue
                        protected = min(safe, item.quantity)
                        safe -= protected
                        amount = item.accrue(item.quantity - protected, rate, cap)
                        if amount:
                            post(item, amount, day, rule, policy)
            balance.update(exits.get(day, {}))
            day += DAY

    line = tables["inventory_adjustment_line"]
    for line_id, delta in line_deltas.items():
        connection.execute(
            line.update().where(line.c.id == line_id).values(provision_delta=delta)
        )
    cancel = tables["cancel_source"]
    for items in lots.values():
        for item in items:
            layers = provision_layers(
                item.quantity, item.cost, item.restored + item.accrued, item.layers
            )
            connection.execute(
                cancel.update()
                .where(cancel.c.id == item.source_id)
                .values(
                    provision_layers=[layer.serialized() for layer in layers],
                )
            )
    catchup_batches = {
        batch for batch, items in lots.items() if any(item.accrued for item in items)
    }
    if catchup_batches:
        changes = defaultdict(set)
        for versions in allocation_versions(
            connection, tables, catchup_batches, entity
        ).values():
            current = allocation_on(versions, end)
            if current and current.mode == "from_change_date" and current.stores:
                carry_balance(
                    connection, tables, current, product_id, version, end, changes
                )
        affected.update(
            shop for shops in changes.values() for shop in shops if shop is not None
        )
    return affected


def cancellation_provision_totals(connection, tables, adjustment_id):
    movement, cancel, share = (
        tables[name]
        for name in ("provision_movement", "cancel_source", "provision_share")
    )
    accrual = movement.c.movement_type == "accrual"
    assigned = (
        select(func.sum(share.c.amount))
        .where(
            share.c.movement_id == movement.c.id,
            share.c.superseded_by_allocation_id.is_(None),
        )
        .scalar_subquery()
    )
    return connection.execute(
        select(
            func.coalesce(
                func.sum(case((accrual, movement.c.amount), else_=ZERO)), ZERO
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            movement.c.movement_type == "cancel_restore",
                            movement.c.amount,
                        ),
                        else_=ZERO,
                    )
                ),
                ZERO,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (accrual, movement.c.amount - func.coalesce(assigned, ZERO)),
                        else_=ZERO,
                    )
                ),
                ZERO,
            ),
        )
        .join(cancel, cancel.c.id == movement.c.cancel_source_id)
        .where(
            cancel.c.adjustment_id == adjustment_id,
            cancel.c.valid_to_rev.is_(None),
            movement.c.valid_to_rev.is_(None),
        )
    ).one()
