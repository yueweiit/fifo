"""Reconcile a late payment with immutable warehouse count observations."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import func, or_, select

from fifo_app.contracts import DbId, ExternalKey, Quantity
from fifo_app.costs import confirmed_adjustment
from fifo_app.fifo import BatchRemoval, load_fifo_history
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    audit,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.warehouse_policy import COUNT_CORRECTION, Reason, correction_policy_id

REVIEW = "inventory.count.review"
READ = "inventory.read"
PENDING = "pending_review"
WAITING = "awaiting_order"
FINAL_STATES = {"applied", "no_change", "kept"}
REPLAY_CONFLICTS = {
    "fifo_adjustment_requires_review",
    "fifo_return_source_requires_review",
    "fifo_provision_source_requires_review",
    "fifo_cancel_source_requires_review",
}
WarehouseProof = Literal["dispatch", "picked_out"]
Reference = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class EvidenceBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: DbId
    quantity: Quantity


class CountEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_account_id: DbId
    external_order_no: ExternalKey
    evidence_type: WarehouseProof
    reference: Reference
    excluded_at: AwareDatetime
    batches: list[EvidenceBatch] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_batches(self):
        if len(self.batches) != len({item.batch_id for item in self.batches}):
            raise ValueError("Evidence must state one quantity per batch")
        return self


class KeepCountInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


def review_key(account_id: int, order_no: str) -> str:
    return "jingzhi:" + sha256(f"{account_id}:{order_no}".encode()).hexdigest()


@dataclass(frozen=True)
class Trigger:
    order_id: int
    revision: int
    account_id: int
    order_no: str
    paid_at: datetime
    actor: int
    request_id: str
    now: datetime
    already_posted: bool = False
    manual_review_id: int | None = None

    @property
    def key(self) -> str:
        return review_key(self.account_id, self.order_no)


@dataclass
class Decision:
    count: dict
    prior: int
    existing: dict | None
    state: str = PENDING
    reason: str = "count_replay_conflict"
    replayed_qty: int | None = None
    replayed_shortage: int | None = None
    target: int | None = None
    batch_effect: dict[int, int] = field(default_factory=dict)
    releases: list[tuple[BatchRemoval, int]] = field(default_factory=list)


def require_review(connection, tables, actor):
    if not has_permission(connection, tables, actor, REVIEW):
        raise BusinessError("count_review_permission_denied", 403)


def count_query(tables):
    count, adjustment = tables["stock_count"], tables["inventory_adjustment"]
    return (
        select(count, adjustment.c.id.label("original_adjustment_id"))
        .outerjoin(adjustment, adjustment.c.stock_count_id == count.c.id)
        .where(
            or_(
                confirmed_adjustment(adjustment),
                adjustment.c.id.is_(None)
                & (count.c.actual_qty == count.c.batch_remaining_qty),
            )
        )
    )


def confirmed_count_balances(connection, tables, products, from_at):
    """Compare the same immutable count cutoffs on either side of an order replay."""
    if not products:
        return {}
    count = tables["stock_count"]
    by_product = defaultdict(list)
    for row in connection.execute(
        count_query(tables).where(
            count.c.product_id.in_(products), count.c.counted_at > from_at
        )
    ):
        by_product[row.product_id].append(row)
    balances = {}
    for product, counts in by_product.items():
        history = load_fifo_history(connection, tables, product)
        for row in counts:
            balances[row.id] = history.preview(row.counted_at)[:2]
    return balances


def confirmed_count(connection, tables, count_id):
    count = (
        connection.execute(
            count_query(tables).where(tables["stock_count"].c.id == count_id)
        )
        .mappings()
        .one_or_none()
    )
    if count is None:
        raise BusinessError("count_review_count_unavailable", 404)
    return count


def relevant_counts(connection, tables, trigger, product_ids):
    if not product_ids:
        return []
    count = tables["stock_count"]
    query = count_query(tables).where(
        count.c.product_id.in_(product_ids), count.c.counted_at > trigger.paid_at
    )
    if trigger.already_posted:
        review = tables["count_review"]
        query = query.join(review, review.c.count_id == count.c.id).where(
            review.c.order_id == trigger.order_id,
            review.c.order_revision_no == trigger.revision,
            review.c.state == PENDING,
        )
    return (
        connection.execute(
            query.order_by(count.c.product_id, count.c.counted_at, count.c.id)
        )
        .mappings()
        .all()
    )


def review_for_count(connection, tables, count_id, key):
    review = tables["count_review"]
    return (
        connection.execute(
            select(review).where(
                review.c.count_id == count_id, review.c.source_key == key
            )
        )
        .mappings()
        .one_or_none()
    )


def prior_corrections(connection, tables, count_ids):
    review, adjustment, line = (
        tables[key]
        for key in ("count_review", "inventory_adjustment", "inventory_adjustment_line")
    )
    return dict(
        connection.execute(
            select(review.c.count_id, func.sum(line.c.qty_delta))
            .join(adjustment, adjustment.c.review_id == review.c.id)
            .join(line, line.c.adjustment_id == adjustment.c.id)
            .where(
                review.c.count_id.in_(count_ids),
                adjustment.c.kind == COUNT_CORRECTION,
                confirmed_adjustment(adjustment),
            )
            .group_by(review.c.count_id)
        )
        .tuples()
        .all()
    )


def evidence_rows(connection, tables, existing):
    record = tables["count_review_evidence"]
    proof = (existing["review_context"] or {}).get("proof") if existing else None
    if proof is None:
        return []
    return (
        connection.execute(
            select(record)
            .where(
                record.c.review_id == existing["id"],
                record.c.source_version == proof["version"],
            )
            .order_by(record.c.batch_id)
        )
        .mappings()
        .all()
    )


def match_release(decision, history, sales, incoming, proof):
    if not proof:
        decision.reason = "count_voucher_missing"
        return
    quantities = {row["batch_id"]: row["units"] for row in proof}
    allocated = Counter()
    for sale in sales:
        if sale.component_id not in incoming:
            continue
        for item in sale.allocations:
            allocated[item.batch_id] += item.quantity
            if item.from_shortage or item.matched_at > proof[0]["event_at"]:
                decision.reason = "count_voucher_fifo_mismatch"
                return
    if (
        quantities != allocated
        or quantities != decision.batch_effect
        or sum(quantities.values())
        != sum(sale.units for sale in sales if sale.component_id in incoming)
        or proof[0]["event_at"]
        < min(sale.paid_at for sale in sales if sale.component_id in incoming)
        or proof[0]["event_at"] > decision.count["counted_at"]
    ):
        decision.reason = "count_voucher_fifo_mismatch"
        return
    losses = {
        item.batch_id: item
        for item in history.removals
        if item.adjustment_id == decision.count["original_adjustment_id"]
    }
    if any(
        batch not in losses or qty > losses[batch].quantity
        for batch, qty in quantities.items()
    ):
        decision.reason = "count_voucher_exceeds_original_loss"
        return
    if decision.target != decision.prior + sum(quantities.values()):
        decision.reason = "count_history_does_not_match_voucher"
        return
    decision.releases = [(losses[batch], qty) for batch, qty in quantities.items()]
    decision.state = "applied"
    decision.reason = "count_voucher_verified"


def plan_reviews(connection, tables, trigger, counts, components):
    if not counts:
        return []
    incoming, product, released = {}, None, {}
    for component in components:
        incoming.setdefault(component.product_id, set()).add(component.id)
    priors = prior_corrections(connection, tables, [count["id"] for count in counts])
    decisions = []
    for count in counts:
        existing = review_for_count(connection, tables, count["id"], trigger.key)
        if existing and existing["state"] in FINAL_STATES:
            continue
        product_id = count["product_id"]
        if product != product_id:
            history = load_fifo_history(connection, tables, product_id)
            product, released = product_id, {}
        cutoff = count["counted_at"]
        selected = incoming[product_id]
        prior = (
            count["actual_qty"]
            - count["batch_remaining_qty"]
            + int(priors.get(count["id"], 0))
        )
        decision = Decision(dict(count), prior, existing)
        decisions.append(decision)
        try:
            old, _, _ = history.preview(cutoff, exclude=selected)
            new, shortage, sales = history.preview(cutoff, releases=released)
        except BusinessError as error:
            if error.code not in REPLAY_CONFLICTS:
                raise
            continue
        decision.replayed_qty, decision.replayed_shortage = sum(new.values()), shortage
        decision.target = count["actual_qty"] - decision.replayed_qty
        impacts = {
            batch: old.get(batch, 0) - new.get(batch, 0)
            for batch in sorted(old.keys() | new.keys())
        }
        decision.batch_effect = {
            batch: quantity for batch, quantity in impacts.items() if quantity
        }
        if not decision.batch_effect:
            decision.state, decision.reason, decision.target = (
                "no_change",
                "count_batch_unchanged",
                prior,
            )
            continue
        # A known batch discrepancy is anchored to the saved physical counts, not just the total.
        actual = {
            int(item["batch_id"]): item["actual_qty"]
            for item in (count["batch_snapshot"] or {}).get("counts", [])
        }
        remaining = {
            item.batch_id: item.quantity
            for item in history.removals
            if item.adjustment_id == count["original_adjustment_id"]
        }
        if any(
            batch not in actual
            or old.get(batch, 0) - remaining.get(batch, 0) != actual[batch]
            for batch in decision.batch_effect
        ):
            decision.reason = "count_history_does_not_match_voucher"
            continue
        match_release(
            decision,
            history,
            sales,
            selected,
            evidence_rows(connection, tables, existing),
        )
        for removal, qty in decision.releases:
            released[removal.movement_id] = released.get(removal.movement_id, 0) + qty
    return decisions


def save_review(
    connection, tables, trigger, decision, version, components, *, blocked=False
):
    review = tables["count_review"]
    existing = decision.existing
    context = dict((existing["review_context"] or {}) if existing else {})
    context.update(
        account_id=str(trigger.account_id),
        external_order_no=trigger.order_no,
        batch_effect={str(batch): qty for batch, qty in decision.batch_effect.items()},
    )
    state = PENDING if blocked else decision.state
    reason = (
        "count_replay_conflict"
        if blocked and decision.state == "applied"
        else decision.reason
    )
    if blocked and decision.state == "no_change":
        reason = "count_order_pending_post"
    manual = state == "applied" and trigger.manual_review_id == (
        existing["id"] if existing else None
    )
    fields = {
        "component_id": next(
            item.id
            for item in components
            if item.product_id == decision.count["product_id"]
        ),
        "order_id": trigger.order_id,
        "order_revision_no": trigger.revision,
        "review_context": context,
        "basis_version": version,
        "replayed_batch_qty": decision.replayed_qty,
        "replayed_unmatched_qty": decision.replayed_shortage,
        "prior_delta": decision.prior,
        "target_delta": decision.target,
        "correction_qty": decision.target - decision.prior
        if decision.target is not None
        else None,
        "state": state,
        "reason_code": reason,
        "reviewed_by": trigger.actor if manual else None,
        "reviewed_at": trigger.now if state in FINAL_STATES else None,
    }
    if existing:
        identifier = existing["id"]
        connection.execute(
            review.update().where(review.c.id == identifier).values(**fields)
        )
    else:
        identifier = connection.execute(
            review.insert().values(
                count_id=decision.count["id"],
                product_id=decision.count["product_id"],
                source_key=trigger.key,
                **fields,
            )
        ).inserted_primary_key[0]
    if state == "applied":
        post_correction(
            connection, tables, trigger, decision, identifier, version, manual
        )
    elif (
        existing is None
        or existing["state"] != state
        or existing["reason_code"] != reason
    ):
        audit(
            connection,
            tables,
            request_id=trigger.request_id,
            actor_id=trigger.actor,
            actor_type="task",
            action="inventory.count.review",
            entity_type="count_review",
            entity_id=identifier,
            values={
                "state": state,
                "reason_code": reason,
                "count_id": str(decision.count["id"]),
                "order_id": str(trigger.order_id),
            },
            recorded_at=trigger.now,
        )


def post_correction(connection, tables, trigger, decision, review_id, version, manual):
    mode = "direct" if manual else "automatic"
    policy_id = correction_policy_id(connection, tables, mode, trigger.now)
    if policy_id is None:
        raise BusinessError("count_correction_policy_missing")
    adjustment, line, movement = (
        tables[key]
        for key in (
            "inventory_adjustment",
            "inventory_adjustment_line",
            "stock_movement",
        )
    )
    product_id = decision.count["product_id"]
    effective_at = decision.releases[0][0].effective_at
    key = f"count-review:{review_id}"
    identifier = connection.execute(
        adjustment.insert().values(
            product_id=product_id,
            kind=COUNT_CORRECTION,
            review_id=review_id,
            original_adjustment_id=decision.count["original_adjustment_id"],
            request_key=key,
            confirmed_at=trigger.now,
            effective_at=effective_at,
            recorded_at=trigger.now,
            actor_id=trigger.actor if manual else None,
            confirmed_by=trigger.actor if manual else None,
            policy_id=policy_id,
            approval_mode=mode,
            basis_version=version,
            reason="count_voucher_verified",
        )
    ).inserted_primary_key[0]
    for removal, quantity in decision.releases:
        line_id = connection.execute(
            line.insert().values(
                adjustment_id=identifier,
                product_id=product_id,
                batch_id=removal.batch_id,
                qty_delta=quantity,
                unit_cost=removal.unit_cost,
                currency=removal.currency,
                provision_delta=0,
            )
        ).inserted_primary_key[0]
        connection.execute(
            movement.insert().values(
                product_id=product_id,
                qty_delta=quantity,
                source_type="inventory_adjustment_line",
                source_line_id=line_id,
                action=COUNT_CORRECTION,
                reverses_id=removal.movement_id,
                posting_key=f"{key}:{line_id}",
                effective_at=removal.effective_at,
                recorded_at=trigger.now,
                actor_type="user" if manual else "task",
                actor_id=str(trigger.actor),
                request_id=trigger.request_id,
            )
        )
    audit(
        connection,
        tables,
        request_id=trigger.request_id,
        actor_id=trigger.actor,
        actor_type="user" if manual else "task",
        action="inventory.count.correct",
        entity_type="count_review",
        entity_id=review_id,
        before_values={"qty_delta": decision.prior},
        values={
            "qty_delta": decision.target,
            "correction_qty": decision.target - decision.prior,
            "adjustment_id": str(identifier),
            "count_id": str(decision.count["id"]),
            "order_id": str(trigger.order_id),
        },
        recorded_at=trigger.now,
    )


def find_order(connection, tables, account_id, order_no, *, lock=False):
    table = tables["sales_order"]
    query = select(table).where(
        table.c.source_account_id == account_id, table.c.external_order_no == order_no
    )
    return (
        connection.execute(query.with_for_update() if lock else query)
        .mappings()
        .one_or_none()
    )


def register_evidence(connection, tables, count_id, body, actor, request_id):
    require_review(connection, tables, actor)
    order = find_order(
        connection, tables, body.source_account_id, body.external_order_no, lock=True
    )
    count = confirmed_count(connection, tables, count_id)
    product = count["product_id"]
    version = lock_products(connection, tables, {product})[product]
    if actor == count["actor_id"]:
        raise BusinessError("warehouse_self_review_denied", 403)
    account = tables["source_account"]
    if not connection.scalar(
        select(account.c.id).where(
            account.c.id == body.source_account_id,
            account.c.source_code == "jingzhi",
            account.c.active == 1,
        )
    ):
        raise BusinessError("source_account_unavailable", 404)
    evidence_at = as_database_time(body.excluded_at)
    if evidence_at > count["counted_at"] or (
        order
        and order["paid_at"]
        and evidence_at < (order["logistics_at"] or order["paid_at"])
    ):
        raise BusinessError("count_voucher_time_invalid", 422)
    original = count["original_adjustment_id"]
    line = tables["inventory_adjustment_line"]
    available = (
        dict(
            connection.execute(
                select(line.c.batch_id, -line.c.qty_delta).where(
                    line.c.adjustment_id == original,
                    line.c.qty_delta < 0,
                )
            )
            .tuples()
            .all()
        )
        if original is not None
        else {}
    )
    if any(item.quantity > available.get(item.batch_id, 0) for item in body.batches):
        raise BusinessError("count_voucher_exceeds_original_loss", 422)
    table = tables["count_review"]
    key = review_key(body.source_account_id, body.external_order_no)
    existing = review_for_count(connection, tables, count_id, key)
    if order and order["stock_revision_no"] is not None and existing is None:
        raise BusinessError("count_voucher_order_already_known")
    context = dict((existing["review_context"] or {}) if existing else {})
    proof = {
        "reference": body.reference,
        "type": body.evidence_type,
        "excluded_at": evidence_at.isoformat(),
        "batches": {str(item.batch_id): item.quantity for item in body.batches},
    }
    old = context.get("proof")
    if old and all(old[key] == value for key, value in proof.items()):
        return existing["id"], order, False
    if existing and existing["state"] in FINAL_STATES:
        raise BusinessError("count_review_already_closed")
    proof.update(
        version=sha256(f"{request_id}:{key}".encode()).hexdigest(),
        verified_by=str(actor),
    )
    context.update(
        account_id=str(body.source_account_id),
        external_order_no=body.external_order_no,
        proof=proof,
    )
    if existing:
        identifier = existing["id"]
        connection.execute(
            table.update()
            .where(table.c.id == identifier)
            .values(review_context=context)
        )
    else:
        identifier = connection.execute(
            table.insert().values(
                count_id=count_id,
                product_id=product,
                source_key=key,
                basis_version=version,
                state=WAITING,
                prior_delta=count["actual_qty"] - count["batch_remaining_qty"],
                reason_code="count_voucher_waiting_order",
                review_context=context,
            )
        ).inserted_primary_key[0]
    connection.execute(
        tables["count_review_evidence"].insert(),
        [
            {
                "review_id": identifier,
                "product_id": product,
                "source_line_key": f"batch:{item.batch_id}",
                "source_version": proof["version"],
                "event_at": evidence_at,
                "units": item.quantity,
                "batch_id": item.batch_id,
                "evidence_type": body.evidence_type,
            }
            for item in body.batches
        ],
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.count.evidence",
        entity_type="count_review",
        entity_id=identifier,
        values=proof,
        recorded_at=utc_now(),
    )
    return identifier, order, True


def require_review_reader(connection, tables, actor):
    if not (
        has_permission(connection, tables, actor, READ)
        or has_permission(connection, tables, actor, REVIEW)
    ):
        raise BusinessError("count_review_permission_denied", 403)


def review_query(tables):
    review, count, product, user, order = (
        tables[name]
        for name in (
            "count_review",
            "stock_count",
            "product",
            "app_user",
            "sales_order",
        )
    )
    return (
        select(
            review,
            count.c.counted_at,
            count.c.actual_qty,
            count.c.batch_remaining_qty,
            count.c.unmatched_qty,
            count.c.actor_id.label("count_actor_id"),
            product.c.name.label("product_name"),
            product.c.local_sku,
            user.c.display_name.label("reviewer"),
            order.c.stock_state.label("order_stock_state"),
        )
        .join(count, count.c.id == review.c.count_id)
        .join(product, product.c.id == review.c.product_id)
        .outerjoin(user, user.c.id == review.c.reviewed_by)
        .outerjoin(order, order.c.id == review.c.order_id)
    )


def public_review(row):
    context = row["review_context"] or {}
    fields = (
        "id",
        "count_id",
        "product_id",
        "order_id",
        "count_actor_id",
        "basis_version",
        "local_sku",
        "product_name",
        "reviewer",
        "actual_qty",
        "batch_remaining_qty",
        "unmatched_qty",
        "replayed_batch_qty",
        "replayed_unmatched_qty",
        "prior_delta",
        "target_delta",
        "correction_qty",
        "state",
        "reason_code",
        "counted_at",
        "reviewed_at",
        "order_stock_state",
    )
    result = {}
    for key in fields:
        value = row[key]
        if isinstance(value, datetime):
            value = value.replace(tzinfo=UTC).isoformat()
        elif value is not None and (
            key in {"id", "basis_version"} or key.endswith("_id")
        ):
            value = str(value)
        result[key] = value
    return {
        **result,
        "external_order_no": context.get("external_order_no"),
        "source_account_id": context.get("account_id"),
        "decision_reason": context.get("decision_reason"),
    }


def read_review(connection, tables, actor, identifier):
    require_review_reader(connection, tables, actor)
    row = (
        connection.execute(
            review_query(tables).where(tables["count_review"].c.id == identifier)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise BusinessError("count_review_not_found", 404)
    raw = evidence_rows(connection, tables, row)
    batch = tables["inventory_batch"]
    effects = (row["review_context"] or {}).get("batch_effect", {})
    ids = {item["batch_id"] for item in raw} | {int(key) for key in effects}
    names = dict(
        connection.execute(
            select(batch.c.id, batch.c.batch_no).where(batch.c.id.in_(ids))
        )
        .tuples()
        .all()
    )
    proof = (row["review_context"] or {}).get("proof")
    correction = tables["inventory_adjustment"]
    adjustment_id = connection.scalar(
        select(correction.c.id).where(
            correction.c.review_id == identifier, confirmed_adjustment(correction)
        )
    )
    return {
        **public_review(row),
        "correction_id": str(adjustment_id) if adjustment_id else None,
        "batch_effect": [
            {"batch_id": key, "batch_no": names[int(key)], "quantity": value}
            for key, value in effects.items()
        ],
        "evidence": {
            "reference": proof["reference"],
            "type": proof["type"],
            "excluded_at": raw[0]["event_at"].replace(tzinfo=UTC).isoformat(),
            "batches": [
                {
                    "batch_id": str(item["batch_id"]),
                    "batch_no": names[item["batch_id"]],
                    "quantity": item["units"],
                }
                for item in raw
            ],
        }
        if raw
        else None,
    }


def reviews_list(
    connection, tables, actor, before, limit, search, state, *, count_id=None
):
    require_review_reader(connection, tables, actor)
    review, product = tables["count_review"], tables["product"]
    query = review_query(tables)
    if before:
        query = query.where(review.c.id < before)
    if state != "all":
        query = query.where(review.c.state == state)
    if count_id:
        query = query.where(review.c.count_id == count_id)
    if search.strip():
        match = search.strip()
        query = query.where(
            or_(
                product.c.name.contains(match, autoescape=True),
                product.c.local_sku.contains(match, autoescape=True),
                review.c.review_context["external_order_no"]
                .as_string()
                .contains(match, autoescape=True),
            )
        )
    rows = (
        connection.execute(query.order_by(review.c.id.desc()).limit(limit + 1))
        .mappings()
        .all()
    )
    return {
        "items": [public_review(row) for row in rows[:limit]],
        "next_before_id": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


def evidence_options(connection, tables, actor, count_id):
    require_review(connection, tables, actor)
    count = confirmed_count(connection, tables, count_id)
    if actor == count["actor_id"]:
        raise BusinessError("warehouse_self_review_denied", 403)
    account, line, batch = (
        tables[name]
        for name in ("source_account", "inventory_adjustment_line", "inventory_batch")
    )
    accounts = connection.execute(
        select(account.c.id, account.c.account_key)
        .where(
            account.c.source_code == "jingzhi",
            account.c.active == 1,
        )
        .order_by(account.c.id)
    ).all()
    lines = connection.execute(
        select(line.c.batch_id, batch.c.batch_no, (-line.c.qty_delta).label("quantity"))
        .join(batch, batch.c.id == line.c.batch_id)
        .where(
            line.c.adjustment_id == count["original_adjustment_id"],
            line.c.qty_delta < 0,
        )
        .order_by(batch.c.batch_no)
    ).all()
    return {
        "accounts": [{"id": str(row.id), "name": row.account_key} for row in accounts],
        "batches": [
            {"id": str(row[0]), "batch_no": row[1], "quantity": int(row[2])}
            for row in lines
        ],
    }


def keep_original_count(connection, tables, identifier, actor, request_id, reason):
    require_review(connection, tables, actor)
    table, order = tables["count_review"], tables["sales_order"]
    current = (
        connection.execute(select(table).where(table.c.id == identifier))
        .mappings()
        .one_or_none()
    )
    if current is None:
        raise BusinessError("count_review_not_found", 404)
    stock = connection.scalar(
        select(order.c.stock_revision_no)
        .where(order.c.id == current["order_id"])
        .with_for_update()
    )
    if stock is None:
        raise BusinessError("count_review_order_not_posted")
    count = confirmed_count(connection, tables, current["count_id"])
    if actor == count["actor_id"]:
        raise BusinessError("warehouse_self_review_denied", 403)
    version = lock_products(connection, tables, {current["product_id"]})[
        current["product_id"]
    ]
    current = (
        connection.execute(
            select(table).where(table.c.id == identifier).with_for_update()
        )
        .mappings()
        .one()
    )
    if current["state"] == "kept":
        return current["order_id"]
    if current["state"] != PENDING:
        raise BusinessError("count_review_already_closed")
    now = utc_now()
    context = {
        **current["review_context"],
        "decision_reason": reason,
        "suggested_qty": current["correction_qty"],
    }
    connection.execute(
        table.update()
        .where(table.c.id == identifier)
        .values(
            state="kept",
            reason_code="count_kept_by_warehouse",
            basis_version=version,
            target_delta=current["prior_delta"],
            correction_qty=0,
            reviewed_by=actor,
            reviewed_at=now,
            review_context=context,
        )
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="inventory.count.keep_original",
        entity_type="count_review",
        entity_id=identifier,
        values={"reason": reason},
        recorded_at=now,
    )
    return current["order_id"]
