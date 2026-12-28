"""Link Jingzhi catalog items and maintain initial store sales SKU rules."""

from datetime import UTC
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from fifo_app.access import CATALOG_LINK_MANAGE, CATALOG_READ, SALES_SKU_MANAGE
from fifo_app.contracts import DbId, Quantity, Sku
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)


class NewCatalogProduct(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    local_sku: Sku


class CatalogLinkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: DbId | None = None
    new_product: NewCatalogProduct | None = None

    @model_validator(mode="after")
    def check_product_choice(self) -> Self:
        if (self.product_id is None) == (self.new_product is None):
            raise ValueError("Select an existing product or create one")
        return self


class SalesSkuInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_id: DbId
    sales_sku: Sku
    units_per_pack: Quantity
    expected_rule_id: DbId | None = None


def latest_catalog_link_id(item, link):
    return (
        select(link.c.id)
        .where(link.c.item_id == item.c.id)
        .order_by(link.c.revision.desc())
        .limit(1)
        .correlate(item)
        .scalar_subquery()
    )


def usable_catalog_item(item):
    """Only active merchant aliases can supply new links or inventory actions."""
    return item.c.original_sku.is_(None) | (item.c.status == "active")


def active_product(connection, product, product_id):
    row = connection.execute(
        select(
            product.c.id,
            product.c.name,
            product.c.local_sku,
            product.c.status,
            product.c.catalog_spec_evidence,
        ).where(product.c.id == product_id)
    ).one_or_none()
    if row is None:
        raise BusinessError("product_not_found", 404)
    if row.status != "active":
        raise BusinessError("catalog_product_inactive")
    return row


def link_catalog_product(connection, tables, command, actor, request_id, item_id):
    if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    business_calendar(connection, tables, for_update=True)
    item, link, product = (
        tables[name] for name in ("catalog_item", "catalog_link", "product")
    )
    available = select(item.c.id).where(item.c.id == item_id, usable_catalog_item(item))
    if connection.scalar(available) is None:
        raise BusinessError("catalog_item_not_found", 404)
    latest = connection.execute(
        select(link.c.product_id, link.c.revision)
        .where(link.c.item_id == item_id)
        .order_by(link.c.revision.desc())
        .limit(1)
    ).one_or_none()
    if latest is not None and latest.product_id is not None:
        linked = active_product(connection, product, latest.product_id)
        if command.product_id is None:
            matches = (linked.name, linked.local_sku) == (
                command.new_product.name,
                command.new_product.local_sku,
            )
        else:
            matches = linked.id == command.product_id
        if not matches:
            raise BusinessError("catalog_item_already_linked")
        return catalog_link_result(linked, changed=False)

    product_id = command.product_id
    if product_id is None:
        try:
            product_id = connection.execute(
                product.insert().values(
                    **command.new_product.model_dump(), status="active"
                )
            ).inserted_primary_key[0]
        except IntegrityError as error:
            if error.orig.args and error.orig.args[0] == 1062:
                raise BusinessError("product_sku_exists") from None
            raise
    linked = active_product(connection, product, product_id)
    revision = 1 if latest is None else latest.revision + 1
    record_catalog_link(
        connection,
        tables,
        actor,
        request_id,
        item_id,
        linked,
        revision=revision,
        created_product=command.new_product is not None,
    )
    return catalog_link_result(linked, changed=True)


def record_catalog_link(
    connection,
    tables,
    actor,
    request_id,
    item_id,
    product,
    *,
    revision=1,
    created_product=False,
    evidence=None,
    review=None,
    before_values=None,
    actor_type="user",
):
    link = tables["catalog_link"]
    now = utc_now()
    connection.execute(
        link.insert().values(
            item_id=item_id,
            revision=revision,
            product_id=product.id,
            action="link",
            operator_id=actor,
            recorded_at=now,
            **({"review_context": review} if review is not None else {}),
        )
    )
    action = "settings.catalog.link"
    if review is not None:
        action = "settings.catalog.link.review"
    elif evidence is not None:
        action = "settings.catalog.link.auto"
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action=action,
        entity_type="catalog_item",
        entity_id=item_id,
        before_values=before_values,
        values={
            "product_id": str(product.id),
            "local_sku": product.local_sku,
            "created_product": created_product,
            "revision": revision,
            **({"evidence": evidence} if evidence is not None else {}),
            **({"name": product.name, "review": review} if review is not None else {}),
        },
        recorded_at=now,
        actor_type=actor_type,
    )


