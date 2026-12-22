"""Schedule effective-dated provision rules and read the versions used by accounting."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from sqlalchemy import Select, Table, select

from fifo_app.access import PRODUCT_RULE_MANAGE, PROVISION_POLICY_MANAGE
from fifo_app.contracts import MAX_QUANTITY, DbId, exact_decimal
from fifo_app.costs import ZERO
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.warehouse_policy import Reason

DEFAULT_POLICY = {
    "stable_rate": Decimal("0.01"),
    "new_rate": Decimal("0.005"),
    "cap_rate": Decimal("0.90"),
}
DEFAULT_PRODUCT_RULE = {"product_type": "stable", "safe_qty": 0}
HISTORY_LIMIT = 30

Rate = Annotated[
    Decimal,
    BeforeValidator(exact_decimal, json_schema_input_type=str | int),
    Field(ge=0, le=1, max_digits=12, decimal_places=8, allow_inf_nan=False),
]


class RuleEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: DbId | None
    effective_on: date
    reason: Reason


class ProvisionPolicyEdit(RuleEdit):
    stable_rate: Rate
    new_rate: Rate
    cap_rate: Rate


class ProductRuleEdit(RuleEdit):
    product_type: Literal["stable", "new", "exempt"]
    safe_qty: Annotated[int, Field(ge=0, le=MAX_QUANTITY, strict=True)]


@dataclass(frozen=True)
class Schedule:
    table: Table
    query: Select
    defaults: dict
    product: dict | None
    business_date: date
    earliest_on: date
    now: datetime


def provision_rules(connection, tables, product_id, end):
    rules, policies = tables["product_rule"], tables["provision_policy"]
    product_rules = connection.execute(
        select(rules)
        .where(rules.c.product_id == product_id, rules.c.effective_on <= end)
        .order_by(rules.c.effective_on, rules.c.revision)
    ).all()
    global_rules = connection.execute(
        select(policies)
        .where(policies.c.effective_on <= end)
        .order_by(policies.c.effective_on, policies.c.revision)
    ).all()
    return product_rules, global_rules


def provision_terms(rule, policy):
    if rule is not None and rule.product_type == "exempt":
        return 0, ZERO, ZERO
    is_new = rule is not None and rule.product_type == "new"
    safe = rule.safe_qty if rule is not None and not is_new else 0
    if policy is not None:
        return safe, policy.new_rate if is_new else policy.stable_rate, policy.cap_rate
    return (
        safe,
        DEFAULT_POLICY["new_rate" if is_new else "stable_rate"],
        DEFAULT_POLICY["cap_rate"],
    )


def schedule_scope(connection, tables, actor, product_id, *, edit=False):
    permission = PROVISION_POLICY_MANAGE if product_id is None else PRODUCT_RULE_MANAGE
    if not has_permission(connection, tables, actor, permission):
        raise BusinessError("provision_rule_permission_denied", 403)
    _, start, timezone = business_calendar(connection, tables, for_update=edit)
    product = None
    if product_id is None:
        table = tables["provision_policy"]
        query = select(table)
        defaults = DEFAULT_POLICY
    else:
        items = tables["product"]
        find = select(items.c.id, items.c.name).where(items.c.id == product_id)
        item = connection.execute(
            find.with_for_update() if edit else find
        ).one_or_none()
        if item is None:
            raise BusinessError("provision_product_not_found", 404)
        product = {"id": str(item.id), "name": item.name}
        table = tables["product_rule"]
        query = select(table).where(table.c.product_id == product_id)
        defaults = DEFAULT_PRODUCT_RULE
    now = utc_now()
    today = now.replace(tzinfo=UTC).astimezone(timezone).date()
    started = start.replace(tzinfo=UTC).astimezone(timezone).date()
    return Schedule(
        table,
        query,
        defaults,
        product,
        today,
        max(today + timedelta(days=1), started),
        now,
    )


def latest_version(connection, schedule):
    key = schedule.table.c.id
    return connection.scalar(
        schedule.query.with_only_columns(key).order_by(key.desc()).limit(1)
    )


def effective_rule(connection, schedule, day):
    table = schedule.table
    return (
        connection.execute(
            schedule.query.where(table.c.effective_on <= day)
            .order_by(table.c.effective_on.desc(), table.c.revision.desc())
            .limit(1)
        )
        .mappings()
        .one_or_none()
    )


def rule_item(schedule, row):
    values = (
        {key: row[key] for key in schedule.defaults}
        if row is not None
        else schedule.defaults
    )
    return {
        **{
            key: format(value, ".8f") if isinstance(value, Decimal) else value
            for key, value in values.items()
        },
        "id": str(row["id"]) if row is not None else None,
        "effective_on": row["effective_on"].isoformat() if row is not None else None,
        "revision": row["revision"] if row is not None else 0,
        "reason": row["reason"] if row is not None else None,
    }


def read_rule_schedule(connection, tables, actor, product_id=None):
    schedule = schedule_scope(connection, tables, actor, product_id)
    table = schedule.table
    history = (
        connection.execute(
            schedule.query.order_by(
                table.c.effective_on.desc(), table.c.revision.desc()
            ).limit(HISTORY_LIMIT + 1)
        )
        .mappings()
        .all()
    )
    latest = latest_version(connection, schedule)
    return {
        "product": schedule.product,
        "business_date": schedule.business_date.isoformat(),
        "earliest_on": schedule.earliest_on.isoformat(),
        "latest_version": str(latest) if latest is not None else None,
        "current": rule_item(
            schedule, effective_rule(connection, schedule, schedule.business_date)
        ),
        "history": [rule_item(schedule, row) for row in history[:HISTORY_LIMIT]],
        "has_more_history": len(history) > HISTORY_LIMIT,
    }


def change_rule_schedule(
    connection, tables, command, actor, request_id, product_id=None
):
    schedule = schedule_scope(connection, tables, actor, product_id, edit=True)
    latest = latest_version(connection, schedule)
    original = effective_rule(connection, schedule, command.effective_on)
    values = command.model_dump(exclude={"effective_on", "expected_version", "reason"})
    same_day = original is not None and original["effective_on"] == command.effective_on
    same_values = same_day and all(
        original[key] == value for key, value in values.items()
    )
    # Recover the result of a repeated save without creating a second version.
    if (
        same_values
        and original["id"] == latest
        and original["operator_id"] == actor
        and original["reason"] == command.reason
    ):
        return rule_item(schedule, original)
    if command.expected_version != latest:
        raise BusinessError("provision_rule_revision_conflict")
    if command.effective_on < schedule.earliest_on:
        raise BusinessError("provision_rule_effective_date_invalid", 422)
    if same_values:
        return rule_item(schedule, original)
    revision = original["revision"] + 1 if same_day else 1
    if revision > MAX_QUANTITY:
        raise BusinessError("provision_rule_revision_conflict")

    fields = {
        **values,
        "effective_on": command.effective_on,
        "revision": revision,
        "reason": command.reason,
        "operator_id": actor,
        "recorded_at": schedule.now,
    }
    if product_id is not None:
        fields["product_id"] = product_id
    identifier = connection.execute(
        schedule.table.insert().values(**fields)
    ).inserted_primary_key[0]
    after = rule_item(schedule, {**fields, "id": identifier})
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.provision_policy.update"
        if product_id is None
        else "catalog.product_rule.update",
        entity_type="provision_policy" if product_id is None else "product",
        entity_id=identifier if product_id is None else product_id,
        before_values=rule_item(schedule, original),
        values=after,
        recorded_at=schedule.now,
    )
    return after
