"""Shop snapshots and browser permissions, using only the disposable MySQL fixture."""

import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from fifo_app.jingzhi_client import JingzhiError, JingzhiSettings
from fifo_app.jingzhi_sync import JingzhiWorker
from fifo_app.main import app
from fifo_app.merchant_client import ORDERS, SKUS, MerchantClient, login, post
from fifo_app.merchant_orders import normalize_lines, observe, refund_packs
from fifo_app.operations import write_transaction

if __package__:
    from .test_fifo_api import FifoFixture
else:
    from test_fifo_api import FifoFixture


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
        return response.json()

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

    def merchant_worker(self):
        client = MerchantClient(self.engine, self.tables, self.account, None)
        worker = JingzhiWorker(
            self.engine, self.tables, client, JingzhiSettings(""), "fifo-test"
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
                self.engine, self.tables, shop, JingzhiSettings(""), "fifo-test"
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

    def test_history_rechecks_unpacked_and_skips_unseen(self):
        code = "HIST-" + self.prefix
        pid = self.seed_product(code)
        self.sync(sample("prior", code, 10, 40, day=2))
        client = MerchantClient(self.engine, self.tables, self.account, None)
        worker = JingzhiWorker(
            self.engine,
            self.tables,
            client,
            JingzhiSettings("", history_days=3),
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
        refund = sample("partial", code, 50, 30, 2, day=5)
        refund["goodDtoList"][0]["verifiedCount"] = 1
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

        with patch.dict(os.environ, FIFO_MERCHANT_REFUND_COUNT_FIELD="verifiedCount"):
            self.sync(refund)
            self.sync(refund)
            self.assertEqual(view(), ({pid: 1, other: 0}, False))
            refund["orderDto"]["updateAt"] = "2026-12-06 10:10:00"
            refund["goodDtoList"][0].pop("verifiedCount")
            self.sync(refund)
            self.assertEqual(view(), ({pid: 1, other: 0}, True))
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
