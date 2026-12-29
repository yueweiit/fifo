"""Preview and post one physical count per product at the shared ledger boundary."""

import base64
import io
import re
from collections import Counter
from datetime import UTC
from decimal import Decimal
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from fifo_app.access import ACCESS_MANAGE, BATCH_COST_MANAGE, CATALOG_READ, RECEIPT_POST
from fifo_app.contracts import MAX_QUANTITY, DbId, Money, ReceiptInput
from fifo_app.inventory import post_receipt
from fifo_app.jingzhi_client import content_fingerprint
from fifo_app.merchant_accounts import can_manage
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    lock_products,
    utc_now,
)
from fifo_app.purchase_costs import PurchaseCostInput, revise_purchase_cost
from fifo_app.warehouse_policy import POLICY_MANAGE

LIMIT = 1000
HEADERS = ("内部 SKU", "实盘件数", "单位成本（元，可空）", "商品名称（核对用，可空）")


class OpeningRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(default="", max_length=256)
    quantity: str = Field(default="", max_length=64)
    cost: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=256)


class OpeningInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rows: list[OpeningRow] = Field(default_factory=list, max_length=LIMIT)
    workbook: str | None = Field(default=None, max_length=4_000_000)
    preview: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class OpeningPrice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: DbId
    unit_cost: Money


def require_writer(conn, tables, actor):
    if not all(
        has_permission(conn, tables, actor, code)
        for code in (RECEIPT_POST, CATALOG_READ, "inventory.read")
    ):
        raise BusinessError("workspace_permission_denied", 403)


def can_price(conn, tables, actor):
    return has_permission(conn, tables, actor, BATCH_COST_MANAGE) or can_manage(
        conn, tables, actor
    )


def enabled(conn, tables, entity):
    settings = tables["business_settings"]
    return bool(
        conn.scalar(select(settings.c.require_opening).where(settings.c.id == entity))
    )


def finish_opening(conn, tables, _payload, actor, request_id):
    if not all(
        has_permission(conn, tables, actor, code)
        for code in (ACCESS_MANAGE, POLICY_MANAGE)
    ):
        raise BusinessError("workspace_permission_denied", 403)
    entity, start, _ = business_calendar(conn, tables, for_update=True)
    settings = tables["business_settings"]
    key = settings.c.id == entity
    row = conn.execute(select(settings).where(key)).one()
    if row.opening_completed_at is not None:
        return {"duplicate": True}
    if not row.require_opening:
        raise BusinessError("opening_disabled")
    now = utc_now()
    if start > now:
        raise BusinessError("opening_not_started")
    conn.execute(
        settings.update().where(key).values(require_opening=False, opening_completed_at=now)
    )
    audit(
        conn,
        tables,
        actor_id=actor,
        request_id=request_id,
        action="inventory.opening.finish",
        entity_type="business_settings",
        entity_id=entity,
        recorded_at=now,
        values={"completed_at": now.replace(tzinfo=UTC).isoformat()},
    )
    return {"duplicate": False}


def template():
    book = Workbook()
    sheet = book.active
    sheet.title = "Opening"
    sheet.append(HEADERS)
    sheet.freeze_panes = "A2"
    for cell, width in zip(sheet[1], (32, 16, 26, 48)):
        cell.fill = PatternFill("solid", fgColor="0B7068")
        cell.font = Font(bold=True, color="FFFFFF")
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.column_dimensions["A"].number_format = "@"
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def read_sheet(encoded):
    try:
        stream = io.BytesIO(base64.b64decode(encoded, validate=True))
        with ZipFile(stream) as archive:
            if (
                len(archive.infolist()) > 100
                or sum(item.file_size for item in archive.infolist()) > 12_000_000
            ):
                raise ValueError
        book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
        try:
            if len(book.worksheets) != 1:
                raise ValueError
            sheet = book.active
            sheet.reset_dimensions()
            rows = []
            for index, cells in enumerate(
                sheet.iter_rows(max_col=5, values_only=True), 1
            ):
                if index == 1:
                    if cells[:4] != HEADERS:
                        raise ValueError
                    continue
                if index > LIMIT + 1 or cells[4] is not None:
                    raise ValueError
                values = ["" if v is None else str(v).strip() for v in cells[:4]]
                if any(values):
                    rows.append(
                        (
                            index,
                            OpeningRow(
                                sku=values[0],
                                quantity=values[1],
                                cost=values[2],
                                name=values[3],
                            ),
                        )
                    )
            return rows
        finally:
            book.close()
    except Exception as exc:
        raise BusinessError("opening_sheet_invalid", 422) from exc


