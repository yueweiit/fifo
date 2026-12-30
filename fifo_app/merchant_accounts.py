"""Provision an account once. Only user/role assignments confer store access."""

from typing import Annotated, Literal

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert

from fifo_app.contracts import DbId
from fifo_app.jingzhi_client import JingzhiError, content_fingerprint
from fifo_app.merchant_access import access_by_account, update_access
from fifo_app.merchant_client import cipher, login, login_secret
from fifo_app.operations import (
    BusinessError,
    audit,
    has_permission,
    permission_scopes,
    utc_now,
)
from fifo_app.warehouse_policy import (
    WAREHOUSE_KINDS,
    active_policy,
    insert_policy,
    next_policy_revision,
    require_policy_manager,
)


class NewShop(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    platform: str = Field(min_length=1, max_length=32)
    uid: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=192)


class AccountShop(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    store_id: DbId
    source_shop_uid: str | None = Field(default=None, min_length=1, max_length=128)


class StoreAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    store_id: DbId
    user_ids: list[DbId] = Field(max_length=500)

    @model_validator(mode="after")
    def distinct_users(self):
        if len(set(self.user_ids)) != len(self.user_ids):
            raise ValueError("merchant_member_selection_invalid")
        return self


class AccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
        ]
        | None
    ) = None
    password: SecretStr | None = Field(default=None, min_length=1, max_length=256)
    active: bool = True
    discover_shops: bool | None = None
    shops: list[AccountShop] = Field(default_factory=list, max_length=500)
    shop_link: AccountShop | None = None
    new_store: NewShop | None = None
    user_ids: list[DbId] | None = Field(default=None, max_length=500)
    store_assignments: list[StoreAssignment] = Field(default_factory=list, max_length=500)
    revision: DbId | None = None

    @model_validator(mode="after")
    def distinct_assignments(self):
        if self.user_ids is not None and len(self.user_ids) != len(set(self.user_ids)):
            raise ValueError("merchant_member_selection_invalid")
        if len(self.store_assignments) != len({row.store_id for row in self.store_assignments}):
            raise ValueError("invalid_store_selection")
        if self.shop_link and ("shops" in self.model_fields_set or self.new_store):
            raise ValueError("invalid_store_selection")
        return self


class MerchantBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Literal["staff", "admin"]
    account_id: DbId | None = None
    username: str | None = Field(default=None, min_length=1, max_length=128)
    password: SecretStr | None = Field(default=None, min_length=1, max_length=256)
    store_ids: list[DbId] = Field(default_factory=list, max_length=500)
    link_store_ids: list[DbId] = Field(default_factory=list, max_length=500)
    new_store: NewShop | None = None

    @model_validator(mode="after")
    def validate_binding(self):
        if self.account_id is None:
            if not self.username or not self.username.strip() or not self.password:
                raise ValueError("merchant_credentials_required")
        elif self.username is not None:
            raise ValueError("merchant_selection_invalid")
        if (not self.store_ids and not self.new_store) or len(
            set(self.store_ids)
        ) != len(self.store_ids):
            raise ValueError("invalid_store_selection")
        if not set(self.link_store_ids).issubset(self.store_ids):
            raise ValueError("invalid_store_selection")
        return self


def can_manage(connection, tables, actor):
    return all(
        has_permission(connection, tables, actor, code)
        for code in ("settings.manage_access", "audit.read")
    ) and bool(
        "sales.orders.read" in permission_scopes(connection, tables, actor).all_stores
    )


def attach_store(connection, tables, actor, request_id, entity, binding):
    if not binding.new_store:
        return binding
    if not can_manage(connection, tables, actor):
        raise BusinessError("access_manage_denied", 403)
    if len(binding.store_ids) >= 500:
        raise BusinessError("invalid_store_selection", 422)
    store_id = create_shop(
        connection, tables, actor, request_id, entity, binding.new_store
    )
    return binding.model_copy(
        update={
            "store_ids": [*binding.store_ids, store_id],
            "link_store_ids": [*binding.link_store_ids, store_id],
        }
    )


def create_shop(connection, tables, actor, request_id, entity, candidate):
    store = tables["store"]
    if connection.scalar(
        select(store.c.id).where(
            store.c.entity_id == entity,
            func.lower(store.c.platform) == candidate.platform.lower(),
            store.c.external_store_id == candidate.uid,
        )
    ):
        raise BusinessError("merchant_shop_exists")
    store_id = connection.execute(
        store.insert().values(
            entity_id=entity,
            platform=candidate.platform,
            external_store_id=candidate.uid,
            name=candidate.name,
            active=True,
        )
    ).lastrowid
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.merchant.shop",
        entity_type="store",
        entity_id=store_id,
        recorded_at=utc_now(),
        values={"name": candidate.name, "platform": candidate.platform},
    )
    return store_id


