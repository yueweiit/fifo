"""Role permissions and per-assignment store scope. Changes are transactional."""

from collections import defaultdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import String, cast, func, select

from fifo_app import merchant_accounts
from fifo_app.auth import LoginName, NewPassword, hash_password, revoke_sessions
from fifo_app.contracts import DbId
from fifo_app.merchant_access import check_legacy_binding, user_memberships
from fifo_app.operations import (
    BusinessError,
    MERCHANT_STORE_PERMISSIONS,
    audit,
    has_permission,
    is_super_admin,
    permission_scopes,
    utc_now,
)

ACCESS_MANAGE = "settings.manage_access"
SYSTEM_ADMIN_ROLE = "system-super-admin"
SETTINGS_READ = "settings.read"
AUDIT_READ = "audit.read"
RECEIPT_POST = "inventory.receipt.post"
IMPAIRMENT_READ = "reports.impairment.read"
IMPAIRMENT_COMPANY_READ = "reports.impairment.company.read"
BATCH_ALLOCATION_MANAGE = "inventory.batch_allocation.manage"
BATCH_COST_MANAGE = "inventory.batch_cost.manage"
PROVISION_POLICY_MANAGE = "settings.provision_policy.manage"
PRODUCT_RULE_MANAGE = "catalog.product_rule.manage"
PRODUCT_SKU_MANAGE = "catalog.product_sku.manage"
CATALOG_READ = "catalog.read"
CATALOG_LINK_MANAGE = "catalog.link.manage"
SALES_SKU_MANAGE = "sales.sku_rule.manage"
STORE_CURRENCY_MANAGE = "store.currency.manage"
STORE_ALIAS_MANAGE = "store.alias.manage"
PAYMENT_TIME_REVIEW = "sales.payment_time.review"
SALE_DETAIL_REVIEW = "sales.detail_change.review"
SYNC_ISSUE_RESOLVE = "sales.sync_issue.resolve"
MERCHANT_STOCK_PERMISSIONS = {
    CATALOG_READ, "inventory.read", RECEIPT_POST, "inventory.count.submit",
    "inventory.adjustment.submit", "inventory.return.manual.confirm",
}
ACCESS_PERMISSIONS = {
    "audit.read": "global",
    CATALOG_READ: "global",
    CATALOG_LINK_MANAGE: "global",
    PRODUCT_RULE_MANAGE: "global",
    PRODUCT_SKU_MANAGE: "global",
    "expenses.payroll": "store",
    "expenses.read": "store",
    "expenses.sync": "global",
    "expenses.write": "store",
    "inventory.cost.read": "global",
    "inventory.read": "global",
    "inventory.count.submit": "global",
    "inventory.count.review": "global",
    "inventory.adjustment.submit": "global",
    "inventory.adjustment.review": "global",
    RECEIPT_POST: "global",
    "inventory.cancel.confirm": "store",
    "inventory.cancel.cost.read": "store",
    "inventory.provision.run": "global",
    BATCH_ALLOCATION_MANAGE: "global",
    BATCH_COST_MANAGE: "global",
    "inventory.return.confirm": "store",
    "inventory.return.cost.read": "store",
    "inventory.return.manual.confirm": "global",
    "reports.product_margin.read": "store",
    "reports.profit_loss.read": "store",
    "reports.profit_loss.confirm": "store",
    "reports.profit_loss.export": "store",
    "reports.fx.manage": "store",
    "reports.fx.sync": "global",
    IMPAIRMENT_READ: "store",
    IMPAIRMENT_COMPANY_READ: "global",
    "reports.returns.unattributed.read": "global",
    "sales.orders.read": "store",
    SALES_SKU_MANAGE: "store",
    "sales.refund.confirm": "store",
    PAYMENT_TIME_REVIEW: "store",
    SALE_DETAIL_REVIEW: "store",
    SYNC_ISSUE_RESOLVE: "store",
    ACCESS_MANAGE: "global",
    SETTINGS_READ: "global",
    PROVISION_POLICY_MANAGE: "global",
    "settings.warehouse_policy.manage": "global",
    STORE_CURRENCY_MANAGE: "store",
    STORE_ALIAS_MANAGE: "store",
}
USER_FIELDS = ("id", "login_name", "display_name", "status", "locale")
ROLE_FIELDS = ("id", "code", "name", "status", "system_admin")
NAME = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]
ROLE_CODE = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
NEW_LOGIN = Annotated[
    LoginName, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,95}$")
]
LOCALE = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*$", max_length=32),
]
PERMISSION_CODE = Annotated[str, StringConstraints(min_length=1, max_length=96)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Assignment(Input):
    role_id: DbId
    store_scope: Literal["all", "selected"]
    store_ids: list[DbId] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def valid_scope(self):
        if (self.store_scope == "selected") != bool(self.store_ids):
            raise ValueError("Store selections must match the assignment scope")
        if len(self.store_ids) != len(set(self.store_ids)):
            raise ValueError("Store selections must be distinct")
        return self


class UserProfile(Input):
    merchant: merchant_accounts.MerchantBinding | None = None
    display_name: NAME
    locale: LOCALE = "zh-CN"
    roles: list[Assignment] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def distinct_roles(self):
        if len(self.roles) != len({assignment.role_id for assignment in self.roles}):
            raise ValueError("Role assignments must be distinct")
        return self


class NewUser(UserProfile):
    login_name: NEW_LOGIN
    password: NewPassword


class UserEdit(UserProfile):
    locale: LOCALE
    roles: list[Assignment] = Field(max_length=100)
    revision: DbId | None
    password: NewPassword | None = None


class UserStatus(Input):
    revision: DbId | None
    status: Literal["active", "disabled"]


class RoleProfile(Input):
    name: NAME
    permissions: list[PERMISSION_CODE] = Field(default_factory=list, max_length=200)


class NewRole(RoleProfile):
    code: ROLE_CODE


class RoleEdit(RoleProfile):
    permissions: list[PERMISSION_CODE] = Field(max_length=200)
    revision: DbId | None


def lock_access(connection, tables) -> int:
    config = tables["business_settings"]
    entities = connection.scalars(
        select(config.c.id).order_by(config.c.id).limit(2).with_for_update()
    ).all()
    if len(entities) != 1:
        raise BusinessError("business_calendar_not_configured")
    return entities[0]


def require_access(connection, tables, actor: int, *, write=False):
    if write and not has_permission(connection, tables, actor, ACCESS_MANAGE):
        raise BusinessError("access_manage_denied", 403)
    if not write and not (
        has_permission(connection, tables, actor, SETTINGS_READ)
        or has_permission(connection, tables, actor, ACCESS_MANAGE)
    ):
        raise BusinessError("workspace_permission_denied", 403)


def active_admin_exists(connection, tables) -> bool:
    if is_super_admin(connection, tables):
        return True
    user, assignment, role, grant, permission = (
        tables[key]
        for key in ("app_user", "user_role", "role", "role_permission", "permission")
    )
    return (
        connection.scalar(
            select(user.c.id)
            .join(assignment, assignment.c.user_id == user.c.id)
            .join(role, role.c.id == assignment.c.role_id)
            .join(grant, grant.c.role_id == role.c.id)
            .join(permission, permission.c.id == grant.c.permission_id)
            .where(
                user.c.status == "active",
                role.c.status == "active",
                assignment.c.store_scope == "all",
                permission.c.code == ACCESS_MANAGE,
                permission.c.scope_type == "global",
            )
            .limit(1)
        )
        is not None
    )


def revision_column(tables, table):
    log = tables["audit_log"]
    return (
        select(func.max(log.c.id))
        .where(
            log.c.entity_type == table.name,
            log.c.entity_id == cast(table.c.id, String),
            log.c.action.like("settings.%"),
        )
        .correlate(table)
        .scalar_subquery()
        .label("revision")
    )


def summary(row) -> dict:
    result = {
        key: str(value) if value is not None and key in {"id", "revision"} else value
        for key, value in row._mapping.items()
    }
    if "system_admin" in result:
        result["system_admin"] = bool(result["system_admin"])
    return result


def user_profiles(connection, tables, query) -> list[dict]:
    users = [summary(row) for row in connection.execute(query)]
    assignment, scoped, role = (
        tables[key] for key in ("user_role", "user_role_store", "role")
    )
    by_user = defaultdict(dict)
    for row in connection.execute(
        select(
            assignment.c.user_id,
            assignment.c.role_id,
            role.c.name,
            role.c.system_admin,
            assignment.c.store_scope,
            scoped.c.store_id,
        )
        .join(role, role.c.id == assignment.c.role_id)
        .outerjoin(scoped, scoped.c.user_role_id == assignment.c.id)
        .where(assignment.c.user_id.in_([int(user["id"]) for user in users]))
        .order_by(assignment.c.role_id, scoped.c.store_id)
    ):
        roles = by_user[str(row.user_id)]
        role_id = str(row.role_id)
        if role_id not in roles:
            roles[role_id] = {
                "role_id": role_id,
                "name": row.name,
                "system_admin": bool(row.system_admin),
                "store_scope": row.store_scope,
                "store_ids": [],
            }
        if row.store_id is not None:
            roles[role_id]["store_ids"].append(str(row.store_id))
    return [{**item, "roles": list(by_user[item["id"]].values())} for item in users]


def role_profiles(connection, tables, query) -> list[dict]:
    roles = [summary(row) for row in connection.execute(query)]
    grant, permission = tables["role_permission"], tables["permission"]
    codes = defaultdict(list)
    for row in connection.execute(
        select(grant.c.role_id, permission.c.code, permission.c.scope_type)
        .join(permission, permission.c.id == grant.c.permission_id)
        .where(grant.c.role_id.in_([int(role["id"]) for role in roles]))
        .order_by(permission.c.code)
    ):
        codes[str(row.role_id)].append({"code": row.code, "scope_type": row.scope_type})
    return [{**item, "permissions": codes[item["id"]]} for item in roles]


def user_query(tables):
    user = tables["app_user"]
    return select(*(user.c[key] for key in USER_FIELDS), revision_column(tables, user))


def role_query(tables):
    role = tables["role"]
    return select(*(role.c[key] for key in ROLE_FIELDS), revision_column(tables, role))


def one_profile(rows, error_code: str) -> dict:
    if not rows:
        raise BusinessError(error_code, 404)
    return rows[0]


def read_user(connection, tables, user_id):
    profile = one_profile(
        user_profiles(
            connection,
            tables,
            user_query(tables).where(
                tables["app_user"].c.id == user_id,
            ),
        ),
        "user_not_found",
    )
    link = tables["merchant_user"]
    memberships = user_memberships(connection, tables, user_id)
    if memberships:
        profile["merchant_memberships"] = memberships
    binding = (
        connection.execute(select(link).where(link.c.user_id == user_id)).one_or_none()
        if len(memberships) == 1 else None
    )
    if binding and binding.profile:
        stores = memberships[0]["store_ids"] or [
            shop for role in profile["roles"] for shop in role["store_ids"]
        ]
        if binding.profile == "admin":
            shop = tables["merchant_shop"]
            stores = [
                str(key)
                for key in connection.scalars(
                    select(shop.c.store_id)
                    .where(shop.c.account_id == binding.account_id)
                    .order_by(shop.c.store_id)
                )
            ]
        profile["merchant"] = {
            "account_id": str(binding.account_id),
            "profile": binding.profile,
            "store_ids": stores,
        }
    return profile


def read_role(connection, tables, role_id):
    return one_profile(
        role_profiles(
            connection,
            tables,
            role_query(tables).where(
                tables["role"].c.id == role_id,
            ),
        ),
        "role_not_found",
    )


def replace_assignments(
    connection, tables, user_id, values, entity_id, *, system_admin=False
):
    role, store, assignments, scoped = (
        tables[key] for key in ("role", "store", "user_role", "user_role_store")
    )
    role_ids = {item.role_id for item in values}
    store_ids = {store_id for item in values for store_id in item.store_ids}
    roles = dict(
        connection.execute(
            select(role.c.id, role.c.system_admin).where(role.c.id.in_(role_ids))
        )
        .tuples()
        .all()
    )
    if role_ids != roles.keys():
        raise BusinessError("invalid_role_selection", 422)
    for item in values:
        if roles[item.role_id]:
            if not system_admin:
                raise BusinessError("super_admin_protected", 403)
            if item.store_scope != "all":
                raise BusinessError("super_admin_requires_all_stores", 422)
    if store_ids != set(
        connection.scalars(
            select(store.c.id).where(
                store.c.id.in_(store_ids),
                store.c.entity_id == entity_id,
            )
        )
    ):
        raise BusinessError("invalid_store_selection", 422)
    connection.execute(
        scoped.delete().where(
            scoped.c.user_role_id.in_(
                select(assignments.c.id).where(assignments.c.user_id == user_id),
            )
        )
    )
    connection.execute(assignments.delete().where(assignments.c.user_id == user_id))
    for item in sorted(values, key=lambda item: item.role_id):
        assignment_id = connection.execute(
            assignments.insert().values(
                user_id=user_id,
                role_id=item.role_id,
                store_scope=item.store_scope,
            )
        ).lastrowid
        if item.store_ids:
            connection.execute(
                scoped.insert(),
                [
                    {"user_role_id": assignment_id, "store_id": identifier}
                    for identifier in sorted(item.store_ids)
                ],
            )


def replace_permissions(connection, tables, role_id, codes):
    permission, grant = tables["permission"], tables["role_permission"]
    selected = list(
        connection.execute(
            select(permission.c.id, permission.c.code).where(
                permission.c.code.in_(codes)
            )
        )
    )
    if {item.code for item in selected} != set(codes) or len(set(codes)) != len(codes):
        raise BusinessError("invalid_permission_selection", 422)
    connection.execute(grant.delete().where(grant.c.role_id == role_id))
    if selected:
        connection.execute(
            grant.insert(),
            [{"role_id": role_id, "permission_id": item.id} for item in selected],
        )


def set_password(connection, tables, user_id, login_name, encoded):
    identity = tables["auth_identity"]
    current = connection.execute(
        select(identity.c.id, identity.c.user_id).where(
            identity.c.provider == "local",
            identity.c.subject_key == login_name,
        )
    ).one_or_none()
    if current is None:
        connection.execute(
            identity.insert().values(
                user_id=user_id,
                provider="local",
                subject_key=login_name,
                password_hash=encoded,
            )
        )
    elif current.user_id == user_id:
        connection.execute(
            identity.update()
            .where(identity.c.id == current.id)
            .values(password_hash=encoded)
        )
    else:
        raise BusinessError("login_name_in_use")
    revoke_sessions(connection, tables, user_id, utc_now())


def check_revision(profile, revision):
    if profile["revision"] != (str(revision) if revision is not None else None):
        raise BusinessError("access_revision_conflict")


def lock_user(connection, tables, user_id):
    user = tables["app_user"]
    connection.scalar(select(user.c.id).where(user.c.id == user_id).with_for_update())


def delegation_scope(connection, tables, actor):
    role = tables["role"]
    configured = connection.scalar(
        select(role.c.id).where(role.c.system_admin.is_(True)).limit(1)
    )
    if not configured or is_super_admin(connection, tables, actor):
        return None
    return permission_scopes(connection, tables, actor)


def require_grant_scope(scopes, permissions, store_scope, store_ids):
    for code, scope_type in permissions:
        if store_scope == "all":
            allowed = (
                scopes.global_codes if scope_type == "global" else scopes.all_stores
            )
            if code not in allowed:
                raise BusinessError("access_delegation_denied", 403)
        elif scope_type == "store" and any(
            code not in scopes.for_store(shop) for shop in store_ids
        ):
            raise BusinessError("access_delegation_denied", 403)


def require_assignment_scope(connection, tables, scopes, assignments):
    if scopes is None or not assignments:
        return
    grant, permission = tables["role_permission"], tables["permission"]
    by_role = defaultdict(list)
    for row in connection.execute(
        select(grant.c.role_id, permission.c.code, permission.c.scope_type)
        .join(permission, permission.c.id == grant.c.permission_id)
        .where(grant.c.role_id.in_({int(item["role_id"]) for item in assignments}))
    ):
        by_role[row.role_id].append((row.code, row.scope_type))
    for item in assignments:
        require_grant_scope(
            scopes,
            by_role[int(item["role_id"])],
            item["store_scope"],
            tuple(map(int, item["store_ids"])),
        )


def require_merchant_admin_scope(connection, tables, scopes, user_ids, *, account_id=None):
    if scopes is None:
        return
    member = tables["merchant_user"]
    query = select(member.c.admin_role_id).where(
        member.c.user_id.in_(user_ids), member.c.admin_role_id.is_not(None)
    )
    if account_id is not None:
        query = query.where(member.c.account_id == account_id)
    require_assignment_scope(connection, tables, scopes, [
        {"role_id": role_id, "store_scope": "all", "store_ids": []}
        for role_id in connection.scalars(query.distinct())
    ])


def require_user_management(connection, tables, scopes, profile, system_admin):
    if any(role["system_admin"] for role in profile["roles"]) and not system_admin:
        raise BusinessError("super_admin_protected", 403)
    require_assignment_scope(connection, tables, scopes, profile["roles"])
    require_merchant_admin_scope(connection, tables, scopes, [int(profile["id"])])
    if scopes is not None:
        assigned_shops = {
            int(shop) for item in profile.get("merchant_memberships", []) for shop in item["store_ids"]
        }
        if assigned_shops:
            require_grant_scope(
                scopes, [(code, "store") for code in MERCHANT_STORE_PERMISSIONS], "selected", assigned_shops,
            )


def require_role_scope(connection, tables, scopes, previous, codes):
    if previous and previous["system_admin"]:
        raise BusinessError("super_admin_protected", 403)
    if scopes is None:
        return
    codes = (
        set(codes) | {entry["code"] for entry in previous["permissions"]}
        if previous
        else set(codes)
    )
    if not codes <= scopes.codes():
        raise BusinessError("access_delegation_denied", 403)
    if not previous or not codes:
        return
    assignment, scoped, permission = (
        tables[key] for key in ("user_role", "user_role_store", "permission")
    )
    permissions = (
        connection.execute(
            select(permission.c.code, permission.c.scope_type).where(
                permission.c.code.in_(codes)
            )
        )
        .tuples()
        .all()
    )
    for row in connection.execute(
        select(assignment.c.store_scope, scoped.c.store_id)
        .outerjoin(scoped, scoped.c.user_role_id == assignment.c.id)
        .where(assignment.c.role_id == int(previous["id"]))
    ):
        shops = (row.store_id,) if row.store_id is not None else ()
        require_grant_scope(scopes, permissions, row.store_scope, shops)


def protect_admins(connection, tables, had_super_admin):
    if had_super_admin and not is_super_admin(connection, tables):
        raise BusinessError("last_super_admin")
    if not active_admin_exists(connection, tables):
        raise BusinessError("last_access_admin")


def ensure_merchant_role(connection, tables, code, permissions):
    role = tables["role"]
    key = "_merchant_" + code
    identifier = connection.scalar(select(role.c.id).where(role.c.code == key))
    if identifier is None:
        identifier = connection.execute(role.insert().values(code=key, name=key, status="active")).lastrowid
        replace_permissions(connection, tables, identifier, permissions)
    return identifier


def ensure_merchant_staff_roles(connection, tables):
    return (
        ensure_merchant_role(connection, tables, "stock", MERCHANT_STOCK_PERMISSIONS),
        ensure_merchant_role(connection, tables, "stores", MERCHANT_STORE_PERMISSIONS),
    )


def merchant_assignments(connection, tables, actor, binding, scopes):
    if not merchant_accounts.can_manage(connection, tables, actor):
        raise BusinessError("access_manage_denied", 403)
    admin = {
        AUDIT_READ,
        ACCESS_MANAGE,
        SETTINGS_READ,
        CATALOG_LINK_MANAGE,
        PRODUCT_SKU_MANAGE,
        SALES_SKU_MANAGE,
        "settings.warehouse_policy.manage",
    }
    if binding.profile == "admin":
        role = ensure_merchant_role(connection, tables, "admin", MERCHANT_STOCK_PERMISSIONS | MERCHANT_STORE_PERMISSIONS | admin)
        require_assignment_scope(connection, tables, scopes, [
            {"role_id": role, "store_scope": "all", "store_ids": []},
        ])
        return [], role
    if scopes is not None:
        require_grant_scope(
            scopes, [(code, "store") for code in MERCHANT_STORE_PERMISSIONS], "selected", binding.store_ids,
        )
    stock, _ = ensure_merchant_staff_roles(connection, tables)
    return [Assignment(role_id=stock, store_scope="all")], None


def save_user(connection, tables, actor, request_id, entity, body, user_id=None):
    user = tables["app_user"]
    now = utc_now()
    before = None
    had_super_admin = is_super_admin(connection, tables)
    system_admin = is_super_admin(connection, tables, actor)
    scopes = delegation_scope(connection, tables, actor)
    roles = body.roles
    merchant_admin_role = None
    if body.merchant:
        if roles:
            raise BusinessError("merchant_role_conflict", 422)
        binding = merchant_accounts.attach_store(
            connection, tables, actor, request_id, entity, body.merchant
        )
        roles, merchant_admin_role = merchant_assignments(connection, tables, actor, binding, scopes)
    elif any(role.store_scope == "all" for role in roles):
        role = tables["role"]
        if connection.scalar(select(role.c.id).where(
            role.c.id.in_([assignment.role_id for assignment in roles if assignment.store_scope == "all"]),
            role.c.code == "_merchant_stores",
        )):
            raise BusinessError("invalid_store_selection", 422)
    require_assignment_scope(
        connection, tables, scopes, [item.model_dump() for item in roles]
    )
    if user_id is None:
        if (
            connection.scalar(
                select(user.c.id).where(user.c.login_name == body.login_name)
            )
            is not None
        ):
            raise BusinessError("login_name_in_use")
        user_id = connection.execute(
            user.insert().values(
                login_name=body.login_name,
                display_name=body.display_name,
                locale=body.locale,
                status="active",
            )
        ).lastrowid
        previous_login = body.login_name
        action = "settings.user.create"
    else:
        lock_user(connection, tables, user_id)
        before = read_user(connection, tables, user_id)
        check_revision(before, body.revision)
        require_user_management(connection, tables, scopes, before, system_admin)
        if "merchant" in body.model_fields_set:
            check_legacy_binding(connection, tables, user_id)
        previous_login = before["login_name"]
        connection.execute(
            user.update()
            .where(user.c.id == user_id)
            .values(
                display_name=body.display_name,
                locale=body.locale,
            )
        )
        action = "settings.user.update"
    replace_assignments(
        connection, tables, user_id, roles, entity, system_admin=system_admin
    )
    if body.merchant:
        merchant_accounts.bind(
            connection, tables, actor, request_id, user_id, binding, entity,
            admin_role_id=merchant_admin_role,
        )
    elif before and before.get("merchant") and "merchant" in body.model_fields_set:
        if not merchant_accounts.can_manage(connection, tables, actor):
            raise BusinessError("access_manage_denied", 403)
        binding = tables["merchant_user"]
        connection.execute(binding.delete().where(binding.c.user_id == user_id))
    if body.password is not None:
        set_password(
            connection, tables, user_id, previous_login, hash_password(body.password)
        )
    protect_admins(connection, tables, had_super_admin)
    after = read_user(connection, tables, user_id)
    if before == after and body.password is None:
        return after
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=action,
        entity_type="app_user",
        entity_id=user_id,
        before_values=before,
        values={**after, "password_changed": body.password is not None},
        recorded_at=now,
    )
    return read_user(connection, tables, user_id)


