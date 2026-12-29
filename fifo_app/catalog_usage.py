"""Resolve physical products on first use and keep verified order identities."""

from collections import Counter
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, select

from fifo_app.access import CATALOG_LINK_MANAGE, CATALOG_READ
from fifo_app.catalog_auto_link import catalog_matches, specification_result
from fifo_app.catalog_management import (
    active_product,
    is_single_sale,
    latest_catalog_link_id,
    latest_sku_rule,
    record_catalog_link,
    require_sales_sku_store,
    sku_parts,
    usable_catalog_item,
)
from fifo_app.contracts import DbId, Sku
from fifo_app.operations import BusinessError, audit, has_permission, utc_now

CatalogCreationBasis = Literal["confirmed_new", "order_code_and_specification"]
UNINFORMATIVE_ORDER_SPEC = {"0", "none", "无", "默认", "默认规格", "未指定"}


class CatalogOrderSkuInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_id: DbId
    sales_sku: Sku
    confirm_new: bool = False


def enabled_merchant_catalog(tables):
    item, source, merchant = (
        tables[name] for name in ("catalog_item", "source_account", "merchant_account")
    )
    return and_(
        item.c.original_sku.is_not(None),
        item.c.status == "active",
        item.c.match_conflict.is_(False),
        item.c.source_account_id.in_(
            select(merchant.c.account_id)
            .join(source, source.c.id == merchant.c.account_id)
            .where(source.c.active.is_(True), source.c.source_code == "jingzhi")
        ),
    )


def catalog_item_link(connection, tables, item_id, *, merchant_only=False):
    item, account, link = (
        tables[name] for name in ("catalog_item", "source_account", "catalog_link")
    )
    row = connection.execute(
        select(
            item.c.id,
            item.c.source_account_id,
            usable_catalog_item(item).label("usable"),
            link.c.id.label("link_id"),
            link.c.product_id,
        )
        .select_from(
            item.join(account, account.c.id == item.c.source_account_id).outerjoin(
                link,
                (link.c.item_id == item.c.id)
                & (link.c.id == latest_catalog_link_id(item, link)),
            )
        )
        .where(
            item.c.id == item_id,
            account.c.source_code == "jingzhi",
            account.c.active.is_(True),
            enabled_merchant_catalog(tables) if merchant_only else True,
        )
    ).one_or_none()
    if row is None:
        raise BusinessError("catalog_item_not_found", 404)
    return row


def active_catalog_item(connection, tables, item_id, *, merchant_only=False):
    row = catalog_item_link(connection, tables, item_id, merchant_only=merchant_only)
    if not row.usable:
        raise BusinessError("catalog_item_not_found", 404)
    return row


def has_linked_source_alias(connection, tables, item):
    candidate, link = tables["catalog_item"], tables["catalog_link"]
    identity = item.source_identity or {}
    same_identity = [
        candidate.c.source_identity[field].as_string() == identity[field]
        for field in ("id", "productUid")
        if identity.get(field)
    ]
    if not same_identity:
        return False
    linked = (
        select(link.c.id).where(link.c.item_id == candidate.c.id).correlate(candidate)
    )
    return connection.scalar(
        select(
            select(candidate.c.id)
            .where(
                candidate.c.source_account_id == item.source_account_id,
                candidate.c.id != item.id,
                or_(*same_identity),
                linked.exists(),
            )
            .exists()
        )
    )


def can_create_product(connection, tables, match):
    return (
        match.reason
        in {
            "no_exact_name",
            "ambiguous_name",
            "specification_missing",
            "specification_mismatch",
        }
        and match.origin.product_id is None
        and not has_linked_source_alias(connection, tables, match.item)
    )


def ensure_catalog_products(
    connection, tables, account_id, items, actor, request_id, *, trigger
):
    """Call under the business settings lock, before writing inventory facts."""
    product = tables["product"]
    matches = catalog_matches(
        connection, tables, account_id=account_id, item_ids=items.keys()
    )
    resolved = {}
    for match in matches:
        item = match.item
        if match.status == "linked":
            resolved[item.id] = match.product.id
            continue
        target = match.product
        created = False
        basis = items[item.id]
        if match.status != "auto":
            if basis is None or not can_create_product(connection, tables, match):
                continue
            if basis == "order_code_and_specification" and (
                match.reason != "no_exact_name"
                or connection.scalar(
                    select(
                        select(product.c.id)
                        .where(
                            or_(
                                product.c.name == item.name,
                                product.c.local_sku == item.code,
                            )
                        )
                        .exists()
                    )
                )
            ):
                continue
            product_id = connection.execute(
                product.insert().values(name=item.name, status="active")
            ).inserted_primary_key[0]
            target = active_product(connection, product, product_id)
            created = True
        record_catalog_link(
            connection,
            tables,
            actor,
            request_id,
            item.id,
            target,
            created_product=created,
            evidence={
                "trigger": trigger,
                "basis": basis if created else match.reason,
                "source_key": item.source_key,
                "evidence": match.evidence,
            },
            actor_type="task" if trigger == "jingzhi_order" else "user",
        )
        resolved[item.id] = target.id
    return resolved