def options(connection, tables, *, include_inactive=False):
    merchant, shop, source, checkpoint = (
        tables[k]
        for k in (
            "merchant_account",
            "merchant_shop",
            "source_account",
            "sync_checkpoint",
        )
    )
    accounts = (
        select(
            merchant.c.account_id,
            merchant.c.username,
            merchant.c.auth_error,
            merchant.c.config_revision,
            merchant.c.discover_shops,
            source.c.active,
        )
        .join(source, source.c.id == merchant.c.account_id)
        .order_by(merchant.c.username)
    )
    if not include_inactive:
        accounts = accounts.where(source.c.active.is_(True))
    items = {
        row.account_id: {
            "id": str(row.account_id),
            "username": row.username,
            "auth_error": row.auth_error,
            "active": bool(row.active),
            "discover_shops": bool(row.discover_shops),
            "revision": str(row.config_revision),
            "store_ids": [],
            "shops": [],
            "sync": {},
            "pending_count": 0,
        }
        for row in connection.execute(accounts)
    }
    if items:
        members, grants = access_by_account(connection, tables, items.keys())
        for key, item in items.items():
            item["user_ids"] = list(map(str, members[key]))
            item["store_assignments"] = [
                {"store_id": str(store_id), "user_ids": list(map(str, users))}
                for store_id, users in grants[key].items()
            ]
        for row in connection.execute(
            select(shop)
            .where(shop.c.account_id.in_(items.keys()), shop.c.active.is_(True))
            .order_by(shop.c.store_id)
        ):
            items[row.account_id]["store_ids"].append(str(row.store_id))
            items[row.account_id]["shops"].append(
                {
                    "store_id": str(row.store_id),
                    "source_shop_uid": row.source_shop_uid,
                }
            )
        run = tables["sync_run"]
        issue = tables["sync_issue"]
        for account_id, pending in connection.execute(
            select(
                checkpoint.c.source_account_id,
                func.count(issue.c.object_key.distinct()),
            )
            .select_from(checkpoint)
            .join(run, run.c.checkpoint_id == checkpoint.c.id)
            .join(issue, issue.c.run_id == run.c.id)
            .where(
                checkpoint.c.source_account_id.in_(items.keys()),
                issue.c.state == "pending",
            )
            .group_by(checkpoint.c.source_account_id)
        ):
            items[account_id]["pending_count"] = pending
        for row in connection.execute(
            select(
                checkpoint.c.source_account_id,
                checkpoint.c.stream,
                run.c.status,
                run.c.error_code,
                run.c.ended_at,
                checkpoint.c.completed_until,
            )
            .join(
                run,
                (run.c.checkpoint_id == checkpoint.c.id)
                & (run.c.lease_version == checkpoint.c.lease_version),
            )
            .where(checkpoint.c.source_account_id.in_(items.keys()))
        ):
            items[row.source_account_id]["sync"][row.stream] = {
                "status": row.status,
                "error": row.error_code,
                "finished_at": row.ended_at.isoformat() + "Z" if row.ended_at else None,
                "completed_until": row.completed_until.isoformat() + "Z"
                if row.completed_until
                else None,
            }
    return list(items.values())


def credentials(username, password):
    try:
        box = cipher()
        secret = login_secret(password.get_secret_value())
        with httpx.Client(timeout=15, trust_env=False) as http:
            token = login(http, username, secret)
    except JingzhiError as exc:
        raise BusinessError(str(exc), 422) from None
    return {
        "password_enc": box.encrypt(secret.encode()),
        "token_enc": box.encrypt(token.encode()),
    }


def provision_account(
    connection, tables, actor, request_id, username, password, active=True, *, discover_shops=False
):
    merchant, source = tables["merchant_account"], tables["source_account"]
    if connection.scalar(
        select(merchant.c.account_id).where(merchant.c.username == username)
    ):
        raise BusinessError("merchant_already_bound")
    if not connection.scalar(select(merchant.c.account_id).limit(1)):
        enable_direct_posting(connection, tables, actor, request_id)
    encoded = credentials(username, password)
    account_id = connection.execute(
        source.insert().values(
            source_code="jingzhi",
            account_key="shop-" + content_fingerprint(username),
            active=active,
        )
    ).lastrowid
    connection.execute(
        merchant.insert().values(
            account_id=account_id,
            username=username,
            created_at=utc_now(),
            discover_shops=discover_shops,
            **encoded,
        )
    )
    return account_id


