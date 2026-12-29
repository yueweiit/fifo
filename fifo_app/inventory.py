from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection

from fifo_app.access import CATALOG_LINK_MANAGE, CATALOG_READ
from fifo_app.batch_allocation import receipt_ownership
from fifo_app.catalog_management import CatalogLinkInput, link_catalog_product
from fifo_app.catalog_usage import active_catalog_item, ensure_catalog_products
from fifo_app.contracts import (
    MAX_UNIT_COST,
    CatalogReceiptInput,
    InventoryBalance,
    ReceiptInput,
    ReceiptResult,
)
from fifo_app.database import Tables
from fifo_app.fifo import effective_unit_cost, purchase_total, rebuild_product_fifo
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.purchase_costs import initial_purchase_costs
from fifo_app.report_periods import queue_store_months, sales_cost_months


def post_catalog_receipt(
    connection: Connection,
    tables: Tables,
    command: CatalogReceiptInput,
    actor_id: int,
    request_id: str,
) -> ReceiptResult:
    if not has_permission(connection, tables, actor_id, CATALOG_READ):
        raise BusinessError("workspace_permission_denied", 403)
    business_calendar(connection, tables, for_update=True)
    item = active_catalog_item(
        connection, tables, command.catalog_item_id, merchant_only=True
    )
    if (
        command.expected_link_id is not None
        and item.link_id != command.expected_link_id
    ):
        raise BusinessError("catalog_receipt_link_changed")
    product_id = item.product_id
    if product_id is not None:
        if command.existing_product_id not in (None, product_id):
            raise BusinessError("catalog_receipt_link_changed")
    elif command.existing_product_id is not None:
        linked = link_catalog_product(
            connection,
            tables,
            CatalogLinkInput(product_id=command.existing_product_id),
            actor_id,
            request_id,
            item.id,
        )
        product_id = int(linked["product_id"])
    else:
        if not has_permission(connection, tables, actor_id, CATALOG_LINK_MANAGE):
            raise BusinessError("workspace_permission_denied", 403)
        resolved = ensure_catalog_products(
            connection,
            tables,
            item.source_account_id,
            {item.id: "confirmed_new" if command.confirm_new else None},
            actor_id,
            request_id,
            trigger="purchase_receipt",
        )
        product_id = resolved.get(item.id)
        if product_id is None:
            raise BusinessError("catalog_product_needs_review")
    receipt = ReceiptInput.model_validate(
        {
            **command.model_dump(
                exclude={
                    "catalog_item_id",
                    "existing_product_id",
                    "expected_link_id",
                    "confirm_new",
                }
            ),
            "product_id": product_id,
        }
    )
    return post_receipt(connection, tables, receipt, actor_id, request_id)