def configure_catalog_order_sku(
    connection, tables, command, actor, request_id, item_id
):
    if not has_permission(connection, tables, actor, CATALOG_READ) or (
        command.confirm_new
        and not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE)
    ):
        raise BusinessError("workspace_permission_denied", 403)
    store_id, sales_sku = command.store_id, command.sales_sku
    require_sales_sku_store(connection, tables, actor, store_id, write=True)
    item = active_catalog_item(connection, tables, item_id)
    product_id = item.product_id
    confirmed_new = False
    if product_id is not None:
        active_product(connection, tables["product"], product_id)
    else:
        if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
            raise BusinessError("workspace_permission_denied", 403)
        (match,) = catalog_matches(
            connection, tables, account_id=item.source_account_id, item_ids={item_id}
        )
        if match.status == "auto":
            product_id = match.product.id
        elif command.confirm_new and can_create_product(connection, tables, match):
            confirmed_new = True
        else:
            raise BusinessError("catalog_product_needs_review")

    latest_rule = latest_sku_rule(connection, tables["sku_rule"], store_id, sales_sku)
    if latest_rule is not None:
        parts = sku_parts(connection, tables["sku_component"], latest_rule.id)
        if (
            latest_rule.status != "active"
            or not is_single_sale(parts)
            or next(iter(parts))[0] != product_id
        ):
            raise BusinessError("catalog_order_sku_product_conflict")

    binding = tables["catalog_order_sku"]
    key = {
        "source_account_id": item.source_account_id,
        "store_id": store_id,
        "sales_sku": sales_sku,
    }
    existing = connection.execute(select(binding).filter_by(**key)).one_or_none()
    result = {
        "item_id": str(item_id),
        "store_id": str(store_id),
        "sales_sku": sales_sku,
    }
    if existing is not None:
        if existing.item_id == item_id:
            return {**result, "changed": False}
        # A retired alias can still prove the product of a previous binding.
        previous = catalog_item_link(connection, tables, existing.item_id)
        if product_id is None or previous.product_id != product_id:
            raise BusinessError("catalog_order_sku_product_conflict")
        connection.execute(
            binding.update()
            .filter_by(**key)
            .values(item_id=item_id, confirmed_new=False)
        )
    else:
        connection.execute(
            binding.insert().values(**key, item_id=item_id, confirmed_new=confirmed_new)
        )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.catalog.order_sku",
        entity_type="catalog_item",
        entity_id=item_id,
        before_values={"item_id": str(existing.item_id)} if existing else None,
        values={**result, "confirmed_new": confirmed_new},
        recorded_at=utc_now(),
    )
    return {**result, "changed": True}


def unlinked_catalog_order_skus(tables):
    binding, item, link = (
        tables[name] for name in ("catalog_order_sku", "catalog_item", "catalog_link")
    )
    return (
        select(binding.c.sales_sku, binding.c.item_id, binding.c.confirmed_new)
        .join(
            item,
            (item.c.id == binding.c.item_id)
            & (item.c.source_account_id == binding.c.source_account_id),
        )
        .where(
            usable_catalog_item(item),
            item.c.code_ambiguous.is_(False),
            item.c.match_conflict.is_(False),
            ~select(link.c.id)
            .where(link.c.item_id == item.c.id)
            .correlate(item)
            .exists(),
        )
    )


def order_catalog_items(
    connection, tables, account_id, store_id, lines, specifications
):
    sales_skus = {
        line.sales_sku
        for line in lines
        if line.line_type == "physical" and line.sales_sku
    }
    if not sales_skus:
        return {}
    binding = tables["catalog_order_sku"]
    store_binding = (
        binding.c.source_account_id == account_id,
        binding.c.store_id == store_id,
    )
    registered = connection.execute(
        unlinked_catalog_order_skus(tables).where(
            *store_binding,
            binding.c.sales_sku.in_(sales_skus),
        )
    )
    candidates = {
        row.sales_sku: (row.item_id, "confirmed_new" if row.confirmed_new else None)
        for row in registered
    }
    unverified = sales_skus.intersection(specifications).difference(candidates)
    if not unverified:
        return candidates

    item, link = tables["catalog_item"], tables["catalog_link"]
    has_link = (
        select(link.c.id).where(link.c.item_id == item.c.id).correlate(item).exists()
    )
    rows = connection.execute(
        select(
            item.c.id,
            item.c.code,
            item.c.source_identity,
            item.c.match_specification,
            item.c.code_ambiguous,
            item.c.match_conflict,
            has_link.label("has_link"),
        ).where(
            item.c.source_account_id == account_id,
            usable_catalog_item(item),
            item.c.code.in_(unverified),
            item.c.code.not_in(select(binding.c.sales_sku).where(*store_binding)),
        )
    ).all()
    counts = Counter(row.code for row in rows)
    for row in rows:
        identity = row.source_identity or {}
        specs = specifications[row.code]
        if (
            counts[row.code] == 1
            and not (row.has_link or row.match_conflict or row.code_ambiguous)
            and identity.get("productCode") == row.code
            and (identity.get("id") or identity.get("productUid"))
            and specification_result(specs, row.match_specification or {}) is None
            and not any(
                value.casefold() in UNINFORMATIVE_ORDER_SPEC for value in specs.values()
            )
        ):
            candidates[row.code] = (row.id, "order_code_and_specification")
    return candidates
