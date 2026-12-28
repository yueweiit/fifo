"""Provision an account once. Only user/role assignments confer store access."""

from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert

from fifo_app.contracts import DbId
from fifo_app.jingzhi_client import JingzhiError, content_fingerprint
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
    store = tables["store"]
    candidate = binding.new_store
    if connection.scalar(
        select(store.c.id).where(
            store.c.entity_id == entity,
            store.c.platform == candidate.platform,
            store.c.external_store_id == candidate.uid,
        )
    ):
        raise BusinessError("merchant_shop_exists")
    if len(binding.store_ids) >= 500:
        raise BusinessError("invalid_store_selection", 422)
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
    return binding.model_copy(
        update={
            "store_ids": [*binding.store_ids, store_id],
            "link_store_ids": [*binding.link_store_ids, store_id],
        }
    )


def options(connection, tables):
    merchant, shop, source, checkpoint = (
        tables[k]
        for k in (
            "merchant_account",
            "merchant_shop",
            "source_account",
            "sync_checkpoint",
        )
    )
    items = {
        row.account_id: {
            "id": str(row.account_id),
            "username": row.username,
            "auth_error": row.auth_error,
            "store_ids": [],
            "sync": {},
            "pending_count": 0,
        }
        for row in connection.execute(
            select(merchant.c.account_id, merchant.c.username, merchant.c.auth_error)
            .join(source, source.c.id == merchant.c.account_id)
            .where(source.c.active == 1)
            .order_by(merchant.c.username)
        )
    }
    if items:
        for row in connection.execute(
            select(shop).where(shop.c.account_id.in_(items.keys()))
        ):
            items[row.account_id]["store_ids"].append(str(row.store_id))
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
                "completed_until": row.completed_until.isoformat() + "Z"
                if row.completed_until
                else None,
            }
    return list(items.values())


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


def bind(connection, tables, actor, request_id, user_id, binding, entity):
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
                    shop.c.account_id == account_id, shop.c.store_id.in_(ids)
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
        username = binding.username.strip()
        if connection.scalar(
            select(merchant.c.account_id).where(merchant.c.username == username)
        ):
            raise BusinessError("merchant_already_bound")
        if not connection.scalar(select(merchant.c.account_id).limit(1)):
            enable_direct_posting(connection, tables, actor, request_id)
    else:
        username = connection.scalar(
            select(merchant.c.username)
            .join(source, source.c.id == merchant.c.account_id)
            .where(merchant.c.account_id == account_id, source.c.active == 1)
            .with_for_update()
        )
        if username is None:
            raise BusinessError("source_account_unavailable")
    if binding.password:
        try:
            box = cipher()
            secret = login_secret(binding.password.get_secret_value())
            with httpx.Client(timeout=15, trust_env=False) as http:
                token = login(http, username, secret)
        except JingzhiError as exc:
            raise BusinessError(str(exc), 422) from None
        enc = {
            "password_enc": box.encrypt(secret.encode()),
            "token_enc": box.encrypt(token.encode()),
        }
        if account_id is None:
            account_id = connection.execute(
                source.insert().values(
                    source_code="jingzhi",
                    account_key="shop-" + content_fingerprint(username),
                )
            ).lastrowid
            connection.execute(
                merchant.insert().values(
                    account_id=account_id,
                    username=username,
                    created_at=utc_now(),
                    **enc,
                )
            )
        else:
            connection.execute(
                merchant.update()
                .where(merchant.c.account_id == account_id)
                .values(
                    token_version=merchant.c.token_version + 1, auth_error=None, **enc
                )
            )
    for store_id in sorted(new_links):
        connection.execute(
            insert(shop)
            .values(account_id=account_id, store_id=store_id)
            .on_duplicate_key_update(store_id=shop.c.store_id)
        )
    connection.execute(
        insert(user)
        .values(account_id=account_id, user_id=user_id, profile=binding.profile)
        .on_duplicate_key_update(account_id=account_id, profile=binding.profile)
    )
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
