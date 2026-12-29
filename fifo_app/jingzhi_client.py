"""Jingzhi field normalization and historical snapshot parsing."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zoneinfo import ZoneInfo

from fifo_app.contracts import MAX_QUANTITY, MONEY_STEP, OrderLineInput

JINGZHI_TZ = ZoneInfo("Asia/Shanghai")


class JingzhiError(Exception):
    """Carry only a stable error code."""


@dataclass(frozen=True)
class JingzhiSettings:
    interval_minutes: int = 15
    history_days: int = 3


def identifier(value, limit: int = 128) -> str | None:
    if type(value) not in (str, int):
        return None
    value = str(value).strip()
    return value if 0 < len(value) <= limit else None


def positive_integer(value) -> int | None:
    if type(value) is int:
        return value if 0 < value <= MAX_QUANTITY else None
    if (
        isinstance(value, str)
        and 0 < len(value) <= 10
        and value.isascii()
        and value.isdigit()
    ):
        return positive_integer(int(value))
    return None


def source_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    # A business date alone does not prove a payment time or define a source revision.
    if len(value) < 16 or value[10] not in {" ", "T"}:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=JINGZHI_TZ)
        stamp = stamp.astimezone(UTC)
        return stamp if stamp.year >= 1000 else None
    except (ValueError, OverflowError):
        return None


def utc_field(value) -> datetime | None:
    time = source_time(value)
    return time.replace(tzinfo=None) if time is not None else None


def source_amount(value) -> Decimal | None:
    if type(value) not in (Decimal, int, str):
        return None
    try:
        amount = Decimal(value)
        if (
            amount.is_finite()
            and 0 <= amount < 10**14
            and amount == amount.quantize(MONEY_STEP)
        ):
            return amount.quantize(MONEY_STEP)
    except InvalidOperation:
        pass
    return None


def content_fingerprint(payload) -> str:
    return sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def catalog_identity(row: dict) -> dict:
    return {
        "id": identifier(row.get("id")),
        "productUid": identifier(row.get("productUid")),
        "productCode": identifier(row.get("productCode"), 255),
    }


def catalog_key(row: dict) -> str:
    identity = catalog_identity(row)
    source_id, uid, code = (
        identity[field] for field in ("id", "productUid", "productCode")
    )
    if not code or not (source_id or uid):
        raise JingzhiError("catalog_identity_invalid")
    # Keep a code change or identifier replacement available for explicit re-linking.
    return content_fingerprint([source_id, uid, code])


def normalize_catalog(row: dict) -> dict:
    identity = catalog_identity(row)
    key = catalog_key(identity)
    code = identifier(row.get("productCode"))
    name = identifier(row.get("productName"), 255)
    fields = {
        field: identifier(row.get(field), 255)
        for field in ("model", "color", "texture")
    }
    specification = " / ".join(part for part in fields.values() if part)
    if code is None or name is None or len(specification) > 255:
        raise JingzhiError("catalog_field_invalid")
    status = identifier(row.get("productStatus"), 24) or "unknown"
    modified = utc_field(row.get("modifyTime"))
    return {
        "source_key": key,
        "code": code,
        "name": name,
        "specification": specification or None,
        "match_specification": fields,
        "source_identity": identity,
        "status": status,
        "source_modified_at": modified,
        "content_hash": content_fingerprint([code, name, specification, status]),
    }


@dataclass(frozen=True)
class OrderHeader:
    order_no: str
    platform_order_no: str | None
    platform: str | None
    paid_at: datetime | None
    modified_at: datetime | None
    order_price: Decimal | None
    goods_count: int | None
    refund_code: str | None
    refund_label: str | None
    fulfillment_label: str | None = None
    logistics_hint: bool = False

    @property
    def refund_state(self) -> str:
        if self.refund_code == "2":
            return "refunded"
        if self.refund_code == "0" and self.refund_label in (None, "未退款"):
            return "none"
        return "unknown"

    @property
    def version(self) -> str:
        if self.modified_at is not None:
            return "jz@" + self.modified_at.isoformat(timespec="microseconds")
        return "unknown"


def normalize_header(row: dict) -> OrderHeader:
    order_no = identifier(row.get("orderNo"), 160)
    if order_no is None:
        raise JingzhiError("order_number_invalid")
    return OrderHeader(
        order_no,
        identifier(row.get("shopOrderNo"), 160),
        identifier(row.get("shopSource"), 32),
        source_time(row.get("payTime")),
        utc_field(row.get("modifyTime")),
        source_amount(row.get("orderPrice")),
        positive_integer(row.get("goodsNumber")),
        identifier(row.get("labelRefund"), 32),
        identifier(row.get("labelRefundDesc"), 64),
        identifier(row.get("orderStatusDesc"), 64),
        any(
            identifier(row.get(key)) not in (None, "0", "-")
            for key in ("logisticsTime", "deliveryId")
        ),
    )


@dataclass(frozen=True)
class OrderDetails:
    shop_uid: str
    lines: list[OrderLineInput]
    attention: str | None
    fulfillment_state: str = "unknown"
    catalog_specifications: dict[str, dict[str, str]] = field(default_factory=dict)


def fulfillment_state(header: OrderHeader, rows: list[dict]) -> str:
    if header.fulfillment_label in {"已发货", "已签收", "已送达"}:
        return "shipped"
    if header.fulfillment_label in {"部分发货", "部分已发货"}:
        return "partially_shipped"
    if any(
        identifier(row.get("orderStatusDesc"), 64)
        in {
            "已发货",
            "部分发货",
            "部分已发货",
            "已签收",
            "已送达",
        }
        for row in rows
    ):
        return "partially_shipped"
    has_logistics = header.logistics_hint or any(
        identifier(row.get(key)) not in (None, "0", "-")
        for row in rows
        for key in (
            "expressTime",
            "logisticsTime",
            "deliveryId",
            "packageId",
            "packageNo",
        )
    )
    if header.fulfillment_label == "未发货" and not has_logistics:
        return "unshipped"
    return "unknown"


def normalize_details(header: OrderHeader, rows: list[dict]) -> OrderDetails:
    if not rows or header.platform is None or header.platform_order_no is None:
        raise JingzhiError("detail_identity_missing")
    uids = set()
    seen = set()
    lines = []
    refund_check = set()
    catalog_specifications: dict[str, dict[str, str]] = {}
    incomplete_specs = set()
    for row in rows:
        if (
            identifier(row.get("orderNo"), 160) != header.order_no
            or identifier(row.get("shopOrderNo"), 160) != header.platform_order_no
            or identifier(row.get("shopSource"), 32) != header.platform
        ):
            raise JingzhiError("detail_order_mismatch")
        uid = identifier(row.get("shopUid"))
        line_key = identifier(row.get("goodsNo"), 160)
        sku = identifier(row.get("skuCode"))
        quantity = positive_integer(row.get("goodsCount"))
        if not uid or not line_key or line_key in seen or not sku or quantity is None:
            raise JingzhiError("detail_field_invalid")
        uids.add(uid)
        seen.add(line_key)
        refund_check.add(identifier(row.get("labelRefund"), 32))
        lines.append(
            OrderLineInput(source_line_key=line_key, sales_sku=sku, packs=quantity)
        )
        specification = {
            key: value
            for key, source_field in (
                ("model", "modelName"),
                ("color", "colorName"),
                ("texture", "textureName"),
            )
            if (value := identifier(row.get(source_field), 255)) is not None
        }
        if len(specification) != 3 or (
            catalog_specifications.setdefault(sku, specification) != specification
        ):
            incomplete_specs.add(sku)
    if len(uids) != 1:
        raise JingzhiError("detail_store_conflict")
    attention = None
    if header.refund_state == "none":
        if refund_check != {"0"}:
            attention = "detail_refund_conflict"
        elif (
            header.goods_count is None
            or sum(line.packs for line in lines) != header.goods_count
        ):
            attention = "detail_quantity_mismatch"
    return OrderDetails(
        uids.pop(),
        lines,
        attention,
        fulfillment_state(header, rows),
        {
            sku: spec
            for sku, spec in catalog_specifications.items()
            if sku not in incomplete_specs
        },
    )