def catalog_link_result(product, *, changed):
    return {
        "product_id": str(product.id),
        "product_name": product.name,
        "local_sku": product.local_sku,
        "changed": changed,
    }


def latest_sku_rule(connection, rule, store_id, sales_sku):
    return connection.execute(
        select(rule.c.id, rule.c.revision, rule.c.status, rule.c.effective_at)
        .where(rule.c.store_id == store_id, rule.c.sales_sku == sales_sku)
        .order_by(rule.c.revision.desc())
        .limit(1)
    ).one_or_none()


def sku_parts(connection, component, rule_id):
    return set(
        connection.execute(
            select(
                component.c.product_id,
                component.c.component_role,
                component.c.units_per_pack,
            ).where(component.c.rule_id == rule_id)
        ).tuples()
    )


def insert_sku_revision(
    connection, tables, store_id, sales_sku, revision, effective_at, parts
):
    rule, component = tables["sku_rule"], tables["sku_component"]
    rule_id = connection.execute(
        rule.insert().values(
            store_id=store_id,
            sales_sku=sales_sku,
            revision=revision,
            status="active",
            effective_at=effective_at,
        )
    ).inserted_primary_key[0]
    connection.execute(
        component.insert(),
        [
            {
                "rule_id": rule_id,
                "product_id": product_id,
                "component_role": role,
                "units_per_pack": units,
            }
            for product_id, role, units in sorted(parts)
        ],
    )
    return rule_id


def ensure_initial_sku_rule(connection, tables, store_id, sales_sku, start, parts):
    existing = latest_sku_rule(connection, tables["sku_rule"], store_id, sales_sku)
    if existing is None:
        return (
            insert_sku_revision(
                connection, tables, store_id, sales_sku, 1, start, parts
            ),
            True,
        )
    if (existing.revision, existing.status, existing.effective_at) != (
        1,
        "active",
        start,
    ):
        raise BusinessError("catalog_sku_rule_conflict")
    if sku_parts(connection, tables["sku_component"], existing.id) != parts:
        raise BusinessError("catalog_sku_component_conflict")
    return existing.id, False


def require_sales_sku_store(connection, tables, actor, store_id, *, write=False):
    if not has_permission(connection, tables, actor, SALES_SKU_MANAGE, store_id):
        raise BusinessError("workspace_permission_denied", 403)
    entity, start, _ = business_calendar(connection, tables, for_update=write)
    store = tables["store"]
    query = select(store.c.id).where(
        store.c.id == store_id, store.c.entity_id == entity, store.c.active.is_(True)
    )
    # Order posting holds a shared lock on this store until its SKU references are written.
    if connection.scalar(query.with_for_update() if write else query) is None:
        raise BusinessError("store_not_found", 404)
    return start


def sku_rule_used(connection, tables, rule_id):
    line = tables["sales_order_line"]
    return connection.scalar(
        select(select(line.c.id).where(line.c.sku_rule_id == rule_id).exists())
    )


def is_single_sale(parts):
    return len(parts) == 1 and next(iter(parts))[1] == "sale"


