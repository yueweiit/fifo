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
    active_admin_exists,
    lock_access,
    lock_user,
    replace_permissions,
    set_password,
)
from fifo_app.auth import NewPassword, hash_password
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.operations import BusinessError, audit, utc_now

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "login_name", help="Existing active account (normalized login name)"
    )
    options = parser.parse_args()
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
            bootstrap(connection, tables, options.login_name.strip().lower(), secret)
    except BusinessError as error:
        parser.exit(2, f"Initialization failed ({error.code}).\n")
    finally:
        engine.dispose()
    print("Browser access initialized.")


if __name__ == "__main__":
    main()