def validate_shop_destinations(connection, tables, account_id, destinations):
    if not destinations:
        return
    history = tables["merchant_shop_identity"]
    for row in connection.execute(
        select(history).where(
            history.c.account_id == account_id,
            history.c.source_shop_uid.in_({uid for _, uid in destinations}),
        )
    ):
        requested = destinations.get((row.platform.lower(), row.source_shop_uid))
        if requested is not None and requested != row.store_id:
            raise BusinessError("merchant_shop_reassignment_conflict")


def save_account(connection, tables, actor, request_id, entity, body, account_id=None):
    if not can_manage(connection, tables, actor):
        raise BusinessError("access_manage_denied", 403)
    merchant, source, link, store = (
        tables[name]
        for name in ("merchant_account", "source_account", "merchant_shop", "store")
    )
    creating = account_id is None
    replace_shops = "shops" in body.model_fields_set
    assignments = {row.store_id: row.source_shop_uid for row in body.shops}
    if len(assignments) != len(body.shops):
        raise BusinessError("invalid_store_selection", 422)
    if body.new_store:
        if len(assignments) >= 500:
            raise BusinessError("invalid_store_selection", 422)
        assignments[
            create_shop(connection, tables, actor, request_id, entity, body.new_store)
        ] = None
    if body.shop_link:
        assignments[body.shop_link.store_id] = body.shop_link.source_shop_uid
    locked_shops = set(assignments)
    if not creating and replace_shops:
        locked_shops.update(
            connection.scalars(
                select(link.c.store_id).where(
                    link.c.account_id == account_id,
                    link.c.active.is_(True),
                )
            )
        )
    shops = [
        row
        for row in connection.execute(
            select(store.c.id, store.c.external_store_id, store.c.platform)
            .where(store.c.id.in_(locked_shops), store.c.entity_id == entity)
            .order_by(store.c.id)
            .with_for_update()
        )
        if row.id in assignments
    ]
    destinations = {
        (row.platform.lower(), assignments[row.id] or row.external_store_id): row.id
        for row in shops
    }
    if len(destinations) != len(assignments):
        raise BusinessError("invalid_store_selection", 422)
    if creating:
        if not body.username or not body.password or body.revision is not None:
            raise BusinessError("merchant_credentials_required", 422)
        discover_shops = body.discover_shops
        if discover_shops is None:
            discover_shops = not (replace_shops or assignments)
        account_id = provision_account(
            connection,
            tables,
            actor,
            request_id,
            body.username,
            body.password,
            body.active,
            discover_shops=discover_shops,
        )
        active = body.active
    else:
        current = connection.execute(
            select(merchant, source.c.active)
            .join(source, source.c.id == merchant.c.account_id)
            .where(merchant.c.account_id == account_id)
            .with_for_update()
        ).one_or_none()
        if not current:
            raise BusinessError("source_account_unavailable", 404)
        if body.revision != current.config_revision:
            raise BusinessError("access_revision_conflict")
        if body.username is not None and body.username != current.username:
            raise BusinessError("merchant_selection_invalid", 422)
        validate_shop_destinations(connection, tables, account_id, destinations)
        values = {"config_revision": merchant.c.config_revision + 1}
        discover_shops = bool(current.discover_shops) if body.discover_shops is None else body.discover_shops
        if body.discover_shops is not None:
            values["discover_shops"] = discover_shops
        if body.password:
            values.update(
                credentials(current.username, body.password),
                token_version=merchant.c.token_version + 1,
                auth_error=None,
            )
        connection.execute(
            merchant.update()
            .where(merchant.c.account_id == account_id)
            .values(**values)
        )
        active = body.active if "active" in body.model_fields_set else current.active
        if active != current.active:
            connection.execute(
                source.update().where(source.c.id == account_id).values(active=active)
            )
    if replace_shops:
        connection.execute(
            link.update()
            .where(link.c.account_id == account_id, link.c.store_id.not_in(assignments))
            .values(active=False)
        )
    for store_id, uid in sorted(assignments.items()):
        statement = insert(link).values(
            account_id=account_id, store_id=store_id, source_shop_uid=uid, active=True
        )
        connection.execute(
            statement.on_duplicate_key_update(
                [
                    (
                        "merchant_uid",
                        func.if_(
                            link.c.source_shop_uid.op("<=>")(uid),
                            link.c.merchant_uid,
                            None,
                        ),
                    ),
                    ("source_shop_uid", uid),
                    ("active", True),
                ]
            )
        )
    if body.user_ids is not None or body.store_assignments:
        update_access(
            connection, tables, actor, request_id, entity, account_id, body.user_ids, body.store_assignments,
        )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.merchant.account",
        entity_type="merchant_account",
        entity_id=account_id,
        values={
            "active": bool(active),
            "discover_shops": discover_shops,
            "store_ids": sorted(assignments),
            "credentials_changed": bool(body.password),
        },
        recorded_at=utc_now(),
    )
    return next(
        row
        for row in options(connection, tables, include_inactive=True)
        if row["id"] == str(account_id)
    )