def read_sales_sku(connection, tables, actor, store_id, sales_sku):
    require_sales_sku_store(connection, tables, actor, store_id)
    rule = latest_sku_rule(connection, tables["sku_rule"], store_id, sales_sku)
    if rule is None:
        return {"rule": None}
    component, product = tables["sku_component"], tables["product"]
    columns = [
        component.c.product_id,
        component.c.component_role,
        component.c.units_per_pack,
    ]
    labels = has_permission(connection, tables, actor, CATALOG_READ)
    if labels:
        columns.extend((product.c.name, product.c.local_sku))
    rows = connection.execute(
        select(*columns)
        .join(product, product.c.id == component.c.product_id)
        .where(component.c.rule_id == rule.id)
        .order_by(component.c.product_id, component.c.component_role)
    ).all()
    return {
        "rule": {
            "rule_id": str(rule.id),
            "revision": rule.revision,
            "effective_at": rule.effective_at.replace(tzinfo=UTC),
            "used": sku_rule_used(connection, tables, rule.id),
            "editable": rule.status == "active"
            and is_single_sale(
                {
                    (row.product_id, row.component_role, row.units_per_pack)
                    for row in rows
                }
            ),
            "components": [
                {**row._mapping, "product_id": str(row.product_id)} for row in rows
            ],
        }
    }


def configure_sales_sku(connection, tables, command, actor, request_id, product_id):
    store_id, sales_sku = command.store_id, command.sales_sku
    start = require_sales_sku_store(connection, tables, actor, store_id, write=True)
    active_product(connection, tables["product"], product_id)
    parts = {(product_id, "sale", command.units_per_pack)}
    existing = latest_sku_rule(connection, tables["sku_rule"], store_id, sales_sku)
    recorded = (
        sku_parts(connection, tables["sku_component"], existing.id)
        if existing
        else set()
    )
    now = utc_now()
    same = existing is not None and existing.status == "active" and recorded == parts
    before = None
    if same:
        rule_id, revision, effective_at = (
            existing.id,
            existing.revision,
            existing.effective_at,
        )
    else:
        if command.expected_rule_id is not None and (
            existing is None or existing.id != command.expected_rule_id
        ):
            raise BusinessError("catalog_sku_rule_changed")
        if existing is None:
            binding, item, link = (
                tables[name]
                for name in ("catalog_order_sku", "catalog_item", "catalog_link")
            )
            verified_products = connection.scalars(
                select(link.c.product_id)
                .select_from(
                    binding.join(item, item.c.id == binding.c.item_id).outerjoin(
                        link,
                        (link.c.item_id == item.c.id)
                        & (link.c.id == latest_catalog_link_id(item, link)),
                    )
                )
                .where(binding.c.store_id == store_id, binding.c.sales_sku == sales_sku)
            )
            if any(verified != product_id for verified in verified_products):
                raise BusinessError("catalog_order_sku_product_conflict")
        revision, effective_at = 1, start
        if existing is not None:
            if existing.status != "active" or not is_single_sale(recorded):
                raise BusinessError("catalog_sku_rule_conflict")
            if command.expected_rule_id is None:
                raise BusinessError("catalog_sku_component_conflict")
            revision = existing.revision + 1
            used = sku_rule_used(connection, tables, existing.id)
            effective_at = (
                max(existing.effective_at, now) if used else existing.effective_at
            )
            prior_product, _, prior_units = next(iter(recorded))
            before = {
                "rule_id": str(existing.id),
                "revision": existing.revision,
                "effective_at": existing.effective_at.isoformat(),
                "product_id": str(prior_product),
                "units_per_pack": prior_units,
            }
        rule_id = insert_sku_revision(
            connection, tables, store_id, sales_sku, revision, effective_at, parts
        )
    values = {
        "rule_id": str(rule_id),
        "store_id": str(store_id),
        "product_id": str(product_id),
        "sales_sku": sales_sku,
        "units_per_pack": command.units_per_pack,
        "revision": revision,
    }
    if not same:
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor,
            action="settings.catalog.sales_sku"
            if before is None
            else "settings.catalog.sales_sku.revise",
            entity_type="sku_rule",
            entity_id=rule_id,
            before_values=before,
            values={**values, "effective_at": effective_at.isoformat()},
            recorded_at=now,
        )
    return {
        **values,
        "effective_at": effective_at.replace(tzinfo=UTC),
        "changed": not same,
    }
