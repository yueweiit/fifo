from datetime import UTC, datetime
from time import sleep
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, null, or_, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from fifo_app.database import Tables
from fifo_app.report_periods import REPORT_PERIODS_TO_PUBLISH


class BusinessError(Exception):
    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def as_database_time(value: datetime) -> datetime:
    try:
        normalized = value.astimezone(UTC).replace(tzinfo=None)
    except (OverflowError, ValueError):
        raise BusinessError("datetime_out_of_range", 422) from None
    if normalized.year < 1000:
        raise BusinessError("datetime_out_of_range", 422)
    return normalized


def write_transaction(engine: Engine, operation):
    for attempt in range(3):
        try:
            with engine.begin() as connection:
                periods = {}
                connection.info[REPORT_PERIODS_TO_PUBLISH] = periods
                try:
                    result = operation(connection)
                    if periods:
                        # Run after the business operation has finished writing all facts.
                        from fifo_app.monthly_reports import publish_affected_reports

                        publish_affected_reports(connection, periods)
                    return result
                finally:
                    connection.info.pop(REPORT_PERIODS_TO_PUBLISH)
        except OperationalError as error:
            if not error.orig.args or error.orig.args[0] not in {1205, 1213}:
                raise
            if attempt == 2:
                raise BusinessError("database_busy", 503) from error
            sleep(0.05 * (attempt + 1))


def active_actor(connection: Connection, tables: Tables, login_name: str) -> int:
    user = tables["app_user"]
    actor_id = connection.scalar(
        select(user.c.id).where(
            user.c.login_name == login_name, user.c.status == "active"
        )
    )
    if actor_id is None:
        raise BusinessError("actor_unavailable", 403)
    return actor_id


def has_permission(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    code: str,
    store_id: int | None = None,
) -> bool:
    permission = tables["permission"]
    grant = tables["role_permission"]
    role = tables["role"]
    assignment = tables["user_role"]
    scoped = tables["user_role_store"]
    scope = assignment.c.store_scope == "all"
    if store_id is not None:
        scope = or_(
            scope,
            and_(
                assignment.c.store_scope == "selected",
                exists(
                    select(scoped.c.store_id).where(
                        scoped.c.user_role_id == assignment.c.id,
                        scoped.c.store_id == store_id,
                    )
                ),
            ),
        )
    return (
        connection.scalar(
            select(permission.c.id)
            .select_from(
                permission.join(grant, grant.c.permission_id == permission.c.id)
                .join(role, role.c.id == grant.c.role_id)
                .join(assignment, assignment.c.role_id == role.c.id)
            )
            .where(
                permission.c.code == code,
                permission.c.scope_type == ("global" if store_id is None else "store"),
                role.c.status == "active",
                assignment.c.user_id == actor_id,
                scope,
            )
            .limit(1)
        )
        is not None
    )


def business_calendar(
    connection: Connection,
    tables: Tables,
    *,
    for_update: bool = False,
) -> tuple[int, datetime, ZoneInfo]:
    query = select(tables["business_settings"]).limit(2)
    if for_update:
        query = query.with_for_update()
    settings = connection.execute(query).mappings().all()
    if len(settings) != 1:
        raise BusinessError("business_calendar_not_configured")
    config = settings[0]
    return (
        config["id"],
        config["business_start_at"],
        ZoneInfo(config["business_timezone"]),
    )


def lock_products(
    connection: Connection, tables: Tables, product_ids: set[int]
) -> dict[int, int]:
    product = tables["product"]
    versions = {}
    for product_id in sorted(product_ids):
        record = connection.execute(
            select(product.c.status, product.c.input_version)
            .where(product.c.id == product_id)
            .with_for_update()
        ).one_or_none()
        if record is None or record.status != "active":
            raise BusinessError("product_unavailable")
        versions[product_id] = record.input_version
    return versions


def audit(
    connection: Connection,
    tables: Tables,
    *,
    request_id: str,
    actor_id: int,
    action: str,
    entity_type: str,
    entity_id: int,
    values: dict,
    recorded_at: datetime,
    actor_type: str = "user",
    before_values: dict | None = None,
) -> None:
    connection.execute(
        tables["audit_log"]
        .insert()
        .values(
            request_id=request_id,
            actor_type=actor_type,
            actor_id=str(actor_id),
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id),
            before_values=before_values if before_values is not None else null(),
            after_values=values,
            recorded_at=recorded_at,
        )
    )
