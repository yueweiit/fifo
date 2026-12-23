"""Initialize browser access for an existing active account in a new ledger."""

import argparse
from getpass import getpass
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from fifo_app.access import (
    ACCESS_MANAGE,
    ACCESS_PERMISSIONS,
    AUDIT_READ,
    SETTINGS_READ,
    SYSTEM_ADMIN_ROLE,
    active_admin_exists,
    lock_access,
    lock_user,
    replace_permissions,
    set_password,
)
from fifo_app.auth import NewPassword, hash_password
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.operations import (
    BusinessError,
    active_actor,
    audit,
    is_super_admin,
    utc_now,
)

BOOTSTRAP_ROLE = "access-admin"


def register_permissions(connection, tables):
    permission = tables["permission"]
    existing = dict(
        connection.execute(select(permission.c.code, permission.c.scope_type))
        .tuples()
        .all()
    )
    for code, scope in ACCESS_PERMISSIONS.items():
        if code in existing and existing[code] != scope:
            raise BusinessError("permission_scope_conflict")
    missing = [
        {"code": code, "scope_type": scope}
        for code, scope in ACCESS_PERMISSIONS.items()
        if code not in existing
    ]
    if missing:
        connection.execute(permission.insert(), missing)


def bootstrap(connection, tables, login_name, password):
    lock_access(connection, tables)
    register_permissions(connection, tables)
    if active_admin_exists(connection, tables):
        raise BusinessError("access_already_initialized")
    user, role = tables["app_user"], tables["role"]
    user_id = connection.scalar(
        select(user.c.id).where(
            user.c.login_name == login_name,
            user.c.status == "active",
        )
    )
    if user_id is None:
        raise BusinessError("actor_unavailable")
    lock_user(connection, tables, user_id)
    if (
        connection.scalar(select(role.c.id).where(role.c.code == BOOTSTRAP_ROLE))
        is not None
    ):
        raise BusinessError("role_code_in_use")
    role_id = connection.execute(
        role.insert().values(
            code=BOOTSTRAP_ROLE,
            name="Access administrator",
            status="active",
        )
    ).lastrowid
    replace_permissions(
        connection, tables, role_id, [ACCESS_MANAGE, SETTINGS_READ, AUDIT_READ]
    )
    connection.execute(
        tables["user_role"]
        .insert()
        .values(
            user_id=user_id,
            role_id=role_id,
            store_scope="all",
        )
    )
    set_password(connection, tables, user_id, login_name, hash_password(password))
    audit(
        connection,
        tables,
        request_id=uuid4().hex,
        actor_id=user_id,
        action="settings.access.bootstrap",
        entity_type="app_user",
        entity_id=user_id,
        values={"role_id": str(role_id), "store_scope": "all"},
        recorded_at=utc_now(),
    )


def grant_first_super_admin(connection, tables, login_name):
    lock_access(connection, tables)
    user_id = active_actor(connection, tables, login_name)
    lock_user(connection, tables, user_id)
    if is_super_admin(connection, tables, user_id):
        return
    if is_super_admin(connection, tables):
        raise BusinessError("super_admin_already_initialized")
    identity, role, assignment = (
        tables[name] for name in ("auth_identity", "role", "user_role")
    )
    if (
        connection.scalar(
            select(identity.c.id).where(
                identity.c.user_id == user_id,
                identity.c.provider == "local",
                identity.c.subject_key == login_name,
            )
        )
        is None
    ):
        raise BusinessError("super_admin_login_required")
    register_permissions(connection, tables)
    existing = connection.execute(
        select(role.c.id, role.c.system_admin).where(role.c.code == SYSTEM_ADMIN_ROLE)
    ).one_or_none()
    if existing is None:
        role_id = connection.execute(
            role.insert().values(
                code=SYSTEM_ADMIN_ROLE,
                name="System administrator",
                status="active",
                system_admin=True,
            )
        ).lastrowid
    elif existing.system_admin:
        role_id = existing.id
    else:
        raise BusinessError("role_code_in_use")
    connection.execute(
        assignment.insert().values(user_id=user_id, role_id=role_id, store_scope="all")
    )
    audit(
        connection,
        tables,
        request_id=uuid4().hex,
        actor_id=user_id,
        action="settings.access.super_admin.grant",
        entity_type="app_user",
        entity_id=user_id,
        values={"role_id": str(role_id), "store_scope": "all"},
        recorded_at=utc_now(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "login_name", help="Existing active account (normalized login name)"
    )
    parser.add_argument(
        "--grant-super-admin",
        action="store_true",
        help="Grant the first protected role to an existing browser login",
    )
    options = parser.parse_args()
    if not options.grant_super_admin:
        password = getpass("Initial account password: ")
        if password != getpass("Confirm password: "):
            parser.exit(2, "Passwords did not match.\n")
        try:
            secret = TypeAdapter(NewPassword).validate_python(password)
        except ValidationError:
            parser.exit(2, "Use a password between 12 and 128 characters.\n")
    engine = create_db_engine(database_url())
    try:
        tables = Tables(engine)
        with engine.begin() as connection:
            login_name = options.login_name.strip().lower()
            if options.grant_super_admin:
                grant_first_super_admin(connection, tables, login_name)
            else:
                bootstrap(connection, tables, login_name, secret)
    except BusinessError as error:
        parser.exit(2, f"Initialization failed ({error.code}).\n")
    finally:
        engine.dispose()
    print(
        "Super administrator assigned."
        if options.grant_super_admin
        else "Browser access initialized."
    )


if __name__ == "__main__":
    main()
