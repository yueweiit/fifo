"""Copy access only, from a read-only source into a newly migrated empty database."""

import argparse
import os
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from fifo_app.access import ACCESS_MANAGE
from fifo_app.bootstrap_access import register_permissions
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.operations import (
    BusinessError,
    active_actor,
    as_database_time,
    audit,
    has_permission,
    utc_now,
)

ACCESS_TABLES = (
    "app_user",
    "auth_identity",
    "role",
    "permission",
    "role_permission",
    "user_role",
    "store",
    "user_role_store",
)


def initialize(source, target, tables, *, actor_login, admin_login, start_at, zone):
    """Both connections must be inside transactions. Never modify the source."""
    if not start_at.utcoffset() == start_at.astimezone(ZoneInfo(zone)).utcoffset():
        raise BusinessError("opening_timezone_invalid")
    if any(
        target.scalar(select(1).select_from(table).limit(1))
        for table in tables.metadata.tables.values()
        if table.name != "permission"
    ):
        raise BusinessError("opening_target_not_empty")
    entity = source.execute(select(tables["business_settings"].c.id)).scalar_one()
    store, scoped = tables["store"], tables["user_role_store"]
    refs = set(source.scalars(select(scoped.c.store_id)))
    now = utc_now()
    grants = {}
    for name in ACCESS_TABLES:
        table = tables[name]
        query = select(table)
        if name == "auth_identity":
            query = query.where(table.c.provider == "local")
        if name == "store":
            admin = active_actor(target, tables, admin_login)
            target.execute(
                tables["business_settings"]
                .insert()
                .values(
                    id=entity,
                    business_start_at=as_database_time(start_at),
                    business_timezone=zone,
                    activated_by=admin,
                    activated_at=now,
                    require_opening=True,
                )
            )
            query = select(
                store.c.id,
                store.c.entity_id,
                store.c.platform,
                store.c.external_store_id,
                store.c.name,
                store.c.active,
            ).where(store.c.id.in_(refs), store.c.entity_id == entity)
        rows = [dict(row) for row in source.execute(query).mappings()]
        if name == "store" and (
            {r["id"] for r in rows} != refs
            or any(
                not r["platform"].strip() or not r["external_store_id"].strip()
                for r in rows
            )
        ):
            raise BusinessError("opening_store_identity_invalid")
        if name == "permission":
            seeded = {p.code: p for p in target.execute(select(table))}
            for row in rows:
                existing = seeded.get(row["code"])
                if existing and existing.scope_type != row["scope_type"]:
                    raise BusinessError("permission_scope_conflict")
                grants[row["id"]] = (
                    existing.id
                    if existing
                    else target.execute(
                        table.insert().values(
                            code=row["code"], scope_type=row["scope_type"]
                        )
                    ).lastrowid
                )
            continue
        if name == "role_permission":
            for row in rows:
                row["permission_id"] = grants[row["permission_id"]]
        if rows:
            target.execute(table.insert(), rows)
    register_permissions(target, tables)
    active_actor(target, tables, actor_login)
    admin = active_actor(target, tables, admin_login)
    identity = tables["auth_identity"]
    if not target.scalar(
        select(identity.c.id).where(
            identity.c.user_id == admin,
            identity.c.subject_key == admin_login,
            identity.c.provider == "local",
            identity.c.password_hash.is_not(None),
        )
    ) or not has_permission(target, tables, admin, ACCESS_MANAGE):
        raise BusinessError("opening_admin_missing")
    request_id = uuid4().hex
    for name in ("app_user", "role"):
        for identifier in target.scalars(select(tables[name].c.id)):
            audit(
                target,
                tables,
                actor_id=admin,
                request_id=request_id,
                recorded_at=now,
                action="settings.access.restore",
                entity_type=name,
                entity_id=identifier,
                values={"source": "access_only"},
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--empty-database", required=True)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--start-at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--zone", default="Asia/Shanghai")
    args = parser.parse_args()
    dest = database_url()
    origin = make_url(os.environ["FIFO_ACCESS_SOURCE_URL"])
    if (
        dest.database != args.empty_database
        or origin.drivername != dest.drivername
        or not origin.database
        or origin.database.casefold() == dest.database.casefold()
    ):
        parser.error("Use a different, explicitly named empty target database")
    src, dst = create_db_engine(origin), create_db_engine(dest)
    try:
        tables = Tables(dst)
        with src.connect().execution_options(
            isolation_level="REPEATABLE READ"
        ) as source:
            source.execute(
                text("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            )
            with dst.begin() as target:
                initialize(
                    source,
                    target,
                    tables,
                    actor_login=os.environ["FIFO_ACTOR_LOGIN"],
                    admin_login=args.admin,
                    start_at=args.start_at,
                    zone=args.zone,
                )
    finally:
        src.dispose()
        dst.dispose()


if __name__ == "__main__":
    main()