def post_receipt(
    connection: Connection,
    tables: Tables,
    receipt: ReceiptInput,
    actor_id: int,
    request_id: str,
    *,
    opening_pending=False,
) -> ReceiptResult:
    received_at = as_database_time(receipt.received_at)
    entity, start_at, timezone = business_calendar(connection, tables)
    if received_at < start_at:
        raise BusinessError("receipt_before_business_start")
    old_version = lock_products(connection, tables, {receipt.product_id})[
        receipt.product_id
    ]

    recorded_at = utc_now()
    total_cost = purchase_total(
        receipt.quantity,
        receipt.purchase_price,
        receipt.shipping_cost,
        receipt.other_cost,
    )
    unit_cost = effective_unit_cost(total_cost, receipt.quantity)
    if unit_cost > MAX_UNIT_COST:
        raise BusinessError("unit_cost_out_of_range", 422)

    batch = tables["inventory_batch"]
    requested = {
        "product_id": receipt.product_id,
        "receipt_type": "purchase",
        "received_at": received_at,
        "quantity": receipt.quantity,
        "purchase_price": receipt.purchase_price,
        "shipping_cost": receipt.shipping_cost,
        "other_cost": receipt.other_cost,
        "currency": receipt.currency,
    }
    connection.execute(
        insert(batch)
        .values(
            batch_no=receipt.batch_no,
            created_at=recorded_at,
            remaining_qty=receipt.quantity,
            unit_cost=unit_cost,
            **requested,
        )
        .on_duplicate_key_update(id=batch.c.id)
    )
    record = (
        connection.execute(select(batch).where(batch.c.batch_no == receipt.batch_no))
        .mappings()
        .one()
    )
    batch_id = record["id"]
    posting_key = f"receipt:{batch_id}"
    movement = tables["stock_movement"]
    duplicate = (
        connection.scalar(
            select(movement.c.id).where(movement.c.posting_key == posting_key)
        )
        is not None
    )
    original = initial_purchase_costs(connection, tables, batch_id) if duplicate else {}
    if record["voided_at"] is not None or any(
        original.get(key, record[key]) != value for key, value in requested.items()
    ):
        raise BusinessError("batch_number_conflict")
    receipt_ownership(
        connection,
        tables,
        record,
        receipt.impairment_store_ids,
        actor_id,
        request_id,
        entity,
        timezone,
        recorded_at,
        duplicate=duplicate,
    )
    if not duplicate:
        for category, amount in (
            ("shipping", receipt.shipping_cost),
            ("other", receipt.other_cost),
        ):
            if amount:
                charge_id = connection.execute(
                    tables["inbound_charge"]
                    .insert()
                    .values(
                        source_type="purchase",
                        source_ref=receipt.batch_no,
                        category=category,
                        amount=amount,
                        currency=receipt.currency,
                        document_date=receipt.received_at.astimezone(timezone).date(),
                        operator_id=actor_id,
                        request_key=f"{posting_key}:{category}",
                    )
                ).inserted_primary_key[0]
                connection.execute(
                    tables["inbound_charge_line"]
                    .insert()
                    .values(
                        charge_id=charge_id,
                        batch_id=batch_id,
                        receipt_qty=receipt.quantity,
                        basis_value=receipt.quantity,
                        basis_unit="piece",
                        allocated_amount=amount,
                    )
                )
        connection.execute(
            movement.insert().values(
                product_id=receipt.product_id,
                qty_delta=receipt.quantity,
                source_type="inventory_batch",
                source_line_id=batch_id,
                action="receipt",
                posting_key=posting_key,
                effective_at=received_at,
                recorded_at=recorded_at,
                actor_type="user",
                actor_id=str(actor_id),
                request_id=request_id,
            )
        )
        changed_sales = rebuild_product_fifo(
            connection,
            tables,
            product_id=receipt.product_id,
            old_version=old_version,
            source_key=posting_key,
            effective_at=received_at,
            recorded_at=recorded_at,
        )
        queue_store_months(
            connection,
            tables,
            entity,
            "purchase_receipt_fifo",
            batch_id,
            old_version + 1,
            sales_cost_months(connection, tables, changed_sales, timezone),
        )
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor_id,
            action="inventory.receipt.post",
            entity_type="inventory_batch",
            entity_id=batch_id,
            recorded_at=recorded_at,
            values={
                "quantity": receipt.quantity,
                "unit_cost": None if opening_pending else str(unit_cost),
                "product_id": str(receipt.product_id),
                "batch_no": receipt.batch_no,
            },
        )

    remaining = connection.scalar(
        select(batch.c.remaining_qty).where(batch.c.id == batch_id)
    )
    return ReceiptResult(
        batch_id=str(batch_id),
        batch_no=receipt.batch_no,
        product_id=str(receipt.product_id),
        quantity=receipt.quantity,
        remaining_qty=remaining,
        unit_cost=record["unit_cost"],
        total_cost=purchase_total(
            record["quantity"],
            record["purchase_price"],
            record["shipping_cost"],
            record["other_cost"],
        ),
        currency=receipt.currency,
        duplicate=duplicate,
    )


def read_balance(
    connection: Connection, tables: Tables, product_id: int
) -> InventoryBalance:
    balance = tables["stock_balance"]
    record = (
        connection.execute(select(balance).where(balance.c.product_id == product_id))
        .mappings()
        .one_or_none()
    )
    if record is None:
        raise BusinessError("product_not_found", 404)
    return InventoryBalance(**{**record, "product_id": str(record["product_id"])})