def change_user_status(connection, tables, actor, request_id, user_id, body):
    lock_user(connection, tables, user_id)
    before = read_user(connection, tables, user_id)
    check_revision(before, body.revision)
    had_super_admin = is_super_admin(connection, tables)
    require_user_management(
        connection,
        tables,
        delegation_scope(connection, tables, actor),
        before,
        is_super_admin(connection, tables, actor),
    )
    if before["status"] == body.status:
        return before
    if actor == user_id and body.status == "disabled":
        raise BusinessError("cannot_disable_self")
    user = tables["app_user"]
    now = utc_now()
    connection.execute(
        user.update().where(user.c.id == user_id).values(status=body.status)
    )
    protect_admins(connection, tables, had_super_admin)
    if body.status == "disabled":
        revoke_sessions(connection, tables, user_id, now)
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.user.disable"
        if body.status == "disabled"
        else "settings.user.enable",
        entity_type="app_user",
        entity_id=user_id,
        before_values=before,
        values={**before, "status": body.status},
        recorded_at=now,
    )
    return read_user(connection, tables, user_id)


def save_role(connection, tables, actor, request_id, body, role_id=None):
    role = tables["role"]
    before = None
    scopes = delegation_scope(connection, tables, actor)
    if role_id is None:
        if body.code == SYSTEM_ADMIN_ROLE:
            raise BusinessError("super_admin_protected", 403)
        require_role_scope(connection, tables, scopes, None, body.permissions)
        if (
            connection.scalar(select(role.c.id).where(role.c.code == body.code))
            is not None
        ):
            raise BusinessError("role_code_in_use")
        role_id = connection.execute(
            role.insert().values(
                code=body.code,
                name=body.name,
                status="active",
            )
        ).lastrowid
        action = "settings.role.create"
    else:
        before = read_role(connection, tables, role_id)
        if before["code"].startswith("_merchant_"):
            raise BusinessError("merchant_role_conflict", 403)
        check_revision(before, body.revision)
        require_role_scope(connection, tables, scopes, before, body.permissions)
        connection.execute(
            role.update().where(role.c.id == role_id).values(name=body.name)
        )
        action = "settings.role.update"
    replace_permissions(connection, tables, role_id, body.permissions)
    if not active_admin_exists(connection, tables):
        raise BusinessError("last_access_admin")
    after = read_role(connection, tables, role_id)
    if before == after:
        return after
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=action,
        entity_type="role",
        entity_id=role_id,
        before_values=before,
        values=after,
        recorded_at=utc_now(),
    )
    return read_role(connection, tables, role_id)
