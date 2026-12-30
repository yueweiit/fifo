"""Edit the people and shop grants belonging to one merchant account."""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert

from fifo_app.operations import BusinessError, MERCHANT_STORE_PERMISSIONS, audit, utc_now


def access_by_account(connection, tables, account_ids):
    member, grant = (tables[name] for name in ("merchant_user", "merchant_store_grant"))
    members = defaultdict(list)
    grants = defaultdict(lambda: defaultdict(list))
    for account_id, user_id in connection.execute(
        select(member.c.account_id, member.c.user_id)
        .where(member.c.account_id.in_(account_ids))
        .order_by(member.c.user_id)
    ):
        members[account_id].append(user_id)
    for account_id, store_id, user_id in connection.execute(
        select(grant.c.account_id, grant.c.store_id, grant.c.user_id)
        .where(grant.c.account_id.in_(account_ids))
        .order_by(grant.c.store_id, grant.c.user_id)
    ):
        grants[account_id][store_id].append(user_id)
    return members, grants


def user_memberships(connection, tables, user_id):
    member, grant = (tables[name] for name in ("merchant_user", "merchant_store_grant"))
    assignments = defaultdict(list)
    for account_id, store_id in connection.execute(
        select(grant.c.account_id, grant.c.store_id)
        .where(grant.c.user_id == user_id)
        .order_by(grant.c.store_id)
    ):
        assignments[account_id].append(str(store_id))
    return [
        {
            "account_id": str(account_id),
            "store_ids": assignments[account_id],
        }
        for account_id in connection.scalars(
            select(member.c.account_id)
            .where(member.c.user_id == user_id)
            .order_by(member.c.account_id)
        )
    ]


def update_access(connection, tables, actor, request_id, entity, account_id, user_ids, assignments):
    # The access write entry point serializes edits to roles, users and bindings.
    from fifo_app.access import delegation_scope, require_grant_scope, require_merchant_admin_scope

    members, grants = access_by_account(connection, tables, [account_id])
    before_members = set(members[account_id])
    after_members = before_members if user_ids is None else set(user_ids)
    before = {shop: set(people) for shop, people in grants[account_id].items()}
    after = {shop: people & after_members for shop, people in before.items()}
    member, grant, user, link, store = (
        tables[name] for name in ("merchant_user", "merchant_store_grant", "app_user", "merchant_shop", "store")
    )
    added_members = after_members - before_members
    if assignments:
        for item in assignments:
            after[item.store_id] = set(item.user_ids)
            if not after[item.store_id] <= after_members:
                raise BusinessError("merchant_grant_requires_member", 422)
        shops = {item.store_id for item in assignments}
        linked = set(connection.scalars(
            select(link.c.store_id)
            .join(store, store.c.id == link.c.store_id)
            .where(link.c.account_id == account_id, link.c.store_id.in_(shops), store.c.entity_id == entity)
        ))
        if linked != shops:
            raise BusinessError("invalid_store_selection", 422)
    added_grants = {
        (shop, person)
        for shop, people in after.items()
        for person in people - before.get(shop, set())
    }
    removed_grants = {
        (shop, person)
        for shop, people in before.items()
        for person in people - after[shop]
    }
    people = added_members | {person for _, person in added_grants}
    if people and people != set(connection.scalars(
        select(user.c.id).where(user.c.id.in_(people), user.c.status == "active")
    )):
        raise BusinessError("merchant_member_unavailable", 422)
    added_shops = {shop for shop, _ in added_grants}
    if added_shops and added_shops != set(connection.scalars(
        select(link.c.store_id)
        .join(store, store.c.id == link.c.store_id)
        .where(link.c.account_id == account_id, link.c.store_id.in_(added_shops),
               link.c.active.is_(True), store.c.active == 1, store.c.entity_id == entity)
    )):
        raise BusinessError("invalid_store_selection", 422)
    changed_shops = {shop for shop, _ in added_grants | removed_grants}
    scopes = delegation_scope(connection, tables, actor)
    if scopes is not None and changed_shops:
        require_grant_scope(
            scopes, [(code, "store") for code in MERCHANT_STORE_PERMISSIONS], "selected", changed_shops,
        )
    if added_members:
        connection.execute(insert(member), [
            {"account_id": account_id, "user_id": person} for person in sorted(added_members)
        ])
    for shop, person in sorted(removed_grants):
        connection.execute(grant.delete().where(
            grant.c.account_id == account_id, grant.c.user_id == person, grant.c.store_id == shop,
        ))
    removed_members = before_members - after_members
    if removed_members:
        require_merchant_admin_scope(connection, tables, scopes, removed_members, account_id=account_id)
        connection.execute(member.delete().where(
            member.c.account_id == account_id, member.c.user_id.in_(removed_members),
        ))
    if added_grants:
        connection.execute(insert(grant), [
            {"account_id": account_id, "user_id": person, "store_id": shop}
            for shop, person in sorted(added_grants)
        ])
    reassigned = {person for _, person in added_grants | removed_grants} & after_members
    if reassigned:
        # A subsequent legacy edit must not replace modern per-shop assignments.
        connection.execute(member.update().where(
            member.c.account_id == account_id, member.c.user_id.in_(reassigned),
        ).values(profile=None))
    changed_users = added_members | removed_members | reassigned
    for person in sorted(changed_users):
        audit(
            connection, tables, request_id=request_id, actor_id=actor,
            action="settings.merchant.user_access", entity_type="app_user", entity_id=person,
            before_values={"account_id": str(account_id), "bound": person in before_members,
                           "store_ids": [str(shop) for shop in sorted(before) if person in before[shop]]},
            values={"account_id": str(account_id), "bound": person in after_members,
                    "store_ids": [str(shop) for shop in sorted(after) if person in after[shop]]},
            recorded_at=utc_now(),
        )


def check_legacy_binding(connection, tables, user_id):
    member = tables["merchant_user"]
    profiles = connection.scalars(select(member.c.profile).where(member.c.user_id == user_id)).all()
    if not profiles:
        return
    if len(profiles) != 1 or profiles[0] is None:
        raise BusinessError("merchant_legacy_binding_conflict")
