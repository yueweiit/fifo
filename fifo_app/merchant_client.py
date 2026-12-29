"""Read-only shop requests. A persisted session belongs to one source account."""

import hashlib
import os
from datetime import UTC
from decimal import Decimal

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from fifo_app.jingzhi_client import JINGZHI_TZ, JingzhiError, content_fingerprint

SHOP = "https://shop.jzm2c.com/shop/"
ORDERS = "order/queryOrder"
SKUS = "sku/code_map/page"


def cipher():
    try:
        return Fernet(os.environ["FIFO_MERCHANT_KEY"].encode("ascii"))
    except (KeyError, ValueError, UnicodeError):
        raise JingzhiError("merchant_key_missing") from None


def login_secret(password):
    # Protocol encoding only. This value itself is a reusable credential.
    return hashlib.md5(
        (password + "hello, moto").encode("utf-8"), usedforsecurity=False
    ).hexdigest()


def decode(box, value):
    try:
        return box.decrypt(value).decode("utf-8")
    except (InvalidToken, UnicodeError):
        raise JingzhiError("merchant_key_invalid") from None


def preserve_order_amounts(value, field=None):
    if isinstance(value, Decimal):
        # Preserve the JSON decimal for monetary fields without changing other
        # fields or making the raw order records incompatible with JSON hashing.
        return str(value) if field in {"payAmount", "orderPrice"} else float(value)
    if isinstance(value, dict):
        return {key: preserve_order_amounts(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [preserve_order_amounts(item) for item in value]
    return value


def post(client, route, payload, token=None):
    if route not in ("login", ORDERS, SKUS) or (route == "login") != (token is None):
        raise JingzhiError("merchant_request_invalid")
    try:
        response = client.post(
            SHOP + route,
            headers={"Authorization": token} if token else {},
            follow_redirects=False,
            **{"data" if route == ORDERS else "json": payload},
        )
    except httpx.HTTPError:
        raise JingzhiError("merchant_network_error") from None
    if response.status_code == 401:
        raise JingzhiError("merchant_unauthorized")
    if not response.is_success:
        raise JingzhiError("merchant_http_error")
    try:
        body = (
            preserve_order_amounts(response.json(parse_float=Decimal))
            if route == ORDERS
            else response.json()
        )
    except ValueError:
        raise JingzhiError("merchant_payload_invalid") from None
    if not isinstance(body, dict):
        raise JingzhiError("merchant_payload_invalid")
    if str(body.get("code")) == "401":
        raise JingzhiError("merchant_unauthorized")
    # The shop login endpoint uses 200. The two list endpoints use 0.
    # Retain the older login envelope, but never accept a list error as success.
    code = str(body.get("code"))
    if code != "0" and not (route == "login" and code == "200"):
        raise JingzhiError("merchant_query_failed")
    return body


def login(client, username, secret):
    try:
        body = post(client, "login", {"username": username, "password": secret})
    except JingzhiError as exc:
        if str(exc) in {"merchant_unauthorized", "merchant_query_failed"}:
            raise JingzhiError("merchant_credentials_invalid") from None
        raise
    data = body.get("data")
    token = body.get("token") or (data.get("token") if isinstance(data, dict) else None)
    if (
        not isinstance(token, str)
        or not token.strip()
        or not token.isascii()
        or not token.isprintable()
    ):
        raise JingzhiError("merchant_token_invalid")
    return token


class MerchantClient:
    def __init__(self, engine, tables, account_id, http):
        self.engine = engine
        self.account = tables["merchant_account"]
        self.account_id = account_id
        self.http = http
        self.box = cipher()

    def session(self, failed_version=None):
        table = self.account
        query = select(table).where(table.c.account_id == self.account_id)
        # Double-check under an account row lock, shared by all worker processes.
        with self.engine.begin() as conn:
            if failed_version is not None:
                query = query.with_for_update()
            row = conn.execute(query).one()
            if row.auth_error:
                raise JingzhiError(row.auth_error)
            if failed_version != row.token_version:
                return decode(self.box, row.token_enc), row.token_version
            try:
                token = login(
                    self.http, row.username, decode(self.box, row.password_enc)
                )
            except JingzhiError as exc:
                if str(exc) != "merchant_credentials_invalid":
                    raise
                conn.execute(
                    table.update()
                    .where(table.c.account_id == self.account_id)
                    .values(auth_error=str(exc))
                )
            else:
                conn.execute(
                    table.update()
                    .where(table.c.account_id == self.account_id)
                    .values(
                        token_enc=self.box.encrypt(token.encode()),
                        token_version=row.token_version + 1,
                    )
                )
                return token, row.token_version + 1
        raise JingzhiError("merchant_credentials_invalid")

    def query(self, route, payload):
        token, version = self.session()
        for attempt in range(2):
            try:
                return post(self.http, route, payload, token)["data"]
            except KeyError:
                raise JingzhiError("merchant_payload_invalid") from None
            except JingzhiError as exc:
                if str(exc) != "merchant_unauthorized":
                    raise
                if attempt:
                    t = self.account
                    with self.engine.begin() as conn:
                        conn.execute(
                            t.update()
                            .where(
                                t.c.account_id == self.account_id,
                                t.c.token_version == version,
                            )
                            .values(auth_error="merchant_unauthorized")
                        )
                    raise
                token, version = self.session(version)

    def pages(self, route, params, heartbeat):
        size = 50 if route == ORDERS else 100
        seen, expected = set(), None
        for page in range(1, 10001):
            heartbeat()
            data = self.query(route, {**params, "pageSize": size, "pageNum": page})
            rows = data.get("records") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) > size:
                raise JingzhiError("merchant_page_invalid")
            if "total" in data:
                if not str(data["total"]).isdigit():
                    raise JingzhiError("merchant_page_invalid")
                total = int(data["total"])
                if expected is not None and expected != total:
                    raise JingzhiError("merchant_page_changed")
                expected = total
            added = []
            for row in rows:
                if not isinstance(row, dict):
                    raise JingzhiError("merchant_page_invalid")
                key = content_fingerprint(row)
                if key not in seen:
                    seen.add(key)
                    added.append(row)
            if rows and not added:
                raise JingzhiError("merchant_page_changed")
            yield from added
            if expected is not None and len(seen) == expected:
                return
            if not rows or (len(rows) < size and expected is None):
                if expected is not None:
                    raise JingzhiError("merchant_page_changed")
                return
        raise JingzhiError("merchant_page_invalid")

    def catalog(self, heartbeat):
        return self.pages(SKUS, {"searchMode": 0, "parentSearchMode": 0}, heartbeat)

    def orders(self, start, end, heartbeat):
        def stamp(value):
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value.astimezone(JINGZHI_TZ).strftime("%Y-%m-%d %H:%M:%S")

        return self.pages(
            ORDERS,
            {
                "associateSplit": 1,
                "fromTime": stamp(start),
                "endTime": stamp(end),
                "status": 0,
            },
            heartbeat,
        )
