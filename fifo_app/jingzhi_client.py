"""Allowlisted, read-only factory API calls and normalization."""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import StringIO
from pathlib import Path
from time import sleep
from typing import Self
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values

from fifo_app.contracts import MAX_QUANTITY, MONEY_STEP, OrderLineInput

FACTORY_URL = "https://factory.jzm2c.com/factory-saas/"
JINGZHI_TZ = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 100
ORDER_PAGE_SIZE = 500


class JingzhiError(Exception):
    """Carry only a stable error code."""


@dataclass(frozen=True)
class JingzhiSettings:
    authorization: str = field(repr=False)
    account: str = "default"
    interval_minutes: int = 15
    history_days: int = 3

    @classmethod
    def load(cls, legacy_env: Path | None = None) -> "JingzhiSettings":
        keys = (
            "JINGZHI_AUTHORIZATION",
            "JINGZHI_ACCOUNT",
            "JINGZHI_INTERVAL_MINUTES",
            "FIFO_JINGZHI_HISTORY_DAYS",
        )
        legacy = {}
        if legacy_env is not None:
            if not legacy_env.is_file():
                raise JingzhiError("legacy_config_not_found")
            assignment = re.compile(r"^\s*(?:export\s+)?(" + "|".join(keys) + r")\s*=")
            try:
                with legacy_env.open(encoding="utf-8-sig") as handle:
                    selected = StringIO(
                        "".join(line for line in handle if assignment.match(line))
                    )
            except (OSError, UnicodeError):
                raise JingzhiError("legacy_config_unreadable") from None
            legacy = dotenv_values(stream=selected, interpolate=False)
        authorization, account, interval, history = (
            os.environ.get(key, legacy.get(key)) for key in keys
        )
        authorization = (authorization or "").strip()
        account = (account or "default").strip()
        if not authorization:
            raise JingzhiError("authorization_missing")
        if not authorization.isascii() or any(
            ord(char) < 32 or ord(char) == 127 for char in authorization
        ):
            raise JingzhiError("configuration_invalid")
        try:
            interval_minutes, history_days = int(interval or "15"), int(history or "3")
        except ValueError:
            raise JingzhiError("configuration_invalid") from None
        if (
            not 1 <= interval_minutes <= 1440
            or not 0 <= history_days <= 30
            or not 1 <= len(account) <= 128
        ):
            raise JingzhiError("configuration_invalid")
        return cls(authorization, account, interval_minutes, history_days)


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


def catalog_page_key(row: dict) -> str:
    try:
        return normalize_catalog(row)["source_key"]
    except JingzhiError:
        return "invalid:" + content_fingerprint(
            json.dumps(row, sort_keys=True, default=str)
        )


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


class JingzhiClient:
    def __init__(
        self, settings: JingzhiSettings, *, transport: httpx.BaseTransport | None = None
    ):
        self.http = httpx.Client(
            base_url=FACTORY_URL,
            headers={"Authorization": settings.authorization},
            timeout=httpx.Timeout(20, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_):
        self.http.close()

    def request(self, route: str, params: dict):
        if route not in {"produce/raw/list", "order/page", "order/goods"}:
            raise ValueError("Unsupported Jingzhi read route")
        for attempt in range(3):
            try:
                response = self.http.post(route, json=params)
            except httpx.TimeoutException:
                failure = "upstream_timeout"
            except httpx.TransportError:
                failure = "upstream_unavailable"
            else:
                if response.status_code in (401, 403):
                    raise JingzhiError("authorization_expired")
                if response.status_code == 429:
                    failure = "upstream_rate_limited"
                elif 500 <= response.status_code <= 599:
                    failure = "upstream_unavailable"
                elif response.is_success:
                    try:
                        payload = json.loads(response.content, parse_float=Decimal)
                    except (ValueError, UnicodeError):
                        raise JingzhiError("upstream_invalid_json") from None
                    if isinstance(payload, dict) and payload.get("code") in (
                        401,
                        403,
                        "401",
                        "403",
                    ):
                        raise JingzhiError("authorization_expired")
                    if (
                        not isinstance(payload, dict)
                        or payload.get("success") is not True
                        or type(payload.get("code")) is not int
                        or payload["code"] != 0
                    ):
                        raise JingzhiError("upstream_rejected")
                    return payload.get("data")
                else:
                    raise JingzhiError("upstream_rejected")
            if attempt < 2:
                sleep(0.5 * 2**attempt)
        raise JingzhiError(failure)

    def pages(self, route: str, filters: dict, key, heartbeat, *, page_size=PAGE_SIZE):
        expected = None
        seen = set()
        page = 1
        while True:
            heartbeat()
            data = self.request(
                route, {**filters, "pageNum": page, "pageSize": str(page_size)}
            )
            if (
                not isinstance(data, dict)
                or type(data.get("total")) is not int
                or data["total"] < 0
            ):
                raise JingzhiError("page_invalid")
            rows, total = data.get("records"), data["total"]
            if (
                not isinstance(rows, list)
                or len(rows) > page_size
                or not all(isinstance(row, dict) for row in rows)
            ):
                raise JingzhiError("page_invalid")
            if expected is None:
                expected = total
            if total != expected or (not rows and len(seen) != total):
                raise JingzhiError("page_changed")
            for row in rows:
                row_key = key(row)
                if row_key is None or row_key in seen or len(seen) >= total:
                    raise JingzhiError("page_changed")
                seen.add(row_key)
                yield row
            if len(seen) == total:
                return
            page += 1

    def catalog(self, heartbeat=lambda: None):
        return self.pages("produce/raw/list", {}, catalog_page_key, heartbeat)

    def headers(
        self, start: datetime, end: datetime, heartbeat=lambda: None
    ) -> list[OrderHeader]:
        def business(value):
            return (
                value.replace(tzinfo=UTC)
                .astimezone(JINGZHI_TZ)
                .strftime("%Y-%m-%d %H:%M:%S")
            )

        second = timedelta(seconds=1)

        def read_window(first: datetime, last: datetime) -> list[OrderHeader]:
            # Audit/refund defaults from the legacy client omit eligible records.
            filters = {"startTime": business(first), "endTime": business(last)}
            try:
                return [
                    normalize_header(row)
                    for row in self.pages(
                        "order/page",
                        filters,
                        lambda row: identifier(row.get("orderNo"), 160),
                        heartbeat,
                        page_size=ORDER_PAGE_SIZE,
                    )
                ]
            except JingzhiError as exc:
                seconds = (last - first) // second
                if str(exc) != "page_changed" or seconds < 1:
                    raise

            # An unstable upstream sort can repeat orders across offset pages.
            middle = first + (seconds // 2) * second
            headers = read_window(first, middle) + read_window(middle + second, last)
            if len({header.order_no for header in headers}) != len(headers):
                raise JingzhiError("page_changed")
            return headers

        return read_window(start, end)

    def details(self, order_no: str) -> list[dict]:
        data = self.request("order/goods", {"orderNo": order_no, "demandStock": 1})
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise JingzhiError("detail_field_invalid")
        return data
