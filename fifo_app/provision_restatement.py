"""Replay settled provision days after a FIFO revision."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from decimal import localcontext

from sqlalchemy import and_, func, or_, select

from fifo_app.batch_provision_allocation import (
    allocation_on,
    allocation_versions,
    reconcile_later_carries,
)
from fifo_app.cancel_provision import (
    batch_owners,
    book_cancellation_provision,
    business_day,
)
from fifo_app.cost_replay import CostReplay, report_month
from fifo_app.costs import ZERO
from fifo_app.daily_provision import DayPosting, accrue_day, apply_events, cutoff_after
from fifo_app.fifo import load_fifo_history
from fifo_app.operations import BusinessError
from fifo_app.provision_history import (
    accrued_share_balances,
    inventory_digest,
    physical_history,
)
from fifo_app.provision_rules import provision_rules
from fifo_app.provision_values import provision_layers, unpack_layers
from fifo_app.returns import ReturnPosting, restore_return_provision


def original_checkpoint(connection, tables, product, timezone):
    checkpoint = tables["provision_checkpoint"]
    saved = connection.execute(
        select(checkpoint).where(checkpoint.c.product_id == product)
    ).one_or_none()
    if saved is None:
        return None, None
    days, _, _ = physical_history(
        connection, tables, product, cutoff_after(saved.through_on, timezone), timezone
    )
    if inventory_digest(days, saved.through_on) != saved.inventory_digest:
        raise BusinessError("purchase_cost_provision_requires_review")
    settings, movement = tables["business_settings"], tables["provision_movement"]
    first = connection.scalar(select(settings.c.provision_start_on).limit(1))
    if first is None:
        first = (
            connection.scalar(
                select(func.min(movement.c.business_date)).where(
                    movement.c.product_id == product,
                    movement.c.valid_to_rev.is_(None),
                    movement.c.source_key.like("daily:%"),
                )
            )
            or saved.through_on
        )
    return first, saved.through_on


def provision_checkpoints(connection, tables, products, start, timezone):
    if not products:
        return {}
    checkpoint = tables["provision_checkpoint"]
    saved = connection.execute(
        select(checkpoint).where(checkpoint.c.product_id.in_(products))
    ).all()
    return {
        row.product_id: (
            *original_checkpoint(connection, tables, row.product_id, timezone),
            row.inventory_digest,
        )
        for row in saved
        if start < cutoff_after(row.through_on, timezone)
    }


def refresh_provision(
    connection,
    tables,
    product,
    version,
    checkpoint,
    calendar,
    actor,
    request_id,
    now,
    changes,
    *,
    conflict_code,
):
    first, through, previous_digest = checkpoint
    timezone = calendar[2]
    days, _, _ = physical_history(
        connection, tables, product, cutoff_after(through, timezone), timezone
    )
    if inventory_digest(days, through) == previous_digest:
        return
    history = load_fifo_history(connection, tables, product)
    pricing = CostReplay(connection, tables, product, {})
    # Physical return and cancellation layers need separate reconciliation.
    if pricing.returns or any(
        item.batch_id is not None for item in history.cancellations
    ):
        raise BusinessError(conflict_code)
    pricing.batches = {batch.id: batch for batch in history.batches}
    pricing.changed = set(pricing.batches)
    with localcontext(prec=48):
        ProvisionRestatement(
            connection,
            tables,
            product,
            pricing,
            version,
            calendar,
            now,
            actor,
            request_id,
            changes,
        ).run(first, through)


class RepricedDay(DayPosting):
    def __init__(self, job, day, rule, policy, totals, owners, positions):
        super().__init__(
            job.connection,
            job.tables,
            job.product,
            job.version,
            day,
            rule,
            policy,
            owners,
            totals,
            job.changes[day.replace(day=1)],
            rebuilding=True,
        )
        self.job = job
        self.positions = positions

    def movement(self, batch_id, kind, amount, source_key, cancel_source_id=None):
        if batch_id in self.job.pricing.changed:
            if amount:
                self.report_stores.add(None)
                for start, shops in self.owners[batch_id].values():
                    if start <= self.day:
                        self.report_stores.update(shops)
                        break
            return super().movement(
                batch_id, kind, amount, source_key, cancel_source_id
            )
        return None

    def sale(self, event, sold, prior_stock_days):
        if event.batch_id not in self.job.pricing.changed:
            return {}
        groups = super().sale(event, sold, prior_stock_days)
        for batch in {
            batch
            for part in groups
            for batch in self.job.same_day_returns.get(part, ())
        }:
            if batch in self.positions and self.job.return_ready(batch):
                if (
                    sum(layer.quantity for layer in self.positions[batch])
                    != self.job.pricing.batches[batch].quantity
                ):
                    raise BusinessError("purchase_cost_provision_requires_review")
                self.positions[batch] = self.job.restore_return(batch)
        return groups

    def restore_today(self, event, issue, previous):
        # The historical confirmation already rebuilt this event's layers.
        return event


class ProvisionRestatement:
    def __init__(
        self,
        connection,
        tables,
        product,
        pricing,
        version,
        calendar,
        now,
        actor,
        request_id,
        changes,
    ):
        self.connection = connection
        self.tables = tables
        self.product = product
        self.pricing = pricing
        self.version = version
        self.entity, _, self.timezone = calendar
        self.now = now
        self.actor = actor
        self.request_id = request_id
        self.changes = changes
        self.owners = allocation_versions(
            connection, tables, pricing.changed, self.entity
        )
        self.rebuilt_returns = set()
        self.rebuilt_cancellations = set()
        self.same_day_returns = defaultdict(set)

    def retire_movements(self):
        movement, share, part, line = (
            self.tables[name]
            for name in (
                "provision_movement",
                "provision_share",
                "issue_part",
                "inventory_adjustment_line",
            )
        )
        replaceable = and_(
            movement.c.product_id == self.product,
            movement.c.valid_to_rev.is_(None),
            movement.c.batch_id.in_(self.pricing.changed),
            or_(
                movement.c.source_key.like("daily:%"),
                movement.c.cancel_source_id.is_not(None),
                and_(
                    movement.c.movement_type == "return_restore",
                    movement.c.batch_id.in_(self.pricing.return_batches),
                ),
            ),
        )
        for row in self.connection.execute(
            select(movement.c.business_date, share.c.store_id)
            .distinct()
            .outerjoin(
                share,
                and_(
                    share.c.movement_id == movement.c.id,
                    share.c.superseded_by_allocation_id.is_(None),
                ),
            )
            .where(replaceable, movement.c.amount != ZERO)
        ):
            self.changes[row.business_date.replace(day=1)].update((None, row.store_id))
        self.connection.execute(
            movement.update().where(replaceable).values(valid_to_rev=self.version)
        )
        revised_issues = select(movement.c.id).where(
            movement.c.product_id == self.product,
            movement.c.valid_to_rev == self.version,
            movement.c.movement_type == "sale_writeoff",
        )
        self.connection.execute(
            part.update()
            .where(part.c.movement_id.in_(revised_issues))
            .values(movement_id=None, writeoff_amount=ZERO)
        )
        if self.pricing.revised_cancels:
            self.connection.execute(
                line.update()
                .where(
                    line.c.id.in_(
                        {
                            claim.row.adjustment_line_id
                            for claim in self.pricing.revised_cancels.values()
                        }
                    )
                )
                .values(provision_delta=ZERO)
            )

    def return_ready(self, batch):
        part = self.tables["issue_part"]
        awaiting_day = {
            part_id
            for part_id, batches in self.same_day_returns.items()
            if batch in batches
        }
        return not awaiting_day or not self.connection.scalar(
            select(part.c.id)
            .where(
                part.c.id.in_(awaiting_day),
                part.c.movement_id.is_(None),
            )
            .limit(1)
        )

    def restore_return(self, identifier):
        returned, part, line = (
            self.tables[name]
            for name in ("return_source", "issue_part", "inventory_adjustment_line")
        )
        batch = self.pricing.batches[identifier]
        claims = self.pricing.return_batches[identifier]
        writeoffs = dict(
            self.connection.execute(
                select(part.c.id, part.c.writeoff_amount).where(
                    part.c.id.in_({claim.row.issue_part_id for claim, _, _ in claims})
                )
            )
            .tuples()
            .all()
        )
        restored = [
            (claim.row, claim.portion(writeoffs[claim.row.issue_part_id]), cost)
            for claim, cost, _ in claims
        ]
        if any(amount > cost for _, amount, cost in restored):
            raise BusinessError("purchase_cost_source_requires_review")
        amount = sum((portion for _, portion, _ in restored), ZERO)
        day = business_day(batch.received_at, self.timezone)
        version = allocation_on(self.owners[identifier], day)
        posting = ReturnPosting(
            restored[0][0].adjustment_id,
            self.product,
            batch.received_at,
            self.now,
            day,
            self.actor,
            self.request_id,
        )
        movement = restore_return_provision(
            self.connection,
            self.tables,
            posting,
            identifier,
            version.id if version and version.stores else None,
            version.stores if version else (),
            self.version,
            amount,
        )
        by_line = defaultdict(lambda: ZERO)
        for row, portion, _ in restored:
            self.connection.execute(
                returned.update()
                .where(returned.c.id == row.id)
                .values(restored_provision=portion, restore_movement_id=movement)
            )
            by_line[row.adjustment_line_id] += portion
        for line_id, portion in by_line.items():
            self.connection.execute(
                line.update()
                .where(line.c.id == line_id)
                .values(provision_delta=portion)
            )
        if amount:
            self.changes[day.replace(day=1)].update(
                (None, *(version.stores if version else ()))
            )
        self.rebuilt_returns.add(identifier)
        return provision_layers(batch.quantity, batch.total, amount)

    def cancel(self, claim):
        row = claim.row
        if row.adjustment_id not in self.rebuilt_cancellations:
            shops = book_cancellation_provision(
                self.connection,
                self.tables,
                row.adjustment_id,
                self.product,
                self.version,
                row.confirmed_at,
                self.timezone,
                self.entity,
                batch_ids=self.pricing.changed,
            )
            month = report_month(row.confirmed_at, self.timezone)
            self.changes[month].update((None, *shops))
            for version in self.owners[row.batch_id]:
                if version.effective_on <= business_day(
                    row.confirmed_at, self.timezone
                ):
                    self.changes[month].update(version.stores)
                    break
            self.rebuilt_cancellations.add(row.adjustment_id)

    def prepare(self, event):
        if (
            event.kind == "receipt"
            and event.batch_id in self.pricing.return_batches
            and self.return_ready(event.batch_id)
        ):
            return replace(event, layers=tuple(self.restore_return(event.batch_id)))
        if event.kind == "cancel" and event.source_id in self.pricing.revised_cancels:
            self.cancel(self.pricing.revised_cancels[event.source_id])
            cancel = self.tables["cancel_source"]
            layers = self.connection.scalar(
                select(cancel.c.provision_layers).where(cancel.c.id == event.source_id)
            )
            return replace(event, layers=tuple(unpack_layers(layers)))
        return event

    def restate_days(self, first, through):
        positions = {}
        days, receipts, batch_order = physical_history(
            self.connection,
            self.tables,
            self.product,
            cutoff_after(through, self.timezone),
            self.timezone,
        )
        rules, policies = provision_rules(
            self.connection, self.tables, self.product, through
        )
        owners = batch_owners(
            self.connection, self.tables, set(batch_order), through, self.entity
        )
        totals = accrued_share_balances(self.connection, self.tables, self.product)
        for batch, claims in self.pricing.return_batches.items():
            received = business_day(
                self.pricing.batches[batch].received_at, self.timezone
            )
            if first <= received <= through:
                for claim, _, _ in claims:
                    origin = self.pricing.details[claim.row.component_id][
                        claim.row.origin_batch_id
                    ]
                    if business_day(origin.matched_at, self.timezone) == received:
                        self.same_day_returns[claim.row.issue_part_id].add(batch)
        for day in sorted(day for day in days if day < first):
            for _ in apply_events(
                enumerate(days[day]), positions, receipts, prepare=self.prepare
            ):
                pass
        day = first
        while day <= through:
            rule_index = bisect_right(rules, day, key=lambda row: row.effective_on)
            policy_index = bisect_right(policies, day, key=lambda row: row.effective_on)
            posting = RepricedDay(
                self,
                day,
                rules[rule_index - 1] if rule_index else None,
                policies[policy_index - 1] if policy_index else None,
                totals,
                owners,
                positions,
            )
            arrivals, departures = [], []
            for index, event in enumerate(days.get(day, [])):
                (
                    arrivals if event.kind in {"receipt", "shortage"} else departures
                ).append((index, event))
            for _ in apply_events(
                arrivals, positions, receipts, posting, prepare=self.prepare
            ):
                pass
            accrue_day(positions, receipts, batch_order, posting)
            for _ in apply_events(
                departures, positions, receipts, posting, prepare=self.prepare
            ):
                pass
            day += timedelta(days=1)
        if any(
            batch not in self.rebuilt_returns
            for batches in self.same_day_returns.values()
            for batch in batches
        ):
            raise BusinessError("purchase_cost_provision_requires_review")
        return positions

    def run(self, first, through):
        self.retire_movements()
        positions = self.restate_days(first, through) if through is not None else {}
        for claim in sorted(
            self.pricing.revised_cancels.values(),
            key=lambda item: (item.row.confirmed_at, item.row.adjustment_id),
        ):
            self.cancel(claim)
        for batch in self.pricing.return_batches.keys() - self.rebuilt_returns:
            self.restore_return(batch)
        if through is not None:
            checkpoint = self.tables["provision_checkpoint"]
            days, _, _ = physical_history(
                self.connection,
                self.tables,
                self.product,
                cutoff_after(through, self.timezone),
                self.timezone,
            )
            self.connection.execute(
                checkpoint.update()
                .where(checkpoint.c.product_id == self.product)
                .values(
                    inventory_digest=inventory_digest(days, through),
                    recorded_at=self.now,
                    layers={
                        str(batch): [layer.serialized() for layer in items]
                        for batch, items in positions.items()
                    },
                )
            )
        earliest = min(
            business_day(batch.received_at, self.timezone)
            for batch in self.pricing.batches.values()
            if batch.id in self.pricing.changed
        )
        reconcile_later_carries(
            self.connection,
            self.tables,
            self.pricing.changed,
            self.product,
            self.version,
            earliest,
            self.entity,
            self.changes,
        )