def enable_direct_posting(connection, tables, actor, request_id):
    require_policy_manager(connection, tables, actor)
    now = utc_now()
    for kind in (*WAREHOUSE_KINDS, "return"):
        current = active_policy(connection, tables, kind, now)
        if current and current["approval_mode"] == "direct":
            continue
        policy = insert_policy(
            connection,
            tables,
            kind,
            "direct",
            actor,
            now,
            "merchant_setup",
            next_policy_revision(connection, tables, kind),
        )
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor,
            action="settings.warehouse_policy.update",
            entity_type="warehouse_policy",
            entity_id=policy["id"],
            recorded_at=now,
            values={
                "kind": kind,
                "approval_mode": "direct",
                "reason": "merchant_setup",
            },
        )


def bind(connection, tables, actor, request_id, user_id, binding, entity, *, admin_role_id):
    if not can_manage(connection, tables, actor):
        raise BusinessError("access_manage_denied", 403)
    merchant, source, shop, user, store = (
        tables[k]
        for k in (
            "merchant_account",
            "source_account",
            "merchant_shop",
            "merchant_user",
            "store",
        )
    )
    ids = set(binding.store_ids)
    if ids != set(
        connection.scalars(
            select(store.c.id)
            .where(
                store.c.entity_id == entity, store.c.id.in_(ids), store.c.active == 1
            )
            .order_by(store.c.id)
            .with_for_update()
        )
    ):
        raise BusinessError("invalid_store_selection", 422)
    account_id = binding.account_id
    associated = (
        set(
            connection.scalars(
                select(shop.c.store_id).where(
                    shop.c.account_id == account_id,
                    shop.c.store_id.in_(ids),
                    shop.c.active.is_(True),
                )
            )
        )
        if account_id is not None
        else set()
    )
    new_links = ids - associated
    # A personnel grant alone must not silently extend the source account's shops.
    if new_links - set(binding.link_store_ids):
        raise BusinessError("merchant_shop_confirmation_required", 422)
    if account_id is None:
        account_id = provision_account(
            connection,
            tables,
            actor,
            request_id,
            binding.username.strip(),
            binding.password,
        )
    else:
        username = connection.scalar(
            select(merchant.c.username)
            .join(source, source.c.id == merchant.c.account_id)
            .where(merchant.c.account_id == account_id, source.c.active == 1)
            .with_for_update()
        )
        if username is None:
            raise BusinessError("source_account_unavailable")
        destinations = {
            (row.platform.lower(), row.source_uid): row.id
            for row in connection.execute(
                select(
                    store.c.id,
                    store.c.platform,
                    func.coalesce(
                        shop.c.source_shop_uid, store.c.external_store_id
                    ).label("source_uid"),
                )
                .select_from(
                    store.outerjoin(
                        shop,
                        (shop.c.store_id == store.c.id)
                        & (shop.c.account_id == account_id),
                    )
                )
                .where(store.c.id.in_(new_links))
            )
        }
        validate_shop_destinations(connection, tables, account_id, destinations)
        if binding.password or new_links:
            values = {"config_revision": merchant.c.config_revision + 1}
            if binding.password:
                values.update(
                    credentials(username, binding.password),
                    token_version=merchant.c.token_version + 1,
                    auth_error=None,
                )
            connection.execute(
                merchant.update()
                .where(merchant.c.account_id == account_id)
                .values(**values)
            )
    for store_id in sorted(new_links):
        connection.execute(
            insert(shop)
            .values(account_id=account_id, store_id=store_id, active=True)
            .on_duplicate_key_update(active=True)
        )
    connection.execute(
        user.delete().where(user.c.user_id == user_id, user.c.account_id != account_id)
    )
    member = insert(user).values(
        account_id=account_id, user_id=user_id, profile=binding.profile, admin_role_id=admin_role_id,
    )
    connection.execute(member.on_duplicate_key_update(
        profile=member.inserted.profile, admin_role_id=member.inserted.admin_role_id,
    ))
    grant = tables["merchant_store_grant"]
    connection.execute(grant.delete().where(grant.c.account_id == account_id, grant.c.user_id == user_id))
    if binding.profile == "staff":
        connection.execute(grant.insert(), [
            {"account_id": account_id, "user_id": user_id, "store_id": store_id}
            for store_id in sorted(ids)
        ])
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.merchant.bind",
        entity_type="merchant_account",
        entity_id=account_id,
        recorded_at=utc_now(),
        values={
            "user_id": str(user_id),
            "profile": binding.profile,
            "stores": sorted(ids),
            "linked_stores": sorted(new_links),
            "credentials_changed": bool(binding.password),
        },
    )
