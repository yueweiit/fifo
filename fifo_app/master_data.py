"""Maintain shared product codes and local store display names."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from fifo_app.access import PRODUCT_SKU_MANAGE, STORE_ALIAS_MANAGE
from fifo_app.contracts import Sku
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)

SKU_CHANGE = "settings.catalog.local_sku"
STORE_ALIAS_CHANGE = "settings.store.display_alias"
StoreAlias = Annotated[str, StringConstraints(strip_whitespace=True, max_length=192)]
OriginalSku = Annotated[str, StringConstraints(max_length=128)]


class ProductSkuEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_sku: Sku
    expected_sku: OriginalSku | None


class StoreAliasEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_alias: StoreAlias | None
    expected_alias: StoreAlias | None


def update_product_sku(connection, tables, command, actor, request_id, product_id):
    if not has_permission(connection, tables, actor, PRODUCT_SKU_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    # First-catalog imports take this same lock before looking up product codes.
    business_calendar(connection, tables, for_update=True)
    product = tables["product"]
    row = connection.execute(
        select(product.c.local_sku).where(product.c.id == product_id).with_for_update()
    ).one_or_none()
    if row is None:
        raise BusinessError("product_not_found", 404)
    previous = row.local_sku
    value = command.local_sku
    if previous == value:
        return {"product_id": str(product_id), "local_sku": value}
    if previous != command.expected_sku:
        raise BusinessError("product_sku_changed")
    try:
        connection.execute(
            product.update().where(product.c.id == product_id).values(local_sku=value)
        )
    except IntegrityError as error:
        if error.orig.args and error.orig.args[0] == 1062:
            raise BusinessError("product_sku_exists") from None
        raise
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=SKU_CHANGE,
        entity_type="product",
        entity_id=product_id,
        recorded_at=utc_now(),
        before_values={"local_sku": previous},
        values={"local_sku": value},
    )
    return {"product_id": str(product_id), "local_sku": value}


def reject_retired_catalog_skus(connection, tables, codes):
    if not codes:
        return
    log, product = tables["audit_log"], tables["product"]
    previous = log.c.before_values["local_sku"].as_string()
    renamed = set(
        connection.scalars(
            select(previous).where(log.c.action == SKU_CHANGE, previous.in_(codes))
        )
    )
    if not renamed:
        return
    current = set(
        connection.scalars(
            select(product.c.local_sku).where(product.c.local_sku.in_(renamed))
        )
    )
    # The import still validates current product attributes and existing rule components.
    if renamed - current:
        raise BusinessError("catalog_local_sku_changed")


def update_store_alias(connection, tables, command, actor, request_id, store_id):
    if not has_permission(connection, tables, actor, STORE_ALIAS_MANAGE, store_id):
        raise BusinessError("workspace_permission_denied", 403)
    entity, _, _ = business_calendar(connection, tables)
    store = tables["store"]
    target = (store.c.entity_id == entity, store.c.id == store_id)
    row = connection.execute(
        select(store.c.display_alias).where(*target).with_for_update()
    ).one_or_none()
    if row is None:
        raise BusinessError("store_not_found", 404)
    previous = row.display_alias
    value = command.display_alias or None
    if previous == value:
        return {"store_id": str(store_id), "display_alias": value}
    if previous != (command.expected_alias or None):
        raise BusinessError("store_alias_changed")
    connection.execute(store.update().where(*target).values(display_alias=value))
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=STORE_ALIAS_CHANGE,
        entity_type="store",
        entity_id=store_id,
        recorded_at=utc_now(),
        before_values={"display_alias": previous},
        values={"display_alias": value},
    )
    return {"store_id": str(store_id), "display_alias": value}
