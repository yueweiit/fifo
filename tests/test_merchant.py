"""Shop snapshots and browser permissions, using only the disposable MySQL fixture."""

import base64
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import httpx
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from openpyxl import load_workbook
from sqlalchemy import column, select, table, text

from fifo_app.access import STORE_CURRENCY_MANAGE
from fifo_app.contracts import OrderSnapshot
from fifo_app.jingzhi_client import JingzhiError, JingzhiSettings
from fifo_app.jingzhi_retry import SKU_RETRY
from fifo_app.jingzhi_sync import JingzhiWorker
from fifo_app.main import app
from fifo_app.merchant_client import ORDERS, SKUS, MerchantClient, login, post
from fifo_app.merchant_orders import (
    legacy_line_keys,
    legacy_sale,
    normalize_lines,
    observe,
    refund_packs,
)
from fifo_app.merchant_shops import shop_platform
from fifo_app.operations import BusinessError, write_transaction
from fifo_app.sales import SourceEvidence, synchronize_order

if __package__:
    from .test_fifo_api import ROOT, FifoFixture, insert_test_source
else:
    from test_fifo_api import ROOT, FifoFixture, insert_test_source


def sample(number, sku, status=30, process=55, refund=0, day=4, shop="shop-a", qty=2):
    return {
        "orderDto": {
            "orderNo": number,
            "shopOrderNo": "ref-" + number,
            "merchantUid": "one",
            "shopUid": shop,
            "shopSource": "demo",
            "orderStatus": status,
            "processStatus": process,
            "refundStatus": refund,
            "payTime": "2026-12-02 10:00:00",
            "logisticsTime": "2026-12-03 22:02:14" if process == 55 else None,
            "updateAt": f"2026-12-{day:02} 10:10:00",
        },
        "goodDtoList": [
            {
                "id": "line",
                "skuCode": sku,
                "goodCount": qty,
                "labelRefund": 2 if refund == 2 else 0,
            }
        ],
    }


class TestMerchantPaging(unittest.TestCase):
    def test_shop_type_only_fills_missing_shop_source(self):
        header = {"shopType": " TIKTOK "}
        self.assertEqual(shop_platform(header, [{}]), "TIKTOK")
        self.assertEqual(shop_platform({**header, "shopSource": " "}, [{"shopSource": None}]), "TIKTOK")
        self.assertEqual(shop_platform({**header, "shopSource": "TEMU"}, [{}]), "TEMU")
        self.assertEqual(shop_platform(header, [{"shopSource": "TEMU"}]), "TEMU")
        with self.assertRaisesRegex(JingzhiError, "merchant_identity_conflict"):
            shop_platform({**header, "shopSource": "TEMU"}, [{"shopSource": "SHOPEE"}])
        for unusable in (None, " ", 3, "x" * 33):
            self.assertIsNone(shop_platform({"shopType": unusable}, [{}]))

    def test_json_order_amount_preserves_decimal_precision(self):
        raw = (
            b'{"code":0,"data":{"records":[{"orderDto":'
            b'{"payAmount":12345678901234.123456,"orderPrice":0.25,"itemCount":3},'
            b'"goodDtoList":[{"unrelatedNumbers":[1.25]}]}]}}'
        )
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=raw))
        with httpx.Client(transport=transport) as client:
            record, = post(client, ORDERS, {}, token="local-test-token")["data"]["records"]
        self.assertEqual(record["orderDto"]["payAmount"], "12345678901234.123456")
        self.assertEqual(record["orderDto"]["orderPrice"], "0.25")
        self.assertEqual(record["orderDto"]["itemCount"], 3)
        self.assertEqual(record["goodDtoList"][0]["unrelatedNumbers"], [1.25])

    def test_combination_descriptions_are_not_additional_sales(self):
        part = {
            "originalGoodNo": "bundle",
            "originalSkuCode": "P",
            "goodUid": 8,
            "subGoodUid": 9,
            "count": 1,
        }
        label = {**part, "goodCount": 1}
        child = {"id": "child", "skuCode": "B", "goodCount": 4, "labelRefund": 2}
        lines, by_key, error = normalize_lines([child, label], [part])
        self.assertIsNone(error)
        self.assertEqual([(row.sales_sku, row.packs) for row in lines], [("B", 4)])
        self.assertEqual(refund_packs(lines, by_key, "2"), {"child": 4})
        for rows, parts in (
            ([label], [part]),
            ([child, label], [part, part]),
            ([child, label], [{**part, "count": 2}]),
            ([child, label], [{**part, "subGoodUid": 22}]),
            ([child, label], [{**part, "originalGoodNo": "other"}]),
            ([child, {**label, "id": "unmapped"}], [part]),
            ([child, label, label], [part]),
            ([child, label], []),
            ([child], ["unexpected"]),
        ):
            self.assertEqual(
                normalize_lines(rows, parts)[2], "merchant_lines_unverified"
            )

    def test_login_and_lists_do_not_share_a_success_code(self):
        def response(body):
            return httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json=body)
                )
            )

        for payload in (
            {"code": 200, "token": "test"},
            {"code": 0, "data": {"token": "test"}},
        ):
            with response(payload) as http:
                self.assertEqual(login(http, "trial", "test"), "test")
        with response({"code": 200}) as http:
            with self.assertRaisesRegex(JingzhiError, "merchant_token_invalid"):
                login(http, "trial", "test")
            for route in (ORDERS, SKUS):
                with self.assertRaisesRegex(JingzhiError, "merchant_query_failed"):
                    post(http, route, {}, "test")

    def test_unverified_count_never_assumes_a_whole_line(self):
        row = sample("unverified", "sku", refund=2)["goodDtoList"][0]
        row["refundCount"] = 1
        lines, by_key, error = normalize_lines([row])
        self.assertIsNone(error)
        with patch.dict(os.environ, FIFO_MERCHANT_REFUND_COUNT_FIELD=""):
            self.assertIsNone(refund_packs(lines, by_key, "2"))
        with patch.dict(os.environ, FIFO_MERCHANT_REFUND_COUNT_FIELD="refundCount"):
            self.assertEqual(refund_packs(lines, by_key, "2"), {"line": 1})
            self.assertIsNone(refund_packs(lines, by_key, "0"))
            row["refundCount"] = 3
            self.assertIsNone(refund_packs(lines, by_key, "2"))

    def test_overlap_and_retry(self):
        client = MerchantClient.__new__(MerchantClient)
        first = {"records": [{"id": i} for i in range(50)], "total": 51}
        last = {"records": [{"id": 49}, {"id": 50}], "total": 51}
        client.query = Mock(
            side_effect=[
                first,
                JingzhiError("merchant_network_error"),
                first,
                last,
                first,
                first,
            ]
        )
        with self.assertRaisesRegex(JingzhiError, "merchant_network_error"):
            list(client.pages(ORDERS, {}, lambda: None))
        self.assertEqual(
            [r["id"] for r in client.pages(ORDERS, {}, lambda: None)], list(range(51))
        )
        with self.assertRaisesRegex(JingzhiError, "merchant_page_changed"):
            list(client.pages(ORDERS, {}, lambda: None))
        self.assertEqual(
            [c.args[1]["pageNum"] for c in client.query.call_args_list],
            [1, 2, 1, 2, 1, 2],
        )


class TestMerchantCutoverIdentity(unittest.TestCase):
    def test_legacy_order_requires_a_unique_consistent_number(self):
        tables = {
            "sales_order": table(
                "sales_order",
                column("source_account_id"),
                column("store_id"),
                column("external_order_no"),
                column("platform_order_no"),
            ),
            "source_account": table("source_account", column("id"), column("source_code")),
            "merchant_account": table("merchant_account", column("account_id")),
        }
        connection = Mock()
        found = connection.execute.return_value.all
        original = SimpleNamespace(external_order_no="JZ-1", platform_order_no="SHOP-1")
        found.return_value = [original]
        self.assertIs(
            legacy_sale(connection, tables, 1, "JZ-1", None, "SHOP-1"), original
        )
        for number, platform_number in (("JZ-2", "SHOP-1"), ("JZ-1", "OTHER")):
            with self.assertRaisesRegex(JingzhiError, "merchant_order_identity_conflict"):
                legacy_sale(connection, tables, 1, number, None, platform_number)
        found.return_value = [original, original]
        with self.assertRaisesRegex(JingzhiError, "merchant_order_identity_conflict"):
            legacy_sale(connection, tables, 1, "JZ-1", None, "SHOP-1")
        found.return_value = []
        self.assertIsNone(legacy_sale(connection, tables, 1, "JZ-1", None, "SHOP-1"))

    def test_legacy_refund_lines_require_a_unique_frozen_match(self):
        tables = {
            "sales_order_line": table(
                "sales_order_line",
                column("order_id"),
                column("revision_no"),
                column("source_line_key"),
                column("sales_sku"),
                column("packs"),
                column("line_type"),
            )
        }
        connection = Mock()
        found = connection.execute.return_value.all
        old = SimpleNamespace(
            source_line_key="factory-line", sales_sku="ITEM", packs=2, line_type="physical"
        )
        order = SimpleNamespace(id=1, stock_revision_no=1)
        lines, _, _ = normalize_lines(
            [{"id": "merchant-line", "skuCode": "ITEM", "goodCount": 2}]
        )
        found.return_value = [old]
        self.assertEqual(
            legacy_line_keys(connection, tables, order, lines), {"merchant-line": "factory-line"}
        )
        found.return_value = [
            old,
            SimpleNamespace(**{**vars(old), "source_line_key": "factory-line-2"}),
        ]
        duplicate_lines, _, _ = normalize_lines([
            {"id": "merchant-line", "skuCode": "ITEM", "goodCount": 2},
            {"id": "merchant-line-2", "skuCode": "ITEM", "goodCount": 2},
        ])
        self.assertIsNone(legacy_line_keys(connection, tables, order, duplicate_lines))


