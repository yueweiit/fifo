from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)

COUNT = "count_delta"
ADJUST_IN = "adjustment_in"
ADJUST_OUT = "adjustment_out"
WAREHOUSE_KINDS = (COUNT, ADJUST_IN, ADJUST_OUT)
WarehouseKind = Literal["count_delta", "adjustment_in", "adjustment_out"]
PolicyMode = Literal["direct", "dual"]
POLICY_MANAGE = "settings.warehouse_policy.manage"
COUNT_CORRECTION = "count_correction"
Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class PolicyEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_mode: PolicyMode
    revision: Annotated[int, Field(ge=0, le=2_147_483_647, strict=True)]
    reason: Reason


def active_policy(connection, tables, kind: str, now: datetime):
    policy = tables["warehouse_policy"]
    return (
        connection.execute(
            select(policy)
            .where(
                policy.c.kind == kind,
                policy.c.effective_at <= now,
            )
            .order_by(policy.c.effective_at.desc(), policy.c.revision.desc())
            .limit(1)
        )
        .mappings()
        .one_or_none()
    )


def policy_item(kind, row):
    if row is None:
        return {
            "kind": kind,
            "approval_mode": "dual",
            "revision": 0,
            "effective_at": None,
        }
    return {
        "kind": kind,
        "approval_mode": row["approval_mode"],
        "revision": row["revision"],
        "effective_at": row["effective_at"].replace(tzinfo=UTC).isoformat(),
    }


def require_policy_manager(connection, tables, actor):
    if not has_permission(connection, tables, actor, POLICY_MANAGE):
        raise BusinessError("warehouse_policy_permission_denied", 403)


def warehouse_policies(connection, tables, actor):
    require_policy_manager(connection, tables, actor)
    now = utc_now()
    return [
        policy_item(kind, active_policy(connection, tables, kind, now))
        for kind in WAREHOUSE_KINDS
    ]


def insert_policy(connection, tables, kind, mode, actor, now, reason, revision):
    fields = {
        "kind": kind,
        "revision": revision,
        "approval_mode": mode,
        "effective_at": now,
        "operator_id": actor,
        "reason": reason,
        "recorded_at": now,
    }
    identifier = connection.execute(
        tables["warehouse_policy"].insert().values(**fields)
    ).inserted_primary_key[0]
    return {**fields, "id": identifier}


def posting_policy(connection, tables, kind, now, actor):
    # The caller holds the business settings row lock when materializing the default.
    row = active_policy(connection, tables, kind, now)
    if row is None:
        row = insert_policy(
            connection,
            tables,
            kind,
            "dual",
            actor,
            now,
            "default_dual",
            next_policy_revision(connection, tables, kind),
        )
    return row


def next_policy_revision(connection, tables, kind):
    policy = tables["warehouse_policy"]
    highest = (
        connection.scalar(
            select(func.max(policy.c.revision)).where(policy.c.kind == kind)
        )
        or 0
    )
    return highest + 1


def correction_policy_id(connection, tables, mode, now):
    policy = tables["warehouse_policy"]
    return connection.scalar(
        select(policy.c.id)
        .where(
            policy.c.kind == COUNT_CORRECTION,
            policy.c.approval_mode == mode,
            policy.c.effective_at <= now,
        )
        .order_by(policy.c.effective_at.desc(), policy.c.revision.desc())
        .limit(1)
    )


def ensure_correction_policies(connection, tables, actor, now):
    for mode in ("automatic", "direct"):
        if correction_policy_id(connection, tables, mode, now) is None:
            insert_policy(
                connection,
                tables,
                COUNT_CORRECTION,
                mode,
                actor,
                now,
                "count_reconciliation",
                next_policy_revision(connection, tables, COUNT_CORRECTION),
            )


def edit_warehouse_policy(connection, tables, kind, body, actor, request_id):
    business_calendar(connection, tables, for_update=True)
    require_policy_manager(connection, tables, actor)
    now = utc_now()
    current = active_policy(connection, tables, kind, now)
    before = policy_item(kind, current)
    if body.revision != before["revision"]:
        raise BusinessError("warehouse_policy_revision_conflict")
    if body.approval_mode == before["approval_mode"]:
        return before
    row = insert_policy(
        connection,
        tables,
        kind,
        body.approval_mode,
        actor,
        now,
        body.reason,
        next_policy_revision(connection, tables, kind),
    )
    after = policy_item(kind, row)
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.warehouse_policy.update",
        entity_type="warehouse_policy",
        entity_id=row["id"],
        before_values=before,
        values={**after, "reason": body.reason},
        recorded_at=now,
    )
    return after
