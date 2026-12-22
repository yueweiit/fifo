"""Close elapsed business days and book inventory impairment once per product."""

import argparse
import os
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import localcontext
from functools import partial
from time import sleep
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.exc import OperationalError

from fifo_app.batch_provision_allocation import reconcile_later_carries
from fifo_app.cancel_provision import (
    DAY,
    batch_owners,
    business_day,
    share_provision,
)
from fifo_app.costs import ZERO
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.fifo import prorated_cost
from fifo_app.operations import (
    BusinessError,
    active_actor,
    audit,
    business_calendar,
    has_permission,
    utc_now,
    write_transaction,
)
from fifo_app.provision_history import (
    accrued_share_balances,
    inventory_digest,
    physical_history,
)
from fifo_app.provision_rules import provision_rules, provision_terms
from fifo_app.provision_values import provision_layers, unpack_layers
from fifo_app.report_periods import lock_report_month, queue_report_refresh

RUN_PERMISSION = "inventory.provision.run"
HISTORY_REVIEW = "provision_inventory_history_requires_review"


def cutoff_after(day, timezone):
    return (
        datetime.combine(day + DAY, time.min, timezone)
        .astimezone(UTC)
        .replace(tzinfo=None)
    )


def take_layers(layers, quantity):
    taken, left = [], []
    for layer in layers:
        if not quantity:
            left.append(layer)
        elif layer.quantity <= quantity:
            taken.append(layer)
            quantity -= layer.quantity
        else:
            first, second = layer.split(quantity)
            taken.append(first)
            left.append(second)
            quantity = 0
    if quantity:
        raise BusinessError(HISTORY_REVIEW)
    return taken, left


def combine_layers(layers):
    result = []
    for layer in layers:
        if result and (result[-1].unit_cost, result[-1].unit_provision) == (
            layer.unit_cost,
            layer.unit_provision,
        ):
            previous = result.pop()
            layer = replace(
                layer,
                quantity=previous.quantity + layer.quantity,
                booked=previous.booked + layer.booked,
            )
        result.append(layer)
    return result


def posted_amount(layers):
    return sum((layer.booked for layer in layers), ZERO)