class TestMerchant(FifoFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.key = Fernet.generate_key().decode()

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"FIFO_MERCHANT_KEY": self.key})
        env.start()
        self.addCleanup(env.stop)
        self.tables = app.state.tables
        self.prefix = secrets.token_hex(3)
        self.admin = self.workspace_browser(
            "boss-" + self.prefix,
            [
                (
                    [
                        "settings.manage_access",
                        "audit.read",
                        "settings.warehouse_policy.manage",
                        "inventory.read",
                        "catalog.read",
                        "sales.orders.read",
                    ],
                    [],
                )
            ],
        )
        self.password = secrets.token_urlsafe(18)
        self.token_fake = secrets.token_urlsafe(25)
        with patch("fifo_app.merchant_accounts.login", return_value=self.token_fake):
            self.wang = self.user(
                "wang", [1], username=self.prefix, password=secrets.token_urlsafe(21)
            )
        self.account = int(self.wang["merchant"]["account_id"])
        self.li = self.user("li", [2], account_id=self.account)

    def user(self, name, stores, **merchant):
        response = self.admin.post(
            "/api/v1/admin/users",
            json={
                "login_name": name + self.prefix,
                "display_name": name,
                "password": self.password,
                "merchant": {
                    "profile": "staff",
                    "store_ids": stores,
                    "link_store_ids": stores,
                    **merchant,
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn(self.token_fake, response.text)
        profile = response.json()
        self.addCleanup(self.remove_user_memberships, profile["id"])
        return profile

    def remove_user_memberships(self, user_id):
        member = self.tables["merchant_user"]
        with self.engine.begin() as conn:
            conn.execute(member.delete().where(member.c.user_id == int(user_id)))

    def seed_independent_store_role(self, profile, stores):
        # Represent a user_role_store grant created independently of merchant onboarding.
        role, assignment, scoped = (
            self.tables[name] for name in ("role", "user_role", "user_role_store")
        )
        with self.engine.begin() as conn:
            binding = conn.execute(assignment.insert().values(
                user_id=int(profile["id"]),
                role_id=select(role.c.id).where(role.c.code == "_merchant_stores").scalar_subquery(),
                store_scope="selected",
            )).lastrowid
            conn.execute(scoped.insert(), [
                {"user_role_id": binding, "store_id": store} for store in stores
            ])

    def browser(self, name):
        client = httpx.Client(base_url=self.base, headers={"Origin": self.base})
        self.addCleanup(client.close)
        r = client.post(
            "/api/v1/auth/login",
            json={"login_name": name + self.prefix, "password": self.password},
        )
        self.assertEqual(r.status_code, 204, r.text)
        return client

    def sync(self, payload):
        return write_transaction(
            self.engine,
            lambda conn: observe(
                conn, self.tables, self.account, payload, 1, "merchant-test"
            ),
        )

    def enable_opening(self):
        def set_phase(enabled):
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE business_settings"
                        " SET require_opening=:enabled, opening_completed_at=NULL"
                    ),
                    {"enabled": enabled},
                )

        set_phase(True)
        self.addCleanup(set_phase, False)

    def post_opening(self, sku, quantity, writer):
        path = "/api/v1/inventory/opening/"
        body = {"rows": [{"sku": sku, "quantity": str(quantity)}]}
        preview = writer.post(path + "preview", json=body)
        preview.raise_for_status()
        body["preview"] = preview.json()["preview"]
        result = writer.post(path + "confirm", json=body)
        self.assertEqual(result.status_code, 200, result.text)
        return body

    def stock_summary(self, sku):
        response = self.admin.get(
            "/api/v1/products", params={"view": "stock", "search": sku}
        )
        response.raise_for_status()
        summary = response.json()["summary"]
        return int(summary["book_qty"]), int(summary["refund_qty"])

    def merchant_worker(self, account_id=None):
        client = MerchantClient(self.engine, self.tables, account_id or self.account, None)
        worker = JingzhiWorker(
            self.engine, self.tables, client, JingzhiSettings(), "fifo-test"
        )
        worker.activation = datetime(2026, 12, 1)
        return worker

    def pull(self, worker, *records):
        worker.client.orders = Mock(return_value=records)
        result = worker.run(
            "orders", (datetime(2026, 12, 2), datetime(2026, 12, 2, 23, 59, 59))
        )
        self.assertIsNone(result.error)
        return result

    def pending_keys(self):
        with self.engine.connect() as conn:
            return set(
                conn.scalars(
                    text(
                        "SELECT i.object_key FROM sync_issue i JOIN sync_run r ON r.id=i.run_id "
                        "JOIN sync_checkpoint c ON c.id=r.checkpoint_id WHERE c.source_account_id=:a AND i.state='pending'"
                    ),
                    {"a": self.account},
                )
            )

    def independent_account(self, shops):
        password = secrets.token_urlsafe(20)
        with patch("fifo_app.merchant_accounts.login", return_value=self.token_fake):
            response = self.admin.post("/api/v1/admin/merchant-accounts", json={
                "username": "source-" + self.prefix,
                "password": password,
                "shops": shops,
            })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn(password, response.text)
        self.assertNotIn(self.token_fake, response.text)
        return response.json()

    def onboarding_account(self, suffix, users=()):
        with patch("fifo_app.merchant_accounts.login", return_value=self.token_fake):
            response = self.admin.post("/api/v1/admin/merchant-accounts", json={
                "username": f"{suffix}-{self.prefix}", "password": secrets.token_urlsafe(24),
                "user_ids": list(users),
            })
        self.assertEqual(response.status_code, 201, response.text)
        account = response.json()

        def remove_fixture_members():
            member = self.tables["merchant_user"]
            with self.engine.begin() as conn:
                conn.execute(member.delete().where(member.c.account_id == int(account["id"])))

        self.addCleanup(remove_fixture_members)
        return account

    def account_config(self, account):
        rows = self.admin.get("/api/v1/admin/merchant-accounts").raise_for_status().json()["items"]
        return next(row for row in rows if row["id"] == str(account))

    def edit_account(self, account, **fields):
        current = self.account_config(account)
        return self.admin.put(f"/api/v1/admin/merchant-accounts/{account}",
                              json={"revision": current["revision"], **fields})

    def test_onboarding_discovers_first_shop_and_reuses_verified_second_source(self):
        first = self.onboarding_account("first")
        a = self.merchant_worker(int(first["id"]))
        self.assertEqual(self.pull(a).read_count, 0)
        current = self.account_config(first["id"])
        self.assertEqual(current["store_ids"], [])
        self.assertIsNotNone(current["sync"]["orders"]["finished_at"])
        self.assertIsNone(current["sync"]["orders"]["completed_until"])

        uid, sku, order = (f"{name}-{self.prefix}" for name in ("SHOP", "SKU", "ORDER"))
        packed = sample(order, sku, shop=uid, qty=2)
        packed["goodDtoList"][0]["shopUid"] = packed["orderDto"].pop("shopUid")
        packed["orderDto"].pop("shopSource")
        self.assertEqual(self.pull(a, packed).outcomes["sku_unmapped"], 1)
        self.assertEqual(self.pull(a, packed).applied_count, 0)
        sid, = self.account_config(first["id"])["store_ids"]
        with self.engine.connect() as conn:
            row = conn.execute(select(self.tables["store"]).where(self.tables["store"].c.id == int(sid))).one()
            self.assertEqual((row.platform, row.name), ("jingzhi_pending", uid))

        product = self.seed_product(sku, stores=(int(sid),))
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 10, "1"))
        self.assertEqual(self.pull(a, packed).applied_count, 1)
        self.assertEqual(self.stock_summary(sku), (8, 0))
        movement = self.tables["stock_movement"]
        movements = select(movement.c.id).where(movement.c.product_id == product).order_by(movement.c.id)
        with self.engine.connect() as conn:
            posted_movements = conn.scalars(movements).all()

        packed["orderDto"].update(shopType="TIKTOK", shopName="原店铺名称")
        self.assertEqual(self.pull(a, packed).applied_count, 0)
        self.assertEqual(self.pull(a, packed).applied_count, 0)
        self.assertEqual(self.account_config(first["id"])["store_ids"], [sid])
        self.assertEqual(self.stock_summary(sku), (8, 0))
        second = self.onboarding_account("second")
        b = self.merchant_worker(int(second["id"]))
        incomplete = sample(order, sku, shop=uid, qty=2)
        incomplete["orderDto"].pop("shopSource")
        self.assertEqual(self.pull(b, incomplete).outcomes["merchant_shop_overlap_unverified"], 1)
        self.assertEqual(self.account_config(second["id"])["store_ids"], [])
        self.assertEqual(self.pull(b, packed).applied_count, 0)
        self.assertEqual(self.account_config(second["id"])["store_ids"], [sid])
        refunded = sample(order, sku, shop=uid, qty=2, refund=2, day=6)
        refunded["orderDto"]["shopSource"] = "tiktok"
        refunded["goodDtoList"][0]["shopSource"] = "TIKTOK"
        self.pull(b, refunded)
        self.pull(a, refunded)
        self.assertEqual(self.stock_summary(sku), (8, 2))
        with self.engine.connect() as conn:
            row = conn.execute(select(self.tables["store"]).where(self.tables["store"].c.id == int(sid))).one()
            self.assertEqual((row.platform, row.name), ("TIKTOK", "原店铺名称"))
            self.assertEqual(conn.scalars(movements).all(), posted_movements)
            history = self.tables["merchant_shop_identity"]
            observed = conn.execute(select(history.c.platform, history.c.store_id).where(
                history.c.account_id == int(first["id"]), history.c.source_shop_uid == uid,
            )).all()
            self.assertCountEqual(observed, [("jingzhi_pending", int(sid)), ("TIKTOK", int(sid))])
        self.edit_account(second["id"], shops=[]).raise_for_status()
        self.assertEqual(self.pull(b, refunded).outcomes["merchant_shop_reassignment_conflict"], 1)
        self.assertEqual(self.account_config(second["id"])["store_ids"], [])
        self.assertEqual(self.stock_summary(sku), (8, 2))

    def test_onboarding_concurrent_first_sources_use_one_store(self):
        accounts = [self.onboarding_account(suffix) for suffix in ("parallel-a", "parallel-b")]
        workers = [self.merchant_worker(int(account["id"])) for account in accounts]
        uid = "parallel-shop-" + self.prefix
        payload = sample("parallel-order", "SKU-" + uid, shop=uid)
        payload["orderDto"].pop("shopSource")
        payload["orderDto"]["shopType"] = "TIKTOK"
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda worker: self.pull(worker, payload), workers))
        first, second = [self.account_config(account["id"])["store_ids"] for account in accounts]
        self.assertEqual(first, second)
        self.assertEqual(len(first), 1)
        self.assertEqual(sum(result.applied_count for result in results), 0)
        with self.engine.connect() as conn:
            store = self.tables["store"]
            self.assertEqual(conn.execute(select(store.c.id, store.c.platform).where(
                store.c.external_store_id == uid,
            )).all(), [(int(first[0]), "TIKTOK")])
            order = self.tables["merchant_order"]
            self.assertEqual(len(conn.execute(select(order.c.order_id).where(order.c.store_id == int(first[0]))).all()), 1)

    def test_onboarding_conflicting_first_shop_ids_do_not_create_two_shops(self):
        accounts = [self.onboarding_account(suffix) for suffix in ("uid-a", "uid-b")]
        workers = [self.merchant_worker(int(account["id"])) for account in accounts]
        number = "shared-source-" + self.prefix
        payloads = [sample(number, "SKU-" + self.prefix, shop=f"{tag}-{self.prefix}") for tag in ("old", "new")]
        for payload in payloads:
            payload["orderDto"]["id"] = number
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda worker, row: self.pull(worker, row), workers, payloads))
        self.assertEqual(sum(row.outcomes["merchant_shop_overlap_unverified"] for row in results), 1)
        self.assertEqual(sum(len(self.account_config(row["id"])["store_ids"]) for row in accounts), 1)
        with self.engine.connect() as conn:
            store, order = (self.tables[name] for name in ("store", "merchant_order"))
            self.assertEqual(len(conn.scalars(select(store.c.id).where(store.c.external_store_id.in_(
                [row["orderDto"]["shopUid"] for row in payloads]
            ))).all()), 1)
            self.assertEqual(len(conn.scalars(select(order.c.store_id).where(order.c.order_no == number)).all()), 1)

    def test_onboarding_does_not_attach_to_old_shop_by_number_alone(self):
        uid = "old-shop-" + self.prefix
        old_shop = self.seed_cny_store(uid)
        sku = "OLD-SHOP-" + self.prefix
        self.seed_product(sku, stores=(old_shop,))
        old_user = self.workspace_browser("old-shop-user-" + self.prefix, [
            (["sales.orders.read"], [old_shop])
        ])
        account = self.onboarding_account("suspect-shop")
        worker = self.merchant_worker(int(account["id"]))
        payload = sample("new-shop-order-" + self.prefix, sku, shop=uid, refund=2)
        payload["orderDto"].pop("shopSource")
        self.assertEqual(self.pull(worker, payload).outcomes["merchant_shop_overlap_unverified"], 1)
        payload["orderDto"]["shopSource"] = "other-platform"
        self.assertEqual(self.pull(worker, payload).outcomes["merchant_shop_overlap_unverified"], 1)
        self.assertEqual(self.account_config(account["id"])["store_ids"], [])
        self.assertEqual(old_user.get(f"/api/v1/stores/{old_shop}/orders").raise_for_status().json()["items"], [])
        self.assertEqual(self.stock_summary(sku), (0, 0))

    def test_legacy_bindings_revoke_account_grants_and_keep_independent_roles(self):
        staff, manager = self.wang, self.user("legacy-admin", [1], account_id=self.account, profile="admin")
        self.seed_independent_store_role(staff, [2])
        browser, admin_browser = self.browser("wang"), self.browser("legacy-admin")
        store_a, store_b = (f"/api/v1/stores/{key}/orders" for key in (1, 2))
        self.assertEqual(browser.get(store_a).status_code, 200)
        self.assertEqual(browser.get(store_b).status_code, 200)
        self.assertEqual(admin_browser.get(store_b).status_code, 200)
        self.assertEqual(admin_browser.get("/api/v1/workspace/audit-logs").status_code, 200)
        self.edit_account(self.account, user_ids=[self.li["id"]]).raise_for_status()
        self.assertEqual(browser.get(store_a).status_code, 403)
        self.assertEqual(browser.get(store_b).status_code, 200)
        self.assertEqual(admin_browser.get(store_b).status_code, 403)
        self.assertEqual(admin_browser.get("/api/v1/workspace/audit-logs").status_code, 403)
        self.edit_account(self.account, user_ids=[self.li["id"], staff["id"], manager["id"]]).raise_for_status()
        self.assertEqual(browser.get(store_a).status_code, 403)
        self.assertEqual(admin_browser.get(store_b).status_code, 403)
        self.assertEqual(self.account_config(self.account)["store_ids"], ["1", "2"])

    def test_onboarding_store_grants_revoke_only_the_selected_source(self):
        roles = self.admin.get("/api/v1/admin/access-options").raise_for_status().json()["roles"]
        stock_role = next(row["id"] for row in roles if row["code"] == "_merchant_stock")
        staff_role = [{"role_id": stock_role, "store_scope": "all", "store_ids": []}]
        user = self.admin.post("/api/v1/admin/users", json={
            "login_name": "new-wang" + self.prefix, "display_name": "新同事",
            "password": self.password, "roles": staff_role,
        }).raise_for_status().json()
        uid = user["id"]
        a = self.onboarding_account("grant-a", (uid,))
        b = self.onboarding_account("grant-b", (uid,))
        b_worker = self.merchant_worker(int(b["id"]))
        a_worker = self.merchant_worker(int(a["id"]))
        shops = [f"grant-{name}-{self.prefix}" for name in ("a", "b", "c")]
        ids = [self.seed_cny_store(name) for name in shops]
        sku = "GRANTS-" + self.prefix
        self.seed_product(sku, stores=tuple(ids))
        for index, (shop, count) in enumerate(zip(shops, (2, 1, 4), strict=True)):
            payload = sample(f"grant-order-{index}", sku, shop=shop, qty=count, refund=2)
            self.pull(a_worker if index < 2 else b_worker, payload)
            if index == 1:
                self.pull(b_worker, payload)

        client = self.browser("new-wang")
        list_path = "/api/v1/workspace/orders"
        store_path = f"/api/v1/stores/{ids[0]}/orders"
        self.assertEqual(client.get(store_path).status_code, 403)
        invalid = self.edit_account(a["id"], store_assignments=[{"store_id": ids[2], "user_ids": [uid]}])
        self.assertEqual(invalid.status_code, 422)
        invalid = self.edit_account(a["id"], store_assignments=[
            {"store_id": ids[0], "user_ids": [self.li["id"]]}
        ])
        self.assertEqual(invalid.json()["code"], "merchant_grant_requires_member")
        for account, assigned in [(a, ids[:2]), (b, ids[1:])]:
            self.edit_account(account["id"], store_assignments=[
                {"store_id": store, "user_ids": [uid]} for store in assigned
            ]).raise_for_status()

        def scoped_refunds():
            data = client.get("/api/v1/products", params={"view": "stock", "search": sku}).raise_for_status().json()
            return int(data["summary"]["refund_qty"])

        self.assertEqual(scoped_refunds(), 7)
        self.assertEqual(len(client.get(list_path).raise_for_status().json()["items"]), 3)
        user_path = f"/api/v1/admin/users/{uid}"
        user_before = self.admin.get(user_path).raise_for_status().json()
        self.assertEqual(len(user_before["merchant_memberships"]), 2)
        self.admin.put(user_path, json={"revision": user_before["revision"], "display_name": "小王",
                                       "locale": "zh-CN", "roles": staff_role}).raise_for_status()
        self.assertEqual(scoped_refunds(), 7)

        with patch("fifo_app.merchant_access.audit", side_effect=BusinessError("test_audit_failure")):
            self.assertEqual(self.edit_account(a["id"], user_ids=[]).status_code, 409)
        self.assertEqual(scoped_refunds(), 7)
        old_revision = self.account_config(a["id"])["revision"]
        self.edit_account(a["id"], user_ids=[]).raise_for_status()
        stale = self.admin.put(f"/api/v1/admin/merchant-accounts/{a['id']}",
                               json={"revision": old_revision, "user_ids": [uid]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(client.get(store_path).status_code, 403)
        self.assertEqual(scoped_refunds(), 5)
        self.edit_account(a["id"], user_ids=[uid]).raise_for_status()
        self.assertEqual(scoped_refunds(), 5)
        self.assertEqual(self.account_config(a["id"])["store_ids"], list(map(str, ids[:2])))
        self.assertEqual(self.stock_summary(sku), (-7, 7))

    def test_onboarding_older_shop_retry_transfers_to_sku_retry(self):
        uid = "older-" + self.prefix
        original = self.onboarding_account("older-original")
        a = self.merchant_worker(int(original["id"]))
        self.pull(a, sample("first", "ITEM", shop=uid, status=10, process=40))
        sid, = self.account_config(original["id"])["store_ids"]
        second = self.onboarding_account("older-retry")
        b = self.merchant_worker(int(second["id"]))
        sku = "OLDER-" + self.prefix
        payload = sample("older-delayed", sku, shop=uid, qty=1)
        payload["orderDto"].pop("shopSource")
        self.assertEqual(self.pull(b, payload).outcomes["merchant_shop_overlap_unverified"], 1)
        b.client.orders = Mock(return_value=[])
        self.assertEqual(b.run(SKU_RETRY).error, "merchant_recheck_missing")
        self.edit_account(second["id"], shop_link={"store_id": sid}).raise_for_status()
        path = "/api/v1/workspace/merchant-order-reviews"
        issue = next(row for row in self.admin.get(path).raise_for_status().json()["items"]
                     if row["order_no"] == "older-delayed")
        detail = f"{path}/{issue['id']}"
        revision = self.admin.get(detail).raise_for_status().json()["revision"]
        result = self.admin.post(detail + "/resolve", json={
            "revision": revision, "decision": "retry", "reason": "verified source shop",
        }).raise_for_status().json()
        self.assertTrue(result["queued"])
        payload["orderDto"]["shopSource"] = "demo"
        payload["orderDto"]["id"] = "now-has-source-id-" + self.prefix
        b.client.orders = Mock(return_value=[payload])
        result = b.run(SKU_RETRY)
        self.assertIsNone(result.error)
        self.assertEqual(result.outcomes["sku_unmapped"], 1)
        self.assertEqual(self.admin.get(detail).raise_for_status().json()["resolution"], "source_verified")
        self.seed_product(sku, stores=(int(sid),))
        self.assertEqual(b.run(SKU_RETRY).applied_count, 1)
        self.assertEqual(self.pull(b, payload).applied_count, 0)
        self.assertEqual(self.stock_summary(sku), (-1, 0))

    def test_onboarding_retry_reads_past_reviews_without_valid_payment_time(self):
        uid = "retry-batch-" + self.prefix
        store_id = self.seed_cny_store(uid)
        account = self.onboarding_account("retry-batch")
        worker = self.merchant_worker(int(account["id"]))
        sku = "RETRY-BATCH-" + self.prefix
        self.seed_product(sku, stores=(store_id,))
        blocked = [sample(f"{uid}-{index}", sku, shop=uid) for index in range(24)]
        for index, payload in enumerate(blocked):
            payload["orderDto"].pop("shopSource")
            payload["orderDto"]["payTime"] = "invalid-time" if index % 2 else None
        paid = sample(f"{uid}-paid", sku, shop=uid, qty=1)
        paid["orderDto"].pop("shopSource")
        self.assertEqual(self.pull(worker, *blocked, paid).outcomes["merchant_shop_overlap_unverified"], 25)
        self.edit_account(account["id"], shop_link={"store_id": store_id}).raise_for_status()
        worker.client.orders = Mock(return_value=[*blocked, paid])
        result = worker.run(SKU_RETRY)
        self.assertIsNone(result.error)
        self.assertEqual((result.read_count, result.applied_count), (1, 1))
        self.assertEqual(self.stock_summary(sku), (-1, 0))
        self.assertIsNone(worker.run(SKU_RETRY))

    def test_onboarding_reviewed_split_with_unmapped_sku_can_retry(self):
        sku = "SPLIT-ORIGINAL-" + self.prefix
        self.seed_product(sku)
        original = sample("split-original-" + self.prefix, sku, qty=1)
        self.assertEqual(self.sync(original)[0], "posted")
        second = self.independent_account([{"store_id": 1}])
        worker = self.merchant_worker(int(second["id"]))
        missing = "SPLIT-NEW-" + self.prefix
        split = sample("split-delayed-" + self.prefix, missing, qty=1)
        split["orderDto"]["shopOrderNo"] = original["orderDto"]["shopOrderNo"]
        self.assertEqual(self.pull(worker, split).outcomes["merchant_order_source_review"], 1)
        path = "/api/v1/workspace/merchant-order-reviews"
        case = next(row for row in self.admin.get(path).raise_for_status().json()["items"]
                    if row["order_no"] == split["orderDto"]["orderNo"])
        detail = f"{path}/{case['id']}"
        revision = self.admin.get(detail).raise_for_status().json()["revision"]
        self.admin.post(detail + "/resolve", json={
            "revision": revision, "decision": "independent", "reason": "verified separate dispatch",
        }).raise_for_status()
        self.seed_product(missing)
        worker.client.orders = Mock(return_value=[split])
        self.assertEqual(worker.run(SKU_RETRY).applied_count, 1)
        self.assertEqual(self.pull(worker, split).applied_count, 0)
        self.assertEqual(self.stock_summary(missing), (-1, 0))

    def test_sources_and_personnel_are_independent_for_unassigned_and_shared_shops(self):
        store_id = self.seed_cny_store("ownerless-" + self.prefix)
        external = "source-shop-" + self.prefix
        account = self.independent_account([{"store_id": 1}, {"store_id": store_id, "source_shop_uid": external}])
        self.account = int(account["id"])
        sku = "OWNERLESS-" + self.prefix
        product = self.seed_product(sku, stores=(store_id,))
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        self.assertEqual(self.sync(sample("OWNERLESS", sku, status=10, process=30, shop=external, qty=1))[0], "pending")
        self.balance(product, 30, 30)
        self.assertEqual(self.sync(sample("OWNERLESS", sku, shop=external, qty=1, day=5))[0], "posted")
        self.sync(sample("OWNERLESS", sku, shop=external, qty=1, refund=2, day=6))
        self.assertEqual(self.stock_summary(sku), (29, 1))
        self.assertEqual(self.browser("wang").get(f"/api/v1/stores/{store_id}/orders").status_code, 403)
        roles = {role["code"]: role["id"] for role in self.admin.get("/api/v1/admin/access-options").json()["roles"]}
        response = self.admin.post("/api/v1/admin/users", json={
            "login_name": "shared" + self.prefix, "display_name": "Shared", "password": self.password,
            "roles": [{"role_id": roles["_merchant_stock"], "store_scope": "all", "store_ids": []},
                      {"role_id": roles["_merchant_stores"], "store_scope": "selected", "store_ids": [1, 2, store_id]}],
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn("merchant", response.json())
        shared = self.browser("shared")
        self.assertEqual(len(shared.get(f"/api/v1/stores/{store_id}/orders").json()["items"]), 1)
        updated = self.admin.put(f"/api/v1/admin/merchant-accounts/{account['id']}", json={
            "revision": account["revision"], "active": False, "shops": account["shops"],
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertFalse(updated.json()["active"])
        self.assertEqual(shared.get(f"/api/v1/stores/{store_id}/orders").status_code, 200)
        stale = self.admin.put(f"/api/v1/admin/merchant-accounts/{account['id']}", json={
            "revision": account["revision"], "active": True, "shops": account["shops"],
        })
        self.assertEqual(stale.status_code, 409)

    def test_cross_account_order_review_is_store_scoped_and_posts_once(self):
        sku = "DUAL-" + self.prefix
        product = self.seed_product(sku)
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        original = sample("DUAL-ORIGINAL", sku, qty=1)
        original["orderDto"]["id"] = "original-source"
        self.assertEqual(self.sync(original)[0], "posted")
        a = int(self.wang["merchant"]["account_id"])
        self.account = int(self.independent_account([{"store_id": 1}])["id"])
        other = sample("DUAL-MIRROR", sku, refund=2, day=6, qty=1)
        other["orderDto"].update(shopOrderNo="ref-DUAL-ORIGINAL", id="other-source", buyerName="private-sample")
        other["goodDtoList"][0]["id"] = "other-line"
        self.assertEqual(self.pull(self.merchant_worker(), other).outcomes["merchant_order_source_review"], 1)
        self.assertEqual(self.stock_summary(sku), (29, 0))
        path = "/api/v1/workspace/merchant-order-reviews"
        wang, li = self.browser("wang"), self.browser("li")
        visible = wang.get(path).json()["items"]
        self.assertEqual(len(visible), 1)
        self.assertEqual(li.get(path).json()["items"], [])
        detail = f"{path}/{visible[0]['id']}"
        self.assertEqual(li.get(detail).status_code, 404)
        case = wang.get(detail)
        case.raise_for_status()
        payload = {"revision": case.json()["revision"], "decision": "same_order",
                   "target_order_no": "DUAL-ORIGINAL", "reason": "same shipment"}
        self.assertEqual(li.post(detail + "/resolve", json=payload).status_code, 404)
        self.assertNotIn("private-sample", case.text)
        with ThreadPoolExecutor(2) as pool:
            resolved = list(pool.map(lambda client: client.post(detail + "/resolve", json=payload), (self.admin, wang)))
        for result in resolved:
            self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.stock_summary(sku), (29, 1))
        self.assertEqual(self.pull(self.merchant_worker(), other).applied_count, 0)
        original_refund = sample("DUAL-ORIGINAL", sku, refund=2, day=7, qty=1)
        original_refund["orderDto"]["id"] = "original-source"
        write_transaction(self.engine, lambda conn: observe(conn, self.tables, a, original_refund, 1, "refund-replay"))
        self.assertEqual(self.stock_summary(sku), (29, 1))
        shared = sample("DUAL-PARALLEL", sku, day=5, qty=1)

        def observe_as(account_id):
            return write_transaction(self.engine, lambda conn: observe(conn, self.tables, account_id, shared, 1, "parallel"))[0]

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(observe_as, (a, self.account))), ["posted", "duplicate"])
        self.assertEqual(self.stock_summary(sku), (28, 1))
        split = sample("DUAL-SPLIT", sku, day=6, qty=2)
        split["orderDto"]["shopOrderNo"] = "ref-DUAL-ORIGINAL"
        self.assertEqual(self.pull(self.merchant_worker(), split).outcomes["merchant_order_source_review"], 1)
        item = wang.get(path).json()["items"][0]
        split_detail = wang.get(f"{path}/{item['id']}").json()
        result = wang.post(f"{path}/{item['id']}/resolve", json={
            "revision": split_detail["revision"], "decision": "independent", "reason": "verified separate dispatch",
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.pull(self.merchant_worker(), split).applied_count, 0)
        self.assertEqual(self.stock_summary(sku), (26, 1))
        no_platform = sample("DUAL-NO-PLATFORM", sku)
        no_platform["orderDto"].pop("shopOrderNo")
        self.assertEqual(self.pull(self.merchant_worker(), no_platform).outcomes["merchant_order_source_review"], 1)
        self.assertEqual(self.stock_summary(sku), (26, 1))

    def test_active_alias_can_finish_a_pending_order_after_original_account_is_disabled(self):
        sku = "RESUME-" + self.prefix
        product = self.seed_product(sku)
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        original_id = self.account
        pending = sample("RESUME", sku, status=10, process=30, qty=1)
        self.sync(pending)
        sale = self.tables["sales_order"]
        source = self.tables["source_account"]
        with self.engine.begin() as conn:
            existing = conn.scalar(select(sale.c.id).where(sale.c.source_account_id == original_id, sale.c.external_order_no == "RESUME"))
            conn.execute(source.update().where(source.c.id == original_id).values(active=False))
        self.account = int(self.independent_account([{"store_id": 1}])["id"])
        self.assertEqual(self.sync(sample("RESUME", sku, day=5, qty=1))[0], "posted")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(select(sale.c.id, sale.c.source_account_id)
                .where(sale.c.external_order_no == "RESUME")).one(), (existing, original_id))
        self.balance(product, 29, 29)

    def test_other_source_matches_old_order_missing_platform_number_before_posting(self):
        shop = "old-parent-" + self.prefix
        store_id = self.seed_cny_store(shop)
        self.user("first-source", [store_id], account_id=self.account)
        sku = "OLD-PARENT-" + self.prefix
        product = self.seed_product(sku, stores=(store_id,))
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        original = sample("OLD-PARENT-A", sku, refund=2, shop=shop, qty=1)
        original["orderDto"].pop("shopOrderNo")
        original["orderDto"]["id"] = "old-source-id"
        self.assertEqual(self.sync(original)[0], "posted")
        self.account = int(self.independent_account([{"store_id": store_id}])["id"])
        mirror = sample("OLD-PARENT-B", sku, refund=2, day=6, shop=shop, qty=1)
        mirror["orderDto"]["id"] = "second-source-id"
        self.assertEqual(self.pull(self.merchant_worker(), mirror).outcomes["merchant_order_source_review"], 1)
        self.assertEqual(self.stock_summary(sku), (29, 1))

        path = "/api/v1/workspace/merchant-order-reviews"
        item = self.admin.get(path, params={"store_id": store_id}).raise_for_status().json()["items"][0]
        detail = self.admin.get(f"{path}/{item['id']}").raise_for_status().json()
        self.assertEqual([x["order_no"] for x in detail["candidates"]], ["OLD-PARENT-A"])
        self.admin.post(f"{path}/{item['id']}/resolve", json={
            "revision": detail["revision"], "decision": "same_order", "target_order_no": "OLD-PARENT-A",
            "reason": "verified original shipment and payment",
        }).raise_for_status()
        self.assertEqual(self.pull(self.merchant_worker(), mirror).applied_count, 0)
        self.assertEqual(self.stock_summary(sku), (29, 1))

        unique = sample("OTHER-ACCOUNT-ONLY", sku, shop=shop, qty=1)
        unique["orderDto"]["payTime"] = "2026-12-02 11:00:00"
        self.assertEqual(self.pull(self.merchant_worker(), unique).applied_count, 1)
        self.assertEqual(self.stock_summary(sku), (28, 1))

    def test_used_source_shop_cannot_move_after_disabling_or_observing_an_alias(self):
        first = self.seed_cny_store("original-" + self.prefix)
        second = self.seed_cny_store("destination-" + self.prefix)
        original_uid, alternate_uid = "remote-first-" + self.prefix, "remote-alias-" + self.prefix
        account = self.independent_account([{"store_id": first, "source_shop_uid": original_uid}])
        self.account = int(account["id"])
        sku = "REMAP-" + self.prefix
        product = self.seed_product(sku, stores=(first, second))
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        payload = sample("ROUTE-ORIGINAL", sku, refund=2, shop=original_uid, qty=1)
        payload["orderDto"]["id"] = "stable-source-id"
        self.assertEqual(self.sync(payload)[0], "posted")
        path = f"/api/v1/admin/merchant-accounts/{account['id']}"

        def update(revision, *shops):
            return self.admin.put(path, json={"revision": revision, "shops": [
                {"store_id": store_id, "source_shop_uid": uid} for store_id, uid in shops
            ]})

        moved = update(account["revision"], (second, original_uid))
        self.assertEqual((moved.status_code, moved.json()["code"]), (409, "merchant_shop_reassignment_conflict"))
        alternate = update(account["revision"], (first, alternate_uid)).raise_for_status().json()
        payload["orderDto"]["shopUid"] = alternate_uid
        self.assertEqual(self.sync(payload)[0], "duplicate")
        stopped = update(alternate["revision"]).raise_for_status().json()
        for uid in (original_uid, alternate_uid):
            moved = update(stopped["revision"], (second, uid))
            self.assertEqual((moved.status_code, moved.json()["code"]), (409, "merchant_shop_reassignment_conflict"))
        self.assertEqual(self.stock_summary(sku), (29, 1))

    def test_refund_review_requires_matching_original_lines_before_stock_posting(self):
        shop = "closed-source-" + self.prefix
        store_id = self.seed_cny_store(shop)
        self.user("refund-owner", [store_id], account_id=self.account)
        sku = "CLOSED-CROSS-" + self.prefix
        self.seed_product(sku, stores=(store_id,))
        original = sample("CLOSED-FIRST", sku, status=50, process=0, refund=2, shop=shop, qty=1)
        self.sync(original)
        self.assertEqual(self.stock_summary(sku), (0, 1))
        self.account = int(self.independent_account([{"store_id": store_id}])["id"])
        mirror = sample("CLOSED-SECOND", sku, status=50, process=0, refund=2, shop=shop, qty=1, day=6)
        mirror["orderDto"]["shopOrderNo"] = "ref-CLOSED-FIRST"
        mirror["goodDtoList"].append({**mirror["goodDtoList"][0], "id": "repeat-description"})
        self.assertEqual(self.pull(self.merchant_worker(), mirror).outcomes["merchant_order_source_review"], 1)
        path = "/api/v1/workspace/merchant-order-reviews"
        row = self.admin.get(path, params={"store_id": store_id}).raise_for_status().json()["items"][0]
        detail_path = f"{path}/{row['id']}"

        def merge():
            revision = self.admin.get(detail_path).raise_for_status().json()["revision"]
            return self.admin.post(detail_path + "/resolve", json={
                "revision": revision, "decision": "same_order", "target_order_no": "CLOSED-FIRST", "reason": "verify refund lines",
            })

        refused = merge()
        self.assertEqual((refused.status_code, refused.json()["code"]), (409, "merchant_refund_identity_conflict"))
        self.assertEqual(self.stock_summary(sku), (0, 1))
        mirror["goodDtoList"] = [dict(mirror["goodDtoList"][0], id="alternate-line-key")]
        self.pull(self.merchant_worker(), mirror)
        merge().raise_for_status()
        self.assertEqual(self.pull(self.merchant_worker(), mirror).applied_count, 0)
        self.assertEqual(self.stock_summary(sku), (0, 1))

    def test_successful_source_mapping_closes_existing_review_for_its_store(self):
        shop = "mapped-after-" + self.prefix
        store_id = self.seed_cny_store(shop)
        account = self.independent_account([])
        self.account = int(account["id"])
        sku = "MAPPED-AFTER-" + self.prefix
        product = self.seed_product(sku, stores=(store_id,))
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 30, "1"))
        order_no = "MAPPED-" + self.prefix
        payload = sample(order_no, sku, shop=shop, qty=1)
        self.assertEqual(self.pull(self.merchant_worker(), payload).outcomes["shop_unmapped"], 1)
        path = "/api/v1/workspace/merchant-order-reviews"
        review = next(row for row in self.admin.get(path).raise_for_status().json()["items"] if row["order_no"] == order_no)
        self.assertIsNone(review["store_id"])
        self.admin.put(f"/api/v1/admin/merchant-accounts/{account['id']}", json={
            "revision": account["revision"], "shops": [{"store_id": store_id}],
        }).raise_for_status()
        self.user("mapped-owner", [store_id], account_id=self.account)
        self.assertEqual(self.pull(self.merchant_worker(), payload).applied_count, 1)
        self.assertEqual(self.pull(self.merchant_worker(), payload).applied_count, 0)
        self.assertEqual(self.stock_summary(sku), (29, 0))
        owner = self.browser("mapped-owner")
        self.assertEqual(owner.get(path, params={"store_id": store_id}).raise_for_status().json()["items"], [])
        resolved = owner.get(path, params={"status": "resolved", "store_id": store_id}).raise_for_status().json()["items"]
        self.assertEqual([(row["id"], row["resolution"]) for row in resolved], [(review["id"], "source_verified")])
        self.assertEqual(self.browser("wang").get(f"{path}/{review['id']}").status_code, 404)

    def test_source_migration_backfills_orders_without_rewriting_stock_or_roles(self):
        sku = "MIGRATE-" + self.prefix
        product = self.seed_product(sku)
        payload = sample("MIGRATE-ORDER", sku, qty=1)
        payload["orderDto"]["id"] = "migration-source"
        self.assertEqual(self.sync(payload)[0], "posted")
        second = int(self.independent_account([{"store_id": 1}])["id"])
        mirror = sample("MIGRATE-MIRROR", sku, refund=2, day=6, qty=1)
        self.assertEqual(write_transaction(self.engine, lambda conn: observe(conn, self.tables, second, mirror, 1, "migration-fixture"))[0], "posted")
        sale, movement = (self.tables[name] for name in ("sales_order", "stock_movement"))
        assignment = self.tables["user_role_store"]
        member = self.tables["merchant_user"]
        refunds = self.tables["merchant_refund_item"]
        self.seed_independent_store_role(self.wang, [1])
        self.seed_independent_store_role(self.li, [2])
        # A legacy database could already contain multiple matched sales for the same platform number.
        with self.engine.begin() as conn:
            conn.execute(sale.update().where(sale.c.source_account_id == second).values(platform_order_no="ref-MIGRATE-ORDER"))
            grant = self.tables["merchant_store_grant"]
            conn.execute(grant.delete().where(
                grant.c.user_id.in_((int(self.wang["id"]), int(self.li["id"])))
            ))

        def baseline():
            with self.engine.connect() as conn:
                return (conn.execute(select(sale.c.id, sale.c.stock_revision_no, sale.c.source_account_id)
                                     .where(sale.c.source_account_id.in_((self.account, second))).order_by(sale.c.id)).all(),
                        conn.execute(select(movement.c.id, movement.c.qty_delta, movement.c.posting_key)
                                     .where(movement.c.product_id == product)).all(),
                        conn.execute(select(assignment).order_by(assignment.c.user_role_id, assignment.c.store_id)).all(),
                        conn.execute(select(member).order_by(member.c.user_id, member.c.account_id)).all(),
                        conn.execute(select(refunds).where(refunds.c.product_id == product)).all())

        old = baseline()
        config = Config(str(ROOT / "alembic.ini"))
        command.downgrade(config, "0035_merchant_cutover")
        command.upgrade(config, "0036_merchant_sources")
        link = self.tables["merchant_shop"]
        with self.engine.begin() as conn:
            conn.execute(link.update().where(link.c.account_id == self.account, link.c.store_id == 2).values(
                active=False, source_shop_uid="retired-shop",
            ))
            conn.execute(link.update().where(link.c.account_id == self.account, link.c.store_id == 1).values(
                source_shop_uid="shop-a",
            ))

        def shop_scope():
            with self.engine.connect() as conn:
                return conn.execute(select(link.c.store_id, link.c.source_shop_uid, link.c.active)
                                    .where(link.c.account_id == self.account).order_by(link.c.store_id)).all()

        scope_before = shop_scope()
        command.upgrade(config, "head")
        self.assertEqual(baseline(), old)
        self.assertEqual(shop_scope(), scope_before)
        config_after = self.account_config(self.account)
        self.assertEqual(config_after["store_ids"], ["1"])
        self.assertFalse(config_after["discover_shops"])
        alias = self.tables["merchant_order_source"]
        with self.engine.connect() as conn:
            mapped = conn.execute(select(alias.c.external_order_id, alias.c.order_no).where(
                alias.c.account_id == self.account, alias.c.external_order_no == "MIGRATE-ORDER",
            )).one()
        self.assertEqual(mapped, ("migration-source", "MIGRATE-ORDER"))
        path = "/api/v1/workspace/merchant-order-reviews"
        wang, li = self.browser("wang"), self.browser("li")
        self.assertEqual(wang.get("/api/v1/stores/1/orders").status_code, 200)
        self.assertEqual(wang.get("/api/v1/stores/2/orders").status_code, 403)
        self.assertEqual(li.get("/api/v1/stores/2/orders").status_code, 200)
        self.assertEqual(li.get("/api/v1/stores/1/orders").status_code, 403)
        worker = self.merchant_worker()
        new_uid = "not-in-old-scope-" + self.prefix
        new_order = sample(new_uid, sku, shop=new_uid, status=10, process=40)
        self.assertEqual(self.pull(worker, new_order).outcomes["shop_unmapped"], 1)
        self.assertEqual(shop_scope(), scope_before)
        rows = wang.get(path).raise_for_status().json()["items"]
        cases = [row for row in rows if row["platform_order_no"] == "ref-MIGRATE-ORDER"]
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["reason_code"], "merchant_order_history_conflict")
        detail = f"{path}/{cases[0]['id']}"
        info = wang.get(detail).raise_for_status().json()
        self.assertCountEqual([row["order_no"] for row in info["candidates"]], ["MIGRATE-ORDER", "MIGRATE-MIRROR"])
        self.assertEqual(li.get(detail).status_code, 404)
        original_counts = self.stock_summary(sku)
        wang.post(detail + "/resolve", json={"revision": info["revision"], "decision": "record_history",
            "reason": "verified historical rows against source evidence"}).raise_for_status()
        self.assertEqual(self.sync(payload)[0], "duplicate")
        self.assertEqual(self.stock_summary(sku), original_counts)
        self.assertEqual(baseline(), old)
        self.edit_account(self.account, discover_shops=True).raise_for_status()
        self.assertEqual(self.pull(worker, new_order).read_count, 1)
        self.assertEqual(len(self.account_config(self.account)["store_ids"]), 2)

    def test_order_id_requires_stable_number_and_never_creates_a_second_sale(self):
        worker = self.merchant_worker()
        code = "ID-" + self.prefix
        pid = self.seed_product(code)
        row = sample(code, code)
        h = row["orderDto"]
        h["id"] = "source-" + code
        del h["orderNo"]
        self.assertEqual(
            self.pull(worker, row).outcomes["merchant_order_number_missing"], 1
        )
        self.assertEqual(len(self.pending_keys()), 1)
        self.balance(pid, 0, 0)
        h["orderNo"] = code
        self.assertEqual(self.pull(worker, row).applied_count, 1)
        self.assertFalse(self.pending_keys())
        del h["orderNo"]
        self.assertEqual(self.pull(worker, row).applied_count, 0)
        h["orderNo"] = "different-" + code
        self.assertEqual(
            self.pull(worker, row).outcomes["merchant_order_identity_conflict"], 1
        )
        h["orderNo"] = code
        h["id"] = "changed-" + code
        self.assertEqual(
            self.pull(worker, row).outcomes["merchant_order_identity_conflict"], 1
        )
        self.balance(pid, -2, 0, 2)

    def test_same_number_retry_uses_the_selected_store_and_original_number(self):
        worker = self.merchant_worker()
        number = "BOTH-" + self.prefix
        left = self.seed_product(number)
        right_sku = "RIGHT-" + number
        a = sample(number, number)
        b = sample(number, right_sku, shop="shop-b", qty=3)
        self.assertEqual(self.pull(worker, a, b, a).applied_count, 1)
        self.assertEqual(self.pending_keys(), {"s:2:" + number})
        right = self.seed_product(right_sku)
        worker.client.orders = Mock(
            return_value=[sample(number, number, 50, 55, 2, day=6), b]
        )
        result = worker.run("sku_retry")
        self.assertIsNone(result.error)
        self.assertEqual((result.read_count, result.applied_count), (1, 1))
        self.assertFalse(self.pending_keys())
        self.balance(left, -2, 0, 2)
        self.balance(right, -3, 0, 3)
        self.assertIsNone(worker.run("sku_retry"))
        products = self.admin.get("/api/v1/products", params={"search": number}).json()
        self.assertEqual(int(products["summary"]["refund_qty"]), 0)

    def test_packed_and_refunded_on_first_read_tracks_both_quantities(self):
        code = "BOTH-STATES-" + self.prefix
        pid = self.seed_product(code)
        self.success(
            "POST", "/api/v1/inventory/receipts", self.receipt(pid, code, 1, 10, "2")
        )
        row = sample(code, code, 30, 55, 2)
        self.assertEqual(self.sync(row)[0], "posted")
        self.assertEqual(self.sync(row)[0], "duplicate")
        self.balance(pid, 8, 8)
        missing = sample("TIME-" + code, code, 30, 55, 2, qty=1)
        missing["orderDto"]["logisticsTime"] = None
        self.assertEqual(self.sync(missing)[1], "merchant_shipping_unverified")
        self.balance(pid, 8, 8)
        qty = self.admin.get("/api/v1/products", params={"search": code}).json()[
            "summary"
        ]["refund_qty"]
        self.assertEqual(int(qty), 3)

    def test_shop_codes_and_titles_need_matching_source_evidence(self):
        code = "LIVE-" + self.prefix
        pid = self.seed_product(code)
        worker = self.merchant_worker()
        mapping = {
            "merchantUid": "one",
            "originalSkuCode": "original",
            "mappingSkuCode": code,
            "mappingSkuTitle": "Item title",
            "skuName": "fallback",
        }
        worker.client.catalog = Mock(return_value=[mapping])
        self.assertEqual(worker.run("catalog").applied_count, 1)
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    select(self.tables["catalog_item"].c.name).filter_by(
                        source_account_id=self.account
                    )
                ),
                "Item title",
            )
        row = sample(code, "old-" + code)
        row["goodDtoList"][0].update(originalSkuCode="original", merchantSKuCode=code)
        self.assertEqual(self.sync(row)[0], "posted")
        row["orderDto"]["orderNo"] = "blank-" + code
        row["goodDtoList"][0]["skuCode"] = None
        self.assertEqual(self.sync(row)[0], "posted")
        row["orderDto"]["orderNo"] = "conflict-" + code
        row["goodDtoList"][0].update(skuCode="old-" + code, merchantSKuCode="other")
        self.assertEqual(self.sync(row)[1], "sku_unmapped")
        row["orderDto"]["orderNo"] = "owner-" + code
        row["goodDtoList"][0].update(merchantSKuCode=code, originalSkuCode="unknown")
        self.assertEqual(self.sync(row)[1], "sku_unmapped")
        self.balance(pid, -4, 0, 4)

    def test_closed_refund_retries_without_a_second_issue_or_stock_change(self):
        worker = self.merchant_worker()
        code = "CLOSED-" + self.prefix
        row = sample(code, code, 50, 30, 2, qty=3)
        row["orderDto"].pop("updateAt")
        row["orderDto"]["version"] = 0
        for _ in range(3):
            self.assertEqual(self.pull(worker, row).outcomes["sku_unmapped"], 1)
        key = "s:1:" + code
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    text(
                        "SELECT COUNT(*) FROM sync_issue WHERE object_key=:key AND state='pending'"
                    ),
                    {"key": key},
                ),
                1,
            )
        worker.client.orders = Mock(return_value=[row])
        self.assertEqual(worker.run("sku_retry").read_count, 1)
        self.assertEqual(self.pull(worker, row).outcomes["sku_unmapped"], 1)
        self.assertIsNone(worker.run("sku_retry"))
        pid = self.seed_product(code, units_per_pack=2)
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE sync_issue SET next_retry_at=NULL WHERE object_key=:key"),
                {"key": key},
            )
        self.assertEqual(worker.run("sku_retry").read_count, 1)
        self.assertFalse(self.pending_keys())
        self.assertIsNone(worker.run("sku_retry"))
        self.pull(worker, row)
        self.balance(pid, 0, 0)
        result = self.admin.get("/api/v1/products", params={"search": code}).json()
        self.assertEqual(int(result["summary"]["refund_qty"]), 6)
        self.assertFalse(result["refund_incomplete"])

    def test_snapshots_without_timestamps_cannot_reopen_closed_orders(self):
        code = "STAGE-" + self.prefix
        pid = self.seed_product(code)

        def observe_stage(status, process, refund, version):
            row = sample(code, code, status, process, refund)
            row["orderDto"].pop("updateAt")
            row["orderDto"]["version"] = version
            return self.sync(row)

        observe_stage(10, 40, 0, 1)
        self.assertEqual(observe_stage(10, 30, 0, 0)[0], "duplicate")
        self.assertEqual(observe_stage(30, 55, 0, 1)[0], "posted")
        self.assertEqual(observe_stage(10, 40, 0, 1)[0], "duplicate")
        observe_stage(50, 30, 2, 0)
        self.assertEqual(observe_stage(30, 55, 0, 1)[0], "duplicate")
        self.balance(pid, -2, 0, 2)
        with self.engine.connect() as conn:
            self.assertEqual(
                tuple(
                    conn.execute(
                        text(
                            "SELECT order_status,refund_status FROM merchant_order WHERE order_no=:n"
                        ),
                        {"n": code},
                    ).one()
                ),
                ("50", "2"),
            )
        code = "EARLY-" + self.prefix
        pid = self.seed_product(code)
        observe_stage(50, 30, 2, 0)
        self.assertEqual(observe_stage(30, 55, 0, 1)[0], "duplicate")
        self.balance(pid, 0, 0)

    def test_catalog_alias_retry_retirement_and_recovery(self):
        worker = self.merchant_worker()
        code = "CAT-" + self.prefix
        raw = "RAW-" + code
        pid = self.seed_product(code)
        mapping = {"merchantUid": "one", "originalSkuCode": raw, "mappingSkuCode": code}
        sample_order = sample(code, raw)
        self.assertEqual(self.pull(worker, sample_order).outcomes["sku_unmapped"], 1)

        def refresh(hour, rows):
            worker.client.catalog = Mock(return_value=rows)
            with patch(
                "fifo_app.jingzhi_sync.utc_now",
                return_value=datetime(2026, 12, 25, hour),
            ):
                return worker.run("catalog")

        self.assertEqual(refresh(1, [mapping]).applied_count, 1)
        self.assertEqual(worker.run("sku_retry").applied_count, 1)
        self.assertFalse(self.pending_keys())
        self.balance(pid, -2, 0, 2)

        def interrupted():
            yield {**mapping, "originalSkuCode": "other"}
            raise JingzhiError("merchant_page_changed")

        self.assertEqual(refresh(2, interrupted()).error, "merchant_page_changed")
        self.assertEqual(self.sync(sample("RETAIN-" + code, raw))[0], "posted")
        self.assertEqual(refresh(3, []).outcomes["merchant_mapping_inactive"], 1)
        removed = sample("REMOVED-" + code, raw)
        self.assertEqual(self.sync(removed)[1], "sku_unmapped")
        self.assertEqual(refresh(4, [mapping]).applied_count, 1)
        self.assertEqual(self.sync(removed)[0], "posted")
        self.assertEqual(
            refresh(5, [{**mapping, "mappingSkuCode": "other"}]).outcomes[
                "merchant_mapping_conflict"
            ],
            1,
        )
        conflict = sample("CONFLICT-" + code, raw)
        self.assertEqual(self.sync(conflict)[1], "sku_unmapped")
        self.assertTrue(self.pending_keys())
        self.assertEqual(refresh(6, [mapping]).applied_count, 1)
        self.assertFalse(self.pending_keys())
        self.assertEqual(self.sync(conflict)[0], "posted")
        self.assertEqual(self.sync(sample_order)[0], "duplicate")
        self.balance(pid, -8, 0, 8)

    def test_retired_alias_only_proves_previous_product_when_rebinding(self):
        editor = self.workspace_browser(
            "editor-" + self.prefix,
            (
                (["catalog.read", "catalog.link.manage"], ()),
                (["sales.sku_rule.manage"], (1,)),
            ),
        )
        worker = self.merchant_worker()
        code = "ALIAS-" + self.prefix
        pid = self.seed_product(code)
        other = self.seed_product("OTHER-" + code)

        def refresh(hour, aliases):
            worker.client.catalog = Mock(
                return_value=[
                    {
                        "merchantUid": "one",
                        "originalSkuCode": key,
                        "mappingSkuCode": val,
                    }
                    for key, val in aliases.items()
                ]
            )
            with patch(
                "fifo_app.jingzhi_sync.utc_now",
                return_value=datetime(2026, 12, 25, hour),
            ):
                self.assertIsNone(worker.run("catalog").error)
            item = self.tables["catalog_item"]
            with self.engine.connect() as conn:
                return dict(
                    conn.execute(
                        select(item.c.original_sku, item.c.id).where(
                            item.c.source_account_id == self.account
                        )
                    ).all()
                )

        def link(item_id, product_id):
            return editor.put(
                f"/api/v1/catalog/items/{item_id}/link",
                json={"product_id": str(product_id)},
            ).status_code

        def bind(item_id):
            return editor.put(
                f"/api/v1/catalog/items/{item_id}/order-sku",
                json={"store_id": "1", "sales_sku": "SELL-" + code},
            )

        old = refresh(1, {"old": code})["old"]
        self.assertEqual(link(old, pid), 200)
        self.assertTrue(bind(old).json()["changed"])
        items = refresh(2, {"new": code, "different": "OTHER-" + code})
        self.assertEqual(link(old, pid), 404)
        self.assertEqual(bind(old).status_code, 404)
        self.assertEqual(link(items["different"], other), 200)
        self.assertEqual(
            bind(items["different"]).json()["code"],
            "catalog_order_sku_product_conflict",
        )
        self.assertEqual(link(items["new"], pid), 200)
        self.assertTrue(bind(items["new"]).json()["changed"])
        self.assertFalse(bind(items["new"]).json()["changed"])

    def test_completed_order_outside_recent_window_can_receive_refund(self):
        code = "HIST-DONE-" + self.prefix
        pid = self.seed_product(code)
        self.sync(sample(code, code))
        self.sync(sample(code, code, 40, 55, day=5))
        worker = self.merchant_worker()

        def queries(start, end, heartbeat):
            if start == datetime(2026, 12, 2):
                yield sample(code, code, 50, 55, 2, day=18)
                yield sample(code, code, 50, 55, 2, day=18, shop="shop-b", qty=7)

        worker.client.orders = queries
        with patch(
            "fifo_app.jingzhi_sync.utc_now", return_value=datetime(2026, 12, 25)
        ):
            result = worker.run("order_history")
        self.assertIsNone(result.error)
        self.assertEqual(result.read_count, 1)
        self.balance(pid, -2, 0, 2)
        qty = self.admin.get("/api/v1/products", params={"search": code}).json()[
            "summary"
        ]["refund_qty"]
        self.assertEqual(int(qty), 2)

    def test_other_merchants_store_requires_explicit_association(self):
        uid = "isolated-" + self.prefix
        with patch(
            "fifo_app.merchant_accounts.login", return_value=secrets.token_urlsafe(20)
        ):
            another = self.user(
                "other",
                [],
                username=uid,
                password=secrets.token_urlsafe(21),
                new_store={"uid": uid, "platform": "demo", "name": uid},
            )
        store = int(another["merchant"]["store_ids"][0])
        path = "/api/v1/admin/users/" + self.wang["id"]
        body = {
            "display_name": "wang",
            "locale": "zh-CN",
            "roles": [],
            "revision": self.wang["revision"],
            "merchant": {
                "account_id": self.account,
                "profile": "staff",
                "store_ids": [store],
            },
        }
        denied = self.admin.put(path, json=body)
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(denied.json()["code"], "merchant_shop_confirmation_required")
        self.assertEqual(self.admin.get(path).json(), self.wang)
        with self.assertRaisesRegex(JingzhiError, "shop_unmapped"):
            self.sync(sample(uid, uid, 10, 40, shop=uid))
        body["merchant"]["link_store_ids"] = [store]
        accepted = self.admin.put(path, json=body)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["merchant"]["store_ids"], [str(store)])
        self.assertEqual(self.sync(sample(uid, uid, 10, 40, shop=uid))[0], "pending")

    def test_cutover_shipping_and_unknown_refund_time(self):
        code = "OPEN-" + self.prefix
        pid = self.seed_product(code)
        shipped = sample("CROSS-" + code, code, qty=5)
        shipped["orderDto"]["payTime"] = "2025-12-28 20:00:00"
        self.assertEqual(self.sync(shipped)[0], "posted")
        self.assertEqual(self.sync(shipped)[0], "duplicate")
        self.balance(pid, -5, 0, 5)
        earlier = sample("OLD-" + code, code, 30, 55, 2, qty=3)
        earlier["orderDto"].update(
            payTime="2025-12-25 20:00:00", logisticsTime="2025-12-28 10:00:00"
        )
        self.assertEqual(self.sync(earlier)[1], "merchant_refund_time_unknown")

        def refunds():
            return int(
                self.admin.get("/api/v1/products", params={"search": code}).json()[
                    "summary"
                ]["refund_qty"]
            )

        self.assertEqual(refunds(), 0)
        with patch.dict(os.environ, {"FIFO_MERCHANT_REFUND_TIME_FIELD": "verifiedAt"}):
            older = sample("OLDER-" + code, code, 50, 30, 2, qty=7)
            older["orderDto"].update(
                payTime="2025-12-25 20:00:00", verifiedAt="2025-12-28 10:00:00"
            )
            self.sync(older)
            self.assertEqual(refunds(), 0)
            earlier["orderDto"]["verifiedAt"] = "2026-01-03 12:00:00"
            self.sync(earlier)
            self.sync(earlier)
            self.assertEqual(refunds(), 3)
        self.balance(pid, -5, 0, 5)

    def test_opening_preview_sheet_locks_and_repricing(self):
        self.enable_opening()
        code = "LEDGER-" + self.prefix
        pid = self.seed_product(code)
        zero = self.seed_product(code + "-ZERO")
        writer = self.browser("wang")
        path = "/api/v1/inventory/opening/"
        bad = writer.post(
            path + "preview",
            json={
                "rows": [
                    {"sku": code, "quantity": "1"},
                    {"sku": code, "quantity": "-1"},
                    {"sku": "no-such-sku", "quantity": ""},
                    {"sku": code + "-ZERO", "quantity": "0.5", "cost": "-1"},
                ]
            },
        )
        self.assertEqual(bad.status_code, 200, bad.text)
        self.assertEqual([e["row"] for e in bad.json()["errors"]], [1, 2, 3, 4])
        file = writer.get(path + "template")
        self.assertEqual(file.status_code, 200)
        book = load_workbook(BytesIO(file.content))
        book.active.append([code, 100, None, code])
        book.active.append([code + "-ZERO", 0, 0])
        stream = BytesIO()
        book.save(stream)
        payload = {"workbook": base64.b64encode(stream.getvalue()).decode()}
        preview = writer.post(path + "preview", json=payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertFalse(preview.json()["errors"])
        self.assertIsNone(preview.json()["items"][0]["unit_cost"])
        self.assertEqual(preview.json()["items"][1]["unit_cost"], "0")
        payload["preview"] = preview.json()["preview"]
        self.balance(pid, 0, 0)
        with ThreadPoolExecutor(2) as pool:
            responses = list(
                pool.map(
                    lambda _: writer.post(path + "confirm", json=payload, timeout=25),
                    range(2),
                )
            )
        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            sorted(r.json()["duplicate"] for r in responses), [False, True]
        )
        self.balance(pid, 100, 100)
        self.balance(zero, 0, 0)
        other = {"rows": [{"sku": code, "quantity": "100"}]}
        self.assertIsNone(writer.post(path + "preview", json=other).json()["preview"])
        sale = sample("SALE-" + code, code, qty=5)
        self.assertEqual(self.sync(sale)[0], "posted")
        self.balance(pid, 95, 95)
        order_id = writer.get(
            "/api/v1/workspace/orders", params={"search": code}
        ).json()["items"][0]["id"]
        url = "/api/v1/sales-orders/" + order_id
        hidden = writer.get(url).json()
        self.assertNotIn("actual_cost", hidden)
        self.assertNotIn("allocations", hidden["components"][0])
        before = self.success("GET", url)
        self.assertEqual(before["cost_state"], "pending")
        self.assertIsNone(before["actual_cost"])
        body = {"product_id": pid, "unit_cost": "2.50"}
        self.assertEqual(writer.post(path + "price", json=body).status_code, 403)
        for again in (False, True):
            response = self.admin.post(path + "price", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["duplicate"], again)
        self.balance(pid, 95, 95)
        self.assertEqual(
            Decimal(self.success("GET", url)["actual_cost"]), Decimal("12.50")
        )
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    text(
                        "SELECT remaining_cost FROM inventory_batch WHERE product_id=:id"
                    ),
                    {"id": pid},
                ),
                Decimal("237.50"),
            )

    def test_opening_late_same_second_and_refund_filter(self):
        self.enable_opening()
        code = "SAME-" + self.prefix
        pid = self.seed_product(code, units_per_pack=3)
        writer = self.browser("wang")
        path = "/api/v1/inventory/opening/"
        payload = {"rows": [{"sku": code, "quantity": "10"}]}
        payload["preview"] = writer.post(path + "preview", json=payload).json()[
            "preview"
        ]
        sale = sample("TIMED-" + code, code, qty=2)
        sale["orderDto"].update(
            payTime="2025-12-28 00:00:00", logisticsTime="2026-01-01 08:00:00"
        )

        self.assertEqual(self.sync(sale)[1], "opening_required")
        self.balance(pid, 0, 0)
        response = writer.post(path + "confirm", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.sync(sale)[0], "posted")
        self.assertEqual(self.sync(sale)[0], "duplicate")
        self.balance(pid, 4, 4)
        self.assertEqual(
            self.admin.post(
                path + "price", json={"product_id": pid, "unit_cost": "0"}
            ).status_code,
            200,
        )
        sale["orderDto"].update(
            refundStatus=2,
            orderStatus=50,
            updateAt="2026-12-05 20:00:00",
            verifiedAt="2026-12-04 09:00:00",
        )
        sale["goodDtoList"][0]["labelRefund"] = 2
        with patch.dict(os.environ, {"FIFO_MERCHANT_REFUND_TIME_FIELD": "verifiedAt"}):
            self.sync(sale)
            self.sync(sale)
        filters = {"search": code, "merchant_refunds": True}
        result = writer.get("/api/v1/workspace/orders", params=filters)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(result.json()["items"]), 1)
        item = result.json()["items"][0]
        url = "/api/v1/workspace/orders/" + item["id"] + "/lines"
        self.assertEqual(self.browser("li").get(url).status_code, 403)
        detail = writer.get(url)
        self.assertEqual(detail.status_code, 200, detail.text)
        line = detail.json()["lines"][0]
        self.assertEqual(
            (line["packs"], line["units_per_pack"], line["shipped"], line["refunded"]),
            (2, 3, 6, 6),
        )
        self.assertNotIn("cost", detail.text)
        self.balance(pid, 4, 4)

    def test_opening_rollback_permission_loss_and_stock_totals(self):
        from fifo_app.operations import BusinessError

        self.enable_opening()
        writer = self.browser("wang")
        code = "BULK-" + self.prefix
        pid, other = (self.seed_product(code + str(k)) for k in (1, 2))
        stock = "/api/v1/products"
        path = "/api/v1/inventory/opening/"
        data = {
            "rows": [
                {"sku": code + "1", "quantity": "100"},
                {"sku": code + "2", "quantity": "8", "cost": "0"},
            ]
        }
        data["preview"] = writer.post(path + "preview", json=data).json()["preview"]
        with patch(
            "fifo_app.opening.audit", side_effect=[None, BusinessError("test_rollback")]
        ):
            failed = writer.post(path + "confirm", json=data)
            self.assertEqual(failed.json()["code"], "test_rollback")
        self.balance(pid, 0, 0)
        self.balance(other, 0, 0)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM user_role WHERE user_id=:uid AND role_id=(SELECT id FROM role WHERE code='_merchant_stock')"
                ),
                {"uid": int(self.wang["id"])},
            )
        for action in ("preview", "confirm"):
            self.assertEqual(writer.post(path + action, json=data).status_code, 403)
        self.assertEqual(writer.get(stock, params={"view": "stock"}).status_code, 403)
        self.user("stock", [1, 2], account_id=self.account)
        staff = self.browser("stock")
        data["preview"] = staff.post(path + "preview", json=data).json()["preview"]
        self.assertEqual(staff.post(path + "confirm", json=data).status_code, 200)
        self.sync(sample("A-" + code, code + "1", qty=5))
        self.sync(sample("A-" + code, code + "1", 50, 55, 2, day=5, qty=5))
        old = sample("B-" + code, code + "1", 50, 55, 2, shop="shop-b", qty=3)
        old["orderDto"].update(
            payTime="2025-12-25 00:00:00",
            logisticsTime="2025-12-28 10:00:00",
            verifiedAt="2026-01-05 10:00:00",
        )
        with patch.dict(os.environ, {"FIFO_MERCHANT_REFUND_TIME_FIELD": "verifiedAt"}):
            self.sync(old)
            self.sync(old)
        self.balance(pid, 95, 95)
        result = staff.get(
            "/api/v1/workspace/orders",
            params={"search": "A-" + code, "merchant_refunds": True},
        ).json()
        order_id = result["items"][0]["id"]
        payload = {
            "product_id": pid,
            "order_id": order_id,
            "quantity": 5,
            "received_at": "2026-12-06T10:00:00+08:00",
        }
        preview = staff.post("/api/v1/inventory/returns/preview", json=payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIsNone(preview.json()["reversed_cost"])
        payload.update(
            preview_version=preview.json()["preview_version"],
            request_key=code,
            return_reference=code,
        )
        receipt = staff.post("/api/v1/inventory/returns/confirm", json=payload)
        self.assertIn(receipt.status_code, (200, 201), receipt.text)
        self.balance(pid, 100, 100)
        self.assertEqual(
            self.admin.post(
                path + "price", json={"product_id": pid, "unit_cost": "2.50"}
            ).status_code,
            200,
        )
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    text(
                        "SELECT SUM(remaining_cost) FROM inventory_batch WHERE product_id=:pid"
                    ),
                    {"pid": pid},
                ),
                Decimal(250),
            )
        self.balance(pid, 100, 100)
        no_shops = self.workspace_browser(
            "empty-" + self.prefix, [(["catalog.read", "inventory.read"], [])]
        )
        for client, total in ((staff, 8), (self.browser("li"), 3), (no_shops, 0)):
            params = {"search": code, "view": "stock", "limit": 1}
            first = client.get(stock, params=params).json()
            last = client.get(
                stock, params={**params, "before_id": first["next_before_id"]}
            ).json()
            self.assertEqual(first["summary"], last["summary"])
            self.assertEqual(int(last["summary"]["book_qty"]), 108)
            self.assertEqual(int(last["summary"]["refund_qty"]), total)
            self.assertEqual(int(last["items"][0]["refund_qty"]), total)
            self.assertNotIn(
                "book_qty",
                client.get(stock, params={**params, "view": "catalog"}).json()["items"][
                    0
                ],
            )

    def test_missing_target_and_late_pack_evidence(self):
        code = "HELD-" + self.prefix
        worker = self.merchant_worker()
        row = sample(code, code)
        self.pull(worker, row)
        worker.client.orders = Mock(return_value=[])
        self.assertEqual(worker.run("sku_retry").error, "merchant_recheck_missing")
        self.assertTrue(self.pending_keys())
        pid = self.seed_product(code)
        closed = sample(code, code, 50, 55, 2, day=6)
        self.assertEqual(self.sync(closed)[0], "posted")
        self.assertEqual(self.sync(closed)[0], "duplicate")
        self.balance(pid, -2, 0, 2)
        first_closed = sample("unknown-" + code, code, 50, 55, 2, day=6)
        self.assertNotEqual(self.sync(first_closed)[0], "posted")
        self.balance(pid, -2, 0, 2)

    def test_opening_scope_and_later_products(self):
        path = "/api/v1/inventory/opening/"
        writer = self.browser("wang")
        code = "PHASE-" + self.prefix
        pid = self.seed_product(code)
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(pid, code, 1, 10, "2"))
        body = {"rows": [{"sku": code, "quantity": "10"}]}
        self.assertFalse(writer.get("/api/v1/workspace").json()["opening_enabled"])
        for action in ("preview", "confirm"):
            result = writer.post(path + action, json={**body, "preview": "0" * 64})
            self.assertEqual(result.json()["code"], "opening_disabled")
        self.assertEqual(writer.get(path + "template").json()["code"], "opening_disabled")
        self.balance(pid, 10, 10)

        self.enable_opening()
        initial = code + "-INITIAL"
        initial_id = self.seed_product(initial)
        original = self.post_opening(initial, 2, writer)
        self.assertEqual(writer.post(path + "finish").status_code, 403)
        self.assertFalse(self.admin.post(path + "finish").json()["duplicate"])
        self.assertTrue(self.admin.post(path + "finish").json()["duplicate"])
        self.assertTrue(writer.post(path + "confirm", json=original).json()["duplicate"])
        self.assertEqual(writer.post(path + "preview", json=body).json()["code"], "opening_disabled")
        self.assertEqual(
            self.admin.post(path + "price", json={"product_id": initial_id, "unit_cost": "2.5"}).status_code,
            200,
        )
        newer = code + "-NEW"
        newer_id = self.seed_product(newer)
        self.success(
            "POST", "/api/v1/inventory/receipts", self.receipt(newer_id, newer, 2, 10, "3")
        )
        self.assertEqual(self.sync(sample(newer, newer))[0], "posted")
        self.balance(newer_id, 8, 8)

    def test_terminal_snapshot_without_logistics_keeps_verified_pack(self):
        self.enable_opening()
        code = "PACK-" + self.prefix
        pid = self.seed_product(code)
        self.assertEqual(self.sync(sample(code, code))[1], "opening_required")
        closed = sample(code, code, 50, 55, 2, day=5)
        closed["orderDto"]["logisticsTime"] = None
        self.assertEqual(self.sync(closed)[1], "opening_required")
        self.post_opening(code, 10, self.browser("wang"))
        self.assertEqual(self.sync(closed)[0], "posted")
        self.assertEqual(self.sync(closed)[0], "duplicate")
        self.balance(pid, 8, 8)
        self.assertEqual(self.stock_summary(code), (8, 2))
        with self.engine.connect() as conn:
            shipped = conn.scalar(
                text("SELECT logistics_at FROM sales_order WHERE external_order_no=:code"),
                {"code": code},
            )
        self.assertEqual(shipped, datetime(2026, 12, 3, 14, 2, 14))

    def test_history_missing_target_does_not_stop_rotation_or_clear_mapping(self):
        code = "ROTATE-" + self.prefix
        self.seed_product(code)
        missing = sample(code + "-OLD", code + "-UNMAPPED")
        found = sample(code + "-LATER", code, 10, 40, day=9)
        found["orderDto"]["payTime"] = "2026-12-08 10:00:00"
        worker = self.merchant_worker()
        self.pull(worker, missing, found)
        found["orderDto"].update(orderStatus=50, refundStatus=2, updateAt="2026-12-23 10:00:00")
        found["goodDtoList"][0]["labelRefund"] = 2

        def upstream(start, end, heartbeat):
            if start.date() == datetime(2026, 12, 8).date():
                return [found]
            return []

        worker.client.orders = Mock(side_effect=upstream)
        checkpoint = self.tables["sync_checkpoint"]
        with patch("fifo_app.jingzhi_sync.utc_now", return_value=datetime(2026, 12, 28, 8)):
            first = worker.run("order_history")
        self.assertEqual(first.error, "merchant_recheck_missing")
        self.assertEqual(first.outcomes["merchant_recheck_missing"], 1)
        self.assertEqual(self.stock_summary(code), (0, 2))
        with self.engine.connect() as conn:
            cursor = conn.scalar(
                select(checkpoint.c.cursor_value).where(
                    checkpoint.c.source_account_id == self.account,
                    checkpoint.c.stream == "order_history",
                )
            )
        self.assertEqual(cursor, "2026-12-08")

        def issues():
            issue = self.tables["sync_issue"]
            with self.engine.connect() as conn:
                return dict(conn.execute(
                    select(issue.c.reason_code, issue.c.state).where(
                        issue.c.object_key == "s:1:" + code + "-OLD",
                    )
                ).tuples().all())

        self.assertEqual(issues(), {"sku_unmapped": "pending", "merchant_recheck_missing": "pending"})
        worker.client.orders.side_effect = lambda start, end, beat: (
            [missing] if start.day == 2 else upstream(start, end, beat)
        )
        with patch("fifo_app.jingzhi_sync.utc_now", return_value=datetime(2026, 12, 29, 8)):
            second = worker.run("order_history")
        self.assertIsNone(second.error)
        self.assertEqual(issues(), {"sku_unmapped": "pending", "merchant_recheck_missing": "resolved"})

    def test_refund_cutoff_correction_and_historical_reference(self):
        code = "PRIOR-" + self.prefix
        self.seed_product(code)
        sale = sample(code, code)
        sale["orderDto"].update(
            payTime="2025-12-27 20:00:00",
            logisticsTime="2026-01-02 10:00:00",
            updateAt="2026-01-02 14:00:00",
        )
        self.assertEqual(self.sync(sale)[0], "posted")
        sale["orderDto"].update(orderStatus=50, refundStatus=2, updateAt="2026-01-03 11:00:00")
        sale["goodDtoList"][0]["labelRefund"] = 2
        self.sync(sale)
        self.assertEqual(self.stock_summary(code), (-2, 2))
        sale["orderDto"].update(verifiedAt="2025-12-31 18:00:00", updateAt="2026-01-04 10:00:00")
        old = sample(code + "-OLD", code, 50, 55, 2, qty=3)
        old["orderDto"].update(
            payTime="2025-12-25 12:00:00",
            logisticsTime="2025-12-27 12:00:00",
            verifiedAt="2026-01-02 11:00:00",
        )
        with patch.dict(os.environ, {"FIFO_MERCHANT_REFUND_TIME_FIELD": "verifiedAt"}):
            for _ in range(2):
                self.sync(sale)
                self.assertEqual(self.stock_summary(code), (-2, 0))
            self.sync(old)
        self.assertEqual(self.stock_summary(code), (-2, 3))
        params = {"search": code, "merchant_refunds": True}
        item, = self.admin.get("/api/v1/workspace/orders", params=params).json()["items"]
        self.assertEqual(item["order_scope"], "refund_reference")
        self.assertEqual(item["refund_qty"], 3)
        detail = self.admin.get("/api/v1/workspace/orders/" + item["id"] + "/lines").json()
        self.assertEqual(detail["attention"], "before_business_start")
        corrected = self.admin.get("/api/v1/workspace/orders", params={"search": code}).json()["items"]
        corrected = next(row for row in corrected if row["external_order_no"] == code)
        self.assertEqual(corrected["refund_basis"], "before_start")
        self.assertFalse(corrected["merchant_cancelled"])

    def test_opening_cost_settles_shortage_and_matched_return(self):
        from fifo_app.costs import monthly_return_costs
        from fifo_app.monthly_reports import opening_costs_pending

        self.enable_opening()
        code = "ESTIMATE-" + self.prefix
        pid = self.seed_product(code)
        writer = self.browser("wang")
        self.post_opening(code, 2, writer)
        shipment = sample(code + "-FIRST", code, qty=2)
        shipment["orderDto"].update(
            payTime="2026-11-27 10:00:00", logisticsTime="2026-11-28 10:00:00"
        )
        self.assertEqual(self.sync(shipment)[0], "posted")
        following = sample(code + "-NEXT", code, qty=3, shop="shop-b")
        self.assertEqual(self.sync(following)[0], "posted")

        def order_cost(suffix):
            item, = self.admin.get(
                "/api/v1/workspace/orders", params={"search": code + suffix}
            ).json()["items"]
            return self.success("GET", "/api/v1/sales-orders/" + item["id"])

        sale = order_cost("-FIRST")
        following_cost = order_cost("-NEXT")
        self.assertEqual(following_cost["cost_state"], "pending")
        self.assertIsNone(following_cost["estimated_cost"])
        comp = sale["components"][0]
        matched = {
            "order_id": sale["order_id"], "product_id": pid, "quantity": 1,
            "received_at": "2026-12-06T10:00:00+08:00",
        }
        manual = {
            **matched,
            "component_id": comp["component_id"],
            "origin_batch_id": comp["allocations"][0]["batch_id"],
            "original_unit_cost": "12", "prior_stock_days": 1, "restored_provision": "0",
            "return_reference": code, "evidence": "received at the warehouse", "request_key": code,
        }
        r = writer.post("/api/v1/inventory/returns/manual/confirm", json=manual)
        self.assertEqual(r.json()["code"], "manual_return_use_matched")
        self.balance(pid, -3, 0, 3)
        proposal = writer.post("/api/v1/inventory/returns/preview", json=matched)
        self.assertIsNone(proposal.json()["reversed_cost"])
        receipt = writer.post(
            "/api/v1/inventory/returns/confirm",
            json={**matched, "preview_version": proposal.json()["preview_version"],
                  "return_reference": code, "request_key": code},
        )
        receipt.raise_for_status()
        start, end = datetime(2026, 12, 1), datetime(2027, 1, 1)
        with self.engine.connect() as conn:
            self.assertIsNone(monthly_return_costs(conn, self.tables, 1, start, end)[pid])
            self.assertTrue(opening_costs_pending(conn, self.tables, 1, start, end))
            self.assertTrue(opening_costs_pending(conn, self.tables, 2, start, end))
        self.admin.post(
            "/api/v1/inventory/opening/price", json={"product_id": pid, "unit_cost": "2.50"}
        ).raise_for_status()
        following_cost = order_cost("-NEXT")
        self.assertEqual(following_cost["cost_state"], "estimated")
        self.assertEqual(Decimal(following_cost["estimated_cost"]), Decimal("7.50"))
        with self.engine.connect() as conn:
            self.assertEqual(monthly_return_costs(conn, self.tables, 1, start, end)[pid], Decimal("2.50"))
            self.assertFalse(opening_costs_pending(conn, self.tables, 1, start, end))
            self.assertFalse(opening_costs_pending(conn, self.tables, 2, start, end))
        self.balance(pid, -2, 1, 3)

    def test_merchant_amount_survives_late_currency_setup(self):
        code = "AMOUNT-" + self.prefix
        shop = code + "-SHOP"
        new_user = self.user(
            "money", [], account_id=self.account,
            new_store={"uid": shop, "platform": "demo", "name": shop},
        )
        store_id, = (int(value) for value in new_user["merchant"]["store_ids"])
        pid = self.seed_product(code, stores=(store_id,))
        suffixes = ("-NEW", "-OLD", "-EMPTY")
        orders = [sample(code + suffix, code, shop=shop) for suffix in suffixes]
        for i, row in enumerate(orders):
            if i != 2:
                row["orderDto"].update(payAmount="150", orderPrice="1")
            self.assertEqual(self.sync(row)[0], "posted")
        def details(suffix):
            response = self.admin.get("/api/v1/workspace/orders", params={"search": code + suffix})
            item, = response.json()["items"]
            return item
        before = details("-NEW")
        self.assertEqual(Decimal(before["order_amount"]), Decimal(150))
        self.assertIsNone(before["currency"])
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE merchant_order SET reported_amount=NULL WHERE order_no=:no"),
                {"no": code + "-OLD"},
            )
        manager = self.workspace_browser(
            "fx-" + self.prefix, [([STORE_CURRENCY_MANAGE], [store_id])]
        )
        manager.put(
            f"/api/v1/stores/{store_id}/currency",
            json={"currency": "MXN", "effective_from": "2026-01-01",
                  "expected_revision": 0, "request_key": code},
        ).raise_for_status()
        orders[-1]["orderDto"]["payAmount"] = "150"
        for row in orders:
            for _ in range(2):
                self.assertEqual(self.sync(row)[0], "duplicate")
        for suffix in suffixes:
            item = details(suffix)
            self.assertEqual((Decimal(item["order_amount"]), item["currency"]), (Decimal(150), "MXN"))
        self.balance(pid, -6, 0, 6)

    def test_new_ledger_preserves_only_access(self):
        from datetime import UTC

        from alembic import command
        from alembic.config import Config

        from fifo_app.access import read_user
        from fifo_app.bootstrap_empty import initialize
        from fifo_app.database import Tables, create_db_engine
        from fifo_app.operations import BusinessError, has_permission

        self.seed_independent_store_role(self.wang, [1])

        if __package__:
            from .test_fifo_api import ROOT, docker
        else:
            from test_fifo_api import ROOT, docker

        docker(
            "exec",
            self.fixture_container,
            "sh",
            "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -e "CREATE DATABASE empty_ledger; GRANT ALL ON empty_ledger.* TO fifo_test;"',
        )
        url = self.engine.url.set(database="empty_ledger")
        target = create_db_engine(url)
        self.addCleanup(target.dispose)
        with patch.dict(
            os.environ, {"FIFO_DATABASE_URL": url.render_as_string(hide_password=False)}
        ):
            command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        tables = Tables(target)
        args = {
            "actor_login": "fifo-test",
            "admin_login": "boss-" + self.prefix,
            "start_at": datetime(2026, 1, 1, tzinfo=UTC),
            "zone": "UTC",
        }
        with self.engine.connect() as src, target.begin() as dest:
            initialize(src, dest, tables, **args)
            for name in (
                "product",
                "catalog_item",
                "sku_rule",
                "sales_order",
                "merchant_user",
                "merchant_account",
                "merchant_store_grant",
                "auth_session",
                "stock_movement",
                "sync_checkpoint",
            ):
                self.assertEqual(dest.scalar(text(f"SELECT COUNT(*) FROM {name}")), 0)
            uid = int(self.wang["id"])
            self.assertTrue(has_permission(dest, tables, uid, "sales.orders.read", 1))
            self.assertFalse(has_permission(dest, tables, uid, "sales.orders.read", 2))
            self.assertTrue(read_user(dest, tables, uid)["revision"])
            self.assertEqual(
                dest.scalar(text("SELECT require_opening FROM business_settings")), 1
            )
            with self.assertRaisesRegex(BusinessError, "opening_target_not_empty"):
                initialize(src, dest, tables, **args)

    def test_merchant_inventory(self):
        code = "MERCH-" + self.prefix
        pid = self.seed_product(code)
        wang, li = self.browser("wang"), self.browser("li")

        def counts(client, book, refund):
            r = client.get("/api/v1/products", params={"search": code})
            self.assertEqual(r.status_code, 200, r.text)
            for row in [r.json()["summary"], r.json()["items"][0]]:
                self.assertEqual(
                    (int(row["book_qty"]), int(row["refund_qty"])), (book, refund)
                )

        r = wang.post(
            "/api/v1/inventory/receipts", json=self.receipt(pid, code, 1, 10, "2")
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.sync(sample("B", code, 50, 30, 2, shop="shop-b", qty=4))
        self.sync(sample("A", code, 10, 40, day=2))
        counts(wang, 10, 0)
        counts(li, 10, 4)
        packed = sample("A", code)
        with ThreadPoolExecutor(3) as pool:
            outcomes = list(pool.map(self.sync, [packed] * 6))
        self.assertEqual([x[0] for x in outcomes].count("posted"), 1, outcomes)
        self.balance(pid, 8, 8)
        refund = sample("A", code, 50, 55, 2, 5)
        self.sync(refund)
        self.sync(refund)
        counts(self.admin, 8, 6)
        counts(wang, 8, 2)
        counts(li, 8, 4)
        for path in [
            "/inventory/activity",
            "/workspace/audit-logs",
            "/admin/access-options",
        ]:
            self.assertEqual(wang.get("/api/v1" + path).status_code, 403)
            self.assertEqual(self.admin.get("/api/v1" + path).status_code, 200)
        orders = wang.get("/api/v1/workspace/orders").json()["items"]
        self.assertEqual({r["store_id"] for r in orders}, {"1"})
        self.assertEqual(orders[0]["logistics_at"][:19], "2026-12-03T14:02:14")
        detail = wang.get("/api/v1/sales-orders/" + orders[0]["id"])
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["logistics_at"], orders[0]["logistics_at"])
        self.assertEqual(detail.json()["merchant_status"], "50")
        self.assertEqual(
            li.get("/api/v1/sales-orders/" + orders[0]["id"]).status_code, 403
        )
        payload = {
            "product_id": pid,
            "quantity": 2,
            "received_at": "2026-12-06T10:00:00+08:00",
            "original_unit_cost": "2",
            "prior_stock_days": 1,
            "restored_provision": "0",
            "return_reference": code,
            "evidence": "received at the warehouse",
            "request_key": code,
        }
        for _ in range(2):
            response = wang.post(
                "/api/v1/inventory/returns/manual/confirm", json=payload
            )
            self.assertEqual(response.status_code, 200, response.text)
        counts(wang, 10, 2)
        with patch.dict(os.environ, FIFO_MERCHANT_REFUND_CANCEL_STATUS="91"):
            for _ in range(2):
                self.sync(sample("A", code, 50, 55, 91, 7))
            self.sync(refund)
        counts(wang, 10, 0)
        counts(self.admin, 10, 4)
        actions = self.admin.get(
            "/api/v1/workspace/audit-logs", params={"search": "A"}
        ).json()["items"]
        self.assertEqual(
            [
                int(r["after_values"]["qty_delta"])
                for r in actions
                if r["action"] == "inventory.merchant.refund"
                and r["after_values"].get("order_no") == "A"
            ],
            [-2, 2],
        )
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    text(
                        "SELECT effective_at FROM stock_movement WHERE product_id=:p AND action='sale'"
                    ),
                    {"p": pid},
                ),
                datetime(2026, 12, 3, 14, 2, 14),
            )
        self.assertEqual(
            self.request(
                "POST", "/api/v1/sync/jingzhi/orders", self.order(code, "OLD", 2, 1)
            )[0],
            403,
        )

    def test_merchant_http(self):
        requests = []

        def send(req):
            requests.append(req.url.path)
            auth = req.headers.get("Authorization")
            if req.url.path == "/shop/login":
                self.assertIsNone(auth)
                return httpx.Response(200, json={"code": 200, "token": "new"})
            if auth == self.token_fake:
                return httpx.Response(200, json={"code": 401})
            self.assertEqual(auth, "new")
            if req.url.path.endswith("queryOrder"):
                fields = parse_qs(req.content.decode())
                self.assertEqual(fields["associateSplit"], ["1"])
                self.assertEqual(fields["fromTime"], ["2026-12-02 08:00:00"])
                row = sample("HTTP", "HTTPITEM", 10, 40)
            else:
                self.assertIn("application/json", req.headers["content-type"])
                row = {
                    "merchantUid": "one",
                    "originalSkuCode": "raw",
                    "mappingSkuCode": "HTTPITEM",
                }
            return httpx.Response(
                200, json={"code": 0, "data": {"records": [row], "total": 1}}
            )

        with httpx.Client(transport=httpx.MockTransport(send)) as http:
            shop = MerchantClient(self.engine, self.tables, self.account, http)
            with ThreadPoolExecutor(3) as pool:
                list(pool.map(lambda _: shop.query(SKUS, {}), range(3)))
            worker = JingzhiWorker(
                self.engine, self.tables, shop, JingzhiSettings(), "fifo-test"
            )
            self.assertEqual(worker.run("catalog").applied_count, 1)
            result = worker.run(
                "orders", (datetime(2026, 12, 2), datetime(2026, 12, 2, 23, 59, 59))
            )
            self.assertIsNone(result.error)
            self.assertEqual(result.read_count, 1)
            pid = self.seed_product("HTTPITEM", units_per_pack=2)
            self.assertEqual(self.sync(sample("ALIAS", "raw", qty=3))[0], "posted")
            self.balance(pid, -6, 0, 6)
            self.success(
                "POST",
                "/api/v1/inventory/receipts",
                self.receipt(pid, "HTTPITEM", 6, 7, "2"),
            )
            self.balance(pid, 1, 1)
            staff_catalog = self.browser("wang").get("/api/v1/catalog/items").json()
            self.assertFalse(any(x.get("original_sku") for x in staff_catalog["items"]))
            staff_status = (
                self.browser("li").get("/api/v1/workspace/jingzhi/catalog").json()
            )
            self.assertEqual(staff_status["status"], "succeeded")
            self.assertNotIn("read_count", staff_status)
            self.assertEqual(
                self.admin.get("/api/v1/workspace/jingzhi/catalog").json()[
                    "read_count"
                ],
                1,
            )
        self.assertEqual(requests.count("/shop/login"), 1)
        with self.engine.connect() as conn:
            mt = self.tables["merchant_account"]
            self.assertNotEqual(
                b"new",
                conn.scalar(
                    select(mt.c.token_enc).where(mt.c.account_id == self.account)
                ),
            )
        with (
            httpx.Client(
                transport=httpx.MockTransport(lambda req: httpx.Response(429))
            ) as http,
            self.assertRaisesRegex(JingzhiError, "merchant_http_error"),
        ):
            MerchantClient(self.engine, self.tables, self.account, http).query(SKUS, {})

    def test_factory_cutover_reuses_original_order_and_its_stock_ledger(self):
        shop_uid = "cutover-shop-" + self.prefix
        store = self.seed_cny_store(shop_uid)
        sku = "CUTOVER-" + self.prefix
        product = self.seed_product(sku, stores=(store,))
        missing_sku = "CUTOVER-PENDING-" + self.prefix
        self.success("POST", "/api/v1/inventory/receipts", self.receipt(product, sku, 1, 10, "5"))
        with self.engine.begin() as connection:
            legacy = insert_test_source(connection, self.tables, "factory-" + self.prefix)

        def archive(number, code):
            snapshot = OrderSnapshot.model_validate(
                self.order(code, number, 2, 2, store_id=store, source_account_id=str(legacy))
            )
            return write_transaction(
                self.engine,
                lambda c: synchronize_order(
                    c, self.tables, snapshot, 1, "cutover-fixture",
                    evidence=SourceEvidence(
                        "jz@2026-12-04T02:10:00.000000", "ref-" + number,
                        "0", None, None, "unknown",
                    ),
                ),
            )

        old = archive("CUTOVER-POSTED", sku)
        self.assertEqual(old.outcome, "posted")
        pending = archive("CUTOVER-PENDING", missing_sku)
        self.assertEqual(pending.reason_code, "sku_unmapped")
        self.balance(product, 8, 8)

        def sales_movements():
            movement = self.tables["stock_movement"]
            with self.engine.connect() as connection:
                return connection.execute(
                    select(movement.c.id, movement.c.qty_delta, movement.c.source_line_id)
                    .where(movement.c.product_id == product, movement.c.action == "sale")
                    .order_by(movement.c.id)
                ).all()

        original_movements = sales_movements()
        self.assertEqual([row.qty_delta for row in original_movements], [-2])
        with self.engine.begin() as connection:
            source = self.tables["source_account"]
            connection.execute(source.update().where(source.c.id == legacy).values(active=False))
        self.user("cutover", [store], account_id=self.account)
        worker = self.merchant_worker()

        same = sample("CUTOVER-POSTED", sku, shop=shop_uid)
        for _ in range(2):
            result = self.pull(worker, same)
            self.assertEqual((result.applied_count, result.outcomes["duplicate"]), (0, 1))
            self.balance(product, 8, 8)

        ambiguous = sample("CUTOVER-DIFFERENT", sku, shop=shop_uid)
        ambiguous["orderDto"]["shopOrderNo"] = "ref-CUTOVER-POSTED"
        result = self.pull(worker, ambiguous)
        self.assertEqual(result.outcomes["merchant_order_identity_conflict"], 1)
        self.balance(product, 8, 8)

        same_pending = sample("CUTOVER-PENDING", missing_sku, shop=shop_uid)
        self.assertEqual(self.pull(worker, same_pending).outcomes["sku_unmapped"], 1)
        pending_product = self.seed_product(missing_sku, stores=(store,))
        self.success(
            "POST", "/api/v1/inventory/receipts",
            self.receipt(pending_product, missing_sku, 1, 5, "3"),
        )
        retry = worker.run("sku_retry")
        self.assertEqual((retry.error, retry.applied_count), (None, 1))
        self.balance(pending_product, 3, 3)
        self.assertEqual(self.pull(worker, same_pending).applied_count, 0)
        self.balance(pending_product, 3, 3)

        refunded = sample("CUTOVER-POSTED", sku, refund=2, day=5, shop=shop_uid)
        self.assertEqual(self.pull(worker, refunded).applied_count, 0)
        self.balance(product, 8, 8)
        self.assertEqual(sales_movements(), original_movements)
        orders, shops, refunds = (
            self.tables[name] for name in ("sales_order", "merchant_order", "merchant_refund_item")
        )
        with self.engine.connect() as conn:
            self.assertEqual(
                set(conn.execute(select(orders.c.id, orders.c.source_account_id).where(
                    orders.c.store_id == store
                )).all()),
                {(int(old.order_id), legacy), (int(pending.order_id), legacy)},
            )
            self.assertEqual(
                dict(conn.execute(select(shops.c.order_no, shops.c.order_id).where(
                    shops.c.store_id == store
                )).all()),
                {"CUTOVER-POSTED": int(old.order_id), "CUTOVER-PENDING": int(pending.order_id)},
            )
            self.assertEqual(conn.scalar(select(refunds.c.quantity).where(
                refunds.c.order_id == int(old.order_id), refunds.c.product_id == product
            )), 2)

    def test_catalog_and_receipts_require_active_merchant_items(self):
        sku = "CATALOG-ACTIVE-" + self.prefix
        product = self.seed_product(sku, stores=())
        worker = self.merchant_worker()
        worker.client.catalog = Mock(return_value=[
            {"merchantUid": "one", "originalSkuCode": "active", "mappingSkuCode": sku, "mappingSkuTitle": sku},
        ])
        self.assertEqual(worker.run("catalog").applied_count, 1)
        item = self.tables["catalog_item"]
        with self.engine.begin() as conn:
            inactive = insert_test_source(conn, self.tables, "disabled-" + self.prefix, merchant=True, active=False)
            active_id = conn.scalar(select(item.c.id).where(item.c.source_account_id == self.account))
            excluded = [
                conn.execute(item.insert().values(
                    source_account_id=account, source_key=case, original_sku=raw,
                    name=sku, code=sku, status=status, match_conflict=conflict,
                    content_hash="0" * 64,
                )).lastrowid
                for case, account, status, raw, conflict in (
                    ("factory", 1, "active", None, False),
                    ("disabled-account", inactive, "active", "disabled", False),
                    ("inactive-alias", self.account, "inactive", "inactive", False),
                    ("conflict-alias", self.account, "active", "conflict", True),
                )
            ]
            conn.execute(self.tables["catalog_link"].insert(), [
                dict(item_id=item_id, revision=1, product_id=product, action="link",
                     operator_id=1, recorded_at=datetime(2026, 12, 1))
                for item_id in excluded
            ])
        manager = self.workspace_browser("catalog-review-" + self.prefix, [([
            "settings.manage_access", "audit.read", "sales.orders.read", "catalog.read",
            "catalog.link.manage", "inventory.receipt.post",
        ], [])])
        manager.put(
            f"/api/v1/catalog/items/{active_id}/link", json={"product_id": str(product)}
        ).raise_for_status()
        for params in ({"search": sku}, {"search": sku, "linked_only": True}):
            page = manager.get("/api/v1/catalog/items", params=params).raise_for_status().json()
            self.assertEqual([row["id"] for row in page["items"]], [str(active_id)])
        command = self.receipt(product, "RC-" + sku, 2, 6, "5")
        del command["product_id"]
        for item_id in excluded:
            rejected = manager.post("/api/v1/inventory/catalog-receipts", json={
                **command, "catalog_item_id": str(item_id), "existing_product_id": str(product),
            })
            self.assertEqual((rejected.status_code, rejected.json()), (404, {"code": "catalog_item_not_found"}))
        manager.post("/api/v1/inventory/catalog-receipts", json={
            **command, "catalog_item_id": str(active_id),
        }).raise_for_status()
        self.balance(product, 6, 6)

    def test_workspace_sync_summary_excludes_unbound_source_runs(self):
        worker = self.merchant_worker()
        missing = sample("summary-order", "unmapped-" + self.prefix)
        self.assertEqual(self.pull(worker, missing).outcomes["sku_unmapped"], 1)

        streams = ("catalog", "orders", "order_history")

        def summaries():
            return {
                stream: self.admin.get(f"/api/v1/workspace/jingzhi/{stream}")
                .raise_for_status()
                .json()
                for stream in streams
            }

        before = summaries()
        self.assertIn(
            "sku_unmapped",
            {issue["reason_code"] for issue in before["orders"]["pending_mappings"]},
        )
        legacy_at = datetime(2099, 1, 1)
        source, checkpoint, run, issue = (
            self.tables[name]
            for name in ("source_account", "sync_checkpoint", "sync_run", "sync_issue")
        )
        with self.engine.begin() as connection:
            source_id = connection.execute(
                source.insert().values(
                    source_code="jingzhi", account_key="retired-" + self.prefix
                )
            ).lastrowid
            for stream in streams:
                checkpoint_id = connection.execute(
                    checkpoint.insert().values(
                        source_account_id=source_id, stream=stream
                    )
                ).lastrowid
                run_id = connection.execute(
                    run.insert().values(
                        checkpoint_id=checkpoint_id,
                        window_start=legacy_at - timedelta(days=1),
                        window_end=legacy_at,
                        run_mode="scheduled",
                        request_key=f"retired-{self.prefix}-{stream}",
                        lease_version=1,
                        started_at=legacy_at,
                        ended_at=legacy_at,
                        status="succeeded",
                        read_count=999,
                    )
                ).lastrowid
                connection.execute(
                    issue.insert().values(
                        run_id=run_id,
                        object_key="retired-order",
                        source_version="1",
                        reason_code="shop_unmapped",
                        state="pending",
                    )
                )

        self.assertEqual(summaries(), before)

    def test_history_rechecks_unpacked_and_skips_unseen(self):
        code = "HIST-" + self.prefix
        pid = self.seed_product(code)
        self.sync(sample("prior", code, 10, 40, day=2))
        client = MerchantClient(self.engine, self.tables, self.account, None)
        worker = JingzhiWorker(
            self.engine,
            self.tables,
            client,
            JingzhiSettings(history_days=3),
            "fifo-test",
        )
        worker.activation = datetime(2026, 12, 1)

        def orders(start, end, heartbeat):
            if start == datetime(2026, 12, 2):
                yield sample("prior", code)
                yield sample("unseen", code)

        client.orders = orders
        with patch(
            "fifo_app.jingzhi_sync.utc_now", return_value=datetime(2026, 12, 22)
        ):
            result = worker.run("order_history")
        self.assertIsNone(result.error)
        self.assertEqual(result.review_cursor, "2026-12-02")
        self.assertEqual(result.applied_count, 1)
        self.balance(pid, -2, 0, 2)

    def test_merchant_admin_and_restricted_store(self):
        result = self.user("manager", [1], profile="admin", account_id=self.account)
        self.assertEqual(set(result["merchant"]["store_ids"]), {"1", "2"})
        manager = self.browser("manager")
        self.assertEqual(manager.get("/api/v1/workspace/audit-logs").status_code, 200)
        self.assertEqual(manager.get("/api/v1/admin/access-options").status_code, 200)
        code = "PACK-" + self.prefix
        pid = self.seed_product(code)
        unassigned = sample("unmapped-shop", code, shop="unknown")
        with self.assertRaisesRegex(JingzhiError, "shop_unmapped"):
            self.sync(unassigned)
        early = sample("CHANGED", code, 10, 40, day=2)
        early["orderDto"]["logisticsTime"] = "2026-12-03 22:02:14"
        self.sync(early)
        self.balance(pid, 0, 0)
        second = self.seed_product("NEW-" + code)
        self.assertEqual(self.sync(sample("CHANGED", "NEW-" + code))[0], "posted")
        self.sync(sample("CHANGED", "NEW-" + code, 40, 55, day=6))
        self.balance(pid, 0, 0)
        self.balance(second, -2, 0, 2)
        self.assertEqual(
            self.sync(sample("FIRST40", code, 40, 55))[1],
            "merchant_shipping_unverified",
        )
        self.balance(pid, 0, 0)

    def test_merchant_multiple_sources_and_missing_parts(self):
        code = "S-" + self.prefix
        pid = self.seed_product(code)
        self.success(
            "POST", "/api/v1/inventory/receipts", self.receipt(pid, code, 1, 10, "1")
        )
        missing = sample("split", code)
        missing["goodDtoList"].append(
            {"id": "child", "skuCode": "missing", "goodCount": 1}
        )
        self.assertEqual(self.sync(missing)[1], "sku_unmapped")
        self.balance(pid, 10, 10)
        other = self.seed_product("missing")
        self.assertEqual(self.sync(missing)[0], "posted")
        self.balance(other, -1, 0, 1)
        self.balance(pid, 8, 8)
        with patch(
            "fifo_app.merchant_accounts.login", return_value=secrets.token_urlsafe(20)
        ):
            alias = self.user(
                "alias",
                [1, 2],
                username="other" + self.prefix,
                password=secrets.token_urlsafe(18),
            )
        self.account = int(alias["merchant"]["account_id"])
        self.sync(missing)
        self.sync(sample("split", code, shop="shop-b", qty=3))
        self.balance(pid, 5, 5)
        incomplete = sample("no-time", code)
        incomplete["orderDto"]["logisticsTime"] = None
        self.assertEqual(self.sync(incomplete)[1], "merchant_shipping_unverified")
        self.balance(pid, 5, 5)
        self.assertEqual(self.sync(sample("no-time", code, day=6))[0], "posted")
        self.balance(pid, 3, 3)

    def test_merchant_partial_refund_permissions(self):
        code = "P-" + self.prefix
        pid = self.seed_product(code)
        other = self.seed_product("OTHER-" + code)
        refund = sample("partial", code, 50, 30, 2, day=4)
        refund["goodDtoList"].append(
            {
                "id": "line-b",
                "skuCode": "OTHER-" + code,
                "goodCount": 1,
                "labelRefund": 0,
                "verifiedCount": 0,
            }
        )
        wang = self.browser("wang")

        def view():
            data = wang.get("/api/v1/products", params={"search": code}).json()
            return {
                int(row["id"]): int(row["refund_qty"]) for row in data["items"]
            }, data["refund_incomplete"]

        def stock_view(search=code, **params):
            response = wang.get(
                "/api/v1/products", params={"view": "stock", "search": search, **params}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with patch.dict(os.environ, FIFO_MERCHANT_REFUND_COUNT_FIELD="verifiedCount"):
            self.sync(refund)
            unknown = stock_view()
            self.assertTrue(unknown["refund_incomplete"])
            self.assertFalse(unknown["filtered_refund_incomplete"])
            self.assertEqual(int(unknown["summary"]["refund_qty"]), 0)
            refund["orderDto"]["updateAt"] = "2026-12-05 10:10:00"
            refund["goodDtoList"][0]["verifiedCount"] = 1
            self.sync(refund)
            self.sync(refund)
            self.assertEqual(view(), ({pid: 1, other: 0}, False))
            refund["orderDto"]["updateAt"] = "2026-12-06 10:10:00"
            refund["goodDtoList"][0].pop("verifiedCount")
            self.sync(refund)
            self.assertEqual(view(), ({pid: 1, other: 0}, True))
            first_page = stock_view(limit=1)
            self.assertEqual([int(row["id"]) for row in first_page["items"]], [other])
            self.assertEqual(int(first_page["summary"]["refund_qty"]), 1)
            self.assertTrue(first_page["filtered_refund_incomplete"])
            unrelated = stock_view("OTHER-" + code)
            self.assertEqual(int(unrelated["summary"]["refund_qty"]), 0)
            self.assertTrue(unrelated["refund_incomplete"])
            self.assertFalse(unrelated["filtered_refund_incomplete"])
        body = {
            "display_name": "wang",
            "locale": "zh-CN",
            "roles": [],
            "revision": self.wang["revision"],
            "merchant": {
                "account_id": self.account,
                "profile": "staff",
                "store_ids": [2],
            },
        }
        result = self.admin.put("/api/v1/admin/users/" + self.wang["id"], json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(view()[0], {pid: 0, other: 0})
        self.assertFalse(stock_view()["filtered_refund_incomplete"])
        self.balance(pid, 0, 0)

    def test_merchant_count_between_payment_and_shipping(self):
        code = "CUT-" + self.prefix
        pid = self.seed_product(code)
        wang = self.browser("wang")
        batch = self.success(
            "POST", "/api/v1/inventory/receipts", self.receipt(pid, code, 1, 10, "2")
        )
        basis = wang.get(f"/api/v1/inventory/products/{pid}/stock-basis").json()
        with patch(
            "fifo_app.stock_changes.utc_now", return_value=datetime(2026, 12, 3, 4)
        ):
            count = wang.post(
                "/api/v1/stock-counts",
                json={
                    "product_id": str(pid),
                    "basis_version": basis["basis_version"],
                    "request_key": code,
                    "batches": [{"batch_id": batch["batch_id"], "actual_qty": 10}],
                },
            )
        self.assertEqual(count.status_code, 201, count.text)
        self.assertEqual(count.json()["state"], "no_change")
        # Paid 2 Dec, counted at noon on 3 Dec, dispatched after the count.
        payload = sample("AFTER-COUNT", code)
        self.assertEqual(self.sync(payload)[0], "posted")
        self.sync(payload)
        self.balance(pid, 8, 8)
        path = "/api/v1/stock-counts/" + count.json()["id"]
        self.assertEqual(self.request("GET", path)[0], 403)
        response = wang.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        original = response.json()
        self.assertEqual(
            (int(original["actual_qty"]), int(original["book_qty"])), (10, 10)
        )

    def test_merchant_three_shops_and_overlapping_permissions(self):
        uid = "third-" + self.prefix
        info = self.user(
            "third",
            [],
            account_id=self.account,
            new_store={"uid": uid, "name": uid, "platform": "demo"},
        )
        third = int(info["merchant"]["store_ids"][0])
        pair = self.user("pair", [1, 2], account_id=self.account)
        code = "THREE-" + self.prefix
        pid = self.seed_product(code, stores=(1, 2, third))
        self.success(
            "POST", "/api/v1/inventory/receipts", self.receipt(pid, code, 1, 10, "2")
        )
        for uid_key, qty in [("shop-a", 2), ("shop-b", 1), (uid, 4)]:
            record = sample(code, code, 50, 30, 2, shop=uid_key, qty=qty)
            self.sync(record)
            self.sync(record)

        def verify(client, amount):
            body = client.get(
                "/api/v1/products", params={"search": code, "limit": 1}
            ).json()
            for item in (body["summary"], body["items"][0]):
                self.assertEqual(
                    (int(item["book_qty"]), int(item["refund_qty"])), (10, amount)
                )

        operator = self.browser("pair")
        verify(operator, 3)
        verify(self.browser("third"), 4)
        verify(self.admin, 7)
        updated = self.admin.put(
            "/api/v1/admin/users/" + pair["id"],
            json={
                "display_name": "pair",
                "locale": "zh-CN",
                "roles": [],
                "revision": pair["revision"],
                "merchant": {
                    "account_id": self.account,
                    "profile": "staff",
                    "store_ids": [1],
                },
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        verify(operator, 2)

    def test_merchant_count_direct_and_rollback(self):
        code = "COUNT-" + self.prefix
        pid = self.seed_product(code)
        wang = self.browser("wang")
        payload = self.receipt(pid, code, 1, 10, "2")
        receipt = wang.post("/api/v1/inventory/receipts", json=payload).json()
        basis_url = f"/api/v1/inventory/products/{pid}/stock-basis"
        basis = wang.get(basis_url).json()
        count = {
            "product_id": str(pid),
            "basis_version": basis["basis_version"],
            "request_key": "direct" + code,
            "batches": [{"batch_id": receipt["batch_id"], "actual_qty": 9}],
        }
        for _ in range(2):
            result = wang.post("/api/v1/stock-counts", json=count)
            self.assertEqual(result.status_code, 201, result.text)
            self.assertEqual(result.json()["state"], "posted")
        self.balance(pid, 9, 9)
        adj = {
            "kind": "adjustment_out",
            "batch_id": receipt["batch_id"],
            "product_id": str(pid),
            "basis_version": basis["basis_version"],
            "quantity": 1,
            "reason": "loss",
            "request_key": "adjust" + code,
        }
        path = "/api/v1/inventory/adjustments"
        self.assertEqual(wang.post(path, json=adj).status_code, 409)
        adj["basis_version"] = wang.get(basis_url).json()["basis_version"]
        from fifo_app.operations import BusinessError

        with patch(
            "fifo_app.stock_changes.audit", side_effect=BusinessError("audit_test")
        ):
            result = wang.post(path, json=adj)
            self.assertEqual(result.json()["code"], "audit_test")
        self.balance(pid, 9, 9)
        result = wang.post(path, json=adj)
        self.assertEqual(result.status_code, 201, result.text)
        self.balance(pid, 8, 8)
        log = self.admin.get("/api/v1/workspace/audit-logs", params={"search": code})
        self.assertEqual(log.status_code, 200, log.text)
        self.assertTrue(
            any(
                row["action"] == "inventory.adjustment.post"
                for row in log.json()["items"]
            )
        )
        self.assertNotIn("unit_cost", log.text)

    def test_merchant_invalid_login_and_page_failure(self):
        before = self.admin.get("/api/v1/admin/access-options").json()
        self.assertNotIn(self.token_fake, str(before))
        body = {
            "display_name": "wang",
            "locale": "zh-CN",
            "roles": [],
            "revision": self.wang["revision"],
            "merchant": {
                "account_id": self.account,
                "profile": "staff",
                "store_ids": [2],
                "password": "invalid",
            },
        }
        with patch(
            "fifo_app.merchant_accounts.login",
            side_effect=JingzhiError("merchant_credentials_invalid"),
        ):
            result = self.admin.put("/api/v1/admin/users/" + self.wang["id"], json=body)
            self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(
            self.admin.get("/api/v1/admin/users/" + self.wang["id"]).json(), self.wang
        )
        received = []

        def failed(req):
            received.append(req.url.path)
            if req.url.path.endswith("/login"):
                return httpx.Response(200, json={"code": 0, "token": "test-rotated"})
            return httpx.Response(401)

        with httpx.Client(transport=httpx.MockTransport(failed)) as http:
            client = MerchantClient(self.engine, self.tables, self.account, http)
            with self.assertRaisesRegex(JingzhiError, "merchant_unauthorized"):
                client.query(SKUS, {})
            self.assertEqual(len(received), 3)
            with self.assertRaisesRegex(JingzhiError, "merchant_unauthorized"):
                client.query(SKUS, {})
            self.assertEqual(len(received), 3)
