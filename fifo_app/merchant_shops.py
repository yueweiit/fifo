"""Resolve a Jingzhi source shop before any order is posted."""

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.exc import IntegrityError

from fifo_app.jingzhi_client import JingzhiError, identifier
from fifo_app.operations import audit, business_calendar, utc_now


UNKNOWN_PLATFORM = "jingzhi_pending"


def shop_identity(header, rows, field):
    values = {identifier(row.get(field)) for row in [header, *rows]} - {None}
    if len(values) != 1:
        raise JingzhiError("merchant_identity_missing")
    return values.pop()


def shop_platform(header, rows):
    values = [value for row in (header, *rows) if (value := identifier(row.get("shopSource"), 32))]
    shop_type = header.get("shopType")
    if not values and isinstance(shop_type, str) and (platform := identifier(shop_type, 32)):
        values.append(platform)
    codes = {value.lower() for value in values}
    if len(codes) > 1 or UNKNOWN_PLATFORM in codes:
        raise JingzhiError("merchant_identity_conflict")
    return values[0] if values else None


def shop_name(header, rows):
    names = {identifier(row.get("shopName"), 192) for row in [header, *rows]} - {None}
    return names.pop() if len(names) == 1 else None


def active_links(conn, tables, entity, account_id, uid, platform):
    store, link = (tables[name] for name in ("store", "merchant_shop"))
    query = (
        select(store.c.id, store.c.platform, store.c.name, store.c.external_store_id, link.c.merchant_uid)
        .join(link, link.c.store_id == store.c.id)
        .where(
            func.coalesce(link.c.source_shop_uid, store.c.external_store_id) == uid,
            store.c.entity_id == entity,
            store.c.active == 1,
            link.c.account_id == account_id,
            link.c.active.is_(True),
        )
    )
    if platform:
        query = query.where(func.lower(store.c.platform).in_((platform.lower(), UNKNOWN_PLATFORM)))
    return conn.execute(query.with_for_update()).all()


def remember_identity(conn, tables, account_id, uid, platform, store_id):
    history = tables["merchant_shop_identity"]
    key = (history.c.account_id == account_id, history.c.source_shop_uid == uid, history.c.platform == platform)
    statement = insert(history).values(account_id=account_id, platform=platform, source_shop_uid=uid, store_id=store_id)
    conn.execute(statement.on_duplicate_key_update(store_id=history.c.store_id))
    if conn.scalar(select(history.c.store_id).where(*key)) != store_id:
        raise JingzhiError("merchant_shop_reassignment_conflict")


def resolve_store(conn, tables, account_id, header, rows, *, remember=True):
    uid = shop_identity(header, rows, "shopUid")
    merchant = shop_identity(header, rows, "merchantUid")
    account, store, link, history = (
        tables[name] for name in ("source_account", "store", "merchant_shop", "merchant_shop_identity")
    )
    if not conn.scalar(select(account.c.active).where(account.c.id == account_id)):
        raise JingzhiError("source_account_unavailable")
    entity, _, _ = business_calendar(conn, tables)
    platform = shop_platform(header, rows)
    matches = active_links(conn, tables, entity, account_id, uid, platform)
    if len(matches) != 1:
        raise JingzhiError("shop_unmapped")
    match = matches[0]
    if match.merchant_uid and match.merchant_uid != merchant:
        raise JingzhiError("merchant_identity_conflict")
    upstream = (history.c.account_id == account_id, history.c.source_shop_uid == uid)
    if platform:
        upstream += (func.lower(history.c.platform).in_((platform.lower(), UNKNOWN_PLATFORM)),)
    bindings = conn.execute(select(history.c.platform, history.c.store_id).where(*upstream)).all()
    if any(row.store_id != match.id for row in bindings):
        raise JingzhiError("merchant_shop_reassignment_conflict")
    if not remember:
        return match.id
    saved_platform = match.platform
    name = shop_name(header, rows)
    updates = {}
    if platform and match.platform == UNKNOWN_PLATFORM:
        updates["platform"] = saved_platform = platform
    if name and match.name == match.external_store_id and name != match.name:
        updates["name"] = name
    if updates:
        try:
            conn.execute(store.update().where(store.c.id == match.id).values(**updates))
        except IntegrityError as error:
            if error.orig.args[0] != 1062:
                raise
            raise JingzhiError("merchant_shop_overlap_unverified") from None
    if not any(row.platform == saved_platform for row in bindings):
        remember_identity(conn, tables, account_id, uid, saved_platform, match.id)
    if not match.merchant_uid:
        conn.execute(
            link.update().where(link.c.store_id == match.id, link.c.account_id == account_id)
            .values(merchant_uid=merchant)
        )
    return match.id