def opening(conn, tables, body, actor, request_id, *, confirm=False):
    require_writer(conn, tables, actor)
    entity, start, zone = business_calendar(conn, tables, for_update=confirm)
    accepting = enabled(conn, tables, entity)
    if not confirm and not accepting:
        raise BusinessError("opening_disabled")
    if bool(body.rows) == bool(body.workbook) or (confirm and not body.preview):
        raise BusinessError("opening_input_invalid", 422)
    rows = read_sheet(body.workbook) if body.workbook else list(enumerate(body.rows, 1))
    if not rows:
        raise BusinessError("opening_input_invalid", 422)
    product, counts = tables["product"], tables["opening_stock"]
    skus = Counter(row.sku.strip() for _, row in rows)
    query = select(product).where(product.c.local_sku.in_(skus)).order_by(product.c.id)
    products = {
        p.local_sku: p
        for p in conn.execute(query.with_for_update() if confirm else query)
    }
    ids = {p.id for p in products.values()}
    existing = {
        r.product_id: r
        for r in conn.execute(select(counts).where(counts.c.product_id.in_(ids)))
    }
    inputs = [[n, row.model_dump()] for n, row in rows]
    submission = content_fingerprint([actor, body.preview, inputs])
    if (
        confirm
        and len(existing) == len(rows)
        and all(r.submission == submission for r in existing.values())
    ):
        return {"duplicate": True, "count": len(rows)}
    if not accepting:
        raise BusinessError("opening_disabled")
    items, errors = [], []
    for index, row in rows:
        sku, qty, cost = row.sku.strip(), row.quantity.strip(), row.cost.strip()
        item = products.get(sku)
        issues = []
        if not item or item.status != "active":
            issues.append("opening_unknown_sku")
        elif item.id in existing:
            issues.append("opening_already_counted")
        elif row.name.strip() and row.name.strip() != item.name:
            issues.append("opening_name_changed")
        if sku and skus[sku] > 1:
            issues.append("opening_duplicate_sku")
        if not re.fullmatch(r"[0-9]+", qty) or int(qty) > MAX_QUANTITY:
            issues.append("opening_invalid_quantity")
        if cost and not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,6})?", cost):
            issues.append("opening_invalid_cost")
        if issues:
            errors.append({"row": index, "sku": sku, "issues": issues})
        else:
            items.append(
                {
                    "row": index,
                    "product_id": str(item.id),
                    "name": item.name,
                    "sku": sku,
                    "quantity": int(qty),
                    "unit_cost": cost or None,
                }
            )
    effective = start.replace(tzinfo=UTC).astimezone(zone).isoformat()
    digest = content_fingerprint(
        [
            actor,
            effective,
            inputs,
            items,
            sorted((p.id, p.input_version) for p in products.values()),
        ]
    )
    if not confirm:
        return {
            "items": items,
            "errors": errors,
            "effective_at": effective,
            "preview": None if errors else digest,
        }
    if errors or digest != body.preview:
        raise BusinessError("opening_preview_changed")
    now = utc_now()
    if start > now:
        raise BusinessError("opening_not_started")
    for item in items:
        pid, qty = int(item["product_id"]), item["quantity"]
        price = Decimal(item["unit_cost"]) if item["unit_cost"] else None
        batch_id = None
        if qty:
            # Non-null legacy cost columns hold a provisional calculation only.
            # The opening row is authoritative, including an explicit zero.
            receipt = ReceiptInput(
                product_id=pid,
                batch_no=f"OPEN-{pid}-{uuid4().hex}",
                quantity=qty,
                received_at=start.replace(tzinfo=UTC),
                purchase_price=price if price is not None else 0,
            )
            result = post_receipt(
                conn, tables, receipt, actor, request_id, opening_pending=price is None
            )
            batch_id = int(result.batch_id)
        conn.execute(
            counts.insert().values(
                product_id=pid,
                batch_id=batch_id,
                quantity=qty,
                unit_cost=price,
                effective_at=start,
                recorded_at=now,
                recorded_by=actor,
                submission=submission,
            )
        )
        audit(
            conn,
            tables,
            actor_id=actor,
            request_id=request_id,
            action="inventory.opening.confirm",
            entity_type="product",
            entity_id=pid,
            recorded_at=now,
            values={
                **item,
                "effective_at": effective,
                "batch_id": str(batch_id) if batch_id else None,
            },
        )
    return {"duplicate": False, "count": len(items)}


def confirm_opening(conn, tables, body, actor, request_id):
    return opening(conn, tables, body, actor, request_id, confirm=True)


def price_opening(conn, tables, body, actor, request_id):
    if not can_price(conn, tables, actor):
        raise BusinessError("purchase_cost_permission_denied", 403)
    lock_products(conn, tables, {body.product_id})
    table = tables["opening_stock"]
    key = table.c.product_id == body.product_id
    row = conn.execute(select(table).where(key).with_for_update()).one_or_none()
    if row is None or not row.batch_id:
        raise BusinessError("opening_batch_missing", 404)
    if row.unit_cost is not None:
        if row.unit_cost == body.unit_cost:
            return {"duplicate": True}
        raise BusinessError("opening_priced")
    command = PurchaseCostInput(
        purchase_price=body.unit_cost,
        shipping_cost=0,
        other_cost=0,
        expected_revision=None,
        request_key=f"opening-{row.batch_id}",
        reason="opening_unit_cost",
    )
    revise_purchase_cost(
        conn, tables, command, actor, request_id, row.batch_id, opening=True
    )
    conn.execute(table.update().where(key).values(unit_cost=body.unit_cost))
    audit(
        conn,
        tables,
        actor_id=actor,
        request_id=request_id,
        action="inventory.opening.price",
        entity_type="product",
        entity_id=body.product_id,
        recorded_at=utc_now(),
        values={"unit_cost": str(body.unit_cost), "batch_id": str(row.batch_id)},
    )
    return {"duplicate": False}