@dataclass
class DayPosting:
    connection: object
    tables: Tables
    product_id: int
    revision: int
    day: date
    rule: object
    policy: object
    owners: dict
    totals: dict
    report_stores: set[int]
    rebuilding: bool = False

    def movement(self, batch_id, kind, amount, source_key, cancel_source_id=None):
        movement = self.tables["provision_movement"]
        identifier = self.connection.execute(
            movement.insert().values(
                batch_id=batch_id,
                product_id=self.product_id,
                business_date=self.day,
                movement_type=kind,
                amount=amount,
                source_key=source_key,
                calc_revision=self.revision,
                policy_revision=self.policy.id if self.policy else None,
                rule_revision=self.rule.id if self.rule else None,
                cancel_source_id=cancel_source_id,
            )
        ).inserted_primary_key[0]
        if amount:
            affected = share_provision(
                self.connection,
                self.tables,
                identifier,
                batch_id,
                kind,
                self.day,
                amount,
                self.owners,
                self.totals,
            )
            if kind == "accrual":
                self.report_stores.update(affected)
        return identifier

    def sale(self, event, sold, prior_stock_days):
        part, detail = self.tables["issue_part"], self.tables["sale_cost_detail"]
        component_id = self.connection.scalar(
            select(detail.c.component_id).where(detail.c.id == event.source_id)
        )
        existing = self.connection.execute(
            select(part)
            .where(part.c.cost_detail_id == event.source_id)
            .order_by(part.c.part_no)
        ).all()
        total = posted_amount(sold)
        if existing:
            if sum(row.quantity for row in existing) != event.quantity:
                raise BusinessError(HISTORY_REVIEW)
            if any(row.movement_id is not None for row in existing):
                if sum((row.writeoff_amount for row in existing), ZERO) != total:
                    raise BusinessError(HISTORY_REVIEW)
                return {row.id: (row.quantity, row.writeoff_amount) for row in existing}
            if total and not self.rebuilding:
                returns = self.tables["return_source"]
                if (
                    self.connection.scalar(
                        select(returns.c.id)
                        .where(
                            returns.c.issue_part_id.in_([row.id for row in existing])
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    raise BusinessError("provision_return_source_requires_review")
        movement = self.movement(
            event.batch_id, "sale_writeoff", -total, f"daily:sale:{event.source_id}"
        )
        groups = {}
        if existing:
            for row in existing:
                layers, sold = take_layers(sold, row.quantity)
                amount = posted_amount(layers)
                self.connection.execute(
                    part.update()
                    .where(part.c.id == row.id)
                    .values(
                        movement_id=movement,
                        writeoff_amount=amount,
                        prior_stock_days=prior_stock_days,
                    )
                )
                groups[row.id] = (row.quantity, amount)
        else:
            for number, group in enumerate(sold, start=1):
                identifier = self.connection.execute(
                    part.insert().values(
                        cost_detail_id=event.source_id,
                        component_id=component_id,
                        product_id=self.product_id,
                        batch_id=event.batch_id,
                        part_no=number,
                        quantity=group.quantity,
                        prior_stock_days=prior_stock_days,
                        writeoff_amount=group.booked,
                        movement_id=movement,
                    )
                ).inserted_primary_key[0]
                groups[identifier] = (group.quantity, group.booked)
        return groups

    def restore_today(self, event, issue, previous):
        quantity, written_off = issue
        if previous + event.quantity > quantity:
            raise BusinessError(HISTORY_REVIEW)
        amount = prorated_cost(
            written_off, previous + event.quantity, quantity
        ) - prorated_cost(written_off, previous, quantity)
        existing = posted_amount(event.layers)
        if amount == existing:
            return event
        if existing or not event.layers:
            raise BusinessError(HISTORY_REVIEW)
        # An intraday cancellation had zero held days. Restore the preparation for its sale date after that day closes.
        layers = provision_layers(
            event.quantity,
            sum((item.unit_cost * item.quantity for item in event.layers), ZERO),
            amount,
        )
        movement = self.tables["provision_movement"]
        identifier = self.connection.execute(
            movement.insert().values(
                batch_id=event.batch_id,
                product_id=self.product_id,
                business_date=self.day,
                movement_type="cancel_restore",
                amount=amount,
                source_key=f"daily:cancel-restore:{event.source_id}",
                calc_revision=self.revision,
                cancel_source_id=event.source_id,
            )
        ).inserted_primary_key[0]
        share_provision(
            self.connection,
            self.tables,
            identifier,
            event.batch_id,
            "cancel_restore",
            self.day,
            amount,
            self.owners,
            self.totals,
        )
        cancel, line = (
            self.tables["cancel_source"],
            self.tables["inventory_adjustment_line"],
        )
        line_id = self.connection.scalar(
            select(cancel.c.adjustment_line_id).where(cancel.c.id == event.source_id)
        )
        self.connection.execute(
            cancel.update()
            .where(cancel.c.id == event.source_id)
            .values(
                provision_layers=[layer.serialized() for layer in layers],
            )
        )
        self.connection.execute(
            line.update()
            .where(line.c.id == line_id)
            .values(provision_delta=line.c.provision_delta + amount)
        )
        return replace(event, layers=tuple(layers))


def apply_events(events, positions, receipt_days, posting=None, *, prepare=None):
    sold_today, cancelled_today = {}, defaultdict(int)
    for index, event in events:
        if prepare is not None:
            event = prepare(event)
        batch = event.batch_id
        if event.kind in {"receipt", "cancel"}:
            if event.kind == "cancel" and event.issue_part_id in sold_today:
                event = posting.restore_today(
                    event,
                    sold_today[event.issue_part_id],
                    cancelled_today[event.issue_part_id],
                )
                cancelled_today[event.issue_part_id] += event.quantity
                yield index, event
            positions[batch] = combine_layers(
                [*positions.get(batch, ()), *event.layers]
            )
            continue
        sold, left = take_layers(positions.get(batch, ()), event.quantity)
        if left:
            positions[batch] = left
        else:
            positions.pop(batch, None)
        if posting is None:
            continue
        if event.kind == "adjustment":
            total = posted_amount(sold)
            if total:
                posting.movement(
                    batch,
                    "adjustment_release",
                    -total,
                    f"daily:adjustment:{event.source_id}",
                )
        else:
            received_on, carried_days = receipt_days[batch]
            sold_today.update(
                posting.sale(
                    event, sold, carried_days + (posting.day - received_on).days
                )
            )


def accrue_day(positions, receipt_days, batch_order, posting):
    safe, rate, cap = provision_terms(posting.rule, posting.policy)
    if not rate:
        return 0
    count = 0
    for batch in batch_order:
        current = positions.get(batch)
        if not current:
            continue
        quantity = sum(layer.quantity for layer in current)
        protected = min(safe, quantity)
        safe -= protected
        if protected == quantity or receipt_days[batch][0] == posting.day:
            continue
        eligible, held = take_layers(current, quantity - protected)
        updated = [layer.accrue(rate, cap) for layer in eligible]
        amount = posted_amount(updated) - posted_amount(eligible)
        positions[batch] = combine_layers([*updated, *held])
        if amount:
            posting.movement(
                batch, "accrual", amount, f"daily:accrual:{posting.day.isoformat()}"
            )
            count += 1
    return count


def settle_product(
    connection, tables, product_id, *, first, through, entity, timezone, actor, now
):
    product, checkpoint = tables["product"], tables["provision_checkpoint"]
    revision = connection.scalar(
        select(product.c.input_version)
        .where(product.c.id == product_id)
        .with_for_update()
    )
    if not revision:
        return 0, 0
    previous = connection.execute(
        select(checkpoint).where(checkpoint.c.product_id == product_id)
    ).one_or_none()
    start = previous.through_on + DAY if previous else first
    if start > through:
        return 0, 0
    days, receipt_days, batch_order = physical_history(
        connection, tables, product_id, cutoff_after(through, timezone), timezone
    )
    if previous:
        if inventory_digest(days, previous.through_on) != previous.inventory_digest:
            raise BusinessError(HISTORY_REVIEW)
        positions = {
            int(batch): unpack_layers(layers)
            for batch, layers in previous.layers.items()
        }
    else:
        positions = {}
        for historic in sorted(day for day in days if day < start):
            for _ in apply_events(enumerate(days[historic]), positions, receipt_days):
                pass
    rules, policies = provision_rules(connection, tables, product_id, through)
    rule_days, policy_days = (
        [row.effective_on for row in rules],
        [row.effective_on for row in policies],
    )
    owners = batch_owners(connection, tables, set(batch_order), through, entity)
    totals = accrued_share_balances(connection, tables, product_id)
    report_days = defaultdict(set)
    day, accruals = start, 0
    while day <= through:
        items = days.get(day, [])
        rule_pos, policy_pos = (
            bisect_right(rule_days, day),
            bisect_right(policy_days, day),
        )
        rule, policy = (
            rules[rule_pos - 1] if rule_pos else None,
            policies[policy_pos - 1] if policy_pos else None,
        )
        posting = DayPosting(
            connection,
            tables,
            product_id,
            revision,
            day,
            rule,
            policy,
            owners,
            totals,
            report_days[day.replace(day=1)],
        )
        arrivals, departures = [], []
        for index, event in enumerate(items):
            (arrivals if event.kind in {"receipt", "shortage"} else departures).append(
                (index, event)
            )
        for _ in apply_events(arrivals, positions, receipt_days, posting):
            pass
        accruals += accrue_day(positions, receipt_days, batch_order, posting)
        for index, event in apply_events(departures, positions, receipt_days, posting):
            items[index] = event
        day += DAY
    values = {
        "through_on": through,
        "inventory_digest": inventory_digest(days, through),
        "recorded_at": now,
        "layers": {
            str(batch): [layer.serialized() for layer in layers]
            for batch, layers in positions.items()
        },
    }
    connection.execute(
        insert(checkpoint)
        .values(product_id=product_id, **values)
        .on_duplicate_key_update(**values)
    )
    reconcile_later_carries(
        connection,
        tables,
        set(batch_order),
        product_id,
        revision,
        start,
        entity,
        report_days,
    )
    for month, stores in sorted(report_days.items()):
        if stores:
            period = lock_report_month(connection, tables, entity, month)
            for store in sorted(stores, key=lambda value: value or 0):
                scope = f"store:{store}" if store is not None else "company"
                queue_report_refresh(
                    connection,
                    tables,
                    period,
                    "inventory_daily_provision",
                    f"{product_id}:{through.isoformat()}:{month.isoformat()}:{store}",
                    revision,
                    scope,
                )
    audit(
        connection,
        tables,
        request_id=uuid4().hex,
        actor_id=actor,
        actor_type="task",
        action="inventory.provision.run",
        entity_type="product",
        entity_id=product_id,
        recorded_at=now,
        values={
            "first_on": start.isoformat(),
            "through_on": through.isoformat(),
            "accruals": accruals,
        },
    )
    return (through - start).days + 1, accruals


def run_provision(
    engine, tables, login, *, first_on=None, through_on=None, scheduled=False, now=None
):
    now = now or utc_now()

    def prepare(connection):
        entity, started, timezone = business_calendar(
            connection, tables, for_update=True
        )
        actor = active_actor(connection, tables, login)
        if not has_permission(connection, tables, actor, RUN_PERMISSION):
            raise BusinessError("provision_run_permission_denied", 403)
        local = now.replace(tzinfo=UTC).astimezone(timezone)
        completed = local.date() - DAY
        through = through_on or (
            completed - DAY if scheduled and local.hour < 1 else completed
        )
        if through > completed:
            raise BusinessError("provision_day_still_open")
        settings = tables["business_settings"]
        saved = connection.scalar(
            select(settings.c.provision_start_on).where(settings.c.id == entity)
        )
        business_start = business_day(started, timezone)
        if first_on is not None and (
            first_on < business_start or (saved is not None and saved != first_on)
        ):
            raise BusinessError("provision_start_date_conflict")
        if saved is None and first_on is None and scheduled and local.hour < 1:
            return None
        first = saved or first_on or through
        if first > through or first < business_start:
            return None
        if saved is None:
            connection.execute(
                settings.update()
                .where(settings.c.id == entity)
                .values(provision_start_on=first)
            )
        return first, through, entity, timezone, actor

    schedule = write_transaction(engine, prepare)
    if schedule is None:
        return {"products": 0, "days": 0, "accruals": 0, "review": {}}
    first, through, entity, timezone, actor = schedule
    batch, checkpoint = tables["inventory_batch"], tables["provision_checkpoint"]
    with engine.connect() as connection:
        products = sorted(
            connection.scalars(
                select(batch.c.product_id)
                .where(
                    batch.c.received_at < cutoff_after(through, timezone),
                    batch.c.voided_at.is_(None),
                )
                .union(select(checkpoint.c.product_id))
            )
        )
    result = {"products": 0, "days": 0, "accruals": 0, "review": {}}
    for product_id in products:
        try:
            with localcontext(prec=48):
                days, accruals = write_transaction(
                    engine,
                    partial(
                        settle_product,
                        tables=tables,
                        product_id=product_id,
                        first=first,
                        through=through,
                        entity=entity,
                        timezone=timezone,
                        actor=actor,
                        now=now,
                    ),
                )
        except BusinessError as error:
            result["review"][str(product_id)] = error.code
        else:
            result["products"] += int(days > 0)
            result["days"] += days
            result["accruals"] += accruals
    return result


def main() -> int:
    import json

    parser = argparse.ArgumentParser(
        description="Close business days for the FIFO inventory provision ledger"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run once through the last completed business day",
    )
    parser.add_argument(
        "--from-date",
        type=date.fromisoformat,
        help="Set the regular provision start date on the first run",
    )
    parser.add_argument(
        "--through",
        type=date.fromisoformat,
        help="Run once through this completed business day, inclusive",
    )
    options = parser.parse_args()
    once = options.once or options.through is not None
    try:
        engine = create_db_engine(database_url())
        try:
            tables = Tables(engine)
            previous = None
            while True:
                try:
                    result = run_provision(
                        engine,
                        tables,
                        os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev"),
                        first_on=options.from_date,
                        through_on=options.through,
                        scheduled=not once,
                    )
                except OperationalError:
                    if once:
                        raise
                    print("status=provision_database_retry", flush=True)
                    sleep(60)
                    continue
                if result != previous or result["products"]:
                    print(json.dumps(result), flush=True)
                previous = result
                if once:
                    return int(bool(result["review"]))
                sleep(60)
        finally:
            engine.dispose()
    except KeyboardInterrupt:
        return 0
    except BusinessError as error:
        print(f"status={error.code}", flush=True)
    except Exception:  # noqa: BLE001 - Keep database credentials out of worker logs.
        print("status=provision_worker_failed", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