def has_order_in_another_shop(conn, tables, entity, header, store_id=None, *, discovering=False):
    """Recognize conflicting order evidence without merging different shop IDs."""
    order, alias, store = (
        tables[name] for name in ("merchant_order", "merchant_order_source", "store")
    )
    source_id = identifier(header.get("id"), 160)
    number = identifier(header.get("orderNo"), 160)
    platform_no = identifier(header.get("shopOrderNo"), 160)
    scope = [store.c.entity_id == entity]
    if store_id is not None:
        scope.append(order.c.store_id != store_id)

    def exists(source, *filters):
        return conn.scalar(
            select(order.c.store_id)
            .select_from(source.join(store, store.c.id == order.c.store_id))
            .where(*scope, *filters).limit(1)
        ) is not None

    # A repeated number alone is legitimate in separate shops. A source ID
    # with another matching number is conflicting evidence across shop IDs.
    if source_id:
        if exists(order, order.c.source_order_id == source_id,
                  or_(order.c.order_no == number if number else False,
                      order.c.platform_order_no == platform_no if platform_no else False)):
            return True
        if exists(
            alias.join(order, (alias.c.store_id == order.c.store_id) & (alias.c.order_no == order.c.order_no)),
            alias.c.external_order_id == source_id,
            or_(alias.c.external_order_no == number if number else False,
                order.c.platform_order_no == platform_no if platform_no else False),
        ):
            return True
    # Applying a previously unverified shop route deserves a stricter check.
    return bool(discovering and number and platform_no and exists(
        order, order.c.platform_order_no == platform_no, order.c.order_no == number,
    ))


def discover_store(conn, tables, entity, account_id, header, rows, actor, request_id):
    """Attach a new source only after checking known stores and historical aliases."""
    uid = shop_identity(header, rows, "shopUid")
    merchant = shop_identity(header, rows, "merchantUid")
    platform = shop_platform(header, rows)
    store, link, history, source, account = (
        tables[name] for name in (
            "store", "merchant_shop", "merchant_shop_identity", "source_account", "merchant_account",
        )
    )
    if not conn.scalar(select(account.c.discover_shops).where(account.c.account_id == account_id)):
        raise JingzhiError("shop_unmapped")
    if not conn.scalar(select(source.c.active).where(source.c.id == account_id)):
        raise JingzhiError("source_account_unavailable")
    if active_links(conn, tables, entity, account_id, uid, platform):
        return resolve_store(conn, tables, account_id, header, rows)
    routes = conn.execute(
        select(link.c.store_id, link.c.account_id, link.c.merchant_uid)
        .join(store, store.c.id == link.c.store_id)
        .where(
            store.c.entity_id == entity,
            or_(link.c.source_shop_uid == uid,
                (link.c.source_shop_uid.is_(None)) & (store.c.external_store_id == uid)),
        )
    ).all()
    past = conn.execute(
        select(history.c.account_id, history.c.store_id)
        .join(store, store.c.id == history.c.store_id)
        .where(history.c.source_shop_uid == uid, store.c.entity_id == entity)
    ).all()
    if any(row.account_id == account_id for row in [*routes, *past]):
        # Disabled, changed or historical routes require explicit review.
        raise JingzhiError("merchant_shop_reassignment_conflict")
    related = {row.store_id for row in [*routes, *past]}
    candidates = conn.execute(
        select(store.c.id, store.c.platform, store.c.active)
        .where(store.c.entity_id == entity,
               or_(store.c.external_store_id == uid, store.c.id.in_(related)))
        .order_by(store.c.id).with_for_update()
    ).all()
    if candidates:
        # A saved source route is authoritative even without a platform. For
        # an unlinked source, the shop number alone cannot prove equivalence.
        matches = [row for row in candidates if platform and row.platform.lower() == platform.lower()]
        if len(matches) != 1 or not matches[0].active or any(row.platform == UNKNOWN_PLATFORM for row in candidates):
            raise JingzhiError("merchant_shop_overlap_unverified")
        match = matches[0]
        other_routes = [row for row in routes if row.store_id == match.id]
        if any(row.merchant_uid and row.merchant_uid != merchant for row in other_routes):
            raise JingzhiError("merchant_shop_overlap_unverified")
        if conn.scalar(select(link.c.store_id).where(
            link.c.account_id == account_id, link.c.store_id == match.id,
        )):
            raise JingzhiError("merchant_shop_reassignment_conflict")
        store_id, created = match.id, False
    else:
        store_id, created = None, True
    if has_order_in_another_shop(conn, tables, entity, header, store_id, discovering=True):
        raise JingzhiError("merchant_shop_overlap_unverified")
    if created:
        store_id = conn.execute(
            store.insert().values(
                entity_id=entity, platform=platform or UNKNOWN_PLATFORM, external_store_id=uid,
                name=shop_name(header, rows) or uid, active=1,
            )
        ).lastrowid
    conn.execute(link.insert().values(
        account_id=account_id, store_id=store_id, source_shop_uid=uid, merchant_uid=merchant, active=True,
    ))
    resolve_store(conn, tables, account_id, header, rows)
    conn.execute(account.update().where(account.c.account_id == account_id).values(
        config_revision=account.c.config_revision + 1
    ))
    audit(
        conn, tables, request_id=request_id, actor_id=actor, actor_type="task",
        action="settings.merchant.shop_discovered", entity_type="store", entity_id=store_id,
        values={"account_id": str(account_id), "created": created, "platform": platform},
        recorded_at=utc_now(),
    )
    return store_id
