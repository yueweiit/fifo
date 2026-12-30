from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import sleep
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, literal, null, or_, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from fifo_app.database import Tables
from fifo_app.report_periods import REPORT_PERIODS_TO_PUBLISH


MERCHANT_STORE_PERMISSIONS = frozenset(
    {"sales.orders.read", "inventory.return.confirm", "sales.sync_issue.resolve"}
)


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


def super_admin_members(tables: Tables):
    user, assignment, role, identity = (
        tables[name] for name in ("app_user", "user_role", "role", "auth_identity")
    )
    return (
        select(user.c.id)
        .join(assignment, assignment.c.user_id == user.c.id)
        .join(role, role.c.id == assignment.c.role_id)
        .where(
            user.c.status == "active",
            role.c.system_admin.is_(True),
            role.c.status == "active",
            assignment.c.store_scope == "all",
            exists(
                select(identity.c.id).where(
                    identity.c.user_id == user.c.id,
                    identity.c.provider == "local",
                    identity.c.subject_key == user.c.login_name,
                )
            ),
        )
    )


def is_super_admin(
    connection: Connection, tables: Tables, actor_id: int | None = None
) -> bool:
    member = super_admin_members(tables)
    if actor_id is not None:
        if connection.get_execution_options().get("fifo_service_actor") == actor_id:
            return False
        member = member.where(tables["app_user"].c.id == actor_id)
    return bool(connection.scalar(select(member.exists())))


def permission_grants(connection: Connection, tables: Tables, actor_id: int):
    permission = tables["permission"]
    grant = tables["role_permission"]
    role = tables["role"]
    assignment = tables["user_role"]
    scoped = tables["user_role_store"]
    grants = (
        select(
            permission.c.code,
            permission.c.scope_type,
            assignment.c.store_scope,
            scoped.c.store_id,
        )
        .select_from(
            assignment.join(role, role.c.id == assignment.c.role_id)
            .join(grant, grant.c.role_id == role.c.id)
            .join(permission, permission.c.id == grant.c.permission_id)
            .outerjoin(scoped, scoped.c.user_role_id == assignment.c.id)
        )
        .where(
            assignment.c.user_id == actor_id,
            role.c.status == "active",
            role.c.system_admin.is_(False),
        )
    )
    if connection.get_execution_options().get("fifo_service_actor") == actor_id:
        return grants
    merchant = tables["merchant_store_grant"]
    merchant_grants = (
        select(permission.c.code, permission.c.scope_type, literal("selected"), merchant.c.store_id)
        .select_from(merchant.join(permission, permission.c.code.in_(MERCHANT_STORE_PERMISSIONS)))
        .where(merchant.c.user_id == actor_id, permission.c.scope_type == "store")
    )
    member = tables["merchant_user"]
    merchant_admin = (
        select(permission.c.code, permission.c.scope_type, literal("all"), null())
        .select_from(
            member.join(role, role.c.id == member.c.admin_role_id)
            .join(grant, grant.c.role_id == role.c.id)
            .join(permission, permission.c.id == grant.c.permission_id)
        )
        .where(member.c.user_id == actor_id, role.c.status == "active", role.c.system_admin.is_(False))
    )
    return grants.union_all(
        select(
            permission.c.code, permission.c.scope_type, literal("all"), null()
        ).where(
            super_admin_members(tables)
            .where(tables["app_user"].c.id == actor_id)
            .exists()
        ),
        merchant_grants,
        merchant_admin,
    )


@dataclass
class PermissionScopes:
    global_codes: set[str] = field(default_factory=set)
    all_stores: set[str] = field(default_factory=set)
    selected: dict[int, set[str]] = field(default_factory=dict)

    def for_store(self, store_id: int) -> set[str]:
        return self.all_stores | self.selected.get(store_id, set())

    def codes(self) -> set[str]:
        return self.global_codes | self.all_stores.union(*self.selected.values())


def permission_scopes(
    connection: Connection, tables: Tables, actor_id: int
) -> PermissionScopes:
    scopes = PermissionScopes()
    for row in connection.execute(permission_grants(connection, tables, actor_id)):
        if row.store_scope == "all":
            (
                scopes.global_codes if row.scope_type == "global" else scopes.all_stores
            ).add(row.code)
        elif row.scope_type == "store" and row.store_id is not None:
            scopes.selected.setdefault(row.store_id, set()).add(row.code)
    return scopes


def has_permission(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    code: str,
    store_id: int | None = None,
) -> bool:
    grants = permission_grants(connection, tables, actor_id).subquery()
    scope = grants.c.store_scope == "all"
    if store_id is not None:
        scope = or_(
            scope,
            and_(grants.c.store_scope == "selected", grants.c.store_id == store_id),
        )
    return (
        connection.scalar(
            select(grants.c.code)
            .where(
                grants.c.code == code,
                grants.c.scope_type == ("global" if store_id is None else "store"),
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


def stores_with_permissions(connection, tables, actor_id, *codes):
    entity, _, _ = business_calendar(connection, tables)
    store = tables["store"]
    scopes = permission_scopes(connection, tables, actor_id)
    required = set(codes)
    query = select(store.c.id, store.c.name).where(store.c.entity_id == entity)
    if not required <= scopes.all_stores:
        query = query.where(
            store.c.id.in_(
                [shop for shop in scopes.selected if required <= scopes.for_store(shop)]
            )
        )
    return connection.execute(query.order_by(store.c.active.desc(), store.c.id)).all()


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
    if action in {
        "inventory.receipt.post",
        "inventory.return.manual.confirm",
        "inventory.return.confirm",
        "inventory.merchant.shipment",
    }:
        balance, product = tables["stock_balance"], tables["product"]
        row = connection.execute(
            select(balance.c.book_qty, product.c.local_sku)
            .join(product, product.c.id == balance.c.product_id)
            .where(balance.c.product_id == int(values["product_id"]))
        ).one()
        delta = int(values["quantity"])
        before_values = {"book_qty": int(row.book_qty) - delta}
        values = {
            **values,
            "local_sku": row.local_sku,
            "qty_delta": delta,
            "book_qty": int(row.book_qty),
        }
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
