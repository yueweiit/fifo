import json
import os
import secrets
import socket
import subprocess
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import httpx
import pymysql
import uvicorn
from alembic import command
from alembic.config import Config
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import URL

from fifo_app.access import (
    ACCESS_MANAGE,
    BATCH_ALLOCATION_MANAGE,
    BATCH_COST_MANAGE,
    IMPAIRMENT_COMPANY_READ,
    IMPAIRMENT_READ,
    PAYMENT_TIME_REVIEW,
    PRODUCT_RULE_MANAGE,
    PROVISION_POLICY_MANAGE,
    SALE_DETAIL_REVIEW,
    STORE_CURRENCY_MANAGE,
    replace_permissions,
    set_password,
)
from fifo_app.auth import LoginAttempts, hash_password
from fifo_app.bootstrap_access import (
    bootstrap,
    grant_first_super_admin,
    register_permissions,
)
from fifo_app.bootstrap_catalog import CatalogSeed, initialize_catalog
from fifo_app.cancellations import (
    CancellationConfirmation,
    CancellationInput,
    confirm_cancellation,
    preview_cancellation,
)
from fifo_app.catalog_usage import order_catalog_items
from fifo_app.contracts import ReceiptInput
from fifo_app.daily_provision import (
    HISTORY_REVIEW,
    RUN_PERMISSION,
    run_provision,
    settle_product,
)
from fifo_app.database import Tables, create_db_engine
from fifo_app.expenses import read_store_expenses
from fifo_app.fx_rates import FX_MANAGE, FX_SYNC
from fifo_app.fx_sync import sync_month_rates
from fifo_app.inventory import post_receipt
from fifo_app.jingzhi_client import (
    JingzhiClient,
    JingzhiError,
    JingzhiSettings,
    normalize_catalog,
    normalize_details,
    normalize_header,
)
from fifo_app.jingzhi_retry import SKU_RETRY
from fifo_app.jingzhi_sync import JingzhiWorker
from fifo_app.main import app
from fifo_app.monthly_report_excel import EXCEL_MEDIA_TYPE, workbook_bytes
from fifo_app.monthly_reports import VersionDetail, compare_amounts
from fifo_app.oa_client import (
    OaPostgresSettings,
    OaResponse,
    OaSettings,
    read_operating_expenses,
)
from fifo_app.oa_sync import sync_operating_expenses
from fifo_app.operations import BusinessError, write_transaction
from fifo_app.profit_loss import read_profit_loss
from fifo_app.provision_restatement import ProvisionRestatement
from fifo_app.refunds import RefundInput, confirm_refund
from fifo_app.returns import (
    ReturnConfirmation,
    ReturnInput,
    confirm_return,
    preview_return,
)
from fifo_app.workspace import batches, orders, workspace

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "mysql:8.0.46"
SYNC = "/api/v1/sync/jingzhi/orders"
RECEIPTS = "/api/v1/inventory/receipts"
INBOUND_CHARGES = "/api/v1/inbound-charges"
RETURN_PREVIEW = "/api/v1/inventory/returns/preview"
RETURN_CONFIRM = "/api/v1/inventory/returns/confirm"
CANCEL_PREVIEW = "/api/v1/inventory/cancellations/preview"
CANCEL_CONFIRM = "/api/v1/inventory/cancellations/confirm"
MANUAL_RETURN_CONFIRM = "/api/v1/inventory/returns/manual/confirm"
UNATTRIBUTED_RETURNS = "/api/v1/reports/unattributed-returns"
IMPAIRMENT = "/api/v1/reports/impairment"
START = datetime(2026, 1, 1)


def docker(*args: str, env: dict | None = None) -> str:
    process = subprocess.run(
        ["docker", *args],
        env=env,
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if process.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {process.stderr.strip()}")
    return process.stdout.strip()


def wait_until(check, error_message: str, seconds: int = 40) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise RuntimeError(error_message)


class TestJingzhiPages(unittest.TestCase):
    def test_jingzhi_order_page_overlap_splits_the_complete_window(self) -> None:
        start = datetime(2026, 12, 21, 9, 47, 10)
        end = start + timedelta(seconds=3)
        start_label = "2026-12-21 17:47:10"
        end_label = "2026-12-21 17:47:13"
        windows = []

        def transport(request: httpx.Request):
            self.assertTrue(request.url.path.endswith("/order/page"))
            filters = json.loads(request.content)
            self.assertEqual(filters["pageSize"], "500")
            window = (filters["startTime"], filters["endTime"], filters["pageNum"])
            windows.append(window)
            numbers, total = response_pages[window]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": 0,
                    "data": {
                        "records": [{"orderNo": number} for number in numbers],
                        "total": total,
                    },
                },
            )

        left = (start_label, "2026-12-21 17:47:11", 1)
        right = ("2026-12-21 17:47:12", end_label, 1)
        response_pages = {
            (start_label, end_label, 1): (["A", "B"], 3),
            (start_label, end_label, 2): (["B"], 3),
            left: (["A"], 1),
            right: (["B", "C"], 2),
        }
        settings = JingzhiSettings("offline-token")
        with JingzhiClient(settings, transport=httpx.MockTransport(transport)) as client:
            self.assertEqual(
                [header.order_no for header in client.headers(start, end)],
                ["A", "B", "C"],
            )
            self.assertEqual(windows, list(response_pages))

            response_pages[left] = (["B"], 1)
            with self.assertRaisesRegex(JingzhiError, "^page_changed$"):
                client.headers(start, end)


class FifoFixture(unittest.TestCase):
    def setUp(self) -> None:
        # Independent browser scenarios share the loopback address and test API.
        app.state.login_attempts = LoginAttempts()

    @classmethod
    def setUpClass(cls) -> None:
        mysql_env = {
            **os.environ,
            "MYSQL_ROOT_PASSWORD": secrets.token_hex(24),
            "MYSQL_PASSWORD": secrets.token_hex(24),
            "MYSQL_USER": "fifo_test",
            "MYSQL_DATABASE": "fifo_test",
        }
        container = docker(
            "run",
            "--detach",
            "--rm",
            "--pull=never",
            "--tmpfs",
            "/var/lib/mysql:rw,size=1024m",
            "--publish",
            "127.0.0.1::3306",
            "--env",
            "MYSQL_ROOT_PASSWORD",
            "--env",
            "MYSQL_PASSWORD",
            "--env",
            "MYSQL_USER",
            "--env",
            "MYSQL_DATABASE",
            IMAGE,
            env=mysql_env,
        )
        cls.addClassCleanup(docker, "stop", "--time", "5", container)
        cls.fixture_container = container
        db_port = int(docker("port", container, "3306/tcp").rsplit(":", 1)[1])
        connection_args = {
            "host": "127.0.0.1",
            "user": mysql_env["MYSQL_USER"],
            "password": mysql_env["MYSQL_PASSWORD"],
            "port": db_port,
            "database": mysql_env["MYSQL_DATABASE"],
        }

        def mysql_ready() -> bool:
            try:
                pymysql.connect(**connection_args, connect_timeout=1).close()
            except pymysql.MySQLError:
                return False
            return True

        wait_until(mysql_ready, "The isolated MySQL test instance did not start", seconds=120)
        url = URL.create(
            "mysql+pymysql",
            username=connection_args["user"],
            password=connection_args["password"],
            host=connection_args["host"],
            port=connection_args["port"],
            database=connection_args["database"],
        )
        cls.token = secrets.token_hex(32)
        environment = patch.dict(
            os.environ,
            {
                "FIFO_DATABASE_URL": url.render_as_string(hide_password=False),
                "FIFO_API_TOKEN": cls.token,
                "FIFO_ACTOR_LOGIN": "fifo-test",
            },
        )
        environment.start()
        cls.addClassCleanup(environment.stop)
        config = Config(str(ROOT / "alembic.ini"))
        command.upgrade(config, "0005_manual_return_history")
        cls.engine = create_db_engine(url)
        cls.addClassCleanup(cls.engine.dispose)
        with cls.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO app_user(id,login_name,display_name,status,locale)"
                    " VALUES (1,'fifo-test','验收用户','active','zh-CN')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO business_settings(id,business_start_at,business_timezone,activated_by,activated_at)"
                    " VALUES (1,:start,'Asia/Shanghai',1,:start)"
                ),
                {"start": START},
            )
            connection.execute(
                text(
                    "INSERT INTO store(id,entity_id,platform,external_store_id,name) VALUES"
                    " (1,1,'demo','shop-a','样例店铺甲'),(2,1,'demo','shop-b','样例店铺乙')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO store_currency_revision(store_id,revision,currency,effective_from,recorded_by,"
                    " recorded_at,request_key) VALUES (1,1,'CNY','2026-01-01',1,:start,'cny-1'),"
                    " (2,1,'MXN','2026-01-01',1,:start,'mxn-2')"
                ),
                {"start": START},
            )
            connection.execute(
                text(
                    "INSERT INTO source_account(id,source_code,account_key)"
                    " VALUES (1,'jingzhi','fixture-only'),(2,'jingzhi','second-fixture')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO role(id,code,name,status) VALUES (1,'finance-test','财务验收','active')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO permission(id,code,scope_type) VALUES"
                    "(1,'expenses.read','store'),(2,'expenses.write','store'),(3,'expenses.payroll','store'),"
                    "(4,'expenses.sync','global'),(5,'reports.profit_loss.read','store'),(6,'sales.refund.confirm','store'),"
                    "(7,'reports.product_margin.read','store'),(8,'inventory.return.confirm','store'),"
                    "(9,'inventory.return.cost.read','store'),(10,'inventory.return.manual.confirm','global'),"
                    "(11,'reports.returns.unattributed.read','global')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) VALUES (1,1),(1,2),(1,3),(1,4),(1,5),(1,6),(1,7),(1,8),(1,9),(1,10),(1,11)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO user_role(user_id,role_id,store_scope) VALUES (1,1,'all')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO warehouse_policy(kind,revision,approval_mode,effective_at,operator_id,reason,recorded_at)"
                    " VALUES ('return',1,'direct',:start,1,'test policy',:start)"
                ),
                {"start": START},
            )
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        cls.addClassCleanup(sock.close)
        cls.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False)
        )
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        def stop_server() -> None:
            server.should_exit = True
            thread.join(timeout=8)

        cls.addClassCleanup(stop_server)
        wait_until(
            lambda: server.started, "The local test API did not start", seconds=15
        )

    def request(
        self, method: str, path: str, payload=None, *, token: bool = True
    ) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(self.base + path, method=method, data=data, headers=headers)
        try:
            with urlopen(request, timeout=15) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                raw = error.read().decode("utf-8")
                response = (
                    json.loads(raw)
                    if error.headers.get_content_type() == "application/json"
                    else {"error": raw}
                )
                return error.code, response

    def success(self, method, path, payload=None) -> dict:
        status, response = self.request(method, path, payload)
        self.assertEqual(status, 200, response)
        return response

    def workspace_browser(self, login, assignments):
        tables = app.state.tables
        password = secrets.token_urlsafe(20)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            actor = connection.execute(
                tables["app_user"]
                .insert()
                .values(
                    login_name=login,
                    display_name=login,
                    status="active",
                    locale="zh-CN",
                )
            ).lastrowid
            set_password(
                connection, tables, actor, login, hash_password(SecretStr(password))
            )
            for index, (codes, stores) in enumerate(assignments):
                role = connection.execute(
                    tables["role"]
                    .insert()
                    .values(
                        code=f"{login}-{index}",
                        name=login,
                        status="active",
                    )
                ).lastrowid
                replace_permissions(connection, tables, role, codes)
                grant = connection.execute(
                    tables["user_role"]
                    .insert()
                    .values(
                        user_id=actor,
                        role_id=role,
                        store_scope="selected" if stores else "all",
                    )
                ).lastrowid
                if stores:
                    connection.execute(
                        tables["user_role_store"].insert(),
                        [
                            {"user_role_id": grant, "store_id": store}
                            for store in stores
                        ],
                    )
        browser = httpx.Client(base_url=self.base, headers={"Origin": self.base})
        self.addCleanup(browser.close)
        response = browser.post(
            "/api/v1/auth/login", json={"login_name": login, "password": password}
        )
        self.assertEqual(response.status_code, 204, response.text)
        return browser

    def seed_cny_store(self, key: str) -> int:
        with self.engine.begin() as connection:
            store_id = connection.execute(
                text(
                    "INSERT INTO store(entity_id,platform,external_store_id,name) VALUES (1,'demo',:key,:key)"
                ),
                {"key": key},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO store_currency_revision(store_id,revision,currency,effective_from,recorded_by,recorded_at,request_key)"
                    " VALUES (:store,1,'CNY','2026-01-01',1,:start,:key)"
                ),
                {"store": store_id, "start": START, "key": f"cny-{key}"},
            )

        def deactivate_fixture() -> None:
            with self.engine.begin() as connection:
                connection.execute(
                    text("UPDATE store SET active=0 WHERE id=:store"),
                    {"store": store_id},
                )

        self.addCleanup(deactivate_fixture)
        return store_id

    def seed_product(
        self, sku: str, *, units_per_pack: int = 1, stores: tuple[int, ...] = (1, 2)
    ) -> int:
        with self.engine.begin() as connection:
            product_id = connection.execute(
                text(
                    "INSERT INTO product(local_sku,name,status) VALUES (:sku,:sku,'active')"
                ),
                {"sku": sku},
            ).lastrowid
            for store_id in stores:
                rule_id = connection.execute(
                    text(
                        "INSERT INTO sku_rule(store_id,sales_sku,revision,effective_at,status)"
                        " VALUES (:store_id,:sku,1,:at,'active')"
                    ),
                    {"store_id": store_id, "sku": sku, "at": START},
                ).lastrowid
                connection.execute(
                    text(
                        "INSERT INTO sku_component(rule_id,product_id,component_role,units_per_pack)"
                        " VALUES (:rule,:product,'sale',:units)"
                    ),
                    {"rule": rule_id, "product": product_id, "units": units_per_pack},
                )
        return product_id

    def receipt(
        self,
        product_id: int,
        batch_no: str,
        day: int,
        quantity: int,
        price: str,
        **fees,
    ) -> dict:
        return {
            "batch_no": batch_no,
            "product_id": str(product_id),
            "received_at": f"2026-12-{day:02}T09:00:00+08:00",
            "quantity": quantity,
            "purchase_price": price,
            **fees,
        }

    def order(
        self,
        sku: str,
        order_no: str,
        day: int,
        packs: int,
        *,
        store_id: int = 1,
        **changes,
    ) -> dict:
        return {
            "source_account_id": "1",
            "external_order_no": order_no,
            "store_id": str(store_id),
            "refund_state": "none",
            "paid_at": f"2026-12-{day:02}T10:00:00+08:00",
            "order_price": "150.00",
            "lines": [{"source_line_key": "001", "sales_sku": sku, "packs": packs}],
            **changes,
        }

    def costs(self, order: dict) -> dict:
        return self.success("GET", f"/api/v1/sales-orders/{order['order_id']}")

    def balance(self, product: int, book: int, physical: int, missing: int = 0) -> None:
        self.assertEqual(
            self.success("GET", f"/api/v1/inventory/products/{product}/balance"),
            {
                "product_id": str(product),
                "book_qty": book,
                "batch_remaining_qty": physical,
                "unmatched_qty": missing,
                "difference_qty": 0,
            },
        )

class TestFifoApi(FifoFixture):
    def test_migration_and_api_access(self) -> None:
        config = Config(str(ROOT / "alembic.ini"))
        command.downgrade(config, "0026_super_admin")
        try:
            with self.assertRaisesRegex(RuntimeError, "Apply Alembic migrations"):
                Tables(self.engine)
        finally:
            command.upgrade(config, "head")
        tables = Tables(self.engine)
        self.assertIn("display_alias", tables["store"].c)
        self.assertIn("confirmed_new", tables["catalog_order_sku"].c)
        self.assertIn("logistics_at", tables["sales_order"].c)
        self.assertIn("original_sku", tables["catalog_item"].c)
        self.assertIn("refund_incomplete", tables["merchant_order"].c)
        self.assertIn("source_order_id", tables["merchant_order"].c)
        self.assertIn("unit_cost", tables["opening_stock"].c)
        self.assertIn("refund_basis", tables["merchant_order"].c)
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.scalar(text("SELECT version_num FROM alembic_version")),
                "0034_opening",
            )
            self.assertEqual(
                connection.scalar(
                    text(
                        "SELECT COUNT(*) FROM information_schema.tables"
                        " WHERE table_schema=DATABASE() AND table_type='BASE TABLE'"
                    )
                ),
                76,
            )
            self.assertEqual(
                connection.scalar(
                    text(
                        "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=DATABASE()"
                        " AND table_name NOT IN ('alembic_version','open_shortage','stock_balance')"
                    )
                ),
                686,
            )
        self.assertEqual(
            self.request("GET", "/healthz", token=False), (200, {"status": "ok"})
        )
        self.assertEqual(
            self.request("GET", "/api/v1/inventory/products/1/balance", token=False),
            (401, {"code": "authentication_required"}),
        )

    def test_workspace_catalog_auto_links_use_verified_evidence_and_sync_once(
        self,
    ) -> None:
        from fifo_app.jingzhi_client import normalize_catalog

        tables = app.state.tables
        account_key = "catalog-auto-test"
        prefix = "/api/v1/catalog/auto-links"
        editor = self.workspace_browser(
            "catalog-auto-editor",
            (
                (
                    [
                        "catalog.read",
                        "catalog.link.manage",
                        "catalog.product_sku.manage",
                    ],
                    (),
                ),
            ),
        )
        viewer = self.workspace_browser(
            "catalog-auto-viewer", ((["catalog.read"], ()),)
        )
        original = self.seed_product("AUTO-ORIGIN-PRODUCT", stores=())
        matched_product = self.seed_product("AUTO-VERIFIED-SPEC", stores=(1,))
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(matched_product, "AUTO-CATALOG-LOT", 1, 9, "7"),
        )
        self.seed_product("AUTO-DIFFERENT-SPEC", stores=())
        self.seed_product("AUTO-MISSING-SPEC M1 黑色 硅胶", stores=())
        self.seed_product("AUTO-DUPLICATE-NAME", stores=())
        duplicate_product = self.seed_product("AUTO-DUPLICATE-OTHER", stores=())
        legacy_product = self.seed_product("AUTO-LEGACY-PENDING", stores=())
        manual_product = self.seed_product("AUTO-MANUAL-PRODUCT", stores=())
        product = tables["product"]
        settings_table = tables["business_settings"]
        with self.engine.begin() as connection:
            connection.execute(
                product.update()
                .where(product.c.id == duplicate_product)
                .values(name="AUTO-DUPLICATE-NAME")
            )
        self.addCleanup(self.disable_catalog_auto_fixture)

        def upstream(key, name):
            return {
                "id": f"AUTO-{key}",
                "productUid": f"UID-{key}",
                "productCode": f"JZ-{key}",
                "productName": name,
                "model": "M1",
                "color": "黑色",
                "texture": "硅胶",
                "productStatus": 1,
                "modifyTime": "2026-12-12 09:00:00",
            }

        records = [
            upstream("ORIGIN", "精致首批来源货号"),
            upstream("VERIFIED", "AUTO-VERIFIED-SPEC"),
            upstream("DIFFERENT", "AUTO-DIFFERENT-SPEC"),
            upstream("MISSING", "AUTO-MISSING-SPEC M1 黑色 硅胶"),
            upstream("DUPLICATE", "AUTO-DUPLICATE-NAME"),
            upstream("MANUAL", "AUTO-VERIFIED-SPEC"),
        ]
        legacy = upstream("LEGACY", "AUTO-LEGACY-PENDING")

        def transport(request):
            self.assertTrue(request.url.path.endswith("/produce/raw/list"))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": 0,
                    "data": {"records": records, "total": len(records)},
                },
            )

        def preview():
            response = editor.get(f"{prefix}/preview", params={"limit": 100})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def evidence(*rows):
            columns = (
                "内部SKU",
                "商品名称",
                "来源",
                "来源依据",
                "型号",
                "颜色",
                "材质",
                "精致账号",
                "精致ID",
                "精致UID",
                "精致商品编码",
            )
            return {
                "text": "\n".join(
                    "\t".join(cells)
                    for cells in (
                        columns,
                        *(row + ("",) * (len(columns) - len(row)) for row in rows),
                    )
                )
            }

        def repeat_catalog(worker):
            checkpoint = tables["sync_checkpoint"]
            with self.engine.begin() as connection:
                connection.execute(
                    checkpoint.update()
                    .where(
                        checkpoint.c.source_account_id == worker.account_id,
                        checkpoint.c.stream == "catalog",
                    )
                    .values(next_run_at=None)
                )
            result = worker.run("catalog")
            self.assertIsNone(result.error)
            return result

        def business_snapshot(connection):
            return tuple(
                connection.scalar(select(func.count()).select_from(tables[table]))
                for table in ("product", "sku_rule", "sku_component", "stock_movement")
            )

        jingzhi = JingzhiSettings("offline-token", account=account_key)
        with JingzhiClient(jingzhi, transport=httpx.MockTransport(transport)) as client:
            worker = JingzhiWorker(self.engine, tables, client, jingzhi, "fifo-test")
            item_table = tables["catalog_item"]
            legacy_fields = normalize_catalog(legacy)
            legacy_fields.pop("match_specification")
            legacy_fields.pop("source_identity")
            with self.engine.begin() as connection:
                legacy_id = connection.execute(
                    item_table.insert().values(
                        **legacy_fields,
                        source_account_id=worker.account_id,
                    )
                ).lastrowid
            first = worker.run("catalog")
            self.assertIsNone(first.error)
            self.assertEqual(first.outcomes["catalog_linked"], 0)
            with self.engine.connect() as connection:
                baseline = business_snapshot(connection)
                manual_item = connection.scalar(
                    select(item_table.c.id).where(
                        item_table.c.source_account_id == worker.account_id,
                        item_table.c.code == "JZ-MANUAL",
                    )
                )
                self.assertFalse(
                    connection.scalar(select(settings_table.c.catalog_auto_link))
                )
            manual = editor.put(
                f"/api/v1/catalog/items/{manual_item}/link",
                json={"product_id": str(manual_product)},
            )
            self.assertEqual(manual.status_code, 200, manual.text)
            initial = preview()
            self.assertFalse(initial["enabled"])
            self.assertEqual(viewer.get(f"{prefix}/preview").status_code, 403)

            source_rows = evidence(
                (
                    "AUTO-ORIGIN-PRODUCT",
                    "AUTO-ORIGIN-PRODUCT",
                    "首批资料",
                    "原始记录1",
                    "",
                    "",
                    "",
                    account_key,
                    "AUTO-ORIGIN",
                    "UID-ORIGIN",
                    "JZ-ORIGIN",
                ),
                (
                    "AUTO-VERIFIED-SPEC",
                    "AUTO-VERIFIED-SPEC",
                    "旧系统",
                    "旧商品 2",
                    "M1",
                    "黑色",
                    "硅胶",
                ),
                (
                    "AUTO-DIFFERENT-SPEC",
                    "AUTO-DIFFERENT-SPEC",
                    "旧系统",
                    "旧商品 3",
                    "M1",
                    "白色",
                    "硅胶",
                ),
                (
                    "AUTO-DUPLICATE-NAME",
                    "AUTO-DUPLICATE-NAME",
                    "首批资料",
                    "记录 4",
                    "M1",
                    "黑色",
                    "硅胶",
                ),
                (
                    "AUTO-LEGACY-PENDING",
                    "AUTO-LEGACY-PENDING",
                    "旧系统",
                    "旧商品 5",
                    "M1",
                    "黑色",
                    "硅胶",
                ),
                (
                    "AUTO-VERIFIED-SPEC",
                    "AUTO-VERIFIED-SPEC",
                    "首批资料",
                    "不同于仓库原关系的记录",
                    "",
                    "",
                    "",
                    account_key,
                    "AUTO-MANUAL",
                    "UID-MANUAL",
                    "JZ-MANUAL",
                ),
            )
            self.assertEqual(
                viewer.post(f"{prefix}/evidence", json=source_rows).status_code, 403
            )
            with self.subTest("imports reject the whole file on a bad row"):
                bad_row = evidence(
                    ("AUTO-VERIFIED-SPEC", "另一个商品", "旧系统", "错误记录", "M1")
                )["text"].split("\n", 1)[1]
                valid = f"{source_rows['text']}\n{bad_row}"
                rejected = editor.post(f"{prefix}/evidence", json={"text": valid})
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(
                    rejected.json(), {"code": "catalog_evidence_product", "line": 8}
                )
                self.assertEqual(
                    preview()["preview_version"], initial["preview_version"]
                )
            imported = editor.post(f"{prefix}/evidence", json=source_rows)
            self.assertEqual(imported.status_code, 200, imported.text)
            self.assertEqual(
                imported.json(), {"specifications_updated": 4, "origins_added": 2}
            )
            self.assertEqual(
                editor.post(f"{prefix}/evidence", json=source_rows).json(),
                {"specifications_updated": 0, "origins_added": 0},
            )
            obtained = preview()
            self.assertEqual(repeat_catalog(worker).outcomes["catalog_linked"], 0)
            self.assertEqual(
                {
                    row["code"]: row["reason"]
                    for row in obtained["items"]
                    if row["account"] == account_key
                },
                {
                    "JZ-ORIGIN": "verified_origin",
                    "JZ-VERIFIED": "verified_specification",
                    "JZ-DIFFERENT": "specification_mismatch",
                    "JZ-MISSING": "specification_missing",
                    "JZ-DUPLICATE": "ambiguous_name",
                    "JZ-MANUAL": "existing_link_conflict",
                    "JZ-LEGACY": "specification_missing",
                },
            )
            command_body = {
                "preview_version": obtained["preview_version"],
                "request_key": "auto-proof-test",
            }
            self.assertEqual(
                viewer.post(f"{prefix}/confirm", json=command_body).status_code, 403
            )
            outdated = editor.post(
                f"{prefix}/confirm",
                json={
                    **command_body,
                    "preview_version": initial["preview_version"],
                },
            )
            self.assertEqual(outdated.json(), {"code": "catalog_auto_preview_changed"})
            applied = editor.post(f"{prefix}/confirm", json=command_body)
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(
                (applied.json()["linked_count"], applied.json()["enabled"]), (2, True)
            )
            self.assertTrue(
                editor.post(f"{prefix}/confirm", json=command_body).json()["duplicate"]
            )

            renamed = editor.put(
                f"/api/v1/products/{matched_product}/local-sku",
                json={
                    "expected_sku": "AUTO-VERIFIED-SPEC",
                    "local_sku": "AUTO-UPDATED-LOCAL",
                },
            )
            self.assertEqual(renamed.status_code, 200, renamed.text)
            records.extend([legacy, upstream("AFTER", "AUTO-VERIFIED-SPEC")])
            later = repeat_catalog(worker)
            self.assertEqual(later.outcomes["catalog_linked"], 2)
            self.assertEqual(repeat_catalog(worker).outcomes["catalog_linked"], 0)
            # A same-version change in field meaning can leave the displayed text unchanged.
            legacy.update(model="", color="M1", texture="黑色 / 硅胶")
            self.assertEqual(
                repeat_catalog(worker).outcomes["catalog_source_version_conflict"], 1
            )
            self.balance(matched_product, 9, 9)

            with self.engine.connect() as connection:
                self.assertEqual(business_snapshot(connection), baseline)
                link = tables["catalog_link"]
                rows = dict(
                    connection.execute(
                        select(item_table.c.code, link.c.product_id)
                        .join(link, link.c.item_id == item_table.c.id)
                        .where(item_table.c.source_account_id == worker.account_id)
                    ).all()
                )
                legacy_row = connection.execute(
                    select(item_table).where(item_table.c.id == legacy_id)
                ).one()
                self.assertTrue(legacy_row.match_conflict)
                self.assertEqual(
                    legacy_row.match_specification,
                    {"model": "M1", "color": "黑色", "texture": "硅胶"},
                )
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(link)
                        .join(item_table, link.c.item_id == item_table.c.id)
                        .where(item_table.c.source_account_id == worker.account_id)
                    ),
                    5,
                )
            self.assertEqual(
                rows,
                {
                    "JZ-ORIGIN": original,
                    "JZ-VERIFIED": matched_product,
                    "JZ-AFTER": matched_product,
                    "JZ-LEGACY": legacy_product,
                    "JZ-MANUAL": manual_product,
                },
            )

    def disable_catalog_auto_fixture(self) -> None:
        settings = app.state.tables["business_settings"]
        with self.engine.begin() as connection:
            connection.execute(
                settings.update()
                .where(settings.c.id == 1)
                .values(catalog_auto_link=False)
            )

    def test_workspace_catalog_auto_link_checks_source_and_evidence_versions(
        self,
    ) -> None:
        tables = app.state.tables
        editor = self.workspace_browser(
            "catalog-review-editor", ((["catalog.read", "catalog.link.manage"], ()),)
        )
        viewer = self.workspace_browser(
            "catalog-review-viewer", ((["catalog.read"], ()),)
        )
        route = "/api/v1/catalog/auto-links"
        account = "catalog-review-fixture"

        def upstream(
            key,
            *,
            name=None,
            model="M1",
            texture="Silicone",
            modified="2026-12-13 01:00:00",
        ):
            return {
                "id": f"SRC-{key}",
                "productUid": f"UID-{key}",
                "productCode": f"SKU-{key}",
                "productName": name or f"REVIEW-{key}",
                "model": model,
                "color": "Black",
                "texture": texture,
                "productStatus": 1,
                "modifyTime": modified,
            }

        by_key = {
            key: upstream(key)
            for key in (
                "ID",
                "UID",
                "AMBIGUOUS",
                "DISAGREE",
                "PROOF",
                "FULL",
                "OLD-PREVIEW",
                "LINKED",
            )
        }
        by_key["AMBIGUOUS-2"] = {**by_key["AMBIGUOUS"], "productUid": "UID-other"}
        by_key["COLOR"] = upstream("COLOR", model="", texture="")
        by_key["NO-TIME"] = upstream("NO-TIME", modified=None)
        for key in ("ID", "UID", "OLD-PREVIEW"):
            by_key[key]["productName"] = f"Remote entry {key}"
        products = {
            key: self.seed_product(
                f"REVIEW-{key}", stores=(1,) if key == "LINKED" else ()
            )
            for key in (*by_key, "OTHER")
            if key != "AMBIGUOUS-2"
        }
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(products["LINKED"], "CATALOG-REVIEW-LOT", 1, 5, "7"),
        )

        columns = (
            "sku",
            "name",
            "source",
            "reference",
            "model",
            "color",
            "texture",
            "account",
            "source_id",
            "source_uid",
            "source_code",
        )

        def evidence(*rows):
            payload = "\n".join(("\t".join(columns), *("\t".join(row) for row in rows)))
            return editor.post(f"{route}/evidence", json={"text": payload})

        def proof(key, model="", color="Black", texture="", *, source="legacy"):
            sku = f"REVIEW-{key}"
            return (
                sku,
                sku,
                source,
                f"{source}-{key}",
                model,
                color,
                texture,
                "",
                "",
                "",
                "",
            )

        def origin(key, *, target=None, source_id=True, uid=True):
            sku = f"REVIEW-{target or key}"
            raw = by_key[key]
            return (
                sku,
                sku,
                "initial",
                f"reference-{key}",
                "",
                "",
                "",
                account,
                raw["id"] if source_id else "",
                raw["productUid"] if uid else "",
                raw["productCode"],
            )

        def preview():
            response = editor.get(f"{route}/preview", params={"limit": 100})
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()
            return data["preview_version"], [
                row for row in data["items"] if row["account"] == account
            ]

        def entry(rows, key):
            return next(row for row in rows if row["code"] == f"SKU-{key}")

        def confirm(version):
            return editor.post(
                f"{route}/confirm",
                json={
                    "preview_version": version,
                    "request_key": "catalog-review-fixture",
                },
            )

        settings = JingzhiSettings("offline-token", account=account)
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "success": True,
                    "code": 0,
                    "data": {"records": list(by_key.values()), "total": len(by_key)},
                },
            )
        )
        with JingzhiClient(settings, transport=transport) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            checkpoint = tables["sync_checkpoint"]
            catalog = tables["catalog_item"]
            link = tables["catalog_link"]
            source = tables["source_account"]

            def cleanup():
                self.disable_catalog_auto_fixture()
                with self.engine.begin() as connection:
                    connection.execute(
                        source.update()
                        .where(source.c.id == worker.account_id)
                        .values(active=False)
                    )

            self.addCleanup(cleanup)

            def sync():
                with self.engine.begin() as connection:
                    connection.execute(
                        checkpoint.update()
                        .where(
                            checkpoint.c.source_account_id == worker.account_id,
                            checkpoint.c.stream == "catalog",
                        )
                        .values(next_run_at=None)
                    )
                result = worker.run("catalog")
                self.assertIsNone(result.error)
                return result.outcomes

            sync()
            imported = evidence(
                origin("ID", uid=False),
                origin("UID", source_id=False),
                origin("AMBIGUOUS", uid=False),
                origin("DISAGREE", uid=False),
                origin("DISAGREE", target="OTHER", source_id=False),
                origin("OLD-PREVIEW"),
                proof("COLOR"),
                proof("FULL"),
                proof("PROOF", "M2", texture="Silicone"),
                proof("NO-TIME", "M2", texture="Silicone"),
                proof("LINKED", "M1", texture="Silicone"),
            )
            self.assertEqual(imported.status_code, 200, imported.text)

            _, rows = preview()
            for key in ("ID", "UID"):
                self.assertEqual(entry(rows, key)["reason"], "verified_origin")
            self.assertEqual(
                [row["reason"] for row in rows if row["code"] == "SKU-AMBIGUOUS"],
                ["origin_ambiguous", "origin_ambiguous"],
            )
            self.assertEqual(entry(rows, "DISAGREE")["reason"], "origin_conflict")
            for key in ("COLOR", "FULL"):
                self.assertEqual(entry(rows, key)["reason"], "specification_missing")

            conflicting = evidence(
                proof("PROOF", "M1", texture="Silicone", source="initial")
            )
            self.assertEqual(conflicting.status_code, 422)
            self.assertEqual(
                conflicting.json(), {"code": "catalog_evidence_conflict", "line": 2}
            )
            self.assertEqual(
                evidence(
                    proof("PROOF", "M2", texture="Silicone", source="initial")
                ).json()["specifications_updated"],
                0,
            )
            self.assertEqual(
                evidence(proof("FULL", "M1", color="", texture="Silicone")).json()[
                    "code"
                ],
                "catalog_evidence_incomplete",
            )
            self.assertEqual(
                evidence(proof("FULL", "M1", texture="Silicone")).json()[
                    "specifications_updated"
                ],
                1,
            )
            version, rows = preview()
            self.assertEqual(entry(rows, "PROOF")["reason"], "specification_mismatch")
            self.assertEqual(entry(rows, "FULL")["reason"], "verified_specification")
            by_key["OLD-PREVIEW"].update(
                productName="Changed remote entry",
                model="M2",
                modifyTime="2026-12-14 01:00:00",
            )
            self.assertEqual(sync()["catalog_linked"], 0)
            outdated = confirm(version)
            self.assertEqual(outdated.status_code, 409)
            self.assertEqual(outdated.json()["code"], "catalog_auto_preview_changed")
            current_version, rows = preview()
            self.assertNotEqual(current_version, version)
            self.assertEqual(entry(rows, "OLD-PREVIEW")["name"], "Changed remote entry")
            applied = confirm(current_version)
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(applied.json()["linked_count"], 5)

            by_key["NO-TIME"]["model"] = "M2"
            by_key["LINKED"]["model"] = "M2"
            outcome = sync()
            self.assertEqual(outcome["catalog_source_version_conflict"], 2)
            self.assertEqual(outcome["catalog_linked"], 0)
            _, rows = preview()
            self.assertFalse(entry(rows, "NO-TIME")["linked"])
            self.assertEqual(entry(rows, "NO-TIME")["reason"], "source_conflict")
            observed = entry(rows, "LINKED")
            self.assertEqual(observed["product_id"], str(products["LINKED"]))
            self.assertEqual(observed["source_conflict"]["fields"]["model"], "M2")
            link_route = f"/api/v1/catalog/items/{observed['id']}/link-review"

            def decision(row, target, reason):
                return {
                    "expected_link_id": row["link_id"],
                    "review_version": row["review_version"],
                    "product_id": str(products[target]),
                    "reason": reason,
                }

            original_decision = decision(
                observed, "LINKED", "Keep the original verified product"
            )
            self.assertEqual(
                viewer.put(link_route, json=original_decision).status_code, 403
            )
            by_key["LINKED"]["model"] = "M3"
            sync()
            self.assertEqual(
                editor.put(link_route, json=original_decision).json()["code"],
                "catalog_link_review_changed",
            )
            _, rows = preview()
            keep = decision(
                entry(rows, "LINKED"), "LINKED", "Keep after checking the updated model"
            )
            self.assertTrue(editor.put(link_route, json=keep).json()["changed"])
            self.assertFalse(editor.put(link_route, json=keep).json()["changed"])
            sync()
            _, rows = preview()
            self.assertNotIn("SKU-LINKED", {row["code"] for row in rows})

            by_key["LINKED"]["model"] = "M4"
            sync()
            _, rows = preview()
            reassign = decision(
                entry(rows, "LINKED"),
                "OTHER",
                "Use the newly verified physical product",
            )
            self.assertTrue(editor.put(link_route, json=reassign).json()["changed"])
            self.assertFalse(editor.put(link_route, json=reassign).json()["changed"])
            sync()
            _, rows = preview()
            self.assertNotIn("SKU-LINKED", {row["code"] for row in rows})

            revisions, journal = link.c.revision, tables["audit_log"]
            components, rules = tables["sku_component"], tables["sku_rule"]
            with self.engine.connect() as connection:
                catalog_records = connection.execute(
                    select(
                        catalog.c.code, catalog.c.id, catalog.c.match_specification
                    ).where(catalog.c.source_account_id == worker.account_id)
                ).all()
                for row in catalog_records:
                    if row.code == "SKU-NO-TIME":
                        self.assertEqual(row.match_specification["model"], "M1")
                        self.assertIsNone(
                            connection.scalar(
                                select(link.c.id).where(link.c.item_id == row.id)
                            )
                        )
                item_id = int(observed["id"])
                self.assertEqual(
                    connection.execute(
                        select(revisions, link.c.product_id)
                        .where(link.c.item_id == item_id)
                        .order_by(revisions)
                    ).all(),
                    [
                        (1, products["LINKED"]),
                        (2, products["LINKED"]),
                        (3, products["OTHER"]),
                    ],
                )
                logged = connection.execute(
                    select(journal.c.before_values, journal.c.after_values)
                    .where(
                        journal.c.action == "settings.catalog.link.review",
                        journal.c.entity_id == str(item_id),
                    )
                    .order_by(journal.c.id)
                ).all()
                self.assertEqual(
                    [row.after_values["review"]["reason"] for row in logged],
                    [keep["reason"], reassign["reason"]],
                )
                self.assertEqual(logged[1].before_values["local_sku"], "REVIEW-LINKED")
                self.assertEqual(logged[1].after_values["local_sku"], "REVIEW-OTHER")
                self.assertEqual(
                    connection.scalar(
                        select(components.c.product_id)
                        .join(rules, rules.c.id == components.c.rule_id)
                        .where(
                            rules.c.store_id == 1, rules.c.sales_sku == "REVIEW-LINKED"
                        )
                    ),
                    products["LINKED"],
                )
            by_key["NO-TIME"]["modifyTime"] = "2026-12-15 01:00:00"
            self.assertEqual(sync()["catalog_linked"], 1)
            self.assertEqual(sync()["catalog_linked"], 0)
            self.balance(products["LINKED"], 5, 5)

    def test_workspace_catalog_seed_recovers_verified_source_automatically(
        self,
    ) -> None:
        tables = app.state.tables
        account, shop = "catalog-seed-autolink", "79150000002"
        original, later, duplicate, manual = (
            "SEED-ORIGINAL",
            "SEED-LATER",
            "SEED-DUP",
            "SEED-MANUAL",
        )
        names = {
            original: "界面原始物料",
            later: "后续同步物料",
            duplicate: "同编码物料",
            manual: "人工已关联物料",
        }
        seed = CatalogSeed.model_validate(
            {
                "business_start_at": START.replace(tzinfo=UTC),
                "business_timezone": "Asia/Shanghai",
                "jingzhi_account": account,
                "stores": [
                    {
                        "platform": "demo",
                        "shop_uid": shop,
                        "name": shop,
                        "currency": "CNY",
                        "currency_from": "2026-01-01",
                    }
                ],
                "products": [
                    {
                        "sku": code,
                        "name": name,
                        "jingzhi_identity": {
                            "id": f"FIRST-{code}",
                            "productUid": f"UID-{code}",
                            "productCode": code,
                        },
                    }
                    for code, name in names.items()
                ],
                "sku_rules": [
                    {
                        "platform": "demo",
                        "shop_uid": shop,
                        "sales_sku": f"SELL-{code}",
                        "components": [
                            {"product_sku": code, "role": "sale", "units_per_pack": 1}
                        ],
                    }
                    for code in names
                ],
            }
        )
        write_transaction(
            self.engine,
            lambda connection: initialize_catalog(
                connection, tables, seed, "fifo-test"
            ),
        )
        editor = self.workspace_browser(
            "catalog-seed-editor",
            (
                (
                    [
                        "catalog.read",
                        "catalog.link.manage",
                        "catalog.product_sku.manage",
                    ],
                    (),
                ),
            ),
        )
        product, catalog, origin, link = (
            tables[name]
            for name in (
                "product",
                "catalog_item",
                "catalog_origin_evidence",
                "catalog_link",
            )
        )
        with self.engine.connect() as connection:
            ids = dict(
                connection.execute(
                    select(product.c.local_sku, product.c.id).where(
                        product.c.local_sku.in_(names)
                    )
                ).all()
            )
        renamed = editor.put(
            f"/api/v1/products/{ids[original]}/local-sku",
            json={"expected_sku": original, "local_sku": "SEED-RENAMED"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        bystander = self.seed_product(original, stores=())
        with self.engine.begin() as connection:
            connection.execute(
                product.update()
                .where(product.c.id == bystander)
                .values(name=names[original])
            )
        self.success(
            "POST", RECEIPTS, self.receipt(ids[original], "FIRST-SEED-LOT", 1, 4, "7")
        )

        def upstream(code, suffix=""):
            return {
                "id": f"FIRST-{code}{suffix}",
                "productUid": f"UID-{code}{suffix}",
                "productCode": code,
                "productName": names[code],
                "model": "M1",
                "color": "Black",
                "texture": "Silicone",
                "productStatus": 1,
                "modifyTime": "2026-12-13 01:00:00",
            }

        records = [upstream(code) for code in (original, duplicate, manual)]
        records.append(upstream(duplicate, "-2"))
        path = Path(self.enterContext(TemporaryDirectory())) / "first-catalog.json"
        path.write_text("invalid", encoding="utf-8")
        settings = JingzhiSettings("offline-token", account=account)
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "success": True,
                    "code": 0,
                    "data": {"records": records, "total": len(records)},
                },
            )
        )
        with JingzhiClient(settings, transport=transport) as client:
            worker = JingzhiWorker(
                self.engine,
                tables,
                client,
                settings,
                "fifo-test",
                first_catalog_path=path,
            )
            checkpoint = tables["sync_checkpoint"]
            source, store = tables["source_account"], tables["store"]
            business = tables["business_settings"]

            def cleanup():
                self.disable_catalog_auto_fixture()
                with self.engine.begin() as connection:
                    connection.execute(
                        source.update()
                        .where(source.c.id == worker.account_id)
                        .values(active=False)
                    )
                    connection.execute(
                        store.update()
                        .where(store.c.external_store_id == shop)
                        .values(active=False)
                    )

            self.addCleanup(cleanup)

            def sync():
                with self.engine.begin() as connection:
                    connection.execute(
                        checkpoint.update()
                        .where(
                            checkpoint.c.source_account_id == worker.account_id,
                            checkpoint.c.stream == "catalog",
                        )
                        .values(next_run_at=None)
                    )
                result = worker.run("catalog")
                self.assertIsNone(result.error)
                return result.outcomes

            first = sync()
            self.assertEqual(first["catalog_seed_invalid"], 1)
            self.assertEqual(first["catalog_inserted"], 4)
            self.assertEqual(first["catalog_seed_evidence_added"], 0)
            with self.engine.connect() as connection:
                item_id = connection.scalar(
                    select(catalog.c.id).where(
                        catalog.c.source_account_id == worker.account_id,
                        catalog.c.code == manual,
                    )
                )
            manual_response = editor.put(
                f"/api/v1/catalog/items/{item_id}/link",
                json={"product_id": str(bystander)},
            )
            self.assertEqual(manual_response.status_code, 200, manual_response.text)
            path.write_text(seed.model_dump_json(), encoding="utf-8")
            prepared = sync()
            self.assertEqual(prepared["catalog_seed_evidence_added"], 1)
            self.assertEqual(prepared["catalog_linked"], 0)
            preview = editor.get("/api/v1/catalog/auto-links/preview").json()
            self.assertIn(
                (original, str(ids[original]), "verified_origin"),
                [
                    (row["code"], row["product_id"], row["reason"])
                    for row in preview["items"]
                ],
            )
            with self.engine.begin() as connection:
                connection.execute(
                    business.update()
                    .where(business.c.id == 1)
                    .values(catalog_auto_link=True)
                )
            records.append(upstream(later))
            applied = sync()
            self.assertEqual(applied["catalog_seed_evidence_added"], 1)
            self.assertEqual(applied["catalog_linked"], 2)
            repeated = sync()
            self.assertEqual(
                (repeated["catalog_seed_evidence_added"], repeated["catalog_linked"]),
                (0, 0),
            )
            with self.engine.connect() as connection:
                linked_rows = connection.execute(
                    select(catalog.c.id, catalog.c.code, link.c.product_id)
                    .join(link, link.c.item_id == catalog.c.id)
                    .where(catalog.c.source_account_id == worker.account_id)
                ).all()
                self.assertEqual(len(linked_rows), 3)
                self.assertEqual(
                    {row.code: row.product_id for row in linked_rows},
                    {original: ids[original], later: ids[later], manual: bystander},
                )
                proofs = connection.scalars(
                    select(origin.c.proof).where(
                        origin.c.source_account_id == worker.account_id
                    )
                ).all()
                self.assertEqual(
                    {proof["identity"]["productCode"] for proof in proofs},
                    {original, later},
                )
                self.assertEqual(len(proofs), 2)
                self.assertEqual(len({proof["seed_receipt_id"] for proof in proofs}), 1)
                journal = tables["audit_log"]
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(journal)
                        .where(
                            journal.c.action == "settings.catalog.link.auto",
                            journal.c.entity_id.in_(
                                [str(row.id) for row in linked_rows]
                            ),
                        )
                    ),
                    2,
                )
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(journal)
                        .where(
                            journal.c.action == "settings.catalog.evidence.origin",
                            journal.c.after_values["source_account_id"].as_string()
                            == str(worker.account_id),
                        )
                    ),
                    2,
                )
            self.balance(ids[original], 4, 4)

    def test_workspace_catalog_seed_blocks_untrusted_sources_and_duplicate_codes(
        self,
    ) -> None:
        tables = app.state.tables
        account, shop = "catalog-seed-conflicts", "79150000012"
        first, second, reused, late, malformed, legacy = (
            "SEED-CHECK-A",
            "SEED-CHECK-B",
            "SEED-REUSED",
            "SEED-LATE-DUP",
            "SEED-MALFORMED-DUP",
            "SEED-LEGACY",
        )
        names = {
            code: code for code in (first, second, reused, late, malformed, legacy)
        }
        names[first] = names[second] = "首批同名变体"

        def identity(code, suffix=""):
            return {
                "id": f"ID-{code}{suffix}",
                "productUid": f"UID-{code}{suffix}",
                "productCode": code,
            }

        def catalog_row(code, suffix=""):
            return {
                **identity(code, suffix),
                "productName": names[code],
                "productStatus": 1,
                "modifyTime": "2026-12-13 01:00:00",
                "model": "M1",
                "color": "Black",
                "texture": "Silicone",
            }

        seed = CatalogSeed.model_validate(
            {
                "business_start_at": START.replace(tzinfo=UTC),
                "business_timezone": "Asia/Shanghai",
                "jingzhi_account": account,
                "stores": [
                    {
                        "platform": "demo",
                        "shop_uid": shop,
                        "name": shop,
                        "currency": "CNY",
                        "currency_from": "2026-01-01",
                    }
                ],
                "products": [
                    {
                        "sku": code,
                        "name": name,
                        "jingzhi_identity": identity(code) if code != legacy else None,
                    }
                    for code, name in names.items()
                ],
                "sku_rules": [
                    {
                        "platform": "demo",
                        "shop_uid": shop,
                        "sales_sku": f"SELL-{code}",
                        "components": [
                            {"product_sku": code, "role": "sale", "units_per_pack": 1}
                        ],
                    }
                    for code in names
                ],
            }
        )
        for _ in range(2):
            write_transaction(
                self.engine,
                lambda connection: initialize_catalog(
                    connection, tables, seed, "fifo-test"
                ),
            )
        editor = self.workspace_browser(
            "catalog-seed-conflicts-editor",
            ((["catalog.read", "catalog.link.manage"], ()),),
        )
        route = "/api/v1/catalog/auto-links"
        catalog, product, origin, journal, link, checkpoint, business, source, store = (
            tables[name]
            for name in (
                "catalog_item",
                "product",
                "catalog_origin_evidence",
                "audit_log",
                "catalog_link",
                "sync_checkpoint",
                "business_settings",
                "source_account",
                "store",
            )
        )
        with self.engine.connect() as connection:
            ids = dict(
                connection.execute(
                    select(product.c.local_sku, product.c.id).where(
                        product.c.local_sku.in_(names)
                    )
                ).all()
            )

        path = Path(self.enterContext(TemporaryDirectory())) / "first-catalog.json"
        swapped = seed.model_dump(mode="json")
        swapped["sku_rules"][0]["components"][0]["product_sku"] = second
        swapped["sku_rules"][1]["components"][0]["product_sku"] = first
        path.write_text(json.dumps(swapped), encoding="utf-8")
        records = [catalog_row(first), catalog_row(second)]
        settings = JingzhiSettings("offline-token", account=account)
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "success": True,
                    "code": 0,
                    "data": {"records": records, "total": len(records)},
                },
            )
        )

        with JingzhiClient(settings, transport=transport) as client:
            worker = JingzhiWorker(
                self.engine,
                tables,
                client,
                settings,
                "fifo-test",
                first_catalog_path=path,
            )

            def cleanup():
                self.disable_catalog_auto_fixture()
                with self.engine.begin() as connection:
                    connection.execute(
                        source.update()
                        .where(source.c.id == worker.account_id)
                        .values(active=False)
                    )
                    connection.execute(
                        store.update()
                        .where(store.c.external_store_id == shop)
                        .values(active=False)
                    )

            self.addCleanup(cleanup)

            def sync():
                with self.engine.begin() as connection:
                    connection.execute(
                        checkpoint.update()
                        .where(
                            checkpoint.c.source_account_id == worker.account_id,
                            checkpoint.c.stream == "catalog",
                        )
                        .values(next_run_at=None)
                    )
                result = worker.run("catalog")
                self.assertIsNone(result.error)
                return result.outcomes

            def preview():
                response = editor.get(f"{route}/preview", params={"limit": 100})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                return body["preview_version"], [
                    row for row in body["items"] if row["account"] == account
                ]

            def confirm(version):
                return editor.post(
                    f"{route}/confirm",
                    json={"preview_version": version, "request_key": "seed-conflicts"},
                )

            with self.engine.begin() as connection:
                connection.execute(
                    business.update()
                    .where(business.c.id == 1)
                    .values(catalog_auto_link=True)
                )
            rejected = sync()
            self.assertEqual(rejected["catalog_seed_changed"], 1)
            self.assertEqual(
                (rejected["catalog_seed_evidence_added"], rejected["catalog_linked"]),
                (0, 0),
            )
            self.disable_catalog_auto_fixture()

            path.write_text(seed.model_dump_json(), encoding="utf-8")
            invalid_sibling = {"productCode": malformed, "productName": ""}
            invalid_same_identity = {**catalog_row(malformed), "productName": ""}
            records.extend(
                [
                    catalog_row(reused, "-REPLACEMENT"),
                    catalog_row(late),
                    catalog_row(malformed),
                    invalid_sibling,
                    invalid_same_identity,
                    catalog_row(legacy),
                ]
            )
            observed = sync()
            self.assertEqual(observed["catalog_identity_invalid"], 1)
            self.assertEqual(observed["catalog_field_invalid"], 1)
            self.assertEqual(
                (observed["catalog_seed_evidence_added"], observed["catalog_linked"]),
                (3, 0),
            )

            old_version, rows = preview()
            states = {row["code"]: row["reason"] for row in rows}
            self.assertEqual(
                states,
                {
                    first: "verified_origin",
                    second: "verified_origin",
                    late: "verified_origin",
                    malformed: "source_code_conflict",
                    reused: "seed_identity_conflict",
                    legacy: "specification_missing",
                },
            )
            records.append(
                {**catalog_row(late, "-SIBLING"), "productName": "同编码另一条记录"}
            )
            self.assertEqual(sync()["catalog_seed_evidence_added"], 0)
            new_version, rows = preview()
            self.assertEqual(
                [row["reason"] for row in rows if row["code"] == late],
                ["source_code_conflict"] * 2,
            )
            stale = confirm(old_version)
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json()["code"], "catalog_auto_preview_changed")
            accepted = confirm(new_version)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()["linked_count"], 2)

            records.remove(invalid_sibling)
            records.remove(invalid_same_identity)
            corrected = sync()
            self.assertEqual(
                (corrected["catalog_seed_evidence_added"], corrected["catalog_linked"]),
                (1, 1),
            )
            for _ in range(2):
                repeated = sync()
                self.assertEqual(
                    (
                        repeated["catalog_seed_evidence_added"],
                        repeated["catalog_linked"],
                    ),
                    (0, 0),
                )
            with self.engine.connect() as connection:
                self.assertEqual(
                    dict(
                        connection.execute(
                            select(catalog.c.code, link.c.product_id)
                            .join(link, link.c.item_id == catalog.c.id)
                            .where(catalog.c.source_account_id == worker.account_id)
                        ).all()
                    ),
                    {code: ids[code] for code in (first, second, malformed)},
                )
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(origin)
                        .where(
                            origin.c.source_account_id == worker.account_id,
                        )
                    ),
                    4,
                )
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(journal)
                        .where(
                            journal.c.action == "settings.catalog.bootstrap",
                            journal.c.after_values["source_account_id"].as_string()
                            == str(worker.account_id),
                        )
                    ),
                    1,
                )

            _, rows = preview()
            self.assertEqual(
                {(row["code"], row["reason"]) for row in rows},
                {
                    (late, "source_code_conflict"),
                    (reused, "seed_identity_conflict"),
                    (legacy, "specification_missing"),
                },
            )

    def test_workspace_catalog_direct_order_identity_needs_unique_code_and_specs(
        self,
    ) -> None:
        tables = app.state.tables
        codes = (
            "DIRECT-EXACT",
            "DIRECT-INCOMPLETE",
            "DIRECT-DIFFERENT",
            "DIRECT-DUPLICATE",
            "DIRECT-ORDER-CONFLICT",
            "DIRECT-EXISTING-BINDING",
            "DIRECT-BOUND-ELSEWHERE",
        )
        source = {
            "orderNo": "DIRECT-PROOF",
            "shopOrderNo": "DIRECT-PL",
            "shopSource": "demo",
            "labelRefund": "0",
        }
        specs = {"modelName": "M1", "colorName": "黑色", "textureName": "硅胶"}
        lines = [
            {
                **source,
                **specs,
                "shopUid": "shop-a",
                "goodsNo": str(index),
                "skuCode": code,
                "goodsCount": 1,
            }
            for index, code in enumerate((*codes[:-1], "DIRECT-ORDER-CONFLICT"), 1)
        ]
        lines[1].pop("textureName")
        lines[2]["colorName"] = "白色"
        lines[-1]["colorName"] = "红色"
        details = normalize_details(
            normalize_header({**source, "goodsNumber": len(lines)}), lines
        )
        self.assertNotIn("DIRECT-INCOMPLETE", details.catalog_specifications)
        self.assertNotIn("DIRECT-ORDER-CONFLICT", details.catalog_specifications)

        with self.engine.connect() as connection:
            inserted = {}
            for index, code in enumerate((*codes, "DIRECT-DUPLICATE")):
                item = normalize_catalog(
                    {
                        "id": f"DIRECT-ID-{index}",
                        "productUid": f"DIRECT-UID-{index}",
                        "productCode": code,
                        "productName": f"自动识别测试商品 {index}",
                        "productStatus": 1,
                        "model": "M1",
                        "color": "黑色",
                        "texture": "硅胶",
                    }
                )
                inserted[code] = connection.execute(
                    tables["catalog_item"].insert().values(source_account_id=1, **item)
                ).inserted_primary_key[0]

            product_id = connection.execute(
                tables["product"].insert().values(name="原已核实实物", status="active")
            ).inserted_primary_key[0]
            connection.execute(
                tables["catalog_link"]
                .insert()
                .values(
                    item_id=inserted["DIRECT-BOUND-ELSEWHERE"],
                    product_id=product_id,
                    revision=1,
                    action="link",
                    operator_id=1,
                    recorded_at=START,
                )
            )
            connection.execute(
                tables["catalog_order_sku"]
                .insert()
                .values(
                    source_account_id=1,
                    store_id=1,
                    sales_sku="DIRECT-EXISTING-BINDING",
                    item_id=inserted["DIRECT-BOUND-ELSEWHERE"],
                )
            )
            matched = order_catalog_items(
                connection, tables, 1, 1, details.lines, details.catalog_specifications
            )
            self.assertEqual(
                matched,
                {
                    "DIRECT-EXACT": (
                        inserted["DIRECT-EXACT"],
                        "order_code_and_specification",
                    )
                },
            )

    def test_workspace_catalog_receipt_rolls_back_and_reuses_stock_after_code_change(
        self,
    ) -> None:
        store = self.seed_cny_store("catalog-receipt-store")
        editor = self.workspace_browser(
            "catalog-receipt-editor",
            (
                (
                    [
                        "catalog.read",
                        "catalog.link.manage",
                        "inventory.receipt.post",
                        "catalog.product_sku.manage",
                    ],
                    (),
                ),
                (["sales.sku_rule.manage", "sales.orders.read"], (store,)),
            ),
        )
        receiver = self.workspace_browser(
            "catalog-receipt-receiver",
            ((["catalog.read", "inventory.receipt.post"], ()),),
        )
        tables = app.state.tables
        item = tables["catalog_item"]
        raw = {
            "id": "receipt-original",
            "productUid": "receipt-uid",
            "productStatus": 1,
        }
        with self.engine.begin() as connection:
            old_id, new_id = (
                connection.execute(
                    item.insert().values(
                        source_account_id=1,
                        **normalize_catalog(
                            {**raw, "productCode": code, "productName": name}
                        ),
                    )
                ).inserted_primary_key[0]
                for code, name in (
                    ("RC-CATALOG-OLD", "入库样例商品旧名"),
                    ("RC-CATALOG-NEW", "入库样例商品新名"),
                )
            )

        path = "/api/v1/inventory/catalog-receipts"
        command = self.receipt(1, "RC-CATALOG-LOT-01", 1, 20, "5")
        del command["product_id"]
        command.update(catalog_item_id=str(old_id), confirm_new=True)
        self.assertEqual(receiver.post(path, json=command).status_code, 403)
        failed = editor.post(
            path, json={**command, "received_at": "2025-12-31T09:00:00+08:00"}
        )
        self.assertEqual(failed.json()["code"], "receipt_before_business_start")
        product, link = tables["product"], tables["catalog_link"]
        with self.engine.connect() as connection:
            self.assertIsNone(
                connection.scalar(select(link.c.id).where(link.c.item_id == old_id))
            )
            self.assertIsNone(
                connection.scalar(
                    select(product.c.id).where(product.c.name == "入库样例商品旧名")
                )
            )

        receipt = editor.post(path, json=command)
        self.assertEqual(receipt.status_code, 200, receipt.text)
        batch = receipt.json()
        product_id = batch["product_id"]
        self.assertFalse(batch["duplicate"])
        self.assertTrue(receiver.post(path, json=command).json()["duplicate"])
        self.balance(int(product_id), 20, 20)
        sku = editor.put(
            f"/api/v1/products/{product_id}/local-sku",
            json={"local_sku": "LOCAL-CATALOG-RECEIPT", "expected_sku": None},
        )
        self.assertEqual(sku.status_code, 200, sku.text)

        future_receipt = {
            **command,
            "catalog_item_id": str(new_id),
            "batch_no": "RC-CATALOG-LOT-02",
            "received_at": "2026-12-02T09:00:00+08:00",
            "quantity": 10,
        }
        blocked = editor.post(path, json=future_receipt)
        self.assertEqual(blocked.json()["code"], "catalog_product_needs_review")
        future_receipt.update(confirm_new=False, existing_product_id=product_id)
        same_product = editor.post(path, json=future_receipt)
        self.assertEqual(same_product.status_code, 200, same_product.text)
        self.assertEqual(same_product.json()["product_id"], product_id)
        self.assertTrue(editor.post(path, json=future_receipt).json()["duplicate"])
        mapped = editor.put(
            f"/api/v1/products/{product_id}/sales-sku",
            json={
                "store_id": str(store),
                "sales_sku": "RC-CATALOG-NEW-LISTING",
                "units_per_pack": 1,
            },
        )
        self.assertEqual(mapped.status_code, 200, mapped.text)
        sale = self.success(
            "POST",
            SYNC,
            self.order(
                "RC-CATALOG-NEW-LISTING", "RC-CATALOG-SALE", 3, 1, store_id=store
            ),
        )
        self.assertEqual(sale["outcome"], "posted")
        details = editor.get(f"/api/v1/sales-orders/{sale['order_id']}")
        self.assertEqual(details.status_code, 200, details.text)
        (component,) = details.json()["components"]
        self.assertEqual(component["product_id"], product_id)
        self.assertEqual(component["local_sku"], "LOCAL-CATALOG-RECEIPT")
        self.assertNotIn("allocations", component)
        self.assertNotIn("total_cost", details.json())
        # The receipt editor has no cost permission. Verify the actual FIFO
        # allocation independently using the trusted accounting API.
        (priced,) = self.costs(sale)["components"]
        self.assertEqual(priced["allocations"][0]["batch_id"], batch["batch_id"])
        self.balance(int(product_id), 29, 29)

    def test_verified_order_identity_creates_once_without_assuming_pack_size(
        self,
    ) -> None:
        store_key = "catalog-first-order-store"
        store = self.seed_cny_store(store_key)
        editor = self.workspace_browser(
            "catalog-first-order-editor",
            (
                (["catalog.read", "catalog.link.manage", "inventory.receipt.post"], ()),
                (["sales.sku_rule.manage"], (store,)),
            ),
        )
        catalog = {
            "FIRST-ITEM": "首单触发建档测试商品",
            "SAME-SPELLING": "销售编码碰巧相同的测试商品",
            "RACE-ITEM": "首单和入库并发测试商品",
        }
        order_skus = {"FIRST": "FIRST-LISTING", "LATE": "SAME-SPELLING"}
        tables = app.state.tables

        def transport(request: httpx.Request):
            path = request.url.path.rsplit("/", 1)[1]
            headers = {
                order_no: {
                    "orderNo": f"CATALOG-{order_no}",
                    "shopOrderNo": f"PL-{order_no}",
                    "shopSource": "demo",
                    "labelRefund": "0",
                }
                for order_no in order_skus
            }
            if path == "list":
                data = {
                    "total": len(catalog),
                    "records": [
                        {
                            "id": f"ID-{code}",
                            "productUid": f"UID-{code}",
                            "productCode": code,
                            "productName": name,
                            "productStatus": 1,
                        }
                        for code, name in catalog.items()
                    ],
                }
            elif path == "page":
                data = {
                    "total": len(headers),
                    "records": [
                        {
                            **header,
                            "payTime": "2026-12-02 10:00:00",
                            "modifyTime": "2026-12-02 11:00:00",
                            "goodsNumber": 2,
                            "orderPrice": 30,
                        }
                        for header in headers.values()
                    ],
                }
            else:
                self.assertEqual(path, "goods")
                key = json.loads(request.content)["orderNo"].removeprefix("CATALOG-")
                data = [
                    {
                        **headers[key],
                        "shopUid": store_key,
                        "goodsNo": "001",
                        "skuCode": order_skus[key],
                        "goodsCount": 2,
                    }
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def catalog_row(code):
            response = editor.get("/api/v1/catalog/items", params={"search": code})
            self.assertEqual(response.status_code, 200, response.text)
            (row,) = response.json()["items"]
            return row

        def verify(code, sku):
            result = editor.put(
                f"/api/v1/catalog/items/{catalog_row(code)['id']}/order-sku",
                json={"store_id": str(store), "sales_sku": sku, "confirm_new": True},
            )
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        settings = JingzhiSettings("offline-token", account="catalog-first-use-test")
        window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))
        with JingzhiClient(
            settings, transport=httpx.MockTransport(transport)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            self.assertIsNone(worker.run("catalog").error)
            self.assertTrue(verify("FIRST-ITEM", order_skus["FIRST"])["changed"])
            self.assertFalse(verify("FIRST-ITEM", order_skus["FIRST"])["changed"])
            self.assertIsNone(catalog_row("FIRST-ITEM")["product_id"])

            pending = worker.run("orders", window)
            self.assertEqual((pending.error, pending.applied_count), (None, 0))
            first = catalog_row("FIRST-ITEM")
            product_id = first["product_id"]
            self.assertIsNotNone(product_id)
            self.assertIsNone(first["local_sku"])
            self.assertIsNone(catalog_row("SAME-SPELLING")["product_id"])
            self.assertEqual(
                self.order_ledger(worker)["CATALOG-FIRST"],
                ("pending", "none", "sku_unmapped", 0, 0),
            )
            self.balance(int(product_id), 0, 0)
            repeated = worker.run("orders", window)
            self.assertEqual(repeated.outcomes["duplicate"], 2)
            self.assertEqual(catalog_row("FIRST-ITEM")["product_id"], product_id)

            verify("SAME-SPELLING", order_skus["LATE"])
            repair = worker.run(SKU_RETRY)
            self.assertEqual((repair.error, repair.applied_count), (None, 0))
            self.assertIsNotNone(catalog_row("SAME-SPELLING")["product_id"])
            self.assertIsNone(worker.run(SKU_RETRY))

            received = self.receipt(1, "CATALOG-FIRST-LOT", 1, 20, "7")
            del received["product_id"]
            received.update(
                catalog_item_id=first["id"], expected_link_id=first["link_id"]
            )
            receipt_path = "/api/v1/inventory/catalog-receipts"
            received = editor.post(receipt_path, json=received)
            self.assertEqual(received.status_code, 200, received.text)
            self.assertEqual(received.json()["product_id"], product_id)
            mapped = editor.put(
                f"/api/v1/products/{product_id}/sales-sku",
                json={
                    "store_id": str(store),
                    "sales_sku": order_skus["FIRST"],
                    "units_per_pack": 3,
                },
            )
            self.assertEqual(mapped.status_code, 200, mapped.text)
            posted = worker.run(SKU_RETRY)
            self.assertEqual((posted.error, posted.applied_count), (None, 1))
            self.assertEqual(
                self.order_ledger(worker)["CATALOG-FIRST"],
                ("posted", "none", None, 1, -6),
            )
            self.assertIsNone(worker.run(SKU_RETRY))
            self.balance(int(product_id), 14, 14)

            order_skus["RACE"] = "RACE-LISTING"
            verify("RACE-ITEM", order_skus["RACE"])
            item_id = catalog_row("RACE-ITEM")["id"]
            command = self.receipt(1, "CATALOG-RACE-LOT", 1, 8, "8")
            del command["product_id"]
            command.update(catalog_item_id=item_id, confirm_new=True)
            barrier = Barrier(2)

            def sync_orders():
                barrier.wait(timeout=10)
                return worker.run("orders", window)

            def receive_order_item():
                barrier.wait(timeout=10)
                return editor.post(receipt_path, json=command)

            with ThreadPoolExecutor(max_workers=2) as pool:
                sync = pool.submit(sync_orders)
                arrival = pool.submit(receive_order_item)
                self.assertIsNone(sync.result(timeout=30).error)
                receipt = arrival.result(timeout=30)
            self.assertEqual(receipt.status_code, 200, receipt.text)
            self.assertEqual(
                receipt.json()["product_id"], catalog_row("RACE-ITEM")["product_id"]
            )
            self.assertTrue(editor.post(receipt_path, json=command).json()["duplicate"])
            self.balance(int(receipt.json()["product_id"]), 8, 8)
            product = tables["product"]
            with self.engine.connect() as connection:
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(product)
                        .where(product.c.name == catalog["RACE-ITEM"])
                    ),
                    1,
                )

    def test_workspace_catalog_links_and_sales_sku_post_once(self) -> None:
        store_a = self.seed_cny_store("catalog-mapping-store-a")
        store_b = self.seed_cny_store("catalog-mapping-store-b")
        existing_sku = "CATALOG-MANAGEMENT-EXISTING"
        new_sku = "CATALOG-MANAGEMENT-NEW"
        order_sku = "CATALOG-MANAGEMENT-SALES"
        existing_product = self.seed_product(existing_sku, stores=())
        tables = app.state.tables
        with self.engine.begin() as connection:
            catalog_ids = [
                connection.execute(
                    tables["catalog_item"]
                    .insert()
                    .values(
                        source_account_id=1,
                        source_key=code,
                        code=code,
                        name=name,
                        status="active",
                        content_hash="0" * 64,
                    )
                ).lastrowid
                for code, name in (
                    ("CATALOG-MANAGEMENT-ITEM-A", "精致现有物料"),
                    ("CATALOG-MANAGEMENT-ITEM-B", "精致新物料"),
                )
            ]

        editor = self.workspace_browser(
            "catalog-management-editor",
            (
                (["catalog.read", "catalog.link.manage", "sales.orders.read"], ()),
                (["sales.sku_rule.manage"], (store_a,)),
            ),
        )
        store_editor = self.workspace_browser(
            "catalog-management-store-b",
            ((["catalog.read"], ()), (["sales.sku_rule.manage"], (store_b,))),
        )
        catalog_path = "/api/v1/catalog/items"
        pending_search = {"unlinked_only": True, "search": "CATALOG-MANAGEMENT-ITEM"}
        pending = editor.get(catalog_path, params=pending_search).json()["items"]
        self.assertEqual({row["id"] for row in pending}, set(map(str, catalog_ids)))
        link_a, link_b = [f"{catalog_path}/{row_id}/link" for row_id in catalog_ids]
        existing_choice = {"product_id": str(existing_product)}
        self.assertEqual(
            store_editor.put(link_a, json=existing_choice).status_code, 403
        )
        linked_a = editor.put(link_a, json=existing_choice)
        self.assertEqual(linked_a.status_code, 200, linked_a.text)
        self.assertEqual(linked_a.json()["product_id"], str(existing_product))
        self.assertTrue(linked_a.json()["changed"])
        self.assertFalse(editor.put(link_a, json=existing_choice).json()["changed"])

        def new_choice(code):
            return {"new_product": {"name": "本地新物料", "local_sku": code}}

        self.assertEqual(
            editor.put(link_b, json=new_choice(existing_sku)).json()["code"],
            "product_sku_exists",
        )
        linked_b = editor.put(link_b, json=new_choice(new_sku))
        self.assertEqual(linked_b.status_code, 200, linked_b.text)
        self.assertTrue(linked_b.json()["changed"])
        new_product = int(linked_b.json()["product_id"])
        self.assertEqual(
            editor.put(link_b, json=new_choice(new_sku)).json(),
            {**linked_b.json(), "changed": False},
        )
        self.assertEqual(
            editor.put(link_a, json={"product_id": str(new_product)}).json()["code"],
            "catalog_item_already_linked",
        )
        self.assertEqual(
            editor.get(catalog_path, params=pending_search).json()["items"], []
        )
        products = editor.get("/api/v1/products", params={"search": new_sku}).json()[
            "items"
        ]
        self.assertEqual([row["id"] for row in products], [str(new_product)])

        for product_id, suffix in ((existing_product, "A"), (new_product, "B")):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product_id, f"CATALOG-MANAGEMENT-LOT-{suffix}", 1, 12, "7"
                ),
            )
        mapping_a = f"/api/v1/products/{existing_product}/sales-sku"
        mapping_b = f"/api/v1/products/{new_product}/sales-sku"
        rule_a = {"store_id": str(store_a), "sales_sku": order_sku, "units_per_pack": 2}
        rule_b = {"store_id": str(store_b), "sales_sku": order_sku, "units_per_pack": 3}
        self.assertEqual(editor.put(mapping_b, json=rule_b).status_code, 403)
        mapped_a = editor.put(mapping_a, json=rule_a)
        self.assertEqual(mapped_a.status_code, 200, mapped_a.text)
        self.assertTrue(mapped_a.json()["changed"])
        self.assertEqual(
            editor.put(mapping_a, json=rule_a).json(),
            {**mapped_a.json(), "changed": False},
        )
        self.assertEqual(
            editor.put(mapping_a, json={**rule_a, "units_per_pack": 4}).json()["code"],
            "catalog_sku_component_conflict",
        )
        order_a = self.order(
            order_sku, "CATALOG-MANAGEMENT-ORDER-A", 2, 3, store_id=store_a
        )
        applied = self.success("POST", SYNC, order_a)
        self.assertEqual(applied["outcome"], "posted")
        self.balance(existing_product, 6, 6)
        repeated = self.success("POST", SYNC, order_a)
        self.assertEqual(
            (repeated["order_id"], repeated["outcome"]),
            (applied["order_id"], "duplicate"),
        )
        self.balance(existing_product, 6, 6)

        order_no = "CATALOG-MANAGEMENT-ORDER-B"
        refund_order = "CATALOG-MANAGEMENT-REFUND-B"
        unrelated = "CATALOG-MANAGEMENT-UNRELATED-B"
        upstream = {order_no: "0", refund_order: "0"}
        detail_requests = []

        def common(number):
            return {
                "orderNo": number,
                "shopOrderNo": number,
                "shopSource": "demo",
                "labelRefund": upstream[number],
            }

        def transport(request: httpx.Request):
            payload = json.loads(request.content)
            if request.url.path.endswith("/order/page"):
                headers = []
                for number, flag in upstream.items():
                    modified = (
                        "2026-12-02 12:00:00" if flag == "2" else "2026-12-02 11:00:00"
                    )
                    if payload["startTime"] <= modified <= payload["endTime"]:
                        headers.append(
                            {
                                **common(number),
                                "payTime": "2026-12-02 10:00:00",
                                "modifyTime": modified,
                                "orderPrice": 150,
                                "goodsNumber": 2,
                            }
                        )
                data = {"total": len(headers), "records": headers}
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                number = payload["orderNo"]
                detail_requests.append(number)
                detail = {
                    **common(number),
                    "shopUid": "catalog-mapping-store-b",
                    "goodsNo": "001",
                    "skuCode": order_sku,
                    "goodsCount": 2,
                }
                data = [detail]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def unresolved_skus():
            response = editor.get("/api/v1/workspace/jingzhi/orders")
            self.assertEqual(response.status_code, 200, response.text)
            return sum(
                entry["count"]
                for entry in response.json().get("pending_mappings", [])
                if entry["reason_code"] == "sku_unmapped"
            )

        baseline = unresolved_skus()
        settings = JingzhiSettings("offline-token", account="catalog-management-test")
        with JingzhiClient(
            settings, transport=httpx.MockTransport(transport)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))
            first = worker.run("orders", window)
            self.assertEqual((first.error, first.outcomes["sku_unmapped"]), (None, 2))
            self.assertEqual(unresolved_skus(), baseline + 2)
            first_repeat = worker.run("orders", window)
            self.assertEqual(first_repeat.outcomes["duplicate"], 2)
            self.assertEqual(unresolved_skus(), baseline + 2)
            self.assertIsNone(worker.run(SKU_RETRY))
            self.balance(new_product, 12, 12)

            matched = editor.get(
                f"/api/v1/stores/{store_b}/orders", params={"search": order_no}
            )
            self.assertEqual(matched.status_code, 200, matched.text)
            (pending_order,) = matched.json()["items"]
            result = {"order_id": pending_order["id"]}
            pending_detail = self.costs(result)
            self.assertEqual(pending_detail["reason_code"], "sku_unmapped")
            self.assertEqual(
                pending_detail["source_lines"],
                [{"source_line_key": "001", "sales_sku": order_sku, "packs": 2}],
            )

            mapped_b = store_editor.put(mapping_b, json=rule_b)
            self.assertEqual(mapped_b.status_code, 200, mapped_b.text)
            checkpoint = tables["sync_checkpoint"]
            with self.engine.begin() as connection:
                connection.execute(
                    checkpoint.update()
                    .where(
                        checkpoint.c.source_account_id == worker.account_id,
                        checkpoint.c.stream == "orders",
                    )
                    .values(completed_until=datetime(2026, 12, 9, 16))
                )
            upstream[refund_order] = "2"
            upstream[unrelated] = "0"
            detail_requests.clear()
            with patch(
                "fifo_app.jingzhi_sync.utc_now", return_value=datetime(2026, 12, 10, 16)
            ):
                for stream in ("orders", "order_history"):
                    routine = worker.run(stream)
                    self.assertEqual((routine.error, routine.read_count), (None, 0))
                synced = worker.run(SKU_RETRY)
            self.assertEqual((synced.error, synced.applied_count), (None, 1))
            self.assertCountEqual(detail_requests, [order_no, refund_order])
            self.assertEqual(unresolved_skus(), baseline)
            self.balance(new_product, 6, 6)
            ledger = self.order_ledger(worker)
            self.assertEqual(
                ledger[refund_order],
                ("pending", "pending", "refund_review_pending", 0, 0),
            )
            self.assertNotIn(unrelated, ledger)
            self.assertIsNone(worker.run(SKU_RETRY))

            fifo = self.costs(result)
            self.assertEqual(Decimal(fifo["actual_cost"]), Decimal(42))
            allocation = fifo["components"][0]["allocations"]
            self.assertEqual([row["quantity"] for row in allocation], [6])

            del upstream[unrelated]
            duplicate = worker.run("orders", window)
            self.assertEqual(
                (
                    duplicate.error,
                    duplicate.applied_count,
                    duplicate.outcomes["duplicate"],
                ),
                (None, 0, 2),
            )
            self.balance(new_product, 6, 6)
            self.assertEqual(self.costs(result), fifo)
            self.assertEqual(
                self.order_ledger(worker)[order_no], ("posted", "none", None, 1, -6)
            )

        with self.engine.connect() as connection:
            log = tables["audit_log"]
            user = tables["app_user"]
            self.assertEqual(
                dict(
                    connection.execute(
                        select(log.c.action, func.count())
                        .where(
                            log.c.action.in_(
                                ("settings.catalog.link", "settings.catalog.sales_sku")
                            ),
                            log.c.actor_id.in_(
                                select(user.c.id).where(
                                    user.c.login_name.in_(
                                        (
                                            "catalog-management-editor",
                                            "catalog-management-store-b",
                                        )
                                    )
                                )
                            ),
                        )
                        .group_by(log.c.action)
                    ).all()
                ),
                {"settings.catalog.link": 2, "settings.catalog.sales_sku": 2},
            )

    def test_workspace_catalog_sku_corrections_version_stock_rules(self) -> None:
        store = self.seed_cny_store("catalog-correction-shop")
        other_store = self.seed_cny_store("catalog-correction-other")
        sku = "CATALOG-CORRECTION-PACK"
        product = self.seed_product("CATALOG-CORRECTION-LOCAL", stores=())
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(product, "CATALOG-CORRECTION-LOT", 1, 20, "5"),
        )
        editor = self.workspace_browser(
            "catalog-correction-user",
            ((["catalog.read"], ()), (["sales.sku_rule.manage"], (store,))),
        )
        rule_path = f"/api/v1/products/{product}/sales-sku"
        inspect_path = f"/api/v1/stores/{store}/sales-sku"
        key = {"sales_sku": sku}
        body = {**key, "store_id": str(store), "units_per_pack": 2}
        self.assertEqual(editor.get(inspect_path, params=key).json(), {"rule": None})
        self.assertEqual(
            editor.get(
                f"/api/v1/stores/{other_store}/sales-sku", params=key
            ).status_code,
            403,
        )
        created = editor.put(rule_path, json=body)
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()

        current = editor.get(inspect_path, params=key).json()["rule"]
        self.assertEqual(
            (current["rule_id"], current["used"], current["editable"]),
            (first["rule_id"], False, True),
        )
        self.assertEqual(current["components"][0]["units_per_pack"], 2)
        change = {**body, "expected_rule_id": first["rule_id"], "units_per_pack": 3}
        corrected = editor.put(rule_path, json=change)
        self.assertEqual(corrected.status_code, 200, corrected.text)
        second = corrected.json()
        self.assertEqual(
            (second["revision"], second["effective_at"]), (2, first["effective_at"])
        )
        self.assertFalse(editor.put(rule_path, json=change).json()["changed"])
        stale = editor.put(rule_path, json={**change, "units_per_pack": 4})
        self.assertEqual(
            (stale.status_code, stale.json()["code"]), (409, "catalog_sku_rule_changed")
        )

        earlier = self.order(sku, "CATALOG-CORRECTION-PRE", 2, 2, store_id=store)
        first_sale = self.success("POST", SYNC, earlier)
        self.assertEqual(first_sale["outcome"], "posted")
        self.balance(product, 14, 14)
        self.assertTrue(editor.get(inspect_path, params=key).json()["rule"]["used"])
        cutover = datetime(2026, 12, 3, 0)
        with patch("fifo_app.catalog_management.utc_now", return_value=cutover):
            changed = editor.put(
                rule_path, json={**body, "expected_rule_id": second["rule_id"]}
            )
        self.assertEqual(changed.status_code, 200, changed.text)
        current = changed.json()
        self.assertEqual(current["revision"], 3)
        self.assertEqual(
            datetime.fromisoformat(current["effective_at"]), cutover.replace(tzinfo=UTC)
        )
        self.assertEqual(self.success("POST", SYNC, earlier)["outcome"], "duplicate")

        late = self.success(
            "POST",
            SYNC,
            self.order(sku, "CATALOG-CORRECTION-LATE", 2, 1, store_id=store),
        )
        newer = self.success(
            "POST",
            SYNC,
            self.order(sku, "CATALOG-CORRECTION-POST", 4, 1, store_id=store),
        )
        self.assertEqual(self.costs(first_sale)["components"][0]["quantity"], 6)
        self.assertEqual(self.costs(late)["components"][0]["quantity"], 3)
        self.assertEqual(self.costs(newer)["components"][0]["quantity"], 2)
        self.balance(product, 9, 9)

    def test_workspace_modules_use_one_asset_version(self) -> None:
        from fifo_app.main import WORKSPACE_ASSETS

        html = httpx.get(f"{self.base}/app/")
        self.assertEqual(html.status_code, 200)
        self.assertEqual(html.headers["cache-control"], "no-cache")
        self.assertIn(f'src="{WORKSPACE_ASSETS}/workspace.js"', html.text)
        self.assertIn(f'href="{WORKSPACE_ASSETS}/workspace.css"', html.text)
        for asset in ("workspace.js", "pages.js", "profit-loss-forms.js"):
            module = httpx.get(f"{self.base}{WORKSPACE_ASSETS}/{asset}")
            self.assertEqual(module.status_code, 200)
            self.assertEqual(module.headers["cache-control"], "no-cache")

    def test_workspace_order_dates_follow_payment_and_each_refund(self) -> None:
        sku = "WORKSPACE-DATE-SKU"
        product = self.seed_product(sku)
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "WORKSPACE-DATE-LOT",
                1,
                15,
                "10",
                received_at="2026-10-01T09:00:00+08:00",
            ),
        )
        sales = {}
        for suffix, shop, paid in (
            ("first", 1, "2026-11-01T00:00:00+08:00"),
            ("last", 1, "2026-11-30T23:59:59.999999+08:00"),
            ("outside", 1, "2026-12-01T00:00:00+08:00"),
            ("other", 2, "2026-11-30T10:00:00+08:00"),
        ):
            body = self.order(
                sku, f"WORKSPACE-DATES-{suffix}", 1, 1, store_id=shop, paid_at=paid
            )
            sales[suffix] = (self.success("POST", SYNC, body)["order_id"], body)

        order_id, snapshot = sales["first"]
        self.success("POST", SYNC, {**snapshot, "refund_state": "refunded"})
        refund_url = f"/api/v1/sales-orders/{order_id}/refunds"
        original = []
        for number, day in enumerate(("2026-11-04", "2026-12-03")):
            context = self.success("GET", refund_url)
            original.append(
                self.success(
                    "POST",
                    refund_url,
                    {
                        "refunded_on": day,
                        "amount": "10.00",
                        "order_revision_no": context["order_revision_no"],
                        "expected_refund_count": number,
                        "request_key": f"workspace-date-{number}",
                    },
                )
            )
        pending = self.success(
            "POST",
            SYNC,
            self.order(
                sku,
                "WORKSPACE-DATES-pending",
                1,
                1,
                paid_at="2026-10-15T10:00:00+08:00",
                refund_state="refunded",
            ),
        )["order_id"]
        browser = self.workspace_browser(
            "date-workspace-reader",
            (
                (["sales.orders.read"], (1, 2)),
                (["sales.refund.confirm"], (1,)),
            ),
        )
        order_detail = browser.get(f"/api/v1/sales-orders/{order_id}")
        self.assertEqual(order_detail.status_code, 200, order_detail.text)
        component = order_detail.json()["components"][0]
        self.assertIsNone(component["product_name"])
        self.assertIsNone(component["local_sku"])
        workspace_orders = "/api/v1/workspace/orders"

        def page_orders(path=workspace_orders, **filters):
            response = browser.get(
                path, params={"search": "WORKSPACE-DATES", **filters}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        month = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
        page_one = page_orders(limit=1, **month)
        next_page = page_orders(before_id=page_one["next_before_id"], **month)
        self.assertEqual(
            {row["id"] for row in page_one["items"] + next_page["items"]},
            {sales[key][0] for key in ("first", "last", "other")},
        )
        self.assertEqual(
            {
                row["id"]
                for row in page_orders("/api/v1/stores/1/orders", **month)["items"]
            },
            {sales[key][0] for key in ("first", "last")},
        )
        self.assertEqual(
            browser.get(
                workspace_orders,
                params={"date_from": "2026-12-01", "date_to": "2026-11-30"},
            ).status_code,
            422,
        )
        self.assertIn(
            pending,
            {row["id"] for row in page_orders(refund_review_state="pending")["items"]},
        )

        history = {"date_basis": "refund", "refund_review_state": "history"}
        november = page_orders(**history, **month)["items"]
        self.assertEqual(
            [(row["id"], row["refund_records"]) for row in november],
            [
                (order_id, [{"refunded_on": "2026-11-04", "state": "confirmed"}]),
            ],
        )
        self.assertEqual(
            browser.get("/api/v1/stores/2/orders", params=history).status_code, 403
        )

        correction_url = f"{refund_url}/{original[0]['refund_id']}"
        revised = self.success(
            "PUT",
            correction_url,
            {
                "refunded_on": "2026-12-05",
                "amount": "11.00",
                "reason": "按退款凭证更正日期",
                "expected_revision": original[0]["revision"],
                "request_key": "workspace-date-correct",
            },
        )
        self.success(
            "POST",
            correction_url + "/reversal",
            {
                "reason": "撤销误确认退款",
                "expected_revision": revised["revision"],
                "request_key": "workspace-date-reverse",
            },
        )
        self.assertEqual(page_orders(**history, **month)["items"], [])
        december = page_orders(**history, date_from="2026-12-01", date_to="2026-12-31")[
            "items"
        ]
        self.assertEqual(
            [(row["id"], row["refund_records"]) for row in december],
            [
                (
                    order_id,
                    [
                        {"refunded_on": "2026-12-05", "state": "reversed"},
                        {"refunded_on": "2026-12-03", "state": "confirmed"},
                    ],
                )
            ],
        )

    def test_workspace_sku_and_store_alias_preserve_business_identity(self) -> None:
        old, unlinked, fixed = (
            "WORKSPACE-SKU-OLD",
            "WORKSPACE-SKU-UNLINKED",
            "WORKSPACE-SKU-FIXED",
        )
        new = "WORKSPACE-SKU-NEW"
        unlinked_new = "WORKSPACE-SKU-UNLINKED-NEW"
        shared_name = "同名物料"
        numeric_shop = "79150000001"
        seed = CatalogSeed.model_validate(
            {
                "business_start_at": START.replace(tzinfo=UTC),
                "business_timezone": "Asia/Shanghai",
                "jingzhi_account": "workspace-sku-catalog",
                "stores": [
                    {
                        "platform": "demo",
                        "shop_uid": numeric_shop,
                        "name": numeric_shop,
                        "currency": "CNY",
                        "currency_from": "2026-01-01",
                    }
                ],
                "products": [
                    {"sku": sku, "name": shared_name if sku != fixed else sku}
                    for sku in (old, unlinked, fixed)
                ],
                "sku_rules": [
                    {
                        "platform": "demo",
                        "shop_uid": numeric_shop,
                        "sales_sku": old,
                        "components": [
                            {"product_sku": old, "role": "sale", "units_per_pack": 1}
                        ],
                    }
                ],
            }
        )
        tables = app.state.tables

        def bootstrap_seed(value):
            return write_transaction(
                self.engine,
                lambda conn: initialize_catalog(conn, tables, value, "fifo-test"),
            )

        bootstrap_seed(seed)
        product = tables["product"]
        store = tables["store"]
        with self.engine.begin() as conn:
            ids = dict(
                conn.execute(
                    select(product.c.local_sku, product.c.id).where(
                        product.c.local_sku.in_((old, unlinked, fixed))
                    )
                ).all()
            )
            shop = conn.scalar(
                select(store.c.id).where(store.c.external_store_id == numeric_shop)
            )
            conn.execute(
                product.insert(),
                [
                    {
                        "name": f"选择器样例 {number}",
                        "local_sku": f"PICK-DECOY-{number}",
                        "status": "active",
                    }
                    for number in range(105)
                ],
            )
        self.success(
            "POST", RECEIPTS, self.receipt(ids[old], "WORKSPACE-SKU-LOT", 1, 10, "10")
        )
        sale = self.success(
            "POST", SYNC, self.order(old, "WORKSPACE-SKU-SALE", 2, 2, store_id=shop)
        )
        costs_before = self.costs(sale)
        browser = self.workspace_browser(
            "master-workspace-editor",
            (
                (["catalog.read", "catalog.product_sku.manage", "inventory.read"], ()),
                (
                    [
                        "store.alias.manage",
                        "sales.orders.read",
                        "reports.profit_loss.read",
                        "reports.profit_loss.confirm",
                        "expenses.payroll",
                    ],
                    (shop,),
                ),
            ),
        )
        month = {"month": "2026-12", "store_id": str(shop)}
        confirmation = "/api/v1/reports/store-profit-loss/confirmation"
        preview = browser.get(confirmation, params=month)
        self.assertEqual(preview.status_code, 200, preview.text)
        saved_report = browser.post(
            confirmation,
            params=month,
            json={
                "preview_version": preview.json()["preview_version"],
                "request_key": "workspace-identity-confirm",
            },
        )
        self.assertEqual(saved_report.status_code, 200, saved_report.text)
        versions = "/api/v1/reports/store-profit-loss/versions"
        revision_url = f"{versions}/{saved_report.json()['version']['revision_id']}"
        versions_before = browser.get(versions, params=month).json()
        report_before = browser.get(revision_url, params=month).json()
        self.assertEqual(report_before["report"]["store_name"], numeric_shop)
        view_only = self.workspace_browser(
            "master-workspace-reader", ((["catalog.read", "inventory.read"], ()),)
        )
        edit = f"/api/v1/products/{ids[old]}/local-sku"
        payload = {"expected_sku": old, "local_sku": f"  {new}  "}
        self.assertEqual(view_only.put(edit, json=payload).status_code, 403)
        self.assertEqual(
            browser.put(edit, json={**payload, "local_sku": fixed}).json()["code"],
            "product_sku_exists",
        )

        unlinked_edit = browser.put(
            f"/api/v1/products/{ids[unlinked]}/local-sku",
            json={"expected_sku": unlinked, "local_sku": unlinked_new},
        )
        self.assertEqual(unlinked_edit.status_code, 200, unlinked_edit.text)
        with self.assertRaisesRegex(BusinessError, "catalog_local_sku_changed"):
            bootstrap_seed(seed)

        for _ in range(2):
            saved = browser.put(edit, json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(
                saved.json(), {"product_id": str(ids[old]), "local_sku": new}
            )
        self.assertEqual(
            browser.put(edit, json={**payload, "local_sku": "STALE-CHANGE"}).json()[
                "code"
            ],
            "product_sku_changed",
        )
        mapped_old = seed.model_copy(
            update={
                "products": [
                    item.model_copy(update={"sku": unlinked_new})
                    if item.sku == unlinked
                    else item
                    for item in seed.products
                ]
            }
        )
        with self.assertRaisesRegex(BusinessError, "catalog_local_sku_changed"):
            bootstrap_seed(mapped_old)

        reuse = browser.put(
            f"/api/v1/products/{ids[unlinked]}/local-sku",
            json={"expected_sku": unlinked_new, "local_sku": old},
        )
        self.assertEqual(reuse.status_code, 200, reuse.text)
        reused_seed = seed.model_dump(mode="json")
        reused_seed["products"][0]["sku"] = new
        reused_seed["products"][1]["sku"] = old
        with self.assertRaisesRegex(BusinessError, "catalog_sku_component_conflict"):
            bootstrap_seed(CatalogSeed.model_validate(reused_seed))
        reused_seed["sku_rules"][0]["components"][0]["product_sku"] = new
        self.assertEqual(bootstrap_seed(CatalogSeed.model_validate(reused_seed)), {})

        with self.engine.connect() as conn:
            self.assertEqual(
                conn.scalar(
                    text(
                        "SELECT COUNT(*) FROM audit_log WHERE action='settings.catalog.local_sku' AND entity_id=:id"
                    ),
                    {"id": str(ids[old])},
                ),
                1,
            )
            self.assertIsNone(
                conn.scalar(select(product.c.id).where(product.c.local_sku == unlinked))
            )
        products_url = "/api/v1/products"
        self.assertNotIn(
            str(ids[old]),
            {
                item["id"]
                for item in browser.get(products_url, params={"limit": 100}).json()[
                    "items"
                ]
            },
        )
        order_detail = browser.get(f"/api/v1/sales-orders/{sale['order_id']}")
        self.assertEqual(order_detail.status_code, 200, order_detail.text)
        component = order_detail.json()["components"][0]
        self.assertEqual(
            (component["product_id"], component["product_name"], component["local_sku"]),
            (str(ids[old]), shared_name, new),
        )
        after = browser.get(products_url, params={"search": new}).json()
        self.assertEqual([item["id"] for item in after["items"]], [str(ids[old])])
        self.assertEqual(
            after["summary"],
            {"book_qty": "8", "batch_remaining_qty": "8", "unmatched_qty": "0"},
        )
        batches = browser.get(
            "/api/v1/inventory/batches", params={"search": new}
        ).json()["items"]
        self.assertEqual(
            [(item["product_id"], item["local_sku"]) for item in batches],
            [(str(ids[old]), new)],
        )
        self.assertEqual(self.costs(sale), costs_before)
        self.assertEqual(
            self.success(
                "POST", SYNC, self.order(old, "WORKSPACE-SKU-SALE", 2, 2, store_id=shop)
            )["outcome"],
            "duplicate",
        )

        alias_path = f"/api/v1/stores/{shop}/display-alias"
        alias = {"display_alias": "  配件店  ", "expected_alias": None}
        self.assertEqual(
            browser.put("/api/v1/stores/1/display-alias", json=alias).status_code, 403
        )
        self.assertEqual(
            browser.put(alias_path, json=alias).json()["display_alias"], "配件店"
        )
        self.assertEqual(browser.get(versions, params=month).json(), versions_before)
        self.assertEqual(browser.get(revision_url, params=month).json(), report_before)
        for name in ("配件店", numeric_shop):
            rows = browser.get(
                "/api/v1/workspace/orders", params={"search": name}
            ).json()["items"]
            self.assertEqual(
                [
                    (row["id"], row["store_name"], row["store_display_alias"])
                    for row in rows
                ],
                [(sale["order_id"], numeric_shop, "配件店")],
            )
        self.assertEqual(
            browser.put(
                alias_path, json={"display_alias": "", "expected_alias": "配件店"}
            ).status_code,
            200,
        )
        self.assertIsNone(
            browser.get("/api/v1/workspace").json()["stores"][0]["display_alias"]
        )
        self.balance(ids[old], 8, 8)

    def test_access_changes_apply_to_existing_browser_session(self) -> None:
        password = secrets.token_urlsafe(20)
        admin_password = secrets.token_urlsafe(20)
        with self.engine.begin() as connection:
            bootstrap(
                connection, app.state.tables, "fifo-test", SecretStr(admin_password)
            )
        product = self.seed_product("ACCESS-SCOPE-SKU")
        receipt = self.receipt(product, "ACCESS-SCOPE-01", 1, 5, "9.50")
        self.success("POST", RECEIPTS, receipt)
        order_a = self.success(
            "POST", SYNC, self.order("ACCESS-SCOPE-SKU", "ACCESS-ORDER-A", 2, 1)
        )
        order_b = self.success(
            "POST",
            SYNC,
            self.order("ACCESS-SCOPE-SKU", "ACCESS-ORDER-B", 3, 1, store_id=2),
        )

        with (
            httpx.Client(base_url=self.base, headers={"Origin": self.base}) as admin,
            httpx.Client(
                base_url=self.base,
                headers={"Origin": self.base},
            ) as operator,
        ):

            def call(client, method, path, status, payload=None, headers=None):
                response = client.request(
                    method, "/api/v1" + path, json=payload, headers=headers
                )
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                return response.json() if response.content else None

            call(
                admin,
                "POST",
                "/auth/login",
                204,
                {"login_name": "fifo-test", "password": admin_password},
            )
            sales_role = call(
                admin,
                "POST",
                "/admin/roles",
                201,
                {
                    "code": "access-test-sales",
                    "name": "店铺销售与商品",
                    "permissions": ["sales.orders.read", "catalog.read"],
                },
            )
            report_role = call(
                admin,
                "POST",
                "/admin/roles",
                201,
                {
                    "code": "access-test-margin",
                    "name": "店铺毛利",
                    "permissions": ["reports.product_margin.read"],
                },
            )
            user = call(
                admin,
                "POST",
                "/admin/users",
                201,
                {
                    "login_name": "access-test-operator",
                    "display_name": "销售验收",
                    "password": password,
                    "roles": [
                        {
                            "role_id": sales_role["id"],
                            "store_scope": "selected",
                            "store_ids": ["1"],
                        },
                        {
                            "role_id": report_role["id"],
                            "store_scope": "selected",
                            "store_ids": ["2"],
                        },
                    ],
                },
            )
            user_path = "/admin/users/" + user["id"]
            credentials = {"login_name": user["login_name"], "password": password}
            call(operator, "POST", "/auth/login", 204, credentials)
            original_session = operator.cookies.get("fifo_session")
            self.assertTrue(original_session)
            context = call(operator, "GET", "/workspace", 200)
            self.assertEqual(context["actor"]["id"], user["id"])
            self.assertEqual(context["permissions"], [])
            scoped = call(operator, "GET", "/workspace/orders?search=ACCESS-ORDER", 200)
            self.assertEqual(
                [item["id"] for item in scoped["items"]], [order_a["order_id"]]
            )
            self.assertEqual(
                {shop["id"]: shop["permissions"] for shop in context["stores"]},
                {
                    "1": ["sales.orders.read"],
                    "2": ["reports.product_margin.read"],
                },
            )
            call(operator, "GET", "/stores/1/orders", 200)
            call(operator, "GET", "/stores/2/orders", 403)
            call(operator, "GET", "/sales-orders/" + order_a["order_id"], 200)
            call(operator, "GET", "/sales-orders/" + order_b["order_id"], 403)
            call(
                operator, "GET", "/reports/product-margin?store_id=1&month=2026-12", 403
            )
            call(
                operator, "GET", "/reports/product-margin?store_id=2&month=2026-12", 200
            )
            call(operator, "GET", "/workspace/settings", 403)
            call(operator, "GET", "/workspace/audit-logs", 403)
            call(operator, "GET", f"/inventory/products/{product}/balance", 403)
            call(operator, "POST", "/inventory/receipts", 403, receipt)
            call(
                operator,
                "POST",
                "/sync/jingzhi/orders",
                403,
                self.order("ACCESS-SCOPE-SKU", "ACCESS-FORBIDDEN", 3, 1),
            )
            call(
                operator,
                "POST",
                "/admin/roles",
                403,
                {"code": "forbidden", "name": "拒绝", "permissions": []},
            )

            updated = {
                "revision": user["revision"],
                "display_name": "乙店验收",
                "locale": "zh-CN",
                "roles": [
                    {
                        "role_id": sales_role["id"],
                        "store_scope": "selected",
                        "store_ids": ["2"],
                    },
                ],
            }
            call(
                admin,
                "PUT",
                user_path,
                403,
                updated,
                {"Origin": "https://unrelated.example"},
            )
            before = user
            user = call(admin, "PUT", user_path, 200, updated)
            self.assertEqual(user["roles"][0]["store_ids"], ["2"])
            self.assertEqual(
                call(admin, "PUT", user_path, 409, updated)["code"],
                "access_revision_conflict",
            )
            context = call(operator, "GET", "/workspace", 200)
            self.assertEqual(context["actor"]["display_name"], "乙店验收")
            self.assertEqual([shop["id"] for shop in context["stores"]], ["2"])
            call(operator, "GET", "/stores/1/orders", 403)
            call(operator, "GET", "/stores/2/orders", 200)
            call(operator, "GET", "/sales-orders/" + order_a["order_id"], 403)
            call(operator, "GET", "/sales-orders/" + order_b["order_id"], 200)
            call(
                operator, "GET", "/reports/product-margin?store_id=2&month=2026-12", 403
            )
            self.assertEqual(operator.cookies.get("fifo_session"), original_session)

            call(
                admin,
                "PUT",
                "/admin/roles/" + sales_role["id"],
                200,
                {
                    "revision": sales_role["revision"],
                    "name": sales_role["name"],
                    "permissions": ["reports.product_margin.read"],
                },
            )
            call(operator, "GET", "/stores/2/orders", 403)
            call(operator, "GET", "/sales-orders/" + order_b["order_id"], 403)
            call(
                operator, "GET", "/reports/product-margin?store_id=2&month=2026-12", 200
            )
            self.assertEqual(
                call(operator, "GET", "/workspace", 200)["stores"][0]["permissions"],
                ["reports.product_margin.read"],
            )

            bootstrap_role = next(
                role
                for role in call(
                    admin, "GET", "/workspace/settings?section=roles", 200
                )["roles"]
                if role["code"] == "access-admin"
            )
            self.assertEqual(
                call(
                    admin,
                    "PUT",
                    "/admin/roles/" + bootstrap_role["id"],
                    409,
                    {
                        "revision": bootstrap_role["revision"],
                        "name": bootstrap_role["name"],
                        "permissions": [],
                    },
                )["code"],
                "last_access_admin",
            )
            call(
                admin,
                "PUT",
                user_path + "/status",
                200,
                {"revision": user["revision"], "status": "disabled"},
            )
            call(operator, "GET", "/workspace", 401)
            call(operator, "POST", "/auth/login", 401, credentials)

            log = call(admin, "GET", "/workspace/audit-logs?search=settings.", 200)[
                "items"
            ]
            changed = next(
                event
                for event in log
                if event["action"] == "settings.user.update"
                and event["entity_id"] == user["id"]
            )
            self.assertEqual(changed["actor_id"], "1")
            self.assertEqual(changed["before_values"]["roles"], before["roles"])
            self.assertEqual(changed["after_values"]["roles"], user["roles"])
            self.assertTrue(
                any(
                    event["action"] == "settings.user.disable"
                    and event["entity_id"] == user["id"]
                    for event in log
                )
            )
            self.assertNotIn(password, json.dumps(log))
            self.assertNotIn("scrypt-v1", json.dumps(log))

    def test_warehouse_batch_counts_adjustment_review_and_replay(self) -> None:
        password = secrets.token_urlsafe(22)
        with self.engine.begin() as connection:
            tables = app.state.tables
            register_permissions(connection, tables)
            for login, permissions in (
                (
                    "warehouse-maker",
                    [
                        "inventory.count.submit",
                        "inventory.adjustment.submit",
                        "inventory.count.review",
                        "inventory.adjustment.review",
                    ],
                ),
                (
                    "warehouse-reviewer",
                    [
                        "inventory.count.review",
                        "inventory.adjustment.review",
                        "inventory.cost.read",
                        "settings.warehouse_policy.manage",
                    ],
                ),
            ):
                user = connection.execute(
                    tables["app_user"]
                    .insert()
                    .values(
                        login_name=login,
                        display_name=login,
                        status="active",
                        locale="zh-CN",
                    )
                ).inserted_primary_key[0]
                role = connection.execute(
                    tables["role"]
                    .insert()
                    .values(
                        code=login,
                        name=login,
                        status="active",
                    )
                ).inserted_primary_key[0]
                grant = tables["permission"]
                connection.execute(
                    tables["role_permission"].insert(),
                    [
                        {"role_id": role, "permission_id": pk}
                        for pk in connection.scalars(
                            select(grant.c.id).where(
                                grant.c.code.in_(["inventory.read", *permissions])
                            ),
                        )
                    ],
                )
                connection.execute(
                    tables["user_role"]
                    .insert()
                    .values(user_id=user, role_id=role, store_scope="all")
                )
                set_password(
                    connection, tables, user, login, hash_password(SecretStr(password))
                )

        product = self.seed_product("WAREHOUSE-NEGATIVE")
        self.success("POST", RECEIPTS, self.receipt(product, "WAREHOUSE-P1", 1, 2, "7"))
        order = self.success(
            "POST",
            SYNC,
            self.order("WAREHOUSE-NEGATIVE", "WAREHOUSE-NEGATIVE-01", 2, 5),
        )
        self.balance(product, -3, 0, 3)
        order_cost = self.costs(order)
        count_path = "/stock-counts"
        adjustments = "/inventory/adjustments"
        basis_path = f"/inventory/products/{product}/stock-basis"
        policy_path = "/admin/warehouse-policies/count_delta"

        with (
            httpx.Client(base_url=self.base, headers={"Origin": self.base}) as maker,
            httpx.Client(
                base_url=self.base,
                headers={"Origin": self.base},
            ) as reviewer,
        ):

            def call(client, method, route, status, payload=None):
                response = client.request(method, "/api/v1" + route, json=payload)
                self.assertEqual(response.status_code, status, response.text)
                return response.json() if response.content else None

            for client, account in (
                (maker, "warehouse-maker"),
                (reviewer, "warehouse-reviewer"),
            ):
                call(
                    client,
                    "POST",
                    "/auth/login",
                    204,
                    {"login_name": account, "password": password},
                )
            basis = call(maker, "GET", basis_path, 200)
            base = {
                "product_id": str(product),
                "basis_version": basis["basis_version"],
                "batches": [],
            }
            zero = call(
                maker, "POST", count_path, 201, {**base, "request_key": "count-zero"}
            )
            self.assertEqual(
                (
                    zero["state"],
                    zero["qty_delta"],
                    zero["book_qty"],
                    zero["unmatched_qty"],
                ),
                ("no_change", 0, -3, 3),
            )
            self.assertIsNone(zero["adjustment_id"])
            self.assertTrue(
                call(
                    maker,
                    "POST",
                    count_path,
                    201,
                    {**base, "request_key": "count-zero"},
                )["duplicate"]
            )
            incoming = {
                **base,
                "request_key": "count-gain",
                "untraced_qty": 2,
                "unit_cost": "8.1250",
                "cost_reference": "验收凭证 P-1",
            }
            count = call(maker, "POST", count_path, 201, incoming)
            self.assertEqual((count["state"], count["qty_delta"]), ("pending", 2))
            self.assertEqual(
                call(maker, "POST", count_path, 201, incoming)["id"], count["id"]
            )
            self.assertEqual(
                call(maker, "POST", count_path, 409, {**incoming, "untraced_qty": 1})[
                    "code"
                ],
                "warehouse_request_conflict",
            )
            self.balance(product, -3, 0, 3)
            endpoint = f"{adjustments}/{count['adjustment_id']}"
            call(
                reviewer,
                "PUT",
                policy_path,
                200,
                {
                    "revision": 1,
                    "approval_mode": "direct",
                    "reason": "验证待审单绑定已提交的策略",
                },
            )
            self.assertEqual(
                call(maker, "POST", endpoint + "/confirm", 403)["code"],
                "warehouse_self_review_denied",
            )
            self.assertEqual(
                call(maker, "POST", endpoint + "/reject", 403, {"reason": "自审"})[
                    "code"
                ],
                "warehouse_self_review_denied",
            )
            self.balance(product, -3, 0, 3)
            with ThreadPoolExecutor(max_workers=2) as executor:
                confirmations = list(
                    executor.map(
                        lambda _: call(reviewer, "POST", endpoint + "/confirm", 200),
                        range(2),
                    )
                )
            self.assertEqual(
                sorted(result["duplicate"] for result in confirmations), [False, True]
            )
            posted = confirmations[0]
            self.assertEqual(posted["approval_mode"], "dual")
            self.assertEqual(posted["reviewer_name"], "warehouse-reviewer")
            self.assertEqual(posted["lines"][0]["unit_cost"], "8.125000")
            self.balance(product, -1, 2, 3)
            self.assertEqual(self.costs(order), order_cost)

            old_basis = call(maker, "GET", basis_path, 200)["basis_version"]
            out = call(
                maker,
                "POST",
                adjustments,
                201,
                {
                    "request_key": "manual-out",
                    "product_id": str(product),
                    "basis_version": old_basis,
                    "kind": "adjustment_out",
                    "batch_id": posted["lines"][0]["batch_id"],
                    "quantity": 1,
                    "reason": "验收报损",
                },
            )
            out_path = f"{adjustments}/{out['id']}/confirm"
            self.assertEqual(
                call(maker, "POST", out_path, 403)["code"],
                "warehouse_self_review_denied",
            )
            self.balance(product, -1, 2, 3)
            call(reviewer, "POST", out_path, 200)
            self.assertTrue(call(reviewer, "POST", out_path, 200)["duplicate"])
            self.balance(product, -2, 1, 3)

            stale = call(
                maker,
                "POST",
                adjustments,
                201,
                {
                    "request_key": "manual-stale",
                    "product_id": str(product),
                    "basis_version": call(maker, "GET", basis_path, 200)[
                        "basis_version"
                    ],
                    "kind": "adjustment_in",
                    "quantity": 1,
                    "reason": "验收调增",
                    "cost_reference": "明确零元",
                    "unit_cost": "0",
                },
            )
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(product, "WAREHOUSE-LATER-PURCHASE", 4, 4, "11"),
            )
            self.balance(product, 2, 2, 0)
            stale_path = f"{adjustments}/{stale['id']}"
            self.assertEqual(
                call(reviewer, "POST", stale_path + "/confirm", 409)["code"],
                "warehouse_basis_changed",
            )
            self.assertEqual(call(reviewer, "GET", stale_path, 200)["state"], "stale")
            self.assertEqual(
                call(
                    reviewer,
                    "POST",
                    stale_path + "/reject",
                    200,
                    {"reason": "已采购，重盘"},
                )["state"],
                "rejected",
            )
            self.balance(product, 2, 2, 0)

            other = self.seed_product("WAREHOUSE-MIXED")
            a = self.success(
                "POST", RECEIPTS, self.receipt(other, "WAREHOUSE-A", 1, 5, "7")
            )
            b = self.success(
                "POST", RECEIPTS, self.receipt(other, "WAREHOUSE-B", 2, 4, "9")
            )
            basis = call(maker, "GET", f"/inventory/products/{other}/stock-basis", 200)
            body = {
                "product_id": str(other),
                "basis_version": basis["basis_version"],
                "request_key": "mixed-count",
                "batches": [
                    {"batch_id": a["batch_id"], "actual_qty": 3},
                    {"batch_id": b["batch_id"], "actual_qty": 6},
                ],
            }
            incomplete = call(
                maker, "POST", count_path, 422, {**body, "batches": body["batches"][:1]}
            )
            self.assertEqual(incomplete["code"], "warehouse_count_incomplete")
            mixed = call(maker, "POST", count_path, 201, body)
            self.assertEqual((mixed["state"], mixed["qty_delta"]), ("posted", 0))
            detail = call(
                reviewer, "GET", f"{adjustments}/{mixed['adjustment_id']}", 200
            )
            self.assertEqual(detail["approval_mode"], "direct")
            self.assertEqual(
                [(item["qty_delta"], item["unit_cost"]) for item in detail["lines"]],
                [(-2, "7.000000"), (2, "9.000000")],
            )
            self.assertEqual(detail["lines"][1]["source_batch_id"], b["batch_id"])
            self.assertGreater(detail["lines"][1]["prior_stock_days"], 0)
            self.balance(other, 9, 9)
            actual_batches = call(
                maker, "GET", f"/inventory/products/{other}/stock-basis", 200
            )["batches"]
            self.assertEqual(
                [batch["remaining_qty"] for batch in actual_batches], [3, 4, 2]
            )
            self.assertEqual(
                call(reviewer, "GET", f"{count_path}/{mixed['id']}", 200)["batches"],
                mixed["batches"],
            )

        with self.engine.connect() as connection:
            movements = (
                connection.execute(
                    text(
                        "SELECT action,COUNT(*) FROM stock_movement WHERE product_id=:product"
                        " AND action IN ('count_gain','adjustment_out') GROUP BY action"
                    ),
                    {"product": product},
                )
                .tuples()
                .all()
            )
            self.assertEqual(dict(movements), {"adjustment_out": 1, "count_gain": 1})

    def test_jingzhi_late_order_reconciles_immutable_count_with_verified_proof(
        self,
    ) -> None:
        from zoneinfo import ZoneInfo

        tables = app.state.tables
        password = secrets.token_urlsafe(20)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            user = connection.execute(
                tables["app_user"]
                .insert()
                .values(
                    login_name="late-count-maker",
                    display_name="盘点验收制单人",
                    status="active",
                    locale="zh-CN",
                )
            ).inserted_primary_key[0]
            set_password(
                connection,
                tables,
                user,
                "late-count-maker",
                hash_password(SecretStr(password)),
            )
            permissions = tables["permission"]
            role = connection.execute(
                tables["role"]
                .insert()
                .values(code="late-count-test", name="迟到盘点验收", status="active")
            ).inserted_primary_key[0]
            connection.execute(
                tables["role_permission"].insert(),
                [
                    {"role_id": role, "permission_id": identifier}
                    for identifier in connection.scalars(
                        select(permissions.c.id).where(
                            permissions.c.code.in_(
                                (
                                    "inventory.read",
                                    "inventory.count.submit",
                                    "inventory.count.review",
                                )
                            ),
                        )
                    )
                ],
            )
            connection.execute(
                tables["user_role"].insert(),
                [
                    {"user_id": member, "role_id": role, "store_scope": "all"}
                    for member in (1, user)
                ],
            )

        shop_key = "late-count-evidence-shop"
        store = self.seed_cny_store(shop_key)
        zone = ZoneInfo("Asia/Shanghai")
        paid = datetime.now(zone).replace(
            day=1, hour=10, minute=0, second=0, microsecond=0
        ) - timedelta(days=8)
        shipped = paid + timedelta(hours=3)
        month = paid.strftime("%Y-%m")
        products = {
            name: self.seed_product(f"LATE-COUNT-{name}", stores=(store,))
            for name in ("AUTO", "KEEP", "BLOCK")
        }
        arrivals = {}
        for name, product in products.items():
            arrivals[name] = self.success(
                "POST",
                RECEIPTS,
                {
                    **self.receipt(
                        product,
                        f"LATE-COUNT-{name}-B1",
                        1,
                        2 if name == "BLOCK" else 10,
                        "11" if name == "BLOCK" else "10",
                    ),
                    "received_at": (paid - timedelta(days=1)).isoformat(),
                },
            )["batch_id"]

        found = {}

        def transport(request):
            path = request.url.path.rsplit("/factory-saas/", 1)[1]
            if path == "order/page":
                data = {"records": list(found.values()), "total": len(found)}
            else:
                self.assertEqual(path, "order/goods")
                number = json.loads(request.content)["orderNo"]
                data = [
                    {
                        "orderNo": number,
                        "shopOrderNo": f"P-{number}",
                        "shopSource": "demo",
                        "shopUid": shop_key,
                        "goodsNo": f"G-{number}",
                        "skuCode": number,
                        "goodsCount": 2,
                        "labelRefund": "0",
                    }
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        settings = JingzhiSettings(
            "offline-token", account="offline-count-reconcile", history_days=0
        )
        with (
            JingzhiClient(settings, transport=httpx.MockTransport(transport)) as client,
            httpx.Client(
                base_url=self.base,
                headers={"Origin": self.base},
            ) as maker,
        ):
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            horizon = (
                paid.astimezone(UTC).replace(tzinfo=None, hour=0, minute=0),
                shipped.astimezone(UTC).replace(
                    tzinfo=None, hour=23, minute=59, second=59
                ),
            )
            self.assertEqual(
                maker.post(
                    "/api/v1/auth/login",
                    json={"login_name": "late-count-maker", "password": password},
                ).status_code,
                204,
            )

            def count(name, key, actual):
                product = products[name]
                basis = self.success(
                    "GET", f"/api/v1/inventory/products/{product}/stock-basis"
                )
                response = maker.post(
                    "/api/v1/stock-counts",
                    json={
                        "product_id": str(product),
                        "basis_version": basis["basis_version"],
                        "request_key": key,
                        "batches": [{"batch_id": arrivals[name], "actual_qty": actual}],
                    },
                )
                self.assertEqual(response.status_code, 201, response.text)
                result = response.json()
                if result["adjustment_id"]:
                    self.success(
                        "POST",
                        f"/api/v1/inventory/adjustments/{result['adjustment_id']}/confirm",
                    )
                return result

            def submit_proof(name, identifier):
                return self.success(
                    "POST",
                    f"/api/v1/stock-counts/{identifier}/evidence",
                    {
                        "source_account_id": str(worker.account_id),
                        "external_order_no": f"LATE-COUNT-{name}",
                        "evidence_type": "dispatch",
                        "reference": f"仓库发货凭证 {name}",
                        "excluded_at": shipped.isoformat(),
                        "batches": [{"batch_id": arrivals[name], "quantity": 2}],
                    },
                )

            auto, keep, block = [
                count(name, f"late-count-{name}", 0 if name == "BLOCK" else 8)
                for name in products
            ]
            next_count = count("AUTO", "late-count-before-next", 8)
            before = self.success("GET", f"/api/v1/stock-counts/{auto['id']}")
            self.assertEqual(
                submit_proof("AUTO", auto["id"])["state"], "awaiting_order"
            )
            self.assertEqual(self.profit_loss(store, month)["posted_order_count"], 0)
            for name in products:
                number = f"LATE-COUNT-{name}"
                found[number] = {
                    "orderNo": number,
                    "shopOrderNo": f"P-{number}",
                    "shopSource": "demo",
                    "payTime": paid.strftime("%Y-%m-%d %H:%M:%S"),
                    "modifyTime": shipped.strftime("%Y-%m-%d %H:%M:%S"),
                    "goodsNumber": 2,
                    "orderPrice": "60",
                    "labelRefund": "0",
                }
            first = worker.run("orders", horizon)
            self.assertEqual((first.applied_count, first.error), (2, None))

            def review(item):
                rows = self.success(
                    "GET", f"/api/v1/stock-counts/{item['id']}/reviews"
                )["items"]
                return self.success("GET", f"/api/v1/count-reviews/{rows[0]['id']}")

            auto_review = review(auto)
            self.assertEqual(
                (
                    auto_review["state"],
                    auto_review["prior_delta"],
                    auto_review["target_delta"],
                    auto_review["correction_qty"],
                ),
                ("applied", -2, 0, 2),
            )
            self.assertEqual(
                self.success("GET", f"/api/v1/stock-counts/{auto['id']}"), before
            )
            self.assertEqual(review(next_count)["state"], "no_change")
            self.assertIsNone(review(next_count)["correction_id"])
            self.balance(products["AUTO"], 8, 8)
            self.balance(products["KEEP"], 6, 6)
            self.balance(products["BLOCK"], 0, 0)
            self.assertEqual(
                Decimal(self.costs(auto_review)["actual_cost"]), Decimal(20)
            )
            keep_review, blocked = review(keep), review(block)
            self.assertEqual(keep_review["reason_code"], "count_voucher_missing")
            self.assertEqual(blocked["state"], "pending_review")
            self.assertIsNone(blocked["correction_id"])
            self.assertEqual(self.costs(blocked)["stock_state"], "pending")
            self.assertEqual(
                Decimal(self.profit_loss(store, month)["fifo_sales_cost_cny"]),
                Decimal(40),
            )

            repeat = worker.run("orders", horizon)
            self.assertEqual(
                (repeat.applied_count, repeat.outcomes["duplicate"], repeat.error),
                (0, 3, None),
            )
            self.assertEqual(
                review(auto)["correction_id"], auto_review["correction_id"]
            )
            self.assertEqual(
                submit_proof("AUTO", auto["id"])["correction_id"],
                auto_review["correction_id"],
            )
            wrong_quantity = self.success(
                "POST",
                f"/api/v1/stock-counts/{keep['id']}/evidence",
                {
                    "source_account_id": str(worker.account_id),
                    "external_order_no": "LATE-COUNT-KEEP",
                    "evidence_type": "picked_out",
                    "reference": "只核实了一件",
                    "excluded_at": shipped.isoformat(),
                    "batches": [{"batch_id": arrivals["KEEP"], "quantity": 1}],
                },
            )
            self.assertEqual(
                wrong_quantity["reason_code"], "count_voucher_fifo_mismatch"
            )
            self.assertIsNone(wrong_quantity["correction_id"])
            self.balance(products["KEEP"], 6, 6)
            closed = self.success(
                "POST",
                f"/api/v1/count-reviews/{keep_review['id']}/keep",
                {"reason": "保留原盘亏，凭证无法证明此前排除"},
            )
            self.assertEqual(closed["state"], "kept")
            self.balance(products["KEEP"], 6, 6)
            released = submit_proof("BLOCK", block["id"])
            self.assertEqual(released["state"], "applied")
            self.assertEqual(Decimal(self.costs(released)["actual_cost"]), Decimal(22))
            self.balance(products["BLOCK"], 0, 0)
            self.assertEqual(
                Decimal(self.profit_loss(store, month)["fifo_sales_cost_cny"]),
                Decimal(62),
            )
            self.assertEqual(worker.run("orders", horizon).outcomes["duplicate"], 3)

        with self.engine.connect() as connection:
            movements = tables["stock_movement"]
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(movements)
                    .where(
                        movements.c.product_id == products["AUTO"],
                        movements.c.action == "count_correction",
                    )
                ),
                1,
            )
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(movements)
                    .where(
                        movements.c.product_id == products["AUTO"],
                        movements.c.action == "sale",
                    )
                ),
                1,
            )
            self.assertEqual(
                connection.scalar(
                    select(tables["inventory_adjustment"].c.approval_mode).where(
                        tables["inventory_adjustment"].c.id
                        == int(auto_review["correction_id"]),
                    )
                ),
                "automatic",
            )
            month_job, period = tables["report_refresh"], tables["report_period"]
            self.assertTrue(
                connection.scalar(
                    select(func.count())
                    .select_from(
                        month_job.join(period, period.c.id == month_job.c.period_id)
                    )
                    .where(
                        month_job.c.source_type == "late_order_fifo",
                        month_job.c.scope_key == f"store:{store}",
                        period.c.report_month == paid.date().replace(day=1),
                    )
                )
            )

    def expense_at(self, store: int, month: str, category: str) -> dict:
        result = self.success("GET", f"/api/v1/stores/{store}/expenses?month={month}")
        return next(item for item in result["items"] if item["category"] == category)

    def profit_loss(self, store: int, month: str) -> dict:
        return self.success(
            "GET", f"/api/v1/reports/store-profit-loss?store_id={store}&month={month}"
        )

    def product_margin(self, store: int, month: str) -> dict:
        return self.success(
            "GET", f"/api/v1/reports/product-margin?store_id={store}&month={month}"
        )

    def grant_company_impairment(self) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) "
                    "SELECT 1,id FROM permission WHERE code=:code "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"code": IMPAIRMENT_COMPANY_READ},
            )

    def impairment(self, month: str, **filters) -> dict:
        return self.success(
            "GET", f"{IMPAIRMENT}?{urlencode({'month': month, **filters})}"
        )

    def cancellation_client(
        self, store: int, *, costs=True, extra_permissions=()
    ) -> httpx.Client:
        username = f"cancel-keeper-{store}"
        password = secrets.token_urlsafe(24)
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            actor = connection.execute(
                tables["app_user"]
                .insert()
                .values(
                    login_name=username,
                    display_name=username,
                    status="active",
                    locale="zh-CN",
                )
            ).lastrowid
            set_password(
                connection, tables, actor, username, hash_password(SecretStr(password))
            )
            role = connection.execute(
                tables["role"]
                .insert()
                .values(code=username, name=username, status="active")
            ).lastrowid
            permission = tables["permission"]
            codes = ["inventory.cancel.confirm", *extra_permissions]
            if costs:
                codes.append("inventory.cancel.cost.read")
            for identifier in connection.scalars(
                select(permission.c.id).where(permission.c.code.in_(codes))
            ):
                connection.execute(
                    tables["role_permission"]
                    .insert()
                    .values(role_id=role, permission_id=identifier)
                )
            binding = connection.execute(
                tables["user_role"]
                .insert()
                .values(user_id=actor, role_id=role, store_scope="selected")
            ).lastrowid
            connection.execute(
                tables["user_role_store"]
                .insert()
                .values(user_role_id=binding, store_id=store)
            )
        client = httpx.Client(base_url=self.base, headers={"Origin": self.base})
        self.addCleanup(client.close)
        login = client.post(
            "/api/v1/auth/login", json={"login_name": username, "password": password}
        )
        self.assertEqual(login.status_code, 204, login.text)
        return client

    def zero_expenses(self, store: int, month: str) -> None:
        response = self.success("GET", f"/api/v1/stores/{store}/expenses?month={month}")
        for item in response["items"]:
            category = item["category"]
            self.success(
                "PUT",
                f"/api/v1/stores/{store}/expenses/{month}/{category}",
                {
                    "action": "override",
                    "amount": "0",
                    "revision": item["revision"],
                    "oa_revision": item["oa_revision"],
                    "request_key": f"cancel-test-zero-{store}-{month}-{category}",
                    "reason": "本地取消验收费用为零",
                },
            )

    def test_batch_allocation_preserves_company_provision_and_updates_shop_months(
        self,
    ) -> None:
        self.grant_company_impairment()
        store_a, store_b, store_c = [
            self.seed_cny_store(f"BATCH-OWNER-{key}") for key in "ABC"
        ]
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code"
                ),
                {"code": BATCH_ALLOCATION_MANAGE},
            )
        product = self.seed_product("BATCH-OWNER-SKU", stores=(store_a,))
        initial = self.receipt(
            product,
            "BATCH-OWNER-UNALLOCATED",
            28,
            1,
            "100",
            received_at="2026-11-28T09:00:00+08:00",
            impairment_store_ids=[],
        )
        batch = int(self.success("POST", RECEIPTS, initial)["batch_id"])
        route = f"/api/v1/inventory/batches/{batch}/allocation"
        november, december = "2026-11", "2026-12"
        for shop in (store_a, store_b, store_c):
            for month in (november, december):
                self.zero_expenses(shop, month)

        tables = Tables(self.engine)

        def settle(day):
            return write_transaction(
                self.engine,
                lambda connection: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 11, 28),
                    through=day,
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime.combine(day + timedelta(days=1), datetime.min.time()),
                ),
            )

        def company(month):
            return self.impairment(month, product_id=product)

        def scoped(shop, month):
            return self.impairment(
                month, scope="store", store_id=shop, product_id=product
            )["totals"]

        def verify_loss(month, *expected):
            for shop, amount in zip((store_a, store_b, store_c), expected, strict=True):
                profit = self.profit_loss(shop, month)
                self.assertEqual(
                    Decimal(profit["inventory_impairment_cny"]), Decimal(amount)
                )
                self.assertEqual(
                    Decimal(profit["operating_profit_cny"]), -Decimal(amount)
                )
                self.assertEqual(
                    Decimal(scoped(shop, month)["new_cny"]), Decimal(amount)
                )

        def command(stores, revision, key, **fields):
            return {
                "store_ids": [str(shop) for shop in stores],
                "revision": revision,
                "request_key": key,
                "reason": "本地核对批次承担店铺",
                **fields,
            }

        def save(payload, now):
            with patch("fifo_app.batch_allocation.utc_now", return_value=now):
                return self.success("PUT", route, payload)

        def journal():
            movement, share = tables["provision_movement"], tables["provision_share"]
            with self.engine.connect() as connection:
                return (
                    connection.execute(
                        select(
                            movement.c.id, movement.c.business_date, movement.c.amount
                        )
                        .where(
                            movement.c.batch_id == batch,
                            movement.c.movement_type != "allocation_transfer",
                        )
                        .order_by(movement.c.id)
                    ).all(),
                    connection.scalar(
                        select(func.count())
                        .select_from(movement)
                        .where(movement.c.batch_id == batch)
                    ),
                    connection.scalar(
                        select(func.count())
                        .select_from(share)
                        .where(share.c.batch_id == batch)
                    ),
                )

        self.assertEqual(settle(date(2026, 11, 30)), (3, 2))
        unallocated = company(november)
        self.assertEqual(Decimal(unallocated["totals"]["new_cny"]), Decimal(2))
        self.assertEqual(unallocated["unallocated_totals"], unallocated["totals"])
        self.assertTrue(self.success("GET", route)["first_assignment"])
        verify_loss(november, 0, 0, 0)
        clerk = self.cancellation_client(
            store_a, costs=False, extra_permissions=(BATCH_ALLOCATION_MANAGE,)
        )
        self.assertEqual(clerk.get(route).status_code, 403)
        self.assertEqual(
            clerk.put(route, json=command([store_a], 0, "clerk-blocked")).status_code,
            403,
        )
        self.assertEqual(
            self.request(
                "PUT", route, command([9223372036854775807], 0, "unknown-store")
            ),
            (422, {"code": "batch_allocation_store_unavailable"}),
        )

        first = save(
            command([store_b, store_a, store_b], 0, "first"), datetime(2026, 11, 30, 17)
        )
        self.assertEqual(
            (
                first["mode"],
                first["effective_on"],
                first["store_ids"],
                first["affected_months"],
            ),
            ("from_arrival", "2026-11-28", [str(store_a), str(store_b)], [november]),
        )
        self.assertEqual(company(november)["totals"], unallocated["totals"])
        self.assertEqual(
            Decimal(company(november)["unallocated_totals"]["new_cny"]), Decimal(0)
        )
        verify_loss(november, 1, 1, 0)

        self.assertEqual(settle(date(2026, 12, 2)), (2, 2))
        totals = {month: company(month)["totals"] for month in (november, december)}
        raw, _, _ = journal()
        daily_change = command([store_c], 1, "change-day")
        changed = save(daily_change, datetime(2026, 12, 1, 17))
        self.assertEqual(
            (changed["mode"], changed["effective_on"], changed["affected_months"]),
            ("from_change_date", "2026-12-02", [december]),
        )
        verify_loss(november, 1, 1, 0)
        verify_loss(december, "0.5", "0.5", 1)
        self.assertEqual(Decimal(scoped(store_c, december)["closing_cny"]), Decimal(4))
        self.assertEqual(Decimal(scoped(store_a, december)["closing_cny"]), Decimal(0))
        self.assertEqual({month: company(month)["totals"] for month in totals}, totals)

        previous = journal()
        repeated = self.success("PUT", route, daily_change)
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(repeated["affected_months"], [december])
        self.assertEqual(journal(), previous)
        self.assertEqual(
            self.request("PUT", route, command([store_a], 1, "stale")),
            (409, {"code": "batch_allocation_revision_conflict"}),
        )
        self.assertEqual(
            self.request("PUT", route, command([store_a], 1, "change-day")),
            (409, {"code": "batch_allocation_request_conflict"}),
        )

        retro = save(
            command([store_c], 2, "retro", mode="from_arrival"),
            datetime(2026, 12, 2, 17),
        )
        self.assertEqual(
            (retro["effective_on"], retro["affected_months"]),
            ("2026-11-28", [november, december]),
        )
        verify_loss(november, 0, 0, 2)
        verify_loss(december, 0, 0, 2)
        self.assertEqual({month: company(month)["totals"] for month in totals}, totals)
        self.assertEqual(journal()[0], raw)
        self.balance(product, 1, 1)
        self.assertTrue(self.success("POST", RECEIPTS, initial)["duplicate"])
        self.assertEqual(
            [row["revision"] for row in self.success("GET", route)["history"]],
            [3, 2, 1],
        )
        with self.engine.connect() as connection:
            share, audit, refresh = (
                tables[name]
                for name in ("provision_share", "audit_log", "report_refresh")
            )
            self.assertGreater(
                connection.scalar(
                    select(func.count())
                    .select_from(share)
                    .where(
                        share.c.batch_id == batch,
                        share.c.superseded_by_allocation_id.is_not(None),
                    )
                ),
                0,
            )
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(audit)
                    .where(
                        audit.c.entity_id == str(batch),
                        audit.c.action == "inventory.batch_allocation.update",
                    )
                ),
                3,
            )
            self.assertIn(
                "company",
                set(
                    connection.scalars(
                        select(refresh.c.scope_key).where(
                            refresh.c.source_type == "batch_allocation",
                            refresh.c.source_id.like(f"{first['allocation_id']}:%"),
                        )
                    )
                ),
            )

        next_change = save(
            command([store_a, store_b], 3, "new-date-before-daily-run"),
            datetime(2026, 12, 3, 17),
        )
        self.assertEqual(next_change["effective_on"], "2026-12-04")
        self.assertEqual(settle(date(2026, 12, 4)), (2, 2))
        verify_loss(november, 0, 0, 2)
        verify_loss(december, "0.5", "0.5", 3)
        for shop in (store_a, store_b, store_c):
            self.assertEqual(
                Decimal(scoped(shop, december)["closing_cny"]),
                Decimal(0 if shop == store_c else 3),
            )
        self.assertEqual(
            Decimal(company(december)["totals"]["closing_cny"]), Decimal(6)
        )
        counted = journal()
        self.assertEqual(settle(date(2026, 12, 4)), (0, 0))
        self.assertEqual(journal(), counted)

        assigned = {
            **initial,
            "batch_no": "BATCH-OWNER-ASSIGNED",
            "impairment_store_ids": [str(store_b), str(store_a)],
        }
        other_batch = self.success("POST", RECEIPTS, assigned)["batch_id"]
        self.assertTrue(self.success("POST", RECEIPTS, assigned)["duplicate"])
        self.assertEqual(
            self.request(
                "POST", RECEIPTS, {**assigned, "impairment_store_ids": [str(store_c)]}
            ),
            (409, {"code": "receipt_allocation_conflict"}),
        )
        original = self.success(
            "GET", f"/api/v1/inventory/batches/{other_batch}/allocation"
        )["history"][0]
        self.assertEqual(
            (original["revision"], original["effective_on"], original["store_ids"]),
            (1, "2026-11-28", [str(store_a), str(store_b)]),
        )

    def test_batch_purchase_cost_preserves_active_charge_allocations(self) -> None:
        editor = self.workspace_browser(
            "batch-cost-fee-floor-editor", [((BATCH_COST_MANAGE,), ())]
        )

        def cost_request(method, path, body=None):
            response = editor.request(method, path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        product = self.seed_product("BATCH-COST-FEE-FLOOR")
        receipt = self.receipt(
            product,
            "BATCH-COST-FEE-FLOOR",
            28,
            10,
            "10",
            shipping_cost="5",
            other_cost="7",
        )
        batch_id = self.success("POST", RECEIPTS, receipt)["batch_id"]
        charges = {}
        for category, amount in (("shipping", "30"), ("other", "12")):
            draft = {
                "source_ref": f"fee-floor-{category}",
                "document_date": "2026-12-28",
                "category": category,
                "amount": amount,
                "allocations": [{"batch_id": batch_id}],
            }
            preview = cost_request("POST", INBOUND_CHARGES + "/preview", draft)
            charges[category] = cost_request(
                "POST",
                INBOUND_CHARGES,
                {
                    **draft,
                    "request_key": f"fee-floor-{category}",
                    "preview_version": preview["preview_version"],
                },
            )

        cost_path = f"/api/v1/inventory/batches/{batch_id}/cost"
        before = cost_request("GET", cost_path)
        self.assertEqual(
            before["allocated_fees"],
            {"shipping_cost": "30.000000", "other_cost": "12.000000"},
        )
        correction = {
            "expected_revision": before["latest_revision"],
            "request_key": "batch-cost-with-fee-floor",
            "reason": "更正批次自身费用",
            "purchase_price": "11",
            "shipping_cost": "32",
            "other_cost": "12",
        }
        for field, amount in (
            ("shipping_cost", "29.999999"),
            ("other_cost", "11.999999"),
        ):
            with self.subTest(field=field):
                denied = editor.put(cost_path, json={**correction, field: amount})
                self.assertEqual(
                    (denied.status_code, denied.json()),
                    (422, {"code": "purchase_cost_below_allocated_fee"}),
                )
        self.assertEqual(cost_request("GET", cost_path), before)
        updated = cost_request("PUT", cost_path, correction)["current"]
        self.assertEqual(updated["shipping_cost"], "32.000000")
        self.assertEqual(updated["other_cost"], "12.000000")

        shipping = charges["shipping"]
        changes = f"{INBOUND_CHARGES}/{shipping['id']}/changes"
        reversal = {
            "action": "reverse",
            "expected_revision": shipping["revision_id"],
            "reason": "撤回整张运费费用单",
        }
        credit = cost_request("POST", changes + "/preview", reversal)
        result = cost_request(
            "POST",
            changes,
            {
                **reversal,
                "preview_version": credit["preview_version"],
                "request_key": "reverse-batch-cost-fee-floor",
            },
        )
        self.assertEqual(result["state"], "reversed")
        after = cost_request("GET", cost_path)
        self.assertEqual(after["current"]["shipping_cost"], "2.000000")
        self.assertEqual(after["current"]["other_cost"], "12.000000")
        self.assertEqual(
            after["allocated_fees"],
            {"shipping_cost": "0.000000", "other_cost": "12.000000"},
        )
        self.balance(product, 10, 10)

    def test_batch_purchase_cost_restatement_preserves_physical_fifo(self) -> None:
        self.grant_company_impairment()
        store_a, store_b = (
            self.seed_cny_store(f"PURCHASE-REPRICE-{key}") for key in "AB"
        )
        tables = Tables(self.engine)
        product = self.seed_product("BATCH-REPRICE-SKU", stores=(store_a,))
        receipt = self.receipt(
            product,
            "BATCH-REPRICE-LOT",
            28,
            10,
            "10",
            received_at="2026-11-28T09:00:00+08:00",
            impairment_store_ids=[str(store_a), str(store_b)],
        )
        batch = self.success("POST", RECEIPTS, receipt)["batch_id"]
        path = f"/api/v1/inventory/batches/{batch}/cost"
        payload = {
            "expected_revision": None,
            "request_key": "purchase-reprice-first",
            "reason": "补录跨月运费并更正采购价",
            "purchase_price": "11",
            "shipping_cost": "30",
            "other_cost": "10",
        }
        self.assertEqual(
            self.request("GET", path),
            (403, {"code": "purchase_cost_permission_denied"}),
        )
        self.assertEqual(
            self.request("PUT", path, payload),
            (403, {"code": "purchase_cost_permission_denied"}),
        )
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code"
                ),
                {"code": BATCH_COST_MANAGE},
            )
        paid = self.order(
            "BATCH-REPRICE-SKU",
            "BATCH-REPRICE-ORDER",
            30,
            4,
            store_id=store_a,
            paid_at="2026-11-30T10:00:00+08:00",
            order_price="100",
        )
        order = self.success("POST", SYNC, paid)
        for store in (store_a, store_b):
            for month in ("2026-11", "2026-12"):
                self.zero_expenses(store, month)

        def settle(day):
            return write_transaction(
                self.engine,
                lambda connection: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 11, 28),
                    through=day,
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime.combine(day + timedelta(days=1), datetime.min.time()),
                ),
            )

        def amounts(month):
            report = self.impairment(month, product_id=product)
            return [
                Decimal(report["totals"][key])
                for key in ("new_cny", "writeoff_cny", "closing_cny")
            ]

        def snapshot():
            detail = tables["sale_cost_detail"]
            movement = tables["stock_movement"]
            with self.engine.connect() as connection:
                return (
                    connection.execute(
                        select(
                            detail.c.id,
                            detail.c.quantity,
                            detail.c.batch_id,
                            detail.c.issued_at,
                            detail.c.cost_amount,
                            detail.c.valid_to_rev,
                        )
                        .where(detail.c.product_id == product)
                        .order_by(detail.c.id)
                    ).all(),
                    connection.execute(
                        select(movement.c.id, movement.c.qty_delta)
                        .where(movement.c.product_id == product)
                        .order_by(movement.c.id)
                    ).all(),
                )

        self.assertEqual(settle(date(2026, 12, 2)), (5, 4))
        before, stock = snapshot()
        self.assertEqual(
            Decimal(self.success("GET", path)["current"]["remaining_cost"]), Decimal(60)
        )
        self.assertEqual(
            amounts("2026-11"), [Decimal("2.00"), Decimal("0.80"), Decimal("1.20")]
        )
        self.assertEqual(
            amounts("2026-12"), [Decimal("1.20"), Decimal(0), Decimal("2.40")]
        )
        self.assertEqual(
            Decimal(self.profit_loss(store_a, "2026-11")["operating_profit_cny"]),
            Decimal(59),
        )
        with patch(
            "fifo_app.purchase_costs.utc_now", return_value=datetime(2026, 12, 3, 2)
        ):
            changed = self.success("PUT", path, payload)
            self.assertEqual(changed["affected_months"], ["2026-11", "2026-12"])
            self.assertEqual(
                self.success("PUT", path, payload), {**changed, "duplicate": True}
            )
        self.assertEqual(
            self.request("PUT", path, {**payload, "shipping_cost": "31"}),
            (409, {"code": "purchase_cost_request_conflict"}),
        )
        self.assertEqual(
            self.request("PUT", path, {**payload, "request_key": "stale"}),
            (409, {"code": "purchase_cost_revision_conflict"}),
        )
        self.assertEqual(
            self.success("GET", path)["latest_revision"], changed["revision_id"]
        )
        self.assertEqual(
            [
                Decimal(changed["current"][key])
                for key in ("total_cost", "unit_cost", "remaining_cost")
            ],
            [Decimal(150), Decimal(15), Decimal(90)],
        )
        self.balance(product, 6, 6)
        after, stock_after = snapshot()
        self.assertEqual(stock_after, stock)
        self.assertEqual(after[0][:5], before[0][:5])
        self.assertIsNotNone(after[0].valid_to_rev)
        self.assertEqual(after[1][1:4], before[0][1:4])
        self.assertEqual(after[1].cost_amount, Decimal(60))
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(60))
        self.assertEqual(
            Decimal(
                self.product_margin(store_a, "2026-11")["items"][0]["gross_profit_cny"]
            ),
            Decimal(40),
        )
        self.assertEqual(
            Decimal(self.profit_loss(store_a, "2026-11")["operating_profit_cny"]),
            Decimal("38.50"),
        )
        self.assertEqual(
            Decimal(self.profit_loss(store_b, "2026-11")["inventory_impairment_cny"]),
            Decimal("1.50"),
        )
        self.assertEqual(
            amounts("2026-11"), [Decimal(3), Decimal("1.20"), Decimal("1.80")]
        )
        self.assertEqual(
            amounts("2026-12"), [Decimal("1.80"), Decimal(0), Decimal("3.60")]
        )
        self.assertEqual(settle(date(2026, 12, 3)), (1, 1))
        self.assertEqual(settle(date(2026, 12, 3)), (0, 0))
        self.assertEqual(
            amounts("2026-12"), [Decimal("2.70"), Decimal(0), Decimal("4.50")]
        )
        self.assertTrue(self.success("POST", RECEIPTS, receipt)["duplicate"])
        self.assertEqual(
            self.request(
                "POST",
                RECEIPTS,
                {
                    **receipt,
                    "purchase_price": "11",
                    "shipping_cost": "30",
                    "other_cost": "10",
                },
            )[0],
            409,
        )
        self.assertEqual(self.success("POST", SYNC, paid)["outcome"], "duplicate")
        with self.engine.connect() as connection:
            log, refresh, revisions = (
                tables[name]
                for name in ("audit_log", "report_refresh", "cost_revision_line")
            )
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(log)
                    .where(
                        log.c.action == "inventory.purchase_cost.update",
                        log.c.entity_id == batch,
                    )
                ),
                1,
            )
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(revisions)
                    .where(revisions.c.batch_id == int(batch))
                ),
                1,
            )
            self.assertEqual(
                set(
                    connection.scalars(
                        select(refresh.c.scope_key).where(
                            refresh.c.source_type == "purchase_cost",
                            refresh.c.source_id.like(f"{changed['revision_id']}:%"),
                        )
                    )
                ),
                {"company", f"store:{store_a}", f"store:{store_b}"},
            )

    def test_batch_purchase_cost_revalues_confirmed_returns_and_cancellations(
        self,
    ) -> None:
        self.grant_company_impairment()
        store = self.seed_cny_store("REPRICE-LINKED-STORE")
        product = self.seed_product("REPRICE-LINKED-SKU", stores=(store,))
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            for code in (
                BATCH_COST_MANAGE,
                "inventory.cancel.confirm",
                "inventory.cancel.cost.read",
            ):
                connection.execute(
                    text(
                        "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                        "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                    ),
                    {"code": code},
                )
        batch = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "REPRICE-LINKED-LOT",
                28,
                10,
                "10",
                received_at="2026-11-28T09:00:00+08:00",
                impairment_store_ids=[str(store)],
            ),
        )["batch_id"]
        sold, waiting = [
            self.success(
                "POST",
                SYNC,
                self.order(
                    "REPRICE-LINKED-SKU",
                    f"REPRICE-{key}",
                    30,
                    2,
                    store_id=store,
                    paid_at=f"2026-11-30T{hour:02}:00:00+08:00",
                ),
            )
            for key, hour in (("RETURN", 9), ("CANCEL", 10))
        ]

        def settle(day):
            return write_transaction(
                self.engine,
                lambda connection: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 11, 28),
                    through=day,
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime.combine(day + timedelta(days=1), datetime.min.time()),
                ),
            )

        self.assertEqual(settle(date(2026, 11, 30)), (3, 2))
        source = {
            "order_id": sold["order_id"],
            "product_id": str(product),
            "origin_batch_id": batch,
            "quantity": 1,
            "received_at": "2026-12-01T09:00:00+08:00",
        }
        with patch("fifo_app.returns.utc_now", return_value=datetime(2026, 12, 1, 2)):
            preview = self.success("POST", RETURN_PREVIEW, source)
            returned = self.success(
                "POST",
                RETURN_CONFIRM,
                {
                    **source,
                    "preview_version": preview["preview_version"],
                    "request_key": "linked-cost-return",
                    "return_reference": "LINKED-COST-RETURN",
                },
            )
        returned_batch = returned["parts"][0]["batch_id"]
        payload = {
            "order_id": waiting["order_id"],
            "component_id": self.costs(waiting)["components"][0]["component_id"],
            "quantity": 1,
            "warehouse_reference": "LINKED-COST-CANCEL",
            "not_shipped": True,
            "evidence": "已核实未发货",
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 12, 2, 2)
        ):
            with self.engine.connect() as connection:
                preview = preview_cancellation(
                    connection, tables, CancellationInput(**payload), 1
                )
            command = CancellationConfirmation(
                **payload,
                preview_version=preview.preview_version,
                request_key="linked-cost-cancel",
            )
            cancelled = write_transaction(
                self.engine,
                lambda connection: confirm_cancellation(
                    connection, tables, command, 1, "linked-cost-cancel-test"
                ),
            )
        self.assertEqual(cancelled.impairment_catchup_cny, Decimal("0.20"))
        settle(date(2026, 12, 2))
        baseline = self.profit_loss(store, "2026-12")
        self.assertEqual(
            [
                Decimal(baseline[key])
                for key in (
                    "return_cost_reversal_cny",
                    "cancel_actual_cost_reversal_cny",
                )
            ],
            [Decimal(10)] * 2,
        )
        closure = self.impairment("2026-12", product_id=product)["totals"]
        self.assertEqual(Decimal(closure["closing_cny"]), Decimal("3.10"))
        self.balance(product, 8, 8)
        with patch(
            "fifo_app.purchase_costs.utc_now", return_value=datetime(2026, 12, 3, 2)
        ):
            self.success(
                "PUT",
                f"/api/v1/inventory/batches/{batch}/cost",
                {
                    "expected_revision": None,
                    "request_key": "linked-cost-change",
                    "reason": "更正已回库批次的原采购成本",
                    "purchase_price": "10",
                    "shipping_cost": "50",
                    "other_cost": "0",
                },
            )
        december = self.profit_loss(store, "2026-12")
        self.assertEqual(
            [
                Decimal(december[key])
                for key in (
                    "return_cost_reversal_cny",
                    "cancel_actual_cost_reversal_cny",
                )
            ],
            [Decimal(15)] * 2,
        )
        self.assertEqual(
            Decimal(december["cancel_impairment_catchup_cny"]), Decimal("0.30")
        )
        self.assertEqual(
            Decimal(
                self.impairment("2026-12", product_id=product)["totals"]["closing_cny"]
            ),
            Decimal("4.65"),
        )
        with self.engine.connect() as connection:
            lots, source = tables["inventory_batch"], tables["return_source"]
            row = connection.execute(
                select(
                    source.c.batch_id,
                    source.c.origin_batch_id,
                    source.c.restored_provision,
                ).where(source.c.batch_id == int(returned_batch))
            ).one()
            self.assertEqual(row, (int(returned_batch), int(batch), Decimal("0.30")))
            self.assertEqual(
                connection.execute(
                    select(lots.c.remaining_qty, lots.c.remaining_cost).where(
                        lots.c.id == int(batch)
                    )
                ).one(),
                (7, Decimal(105)),
            )
        self.assertEqual(settle(date(2026, 12, 3)), (1, 2))
        sale = self.success(
            "POST",
            SYNC,
            self.order(
                "REPRICE-LINKED-SKU", "REPRICE-LINKED-RESALE", 4, 8, store_id=store
            ),
        )
        self.assertEqual(Decimal(self.costs(sale)["actual_cost"]), Decimal(120))
        self.balance(product, 0, 0)

    def test_purchase_cost_backfill_uses_original_sale_month(self) -> None:
        shop = self.seed_cny_store("REPRICE-SHORTAGE-STORE")
        product = self.seed_product("REPRICE-SHORTAGE-SKU", stores=(shop,))
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"code": BATCH_COST_MANAGE},
            )
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "REPRICE-SHORTAGE-BASIS",
                28,
                1,
                "10",
                received_at="2026-11-28T09:00:00+08:00",
            ),
        )
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "REPRICE-SHORTAGE-SKU",
                "REPRICE-BACKFILLED-ORDER",
                30,
                4,
                store_id=shop,
                paid_at="2026-11-30T10:00:00+08:00",
            ),
        )
        batch = self.success(
            "POST", RECEIPTS, self.receipt(product, "REPRICE-SHORTAGE-LOT", 1, 2, "15")
        )["batch_id"]
        before = self.costs(order)
        self.assertEqual(
            [Decimal(before[key]) for key in ("actual_cost", "estimated_cost")],
            [Decimal(40), Decimal(10)],
        )
        with patch(
            "fifo_app.purchase_costs.utc_now", return_value=datetime(2026, 12, 3, 2)
        ):
            result = self.success(
                "PUT",
                f"/api/v1/inventory/batches/{batch}/cost",
                {
                    "expected_revision": None,
                    "request_key": "reprice-backfill",
                    "reason": "补缺批次运费更正",
                    "purchase_price": "15",
                    "shipping_cost": "10",
                    "other_cost": "0",
                },
            )
        self.assertEqual(result["affected_months"], ["2026-11", "2026-12"])
        after = self.costs(order)
        self.assertEqual(
            [Decimal(after[key]) for key in ("actual_cost", "estimated_cost")],
            [Decimal(50), Decimal(10)],
        )
        self.balance(product, -1, 0, 1)
        with self.engine.connect() as connection:
            revision = tables["fifo_revision"]
            self.assertEqual(
                connection.scalar(
                    select(revision.c.from_at).where(
                        revision.c.source_key
                        == f"purchase-cost:{result['revision_id']}"
                    )
                ),
                datetime(2026, 11, 30, 2),
            )

    def test_configure_provision_rules_preserves_prior_month_and_uses_effective_dates(
        self,
    ) -> None:
        self.grant_company_impairment()
        store_a, store_b = [self.seed_cny_store(f"RULE-SCHEDULE-{key}") for key in "AB"]
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            for code in (
                BATCH_ALLOCATION_MANAGE,
                PRODUCT_RULE_MANAGE,
                PROVISION_POLICY_MANAGE,
            ):
                connection.execute(
                    text(
                        "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                        "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                    ),
                    {"code": code},
                )
        product = self.seed_product("RULE-SCHEDULE-SKU", stores=(store_a,))
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RULE-SCHEDULE-LOT",
                26,
                3,
                "100",
                received_at="2027-02-26T09:00:00+08:00",
                impairment_store_ids=[str(store_a), str(store_b)],
            ),
        )
        policy = "/api/v1/admin/provision-policy"
        rule = f"/api/v1/products/{product}/impairment-rule"
        february, march = "2027-02", "2027-03"
        for shop in (store_a, store_b):
            for month in (february, march):
                self.zero_expenses(shop, month)

        def save(path, date_value, **values):
            version = self.success("GET", path)["latest_version"]
            return self.success(
                "PUT",
                path,
                {
                    "expected_version": version,
                    "effective_on": date_value,
                    "reason": "本地验证按业务日应用规则",
                    **values,
                },
            )

        def settle(day):
            return write_transaction(
                self.engine,
                lambda connection: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2027, 2, 26),
                    through=day,
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime.combine(day + timedelta(days=1), datetime.min.time()),
                ),
            )

        def journal():
            movement = tables["provision_movement"]
            with self.engine.connect() as connection:
                return connection.execute(
                    select(
                        movement.c.id,
                        movement.c.business_date,
                        movement.c.amount,
                        movement.c.policy_revision,
                        movement.c.rule_revision,
                    )
                    .where(movement.c.product_id == product)
                    .order_by(movement.c.business_date)
                ).all()

        def monthly(month):
            with (
                patch(
                    "fifo_app.impairment_report.utc_now",
                    return_value=datetime(2027, 3, 6),
                ),
                patch(
                    "fifo_app.profit_loss.utc_now", return_value=datetime(2027, 3, 6)
                ),
            ):
                return self.impairment(month, product_id=product), [
                    self.profit_loss(shop, month) for shop in (store_a, store_b)
                ]

        clerk = self.cancellation_client(
            store_a,
            costs=False,
            extra_permissions=(PRODUCT_RULE_MANAGE, PROVISION_POLICY_MANAGE),
        )
        for path, payload in (
            (policy, {"stable_rate": "0.01", "new_rate": "0.005", "cap_rate": "0.90"}),
            (rule, {"product_type": "stable", "safe_qty": 1}),
        ):
            self.assertEqual(clerk.get(path).status_code, 403)
            self.assertEqual(
                clerk.put(
                    path,
                    json={
                        **payload,
                        "expected_version": None,
                        "effective_on": "2027-02-27",
                        "reason": "仅为单店授权",
                    },
                ).status_code,
                403,
            )

        with patch(
            "fifo_app.provision_rules.utc_now", return_value=datetime(2027, 2, 25, 18)
        ):
            default = self.success("GET", policy)
            self.assertEqual(default["earliest_on"], "2027-02-27")
            self.assertIsNone(default["current"]["id"])
            self.assertEqual(Decimal(default["current"]["cap_rate"]), Decimal("0.90"))
            old_policy = save(
                policy,
                "2027-02-27",
                stable_rate="0.01",
                new_rate="0.005",
                cap_rate="0.90",
            )
            old_rule = save(rule, "2027-02-27", product_type="stable", safe_qty=1)

        self.assertEqual(settle(date(2027, 2, 28)), (3, 2))
        february_journal = journal()
        before = monthly(february)
        self.assertEqual(Decimal(before[0]["totals"]["new_cny"]), Decimal(4))
        self.assertEqual(
            [Decimal(row["operating_profit_cny"]) for row in before[1]],
            [Decimal(-2)] * 2,
        )

        with patch(
            "fifo_app.provision_rules.utc_now",
            return_value=datetime(2027, 2, 28, 15, 30),
        ):
            plan = self.success("GET", policy)
            self.assertEqual(
                (plan["earliest_on"], plan["current"]["id"]),
                ("2027-03-01", old_policy["id"]),
            )
            invalid = {
                "expected_version": old_policy["id"],
                "effective_on": "2027-02-28",
                "reason": "已结日期",
                "stable_rate": "0.03",
                "new_rate": "0.02",
                "cap_rate": "0.05",
            }
            self.assertEqual(
                self.request("PUT", policy, invalid),
                (422, {"code": "provision_rule_effective_date_invalid"}),
            )
            self.assertEqual(
                self.request(
                    "PUT",
                    policy,
                    {**invalid, "effective_on": "2027-03-01", "cap_rate": "1.01"},
                )[0],
                422,
            )
            self.assertEqual(
                self.request(
                    "PUT",
                    rule,
                    {
                        "expected_version": old_rule["id"],
                        "effective_on": "2027-03-01",
                        "reason": "非法件数",
                        "product_type": "stable",
                        "safe_qty": -1,
                    },
                )[0],
                422,
            )

            lower_cap = save(
                policy,
                "2027-03-04",
                stable_rate="0.03",
                new_rate="0.02",
                cap_rate="0.02",
            )
            draft = save(
                policy,
                "2027-03-02",
                stable_rate="0.025",
                new_rate="0.02",
                cap_rate="0.06",
            )
            corrected = {
                "expected_version": draft["id"],
                "effective_on": "2027-03-02",
                "reason": "调整已安排的同日版本",
                "stable_rate": "0.03",
                "new_rate": "0.02",
                "cap_rate": "0.05",
            }
            new_policy = self.success("PUT", policy, corrected)
            self.assertEqual(new_policy["revision"], 2)
            self.assertEqual(self.success("PUT", policy, corrected), new_policy)
            self.assertEqual(
                self.request("PUT", policy, {**corrected, "stable_rate": "0.04"}),
                (409, {"code": "provision_rule_revision_conflict"}),
            )
            larger_safety = save(rule, "2027-03-01", product_type="stable", safe_qty=2)
            new_type = save(rule, "2027-03-03", product_type="new", safe_qty=2)
            self.assertEqual(self.success("GET", rule)["current"]["id"], old_rule["id"])

        self.assertEqual(journal(), february_journal)
        self.assertEqual(monthly(february), before)
        self.assertEqual(settle(date(2027, 3, 4)), (4, 3))
        actual = journal()
        self.assertEqual(actual[:2], february_journal)
        self.assertEqual(
            [
                (
                    row.business_date,
                    row.amount,
                    str(row.policy_revision),
                    str(row.rule_revision),
                )
                for row in actual
            ],
            [
                (date(2027, 2, 27), Decimal(2), old_policy["id"], old_rule["id"]),
                (date(2027, 2, 28), Decimal(2), old_policy["id"], old_rule["id"]),
                (date(2027, 3, 1), Decimal(1), old_policy["id"], larger_safety["id"]),
                (date(2027, 3, 2), Decimal(2), new_policy["id"], larger_safety["id"]),
                (date(2027, 3, 3), Decimal(4), new_policy["id"], new_type["id"]),
            ],
        )
        self.assertEqual(monthly(february), before)
        after, profits = monthly(march)
        self.assertEqual(
            [
                Decimal(after["totals"][key])
                for key in ("opening_cny", "new_cny", "closing_cny")
            ],
            [Decimal(4), Decimal(7), Decimal(11)],
        )
        for result in profits:
            self.assertEqual(
                Decimal(result["inventory_impairment_cny"]), Decimal("3.50")
            )
            self.assertEqual(Decimal(result["operating_profit_cny"]), Decimal("-3.50"))
        self.assertEqual(settle(date(2027, 3, 4)), (0, 0))
        self.assertEqual(journal(), actual)
        self.balance(product, 3, 3)
        with patch(
            "fifo_app.provision_rules.utc_now", return_value=datetime(2027, 3, 4, 1)
        ):
            plan = self.success("GET", policy)
            self.assertEqual(plan["current"]["id"], lower_cap["id"])
            self.assertEqual(len(plan["history"]), 4)
        with self.engine.connect() as connection:
            audit = tables["audit_log"]
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(audit)
                    .where(
                        audit.c.action.in_(
                            (
                                "settings.provision_policy.update",
                                "catalog.product_rule.update",
                            )
                        ),
                    )
                ),
                7,
            )

    def test_daily_provision_cross_month_and_cancel_confirmation_day(self) -> None:
        self.grant_company_impairment()
        sold_by = self.seed_cny_store("DAILY-PROVISION-SALES")
        co_owner = self.seed_cny_store("DAILY-PROVISION-SHARED")
        product = self.seed_product("DAILY-PROVISION", stores=(sold_by,))
        old, newer = [
            int(
                self.success(
                    "POST",
                    RECEIPTS,
                    self.receipt(
                        product,
                        f"DAILY-PROVISION-{day}",
                        1,
                        quantity,
                        cost,
                        received_at=f"2026-09-{day}T09:00:00+08:00",
                    ),
                )["batch_id"]
            )
            for day, quantity, cost in [(28, 3, "100"), (29, 1, "200")]
        ]
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "DAILY-PROVISION",
                "DAILY-PROVISION-ORDER",
                1,
                1,
                store_id=sold_by,
                paid_at="2026-09-30T10:00:00+08:00",
                order_price="300",
            ),
        )
        component = self.costs(order)["components"][0]["component_id"]
        self.balance(product, 3, 3)
        for shop in (sold_by, co_owner):
            for month in ("2026-09", "2026-10"):
                self.zero_expenses(shop, month)

        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            rules = tables["product_rule"]
            connection.execute(
                rules.insert(),
                [
                    {
                        "product_id": product,
                        "effective_on": day,
                        "revision": 1,
                        "product_type": kind,
                        "safe_qty": 1,
                        "operator_id": 1,
                        "reason": "本地日计提商品类型",
                        "recorded_at": START,
                    }
                    for day, kind in [("2026-09-28", "stable"), ("2026-10-02", "new")]
                ],
            )
            policies = tables["provision_policy"]
            connection.execute(
                policies.insert(),
                [
                    {
                        "effective_on": day,
                        "revision": 1,
                        "stable_rate": Decimal(rate),
                        "new_rate": Decimal("0.005"),
                        "cap_rate": Decimal(cap),
                        "operator_id": 1,
                        "recorded_at": START,
                        "reason": "本地日计提参数",
                    }
                    for day, rate, cap in [
                        ("2026-09-28", "0.01", "0.90"),
                        ("2026-10-01", "0.02", "0.90"),
                        ("2026-10-02", "0.02", "0.04"),
                    ]
                ],
            )
            for batch, day in [(old, "2026-09-28"), (newer, "2026-09-29")]:
                allocation = connection.execute(
                    tables["batch_allocation"]
                    .insert()
                    .values(
                        batch_id=batch,
                        revision=1,
                        mode="from_arrival",
                        effective_on=day,
                        operator_id=1,
                        recorded_at=START,
                        reason="本地两店均摊",
                    )
                ).lastrowid
                connection.execute(
                    tables["batch_allocation_store"].insert(),
                    [
                        {"allocation_id": allocation, "store_id": shop}
                        for shop in (sold_by, co_owner)
                    ],
                )

        def settle(day):
            return write_transaction(
                self.engine,
                lambda connection: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 9, 28),
                    through=day,
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime(2026, 10, 4, 3),
                ),
            )

        with self.engine.begin() as connection:
            permission = tables["permission"]
            identifier = connection.scalar(
                select(permission.c.id).where(permission.c.code == RUN_PERMISSION)
            )
            connection.execute(
                tables["role_permission"]
                .insert()
                .values(role_id=1, permission_id=identifier)
            )
        first_on = date(2026, 9, 28)
        self.assertEqual(
            run_provision(
                self.engine,
                tables,
                "fifo-test",
                first_on=first_on,
                scheduled=True,
                now=datetime(2026, 9, 28, 16, 30),
            )["products"],
            0,
        )
        opened = run_provision(
            self.engine,
            tables,
            "fifo-test",
            first_on=first_on,
            scheduled=True,
            now=datetime(2026, 9, 28, 17),
        )
        self.assertEqual(
            (opened["products"], opened["days"], opened["accruals"], opened["review"]),
            (1, 1, 0, {}),
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            repeated = sorted(pool.map(settle, [date(2026, 9, 30)] * 2))
        self.assertEqual(repeated, [(0, 0), (2, 2)])
        prior_month = [
            self.profit_loss(shop, "2026-09") for shop in (sold_by, co_owner)
        ]
        self.assertEqual(
            [Decimal(report["inventory_impairment_cny"]) for report in prior_month],
            [Decimal(3), Decimal(3)],
        )
        self.assertEqual(
            [Decimal(report["operating_profit_cny"]) for report in prior_month],
            [Decimal(197), Decimal(-3)],
        )
        scoped = {"scope": "store", "product_id": product, "store_id": sold_by}
        september = self.impairment("2026-09", **scoped)
        self.assertEqual(
            [
                Decimal(september["totals"][key])
                for key in ("new_cny", "writeoff_cny", "closing_cny")
            ],
            [Decimal(3), Decimal(1), Decimal(2)],
        )
        self.assertEqual(
            [
                (row["batch_id"], row["age_days"], row["remaining_qty"])
                for row in september["items"]
            ],
            [(str(old), 2, 2), (str(newer), 1, 1)],
        )
        operator = self.cancellation_client(sold_by)
        payload = {
            "order_id": order["order_id"],
            "component_id": component,
            "quantity": 1,
            "not_shipped": True,
            "warehouse_reference": "WH-DAILY-CANCEL",
            "evidence": "本地验收确认待发商品",
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 10, 1, 1)
        ):
            preview = operator.post(CANCEL_PREVIEW, json=payload)
            self.assertEqual(preview.status_code, 200, preview.text)
            confirmed = operator.post(
                CANCEL_CONFIRM,
                json={
                    **payload,
                    "request_key": "daily-cancel-first",
                    "preview_version": preview.json()["preview_version"],
                },
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
        result = confirmed.json()
        self.assertEqual(Decimal(result["impairment_catchup_cny"]), Decimal(2))
        self.assertEqual(Decimal(result["restored_provision_cny"]), Decimal(2))
        self.assertEqual(settle(date(2026, 10, 1)), (1, 1))
        self.assertEqual(settle(date(2026, 10, 1)), (0, 0))
        self.balance(product, 4, 4)
        confirmation_month = [
            self.profit_loss(shop, "2026-10") for shop in (sold_by, co_owner)
        ]
        self.assertEqual(
            [
                Decimal(report["inventory_impairment_cny"])
                for report in confirmation_month
            ],
            [Decimal(3), Decimal(3)],
        )
        self.assertEqual(
            [
                Decimal(report["cancel_impairment_catchup_cny"])
                for report in confirmation_month
            ],
            [Decimal(1), Decimal(1)],
        )
        self.assertEqual(
            [Decimal(report["operating_profit_cny"]) for report in confirmation_month],
            [Decimal(97), Decimal(-3)],
        )
        for owner, profit in zip((sold_by, co_owner), confirmation_month, strict=True):
            detail = self.impairment(
                "2026-10", scope="store", store_id=owner, product_id=product
            )
            amounts = detail["totals"]
            self.assertEqual(
                Decimal(amounts["new_cny"]), Decimal(profit["inventory_impairment_cny"])
            )
            self.assertEqual(
                [
                    Decimal(amounts[key])
                    for key in (
                        "opening_cny",
                        "regular_cny",
                        "catchup_cny",
                        "restored_cny",
                        "closing_cny",
                    )
                ],
                [Decimal(2), Decimal(2), Decimal(1), Decimal(1), Decimal(6)],
            )
        self.assertEqual(self.impairment("2026-09", **scoped), september)
        self.assertEqual(
            Decimal(
                self.product_margin(sold_by, "2026-10")["items"][0]["gross_profit_cny"]
            ),
            Decimal(100),
        )
        self.assertEqual(settle(date(2026, 10, 2)), (1, 1))
        self.assertEqual(
            [self.profit_loss(shop, "2026-09") for shop in (sold_by, co_owner)],
            prior_month,
        )
        self.assertEqual(
            [
                Decimal(self.profit_loss(shop, "2026-10")["inventory_impairment_cny"])
                for shop in (sold_by, co_owner)
            ],
            [Decimal("3.50"), Decimal("3.50")],
        )
        movement = tables["provision_movement"]
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(movement.c.business_date, movement.c.batch_id, movement.c.amount)
                .where(
                    movement.c.product_id == product,
                    movement.c.source_key.like("daily:accrual:%"),
                )
                .order_by(movement.c.business_date, movement.c.batch_id)
            ).all()
        self.assertEqual(
            rows,
            [
                (date(2026, 9, 29), old, Decimal(3)),
                (date(2026, 9, 30), old, Decimal(3)),
                (date(2026, 10, 1), old, Decimal(4)),
                (date(2026, 10, 2), newer, Decimal(1)),
            ],
        )

        same_day = self.success(
            "POST",
            SYNC,
            self.order(
                "DAILY-PROVISION",
                "DAILY-PROVISION-INTRADAY",
                1,
                1,
                store_id=sold_by,
                paid_at="2026-10-03T09:00:00+08:00",
            ),
        )
        same_body = {
            **payload,
            "order_id": same_day["order_id"],
            "component_id": self.costs(same_day)["components"][0]["component_id"],
            "warehouse_reference": "WH-DAILY-SAME-DAY",
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 10, 3, 2)
        ):
            preview = operator.post(CANCEL_PREVIEW, json=same_body)
            self.assertEqual(preview.status_code, 200, preview.text)
            confirmed = operator.post(
                CANCEL_CONFIRM,
                json={
                    **same_body,
                    "request_key": "daily-intraday-cancel",
                    "preview_version": preview.json()["preview_version"],
                },
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertEqual(
                Decimal(confirmed.json()["impairment_catchup_cny"]), Decimal(0)
            )
        self.assertEqual(settle(date(2026, 10, 3)), (1, 1))
        with self.engine.connect() as connection:
            sources = tables["cancel_source"]
            recovered = connection.scalar(
                select(movement.c.amount)
                .join(sources, sources.c.id == movement.c.cancel_source_id)
                .where(
                    sources.c.adjustment_id == int(confirmed.json()["adjustment_id"]),
                    movement.c.movement_type == "cancel_restore",
                )
            )
        self.assertEqual(recovered, Decimal(4))

        for_return = self.success(
            "POST",
            SYNC,
            self.order(
                "DAILY-PROVISION",
                "DAILY-PROVISION-RETURN",
                1,
                1,
                store_id=sold_by,
                paid_at="2026-10-04T09:00:00+08:00",
            ),
        )
        self.assertEqual(settle(date(2026, 10, 4)), (1, 1))
        before_return = self.impairment("2026-10", **scoped)["totals"]
        before_return_profit = self.profit_loss(sold_by, "2026-10")
        return_body = {
            "order_id": for_return["order_id"],
            "product_id": str(product),
            "quantity": 1,
            "received_at": "2026-10-05T09:00:00+08:00",
        }
        return_preview = self.success("POST", RETURN_PREVIEW, return_body)
        returned = self.success(
            "POST",
            RETURN_CONFIRM,
            {
                **return_body,
                "preview_version": return_preview["preview_version"],
                "request_key": "daily-matched-return",
                "return_reference": "WH-DAILY-MATCHED-RETURN",
            },
        )
        with self.engine.connect() as connection:
            source = tables["return_source"]
            self.assertEqual(
                connection.scalar(
                    select(source.c.restored_provision).where(
                        source.c.batch_id == int(returned["parts"][0]["batch_id"]),
                    )
                ),
                Decimal(4),
            )
        before_late = self.profit_loss(sold_by, "2026-10")
        after_return = self.impairment("2026-10", **scoped)["totals"]
        for key in ("restored_cny", "closing_cny"):
            self.assertEqual(
                Decimal(after_return[key]) - Decimal(before_return[key]), Decimal(2)
            )
        self.assertEqual(after_return["writeoff_cny"], before_return["writeoff_cny"])
        self.assertEqual(after_return["new_cny"], before_return["new_cny"])
        self.assertEqual(
            before_late["inventory_impairment_cny"],
            before_return_profit["inventory_impairment_cny"],
        )
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "DAILY-PROVISION-LATE",
                1,
                1,
                "90",
                received_at="2026-10-02T09:00:00+08:00",
            ),
        )
        with self.assertRaisesRegex(BusinessError, HISTORY_REVIEW):
            settle(date(2026, 10, 5))
        self.assertEqual(self.profit_loss(sold_by, "2026-10"), before_late)

    def test_inbound_charge_correction_and_reversal_keep_original_allocation_and_fifo(
        self,
    ) -> None:
        self.grant_company_impairment()
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code IN (:cost,:allocation) "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"cost": BATCH_COST_MANAGE, "allocation": BATCH_ALLOCATION_MANAGE},
            )
        shop = self.seed_cny_store("CHARGE-CHANGE-SHOP")
        products = [
            self.seed_product(f"CHARGE-CHANGE-{key}", stores=(shop,)) for key in "ABC"
        ]
        receipts = [
            self.receipt(
                product,
                f"CHARGE-CHANGE-LOT-{key}",
                28,
                qty,
                price,
                received_at="2026-11-28T09:00:00+08:00",
                shipping_cost=freight,
                impairment_store_ids=[str(shop)],
            )
            for product, key, qty, price, freight in zip(
                products,
                "ABC",
                (10, 5, 5),
                ("10", "20", "12"),
                ("5", "0", "0"),
                strict=True,
            )
        ]
        batch_a, batch_b, batch_c = [
            self.success("POST", RECEIPTS, receipt)["batch_id"] for receipt in receipts
        ]
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "CHARGE-CHANGE-A",
                "CHARGE-CHANGE-ORDER",
                30,
                4,
                store_id=shop,
                paid_at="2026-11-30T10:00:00+08:00",
                order_price="100",
            ),
        )
        for month in ("2026-11", "2026-12"):
            self.zero_expenses(shop, month)
        for product in products:
            write_transaction(
                self.engine,
                lambda connection, product=product: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 11, 28),
                    through=date(2026, 12, 2),
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime(2026, 12, 3),
                ),
            )
        movement = tables["stock_movement"]
        with self.engine.connect() as connection:
            stock = connection.execute(
                select(movement.c.id, movement.c.qty_delta)
                .where(movement.c.product_id.in_(products))
                .order_by(movement.c.id)
            ).all()

        def impairment():
            return Decimal(
                self.impairment("2026-11", product_id=products[0])["totals"]["new_cny"]
            )

        def remaining():
            return [
                Decimal(
                    self.success("GET", f"/api/v1/inventory/batches/{batch}/cost")[
                        "current"
                    ]["remaining_cost"]
                )
                for batch in (batch_a, batch_b, batch_c)
            ]

        baseline = impairment()
        self.assertGreater(baseline, Decimal(0))
        fifo = self.costs(order)["components"][0]["allocations"][0]
        self.assertEqual(Decimal(fifo["cost_amount"]), Decimal(42))
        self.assertEqual(remaining(), [Decimal(63), Decimal(100), Decimal(60)])
        draft = {
            "category": "shipping",
            "source_ref": "CHANGE-30-TO-40",
            "document_date": "2026-12-03",
            "amount": "30",
            "allocations": [{"batch_id": batch_a}, {"batch_id": batch_b}],
        }
        preview = self.success("POST", INBOUND_CHARGES + "/preview", draft)
        posted = {
            **draft,
            "request_key": "charge-change-source",
            "preview_version": preview["preview_version"],
        }
        with patch(
            "fifo_app.inbound_charges.utc_now", return_value=datetime(2026, 12, 3, 2)
        ):
            original = self.success("POST", INBOUND_CHARGES, posted)

        def batch_allocations(batch_id):
            rows = self.success("GET", f"{INBOUND_CHARGES}?batch_id={batch_id}")["items"]
            return [(row["id"], Decimal(row["allocated_amount"])) for row in rows]

        self.assertEqual(batch_allocations(batch_a), [(original["id"], Decimal(20))])
        self.assertEqual(batch_allocations(batch_b), [(original["id"], Decimal(10))])
        self.assertEqual(batch_allocations(batch_c), [])
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(50))
        self.assertEqual(remaining(), [Decimal(75), Decimal(110), Decimal(60)])
        charged_provision = impairment()
        self.assertGreater(charged_provision, baseline)

        report_shop = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                "reports.profit_loss.read",
                "expenses.payroll",
                "reports.profit_loss.confirm",
                "reports.profit_loss.export",
            ),
        )
        denied_fees = report_shop.get(INBOUND_CHARGES, params={"batch_id": batch_a})
        self.assertEqual(
            (denied_fees.status_code, denied_fees.json()),
            (403, {"code": "purchase_cost_permission_denied"}),
        )
        report_path = "/api/v1/reports/store-profit-loss"
        month_query = {"store_id": shop, "month": "2026-11"}

        def report_request(method, suffix="", body=None, **params):
            return report_shop.request(
                method,
                report_path + suffix,
                params={**month_query, **params},
                json=body,
            )

        def report_json(method, suffix="", body=None, **params):
            response = report_request(method, suffix, body, **params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def frozen_versions():
            return report_json("GET", "/versions")["items"]

        def frozen_detail(version):
            return report_json("GET", f"/versions/{version['revision_id']}")

        self.assertEqual(frozen_versions(), [])
        denied = report_request("GET", "/versions", store_id=1)
        self.assertEqual(
            (denied.status_code, denied.json()),
            (403, {"code": "report_permission_denied"}),
        )
        self.assertEqual(
            self.request(
                "GET", f"{report_path}/confirmation?store_id={shop}&month=2026-11"
            ),
            (403, {"code": "report_permission_denied"}),
        )
        month_preview = report_json("GET", "/confirmation")
        self.assertIsNone(month_preview["version"])
        month_confirm = {
            "request_key": "first-charge-month-confirmation",
            "preview_version": month_preview["preview_version"],
        }
        first = report_json("POST", "/confirmation", month_confirm)
        self.assertFalse(first["duplicate"])
        self.assertEqual(first["report"], month_preview["report"])
        self.assertEqual(
            report_json("POST", "/confirmation", month_confirm),
            {**first, "duplicate": True},
        )
        self.assertEqual(frozen_versions(), [first["version"]])
        first_detail = frozen_detail(first["version"])
        other_shop = self.seed_cny_store("CHARGE-CHANGE-OTHER-SHOP")
        self.edit_expense(
            other_shop,
            "2026-11",
            "shared_admin",
            "override",
            "charge-change-other-expense",
            "7",
        )
        self.assertEqual(frozen_versions(), [first["version"]])

        detail = f"{INBOUND_CHARGES}/{original['id']}"
        path = f"{detail}/changes"
        correction = {
            "action": "correct",
            "expected_revision": original["revision_id"],
            "reason": "账单补差且将乙批换成丙批",
            "amount": "40",
            "allocation_basis": "weight",
            "allocations": [
                {"batch_id": batch_a, "basis_value": "1"},
                {"batch_id": batch_c, "basis_value": "3"},
            ],
        }
        estimate = self.success("POST", path + "/preview", correction)
        self.assertEqual(
            [
                (row["batch_id"], Decimal(row["difference"]))
                for row in estimate["changes"]
            ],
            [(batch_a, Decimal(-10)), (batch_b, Decimal(-10)), (batch_c, Decimal(30))],
        )
        self.assertEqual(remaining(), [Decimal(75), Decimal(110), Decimal(60)])
        submit = {
            **correction,
            "request_key": "charge-change-weight",
            "preview_version": estimate["preview_version"],
        }
        self.assertEqual(
            self.request("POST", path, {**submit, "amount": "41"}),
            (409, {"code": "charge_preview_stale"}),
        )

        run = ProvisionRestatement.run

        def fail_last_batch(job, *args):
            if job.product == products[2]:
                raise BusinessError("purchase_cost_provision_requires_review")
            return run(job, *args)

        with patch.object(ProvisionRestatement, "run", fail_last_batch):
            self.assertEqual(
                self.request("POST", path, submit),
                (409, {"code": "purchase_cost_provision_requires_review"}),
            )
        self.assertEqual(self.success("GET", detail), original)
        self.assertEqual(remaining(), [Decimal(75), Decimal(110), Decimal(60)])
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(50))
        self.assertEqual(impairment(), charged_provision)
        self.assertEqual(frozen_versions(), [first["version"]])
        # Simulate a failure after the new snapshot rows have been written.
        with patch(
            "fifo_app.monthly_reports.complete_refreshes",
            side_effect=BusinessError("report_snapshot_write_failed"),
        ):
            self.assertEqual(
                self.request("POST", path, submit),
                (409, {"code": "report_snapshot_write_failed"}),
            )
        self.assertEqual(self.success("GET", detail), original)
        self.assertEqual(report_json("GET"), first_detail["report"])
        self.assertEqual(frozen_versions(), [first["version"]])
        with patch(
            "fifo_app.inbound_charge_changes.utc_now",
            return_value=datetime(2026, 12, 4, 2),
        ):
            changed = self.success("POST", path, submit)
            self.assertEqual(
                self.success("POST", path, submit), {**changed, "duplicate": True}
            )
        self.assertEqual(changed["state"], "corrected")
        self.assertEqual(batch_allocations(batch_a), [(original["id"], Decimal(10))])
        self.assertEqual(batch_allocations(batch_b), [])
        self.assertEqual(batch_allocations(batch_c), [(original["id"], Decimal(30))])
        self.assertEqual(changed["changes"], estimate["changes"])
        self.assertEqual(
            [
                (row["batch_id"], Decimal(row["allocated_amount"]))
                for row in changed["lines"]
            ],
            [(batch_a, Decimal(10)), (batch_c, Decimal(30))],
        )
        self.assertEqual(changed["affected_months"], ["2026-11", "2026-12"])
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(46))
        self.assertEqual(
            Decimal(
                self.product_margin(shop, "2026-11")["items"][0]["gross_profit_cny"]
            ),
            Decimal(54),
        )
        self.assertEqual(remaining(), [Decimal(69), Decimal(100), Decimal(90)])
        self.assertTrue(baseline < impairment() < charged_provision)
        version_two, version_one = frozen_versions()
        self.assertEqual(version_one, first["version"])
        self.assertIsNone(version_two["confirmed_at"])
        second_detail = frozen_detail(version_two)
        self.assertEqual(second_detail["report"], report_json("GET"))
        self.assertEqual(frozen_detail(version_one), first_detail)
        stale = report_request(
            "POST",
            "/confirmation",
            {**month_confirm, "request_key": "stale-charge-month-confirmation"},
        )
        self.assertEqual(
            (stale.status_code, stale.json()),
            (409, {"code": "report_confirmation_stale"}),
        )
        self.assertEqual(
            self.success("GET", detail + f"?revision_id={original['revision_id']}"),
            original,
        )

        reversal = {
            "action": "reverse",
            "expected_revision": changed["revision_id"],
            "reason": "承运方撤销该费用单",
        }
        self.assertEqual(
            self.request(
                "POST",
                path + "/preview",
                {**reversal, "expected_revision": original["revision_id"]},
            ),
            (409, {"code": "inbound_charge_revision_conflict"}),
        )
        credit = self.success("POST", path + "/preview", reversal)
        self.assertEqual(
            [
                (row["batch_id"], Decimal(row["difference"]))
                for row in credit["changes"]
            ],
            [(batch_a, Decimal(-10)), (batch_c, Decimal(-30))],
        )
        undo = {
            **reversal,
            "request_key": "charge-change-reversal",
            "preview_version": credit["preview_version"],
        }
        barrier = Barrier(2, timeout=5)

        def reverse():
            barrier.wait()
            return self.success("POST", path, undo)

        with (
            patch(
                "fifo_app.inbound_charge_changes.utc_now",
                return_value=datetime(2026, 12, 5, 2),
            ),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            reversed_, replayed = sorted(
                (
                    future.result()
                    for future in (pool.submit(reverse), pool.submit(reverse))
                ),
                key=lambda row: row["duplicate"],
            )
        self.assertEqual(replayed, {**reversed_, "duplicate": True})
        self.assertEqual(
            (reversed_["state"], Decimal(reversed_["amount"]), reversed_["lines"]),
            ("reversed", Decimal(0), []),
        )
        self.assertEqual(
            self.success("POST", INBOUND_CHARGES, posted),
            {**original, "duplicate": True},
        )
        self.assertEqual(
            self.success("POST", path, submit), {**changed, "duplicate": True}
        )
        self.assertEqual(
            self.request("POST", path, {**undo, "request_key": "another-reversal"}),
            (409, {"code": "inbound_charge_already_reversed"}),
        )
        self.assertEqual(
            self.request("POST", path, {**undo, "reason": "不同内容"}),
            (409, {"code": "inbound_charge_request_conflict"}),
        )
        self.assertEqual(self.success("GET", detail), reversed_)
        self.assertEqual(batch_allocations(batch_a), [])
        self.assertEqual(batch_allocations(batch_c), [])
        listed = self.success("GET", INBOUND_CHARGES + "?search=CHANGE-30-TO-40")[
            "items"
        ]
        self.assertEqual(
            [(row["state"], Decimal(row["amount"])) for row in listed],
            [("reversed", Decimal(0))],
        )
        self.assertNotIn("allocated_amount", listed[0])
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(42))
        self.assertEqual(remaining(), [Decimal(63), Decimal(100), Decimal(60)])
        self.assertEqual(impairment(), baseline)
        self.assertEqual(self.costs(order)["components"][0]["allocations"][0], fifo)
        version_three, after_second, after_first = frozen_versions()
        self.assertEqual((after_first, after_second), (version_one, version_two))
        self.assertIsNone(version_three["confirmed_at"])
        self.assertEqual(frozen_detail(version_one), first_detail)
        self.assertEqual(frozen_detail(version_two), second_detail)
        self.assertEqual(frozen_detail(version_three)["report"], report_json("GET"))
        self.assertEqual(
            report_json("POST", "/confirmation", month_confirm),
            {**first, "duplicate": True},
        )
        self.assertEqual(frozen_versions(), [version_three, version_two, version_one])
        self.assertEqual(
            [
                (
                    entry["version_no"],
                    entry["reason_code"],
                    Decimal(entry["net_sales_cost_cny"]),
                )
                for entry in (version_one, version_two, version_three)
            ],
            [
                (1, "confirmation", Decimal(50)),
                (2, "inbound_charge_correction", Decimal(46)),
                (3, "inbound_charge_reversal", Decimal(42)),
            ],
        )
        for entry in (version_one, version_two, version_three):
            self.assertGreater(Decimal(entry["inventory_impairment_cny"]), Decimal(0))
            self.assertEqual(
                Decimal(entry["operating_profit_cny"]),
                Decimal(100)
                - Decimal(entry["net_sales_cost_cny"])
                - Decimal(entry["inventory_impairment_cny"]),
            )
        self.assertNotEqual(
            version_one["inventory_impairment_cny"],
            version_two["inventory_impairment_cny"],
        )
        self.assertNotEqual(
            version_two["inventory_impairment_cny"],
            version_three["inventory_impairment_cny"],
        )
        totals_fields = {
            "net_sales_cost_cny": "净销售成本",
            "inventory_impairment_cny": "本月新增跌价",
            "operating_profit_cny": "经营损益",
        }
        for base, compared in (
            (version_one, version_two),
            (version_two, version_three),
            (version_one, version_three),
            (version_three, version_one),
        ):
            comparison = report_json(
                "GET",
                "/comparison",
                base_id=base["revision_id"],
                comparison_id=compared["revision_id"],
            )
            self.assertEqual(
                (comparison["base"], comparison["comparison"]), (base, compared)
            )
            rows = {row["field"]: row for row in comparison["items"]}
            for field in totals_fields:
                row = rows[field]
                original_amount, latest_amount = (
                    Decimal(base[field]),
                    Decimal(compared[field]),
                )
                self.assertEqual(
                    (
                        Decimal(row["base_amount"]),
                        Decimal(row["comparison_amount"]),
                        Decimal(row["difference"]),
                    ),
                    (original_amount, latest_amount, latest_amount - original_amount),
                )
        same_id = version_one["revision_id"]
        duplicate = report_request(
            "GET", "/comparison", base_id=same_id, comparison_id=same_id
        )
        self.assertEqual(
            (duplicate.status_code, duplicate.json()),
            (422, {"code": "report_comparison_same_version"}),
        )
        outside_month = report_request(
            "GET",
            "/comparison",
            month="2026-12",
            base_id=same_id,
            comparison_id=version_three["revision_id"],
        )
        self.assertEqual(
            (outside_month.status_code, outside_month.json()),
            (404, {"code": "report_version_not_found"}),
        )

        export_path = f"/versions/{same_id}/export"
        outside_store = report_request("GET", export_path, store_id=1)
        self.assertEqual(outside_store.status_code, 403)
        self.assertEqual(
            self.request(
                "GET", f"{report_path}{export_path}?store_id={shop}&month=2026-11"
            )[0],
            403,
        )
        receipt = report_request("GET", export_path)
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt.headers["content-type"], EXCEL_MEDIA_TYPE)
        self.assertEqual(
            receipt.headers["content-disposition"],
            f'attachment; filename="store-{shop}-profit-loss-2026-11-v1.xlsx"',
        )
        workbook = load_workbook(
            BytesIO(receipt.content), data_only=True, read_only=True
        )
        with self.subTest("archived confirmed workbook"):
            try:
                values = {
                    cells[0]: cells[1]
                    for cells in workbook["店铺损益"].values
                    if cells[0] is not None
                }
                self.assertEqual((values["版本号"], values["确认状态"]), (1, "已确认"))
                self.assertEqual(
                    values["确认时间"],
                    datetime.fromisoformat(version_one["confirmed_at"])
                    .astimezone(ZoneInfo("Asia/Shanghai"))
                    .isoformat(sep=" ", timespec="seconds"),
                )
                for field, label in totals_fields.items():
                    self.assertEqual(
                        Decimal(str(values[label])),
                        Decimal(first_detail["report"][field]),
                    )
                self.assertNotEqual(
                    Decimal(str(values["净销售成本"])),
                    Decimal(version_three["net_sales_cost_cny"]),
                )
            finally:
                workbook.close()

        archived = VersionDetail.model_validate(first_detail)
        precise = Decimal("123456789012345.000001")
        pending = archived.report.model_copy(
            update={
                "store_name": "=1+1",
                "net_sales_cost_cny": None,
                "revenue_cny": precise,
            }
        )
        amounts = {
            entry.field: entry for entry in compare_amounts(archived.report, pending)
        }
        self.assertIsNone(amounts["net_sales_cost_cny"].difference)
        synthetic = archived.model_copy(update={"report": pending})
        workbook = load_workbook(
            BytesIO(workbook_bytes(synthetic, ZoneInfo("Asia/Shanghai"), "zh-CN")),
            read_only=True,
        )
        try:
            cells = {
                left.value: right
                for left, right in workbook["店铺损益"].iter_rows()
                if left.value is not None
            }
            self.assertEqual(
                (cells["店铺"].value, cells["店铺"].data_type), ("=1+1", "s")
            )
            self.assertEqual(cells["整单实收"].value, str(precise))
            self.assertIsNone(cells["净销售成本"].value)
        finally:
            workbook.close()
        page_one = report_json("GET", "/versions", limit=1)
        self.assertEqual(
            page_one,
            {"items": [version_three], "next_before_id": version_three["revision_id"]},
        )
        self.assertEqual(
            report_json("GET", "/versions", before_id=page_one["next_before_id"])[
                "items"
            ],
            [version_two, version_one],
        )
        self.assertEqual(report_json("GET", "/versions", month="2026-12")["items"], [])
        latest_preview = report_json("GET", "/confirmation")
        self.assertEqual(latest_preview["version"], version_three)
        last_confirmed = report_json(
            "POST",
            "/confirmation",
            {
                "request_key": "latest-charge-month-confirmation",
                "preview_version": latest_preview["preview_version"],
            },
        )
        self.assertEqual(
            last_confirmed["version"]["revision_id"], version_three["revision_id"]
        )
        self.assertIsNotNone(last_confirmed["version"]["confirmed_at"])
        self.assertEqual(
            frozen_versions(), [last_confirmed["version"], version_two, version_one]
        )
        self.balance(products[0], 6, 6)
        self.balance(products[1], 5, 5)
        self.balance(products[2], 5, 5)
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    select(movement.c.id, movement.c.qty_delta)
                    .where(movement.c.product_id.in_(products))
                    .order_by(movement.c.id)
                ).all(),
                stock,
            )
            revision, line = tables["cost_revision"], tables["inbound_charge_line"]
            history = connection.execute(
                select(revision.c.previous_revision_id, revision.c.reverses_id)
                .where(revision.c.charge_id == int(original["id"]))
                .order_by(revision.c.id)
            ).all()
            self.assertEqual(
                history,
                [
                    (None, None),
                    (int(original["revision_id"]), None),
                    (int(changed["revision_id"]), int(changed["revision_id"])),
                ],
            )
            self.assertEqual(
                connection.scalar(
                    select(func.sum(line.c.allocated_amount)).where(
                        line.c.charge_id == int(original["id"])
                    )
                ),
                Decimal(30),
            )

    def test_inbound_charge_preserves_batches_and_restates_the_original_sale_month(
        self,
    ) -> None:
        self.grant_company_impairment()
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"code": BATCH_COST_MANAGE},
            )
        store = self.seed_cny_store("CHARGE-DEMO-SHOP")
        product_a, product_b = [
            self.seed_product(f"CHARGE-DEMO-{key}", stores=(store,)) for key in "AB"
        ]
        receipts = [
            self.receipt(
                product,
                f"CHARGE-DEMO-LOT-{key}",
                28,
                qty,
                price,
                received_at="2026-11-28T09:00:00+08:00",
                impairment_store_ids=[str(store)],
            )
            for product, key, qty, price in (
                (product_a, "A", 10, "10"),
                (product_b, "B", 5, "20"),
            )
        ]
        batch_a, batch_b = [
            self.success("POST", RECEIPTS, receipt)["batch_id"] for receipt in receipts
        ]
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "CHARGE-DEMO-A",
                "CHARGE-DEMO-SALE",
                30,
                4,
                store_id=store,
                paid_at="2026-11-30T10:00:00+08:00",
                order_price="100",
            ),
        )
        self.zero_expenses(store, "2026-11")
        self.zero_expenses(store, "2026-12")
        for product in (product_a, product_b):
            write_transaction(
                self.engine,
                lambda connection, product=product: settle_product(
                    connection,
                    tables,
                    product,
                    first=date(2026, 11, 28),
                    through=date(2026, 12, 2),
                    entity=1,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    actor=1,
                    now=datetime(2026, 12, 3),
                ),
            )
        before = self.costs(order)["components"][0]["allocations"][0]
        before_provision = self.impairment("2026-11", product_id=product_a)["totals"][
            "new_cny"
        ]
        paths = [
            f"/api/v1/inventory/batches/{batch}/cost" for batch in (batch_a, batch_b)
        ]
        before_batch = [self.success("GET", path) for path in paths]
        draft = {
            "category": "shipping",
            "source_ref": "CHARGE-MONTH-SHIPPING",
            "document_date": "2026-12-03",
            "amount": "30.00",
            "allocations": [{"batch_id": batch_b}, {"batch_id": batch_a}],
        }
        preview = self.success("POST", INBOUND_CHARGES + "/preview", draft)
        self.assertEqual(
            [
                (
                    line["batch_id"],
                    line["receipt_qty"],
                    Decimal(line["allocated_amount"]),
                )
                for line in preview["lines"]
            ],
            [(batch_a, 10, Decimal(20)), (batch_b, 5, Decimal(10))],
        )
        self.assertEqual(Decimal(preview["allocated_total"]), Decimal(30))
        self.assertEqual(preview["allocation_basis"], "quantity")
        payload = {
            **draft,
            "request_key": "monthly-shipping",
            "preview_version": preview["preview_version"],
        }
        self.assertEqual(
            self.request("POST", INBOUND_CHARGES, {**payload, "amount": "31"}),
            (409, {"code": "charge_preview_stale"}),
        )

        run = ProvisionRestatement.run

        def fail_second_product(job, *args):
            if job.product == product_b:
                raise BusinessError("purchase_cost_provision_requires_review")
            return run(job, *args)

        with patch.object(ProvisionRestatement, "run", fail_second_product):
            self.assertEqual(
                self.request("POST", INBOUND_CHARGES, payload),
                (409, {"code": "purchase_cost_provision_requires_review"}),
            )
        self.assertEqual([self.success("GET", path) for path in paths], before_batch)
        self.assertEqual(Decimal(self.costs(order)["actual_cost"]), Decimal(40))
        self.assertEqual(
            self.success("GET", INBOUND_CHARGES + "?search=CHARGE-MONTH-SHIPPING")[
                "items"
            ],
            [],
        )

        with patch(
            "fifo_app.inbound_charges.utc_now", return_value=datetime(2026, 12, 3, 2)
        ):
            booked = self.success("POST", INBOUND_CHARGES, payload)
            self.assertEqual(
                self.success("POST", INBOUND_CHARGES, payload),
                {**booked, "duplicate": True},
            )
        self.assertEqual(booked["lines"], preview["lines"])
        self.assertEqual(Decimal(booked["allocated_total"]), Decimal(booked["amount"]))
        self.assertEqual(booked["affected_months"], ["2026-11", "2026-12"])
        self.assertEqual(
            self.success("GET", f"{INBOUND_CHARGES}/{booked['id']}"), booked
        )
        self.assertEqual(
            self.success(
                "POST",
                INBOUND_CHARGES,
                {
                    **payload,
                    "request_key": "same-document-another-key",
                    "allocations": list(reversed(draft["allocations"])),
                },
            ),
            {**booked, "duplicate": True},
        )
        self.assertEqual(
            self.request("POST", INBOUND_CHARGES, {**payload, "amount": "31"}),
            (409, {"code": "inbound_charge_request_conflict"}),
        )
        after = self.costs(order)["components"][0]["allocations"][0]
        self.assertEqual(
            (after["batch_id"], after["quantity"], after["matched_at"]),
            (before["batch_id"], 4, before["matched_at"]),
        )
        self.assertEqual(Decimal(after["cost_amount"]), Decimal(48))
        self.assertEqual(
            Decimal(
                self.product_margin(store, "2026-11")["items"][0]["gross_profit_cny"]
            ),
            Decimal(52),
        )
        self.assertEqual(
            Decimal(self.profit_loss(store, "2026-12")["actual_fifo_cost_cny"]),
            Decimal(0),
        )
        self.assertGreater(
            Decimal(
                self.impairment("2026-11", product_id=product_a)["totals"]["new_cny"]
            ),
            Decimal(before_provision),
        )
        self.balance(product_a, 6, 6)
        self.balance(product_b, 5, 5)
        self.assertEqual(
            [
                Decimal(self.success("GET", path)["current"]["remaining_cost"])
                for path in paths
            ],
            [Decimal(72), Decimal(110)],
        )
        self.assertTrue(self.success("POST", RECEIPTS, receipts[0])["duplicate"])
        with self.engine.connect() as connection:
            charge, line, revision, revision_line, log = (
                tables[name]
                for name in (
                    "inbound_charge",
                    "inbound_charge_line",
                    "cost_revision",
                    "cost_revision_line",
                    "audit_log",
                )
            )
            identifier = int(booked["id"])
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(charge)
                    .where(charge.c.source_ref == draft["source_ref"])
                ),
                1,
            )
            self.assertEqual(
                connection.scalar(
                    select(func.sum(line.c.allocated_amount)).where(
                        line.c.charge_id == identifier
                    )
                ),
                Decimal(30),
            )
            self.assertEqual(
                connection.execute(
                    select(
                        func.count(),
                        func.sum(
                            revision_line.c.new_amount - revision_line.c.old_amount
                        ),
                    )
                    .join(revision, revision.c.id == revision_line.c.revision_id)
                    .where(revision.c.charge_id == identifier)
                ).one(),
                (2, Decimal(30)),
            )
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(log)
                    .where(
                        log.c.entity_id == booked["id"],
                        log.c.action == "inventory.inbound_charge.post",
                    )
                ),
                1,
            )

    def test_inbound_charge_validates_bases_and_serializes_retries_for_one_product(
        self,
    ) -> None:
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"code": BATCH_COST_MANAGE},
            )
        store = self.seed_cny_store("CHARGE-BASES-SHOP")
        product = self.seed_product("CHARGE-BASES-SKU", stores=(store,))
        batch_a, batch_b = [
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"CHARGE-BASES-{key}",
                    day,
                    qty,
                    price,
                    shipping_cost=freight,
                ),
            )["batch_id"]
            for key, day, qty, price, freight in (
                ("A", 1, 10, "10", "20"),
                ("B", 2, 5, "40", "0"),
            )
        ]
        draft = {
            "category": "other",
            "source_ref": "CHARGE-BASES-OTHER",
            "document_date": "2026-12-03",
            "amount": "10",
            "allocations": [{"batch_id": batch_a}, {"batch_id": batch_b}],
        }

        def manual(basis, values):
            return {
                **draft,
                "allocation_basis": basis,
                "allocations": [
                    {"batch_id": identifier, "basis_value": value}
                    for identifier, value in zip(
                        (batch_a, batch_b), values, strict=True
                    )
                ],
            }

        for body, units, expected in (
            (manual("weight", ("30.00000001", "10")), "kg", ("7.50", "2.50")),
            (manual("volume", ("1", "3")), "m3", ("2.50", "7.50")),
            ({**draft, "allocation_basis": "value"}, "CNY", ("3.33", "6.67")),
            (
                {**manual("weight", ("1", "1")), "amount": "0.01"},
                "kg",
                ("0.01", "0.00"),
            ),
        ):
            result = self.success("POST", INBOUND_CHARGES + "/preview", body)
            self.assertEqual(
                [line["basis_unit"] for line in result["lines"]], [units] * 2
            )
            self.assertEqual(
                [Decimal(line["allocated_amount"]) for line in result["lines"]],
                [Decimal(v) for v in expected],
            )
            self.assertEqual(
                Decimal(result["allocated_total"]), Decimal(result["amount"])
            )
        self.assertEqual(
            self.request(
                "POST",
                INBOUND_CHARGES + "/preview",
                {**draft, "allocation_basis": "weight"},
            ),
            (422, {"code": "inbound_charge_basis_required"}),
        )
        self.assertEqual(
            self.request(
                "POST",
                INBOUND_CHARGES + "/preview",
                {**draft, "allocations": draft["allocations"][:1] * 2},
            ),
            (422, {"code": "inbound_charge_duplicate_batch"}),
        )

        volume = manual("volume", ("1", "3"))
        before_sale = self.success("POST", INBOUND_CHARGES + "/preview", volume)
        sale = self.success(
            "POST",
            SYNC,
            self.order("CHARGE-BASES-SKU", "CHARGE-BASES-SALE", 3, 1, store_id=store),
        )
        self.assertEqual(
            self.request(
                "POST",
                INBOUND_CHARGES,
                {
                    **volume,
                    "request_key": "charge-bases",
                    "preview_version": before_sale["preview_version"],
                },
            ),
            (409, {"code": "charge_preview_stale"}),
        )
        refreshed = self.success("POST", INBOUND_CHARGES + "/preview", volume)
        payload = {
            **volume,
            "request_key": "charge-bases",
            "preview_version": refreshed["preview_version"],
        }
        barrier = Barrier(2, timeout=5)

        def post():
            barrier.wait()
            return self.success("POST", INBOUND_CHARGES, payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = sorted(
                (future.result() for future in (pool.submit(post), pool.submit(post))),
                key=lambda row: row["duplicate"],
            )
        self.assertFalse(first["duplicate"])
        self.assertEqual(second, {**first, "duplicate": True})
        self.assertEqual(Decimal(self.costs(sale)["actual_cost"]), Decimal("12.25"))
        with self.engine.connect() as connection:
            fifo = tables["fifo_revision"]
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(fifo)
                    .where(
                        fifo.c.product_id == product,
                        fifo.c.source_key == f"purchase-cost:{first['revision_id']}",
                    )
                ),
                1,
            )

        free_batch = self.success(
            "POST", RECEIPTS, self.receipt(product, "CHARGE-BASES-FREE", 4, 1, "0")
        )["batch_id"]
        value = {
            **draft,
            "source_ref": "CHARGE-BASES-FREE-VALUE",
            "allocation_basis": "value",
            "amount": "3",
            "allocations": [{"batch_id": batch_b}, {"batch_id": free_batch}],
        }
        value_preview = self.success("POST", INBOUND_CHARGES + "/preview", value)
        value_posted = self.success(
            "POST",
            INBOUND_CHARGES,
            {
                **value,
                "request_key": "charge-bases-free-value",
                "preview_version": value_preview["preview_version"],
            },
        )
        self.assertEqual(
            [Decimal(row["allocated_amount"]) for row in value_posted["lines"]],
            [Decimal(3), Decimal(0)],
        )

    def test_impairment_report_company_unallocated_and_store_access(self) -> None:
        self.grant_company_impairment()
        store_a = self.seed_cny_store("IMPAIRMENT-REPORT-A")
        store_b = self.seed_cny_store("IMPAIRMENT-REPORT-B")
        product = self.seed_product("IMPAIRMENT-REPORT-SKU", stores=(store_a, store_b))
        first, second = [
            int(
                self.success(
                    "POST",
                    RECEIPTS,
                    self.receipt(
                        product,
                        f"IMPAIRMENT-REPORT-LOT-{key}",
                        1,
                        2,
                        "100",
                        received_at=received_at,
                    ),
                )["batch_id"]
            )
            for key, received_at in [
                (1, "2026-02-27T09:00:00+08:00"),
                (2, "2026-03-10T09:00:00+08:00"),
            ]
        ]
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            allocation = connection.execute(
                tables["batch_allocation"]
                .insert()
                .values(
                    batch_id=first,
                    revision=1,
                    mode="from_arrival",
                    effective_on=date(2026, 2, 27),
                    operator_id=1,
                    reason="本地跌价承担店铺",
                    recorded_at=START,
                )
            ).lastrowid
            connection.execute(
                tables["batch_allocation_store"].insert(),
                [
                    {"allocation_id": allocation, "store_id": shop}
                    for shop in (store_a, store_b)
                ],
            )
            for batch, day, amount, owners, expires in (
                (first, date(2026, 2, 28), 6, (3, 2), None),
                (first, date(2026, 3, 1), 10, (4, 4), None),
                (second, date(2026, 3, 11), 5, (), None),
                (first, date(2026, 3, 3), 99, (), 2),
            ):
                movement = connection.execute(
                    tables["provision_movement"]
                    .insert()
                    .values(
                        batch_id=batch,
                        product_id=product,
                        business_date=day,
                        movement_type="accrual",
                        amount=amount,
                        source_key=f"daily:accrual:{day}",
                        calc_revision=1,
                        valid_to_rev=expires,
                    )
                ).lastrowid
                if owners:
                    connection.execute(
                        tables["provision_share"].insert(),
                        [
                            {
                                "movement_id": movement,
                                "allocation_id": allocation,
                                "batch_id": batch,
                                "store_id": shop,
                                "amount": part,
                            }
                            for shop, part in zip(
                                (store_a, store_b), owners, strict=True
                            )
                        ],
                    )

        month = "2026-03"
        company = self.impairment(month, search="IMPAIRMENT-REPORT-SKU")
        row = company["items"][0]
        self.assertEqual(
            (
                row["product_id"],
                row["batch_count"],
                row["youngest_days"],
                row["oldest_days"],
            ),
            (str(product), 2, 21, 32),
        )
        self.assertEqual(
            [
                Decimal(company["totals"][key])
                for key in ("opening_cny", "new_cny", "closing_cny")
            ],
            [Decimal(6), Decimal(15), Decimal(21)],
        )
        pending = self.impairment(
            month, scope="unallocated", product_id=product, limit=1
        )
        self.assertEqual(company["unallocated_totals"], pending["totals"])
        self.assertEqual(
            (pending["items"][0]["batch_id"], pending["next_after_id"]),
            (str(first), str(first)),
        )
        next_page = self.impairment(
            month,
            scope="unallocated",
            product_id=product,
            limit=1,
            after_id=pending["next_after_id"],
        )
        self.assertEqual(
            (next_page["items"][0]["batch_id"], next_page["next_after_id"]),
            (str(second), None),
        )
        self.assertEqual(pending["totals"], next_page["totals"])
        self.assertEqual(Decimal(pending["totals"]["new_cny"]), Decimal(7))
        self.assertEqual(Decimal(pending["totals"]["closing_cny"]), Decimal(8))
        allocated = Decimal(0)
        for owner in (store_a, store_b):
            scoped = self.impairment(
                month, scope="store", store_id=owner, product_id=product
            )
            self.assertEqual([row["batch_id"] for row in scoped["items"]], [str(first)])
            self.assertIsNone(scoped["unallocated_totals"])
            added = Decimal(scoped["totals"]["new_cny"])
            self.assertEqual(
                added,
                Decimal(self.profit_loss(owner, month)["inventory_impairment_cny"]),
            )
            allocated += added
        self.assertEqual(
            allocated + Decimal(pending["totals"]["new_cny"]),
            Decimal(company["totals"]["new_cny"]),
        )
        company_summary = self.success("GET", f"/api/v1/reports/store-profit-loss/summary?month={month}")
        all_pending = self.impairment(month, scope="unallocated")["totals"]["new_cny"]
        self.assertEqual(Decimal(company_summary["unallocated_impairment_cny"]), Decimal(all_pending))
        self.assertEqual(
            Decimal(company_summary["totals_including_unallocated"]["inventory_impairment_cny"]),
            Decimal(company_summary["totals"]["inventory_impairment_cny"]) + Decimal(all_pending),
        )

        clerk = self.cancellation_client(
            store_a, costs=False, extra_permissions=(IMPAIRMENT_READ,)
        )
        allowed = clerk.get(
            IMPAIRMENT,
            params={
                "month": month,
                "scope": "store",
                "store_id": store_a,
                "product_id": product,
            },
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(Decimal(allowed.json()["totals"]["new_cny"]), Decimal(4))
        scoped = clerk.get(
            IMPAIRMENT,
            params={"month": month, "scope": "authorized", "product_id": product},
        )
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual(scoped.json()["totals"], allowed.json()["totals"])
        self.assertEqual(
            [shop["store_id"] for shop in scoped.json()["stores"]], [str(store_a)]
        )
        self.assertEqual(
            scoped.json()["stores"][0]["amounts"], allowed.json()["totals"]
        )
        for scope in (
            {"scope": "all"},
            {"scope": "unallocated"},
            {"scope": "store", "store_id": store_b},
        ):
            denied = clerk.get(IMPAIRMENT, params={"month": month, **scope})
            self.assertEqual(
                (denied.status_code, denied.json()),
                (403, {"code": "report_permission_denied"}),
            )

    def test_unshipped_cancellation_books_daily_impairment_in_confirmation_month(
        self,
    ) -> None:
        sale_store = self.seed_cny_store("CANCEL-PROVISION-SALE")
        assigned_store = self.seed_cny_store("CANCEL-PROVISION-ASSIGNED")
        product = self.seed_product("CANCEL-PROVISION", stores=(sale_store,))
        older, newer = [
            int(
                self.success(
                    "POST",
                    RECEIPTS,
                    self.receipt(
                        product,
                        f"CANCEL-PROVISION-{day}",
                        1,
                        count,
                        "100",
                        received_at=f"2026-11-{day}T09:00:00+08:00",
                    ),
                )["batch_id"]
            )
            for day, count in [(20, 2), (26, 1)]
        ]
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "CANCEL-PROVISION",
                "CANCEL-PROVISION-ORDER",
                1,
                6,
                store_id=sale_store,
                paid_at="2026-11-29T10:00:00+08:00",
                order_price="900",
            ),
        )
        component = self.costs(order)["components"][0]["component_id"]
        self.balance(product, -3, 0, 3)
        self.zero_expenses(sale_store, "2026-12")
        self.zero_expenses(assigned_store, "2026-12")
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            rule = tables["product_rule"]
            stable, new = [
                connection.execute(
                    rule.insert().values(
                        product_id=product,
                        effective_on=day,
                        revision=1,
                        product_type=kind,
                        safe_qty=1,
                        operator_id=1,
                        reason="本地计提规则",
                        recorded_at=START,
                    )
                ).lastrowid
                for day, kind in [("2026-11-20", "stable"), ("2026-12-02", "new")]
            ]
            policy = tables["provision_policy"]
            november_rate, december_rate = [
                connection.execute(
                    policy.insert().values(
                        effective_on=day,
                        revision=1,
                        stable_rate=rate,
                        new_rate=Decimal("0.005"),
                        cap_rate=cap,
                        operator_id=1,
                        reason="本地计提参数",
                        recorded_at=START,
                    )
                ).lastrowid
                for day, rate, cap in [
                    ("2026-11-20", Decimal("0.01"), Decimal("0.11")),
                    ("2026-12-01", Decimal("0.02"), Decimal("0.105")),
                ]
            ]
            allocation, members = (
                tables["batch_allocation"],
                tables["batch_allocation_store"],
            )
            owner_ids = []
            for batch, owner_day, revision, shop_ids in (
                (older, "2026-11-20", 1, (sale_store, assigned_store)),
                (older, "2026-12-01", 2, (assigned_store,)),
                (newer, "2026-11-26", 1, (assigned_store,)),
            ):
                owner = connection.execute(
                    allocation.insert().values(
                        batch_id=batch,
                        effective_on=owner_day,
                        revision=revision,
                        mode="from_arrival" if revision == 1 else "from_change_date",
                        operator_id=1,
                        reason="本地跌价店铺归属",
                        recorded_at=START,
                    )
                ).lastrowid
                owner_ids.append(owner)
                connection.execute(
                    members.insert(),
                    [{"allocation_id": owner, "store_id": shop} for shop in shop_ids],
                )

            detail = tables["sale_cost_detail"]
            issued = connection.execute(
                select(detail).where(
                    detail.c.component_id == int(component), detail.c.batch_id == older
                )
            ).one()
            movement, share = tables["provision_movement"], tables["provision_share"]
            written_off = None
            for kind, amount in (("accrual", 18), ("sale_writeoff", -18)):
                entry = connection.execute(
                    movement.insert().values(
                        batch_id=older,
                        product_id=product,
                        business_date="2026-11-29",
                        movement_type=kind,
                        amount=amount,
                        source_key=f"cancel-demo-historical-{kind}",
                        calc_revision=issued.valid_from_rev,
                        policy_revision=november_rate,
                        rule_revision=stable,
                    )
                ).lastrowid
                connection.execute(
                    share.insert(),
                    [
                        {
                            "movement_id": entry,
                            "allocation_id": owner_ids[0],
                            "batch_id": older,
                            "store_id": shop,
                            "amount": amount // 2,
                        }
                        for shop in (sale_store, assigned_store)
                    ],
                )
                if kind == "sale_writeoff":
                    written_off = entry
            connection.execute(
                tables["issue_part"]
                .insert()
                .values(
                    cost_detail_id=issued.id,
                    component_id=int(component),
                    product_id=product,
                    batch_id=older,
                    part_no=1,
                    quantity=2,
                    prior_stock_days=9,
                    writeoff_amount=18,
                    movement_id=written_off,
                )
            )

        before = (
            self.profit_loss(sale_store, "2026-11"),
            self.profit_loss(assigned_store, "2026-11"),
            self.product_margin(sale_store, "2026-11"),
        )
        self.assertEqual(Decimal(before[0]["inventory_impairment_cny"]), Decimal(9))
        operator = self.cancellation_client(sale_store)
        payload = {
            "order_id": order["order_id"],
            "component_id": component,
            "quantity": 5,
            "not_shipped": True,
            "warehouse_reference": "WH-PROVISION-001",
            "evidence": "本地验收，仓库核对待发实物",
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 12, 1, 17)
        ):
            preview = operator.post(CANCEL_PREVIEW, json=payload)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(
                [
                    (part["batch_id"], part["quantity"])
                    for part in preview.json()["parts"]
                ],
                [(None, 3), (str(newer), 1), (str(older), 1)],
            )
            body = {
                **payload,
                "preview_version": preview.json()["preview_version"],
                "request_key": "cancel-provision-first",
            }
            confirmed = operator.post(CANCEL_CONFIRM, json=body)
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            posted = confirmed.json()
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2027, 1, 3, 2)
        ):
            repeated = operator.post(
                CANCEL_CONFIRM,
                json={**body, "request_key": "cancel-provision-repeated"},
            )
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json(), {**posted, "duplicate": True})

        self.balance(product, 2, 2)
        self.assertEqual(posted["confirmation_month"], "2026-12")
        self.assertEqual(Decimal(posted["impairment_catchup_cny"]), Decimal(2))
        self.assertEqual(Decimal(posted["restored_provision_cny"]), Decimal(9))
        self.assertEqual(Decimal(posted["unallocated_catchup_cny"]), Decimal(0))
        self.assertEqual(
            (
                self.profit_loss(sale_store, "2026-11"),
                self.profit_loss(assigned_store, "2026-11"),
                self.product_margin(sale_store, "2026-11"),
            ),
            before,
        )
        for store, expected_accrual, expected_margin, expected_profit in (
            (sale_store, "0.50", "500", "499.50"),
            (assigned_store, "1.50", "0", "-1.50"),
        ):
            report = self.profit_loss(store, "2026-12")
            self.assertEqual(
                Decimal(report["cancel_impairment_catchup_cny"]),
                Decimal(expected_accrual),
            )
            self.assertEqual(
                Decimal(report["inventory_impairment_cny"]), Decimal(expected_accrual)
            )
            self.assertEqual(
                Decimal(report["gross_profit_cny"]), Decimal(expected_margin)
            )
            self.assertEqual(
                Decimal(report["operating_profit_cny"]), Decimal(expected_profit)
            )
        self.assertEqual(
            Decimal(
                self.product_margin(sale_store, "2026-12")["items"][0][
                    "gross_profit_cny"
                ]
            ),
            Decimal(500),
        )
        self.assertFalse(self.product_margin(assigned_store, "2026-12")["items"])
        self.assertEqual(
            Decimal(
                self.profit_loss(sale_store, "2027-01")["cancel_impairment_catchup_cny"]
            ),
            Decimal(0),
        )

        with self.engine.connect() as connection:
            source, movement = tables["cancel_source"], tables["provision_movement"]
            records = connection.execute(
                select(
                    movement.c.batch_id,
                    movement.c.business_date,
                    movement.c.basis_date,
                    movement.c.movement_type,
                    movement.c.amount,
                    movement.c.policy_revision,
                    movement.c.rule_revision,
                    source.c.shortage_id,
                )
                .join(source, source.c.id == movement.c.cancel_source_id)
                .where(source.c.adjustment_id == int(posted["adjustment_id"]))
                .order_by(movement.c.basis_date, movement.c.batch_id)
            ).all()
            self.assertEqual(
                [
                    (
                        row.batch_id,
                        row.basis_date.isoformat() if row.basis_date else None,
                        row.movement_type,
                        row.amount,
                        row.policy_revision,
                        row.rule_revision,
                    )
                    for row in records
                ],
                [
                    (older, None, "cancel_restore", Decimal(9), None, None),
                    (older, "2026-11-30", "accrual", Decimal(1), november_rate, stable),
                    (
                        older,
                        "2026-12-01",
                        "accrual",
                        Decimal("0.50"),
                        december_rate,
                        stable,
                    ),
                    (
                        newer,
                        "2026-12-02",
                        "accrual",
                        Decimal("0.50"),
                        december_rate,
                        new,
                    ),
                ],
            )
            self.assertTrue(
                all(
                    row.shortage_id is None
                    and row.business_date.isoformat() == "2026-12-02"
                    for row in records
                )
            )
            batch = tables["inventory_batch"]
            self.assertEqual(
                connection.execute(
                    select(batch.c.id, batch.c.received_at, batch.c.remaining_qty)
                    .where(batch.c.product_id == product)
                    .order_by(batch.c.received_at)
                ).all(),
                [
                    (older, datetime(2026, 11, 20, 1), 1),
                    (newer, datetime(2026, 11, 26, 1), 1),
                ],
            )
            job = tables["report_refresh"]
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(job)
                    .where(
                        job.c.source_type == "inventory_cancel_provision",
                        job.c.scope_key == f"store:{assigned_store}",
                    )
                ),
                1,
            )

    def test_unshipped_partial_cancellation_cross_month_and_fifo_replay(self) -> None:
        store = self.seed_cny_store("CANCEL-MIXED-STORE")
        product = self.seed_product("CANCEL-MIXED", stores=(store,))
        first, second = [
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"CANCEL-MIXED-{index}",
                    1,
                    qty,
                    price,
                    received_at=f"2026-01-{index + 3:02d}T09:00:00+08:00",
                ),
            )
            for index, qty, price in [(1, 2, "40.00"), (2, 1, "60.00")]
        ]
        order_body = self.order(
            "CANCEL-MIXED",
            "CANCEL-MIXED-ORDER",
            1,
            6,
            store_id=store,
            paid_at="2026-01-08T10:00:00+08:00",
            order_price="480.00",
        )
        order = self.success("POST", SYNC, order_body)
        component = self.costs(order)["components"][0]
        self.balance(product, -3, 0, 3)
        january = (
            self.profit_loss(store, "2026-01"),
            self.product_margin(store, "2026-01"),
        )
        self.assertEqual(Decimal(january[0]["fifo_sales_cost_cny"]), Decimal(320))
        self.zero_expenses(store, "2026-02")
        self.assertEqual(
            Decimal(self.profit_loss(store, "2026-02")["gross_profit_cny"]), Decimal(0)
        )
        payload = {
            "order_id": order["order_id"],
            "component_id": component["component_id"],
            "quantity": 5,
            "warehouse_reference": "CANCEL-WH-001",
            "not_shipped": True,
            "evidence": "本地验收，核对待发商品及拣货记录",
        }
        operator = self.cancellation_client(store)
        unrelated_store = self.seed_cny_store("CANCEL-OTHER-STORE")
        outsider = self.cancellation_client(unrelated_store)

        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 1, 31, 17)
        ):
            self.assertEqual(
                self.request("POST", CANCEL_PREVIEW, payload),
                (403, {"code": "cancel_session_required"}),
            )
            self.assertEqual(
                outsider.post(CANCEL_PREVIEW, json=payload).json(),
                {"code": "cancel_permission_denied"},
            )
            self.assertEqual(
                operator.post(
                    CANCEL_PREVIEW, json={**payload, "not_shipped": False}
                ).json(),
                {"code": "cancel_unshipped_evidence_required"},
            )
            preview = operator.post(CANCEL_PREVIEW, json=payload)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(
                [
                    (
                        part["cost_state"],
                        part["quantity"],
                        part["batch_id"],
                        Decimal(part["reversed_cost"]),
                    )
                    for part in preview.json()["parts"]
                ],
                [
                    ("estimated", 3, None, Decimal(180)),
                    ("actual", 1, second["batch_id"], Decimal(60)),
                    ("actual", 1, first["batch_id"], Decimal(40)),
                ],
            )
            body = {
                **payload,
                "preview_version": preview.json()["preview_version"],
                "request_key": "cancel-request-first",
            }
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(
                    pool.map(
                        lambda key: operator.post(
                            CANCEL_CONFIRM, json={**body, "request_key": key}
                        ),
                        [body["request_key"], "cancel-request-parallel"],
                    )
                )
            for reply in replies:
                self.assertEqual(reply.status_code, 200, reply.text)
            posted, duplicate = sorted(
                (reply.json() for reply in replies), key=lambda item: item["duplicate"]
            )
            self.assertFalse(posted["duplicate"])
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(posted, {**duplicate, "duplicate": False})
            self.assertEqual(posted["confirmation_month"], "2026-02")
            self.assertEqual(Decimal(posted["unallocated_catchup_cny"]), Decimal(24))
            self.assertEqual(operator.post(CANCEL_CONFIRM, json=body).json(), duplicate)
            conflicting = operator.post(CANCEL_CONFIRM, json={**body, "quantity": 4})
            self.assertEqual(
                (conflicting.status_code, conflicting.json()),
                (409, {"code": "cancel_request_conflict"}),
            )
            excess = operator.post(
                CANCEL_PREVIEW,
                json={
                    **payload,
                    "quantity": 2,
                    "warehouse_reference": "CANCEL-WH-EXCESS",
                },
            )
            self.assertEqual(excess.json(), {"code": "cancel_quantity_exceeds_source"})

        self.balance(product, 2, 2)
        self.assertEqual(Decimal(self.costs(order)["total_cost"]), Decimal(320))
        self.assertEqual(
            (self.profit_loss(store, "2026-01"), self.product_margin(store, "2026-01")),
            january,
        )
        february = self.profit_loss(store, "2026-02")
        line = self.product_margin(store, "2026-02")["items"][0]
        self.assertEqual(Decimal(february["operating_profit_cny"]), Decimal(280))
        for report in (february, line):
            self.assertEqual(
                Decimal(report["cancel_actual_cost_reversal_cny"]), Decimal(100)
            )
            self.assertEqual(
                Decimal(report["cancel_estimated_cost_reversal_cny"]), Decimal(180)
            )
            self.assertEqual(Decimal(report["net_sales_cost_cny"]), Decimal(-280))
            self.assertEqual(Decimal(report["gross_profit_cny"]), Decimal(280))
            self.assertEqual(Decimal(report["refunds_cny"]), Decimal(0))

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    text(
                        "SELECT id,remaining_qty FROM inventory_batch WHERE product_id=:product ORDER BY received_at"
                    ),
                    {"product": product},
                ).all(),
                [(int(first["batch_id"]), 1), (int(second["batch_id"]), 1)],
            )
            self.assertEqual(
                connection.execute(
                    text(
                        "SELECT COUNT(*),SUM(qty_delta) FROM stock_movement WHERE product_id=:product AND action='unshipped_cancel'"
                    ),
                    {"product": product},
                ).one(),
                (1, 5),
            )
            self.assertEqual(
                connection.scalar(
                    text(
                        "SELECT COUNT(*) FROM report_refresh WHERE source_type='inventory_cancel' AND source_id=:id"
                    ),
                    {"id": posted["adjustment_id"]},
                ),
                1,
            )
            self.assertEqual(
                connection.scalar(
                    text(
                        "SELECT COUNT(*) FROM audit_log WHERE action='inventory.cancel.confirm' AND entity_id=:id"
                    ),
                    {"id": posted["adjustment_id"]},
                ),
                1,
            )

        late = self.receipt(
            product,
            "CANCEL-BACKDATED",
            1,
            2,
            "90",
            received_at="2026-01-09T09:00:00+08:00",
        )
        self.assertEqual(
            self.request("POST", RECEIPTS, late),
            (409, {"code": "fifo_cancel_source_requires_review"}),
        )
        self.balance(product, 2, 2)
        self.success(
            "POST",
            RECEIPTS,
            {
                **late,
                "batch_no": "CANCEL-LATER-RECEIPT",
                "received_at": "2026-03-03T09:00:00+08:00",
            },
        )
        self.assertEqual(self.success("POST", SYNC, order_body)["outcome"], "duplicate")
        self.balance(product, 4, 4)
        self.assertEqual(
            (self.profit_loss(store, "2026-01"), self.product_margin(store, "2026-01")),
            january,
        )
        comparison = self.success(
            "GET", f"/api/v1/reports/product-margin/statement?store_id={store}&month=2026-02"
        )
        [cancellation] = comparison["items"]
        self.assertEqual(
            [cancellation[key]["shipped"] for key in ("current", "previous", "year_to_date")],
            [-2, 3, 1],
        )
        self.assertEqual(
            cancellation["current"]["cost"],
            self.product_margin(store, "2026-02")["items"][0]["net_sales_cost_cny"],
        )
        future = self.success(
            "POST",
            SYNC,
            self.order(
                "CANCEL-MIXED",
                "CANCEL-FOLLOWUP",
                1,
                3,
                store_id=store,
                paid_at="2026-03-04T09:00:00+08:00",
            ),
        )
        self.assertEqual(
            [
                item["batch_no"]
                for item in self.costs(future)["components"][0]["allocations"]
            ],
            ["CANCEL-MIXED-1", "CANCEL-MIXED-2", "CANCEL-LATER-RECEIPT"],
        )
        self.assertEqual(Decimal(self.costs(future)["actual_cost"]), Decimal(190))
        self.balance(product, 1, 1)

    def test_unshipped_cancellation_part_of_unpriced_shortage(self) -> None:
        store = self.seed_cny_store("CANCEL-PENDING-STORE")
        product = self.seed_product("CANCEL-PENDING", stores=(store,))
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "CANCEL-PENDING",
                "CANCEL-PENDING-ORDER",
                1,
                5,
                store_id=store,
                paid_at="2026-04-03T09:00:00+08:00",
            ),
        )
        component = self.costs(order)["components"][0]
        operator = self.cancellation_client(store, costs=False)
        payload = {
            "order_id": order["order_id"],
            "component_id": component["component_id"],
            "quantity": 2,
            "warehouse_reference": "CANCEL-PENDING-WH",
            "not_shipped": True,
            "evidence": "本地验收，仍在待发状态",
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 5, 1, 3)
        ):
            preview = operator.post(CANCEL_PREVIEW, json=payload)
            self.assertEqual(preview.status_code, 200, preview.text)
            part = preview.json()["parts"][0]
            self.assertEqual(
                (
                    part["cost_state"],
                    part["quantity"],
                    part["reversed_cost"],
                    part["batch_id"],
                ),
                ("pending", 2, None, None),
            )
            posted = operator.post(
                CANCEL_CONFIRM,
                json={
                    **payload,
                    "preview_version": preview.json()["preview_version"],
                    "request_key": "cancel-request-pending",
                },
            )
            self.assertEqual(posted.status_code, 200, posted.text)
        self.balance(product, -3, 0, 3)
        may = self.profit_loss(store, "2026-05")
        self.assertEqual(may["cancel_pending_quantity"], 2)
        self.assertIn("cancel_cost_pending", may["issues"])
        self.assertIsNone(may["gross_profit_cny"])
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "CANCEL-PENDING-FILL",
                1,
                4,
                "30",
                received_at="2026-06-01T09:00:00+08:00",
            ),
        )
        self.balance(product, 1, 1)
        self.assertEqual(
            self.costs(order)["components"][0]["allocations"][0]["quantity"], 3
        )
        self.assertEqual(self.profit_loss(store, "2026-05"), may)
        later = {
            **payload,
            "warehouse_reference": "CANCEL-MATCHED-LATER",
            "quantity": 1,
        }
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 6, 2, 3)
        ):
            preview = operator.post(CANCEL_PREVIEW, json=later)
            self.assertEqual(preview.status_code, 200, preview.text)
            actual = operator.post(
                CANCEL_CONFIRM,
                json={
                    **later,
                    "preview_version": preview.json()["preview_version"],
                    "request_key": "cancel-request-matched-later",
                },
            )
            self.assertEqual(actual.status_code, 200, actual.text)
        self.balance(product, 2, 2)
        self.assertIsNone(actual.json()["impairment_catchup_cny"])
        tables = Tables(self.engine)
        movement = tables["provision_movement"]
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(movement.c.basis_date, movement.c.amount).where(
                    movement.c.product_id == product
                )
            ).all()
        self.assertEqual(
            [(row.basis_date.isoformat(), row.amount) for row in rows],
            [("2026-06-02", Decimal("0.30"))],
        )

    def test_unshipped_cancellations_share_the_same_safe_stock(self) -> None:
        store = self.seed_cny_store("CANCEL-SAFE-STORE")
        product = self.seed_product("CANCEL-SAFE", stores=(store,))
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "CANCEL-SAFE-BATCH",
                1,
                2,
                "100",
                received_at="2026-04-20T09:00:00+08:00",
            ),
        )
        order = self.success(
            "POST",
            SYNC,
            self.order(
                "CANCEL-SAFE",
                "CANCEL-SAFE-ORDER",
                1,
                2,
                store_id=store,
                paid_at="2026-04-29T09:00:00+08:00",
            ),
        )
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                tables["product_rule"]
                .insert()
                .values(
                    product_id=product,
                    effective_on="2026-04-20",
                    revision=1,
                    product_type="stable",
                    safe_qty=1,
                    operator_id=1,
                    reason="本地共享安全库存验收",
                    recorded_at=START,
                )
            )
        operator = self.cancellation_client(store)
        component = self.costs(order)["components"][0]["component_id"]
        with patch(
            "fifo_app.cancellations.utc_now", return_value=datetime(2026, 5, 2, 1)
        ):
            for index, catchup in ((1, Decimal(0)), (2, Decimal(3))):
                body = {
                    "order_id": order["order_id"],
                    "component_id": component,
                    "quantity": 1,
                    "warehouse_reference": f"CANCEL-SAFE-WH-{index}",
                    "not_shipped": True,
                    "evidence": "本地仓库核实",
                }
                preview = operator.post(CANCEL_PREVIEW, json=body)
                self.assertEqual(preview.status_code, 200, preview.text)
                response = operator.post(
                    CANCEL_CONFIRM,
                    json={
                        **body,
                        "request_key": f"cancel-safe-request-{index}",
                        "preview_version": preview.json()["preview_version"],
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(
                    Decimal(response.json()["impairment_catchup_cny"]), catchup
                )
        self.balance(product, 2, 2)

    def test_manual_return_books_stock_once_and_separates_unattributed_cost(
        self,
    ) -> None:
        store = self.seed_cny_store("manual-return-history")
        product = self.seed_product("MANUAL-HISTORY", stores=(store,))
        batch = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "MANUAL-HISTORY-ORIGINAL",
                1,
                8,
                "12.50",
                received_at="2026-01-08T09:00:00+08:00",
            ),
        )
        original_batch_id = int(batch["batch_id"])
        with self.engine.begin() as connection:
            allocation = connection.execute(
                text(
                    "INSERT INTO batch_allocation(batch_id,revision,mode,effective_on,recorded_at,operator_id,reason)"
                    " VALUES (:batch,1,'from_arrival','2026-01-08','2026-01-08',1,'manual return fixture')"
                ),
                {"batch": original_batch_id},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO batch_allocation_store(allocation_id,store_id) VALUES (:id,1),(:id,2)"
                ),
                {"id": allocation},
            )
        original = self.order(
            "MANUAL-HISTORY",
            "JZ-MANUAL-HISTORY",
            1,
            5,
            store_id=store,
            paid_at="2026-01-26T10:00:00+08:00",
            order_price="150",
        )
        sale = self.success("POST", SYNC, original)
        component_id = self.costs(sale)["components"][0]["component_id"]
        self.success("POST", SYNC, {**original, "refund_state": "refunded"})
        refund_path = f"/api/v1/sales-orders/{sale['order_id']}/refunds"
        context = self.success("GET", refund_path)
        self.success(
            "POST",
            refund_path,
            {
                "amount": "30",
                "refunded_on": "2026-02-16",
                "order_revision_no": context["order_revision_no"],
                "expected_refund_count": 0,
                "request_key": "manual-history-refund",
            },
        )
        return_month = "2026-05"
        for category, amount in (
            ("office_space", "0"),
            ("payroll", "0"),
            ("shared_admin", "3"),
        ):
            self.edit_expense(
                store,
                return_month,
                category,
                "override",
                f"manual-return-{category}",
                amount,
            )
        history_months = ("2026-01", "2026-02")
        earlier = [
            (self.product_margin(store, month), self.profit_loss(store, month))
            for month in history_months
        ]
        original_margin = self.product_margin(store, return_month)
        original_profit = self.profit_loss(store, return_month)
        old_order_cost = self.costs(sale)
        self.assertEqual(Decimal(original_profit["operating_profit_cny"]), Decimal(-3))
        self.assertEqual(original_margin["items"], [])

        self.balance(product, 3, 3)
        known = {
            "product_id": str(product),
            "quantity": 2,
            "received_at": "2026-05-01T00:30:00+08:00",
            "original_unit_cost": "12.50",
            "prior_stock_days": 18,
            "restored_provision": "2.41",
            "return_reference": "MANUAL-PROOF-01-L1",
            "evidence": "原销售出库单及历史准备记录",
            "request_key": "manual-history-known",
            "component_id": component_id,
            "origin_batch_id": str(original_batch_id),
        }
        self.assertEqual(
            self.request("POST", MANUAL_RETURN_CONFIRM, {**known, "evidence": " "})[0],
            422,
        )
        self.assertEqual(
            self.request(
                "POST", MANUAL_RETURN_CONFIRM, {**known, "restored_provision": "25.01"}
            ),
            (422, {"code": "return_provision_exceeds_cost"}),
        )
        at_once = Barrier(3)

        def confirm(_):
            at_once.wait(timeout=5)
            return self.success("POST", MANUAL_RETURN_CONFIRM, known)

        with ThreadPoolExecutor(max_workers=3) as pool:
            confirmations = list(pool.map(confirm, range(3)))
        self.assertEqual(sum(not row["duplicate"] for row in confirmations), 1)
        self.assertEqual(len({row["adjustment_id"] for row in confirmations}), 1)
        booked = next(row for row in confirmations if not row["duplicate"])
        self.assertEqual(
            (
                booked["attribution_state"],
                booked["return_month"],
                booked["prior_stock_days"],
            ),
            ("attributed", return_month, 18),
        )
        self.assertEqual(Decimal(booked["reversed_cost"]), Decimal(25))
        self.assertEqual(
            self.success(
                "POST",
                MANUAL_RETURN_CONFIRM,
                {**known, "request_key": "manual-known-voucher-retry"},
            ),
            {**booked, "duplicate": True},
        )
        self.assertEqual(
            self.request(
                "POST", MANUAL_RETURN_CONFIRM, {**known, "prior_stock_days": 19}
            ),
            (409, {"code": "return_request_conflict"}),
        )
        self.balance(product, 5, 5)
        self.assertEqual(
            self.request(
                "POST",
                RETURN_PREVIEW,
                {
                    "order_id": sale["order_id"],
                    "product_id": str(product),
                    "quantity": 4,
                    "received_at": known["received_at"],
                },
            ),
            (409, {"code": "return_quantity_exceeds_source"}),
        )
        matched = {
            "order_id": sale["order_id"],
            "product_id": str(product),
            "quantity": 1,
            "received_at": known["received_at"],
        }
        preview = self.success("POST", RETURN_PREVIEW, matched)
        self.assertEqual(
            self.request(
                "POST",
                RETURN_CONFIRM,
                {
                    **matched,
                    "preview_version": preview["preview_version"],
                    "request_key": "manual-history-via-match",
                    "return_reference": known["return_reference"],
                },
            ),
            (409, {"code": "return_request_conflict"}),
        )

        pending_input = {
            **known,
            "quantity": 1,
            "original_unit_cost": "9.75",
            "prior_stock_days": 12,
            "restored_provision": "0.80",
            "return_reference": "MANUAL-PROOF-02-L1",
            "evidence": "仓库退件凭证与历史成本记录，原销售待核",
            "request_key": "manual-history-pending",
            "component_id": None,
            "origin_batch_id": None,
        }
        pending = self.success("POST", MANUAL_RETURN_CONFIRM, pending_input)
        self.assertEqual(pending["attribution_state"], "unattributed")
        self.assertIsNone(pending["reversed_cost"])
        self.assertEqual(
            self.success("POST", MANUAL_RETURN_CONFIRM, pending_input),
            {**pending, "duplicate": True},
        )
        self.balance(product, 6, 6)
        report_path = f"{UNATTRIBUTED_RETURNS}?month={return_month}"
        unattributed = self.success("GET", report_path)
        self.assertEqual(
            (
                unattributed["pending_count"],
                unattributed["pending_quantity"],
                Decimal(unattributed["pending_cost_cny"]),
            ),
            (1, 1, Decimal("9.75")),
        )
        self.assertEqual(
            unattributed["items"][0]["return_reference"],
            pending_input["return_reference"],
        )
        self.assertEqual(
            self.success("GET", f"{UNATTRIBUTED_RETURNS}?month=2026-04")["items"], []
        )
        margin = self.product_margin(store, return_month)["items"][0]
        profit = self.profit_loss(store, return_month)
        self.assertEqual(Decimal(margin["gross_profit_cny"]), Decimal(25))
        self.assertEqual(Decimal(profit["return_cost_reversal_cny"]), Decimal(25))
        self.assertEqual(Decimal(profit["operating_profit_cny"]), Decimal(22))
        self.assertEqual(
            [
                (self.product_margin(store, month), self.profit_loss(store, month))
                for month in history_months
            ],
            earlier,
        )

        allocation_path = (
            f"/api/v1/inventory/returns/{pending['adjustment_id']}/attribution"
        )
        proof = {"component_id": component_id, "evidence": "复核运输凭证与原销售拆分行"}
        assigned = self.success("POST", allocation_path, proof)
        self.assertEqual(
            (
                assigned["attribution_state"],
                assigned["batch_id"],
                Decimal(assigned["reversed_cost"]),
            ),
            ("attributed", pending["batch_id"], Decimal("9.75")),
        )
        self.assertEqual(
            self.success("POST", allocation_path, proof),
            {**assigned, "duplicate": True},
        )
        self.assertEqual(
            self.success("POST", MANUAL_RETURN_CONFIRM, pending_input),
            {**assigned, "duplicate": True},
        )
        self.assertEqual(self.success("GET", report_path)["items"], [])
        self.balance(product, 6, 6)
        self.assertEqual(
            Decimal(
                self.product_margin(store, return_month)["items"][0]["gross_profit_cny"]
            ),
            Decimal("34.75"),
        )
        self.assertEqual(
            Decimal(self.profit_loss(store, return_month)["operating_profit_cny"]),
            Decimal("31.75"),
        )
        self.assertEqual(
            [
                (self.product_margin(store, month), self.profit_loss(store, month))
                for month in history_months
            ],
            earlier,
        )
        self.assertEqual(self.costs(sale), old_order_cost)
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT batch_id,amount,policy_revision,rule_revision FROM provision_movement"
                    " WHERE product_id=:product AND movement_type='return_restore' ORDER BY id"
                ),
                {"product": product},
            ).all()
            self.assertEqual(
                rows,
                [
                    (int(booked["batch_id"]), Decimal("2.41"), None, None),
                    (int(assigned["batch_id"]), Decimal("0.80"), None, None),
                ],
            )
            shares = connection.execute(
                text(
                    "SELECT store_id,amount FROM provision_share WHERE batch_id=:batch ORDER BY store_id"
                ),
                {"batch": int(booked["batch_id"])},
            ).all()
            self.assertEqual(shares, [(1, Decimal("1.21")), (2, Decimal("1.20"))])
            actual = connection.execute(
                text(
                    "SELECT COUNT(*),SUM(qty_delta) FROM stock_movement"
                    " WHERE product_id=:product AND action='return'"
                ),
                {"product": product},
            ).one()
            self.assertEqual(actual, (2, Decimal(3)))
        print(
            "\nMANUAL RETURN 2026-05 known=25.00 pending=9.75 attributed_total=34.75 stock=3->6 once",
            flush=True,
        )

    def test_manual_return_rejects_a_component_from_another_order(self) -> None:
        shops = tuple(
            self.seed_cny_store(f"return-order-review-{side}") for side in ("a", "b")
        )
        sku = "MANUAL-RETURN-ORDER-CHECK"
        product = self.seed_product(sku, stores=shops)
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RETURN-ORDER-ORIGINAL",
                1,
                8,
                "10",
                received_at="2026-08-01T09:00:00+08:00",
            ),
        )
        sales = [
            self.success(
                "POST",
                SYNC,
                self.order(
                    sku,
                    f"RETURN-ORDER-{index}",
                    1,
                    2,
                    store_id=shop,
                    paid_at=f"2026-08-{index:02}T10:00:00+08:00",
                ),
            )
            for index, shop in enumerate(shops, 2)
        ]
        components = [
            self.costs(sale)["components"][0]["component_id"] for sale in sales
        ]
        path = "/api/v1/inventory/returns/manual/confirm"
        body = {
            "product_id": str(product),
            "quantity": 1,
            "received_at": "2026-09-02T09:30:00+08:00",
            "original_unit_cost": "10",
            "prior_stock_days": 2,
            "restored_provision": "0",
            "return_reference": "RETURN-ORDER-CHECK",
            "evidence": "仓库回库凭证",
            "request_key": "manual-return-order-check",
            "component_id": components[0],
        }
        order_id = sales[1]["order_id"]
        before = [self.profit_loss(shop, "2026-09") for shop in shops]
        self.assertEqual(
            self.request("POST", path, {**body, "order_id": order_id}),
            (409, {"code": "manual_return_order_mismatch"}),
        )
        self.balance(product, 4, 4)
        self.assertEqual([self.profit_loss(shop, "2026-09") for shop in shops], before)

        body["component_id"] = components[1]
        saved = self.success("POST", path, {**body, "order_id": order_id})
        self.assertEqual(saved["component_id"], components[1])
        self.assertEqual(self.success("POST", path, body), {**saved, "duplicate": True})
        self.balance(product, 5, 5)
        self.assertEqual(self.profit_loss(shops[0], "2026-09"), before[0])
        self.assertEqual(
            Decimal(self.profit_loss(shops[1], "2026-09")["return_cost_reversal_cny"]),
            Decimal(10),
        )

    def test_manual_return_uses_evidence_when_fifo_cost_is_missing(self) -> None:
        store = self.seed_cny_store("manual-return-missing-cost")
        product = self.seed_product("MANUAL-MISSING-FIFO", stores=(store,))
        sale = self.success(
            "POST",
            SYNC,
            self.order(
                "MANUAL-MISSING-FIFO",
                "JZ-MANUAL-MISSING-FIFO",
                1,
                2,
                store_id=store,
                paid_at="2026-11-22T10:00:00+08:00",
            ),
        )
        original = self.costs(sale)
        self.assertEqual(original["cost_state"], "pending")
        self.assertEqual(original["components"][0]["allocations"], [])
        result = self.success(
            "POST",
            MANUAL_RETURN_CONFIRM,
            {
                "product_id": str(product),
                "component_id": original["components"][0]["component_id"],
                "quantity": 1,
                "received_at": "2026-12-01T09:00:00+08:00",
                "original_unit_cost": "7",
                "prior_stock_days": 8,
                "restored_provision": "1.20",
                "return_reference": "NO-FIFO-PROOF-01",
                "evidence": "实际退货验收及原销售成本凭证",
                "request_key": "manual-no-fifo",
            },
        )
        self.assertEqual(result["attribution_state"], "attributed")
        self.assertEqual(Decimal(result["reversed_cost"]), Decimal(7))
        self.assertEqual(self.costs(sale), original)
        self.balance(product, -1, 1, 2)
        self.success(
            "POST", RECEIPTS, self.receipt(product, "MANUAL-LATER-PURCHASE", 4, 2, "7")
        )
        self.balance(product, 1, 1)
        self.assertEqual(Decimal(self.costs(sale)["actual_cost"]), Decimal(14))

    def test_matched_return_posts_cost_in_third_month_and_replays_once(self) -> None:
        sku = "MATCHED-RETURN"
        product = self.seed_product(sku)
        with self.engine.begin() as connection:
            store = connection.execute(
                text(
                    "INSERT INTO store(entity_id,platform,external_store_id,name)"
                    " VALUES (1,'demo','matched-return-shop','回库验收店')"
                )
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO store_currency_revision(store_id,revision,currency,effective_from,"
                    " recorded_by,recorded_at,request_key)"
                    " VALUES (:store,1,'CNY','2026-01-01',1,:start,'matched-return-cny')"
                ),
                {"store": store, "start": START},
            )
            rule = connection.execute(
                text(
                    "INSERT INTO sku_rule(store_id,sales_sku,revision,effective_at,status)"
                    " VALUES (:store,:sku,1,:start,'active')"
                ),
                {"store": store, "sku": sku, "start": START},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO sku_component(rule_id,product_id,component_role,units_per_pack)"
                    " VALUES (:rule,:product,'sale',1)"
                ),
                {"rule": rule, "product": product},
            )
            no_warehouse_permission = connection.execute(
                text(
                    "INSERT INTO app_user(login_name,display_name,status,locale)"
                    " VALUES ('return-no-permission','未授权用户','active','zh-CN')"
                )
            ).lastrowid
        first_batch = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RETURN-ORIG-A",
                1,
                3,
                "12",
                shipping_cost="0.01",
                received_at="2026-07-10T09:00:00+08:00",
            ),
        )
        second_batch = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RETURN-ORIG-B",
                1,
                5,
                "20",
                received_at="2026-07-11T09:00:00+08:00",
            ),
        )
        with self.engine.begin() as connection:
            owner = connection.execute(
                text(
                    "INSERT INTO batch_allocation(batch_id,revision,mode,effective_on,recorded_at,operator_id,reason)"
                    " VALUES (:batch,1,'from_arrival','2026-07-10','2026-07-10',1,'return test')"
                ),
                {"batch": int(first_batch["batch_id"])},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO batch_allocation_store(allocation_id,store_id) VALUES (:owner,:store)"
                ),
                {"owner": owner, "store": store},
            )
        order = self.order(
            sku,
            "JZ-MATCHED-RETURN",
            1,
            5,
            store_id=store,
            paid_at="2026-07-12T10:00:00+08:00",
            order_price="200",
        )
        posted = self.success("POST", SYNC, order)
        self.assertEqual(Decimal(self.costs(posted)["actual_cost"]), Decimal("76.01"))
        self.balance(product, 3, 3)
        self.success("POST", SYNC, {**order, "refund_state": "refunded"})
        refund_path = f"/api/v1/sales-orders/{posted['order_id']}/refunds"
        refund_context = self.success("GET", refund_path)
        self.success(
            "POST",
            refund_path,
            {
                "amount": "80",
                "refunded_on": "2026-08-16",
                "order_revision_no": refund_context["order_revision_no"],
                "expected_refund_count": 0,
                "request_key": "matched-return-refund",
            },
        )
        months = ("2026-07", "2026-08", "2026-09")
        for category, amount in (
            ("office_space", "0"),
            ("payroll", "0"),
            ("shared_admin", "5"),
        ):
            self.edit_expense(
                store,
                months[2],
                category,
                "override",
                f"matched-return-{category}",
                amount,
            )
        before = [
            (self.product_margin(store, month), self.profit_loss(store, month))
            for month in months
        ]
        original_costs = self.costs(posted)
        self.assertEqual(
            Decimal(before[0][0]["items"][0]["gross_profit_cny"]), Decimal("123.99")
        )
        self.assertEqual(Decimal(before[1][1]["refunds_cny"]), Decimal(80))
        self.assertEqual(before[2][0]["items"], [])

        requested = {
            "order_id": posted["order_id"],
            "product_id": str(product),
            "quantity": 4,
            "received_at": "2026-09-01T00:30:00+08:00",
        }
        with (
            self.engine.connect() as connection,
            self.assertRaisesRegex(BusinessError, "return_permission_denied"),
        ):
            preview_return(
                connection,
                Tables(self.engine),
                ReturnInput.model_validate(requested),
                no_warehouse_permission,
            )
        with self.engine.begin() as connection:
            role = connection.execute(
                text(
                    "INSERT INTO role(code,name,status) VALUES ('return-operator','仓库回库','active')"
                )
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) VALUES (:role,8)"
                ),
                {"role": role},
            )
            grant = connection.execute(
                text(
                    "INSERT INTO user_role(user_id,role_id,store_scope) VALUES (:actor,:role,'selected')"
                ),
                {"actor": no_warehouse_permission, "role": role},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO user_role_store(user_role_id,store_id) VALUES (:grant,:store)"
                ),
                {"grant": grant, "store": store},
            )
            restricted_preview = preview_return(
                connection,
                Tables(self.engine),
                ReturnInput.model_validate(requested),
                no_warehouse_permission,
            )
            self.assertIsNone(restricted_preview.reversed_cost)
            self.assertEqual(
                [part.original_unit_cost for part in restricted_preview.parts],
                [None, None],
            )
        proposed = self.success("POST", RETURN_PREVIEW, requested)
        self.assertEqual(
            proposed["preview_version"], restricted_preview.preview_version
        )
        self.assertEqual(
            [(part["origin_batch_id"], part["quantity"]) for part in proposed["parts"]],
            [(first_batch["batch_id"], 3), (second_batch["batch_id"], 1)],
        )
        self.assertEqual(Decimal(proposed["reversed_cost"]), Decimal("56.01"))
        self.balance(product, 3, 3)
        payload = {
            **requested,
            "preview_version": proposed["preview_version"],
            "request_key": "matched-return-confirmation",
            "return_reference": "WAREHOUSE-RETURN-01",
        }
        self.assertEqual(
            self.request(
                "POST",
                RETURN_CONFIRM,
                {**payload, "received_at": "2026-09-01T00:31:00+08:00"},
            ),
            (409, {"code": "return_preview_stale"}),
        )
        start = Barrier(3)

        def confirm(_):
            start.wait(timeout=5)
            return self.success("POST", RETURN_CONFIRM, payload)

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(confirm, range(3)))
        self.assertEqual(sum(not item["duplicate"] for item in results), 1)
        self.assertEqual(len({item["adjustment_id"] for item in results}), 1)
        saved = next(item for item in results if not item["duplicate"])
        with self.engine.begin() as connection:
            restricted_result = confirm_return(
                connection,
                Tables(self.engine),
                ReturnConfirmation.model_validate(payload),
                no_warehouse_permission,
                "return-no-cost-replay",
            )
            self.assertTrue(restricted_result.duplicate)
            self.assertIsNone(restricted_result.reversed_cost)
            self.assertEqual(
                [part.reversed_cost for part in restricted_result.parts], [None, None]
            )
        self.assertEqual(
            (saved["return_month"], saved["quantity"], Decimal(saved["reversed_cost"])),
            ("2026-09", 4, Decimal("56.01")),
        )
        self.assertEqual([part["prior_stock_days"] for part in saved["parts"]], [2, 1])
        self.assertEqual(
            self.success(
                "POST",
                RETURN_CONFIRM,
                {**payload, "request_key": "same-warehouse-document"},
            ),
            {**saved, "duplicate": True},
        )
        self.assertEqual(
            self.request("POST", RETURN_CONFIRM, {**payload, "quantity": 3}),
            (409, {"code": "return_request_conflict"}),
        )
        self.assertEqual(
            self.request(
                "POST",
                RETURN_PREVIEW,
                {
                    **requested,
                    "quantity": 2,
                    "origin_batch_id": second_batch["batch_id"],
                },
            ),
            (409, {"code": "return_quantity_exceeds_source"}),
        )
        self.balance(product, 7, 7)
        after = [
            (self.product_margin(store, month), self.profit_loss(store, month))
            for month in months
        ]
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(self.costs(posted), original_costs)
        returned_margin = after[2][0]["items"][0]
        for report in (returned_margin, after[2][1]):
            self.assertEqual(
                [
                    Decimal(report[key])
                    for key in (
                        "revenue_cny",
                        "refunds_cny",
                        "fifo_sales_cost_cny",
                        "return_cost_reversal_cny",
                        "net_sales_cost_cny",
                        "gross_profit_cny",
                    )
                ],
                [
                    Decimal(0),
                    Decimal(0),
                    Decimal(0),
                    Decimal("56.01"),
                    Decimal("-56.01"),
                    Decimal("56.01"),
                ],
            )
        self.assertEqual(Decimal(before[2][1]["operating_profit_cny"]), Decimal(-5))
        self.assertEqual(Decimal(after[2][1]["operating_profit_cny"]), Decimal("51.01"))
        with self.engine.connect() as connection:
            facts = connection.execute(
                text(
                    "SELECT COUNT(*),SUM(m.qty_delta) FROM stock_movement m "
                    "WHERE m.product_id=:product AND m.action='return'"
                ),
                {"product": product},
            ).one()
            self.assertEqual(facts, (2, Decimal(4)))
            refresh = connection.execute(
                text(
                    "SELECT p.report_month FROM report_refresh r JOIN report_period p ON p.id=r.period_id"
                    " WHERE r.source_type='inventory_return' AND r.source_id=:source"
                ),
                {"source": saved["adjustment_id"]},
            ).scalar_one()
            self.assertEqual(refresh.isoformat(), "2026-09-01")
            inherited = connection.execute(
                text(
                    "SELECT s.store_id FROM batch_allocation a JOIN batch_allocation_store s ON s.allocation_id=a.id"
                    " WHERE a.batch_id=:batch"
                ),
                {"batch": int(saved["parts"][0]["batch_id"])},
            ).scalar_one()
            self.assertEqual(inherited, store)
        newer_order = self.order(
            sku,
            "JZ-RESALE-RETURN",
            1,
            4,
            store_id=store,
            paid_at="2026-10-05T10:00:00+08:00",
            order_price="180",
        )
        newer = self.success("POST", SYNC, newer_order)
        allocations = self.costs(newer)["components"][0]["allocations"]
        self.assertEqual(
            [
                (row["batch_id"], row["quantity"], Decimal(row["cost_amount"]))
                for row in allocations
            ],
            [
                (second_batch["batch_id"], 3, Decimal(60)),
                (saved["parts"][0]["batch_id"], 1, Decimal("12.003333")),
            ],
        )
        print(
            "\nMATCHED RETURN sale=2026-07 refund=2026-08 receipt=2026-09 net_cost=-56.01 margin=56.01 stock=3->7 once",
            flush=True,
        )

    def test_matched_return_preserves_open_shortage_and_exact_cost(self) -> None:
        product = self.seed_product("RETURN-WITH-SHORTAGE")
        original = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RETURN-GAP-ORIGIN",
                1,
                3,
                "1",
                shipping_cost="0.000001",
                received_at="2026-01-07T10:00:00+08:00",
            ),
        )
        posted = self.success(
            "POST",
            SYNC,
            self.order(
                "RETURN-WITH-SHORTAGE",
                "JZ-RETURN-GAP",
                1,
                6,
                paid_at="2026-01-08T10:00:00+08:00",
            ),
        )
        self.balance(product, -3, 0, 3)
        request = {
            "order_id": posted["order_id"],
            "product_id": str(product),
            "origin_batch_id": original["batch_id"],
            "quantity": 1,
            "received_at": "2026-02-02T10:00:00+08:00",
        }
        preview = self.success("POST", RETURN_PREVIEW, request)
        first = self.success(
            "POST",
            RETURN_CONFIRM,
            {
                **request,
                "preview_version": preview["preview_version"],
                "request_key": "return-gap-first",
                "return_reference": "return-gap-first",
            },
        )
        self.assertEqual(Decimal(first["reversed_cost"]), Decimal(1))
        self.balance(product, -2, 1, 3)
        self.assertEqual(
            Decimal(self.costs(posted)["actual_cost"]), Decimal("3.000001")
        )
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "RETURN-GAP-FILL",
                1,
                3,
                "2",
                received_at="2026-02-03T10:00:00+08:00",
            ),
        )
        self.balance(product, 1, 1)
        self.assertEqual(
            Decimal(self.costs(posted)["actual_cost"]), Decimal("9.000001")
        )
        second_request = {
            **request,
            "quantity": 2,
            "received_at": "2026-02-04T10:00:00+08:00",
        }
        second_preview = self.success("POST", RETURN_PREVIEW, second_request)
        second = self.success(
            "POST",
            RETURN_CONFIRM,
            {
                **second_request,
                "preview_version": second_preview["preview_version"],
                "request_key": "return-gap-last",
                "return_reference": "return-gap-last",
            },
        )
        self.assertEqual(
            second["parts"][0]["issue_part_id"], first["parts"][0]["issue_part_id"]
        )
        self.assertEqual(
            Decimal(first["reversed_cost"]) + Decimal(second["reversed_cost"]),
            Decimal("3.000001"),
        )
        self.balance(product, 3, 3)
        # A late receipt would replace the batch already confirmed by the warehouse.
        blocked = self.receipt(
            product,
            "RETURN-CONFLICTING-BATCH",
            1,
            3,
            "0.5",
            received_at="2026-01-05T10:00:00+08:00",
        )
        self.assertEqual(
            self.request("POST", RECEIPTS, blocked),
            (409, {"code": "fifo_return_source_requires_review"}),
        )
        self.balance(product, 3, 3)

    def test_refund_product_margin_cross_month_combo_and_gifts(self) -> None:
        first, second, gift = (
            self.seed_product(f"MARGIN-{key}") for key in ("A", "B", "G")
        )
        with self.engine.begin() as connection:
            rule = connection.execute(
                text(
                    "INSERT INTO sku_rule(store_id,sales_sku,revision,effective_at,status)"
                    " VALUES (1,'MARGIN-COMBO',1,:start,'active')"
                ),
                {"start": START},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO sku_component(rule_id,product_id,component_role,units_per_pack)"
                    " VALUES (:rule,:product,:role,:units)"
                ),
                [
                    {"rule": rule, "product": product, "role": role, "units": units}
                    for product, role, units in (
                        (first, "sale", 2),
                        (second, "sale", 1),
                        (first, "gift", 1),
                        (gift, "gift", 1),
                    )
                ],
            )
        for product, name, price in (
            (first, "A", "10"),
            (second, "B", "20"),
            (gift, "G", "3"),
        ):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"MARGIN-BATCH-{name}",
                    1,
                    20,
                    price,
                    received_at="2026-09-26T09:00:00+08:00",
                ),
            )
        original = self.order(
            "MARGIN-COMBO",
            "JZ-REFUND-MARGIN",
            1,
            2,
            paid_at="2026-09-28T10:00:00+08:00",
            order_price="210.00",
            lines=[
                {"source_line_key": "combo", "sales_sku": "MARGIN-COMBO", "packs": 2},
                {"source_line_key": "one", "sales_sku": "MARGIN-A", "packs": 1},
            ],
        )
        sale = self.success("POST", SYNC, original)
        self.assertEqual(sale["stock_state"], "posted")
        sale_month = self.product_margin(1, "2026-09")
        margin = {row["product_id"]: row for row in sale_month["items"]}
        self.assertEqual(
            [
                (
                    row["sale_units"],
                    row["gift_units"],
                    Decimal(row["revenue_cny"]),
                    Decimal(row["gross_profit_cny"]),
                )
                for row in (margin[str(key)] for key in (first, second, gift))
            ],
            [
                (5, 2, Decimal(150), Decimal(80)),
                (2, 0, Decimal(60), Decimal(20)),
                (0, 2, Decimal(0), Decimal(-6)),
            ],
        )
        self.assertEqual(Decimal(margin[str(gift)]["gift_cost_cny"]), Decimal(6))
        store_sale_month = self.profit_loss(1, "2026-09")
        refund_month = self.product_margin(1, "2026-10")
        stock_path = "/api/v1/inventory/products/{}/balance"
        balances = [
            self.success("GET", stock_path.format(product))
            for product in (first, second, gift)
        ]
        self.assertEqual([balance["book_qty"] for balance in balances], [13, 18, 18])
        costs = self.costs(sale)

        def stock_movements():
            with self.engine.connect() as connection:
                return connection.execute(
                    text(
                        "SELECT * FROM stock_movement WHERE product_id IN (:first,:second,:gift) ORDER BY id"
                    ),
                    {"first": first, "second": second, "gift": gift},
                ).all()

        stock = stock_movements()
        with self.engine.begin() as connection:
            new_rule = connection.execute(
                text(
                    "INSERT INTO sku_rule(store_id,sales_sku,revision,effective_at,status)"
                    " VALUES (1,'MARGIN-COMBO',2,'2026-09-27','active')"
                )
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO sku_component(rule_id,product_id,component_role,units_per_pack)"
                    " VALUES (:rule,:product,'sale',1)"
                ),
                {"rule": new_rule, "product": second},
            )
        self.success("POST", SYNC, {**original, "refund_state": "refunded"})
        self.assertEqual(self.product_margin(1, "2026-10"), refund_month)

        refund_path = f"/api/v1/sales-orders/{sale['order_id']}/refunds"
        context = self.success("GET", refund_path)
        payload = {
            "amount": "40.01",
            "refunded_on": "2026-10-02",
            "order_revision_no": context["order_revision_no"],
            "expected_refund_count": 0,
            "request_key": "refund-combo-confirm-once",
        }
        saved = self.success("POST", refund_path, payload)
        self.assertEqual(
            (saved["total_units"], saved["allocation_basis"]), (7, "actual_units")
        )
        self.assertEqual(Decimal(saved["allocated_amount"]), Decimal("40.01"))
        self.assertEqual(Decimal(saved["unallocated_amount"]), Decimal(0))
        replay = self.success("POST", refund_path, payload)
        self.assertEqual(
            (replay["refund_id"], replay["revision"], replay["duplicate"]),
            (saved["refund_id"], saved["revision"], True),
        )
        self.assertEqual(Decimal(replay["allocated_amount"]), Decimal("40.01"))
        with self.engine.connect() as connection:
            allocations = connection.execute(
                text(
                    "SELECT c.product_id,c.component_role,a.basis_units,a.amount FROM refund_allocation a"
                    " JOIN sales_component c ON c.id=a.component_id WHERE a.refund_id=:refund"
                    " ORDER BY c.product_id,a.basis_units DESC"
                ),
                {"refund": int(saved["refund_id"])},
            ).all()
        self.assertEqual(
            allocations,
            [
                (first, "sale", 4, Decimal("22.86")),
                (first, "sale", 1, Decimal("5.72")),
                (second, "sale", 2, Decimal("11.43")),
            ],
        )
        self.assertEqual(sum(row.amount for row in allocations), Decimal("40.01"))
        october = self.product_margin(1, "2026-10")
        self.assertEqual(len(october["items"]), 2)
        self.assertEqual(october["status"], "calculated")
        self.assertEqual(Decimal(october["unallocated_refunds_cny"]), Decimal(0))
        for row, product, refund in zip(
            october["items"],
            (first, second),
            (Decimal("28.58"), Decimal("11.43")),
            strict=True,
        ):
            self.assertEqual(row["product_id"], str(product))
            self.assertEqual(
                [
                    Decimal(row[key])
                    for key in (
                        "revenue_cny",
                        "refunds_cny",
                        "fifo_sales_cost_cny",
                        "gross_profit_cny",
                    )
                ],
                [Decimal(0), refund, Decimal(0), -refund],
            )
        self.assertEqual(
            Decimal(self.profit_loss(1, "2026-10")["refunds_cny"]), Decimal("40.01")
        )
        comparison = self.success(
            "GET", "/api/v1/reports/product-margin/statement?store_id=1&month=2026-10"
        )
        self.assertIsNone(comparison["unallocated_refunds"])
        by_product = {item["product_id"]: item for item in comparison["items"]}
        for row in october["items"]:
            current = by_product[row["product_id"]]["current"]
            self.assertEqual(Decimal(current["revenue"]), Decimal(row["net_revenue_cny"]))
            self.assertEqual(Decimal(current["profit"]), Decimal(row["gross_profit_cny"]))
        self.assertEqual(self.product_margin(1, "2026-09"), sale_month)
        self.assertEqual(self.profit_loss(1, "2026-09"), store_sale_month)
        self.assertEqual(
            self.costs(sale), {**costs, "refund_review_state": "confirmed"}
        )
        self.assertEqual(
            [
                self.success("GET", stock_path.format(product))
                for product in (first, second, gift)
            ],
            balances,
        )
        self.assertEqual(stock_movements(), stock)
        print(
            "\nPRODUCT MARGIN REFUND 2026-10 A=28.58 B=11.43 gifts=0 total=40.01 prior_month_and_stock_unchanged",
            flush=True,
        )

    def test_confirmed_refund_correction_moves_two_months_without_touching_the_sale(
        self,
    ):
        tables = Tables(self.engine)
        shop = self.seed_cny_store("REFUND-CORRECTION-SHOP")
        other = self.seed_cny_store("REFUND-CORRECTION-OTHER")
        sale_month, old_month, new_month = months = ("2026-09", "2026-10", "2026-11")
        sku_a, sku_b, sku_gift, combo = (
            "RF-CORRECT-A",
            "RF-CORRECT-B",
            "RF-CORRECT-GIFT",
            "RF-CORRECT-COMBO",
        )
        product_a, product_b, gift = products = tuple(
            self.seed_product(sku, stores=(shop,)) for sku in (sku_a, sku_b, sku_gift)
        )
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            rule = connection.execute(
                tables["sku_rule"]
                .insert()
                .values(
                    store_id=shop,
                    sales_sku=combo,
                    revision=1,
                    effective_at=START,
                    status="active",
                )
            ).inserted_primary_key[0]
            connection.execute(
                tables["sku_component"].insert(),
                [
                    {
                        "rule_id": rule,
                        "product_id": product,
                        "component_role": role,
                        "units_per_pack": units,
                    }
                    for product, role, units in (
                        (product_a, "sale", 2),
                        (product_b, "sale", 1),
                        (product_a, "gift", 1),
                        (gift, "gift", 1),
                    )
                ],
            )
            connection.execute(
                tables["store_currency_revision"].insert(),
                [
                    {
                        "store_id": shop,
                        "revision": revision,
                        "currency": currency,
                        "effective_from": day,
                        "recorded_by": 1,
                        "recorded_at": START,
                        "request_key": f"rf-correct-currency-{currency}",
                    }
                    for revision, currency, day in (
                        (2, "MXN", date(2026, 9, 1)),
                        (3, "USD", date(2026, 11, 1)),
                    )
                ],
            )
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                "sales.orders.read",
                "sales.refund.confirm",
                "reports.profit_loss.read",
                "reports.profit_loss.confirm",
                "reports.product_margin.read",
                "expenses.payroll",
                FX_MANAGE,
            ),
        )
        outside = self.cancellation_client(
            other, costs=False, extra_permissions=("sales.refund.confirm",)
        )

        def checked(method, path, body=None, **params):
            response = finance.request(method, path, params=params, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        for month, rate in zip(months, ("0.35", "0.40", "0.50"), strict=True):
            self.zero_expenses(shop, month)
            checked(
                "PUT",
                f"/api/v1/stores/{shop}/report-rates/{month}/MXN",
                {
                    "mode": "manual",
                    "manual_rate": rate,
                    "expected_revision": 0,
                    "request_key": f"rf-correct-rate-{month}",
                    "note": "本地更正验收汇率",
                },
            )
        for product, price in zip(products, ("10", "20", "3"), strict=True):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"RF-CORRECT-LOT-{product}",
                    1,
                    20,
                    price,
                    received_at="2026-09-29T09:00:00+08:00",
                ),
            )
        snapshot = self.order(
            combo,
            "RF-CORRECTION-ORDER",
            30,
            2,
            store_id=shop,
            paid_at="2026-09-30T10:00:00+08:00",
            order_price="210",
            lines=[
                {"source_line_key": "combo", "sales_sku": combo, "packs": 2},
                {"source_line_key": "one", "sales_sku": sku_a, "packs": 1},
            ],
        )
        sale = self.success("POST", SYNC, snapshot)
        self.success("POST", SYNC, {**snapshot, "refund_state": "refunded"})
        order_path = f"/api/v1/sales-orders/{sale['order_id']}/refunds"
        basis = checked("GET", order_path)
        original = checked(
            "POST",
            order_path,
            {
                "amount": "42",
                "refunded_on": "2026-10-07",
                "order_revision_no": basis["order_revision_no"],
                "expected_refund_count": 0,
                "request_key": "rf-correct-original",
            },
        )
        self.assertEqual((original["currency"], original["total_units"]), ("MXN", 7))
        path = f"{order_path}/{original['refund_id']}"
        versions_path = f"{path}/versions"
        history_before = checked("GET", versions_path)["items"][0]
        self.assertIsNone(history_before["correction_reason"])
        report_path = "/api/v1/reports/store-profit-loss"

        def report(month, suffix=""):
            return checked("GET", report_path + suffix, month=month, store_id=shop)

        def finance_amounts(report):
            return tuple(
                Decimal(report[key])
                for key in (
                    "revenue_cny",
                    "refunds_cny",
                    "net_sales_cost_cny",
                    "operating_profit_cny",
                )
            )

        def refund_margin(month):
            return {
                row["product_id"]: (
                    Decimal(row["refunds_cny"]),
                    Decimal(row["gross_profit_cny"]),
                )
                for row in self.product_margin(shop, month)["items"]
            }

        frozen = {}
        for month in months:
            preview = report(month, "/confirmation")
            frozen[month] = checked(
                "POST",
                report_path + "/confirmation",
                {
                    "request_key": f"rf-correct-month-{month}",
                    "preview_version": preview["preview_version"],
                },
                month=month,
                store_id=shop,
            )
        self.assertEqual(
            finance_amounts(frozen[sale_month]["report"]),
            (Decimal("73.50"), 0, 116, Decimal("-42.50")),
        )
        self.assertEqual(
            finance_amounts(frozen[old_month]["report"]),
            (0, Decimal("16.80"), 0, Decimal("-16.80")),
        )
        self.assertEqual(finance_amounts(frozen[new_month]["report"]), (0, 0, 0, 0))
        self.assertEqual(
            refund_margin(old_month),
            {
                str(product_a): (Decimal(12), Decimal(-12)),
                str(product_b): (Decimal("4.80"), Decimal("-4.80")),
            },
        )
        sale_margin = self.product_margin(shop, sale_month)
        costs = self.costs(sale)

        def ledger():
            with self.engine.connect() as connection:
                return [
                    connection.execute(
                        select(table)
                        .where(table.c.product_id.in_(products))
                        .order_by(*table.primary_key)
                    ).all()
                    for table in (
                        tables[name]
                        for name in (
                            "stock_movement",
                            "inventory_batch",
                            "fifo_revision",
                            "sale_cost_detail",
                        )
                    )
                ]

        stock = ledger()
        edit = {
            "amount": "196",
            "refunded_on": "2026-11-11",
            "expected_revision": 1,
            "request_key": "rf-correct-edit",
            "reason": "核实退款回单后更正金额及实际退款日",
        }
        self.assertEqual(outside.get(versions_path).status_code, 403)
        denied = outside.put(path, json=edit)
        self.assertEqual(
            (denied.status_code, denied.json()),
            (403, {"code": "refund_permission_denied"}),
        )
        over = finance.put(path, json={**edit, "amount": "210.01"})
        self.assertEqual(
            (over.status_code, over.json()),
            (409, {"code": "refund_amount_requires_review"}),
        )
        bad_day = finance.put(path, json={**edit, "refunded_on": "2026-09-27"})
        self.assertEqual(
            (bad_day.status_code, bad_day.json()),
            (422, {"code": "refund_date_invalid"}),
        )
        unchanged = finance.put(
            path, json={**edit, "amount": "42", "refunded_on": "2026-10-07"}
        )
        self.assertEqual(
            (unchanged.status_code, unchanged.json()),
            (422, {"code": "refund_correction_no_change"}),
        )

        corrected = checked("PUT", path, edit)
        self.assertEqual(
            (
                corrected["refund_no"],
                corrected["revision"],
                corrected["currency"],
                corrected["refund_month"],
                Decimal(corrected["allocated_amount"]),
            ),
            (original["refund_no"], 2, "MXN", new_month, Decimal(196)),
        )
        self.assertEqual(corrected["order_revision_no"], original["order_revision_no"])
        self.assertEqual(corrected["received_at"], original["received_at"])
        history = checked("GET", versions_path, limit=1)
        self.assertEqual(history["current"], corrected)
        self.assertEqual(
            (history["items"][0]["state"], history["items"][0]["correction_reason"]),
            ("confirmed", edit["reason"]),
        )
        self.assertEqual(
            checked(
                "GET", versions_path, before_revision=history["next_before_revision"]
            )["items"],
            [{**history_before, "state": "superseded"}],
        )
        context = checked("GET", order_path)
        self.assertEqual(
            (context["expected_refund_count"], Decimal(context["confirmed_amount"])),
            (1, 196),
        )
        self.assertEqual(finance_amounts(report(old_month)), (0, 0, 0, 0))
        self.assertEqual(finance_amounts(report(new_month)), (0, 98, 0, -98))
        self.assertEqual(refund_margin(old_month), {})
        self.assertEqual(
            refund_margin(new_month),
            {str(product_a): (70, -70), str(product_b): (28, -28)},
        )
        self.assertEqual(report(sale_month), frozen[sale_month]["report"])
        self.assertEqual(self.product_margin(shop, sale_month), sale_margin)
        self.assertEqual(self.costs(sale), costs)
        self.assertEqual(ledger(), stock)

        monthly_versions = {
            month: report(month, "/versions")["items"] for month in months
        }
        self.assertEqual([len(monthly_versions[month]) for month in months], [1, 2, 2])
        for month in months:
            first = frozen[month]
            self.assertEqual(monthly_versions[month][-1], first["version"])
            self.assertEqual(
                report(month, f"/versions/{first['version']['revision_id']}")["report"],
                first["report"],
            )
        self.assertEqual(
            [
                monthly_versions[month][0]["reason_code"]
                for month in (old_month, new_month)
            ],
            ["refund_correction", "refund_correction"],
        )

        self.assertEqual(checked("PUT", path, edit), {**corrected, "duplicate": True})
        different = finance.put(path, json={**edit, "reason": "另一份依据"})
        self.assertEqual(
            (different.status_code, different.json()),
            (409, {"code": "refund_request_conflict"}),
        )
        stale = finance.put(
            path, json={**edit, "amount": "180", "request_key": "rf-correct-stale"}
        )
        self.assertEqual(
            (stale.status_code, stale.json()),
            (409, {"code": "refund_revision_conflict"}),
        )
        crossed = finance.post(
            order_path,
            json={
                "amount": edit["amount"],
                "refunded_on": edit["refunded_on"],
                "order_revision_no": basis["order_revision_no"],
                "expected_refund_count": 1,
                "request_key": edit["request_key"],
            },
        )
        self.assertEqual(
            (crossed.status_code, crossed.json()),
            (409, {"code": "refund_request_conflict"}),
        )
        self.assertEqual(
            {month: report(month, "/versions")["items"] for month in months},
            monthly_versions,
        )
        self.assertEqual(ledger(), stock)
        with self.engine.connect() as connection:
            alloc, part = tables["refund_allocation"], tables["sales_component"]
            saved_allocations = connection.execute(
                select(alloc.c.revision_no, part.c.product_id, func.sum(alloc.c.amount))
                .join(part, part.c.id == alloc.c.component_id)
                .where(alloc.c.refund_id == int(original["refund_id"]))
                .group_by(alloc.c.revision_no, part.c.product_id)
                .order_by(alloc.c.revision_no, part.c.product_id)
            ).all()
            self.assertEqual(
                saved_allocations,
                [
                    (1, product_a, Decimal(30)),
                    (1, product_b, Decimal(12)),
                    (2, product_a, Decimal(140)),
                    (2, product_b, Decimal(56)),
                ],
            )
            log = tables["audit_log"]
            actions = connection.execute(
                select(log.c.before_values, log.c.after_values).where(
                    log.c.action == "sales.refund.correct",
                    log.c.entity_id == original["refund_id"],
                )
            ).all()
            self.assertEqual(len(actions), 1)
            self.assertEqual(
                actions[0].before_values["refunded_on"], original["refunded_on"]
            )
            self.assertEqual(
                actions[0].after_values["refunded_on"], edit["refunded_on"]
            )
        print(
            "REFUND CORRECTION Oct 42 MXN (16.80 CNY) -> Nov 196 MXN (98 CNY); "
            "product gross -70/-28 in Nov; sale and stock unchanged; versions 1/2/2"
        )

    def test_jingzhi_refund_flag_withdrawal_reviews_once_before_changing_reports(self):
        tables = Tables(self.engine)
        shop_key = "REFUND-FLAG-SHOP"
        shop = self.seed_cny_store(shop_key)
        outside = self.seed_cny_store("REFUND-FLAG-OUTSIDE")
        sale_month, refund_month = "2026-09", "2026-10"
        sku_a, sku_b = "FLAG-REVIEW-A", "FLAG-REVIEW-B"
        products = tuple(
            self.seed_product(sku, stores=(shop,)) for sku in (sku_a, sku_b)
        )
        for product, cost in zip(products, ("10", "20"), strict=True):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"FLAG-REVIEW-LOT-{product}",
                    29,
                    20,
                    cost,
                    received_at="2026-09-29T09:00:00+08:00",
                ),
            )
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                "sales.orders.read",
                "sales.refund.confirm",
                "reports.product_margin.read",
                "reports.profit_loss.read",
                "reports.profit_loss.confirm",
                "expenses.payroll",
            ),
        )
        outside_finance = self.cancellation_client(
            outside, costs=False, extra_permissions=("sales.refund.confirm",)
        )

        def call(method, path, body=None, **params):
            response = finance.request(method, path, json=body, params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        number = "JZ-REFUND-FLAG-REVIEW"
        header_flag, item_flag, minute = "0", "0", 0

        def respond(request):
            identifiers = {
                "orderNo": number,
                "shopOrderNo": f"PL-{number}",
                "shopSource": "demo",
            }
            if request.url.path.endswith("/order/page"):
                data = {
                    "total": 1,
                    "records": [
                        {
                            **identifiers,
                            "payTime": "2026-09-30 10:00:00",
                            "modifyTime": f"2026-12-02 11:{minute:02d}:00",
                            "goodsNumber": 6,
                            "orderPrice": "150",
                            "labelRefund": header_flag,
                        }
                    ],
                }
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                data = [
                    {
                        **identifiers,
                        "shopUid": shop_key,
                        "goodsNo": sku,
                        "skuCode": sku,
                        "goodsCount": units,
                        "labelRefund": item_flag,
                    }
                    for sku, units in ((sku_a, 4), (sku_b, 2))
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        settings = JingzhiSettings(
            "offline-token", account="refund-flag-review-worker", history_days=0
        )
        with JingzhiClient(settings, transport=httpx.MockTransport(respond)) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))

            def sync(header, detail, version_minute):
                nonlocal header_flag, item_flag, minute
                header_flag, item_flag, minute = header, detail, version_minute
                result = worker.run("orders", window)
                self.assertIsNone(result.error)
                self.assertEqual(result.read_count, 1)
                return result

            self.assertEqual(sync("0", "0", 0).applied_count, 1)
            order = tables["sales_order"]
            with self.engine.connect() as connection:
                order_id = str(
                    connection.scalar(
                        select(order.c.id).where(
                            order.c.source_account_id == worker.account_id,
                            order.c.external_order_no == number,
                        )
                    )
                )
            order_path = f"/api/v1/sales-orders/{order_id}"
            refund_path, review_path = (
                order_path + "/refunds",
                order_path + "/refund-withdrawals",
            )
            report = "/api/v1/reports/store-profit-loss"
            sync("2", "2", 1)

            def confirm_refund(amount, day, key):
                context = call("GET", refund_path)
                return call(
                    "POST",
                    refund_path,
                    {
                        "amount": amount,
                        "refunded_on": day,
                        "order_revision_no": context["order_revision_no"],
                        "expected_refund_count": context["expected_refund_count"],
                        "request_key": key,
                    },
                )

            first = confirm_refund("36", "2026-10-06", "flag-refund-a")
            second = confirm_refund("9", "2026-10-08", "flag-refund-b")

            def profit(month, suffix=""):
                return call("GET", report + suffix, month=month, store_id=shop)

            def margin(month):
                return self.product_margin(shop, month)

            def product_figures(month):
                return [
                    (Decimal(item["refunds_cny"]), Decimal(item["gross_profit_cny"]))
                    for item in margin(month)["items"]
                ]

            def queue():
                return call(
                    "GET",
                    f"/api/v1/stores/{shop}/orders",
                    refund_withdrawal_pending=True,
                )["items"]

            def ledger():
                with self.engine.connect() as connection:
                    return [
                        connection.execute(
                            select(table)
                            .where(table.c.product_id.in_(products))
                            .order_by(*table.primary_key)
                        ).all()
                        for table in (
                            tables[name]
                            for name in (
                                "inventory_batch",
                                "stock_movement",
                                "fifo_revision",
                                "sale_cost_detail",
                                "stock_shortage",
                            )
                        )
                    ]

            frozen = {}
            for month in (sale_month, refund_month):
                self.zero_expenses(shop, month)
                frozen[month] = call(
                    "POST",
                    report + "/confirmation",
                    {
                        "request_key": f"flag-review-report-{month}",
                        "preview_version": profit(month, "/confirmation")[
                            "preview_version"
                        ],
                    },
                    month=month,
                    store_id=shop,
                )
            sales_margin, stock, fifo = (
                margin(sale_month),
                ledger(),
                self.costs({"order_id": order_id}),
            )
            self.assertEqual(product_figures(refund_month), [(30, -30), (15, -15)])
            self.assertEqual(Decimal(profit(refund_month)["operating_profit_cny"]), -45)

            sync("1", "1", 2)
            sync("0", "2", 3)
            self.assertEqual(queue(), [])
            # The valid snapshot matches the content of the very first paid order.
            self.assertEqual(sync("0", "0", 4).outcomes["refund_flag_withdrawn"], 1)
            sync("0", "0", 4)
            sync("0", "0", 5)
            self.assertEqual([entry["id"] for entry in queue()], [order_id])
            history = call("GET", review_path)
            self.assertEqual([item["state"] for item in history["items"]], ["pending"])
            first_review = history["items"][0]["revision"]
            self.assertEqual(
                [item["refund_id"] for item in history["refunds"]],
                [first["refund_id"], second["refund_id"]],
            )
            self.assertEqual(profit(refund_month), frozen[refund_month]["report"])
            self.assertEqual(product_figures(refund_month), [(30, -30), (15, -15)])
            self.assertEqual(len(profit(refund_month, "/versions")["items"]), 1)

            def decision(first_action):
                return {
                    "reason": "按财务凭证逐笔核对",
                    "request_key": f"flag-review-{first_action}",
                    "choices": [
                        {
                            "refund_id": item["refund_id"],
                            "expected_revision": item["revision"],
                            "action": action,
                        }
                        for item, action in ((first, first_action), (second, "keep"))
                    ],
                }

            first_review_path = f"{review_path}/{first_review}/review"
            denied = outside_finance.post(first_review_path, json=decision("reverse"))
            self.assertEqual(
                (denied.status_code, denied.json()),
                (403, {"code": "refund_permission_denied"}),
            )
            direct = finance.post(
                f"{refund_path}/{first['refund_id']}/reversal",
                json={
                    "expected_revision": 1,
                    "reason": "核对待办前尝试直接冲销",
                    "request_key": "flag-review-direct",
                },
            )
            self.assertEqual(
                (direct.status_code, direct.json()),
                (409, {"code": "refund_withdrawal_review_required"}),
            )
            kept = call("POST", first_review_path, decision("keep"))
            self.assertEqual(
                [item["action"] for item in kept["decisions"]], ["keep", "keep"]
            )
            sync("0", "0", 6)
            self.assertEqual(queue(), [])
            self.assertEqual(profit(refund_month), frozen[refund_month]["report"])
            self.assertEqual(len(profit(refund_month, "/versions")["items"]), 1)

            # A trusted restored flag closes a still-open review, while preserving its history.
            sync("2", "2", 7)
            sync("0", "0", 8)
            second_review = call("GET", review_path)["items"][0]["revision"]
            sync("2", "2", 9)
            self.assertEqual(queue(), [])
            superseded = finance.post(
                f"{review_path}/{second_review}/review", json=decision("reverse")
            )
            self.assertEqual(
                (superseded.status_code, superseded.json()),
                (409, {"code": "refund_withdrawal_review_conflict"}),
            )
            self.assertEqual(profit(refund_month), frozen[refund_month]["report"])

            # Simulate an upgraded order whose old sync had advanced the cursor on this historical match.
            with self.engine.begin() as connection:
                connection.execute(
                    order.update()
                    .where(order.c.id == int(order_id))
                    .values(
                        source_refund_state=None,
                        source_version="jz@2026-12-02T03:10:00.000000",
                    )
                )
            sync("0", "0", 10)
            sync("0", "0", 10)
            newest = call("GET", review_path)["items"]
            self.assertEqual(
                [item["state"] for item in newest],
                ["pending", "superseded", "reviewed"],
            )
            final_path = f"{review_path}/{newest[0]['revision']}/review"
            invalid = decision("reverse")
            invalid["choices"][0]["expected_revision"] = 2
            stale = finance.post(final_path, json=invalid)
            self.assertEqual(
                (stale.status_code, stale.json()),
                (409, {"code": "refund_withdrawal_refunds_changed"}),
            )
            self.assertEqual(profit(refund_month), frozen[refund_month]["report"])
            self.assertEqual(product_figures(refund_month), [(30, -30), (15, -15)])

            barrier = Barrier(2)

            def complete(_):
                barrier.wait(timeout=10)
                return call("POST", final_path, decision("reverse"))

            with ThreadPoolExecutor(max_workers=2) as pool:
                result, duplicate = sorted(
                    pool.map(complete, range(2)), key=lambda value: value["duplicate"]
                )
            self.assertEqual(duplicate, {**result, "duplicate": True})
            self.assertEqual(
                [item["action"] for item in result["decisions"]], ["reverse", "keep"]
            )
            sync("0", "0", 11)
            self.assertEqual(queue(), [])
            self.assertEqual(product_figures(refund_month), [(6, -6), (3, -3)])
            self.assertEqual(Decimal(profit(refund_month)["operating_profit_cny"]), -9)
            self.assertEqual(profit(sale_month), frozen[sale_month]["report"])
            self.assertEqual(margin(sale_month), sales_margin)
            self.assertEqual(self.costs({"order_id": order_id}), fifo)
            self.assertEqual(ledger(), stock)
            self.assertEqual(len(profit(sale_month, "/versions")["items"]), 1)
            versions = profit(refund_month, "/versions")["items"]
            self.assertEqual([item["version_no"] for item in versions], [2, 1])
            self.assertEqual(versions[0]["reason_code"], "refund_reversal")
            frozen_version = frozen[refund_month]["version"]["revision_id"]
            self.assertEqual(
                profit(refund_month, f"/versions/{frozen_version}")["report"],
                frozen[refund_month]["report"],
            )
            self.assertEqual(
                [
                    item["state"]
                    for item in call(
                        "GET", f"{refund_path}/{first['refund_id']}/versions"
                    )["items"]
                ],
                ["reversed", "superseded"],
            )
            self.assertEqual(
                [
                    item["state"]
                    for item in call(
                        "GET", f"{refund_path}/{second['refund_id']}/versions"
                    )["items"]
                ],
                ["confirmed"],
            )
        print(
            "REFUND FLAG REVIEW: one task per withdrawal, keep preserves October -45, reversal changes it to -9, "
            "product refunds 30/15 -> 6/3, original September and FIFO unchanged"
        )

    def test_refund_reversal_uses_the_active_refund_month_and_is_once_only(self):
        tables = Tables(self.engine)
        shop = self.seed_cny_store("REFUND-REVERSAL-SHOP")
        other = self.seed_cny_store("REFUND-REVERSAL-OTHER")
        sale_month, refund_month, earlier_refund_month = months = ("2026-09", "2026-10", "2026-11")
        sku_a, sku_b, sku_gift, combo = ("RF-REVERSE-A", "RF-REVERSE-B", "RF-REVERSE-GIFT", "RF-REVERSE-COMBO")
        product_a, product_b, gift = products = tuple(
            self.seed_product(sku, stores=(shop,)) for sku in (sku_a, sku_b, sku_gift)
        )
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            rule = connection.execute(tables["sku_rule"].insert().values(
                store_id=shop, sales_sku=combo, revision=1, effective_at=START, status="active",
            )).inserted_primary_key[0]
            connection.execute(tables["sku_component"].insert(), [
                {"rule_id": rule, "product_id": product, "component_role": role, "units_per_pack": units}
                for product, role, units in ((product_a, "sale", 2), (product_b, "sale", 1), (gift, "gift", 1))
            ])
        finance = self.cancellation_client(
            shop, costs=False, extra_permissions=(
                "sales.orders.read", "sales.refund.confirm", "reports.profit_loss.read",
                "reports.profit_loss.confirm", "reports.product_margin.read", "expenses.payroll",
            ),
        )
        outside = self.cancellation_client(other, costs=False, extra_permissions=("sales.refund.confirm",))

        def checked(method, path, body=None, **params):
            response = finance.request(method, path, params=params, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        for product, price in zip(products, ("10", "20", "3"), strict=True):
            self.success("POST", RECEIPTS, self.receipt(
                product, f"RF-REVERSE-LOT-{product}", 29, 20, price,
                received_at="2026-09-29T09:00:00+08:00",
            ))
        snapshot = self.order(combo, "RF-REVERSAL-ORDER", 30, 2, store_id=shop,
                              paid_at="2026-09-30T10:00:00+08:00", order_price="210", lines=[
            {"source_line_key": "combo", "sales_sku": combo, "packs": 2},
            {"source_line_key": "one", "sales_sku": sku_a, "packs": 1},
        ])
        sale = self.success("POST", SYNC, snapshot)
        observed = {**snapshot, "refund_state": "refunded"}
        self.success("POST", SYNC, observed)
        order_path = f"/api/v1/sales-orders/{sale['order_id']}/refunds"

        def confirm_refund(amount, day, key):
            context = checked("GET", order_path)
            return checked("POST", order_path, {
                "amount": amount, "refunded_on": day, "order_revision_no": context["order_revision_no"],
                "expected_refund_count": context["expected_refund_count"], "request_key": key,
            })

        first = confirm_refund("35", "2026-11-03", "rf-reverse-first")
        target = f"{order_path}/{first['refund_id']}"
        correction = {
            "amount": "42", "refunded_on": "2026-10-07", "expected_revision": 1,
            "reason": "本地样例先更正退款月份", "request_key": "rf-reverse-correction",
        }
        effective = checked("PUT", target, correction)
        other_refund = confirm_refund("14", "2026-10-09", "rf-reverse-other-refund")
        report_path = "/api/v1/reports/store-profit-loss"

        def report(month, suffix=""):
            return checked("GET", report_path + suffix, month=month, store_id=shop)

        def monthly_versions():
            return {month: report(month, "/versions")["items"] for month in months}

        def figures(row):
            return tuple(Decimal(row[key]) for key in (
                "revenue_cny", "refunds_cny", "net_sales_cost_cny", "operating_profit_cny",
            ))

        def product_refunds(month):
            return {
                row["product_id"]: (Decimal(row["refunds_cny"]), Decimal(row["gross_profit_cny"]))
                for row in self.product_margin(shop, month)["items"]
            }

        frozen = {}
        for month in months:
            self.zero_expenses(shop, month)
            preview = report(month, "/confirmation")
            frozen[month] = checked("POST", report_path + "/confirmation", {
                "request_key": f"rf-reverse-month-{month}", "preview_version": preview["preview_version"],
            }, month=month, store_id=shop)
        self.assertEqual(figures(frozen[sale_month]["report"]), (210, 0, 96, 114))
        self.assertEqual(figures(frozen[refund_month]["report"]), (0, 56, 0, -56))
        self.assertEqual(figures(frozen[earlier_refund_month]["report"]), (0, 0, 0, 0))
        self.assertEqual(product_refunds(refund_month), {str(product_a): (40, -40), str(product_b): (16, -16)})
        original_costs = self.costs(sale)
        original_margin = self.product_margin(shop, sale_month)

        def ledger():
            with self.engine.connect() as connection:
                return [
                    connection.execute(select(table).where(table.c.product_id.in_(products))
                                       .order_by(*table.primary_key)).all()
                    for table in (tables[name] for name in ("stock_movement", "inventory_batch", "fifo_revision", "sale_cost_detail"))
                ]

        stock = ledger()
        reverse_path = target + "/reversal"
        reverse = {"expected_revision": effective["revision"], "reason": "核对原凭证后冲销误录的退款",
                   "request_key": "rf-reverse-once"}
        denied = outside.post(reverse_path, json=reverse)
        self.assertEqual((denied.status_code, denied.json()), (403, {"code": "refund_permission_denied"}))
        stale = finance.post(reverse_path, json={**reverse, "expected_revision": 1})
        self.assertEqual((stale.status_code, stale.json()), (409, {"code": "refund_revision_conflict"}))
        collision = finance.post(reverse_path, json={**reverse, "request_key": correction["request_key"]})
        self.assertEqual((collision.status_code, collision.json()), (409, {"code": "refund_request_conflict"}))
        empty = finance.post(reverse_path, json={**reverse, "reason": "  "})
        self.assertEqual(empty.status_code, 422)

        barrier = Barrier(2)

        def submit(_):
            barrier.wait(timeout=10)
            return checked("POST", reverse_path, reverse)

        with ThreadPoolExecutor(max_workers=2) as pool:
            submitted = sorted(pool.map(submit, range(2)), key=lambda result: result["duplicate"])
        reversed_refund, repeated = submitted
        self.assertFalse(reversed_refund["duplicate"])
        self.assertEqual(repeated, {**reversed_refund, "duplicate": True})
        self.assertEqual(
            (reversed_refund["revision"], reversed_refund["refund_no"], reversed_refund["state"],
             reversed_refund["refund_month"], Decimal(reversed_refund["allocated_amount"]),
             Decimal(reversed_refund["unallocated_amount"])),
            (3, first["refund_no"], "reversed", refund_month, 0, 0),
        )
        history = checked("GET", target + "/versions")
        self.assertEqual(history["current"], reversed_refund)
        self.assertEqual([(row["revision"], row["state"], row["refunded_on"], Decimal(row["amount"])) for row in history["items"]],
                         [(3, "reversed", "2026-10-07", 42), (2, "superseded", "2026-10-07", 42),
                          (1, "superseded", "2026-11-03", 35)])
        self.assertEqual(history["items"][0]["correction_reason"], reverse["reason"])
        context = checked("GET", order_path)
        self.assertEqual((context["expected_refund_count"], Decimal(context["confirmed_amount"]), context["refund_review_state"]),
                         (1, 14, "confirmed"))
        self.assertEqual(figures(report(refund_month)), (0, 14, 0, -14))
        self.assertEqual(product_refunds(refund_month), {str(product_a): (10, -10), str(product_b): (4, -4)})
        self.assertEqual(report(sale_month), frozen[sale_month]["report"])
        self.assertEqual(report(earlier_refund_month), frozen[earlier_refund_month]["report"])
        self.assertEqual(self.product_margin(shop, sale_month), original_margin)
        self.assertEqual(self.costs(sale), original_costs)
        self.assertEqual(ledger(), stock)

        versions = monthly_versions()
        self.assertEqual([len(versions[month]) for month in months], [1, 2, 1])
        self.assertEqual(versions[refund_month][0]["reason_code"], "refund_reversal")
        for month in months:
            saved = frozen[month]
            self.assertEqual(versions[month][-1], saved["version"])
            self.assertEqual(report(month, f"/versions/{saved['version']['revision_id']}")["report"], saved["report"])
        self.assertEqual(checked("POST", reverse_path, reverse), repeated)
        already = finance.post(reverse_path, json={**reverse, "request_key": "rf-reverse-new-key"})
        self.assertEqual((already.status_code, already.json()), (409, {"code": "refund_already_reversed"}))
        edit = finance.put(target, json={**correction, "expected_revision": 3, "request_key": "rf-reverse-edit-after"})
        self.assertEqual((edit.status_code, edit.json()), (409, {"code": "refund_already_reversed"}))
        allocate = finance.post(target + "/allocations")
        self.assertEqual((allocate.status_code, allocate.json()), (409, {"code": "refund_already_reversed"}))
        self.assertEqual(monthly_versions(), versions)

        with self.engine.connect() as connection:
            alloc, part = tables["refund_allocation"], tables["sales_component"]
            preserved = connection.execute(
                select(alloc.c.revision_no, part.c.product_id, func.sum(alloc.c.amount))
                .join(part, part.c.id == alloc.c.component_id)
                .where(alloc.c.refund_id == int(first["refund_id"]))
                .group_by(alloc.c.revision_no, part.c.product_id)
                .order_by(alloc.c.revision_no, part.c.product_id)
            ).all()
            self.assertEqual(preserved, [
                (1, product_a, Decimal(25)), (1, product_b, Decimal(10)),
                (2, product_a, Decimal(30)), (2, product_b, Decimal(12)),
            ])
            log = tables["audit_log"]
            audit_rows = connection.execute(select(log.c.before_values, log.c.after_values).where(
                log.c.action == "sales.refund.reverse", log.c.entity_id == first["refund_id"],
            )).all()
            self.assertEqual(len(audit_rows), 1)
            self.assertEqual(audit_rows[0].before_values["refunded_on"], "2026-10-07")
            self.assertEqual(audit_rows[0].after_values["reason"], reverse["reason"])

        # Only the final active reversal changes the order's review state.
        checked("POST", f"{order_path}/{other_refund['refund_id']}/reversal", {
            "expected_revision": 1, "reason": "第二笔原凭证亦误录", "request_key": "rf-reverse-final",
        })
        context = checked("GET", order_path)
        self.assertEqual((context["expected_refund_count"], Decimal(context["confirmed_amount"]), context["refund_review_state"]),
                         (0, 0, "reversed"))
        self.assertEqual(figures(report(refund_month)), (0, 0, 0, 0))
        self.assertEqual(product_refunds(refund_month), {})
        repeat_source = self.success("POST", SYNC, {**observed, "order_price": "209"})
        self.assertEqual(repeat_source["refund_review_state"], "reversed")
        history_orders = checked("GET", f"/api/v1/stores/{shop}/orders", refund_review_state="history")["items"]
        self.assertEqual([item["refund_review_state"] for item in history_orders], ["reversed"])
        self.assertEqual([len(monthly_versions()[month]) for month in months], [1, 3, 1])
        self.assertEqual(ledger(), stock)
        print("REFUND REVERSAL Oct refund 56->14->0; product refunds 40/16->10/4->0; "
              "September sale and November untouched, FIFO and original versions retained")

    def test_refund_cross_month_uses_actual_date_and_keeps_fifo(self) -> None:
        product = self.seed_product("REFUND-SKU")
        received = self.receipt(product, "REFUND-B01", 1, 8, "20")
        self.success(
            "POST", RECEIPTS, {**received, "received_at": "2026-03-30T09:00:00+08:00"}
        )
        tables = Tables(self.engine)
        corp = (
            OaSettings.load().corp_id
            if os.environ.get("FIFO_TEST_OA_LIVE") == "1"
            else "oa-fixture"
        )
        settings = OaSettings(
            "https://oa.test/api/v1/reporting/operating-expenses", corp, "r" * 32
        )

        def oa_reply(_):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "corpId": corp,
                    "startMonth": "2026-03",
                    "endMonth": "2026-04",
                    "data": [],
                    "warnings": [],
                },
            )

        sync_operating_expenses(
            self.engine,
            tables,
            settings,
            "fifo-test",
            "2026-03",
            "2026-04",
            transport=httpx.MockTransport(oa_reply),
        )
        jingzhi = JingzhiSettings(
            "local-refund-token", account="refund-jingzhi", history_days=0
        )
        refunded = False

        def jingzhi_reply(request):
            flag = 2 if refunded else 0
            identity = {
                "orderNo": "JZ-CROSS-REFUND",
                "shopOrderNo": "REFUND-PL01",
                "shopSource": "demo",
            }
            if request.url.path.endswith("/order/page"):
                data = {
                    "total": 1,
                    "records": [
                        {
                            **identity,
                            "payTime": "2026-03-31 10:00:00",
                            "orderPrice": 110 if refunded else 150,
                            "labelRefund": flag,
                            "goodsNumber": 3,
                            "modifyTime": "2026-05-02 10:00:00"
                            if refunded
                            else "2026-03-31 12:00:00",
                        }
                    ],
                }
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                data = (
                    []
                    if refunded
                    else [
                        {
                            **identity,
                            "shopUid": "shop-a",
                            "goodsNo": "REFUND-G1",
                            "skuCode": "REFUND-SKU",
                            "goodsCount": 3,
                            "labelRefund": flag,
                        }
                    ]
                )
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def warehouse_state():
            with self.engine.connect() as connection:
                return connection.execute(
                    text(
                        "SELECT posting_key,qty_delta,effective_at FROM stock_movement"
                        " WHERE product_id=:product ORDER BY id"
                    ),
                    {"product": product},
                ).all()

        with JingzhiClient(
            jingzhi, transport=httpx.MockTransport(jingzhi_reply)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, jingzhi, "fifo-test")
            window = (datetime(2026, 3, 30, 16), datetime(2026, 3, 31, 15, 59, 59))
            first = worker.run("orders", window)
            self.assertEqual((first.applied_count, first.error), (1, None))
            march_before = self.profit_loss(1, "2026-03")
            april_before = self.profit_loss(1, "2026-04")
            stock_before = warehouse_state()
            self.assertEqual(Decimal(march_before["revenue_cny"]), Decimal(150))
            self.assertEqual(Decimal(march_before["fifo_sales_cost_cny"]), Decimal(60))
            self.assertEqual(Decimal(april_before["operating_profit_cny"]), Decimal(0))
            self.balance(product, 5, 5)

            refunded = True
            observed = worker.run("orders", window)
            self.assertEqual(
                (observed.applied_count, observed.outcomes["refund_review_pending"]),
                (0, 1),
            )
            self.assertEqual(self.profit_loss(1, "2026-04"), april_before)
            queue = self.success(
                "GET", "/api/v1/sales-orders?store_id=1&refund_review_state=pending"
            )
            queued = next(
                item
                for item in queue["items"]
                if item["external_order_no"] == "JZ-CROSS-REFUND"
            )
            order_id = queued["order_id"]
            path = f"/api/v1/sales-orders/{order_id}/refunds"
            context = self.success("GET", path)
            self.assertEqual(
                (context["refund_review_state"], context["expected_refund_count"]),
                ("pending", 0),
            )
            self.assertEqual(Decimal(context["original_amount"]), Decimal(150))
            self.assertEqual(context["refunds"], [])
            body = {
                "amount": "40",
                "refunded_on": "2026-04-12",
                "order_revision_no": context["order_revision_no"],
                "expected_refund_count": context["expected_refund_count"],
                "request_key": "jz-cross-refund-first-confirm",
            }
            self.assertEqual(
                self.request("POST", path, {**body, "amount": "151"}),
                (409, {"code": "refund_amount_requires_review"}),
            )
            self.assertEqual(
                self.request("POST", path, {**body, "refunded_on": "2026-03-30"}),
                (422, {"code": "refund_date_invalid"}),
            )
            with self.engine.begin() as connection:
                warehouse_actor = connection.execute(
                    text(
                        "INSERT INTO app_user(login_name,display_name,status,locale)"
                        " VALUES ('refund-warehouse','仓库验收','active','zh-CN')"
                    )
                ).lastrowid
                with self.assertRaisesRegex(BusinessError, "refund_permission_denied"):
                    confirm_refund(
                        connection,
                        tables,
                        int(order_id),
                        RefundInput.model_validate(body),
                        warehouse_actor,
                        "refund-unauthorized",
                    )
            start = Barrier(3)

            def submit(_):
                start.wait(timeout=5)
                return self.success("POST", path, body)

            # Reproduce the earlier release that confirmed refunds without allocating them.
            with (
                patch("fifo_app.refunds.allocate_refund_parts", return_value=(0, [])),
                ThreadPoolExecutor(max_workers=3) as pool,
            ):
                replies = list(pool.map(submit, range(3)))
            self.assertEqual(sum(not item["duplicate"] for item in replies), 1)
            self.assertEqual(len({item["refund_id"] for item in replies}), 1)
            saved = next(item for item in replies if not item["duplicate"])
            self.assertEqual(
                (saved["refund_month"], saved["currency"]), ("2026-04", "CNY")
            )
            self.assertGreater(saved["received_at"][:10], saved["refunded_on"])
            self.assertGreaterEqual(saved["confirmed_at"], saved["received_at"])
            replay = self.success("POST", path, body)
            self.assertEqual(
                (replay["refund_id"], replay["duplicate"]), (saved["refund_id"], True)
            )
            self.assertEqual(
                self.request("POST", path, {**body, "amount": "41"}),
                (409, {"code": "refund_request_conflict"}),
            )
            self.assertEqual(
                self.request(
                    "POST", path, {**body, "request_key": "stale-finance-review"}
                ),
                (409, {"code": "refund_revision_conflict"}),
            )
            self.assertEqual(worker.run("orders", window).applied_count, 0)
            self.assertEqual(
                self.success("GET", path)["refund_review_state"], "confirmed"
            )

            april = self.profit_loss(1, "2026-04")
            self.assertEqual(april["confirmed_refund_count"], 1)
            fields = (
                "revenue_cny",
                "refunds_cny",
                "net_revenue_cny",
                "fifo_sales_cost_cny",
                "operating_profit_cny",
            )
            self.assertEqual(
                [Decimal(april[key]) for key in fields],
                list(map(Decimal, (0, 40, -40, 0, -40))),
            )
            before_allocation = self.product_margin(1, "2026-04")
            self.assertEqual(before_allocation["items"], [])
            self.assertEqual(
                Decimal(before_allocation["unallocated_refunds_cny"]), Decimal(40)
            )
            margin_browser = self.workspace_browser("refund-unallocated-reader", ((["reports.product_margin.read"], (1,)),))
            summary_path = "/api/v1/reports/product-margin/summary"
            pending_summary = margin_browser.get(summary_path, params={"month": "2026-04", "after_product_id": "9999999"})
            self.assertEqual(pending_summary.status_code, 200, pending_summary.text)
            pending_values = pending_summary.json()
            self.assertEqual(pending_values["items"], [])
            self.assertEqual(Decimal(pending_values["totals"]["unallocated_refunds_cny"]), Decimal(40))
            self.assertEqual(Decimal(pending_values["stores"][0]["amounts"]["unallocated_refunds_cny"]), Decimal(40))
            self.assertIn("refund_allocation_pending", pending_values["stores"][0]["issues"])
            allocation_path = f"{path}/{saved['refund_id']}/allocations"
            allocated = self.success("POST", allocation_path)
            self.assertEqual(
                (
                    allocated["refund_id"],
                    allocated["revision"],
                    allocated["total_units"],
                ),
                (saved["refund_id"], 2, 3),
            )
            self.assertEqual(allocated["refunded_on"], saved["refunded_on"])
            self.assertEqual(allocated["confirmed_at"], saved["confirmed_at"])
            self.assertEqual(
                self.success("POST", allocation_path), {**allocated, "duplicate": True}
            )
            self.assertEqual(self.success("GET", path)["expected_refund_count"], 1)
            self.assertEqual(self.profit_loss(1, "2026-04"), april)
            after_allocation = self.product_margin(1, "2026-04")
            self.assertEqual(
                Decimal(after_allocation["unallocated_refunds_cny"]), Decimal(0)
            )
            allocated_summary = margin_browser.get(summary_path, params={"month": "2026-04"}).json()
            self.assertEqual(Decimal(allocated_summary["totals"]["unallocated_refunds_cny"]), Decimal(0))
            self.assertEqual(
                Decimal(after_allocation["items"][0]["gross_profit_cny"]), Decimal(-40)
            )
            self.assertEqual(self.profit_loss(1, "2026-03"), march_before)
            self.assertEqual(warehouse_state(), stock_before)
            self.balance(product, 5, 5)
            self.assertEqual(
                Decimal(self.costs({"order_id": order_id})["actual_cost"]), Decimal(60)
            )
            with self.engine.connect() as connection:
                refresh = connection.scalar(
                    text(
                        "SELECT p.report_month FROM report_refresh r JOIN report_period p ON p.id=r.period_id"
                        " WHERE r.source_type='sales_refund' AND r.source_id=:refund"
                    ),
                    {"refund": saved["refund_id"]},
                )
                self.assertEqual(refresh.isoformat(), "2026-04-01")
        print(
            f"\nREFUND MONTHLY P&L 2026-03 net={march_before['net_revenue_cny']} cost={march_before['fifo_sales_cost_cny']} "
            f"2026-04 refunds={april['refunds_cny']} net={april['net_revenue_cny']} cost={april['fifo_sales_cost_cny']} "
            "stock_delta=0",
            flush=True,
        )

    def test_refund_reference_uses_original_currency_and_refund_month_rate(
        self,
    ) -> None:
        with self.engine.begin() as connection:
            store_id = connection.execute(
                text(
                    "INSERT INTO store(entity_id,platform,external_store_id,name)"
                    " VALUES (1,'demo','historical-refund-store','历史退款样例店')"
                )
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO store_currency_revision(store_id,revision,currency,effective_from,recorded_by,recorded_at,request_key)"
                    " VALUES (:store,1,'MXN','2025-01-01',1,'2026-01-01','refund-currency-mxn'),"
                    " (:store,2,'USD','2026-02-01',1,'2026-02-01','refund-currency-usd')"
                ),
                {"store": store_id},
            )
        reference = self.order(
            "NO-HISTORY", "JZ-REFUND-REFERENCE", 1, 1, store_id=store_id
        )
        reference.update(
            paid_at="2025-12-29T10:00:00+08:00",
            refund_state="refunded",
            order_price="200",
            lines=[],
        )
        synced = self.success("POST", SYNC, reference)
        self.assertEqual(synced["stock_state"], "pending")
        path = f"/api/v1/sales-orders/{synced['order_id']}/refunds"
        context = self.success("GET", path)
        self.assertEqual(
            (context["order_scope"], context["currency"]), ("refund_reference", "MXN")
        )
        body = {
            "amount": "50",
            "refunded_on": "2026-02-15",
            "order_revision_no": context["order_revision_no"],
            "expected_refund_count": 0,
            "request_key": "refund-reference-one",
        }
        first = self.success("POST", path, body)
        self.assertEqual(
            self.request("POST", f"{path}/{first['refund_id']}/allocations"),
            (409, {"code": "refund_allocation_requires_review"}),
        )
        second = self.success(
            "POST",
            path,
            {**body, "request_key": "refund-reference-two", "expected_refund_count": 1},
        )
        self.assertNotEqual(first["refund_id"], second["refund_id"])
        pending = self.profit_loss(store_id, "2026-02")
        self.assertEqual(
            (pending["confirmed_refund_count"], pending["posted_order_count"]), (2, 0)
        )
        self.assertIsNone(pending["net_revenue_cny"])
        self.assertIn("refund_fx_pending", pending["issues"])
        product_pending = self.product_margin(store_id, "2026-02")
        self.assertEqual(product_pending["items"], [])
        self.assertIsNone(product_pending["unallocated_refunds_cny"])
        self.assertIn("refund_allocation_pending", product_pending["issues"])
        self.assertEqual(
            Decimal(pending["refunds_by_currency"][0]["original_amount"]), Decimal(100)
        )
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO store_fx_revision(store_id,period_id,currency,revision,mode,rate_to_cny,operator_id,recorded_at,request_key)"
                    " SELECT :store,id,'MXN',1,'manual',0.4,1,'2026-02-25','refund-fx-mxn'"
                    " FROM report_period WHERE entity_id=1 AND report_month='2026-02-01'"
                ),
                {"store": store_id},
            )
            self.assertEqual(
                connection.scalar(
                    text("SELECT COUNT(*) FROM sales_component WHERE order_id=:order"),
                    {"order": int(synced["order_id"])},
                ),
                0,
            )
        converted = self.profit_loss(store_id, "2026-02")
        self.assertEqual(Decimal(converted["net_revenue_cny"]), Decimal(-40))
        self.assertEqual(Decimal(converted["fifo_sales_cost_cny"]), Decimal(0))
        self.assertEqual(converted["refunds_by_currency"][0]["currency"], "MXN")
        self.assertEqual(
            Decimal(
                self.product_margin(store_id, "2026-02")["unallocated_refunds_cny"]
            ),
            Decimal(40),
        )

    def test_store_currency_cutover_matches_payment_day_and_freezes_original_refund(
        self,
    ):
        tables = Tables(self.engine)
        shop = self.seed_cny_store("CURRENCY-CUTOVER-SHOP")
        manager = self.cancellation_client(
            shop, costs=False, extra_permissions=(STORE_CURRENCY_MANAGE, FX_MANAGE)
        )
        currency_path = f"/api/v1/stores/{shop}/currency"

        def request(method, path=currency_path, *, body=None, **params):
            return manager.request(method, path, params=params, json=body)

        def ok(method, path=currency_path, *, body=None, **params):
            response = request(method, path, body=body, **params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def change(code, effective, expected, key):
            return {
                "currency": code,
                "effective_from": effective,
                "expected_revision": expected,
                "request_key": key,
            }

        initial = ok("GET")
        self.assertEqual(initial["current"]["currency"], "CNY")
        self.assertEqual(initial["latest_revision"], 1)
        self.assertIn("MXN", initial["allowed_currencies"])
        unknown = request("PUT", body=change("ZZZ", "2026-09-01", 1, "cc-unknown"))
        self.assertEqual(
            (unknown.status_code, unknown.json()),
            (422, {"code": "store_currency_unsupported"}),
        )
        self.assertEqual(request("GET", "/api/v1/stores/1/currency").status_code, 403)
        self.assertEqual(
            request(
                "PUT",
                "/api/v1/stores/1/currency",
                body=change("USD", "2026-10-01", 1, "cc-no-scope"),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.request(
                "PUT", currency_path, change("USD", "2026-10-01", 1, "cc-no-write")
            ),
            (403, {"code": "store_currency_permission_denied"}),
        )
        mxn = ok("PUT", body=change("MXN", "2026-09-01", 1, "cc-peso"))["saved"]
        self.assertEqual(mxn["revision"], 2)
        workspace = ok("GET", "/api/v1/workspace")
        self.assertEqual(
            [
                (item["id"], item["currency"], item["currency_effective_from"])
                for item in workspace["stores"]
            ],
            [(str(shop), "MXN", "2026-09-01")],
        )

        sku = "CURRENCY-CUTOVER-ITEM"
        product = self.seed_product(sku, stores=(shop,))
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "CC-RECEIPT",
                27,
                10,
                "20",
                received_at="2026-09-27T09:00:00+08:00",
            ),
        )
        original_body = self.order(
            sku,
            "CC-ORIGINAL",
            28,
            2,
            store_id=shop,
            order_price="1000",
            paid_at="2026-09-28T10:00:00+08:00",
        )
        original = self.success("POST", SYNC, original_body)
        switch = change("USD", "2026-10-01", 2, "cc-usd")
        usd_receipt = ok("PUT", body=switch)
        usd = usd_receipt["saved"]
        self.assertEqual(ok("PUT", body=switch), {**usd_receipt, "duplicate": True})
        for body, code in (
            ({**switch, "currency": "EUR"}, "store_currency_request_conflict"),
            ({**switch, "request_key": "cc-stale"}, "store_currency_version_conflict"),
        ):
            rejected = request("PUT", body=body)
            self.assertEqual(
                (rejected.status_code, rejected.json()), (409, {"code": code})
            )
        first_page = ok("GET", limit=1)
        self.assertEqual(first_page["current"]["id"], usd["id"])
        self.assertEqual(first_page["next_before_revision"], 3)
        self.assertEqual(
            [row["revision"] for row in ok("GET", before_revision=3)["history"]], [2, 1]
        )

        # Both timestamps are September 30 UTC. The ledger's local midnight separates their currencies.
        fresh = self.success(
            "POST",
            SYNC,
            self.order(
                sku,
                "CC-NEW",
                1,
                1,
                store_id=shop,
                order_price="100",
                paid_at="2026-09-30T16:01:00Z",
            ),
        )
        late = self.success(
            "POST",
            SYNC,
            self.order(
                sku,
                "CC-LATE",
                30,
                2,
                store_id=shop,
                order_price="300",
                paid_at="2026-09-30T15:59:00Z",
            ),
        )
        self.balance(product, 5, 5)

        # Even a later correction of the original schedule leaves booked orders on their frozen revision.
        eur = ok("PUT", body=change("EUR", "2026-09-01", 3, "cc-earlier-day"))["saved"]
        self.assertEqual(eur["revision"], 4)
        self.assertEqual(ok("GET")["current"]["id"], usd["id"])
        self.success("POST", SYNC, {**original_body, "refund_state": "refunded"})
        refund_path = f"/api/v1/sales-orders/{original['order_id']}/refunds"
        review = self.success("GET", refund_path)
        self.assertEqual(review["currency"], "MXN")
        refund = self.success(
            "POST",
            refund_path,
            {
                "amount": "200",
                "refunded_on": "2026-10-06",
                "order_revision_no": review["order_revision_no"],
                "expected_refund_count": 0,
                "request_key": "cc-cross-month-refund",
            },
        )
        self.assertEqual(
            (refund["currency"], refund["refund_month"]), ("MXN", "2026-10")
        )

        for month, code, rate in (
            ("2026-09", "MXN", "0.37"),
            ("2026-10", "USD", "7.10"),
            ("2026-10", "MXN", "0.40"),
        ):
            ok(
                "PUT",
                f"/api/v1/stores/{shop}/report-rates/{month}/{code}",
                body={
                    "mode": "manual",
                    "manual_rate": rate,
                    "expected_revision": 0,
                    "request_key": f"cc-fx-{month}-{code}",
                },
            )
        for month in ("2026-09", "2026-10"):
            self.zero_expenses(shop, month)
        september, october = (
            self.profit_loss(shop, month) for month in ("2026-09", "2026-10")
        )
        self.assertEqual(Decimal(september["revenue_cny"]), Decimal(481))
        self.assertEqual(Decimal(october["revenue_cny"]), Decimal(710))
        self.assertEqual(Decimal(october["refunds_cny"]), Decimal(80))
        self.assertEqual(Decimal(october["net_revenue_cny"]), Decimal(630))
        refund_value = october["refunds_by_currency"][0]
        self.assertEqual(
            (refund_value["currency"], Decimal(refund_value["rate_to_cny"])),
            ("MXN", Decimal("0.40")),
        )
        self.balance(product, 5, 5)

        sale, version = tables["sales_order"], tables["sales_order_revision"]
        with self.engine.connect() as connection:
            frozen = {
                str(row.id): (str(row.currency_revision_id), row.currency)
                for row in connection.execute(
                    select(
                        sale.c.id, version.c.currency_revision_id, version.c.currency
                    )
                    .join(
                        version,
                        (version.c.order_id == sale.c.id)
                        & (version.c.revision_no == sale.c.applied_revision_no),
                    )
                    .where(sale.c.store_id == shop)
                )
            }
            self.assertEqual(
                frozen,
                {
                    original["order_id"]: (mxn["id"], "MXN"),
                    late["order_id"]: (mxn["id"], "MXN"),
                    fresh["order_id"]: (usd["id"], "USD"),
                },
            )
            log = tables["audit_log"]
            self.assertEqual(
                connection.scalar(
                    select(func.count())
                    .select_from(log)
                    .where(
                        log.c.entity_id == str(shop),
                        log.c.action == "store.currency.update",
                    )
                ),
                3,
            )

    def test_store_fx_folds_sales_and_refund_months_into_separate_report_versions(self):
        tables = Tables(self.engine)
        shop = self.seed_cny_store("FX-MONTH-SHOP")
        sibling = self.seed_cny_store("FX-MONTH-SIBLING")
        sale_month, refund_month = "2026-09", "2026-10"
        with self.engine.begin() as connection:
            connection.execute(
                tables["store_currency_revision"].insert(),
                [
                    {
                        "store_id": shop,
                        "revision": 2,
                        "currency": "MXN",
                        "effective_from": date(2026, 9, 1),
                        "recorded_by": 1,
                        "recorded_at": START,
                        "request_key": "month-fx-shop-mxn",
                    },
                    {
                        "store_id": shop,
                        "revision": 3,
                        "currency": "USD",
                        "effective_from": date(2026, 10, 1),
                        "recorded_by": 1,
                        "recorded_at": START,
                        "request_key": "month-fx-shop-usd",
                    },
                ],
            )
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission WHERE code=:code "
                    "ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                ),
                {"code": FX_SYNC},
            )

        report_permissions = (
            "reports.profit_loss.read",
            "expenses.payroll",
            "reports.profit_loss.confirm",
        )
        finance = self.cancellation_client(
            shop, costs=False, extra_permissions=(*report_permissions, FX_MANAGE)
        )
        other_finance = self.cancellation_client(
            sibling, costs=False, extra_permissions=report_permissions
        )
        rate_path = f"/api/v1/stores/{shop}/report-rates"
        report_path = "/api/v1/reports/store-profit-loss"

        def checked(client, method, path, *, body=None, **params):
            response = client.request(method, path, params=params, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def edit(month, mode, amount, expected, key):
            return checked(
                finance,
                "PUT",
                f"{rate_path}/{month}/MXN",
                body={
                    "mode": mode,
                    "manual_rate": amount,
                    "expected_revision": expected,
                    "request_key": key,
                    "note": "本地月汇率验收",
                },
            )

        def report(month, path="", *, client=finance, store=shop):
            return checked(
                client, "GET", report_path + path, month=month, store_id=store
            )

        def confirm(month, key, *, client=finance, store=shop):
            preview = report(month, "/confirmation", client=client, store=store)
            return checked(
                client,
                "POST",
                report_path + "/confirmation",
                month=month,
                store_id=store,
                body={
                    "request_key": key,
                    "preview_version": preview["preview_version"],
                },
            )

        with patch("fifo_app.fx_rates.utc_now", return_value=datetime(2026, 9, 25)):
            pending = checked(finance, "GET", f"{rate_path}/{sale_month}/MXN")
            self.assertEqual(
                (pending["status"], pending["revision"]), ("month_not_closed", 0)
            )
            initial = edit(sale_month, "manual", "0.37", 0, "month-fx-first-manual")
            self.assertTrue(initial["current"]["is_provisional"])
            self.assertEqual(
                Decimal(initial["current"]["rate_to_cny"]), Decimal("0.37")
            )
        self.assertEqual(
            finance.get(
                f"/api/v1/stores/{sibling}/report-rates/{sale_month}"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.request(
                "PUT",
                f"{rate_path}/{sale_month}/MXN",
                {
                    "mode": "manual",
                    "manual_rate": "0.9",
                    "expected_revision": 1,
                    "request_key": "fx-denied",
                },
            ),
            (403, {"code": "report_fx_permission_denied"}),
        )

        sku = "FX-MONTH-SKU"
        product = self.seed_product(sku, stores=(shop,))
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "FX-MONTH-RECEIPT",
                27,
                10,
                "20",
                received_at="2026-09-27T09:00:00+08:00",
            ),
        )
        payload = self.order(
            sku,
            "FX-MONTH-ORDER",
            28,
            3,
            store_id=shop,
            order_price="1000",
            paid_at="2026-09-28T10:00:00+08:00",
        )
        sale = self.success("POST", SYNC, payload)
        self.success("POST", SYNC, {**payload, "refund_state": "refunded"})
        refund_path = f"/api/v1/sales-orders/{sale['order_id']}/refunds"
        context = self.success("GET", refund_path)
        refund = self.success(
            "POST",
            refund_path,
            {
                "amount": "200",
                "refunded_on": "2026-10-06",
                "order_revision_no": context["order_revision_no"],
                "expected_refund_count": 0,
                "request_key": "month-fx-refund",
            },
        )
        self.assertEqual(
            (refund["currency"], refund["refund_month"]), ("MXN", refund_month)
        )
        self.balance(product, 7, 7)
        for selected_store, month in (
            (shop, sale_month),
            (shop, refund_month),
            (sibling, sale_month),
        ):
            self.zero_expenses(selected_store, month)

        self.assertIsNone(report(refund_month)["refunds_cny"])
        rows = checked(finance, "GET", f"{rate_path}/{refund_month}")
        self.assertEqual({row["currency"] for row in rows}, {"CNY", "MXN", "USD"})
        provider_calls = []

        def quote(request):
            currency = request.url.params["base"]
            provider_calls.append(currency)
            self.assertEqual(request.url.path, "/v1/2026-10-17..2026-10-31")
            self.assertEqual(request.url.params["symbols"], "CNY")
            if currency == "USD":
                checked(
                    finance,
                    "PUT",
                    f"{rate_path}/{refund_month}/USD",
                    body={
                        "mode": "manual",
                        "manual_rate": "7.25",
                        "expected_revision": 0,
                        "request_key": "month-fx-manual-during-fetch",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "base": currency,
                    "rates": {
                        "2026-10-16": {"CNY": "0.99"},
                        "2026-10-17": {"CNY": "0.39"},
                        "2026-10-30": {"CNY": "0.40" if currency == "MXN" else "7.10"},
                        "2026-10-31": {"CNY": "0"},
                        "2026-11-01": {"CNY": "0.41"},
                    },
                },
            )

        with httpx.Client(transport=httpx.MockTransport(quote)) as public_quotes:

            def run_quotes(today):
                return sync_month_rates(
                    self.engine,
                    tables,
                    public_quotes,
                    "fifo-test",
                    requested_month=date(2026, 10, 1),
                    today=today,
                )

            self.assertEqual(run_quotes(date(2026, 10, 30)).targets, 0)
            self.assertEqual(provider_calls, [])
            self.assertGreater(run_quotes(date(2026, 10, 31)).saved, 0)
            self.assertEqual(sorted(provider_calls), ["MXN", "USD"])
            self.assertEqual(run_quotes(date(2026, 11, 1)).saved, 0)

        automatic = checked(finance, "GET", f"{rate_path}/{refund_month}/MXN")
        self.assertEqual(
            (
                automatic["source"],
                automatic["quote_date"],
                Decimal(automatic["rate_to_cny"]),
            ),
            ("Frankfurter/ECB", "2026-10-30", Decimal("0.40")),
        )
        concurrent_manual = checked(finance, "GET", f"{rate_path}/{refund_month}/USD")
        self.assertEqual(
            (concurrent_manual["mode"], Decimal(concurrent_manual["rate_to_cny"])),
            ("manual", Decimal("7.25")),
        )
        september = confirm(sale_month, "fx-sale-confirmed-september")
        october = confirm(refund_month, "fx-refund-confirmed-october")
        other_first = confirm(
            sale_month,
            "fx-sibling-confirmed-september",
            client=other_finance,
            store=sibling,
        )
        self.assertEqual(Decimal(september["report"]["revenue_cny"]), Decimal(370))
        self.assertEqual(
            Decimal(september["report"]["net_sales_cost_cny"]), Decimal(60)
        )
        self.assertEqual(Decimal(october["report"]["revenue_cny"]), Decimal(0))
        self.assertEqual(Decimal(october["report"]["refunds_cny"]), Decimal(80))
        self.assertEqual(
            october["report"]["refunds_by_currency"][0]["rate_quote_date"], "2026-10-30"
        )

        correction = edit(sale_month, "manual", "0.38", 1, "month-fx-sale-corrected")
        self.assertEqual(correction["saved_revision"], 2)
        self.assertTrue(
            edit(sale_month, "manual", "0.38", 1, "month-fx-sale-corrected")[
                "duplicate"
            ]
        )
        self.assertEqual(report(refund_month), october["report"])
        self.assertEqual(
            report(refund_month, "/versions")["items"], [october["version"]]
        )
        self.assertEqual(
            report(sale_month, "/versions", client=other_finance, store=sibling)[
                "items"
            ],
            [other_first["version"]],
        )
        updated, first = report(sale_month, "/versions")["items"]
        self.assertEqual(
            (updated["version_no"], updated["reason_code"], first),
            (2, "store_fx", september["version"]),
        )
        self.assertEqual(
            report(sale_month, f"/versions/{first['revision_id']}")["report"],
            september["report"],
        )
        self.assertEqual(
            Decimal(
                report(sale_month, f"/versions/{updated['revision_id']}")["report"][
                    "revenue_cny"
                ]
            ),
            Decimal(380),
        )
        self.assertEqual(
            Decimal(self.product_margin(shop, sale_month)["items"][0]["revenue_cny"]),
            Decimal(380),
        )
        self.assertEqual(
            Decimal(self.product_margin(shop, refund_month)["items"][0]["refunds_cny"]),
            Decimal(80),
        )
        periods = self.success(
            "GET", f"/api/v1/reports/product-margin/statement?store_id={shop}&month={refund_month}"
        )
        self.assertEqual(
            [Decimal(periods["totals"][key]["revenue"]) for key in ("current", "previous", "year_to_date")],
            [Decimal(-80), Decimal(380), Decimal(300)],
        )
        checked(
            finance,
            "PUT",
            f"{rate_path}/{sale_month}/MXN",
            body={
                "mode": "manual",
                "manual_rate": "0.38",
                "expected_revision": 2,
                "request_key": "month-fx-note-only",
                "note": "补充凭证说明",
            },
        )
        self.assertEqual(report(sale_month, "/versions")["items"], [updated, first])

        override = edit(
            refund_month,
            "manual",
            "0.42",
            automatic["revision"],
            "month-fx-refund-override",
        )
        self.assertEqual(Decimal(report(refund_month)["refunds_cny"]), Decimal(84))
        restored = edit(
            refund_month,
            "auto",
            None,
            override["saved_revision"],
            "month-fx-restore-auto",
        )
        self.assertEqual(restored["current"]["quote_date"], "2026-10-30")
        self.assertEqual(Decimal(report(refund_month)["refunds_cny"]), Decimal(80))
        self.assertEqual(
            [item["version_no"] for item in report(refund_month, "/versions")["items"]],
            [3, 2, 1],
        )
        self.assertEqual(report(sale_month, "/versions")["items"], [updated, first])
        self.balance(product, 7, 7)

    def test_live_financial_attachment_keeps_template_and_report_scope(self) -> None:
        primary, second, hidden = (
            self.seed_cny_store(key)
            for key in ("attach-allowed-a", "attach-allowed-b", "attach-hidden")
        )
        product = self.seed_product("ATTACH-SKU", stores=(primary, second, hidden))
        self.success("POST", RECEIPTS, self.receipt(
            product, "ATTACH-LOT", primary, 10, "5", received_at="2026-01-15T08:00:00+08:00"
        ))
        for shop, key, paid, revenue in (
            (primary, "ATTACH-PREVIOUS", "2026-02-25T18:00:00+08:00", "20"),
            (primary, "ATTACH-CURRENT", "2026-03-01T00:00:00+08:00", "30"),
            (second, "ATTACH-SECOND", "2026-03-12T12:00:00+08:00", "40"),
            (hidden, "ATTACH-HIDDEN", "2026-03-10T12:00:00+08:00", "900"),
        ):
            order = self.order("ATTACH-SKU", key, 1, 1, store_id=shop)
            order.update(paid_at=paid, order_price=revenue)
            self.assertEqual(self.success("POST", SYNC, order)["stock_state"], "posted")

        perms = {
            "reports.profit_loss.read", "expenses.payroll", "reports.profit_loss.export",
            "reports.product_margin.read", "reports.impairment.read",
        }
        browser = self.workspace_browser(
            "attachment-multi",
            [(perms, (primary, second)), (
                {"inventory.read", "inventory.cost.read", "reports.impairment.company.read"}, ()
            )],
        )
        params = {"month": "2026-03", "store_id": primary}
        report = browser.get("/api/v1/reports/store-profit-loss/statement", params=params)
        self.assertEqual(report.status_code, 200, report.text)
        values = report.json()["amounts"]["net_revenue_cny"]
        self.assertEqual([Decimal(values[key]) for key in ("current", "previous", "year_to_date")], [30, 20, 50])
        january = browser.get(
            "/api/v1/reports/store-profit-loss/statement", params={**params, "month": "2026-01"}
        )
        self.assertEqual(january.status_code, 200, january.text)
        self.assertEqual(january.json()["previous_month"], "2025-12")
        january_values = january.json()["amounts"]["net_revenue_cny"]
        self.assertEqual(january_values["current"], january_values["year_to_date"])
        margin = browser.get("/api/v1/reports/product-margin/statement", params={"month": "2026-03"})
        self.assertEqual(margin.status_code, 200, margin.text)
        item = next(line for line in margin.json()["items"] if line["local_sku"] == "ATTACH-SKU")
        self.assertEqual(Decimal(item["year_to_date"]["revenue"]), 90)

        path = "/api/v1/reports/financial-attachments/export"
        result = browser.get(path, params={**params, "report_date": "2026-03-15"})
        self.assertEqual(result.status_code, 200, result.text[:800] if result.is_error else "")
        self.assertEqual(
            result.headers["content-disposition"],
            'attachment; filename="financial_attachments_20260315.xlsx"',
        )
        book = load_workbook(BytesIO(result.content), data_only=True)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, [
            "07-存货跌价准备明细表", "09-店铺损益表", "10-各店铺损益汇总表",
            "12-各产品线毛利分析表", "07-存货SKU汇总表",
        ])
        for sheet in book:
            self.assertEqual(sheet.freeze_panes, "B2")
            self.assertEqual(sheet.print_title_rows, "$1:$1")
            self.assertEqual(sheet.page_setup.orientation, "landscape")
        stock, one_shop, stores, products, stock_sku = book.worksheets
        self.assertEqual((stock.max_column, stock_sku.max_column), (25, 21))
        line = next(row for row in stock.values if row[1] == "ATTACH-SKU")
        self.assertEqual((line[6], line[8], line[10], line[12], line[15], line[16]), (10, 4, 6, 30, 30, -15))
        stock_report = browser.get("/api/v1/reports/impairment", params={
            "month": "2026-03", "scope": "all", "by_batch": True, "valuations": True, "search": "ATTACH-SKU",
        })
        self.assertEqual(stock_report.status_code, 200, stock_report.text)
        [batch] = stock_report.json()["items"]
        self.assertEqual(batch["local_sku"], "ATTACH-SKU")
        self.assertEqual(
            (Decimal(batch["remaining_cost_cny"]), Decimal(batch["book_value_cny"])), (30, 30)
        )
        self.assertEqual([cell.value for cell in one_shop[1]], ["项目", "本月金额", "上月金额", "本年累计", "备注"])
        self.assertEqual([cell.value for cell in one_shop[2][1:4]], [30, 20, 50])
        self.assertIsNone(next(row for row in one_shop.values if row[0] == "三、净利润")[1])
        self.assertEqual([cell.value for cell in stores[1]], ["项目", "attach-allowed-a", "attach-allowed-b", "合计", "占比"])
        self.assertEqual([cell.value for cell in stores[2][1:4]], [30, 40, 70])
        line = next(row for row in products.values if "ATTACH-SKU" in str(row[0]))
        self.assertEqual((line[1], line[2], line[3], line[8]), (2, 70, 10, 90))
        self.assertEqual(browser.get(path, params={**params, "store_id": hidden}).status_code, 403)
        self.assertEqual(browser.get(path, params={**params, "report_date": "9999-01-01"}).status_code, 422)

        single = self.workspace_browser("attachment-single", [(perms, (primary,))])
        scoped_summary = single.get("/api/v1/reports/store-profit-loss/summary", params={"month": "2026-03"})
        self.assertEqual(scoped_summary.status_code, 200, scoped_summary.text)
        self.assertIsNone(scoped_summary.json()["unallocated_impairment_cny"])
        allowed = single.get(path, params=params)
        self.assertEqual(allowed.status_code, 200, allowed.text[:800] if allowed.is_error else "")
        single_book = load_workbook(BytesIO(allowed.content), data_only=True)
        self.addCleanup(single_book.close)
        self.assertEqual(single_book.sheetnames, [name for name in book.sheetnames if name != stores.title])
        scoped = single.get("/api/v1/reports/impairment", params={
            "month": "2026-03", "scope": "store", "store_id": primary, "valuations": True,
        })
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertTrue(all(item["remaining_cost_cny"] is None for item in scoped.json()["items"]))
        row = next(row for row in single_book["12-各产品线毛利分析表"].values if "ATTACH-SKU" in str(row[0]))
        self.assertEqual((row[2], row[8]), (30, 50))

    def test_financial_attachments_reconcile_unallocated_refunds_and_actual_stock(self) -> None:
        shops = tuple(self.seed_cny_store(f"review-finance-{index}") for index in range(9))
        shop = shops[0]
        product = self.seed_product("REVIEW-SHORT", stores=(shop,))
        second = self.seed_product("REVIEW-PAGE", stores=(shop,))
        self.success("POST", RECEIPTS, self.receipt(
            product, "REVIEW-AVAILABLE", 1, 1, "11", received_at="2026-03-03T08:00:00+08:00"
        ))
        order = self.success("POST", SYNC, self.order(
            "REVIEW-SHORT", "REVIEW-SHORT-ORDER", 1, 3, store_id=shop,
            paid_at="2026-03-07T09:00:00+08:00", order_price="90",
        ))
        self.assertEqual(self.costs(order)["unmatched_qty"], 2)
        self.success("POST", RECEIPTS, self.receipt(
            product, "REVIEW-LATE", 1, 2, "11", received_at="2026-04-01T00:05:00+08:00"
        ))
        self.success("POST", RECEIPTS, self.receipt(
            second, "REVIEW-PAGE-LOT", 1, 1, "5", received_at="2026-04-02T08:00:00+08:00"
        ))
        self.success("POST", SYNC, self.order(
            "REVIEW-PAGE", "REVIEW-PAGE-ORDER", 1, 1, store_id=shop,
            paid_at="2026-04-03T09:00:00+08:00", order_price="20",
        ))
        reference = self.success("POST", SYNC, self.order(
            "HISTORICAL", "REVIEW-REFUND-REFERENCE", 1, 1, store_id=shop,
            paid_at="2026-01-01T00:01:00+08:00", order_price="100", refund_state="refunded", lines=[],
        ))
        path = f"/api/v1/sales-orders/{reference['order_id']}/refunds"
        for day, amount in (("2026-02-13", "5"), ("2026-03-13", "40")):
            context = self.success("GET", path)
            self.assertEqual(context["order_scope"], "refund_reference")
            self.success("POST", path, {
                "amount": amount,
                "refunded_on": day,
                "order_revision_no": context["order_revision_no"],
                "expected_refund_count": context["expected_refund_count"],
                "request_key": f"review-refund-{day}",
            })

        with self.engine.begin() as connection:
            connection.execute(app.state.tables["inventory_batch"].insert().values(
                product_id=product, batch_no="REVIEW-VOID", receipt_type="purchase",
                received_at=datetime(2026, 3, 1), created_at=datetime(2026, 3, 1),
                quantity=4, remaining_qty=0, purchase_price=Decimal(25), unit_cost=Decimal(25),
                currency="CNY", voided_at=datetime(2026, 3, 2), remaining_cost=Decimal(0),
            ))
        browser = self.workspace_browser("review-finance-attachment", [
            ({
                "reports.profit_loss.read", "reports.profit_loss.export", "expenses.payroll",
                "reports.product_margin.read", IMPAIRMENT_READ,
            }, shops),
            ({IMPAIRMENT_COMPANY_READ, "inventory.read", "inventory.cost.read"}, ()),
        ])
        params = {"month": "2026-03", "store_id": shop}
        comparison = "/api/v1/reports/product-margin/statement"
        report = browser.get(comparison, params=params)
        self.assertEqual(report.status_code, 200, report.text)
        march = report.json()
        [line] = march["items"]
        self.assertEqual((line["current"]["sales"], line["current"]["shipped"]), (3, 1))
        refund = march["unallocated_refunds"]
        self.assertEqual(
            [Decimal(refund[key]["revenue"]) for key in ("current", "previous", "year_to_date")],
            [Decimal(-40), Decimal(-5), Decimal(-45)],
        )
        self.assertEqual(Decimal(march["totals"]["current"]["revenue"]), 50)
        self.assertEqual(Decimal(march["totals"]["year_to_date"]["revenue"]), 45)
        following = browser.get(comparison, params={**params, "month": "2026-04"})
        self.assertEqual(following.status_code, 200, following.text)
        first_product = next(item for item in following.json()["items"] if item["local_sku"] == "REVIEW-SHORT")
        self.assertEqual(
            [first_product[key]["shipped"] for key in ("current", "previous", "year_to_date")], [2, 1, 3]
        )

        receipt = browser.get(
            "/api/v1/reports/financial-attachments/export", params={**params, "report_date": "2026-03-31"}
        )
        self.assertEqual(receipt.status_code, 200, receipt.text[:900] if receipt.is_error else "")
        book = load_workbook(BytesIO(receipt.content), data_only=True)
        self.addCleanup(book.close)
        stock, profit, _, margin, skus = book.worksheets
        self.assertEqual(margin["B1"].value, "本月出库数量")
        details = list(stock.values)
        voided = next(row for row in details if row[18] == "已作废" and row[1] == "REVIEW-SHORT")
        self.assertEqual((voided[6], voided[7]), (4, 100))
        total_row = next(index for index, row in enumerate(details) if row[0] == "合计")
        for column in (6, 7):
            effective = [row[column] for row in details[1:total_row] if row[18] != "已作废"]
            self.assertEqual(details[total_row][column], None if None in effective else sum(effective))
        sku = next(row for row in skus.values if row[1] == "REVIEW-SHORT")
        self.assertEqual((sku[3], sku[4], sku[5]), (1, 1, 11))
        self.assertEqual(profit["B2"].value, 50)
        sku_margin = next(row for row in margin.values if str(row[0]).startswith("REVIEW-SHORT"))
        refund_margin = next(row for row in margin.values if row[0] == "未归属退款")
        self.assertEqual((sku_margin[1], sku_margin[2]), (1, 90))
        self.assertEqual((refund_margin[1], refund_margin[2], refund_margin[8]), (0, -40, -45))
        self.assertEqual(next(row for row in margin.values if row[0] == "合计")[2], 50)

        queries = []

        def record_statement(conn, cursor, statement, parameters, context, executemany):
            queries.append(1)

        event.listen(app.state.engine, "before_cursor_execute", record_statement)
        try:
            first = browser.get(comparison, params={"month": "2026-12", "limit": 1})
            self.assertEqual(first.status_code, 200, first.text)
            first_page = first.json()
            cursor = first_page["next_after_product_id"]
            self.assertEqual(cursor, str(product))
            self.assertLessEqual(len(queries), 24, "first page must read all stores and months in batches")
            queries.clear()
            later = browser.get(comparison, params={
                "month": "2026-12", "limit": 1, "after_product_id": cursor,
            })
            self.assertEqual(later.status_code, 200, later.text)
            next_page = later.json()
            self.assertEqual(next_page["items"][0]["product_id"], str(second))
            self.assertEqual(next_page["totals"], first_page["totals"])
            self.assertLessEqual(len(queries), 24, "next page must not requery each store and month")
        finally:
            event.remove(app.state.engine, "before_cursor_execute", record_statement)

    def test_store_profit_loss_jingzhi_fifo_oa_and_latest_clear(self) -> None:
        month = "2026-06"
        product = self.seed_product("PL-SKU")
        for batch, quantity, price, received, fees in (
            (
                "PL-B01",
                3,
                "10",
                "2026-05-29T09:00:00+08:00",
                {"shipping_cost": "6", "other_cost": "3"},
            ),
            ("PL-B02", 5, "20", "2026-05-31T09:00:00+08:00", {"shipping_cost": "5"}),
        ):
            item = self.receipt(product, batch, 1, quantity, price, **fees)
            self.success("POST", RECEIPTS, {**item, "received_at": received})
        tables = Tables(self.engine)
        jingzhi = JingzhiSettings(
            "local-report-token", account="report-jingzhi", history_days=0
        )
        headers = {
            "PL-A": ("shop-a", "2026-06-01 00:00:00", 300, [2, 3]),
            "PL-B": ("shop-b", "2026-06-01 10:00:00", 600, [1]),
        }

        def jingzhi_reply(request):
            data = json.loads(request.content)
            if request.url.path.endswith("/order/page"):
                rows = [
                    {
                        "orderNo": key,
                        "shopOrderNo": f"PLATFORM-{key}",
                        "shopSource": "demo",
                        "payTime": payment,
                        "orderPrice": price,
                        "labelRefund": 0,
                        "goodsNumber": sum(counts),
                        "modifyTime": "2026-06-02 12:00:00",
                    }
                    for key, (_, payment, price, counts) in headers.items()
                ]
                result = {"total": len(rows), "records": rows}
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                key = data["orderNo"]
                shop, _, _, counts = headers[key]
                result = [
                    {
                        "orderNo": key,
                        "shopOrderNo": f"PLATFORM-{key}",
                        "shopSource": "demo",
                        "shopUid": shop,
                        "goodsNo": str(index),
                        "skuCode": "PL-SKU",
                        "goodsCount": count,
                        "labelRefund": 0,
                    }
                    for index, count in enumerate(counts, start=1)
                ]
            return httpx.Response(
                200, json={"success": True, "code": 0, "data": result}
            )

        with JingzhiClient(
            jingzhi, transport=httpx.MockTransport(jingzhi_reply)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, jingzhi, "fifo-test")
            window = (datetime(2026, 5, 31, 16), datetime(2026, 6, 1, 15, 59, 59))
            first = worker.run("orders", window)
            self.assertEqual((first.applied_count, first.error), (2, None))
            duplicate = worker.run("orders", window)
            self.assertEqual(
                (duplicate.applied_count, duplicate.outcomes["duplicate"]), (0, 2)
            )

        # At local midnight this sale belongs to July, although the UTC date is in June.
        after_cutoff = self.order("PL-SKU", "PL-NEXT", 1, 1)
        after_cutoff["paid_at"] = "2026-07-01T00:00:00+08:00"
        after_cutoff["order_price"] = "900"
        self.success("POST", SYNC, after_cutoff)
        self.assertEqual(
            Decimal(self.profit_loss(1, "2026-07")["revenue_cny"]), Decimal(900)
        )

        corp = (
            OaSettings.load().corp_id
            if os.environ.get("FIFO_TEST_OA_LIVE") == "1"
            else "oa-fixture"
        )
        settings = OaSettings(
            "https://oa.test/api/v1/reporting/operating-expenses", corp, "r" * 32
        )
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO oa_store_mapping(corp_id,department_name,store_id,valid_from)"
                    " VALUES (:corp,'损益报表甲部',1,'2026-06-01')"
                ),
                {"corp": corp},
            )
        office = "60"

        def oa_reply(request):
            self.assertEqual(request.url.params["includePayroll"], "1")
            rows = [
                {
                    "expenseType": kind,
                    "month": month,
                    "amount": amount,
                    "departmentName": department,
                    "currency": "CNY",
                    "approvalCount": 1,
                }
                for kind, amount, department in (
                    ("office_space", office, None),
                    ("china_salary", "12", "损益报表甲部"),
                    ("individual_income_tax", "3", "损益报表甲部"),
                    ("employer_contributions", "5", "损益报表甲部"),
                    ("shared_admin", "30", "损益报表甲部"),
                )
            ]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "corpId": corp,
                    "startMonth": month,
                    "endMonth": month,
                    "data": rows,
                    "warnings": [],
                },
            )

        transport = httpx.MockTransport(oa_reply)
        sync_operating_expenses(
            self.engine,
            tables,
            settings,
            "fifo-test",
            month,
            month,
            office_stores=(1, 2),
            office_reason="当月两家验收店",
            transport=transport,
        )
        before = self.profit_loss(1, month)
        self.assertEqual(before["posted_order_count"], 1)
        self.assertEqual(before["status"], "calculated")
        fields = (
            "revenue_cny",
            "fifo_sales_cost_cny",
            "gross_profit_cny",
            "operating_expenses_cny",
            "operating_profit_cny",
        )
        self.assertEqual(
            [Decimal(before[name]) for name in fields],
            list(map(Decimal, (300, 81, 219, 80, 139))),
        )
        no_rate = self.profit_loss(2, month)
        self.assertIsNone(no_rate["revenue_cny"])
        self.assertIsNone(no_rate["operating_profit_cny"])
        self.assertIn("sale_fx_pending", no_rate["issues"])
        self.assertEqual(
            Decimal(no_rate["revenue_by_currency"][0]["known_original_amount"]),
            Decimal(600),
        )
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO store_fx_revision(store_id,period_id,currency,revision,mode,rate_to_cny,operator_id,"
                    " recorded_at,request_key)"
                    " SELECT 2,id,'MXN',1,'manual',0.4,1,'2026-06-25','pl-mxn-rate' FROM report_period"
                    " WHERE entity_id=1 AND report_month='2026-06-01'"
                )
            )
        other_before = self.profit_loss(2, month)
        self.assertEqual(Decimal(other_before["revenue_cny"]), Decimal(240))
        self.assertEqual(Decimal(other_before["fifo_sales_cost_cny"]), Decimal(21))

        self.edit_expense(
            1, month, "office_space", "override", "pl-office-override", "50"
        )
        covered = self.profit_loss(1, month)
        self.assertEqual(
            [Decimal(covered[name]) for name in fields],
            list(map(Decimal, (300, 81, 219, 100, 119))),
        )
        self.assertEqual(other_before, self.profit_loss(2, month))
        self.edit_expense(1, month, "office_space", "clear", "pl-office-clear-original")
        first_clear = self.profit_loss(1, month)
        self.assertEqual(Decimal(first_clear["operating_profit_cny"]), Decimal(139))
        self.edit_expense(
            1, month, "office_space", "override", "pl-office-override-again", "50"
        )
        office = "80"
        sync_operating_expenses(
            self.engine,
            tables,
            settings,
            "fifo-test",
            month,
            month,
            transport=transport,
        )
        refreshed = self.profit_loss(1, month)
        self.assertEqual(Decimal(refreshed["operating_profit_cny"]), Decimal(119))
        office_detail = next(
            item
            for item in refreshed["expense_items"]
            if item["category"] == "office_space"
        )
        self.assertEqual(
            (
                Decimal(office_detail["oa_amount"]),
                Decimal(office_detail["effective_amount"]),
            ),
            (Decimal(40), Decimal(50)),
        )
        self.edit_expense(1, month, "office_space", "clear", "pl-office-clear")
        restored = self.profit_loss(1, month)
        self.assertEqual(
            [Decimal(restored[name]) for name in fields],
            list(map(Decimal, (300, 81, 219, 90, 129))),
        )
        print(
            f"\nMONTHLY P&L {month} revenue={restored['revenue_cny']} fifo={restored['fifo_sales_cost_cny']} "
            f"gross={restored['gross_profit_cny']} initial_expenses={before['operating_expenses_cny']} "
            f"initial_profit={before['operating_profit_cny']} override_profit={covered['operating_profit_cny']} "
            f"first_clear_profit={first_clear['operating_profit_cny']} "
            f"latest_expenses={restored['operating_expenses_cny']} cleared_profit={restored['operating_profit_cny']}",
            flush=True,
        )

    def test_store_profit_loss_flags_pending_sales_and_cost(self) -> None:
        product = self.seed_product("PL-SHORT")
        month = "2026-05"
        order = self.order("PL-SHORT", "PL-SHORT-A", 1, 2)
        order["paid_at"] = month + "-01T09:00:00+08:00"
        order["order_price"] = "0"
        result = self.success("POST", SYNC, order)
        no_cost = self.profit_loss(1, month)
        self.assertEqual(result["stock_state"], "posted")
        self.assertEqual(Decimal(no_cost["revenue_cny"]), Decimal(0))
        self.assertIsNone(no_cost["fifo_sales_cost_cny"])
        self.assertIsNone(no_cost["operating_profit_cny"])
        self.assertIn("sales_cost_pending", no_cost["issues"])
        earlier = self.receipt(product, "PL-SHORT-EARLIER", 1, 1, "8")
        self.success(
            "POST", RECEIPTS, {**earlier, "received_at": "2026-04-30T09:00:00+08:00"}
        )
        estimated = self.profit_loss(1, month)
        self.assertEqual(
            (
                Decimal(estimated["actual_fifo_cost_cny"]),
                Decimal(estimated["estimated_fifo_cost_cny"]),
            ),
            (Decimal(8), Decimal(8)),
        )
        self.assertIn("sales_cost_estimated", estimated["issues"])
        pending = self.order("PL-NO-MAPPING", "PL-NO-MAPPING", 2, 1)
        pending["paid_at"] = month + "-02T09:00:00+08:00"
        self.success("POST", SYNC, pending)
        receipt = self.receipt(product, "PL-SHORT-LATER", 1, 1, "9")
        self.success(
            "POST", RECEIPTS, {**receipt, "received_at": "2026-06-05T09:00:00+08:00"}
        )
        after = self.profit_loss(1, month)
        self.assertEqual(
            (Decimal(after["fifo_sales_cost_cny"]), Decimal(after["gross_profit_cny"])),
            (Decimal(17), Decimal(-17)),
        )
        self.assertEqual(after["pending_order_count"], 1)
        self.assertIn("sales_pending_review", after["issues"])
        self.assertIn("oa_expenses_pending", after["issues"])
        self.assertIsNone(after["operating_profit_cny"])
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            actor = connection.execute(
                text(
                    "INSERT INTO app_user(login_name,display_name,status,locale)"
                    " VALUES ('report-viewer','报表查看','active','zh-CN')"
                )
            ).lastrowid
            role = connection.execute(
                text(
                    "INSERT INTO role(code,name,status) VALUES ('report-viewer','查看','active')"
                )
            ).lastrowid
            grant = text(
                "INSERT INTO role_permission(role_id,permission_id) VALUES (:role,:permission)"
            )
            connection.execute(grant, {"role": role, "permission": 5})
            link = connection.execute(
                text(
                    "INSERT INTO user_role(user_id,role_id,store_scope) VALUES (:actor,:role,'selected')"
                ),
                {"actor": actor, "role": role},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO user_role_store(user_role_id,store_id) VALUES (:link,1)"
                ),
                {"link": link},
            )
            with self.assertRaisesRegex(BusinessError, "report_permission_denied"):
                read_profit_loss(connection, tables, actor, 1, month)
            connection.execute(grant, {"role": role, "permission": 3})
            self.assertEqual(
                read_profit_loss(
                    connection, tables, actor, 1, month
                ).posted_order_count,
                1,
            )
            with self.assertRaisesRegex(BusinessError, "report_permission_denied"):
                read_profit_loss(connection, tables, actor, 2, month)

    def edit_expense(
        self, store: int, month: str, category: str, action: str, key: str, amount=None
    ) -> dict:
        item = self.expense_at(store, month, category)
        return self.success(
            "PUT",
            f"/api/v1/stores/{store}/expenses/{month}/{category}",
            {
                "action": action,
                "revision": item["revision"],
                "oa_revision": item["oa_revision"],
                "amount": amount,
                "request_key": key,
                "reason": "本地联调核对",
            },
        )

    def test_oa_expense_months_shares_revisions_and_override(self) -> None:
        live = os.environ.get("FIFO_TEST_OA_LIVE") == "1"
        corp = OaSettings.load().corp_id if live else "oa-fixture"
        settings = OaSettings(
            "https://oa.test/api/v1/reporting/operating-expenses", corp, "t" * 32
        )
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO oa_store_mapping(corp_id,department_name,store_id,valid_from,valid_to)"
                    " VALUES (:corp,'部门甲',1,'2026-10-01','2026-11-01'),"
                    " (:corp,'部门甲',2,'2026-11-01',NULL),(:corp,'部门乙',2,'2026-10-01',NULL)"
                ),
                {"corp": corp},
            )
        october, november = "2026-10", "2026-11"
        office_amount = "100.01"
        duplicate = False

        def row(kind, month, amount, dept=None):
            return {
                "expenseType": kind,
                "month": month,
                "departmentName": dept,
                "amount": amount,
                "currency": "CNY",
                "approvalCount": 1,
            }

        def upstream(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/reporting/operating-expenses")
            self.assertTrue(
                request.headers["authorization"] == "Bearer " + settings.token
            )
            params = dict(request.url.params)
            from_month, to_month = params.pop("startMonth"), params.pop("endMonth")
            self.assertTrue(october <= from_month <= to_month <= november)
            self.assertEqual(params, {"corpId": corp, "includePayroll": "1"})
            rows = [
                row("office_space", october, office_amount),
                row("office_space", november, "60.00"),
                row("china_salary", october, "10", "部门甲"),
                row("individual_income_tax", october, "3", "部门甲"),
                row("employer_contributions", october, "7", "部门甲"),
                row("shared_admin", october, "600", "部门甲"),
                row("shared_admin", october, "600", "部门乙"),
                row("individual_income_tax", november, "15", "部门甲"),
                row("shared_admin", november, "99", "未配置部门"),
            ]
            rows = [item for item in rows if from_month <= item["month"] <= to_month]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "corpId": corp,
                    "startMonth": from_month,
                    "endMonth": to_month,
                    "data": rows + ([rows[0]] if duplicate else []),
                    "warnings": [
                        {
                            "code": "PAYROLL_DETAIL_UNRESOLVED",
                            "expenseType": "employer_contributions",
                            "month": november,
                            "departmentNames": ["部门甲"],
                            "processInstanceId": "fixture",
                        }
                    ]
                    if to_month == november
                    else [],
                },
            )

        transport = httpx.MockTransport(upstream)

        def pull(start=october, end=november, stores=None):
            return sync_operating_expenses(
                self.engine,
                tables,
                settings,
                "fifo-test",
                start,
                end,
                office_stores=stores,
                office_reason="核对当月场地承担名单" if stores else None,
                transport=transport,
            )

        initial = pull()
        self.assertEqual(
            [(item.month.isoformat()[:7], item.rows) for item in initial],
            [(october, 6), (november, 3)],
        )
        missing_roster = self.expense_at(1, october, "office_space")
        self.assertEqual(
            (missing_roster["oa_amount"], missing_roster["sync_state"]),
            (None, "review"),
        )
        self.assertEqual(pull(october, october, (2, 1, 2))[0].outcome, "published")
        self.assertEqual([item.outcome for item in pull()], ["unchanged", "unchanged"])
        self.assertEqual(
            Decimal(self.expense_at(1, october, "payroll")["oa_amount"]), Decimal(20)
        )
        self.assertIsNone(self.expense_at(1, november, "payroll")["oa_amount"])
        payroll = self.expense_at(2, november, "payroll")
        self.assertEqual(
            (Decimal(payroll["oa_amount"]), payroll["sync_state"]),
            (Decimal(15), "review"),
        )
        self.assertEqual(
            [
                Decimal(self.expense_at(store, october, "shared_admin")["oa_amount"])
                for store in (1, 2)
            ],
            [Decimal(600), Decimal(600)],
        )
        self.assertEqual(
            self.expense_at(1, november, "shared_admin")["sync_state"], "review"
        )
        self.assertIsNone(self.expense_at(1, november, "shared_admin")["oa_amount"])
        original = self.expense_at(1, october, "office_space")
        other = self.expense_at(2, october, "office_space")
        self.assertEqual(
            (Decimal(original["oa_amount"]), Decimal(other["oa_amount"])),
            (Decimal("50.01"), Decimal(50)),
        )
        write_path = f"/api/v1/stores/1/expenses/{october}/office_space"
        edit = {
            "action": "override",
            "amount": "12.34",
            "revision": 0,
            "oa_revision": original["oa_revision"],
            "request_key": "oa-test-override",
            "reason": "调账验收",
        }
        saved = self.success("PUT", write_path, edit)
        self.assertEqual(
            Decimal(saved["current"]["effective_amount"]), Decimal("12.34")
        )
        self.assertTrue(self.success("PUT", write_path, edit)["duplicate"])
        self.assertEqual(
            self.request("PUT", write_path, {**edit, "amount": "11"})[1]["code"],
            "expense_request_conflict",
        )
        self.assertEqual(self.expense_at(2, october, "office_space"), other)
        with self.engine.begin() as connection:
            new_store = connection.execute(
                text(
                    "INSERT INTO store(entity_id,platform,external_store_id,name)"
                    " VALUES (1,'demo','office-later','后开样例店')"
                )
            ).lastrowid
        office_amount = "100.03"
        self.assertEqual([item.outcome for item in pull()], ["published", "unchanged"])
        current = self.expense_at(1, october, "office_space")
        self.assertEqual(
            (Decimal(current["oa_amount"]), Decimal(current["effective_amount"])),
            (Decimal("50.02"), Decimal("12.34")),
        )
        self.assertIsNone(
            self.expense_at(new_store, october, "office_space")["oa_amount"]
        )
        before_clear_other = self.expense_at(2, october, "office_space")
        stale = self.request(
            "PUT",
            write_path,
            {
                "action": "clear",
                "revision": 1,
                "oa_revision": original["oa_revision"],
                "request_key": "oa-test-outdated",
                "reason": "复核旧版本",
            },
        )
        self.assertEqual(stale, (409, {"code": "expense_version_conflict"}))
        restored = self.edit_expense(
            1, october, "office_space", "clear", "oa-test-clear"
        )["current"]
        self.assertEqual(
            (
                Decimal(restored["effective_amount"]),
                restored["effective_source"],
                restored["manual_amount"],
            ),
            (Decimal("50.02"), "oa", None),
        )
        self.assertEqual(
            self.expense_at(2, october, "office_space"), before_clear_other
        )
        zero = self.edit_expense(
            1, october, "office_space", "override", "oa-test-zero", "0"
        )["current"]
        self.assertEqual(
            (Decimal(zero["effective_amount"]), zero["effective_source"]),
            (Decimal(0), "override"),
        )
        self.edit_expense(1, october, "office_space", "clear", "oa-test-clear-zero")
        duplicate = True
        with self.assertRaisesRegex(BusinessError, "oa_response_invalid"):
            pull()
        stale_value = self.expense_at(1, october, "office_space")
        self.assertEqual(
            (Decimal(stale_value["effective_amount"]), stale_value["sync_state"]),
            (Decimal("50.02"), "stale"),
        )
        duplicate = False
        refreshed = pull()
        self.assertEqual(
            (refreshed[0].outcome, refreshed[0].revision),
            ("unchanged", stale_value["oa_revision"]),
        )
        self.assertEqual(
            self.expense_at(1, october, "office_space")["sync_state"], "current"
        )
        with self.engine.begin() as connection:
            actor = connection.execute(
                text(
                    "INSERT INTO app_user(login_name, display_name, status, locale)"
                    " VALUES ('expense-viewer','费用查看','active','zh-CN')"
                )
            ).lastrowid
            role = connection.execute(
                text(
                    "INSERT INTO role(code,name,status) VALUES ('expense-viewer','查看','active')"
                )
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) VALUES (:role,1)"
                ),
                {"role": role},
            )
            assignment = connection.execute(
                text(
                    "INSERT INTO user_role(user_id,role_id,store_scope) VALUES (:actor,:role,'selected')"
                ),
                {"actor": actor, "role": role},
            ).lastrowid
            connection.execute(
                text(
                    "INSERT INTO user_role_store(user_role_id,store_id) VALUES (:link,1)"
                ),
                {"link": assignment},
            )
            visible = read_store_expenses(connection, tables, actor, 1, october)
            self.assertEqual(
                {item.category for item in visible.items},
                {"office_space", "shared_admin"},
            )
            with self.assertRaisesRegex(BusinessError, "expense_permission_denied"):
                read_store_expenses(connection, tables, actor, 2, october)

    def test_oa_postgres_retains_effective_version_when_details_are_incomplete(
        self,
    ) -> None:
        corp = (
            OaSettings.load().corp_id
            if os.environ.get("FIFO_TEST_OA_LIVE") == "1"
            else "oa-fixture"
        )
        settings = OaPostgresSettings(
            "archive.test", 5432, "oa", "readonly", "fixture", corp
        )
        tables = Tables(self.engine)
        february, march = "2027-02", "2027-03"
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO oa_store_mapping(corp_id,department_name,store_id,valid_from)"
                    " VALUES (:corp,'复核样例甲',1,'2027-01-01'),(:corp,'复核样例乙',2,'2027-01-01')"
                ),
                {"corp": corp},
            )

        def row(kind, month, dept, amount):
            return {
                "expenseType": kind,
                "month": month,
                "departmentName": dept,
                "amount": amount,
                "currency": "CNY",
                "approvalCount": 1,
            }

        def pull(start, end, rows, warnings=()):
            payload = OaResponse(
                success=True,
                corpId=corp,
                startMonth=start,
                endMonth=end,
                data=rows,
                warnings=list(warnings),
            )
            with patch(
                "fifo_app.oa_sync.read_operating_expenses", return_value=payload
            ):
                return sync_operating_expenses(
                    self.engine, tables, settings, "fifo-test", start, end
                )

        original = [
            row("china_salary", february, "复核样例乙", "80"),
            row("shared_admin", february, "复核样例乙", "600"),
        ]
        self.assertEqual(pull(february, february, original)[0].outcome, "published")
        warnings = [
            {
                "code": "PAYROLL_DETAIL_UNRESOLVED",
                "expenseType": "china_salary",
                "month": february,
                "departmentNames": ["复核样例乙"],
                "processInstanceId": "missing-amount",
            },
            {
                "code": "EXPENSE_DETAIL_UNRESOLVED",
                "expenseType": "shared_admin",
                "month": february,
                "departmentNames": [],
                "processInstanceId": "ambiguous-department",
            },
        ]
        blocked, published = pull(
            february, march, [row("china_salary", march, "复核样例甲", "100")], warnings
        )
        self.assertEqual(
            (blocked.outcome, blocked.review_items, published.outcome),
            ("failed", 2, "published"),
        )
        for category, value in (("payroll", 80), ("shared_admin", 600)):
            expense = self.expense_at(2, february, category)
            self.assertEqual(
                (expense["sync_state"], Decimal(expense["oa_amount"])),
                ("stale", Decimal(value)),
            )
        self.assertEqual(
            Decimal(self.expense_at(1, march, "payroll")["oa_amount"]), Decimal(100)
        )

        with patch(
            "fifo_app.oa_sync.read_operating_expenses",
            side_effect=BusinessError("oa_response_scope_mismatch", 502),
        ), self.assertRaisesRegex(BusinessError, "oa_response_scope_mismatch"):
            sync_operating_expenses(
                self.engine, tables, settings, "fifo-test", march, march
            )
        self.assertEqual(
            Decimal(self.expense_at(1, march, "payroll")["oa_amount"]), Decimal(100)
        )

        recovered = pull(february, february, original)[0]
        self.assertEqual(recovered.outcome, "unchanged")
        self.assertEqual(
            self.expense_at(2, february, "payroll")["sync_state"], "current"
        )

    @unittest.skipUnless(
        os.environ.get("FIFO_TEST_OA_LIVE") == "1", "live OA check is opt-in"
    )
    def test_live_oa_expenses_publish_split_override_and_clear(self) -> None:
        settings = OaSettings.load()
        tables = Tables(self.engine)
        actual = read_operating_expenses(settings, "2026-07", "2026-09")
        center = "2026-08"
        office = [
            row
            for row in actual.data
            if row.expenseType == "office_space" and row.month == center
        ]
        self.assertEqual(len(office), 1, "expected an archived office expense")
        total = office[0].decimal_amount()
        self.assertNotEqual(total, Decimal(0))
        results = sync_operating_expenses(
            self.engine, tables, settings, "fifo-test", "2026-07", "2026-09"
        )
        self.assertEqual(
            [result.month.isoformat()[:7] for result in results],
            ["2026-07", center, "2026-09"],
        )
        for result in results:
            self.assertEqual(
                result.rows,
                sum(row.month == result.month.isoformat()[:7] for row in actual.data),
            )
        self.assertIsNone(self.expense_at(1, center, "office_space")["oa_amount"])
        allocated = sync_operating_expenses(
            self.engine,
            tables,
            settings,
            "fifo-test",
            center,
            center,
            office_stores=(1, 2),
            office_reason="真实 OA 历史样例的两家验收店",
        )
        self.assertEqual(allocated[0].shares, 2)
        one = self.expense_at(1, center, "office_space")
        two = self.expense_at(2, center, "office_space")
        self.assertEqual(Decimal(one["oa_amount"]) + Decimal(two["oa_amount"]), total)
        self.assertLessEqual(
            abs(Decimal(one["oa_amount"]) - Decimal(two["oa_amount"])), Decimal("0.01")
        )
        for neighbor in ("2026-07", "2026-09"):
            if not any(
                row.expenseType == "office_space" and row.month == neighbor
                for row in actual.data
            ):
                self.assertIsNone(
                    self.expense_at(1, neighbor, "office_space")["oa_amount"]
                )
        zero = self.edit_expense(
            1, center, "office_space", "override", "oa-live-zero", "0"
        )["current"]
        self.assertEqual(
            (zero["effective_source"], Decimal(zero["effective_amount"])),
            ("override", Decimal(0)),
        )
        self.assertEqual(self.expense_at(2, center, "office_space"), two)
        clear = self.edit_expense(1, center, "office_space", "clear", "oa-live-clear")[
            "current"
        ]
        self.assertEqual(
            (clear["effective_source"], clear["effective_amount"]),
            ("oa", one["oa_amount"]),
        )
        self.assertEqual(self.expense_at(2, center, "office_space"), two)
        print(
            f"\nLIVE OA months={len(results)} actual_rows={len(actual.data)} office_shares=2 "
            f"month={center} office_total={total:.2f} first_share={Decimal(one['oa_amount']):.2f} "
            f"second_share={Decimal(two['oa_amount']):.2f} "
            "split_reconciled=yes overrides=1 clears=1 restored=yes",
            flush=True,
        )

    def set_due_order_window(self, worker: JingzhiWorker, start: datetime) -> None:
        """Position this disposable test account so its next scheduled window starts here."""
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO sync_checkpoint(source_account_id,stream,completed_until)"
                    " VALUES (:account,'orders',:completed)"
                ),
                {"account": worker.account_id, "completed": start + worker.interval},
            )

    def order_ledger(self, worker: JingzhiWorker) -> dict:
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT o.external_order_no, o.stock_state, o.refund_review_state, o.reason_code,"
                    " COUNT(m.id) AS movements, COALESCE(SUM(m.qty_delta),0) AS stock_delta"
                    " FROM sales_order o LEFT JOIN sales_component c ON c.order_id=o.id"
                    " LEFT JOIN stock_movement m ON m.source_type='sales_component' AND m.action='sale'"
                    " AND m.source_line_id=c.id WHERE o.source_account_id=:account"
                    " GROUP BY o.id ORDER BY o.id"
                ),
                {"account": worker.account_id},
            )
            return {row.external_order_no: tuple(row)[1:] for row in rows}

    def test_jingzhi_scheduled_and_manual_windows(self) -> None:
        product_id = self.seed_product("JZ-OFFLINE")
        self.success(
            "POST", RECEIPTS, self.receipt(product_id, "JZ-OFFLINE-B01", 1, 20, "5")
        )
        cases = {
            "VALID": ("2026-12-02 10:00:00", "0", "0"),
            "UNPAID": (None, "0", "0"),
            "DATE-ONLY": ("2026-12-02", "0", "0"),
            "REFUND": ("2026-12-02 10:00:00", "2", "2"),
            "UNKNOWN": ("2026-12-02 10:00:00", "1", "1"),
            "CONFLICT": ("2026-12-02 10:00:00", "0", "2"),
        }
        changed = {}
        windows = []
        broken_page = False
        catalog_name = "同步样例商品"
        catalog_version = "2026-12-01 01:00:00"

        def envelope(data):
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def transport(request: httpx.Request):
            path = request.url.path.rsplit("/factory-saas/", 1)[1]
            data = json.loads(request.content)
            if path == "produce/raw/list":
                return envelope(
                    {
                        "records": [
                            {
                                "id": "C1",
                                "productUid": "U1",
                                "productCode": "JZ-OFFLINE",
                                "productName": catalog_name,
                                "productStatus": 1,
                                "modifyTime": catalog_version,
                            }
                        ],
                        "total": 1,
                    }
                )
            if path == "order/page":
                windows.append(data)
                if broken_page and data["pageNum"] > 1:
                    return envelope({"records": [], "total": len(cases) + 1})
                rows = [
                    {
                        "orderNo": number,
                        "shopOrderNo": f"PL-{number}",
                        "shopSource": "demo",
                        "payTime": paid,
                        "labelRefund": changed.get(number, (refund, None))[0],
                        "orderPrice": 0,
                        "goodsNumber": 2,
                        "modifyTime": changed.get(
                            number, (None, "2026-12-02 11:00:00")
                        )[1],
                    }
                    for number, (paid, refund, _) in cases.items()
                ]
                return envelope(
                    {"records": rows, "total": len(rows) + int(broken_page)}
                )
            self.assertEqual(path, "order/goods")
            number = data["orderNo"]
            return envelope(
                [
                    {
                        "orderNo": number,
                        "shopOrderNo": f"PL-{number}",
                        "shopSource": "demo",
                        "shopUid": "shop-a",
                        "goodsNo": f"G-{number}",
                        "skuCode": "JZ-OFFLINE",
                        "goodsCount": 2,
                        "labelRefund": changed.get(number, (cases[number][2], None))[0],
                    }
                ]
            )

        settings = JingzhiSettings(
            "offline-token", account="jingzhi-worker-test", history_days=0
        )
        tables = Tables(self.engine)
        with JingzhiClient(
            settings, transport=httpx.MockTransport(transport)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            start = datetime(2026, 12, 1, 16)
            end = start + timedelta(days=1, seconds=-1)
            self.set_due_order_window(worker, start)
            catalog = worker.run("catalog")
            self.assertEqual(
                (catalog.read_count, catalog.applied_count, catalog.error), (1, 1, None)
            )
            self.assertIsNone(worker.run("catalog"))
            catalog_name = "同步样例商品改名"
            catalog_version = "2026-12-02 01:00:00"
            with self.engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE sync_checkpoint SET next_run_at=NULL WHERE source_account_id=:id AND stream='catalog'"
                    ),
                    {"id": worker.account_id},
                )
            refresh = worker.run("catalog")
            self.assertEqual((refresh.applied_count, refresh.error), (1, None))
            items = tables["catalog_item"]
            with self.engine.connect() as connection:
                names = connection.scalars(
                    select(items.c.name).where(
                        items.c.source_account_id == worker.account_id
                    )
                )
                self.assertEqual(names.all(), [catalog_name])

            broken_page = True
            failed = worker.run("orders")
            self.assertEqual(failed.error, "page_changed")
            self.assertEqual(self.order_ledger(worker), {})
            with self.engine.begin() as connection:
                self.assertEqual(
                    connection.scalar(
                        text(
                            "SELECT completed_until FROM sync_checkpoint WHERE source_account_id=:id AND stream='orders'"
                        ),
                        {"id": worker.account_id},
                    ),
                    start + worker.interval,
                )
                connection.execute(
                    text(
                        "UPDATE sync_checkpoint SET next_run_at=NULL WHERE source_account_id=:id AND stream='orders'"
                    ),
                    {"id": worker.account_id},
                )

            broken_page = False
            first = worker.run("orders")
            self.assertEqual(
                (first.read_count, first.applied_count, first.error), (6, 1, None)
            )
            self.assertIsNone(worker.run("orders"))
            ledger = self.order_ledger(worker)
            self.assertEqual(ledger["VALID"], ("posted", "none", None, 1, -2))
            self.assertEqual(ledger["UNPAID"], ("pending", "none", "unpaid", 0, 0))
            self.assertEqual(ledger["DATE-ONLY"], ("pending", "none", "unpaid", 0, 0))
            self.assertEqual(
                ledger["REFUND"], ("pending", "pending", "refund_review_pending", 0, 0)
            )
            self.assertEqual(
                ledger["UNKNOWN"], ("pending", "none", "refund_status_unknown", 0, 0)
            )
            self.assertEqual(
                ledger["CONFLICT"], ("pending", "none", "detail_refund_conflict", 0, 0)
            )
            self.assertTrue(
                all(
                    set(params) == {"startTime", "endTime", "pageNum", "pageSize"}
                    for params in windows
                )
            )

            duplicate = worker.run("orders", (start, end))
            self.assertEqual(
                (duplicate.applied_count, duplicate.outcomes["duplicate"]), (0, 6)
            )
            self.assertEqual(self.order_ledger(worker), ledger)
            with self.engine.connect() as connection:
                self.assertEqual(
                    connection.scalar(
                        text(
                            "SELECT completed_until FROM sync_checkpoint WHERE source_account_id=:id AND stream='orders'"
                        ),
                        {"id": worker.account_id},
                    ),
                    end,
                )

            changed["VALID"] = ("2", "2026-12-02 12:00:00")
            self.assertEqual(worker.run("orders", (start, end)).applied_count, 0)
            after_refund = self.order_ledger(worker)["VALID"]
            self.assertEqual(
                after_refund, ("posted", "pending", "refund_review_pending", 1, -2)
            )
            changed.clear()
            stale = worker.run("orders", (start, end))
            self.assertEqual(stale.outcomes["stale_source_snapshot"], 1)
            self.assertEqual(self.order_ledger(worker)["VALID"], after_refund)
            self.balance(product_id, 18, 18)

    @unittest.skipUnless(
        os.environ.get("FIFO_TEST_JINGZHI_ENV"), "live Jingzhi check is opt-in"
    )
    def test_live_jingzhi_catalog_order_gate_and_retry(self) -> None:
        settings = JingzhiSettings.load(Path(os.environ["FIFO_TEST_JINGZHI_ENV"]))
        # Stable sample day with two order pages and actual refund observations.
        start = datetime(2026, 11, 29, 16)
        end = start + timedelta(days=1, seconds=-1)
        tables = Tables(self.engine)
        with JingzhiClient(settings) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            catalog = worker.run("catalog")
            self.assertIsNone(catalog.error)
            self.assertGreater(catalog.applied_count, 0)
            headers = client.headers(start, end)
            selected = {}
            for header in headers:
                state = header.refund_state
                if (
                    state not in {"none", "refunded"}
                    or state in selected
                    or header.paid_at is None
                ):
                    continue
                # The listing window is independent of payment time. A refunded
                # order can have been paid days before it entered this window.
                if header.paid_at.replace(tzinfo=None) < (
                    start if state == "none" else START
                ):
                    continue
                try:
                    details = normalize_details(header, client.details(header.order_no))
                except JingzhiError as exc:
                    if not str(exc).startswith("detail_"):
                        raise
                    continue
                if not details.attention:
                    selected[state] = (header, details)
                if len(selected) == 2:
                    break
            self.assertEqual(set(selected), {"none", "refunded"})
            study_products = self.seed_live_bindings(tables, selected.values(), start)
            self.set_due_order_window(worker, start)
            first = worker.run("orders")
            self.assertIsNone(first.error)
            self.assertEqual(first.read_count, len(headers))
            before = self.order_ledger(worker)
            paid, paid_details = selected["none"]
            refund, _ = selected["refunded"]
            self.assertEqual(
                before.get(paid.order_no),
                (
                    "posted",
                    "none",
                    None,
                    len(paid_details.lines),
                    -sum(line.packs for line in paid_details.lines),
                ),
            )
            self.assertEqual(
                before.get(refund.order_no),
                ("pending", "pending", "refund_review_pending", 0, 0),
            )
            order = tables["sales_order"]
            with self.engine.connect() as connection:
                order_id = connection.scalar(
                    select(order.c.id).where(
                        order.c.source_account_id == worker.account_id,
                        order.c.external_order_no == paid.order_no,
                    )
                )
            sample_cost = self.costs({"order_id": str(order_id)})
            self.assertEqual(sample_cost["cost_state"], "actual")
            self.assertEqual(
                Decimal(sample_cost["actual_cost"]),
                sum(line.packs for line in paid_details.lines) * Decimal("12.5"),
            )
            by_number = {header.order_no: header for header in headers}
            for number, entry in before.items():
                if entry[3]:
                    self.assertIsNotNone(by_number[number].paid_at)
                    self.assertEqual(by_number[number].refund_state, "none")
            duplicate = worker.run("orders", (start, end))
            self.assertIsNone(duplicate.error)
            self.assertEqual(duplicate.applied_count, 0)
            self.assertGreaterEqual(duplicate.outcomes["duplicate"], 2)
            self.assertTrue(
                before == self.order_ledger(worker),
                "Replay changed a stored order or quantity movement",
            )
            for product_id in study_products:
                balance = self.success(
                    "GET", f"/api/v1/inventory/products/{product_id}/balance"
                )
                self.assertEqual(balance["difference_qty"], 0)
            print(
                f"\nLIVE catalog_read={catalog.read_count} catalog_saved={catalog.applied_count}"
                f" headers={len(headers)} paid={sum(h.paid_at is not None for h in headers)}"
                f" flagged_refund={sum(h.refund_state == 'refunded' for h in headers)}"
                f" posted={first.applied_count} replay_posted={duplicate.applied_count}"
                f" duplicates={duplicate.outcomes['duplicate']}"
                f" tested_order_qty={sum(line.packs for line in paid_details.lines)}"
                f" tested_order_cost={sample_cost['actual_cost']}",
                flush=True,
            )

    def seed_live_bindings(self, tables, observations, start) -> list[int]:
        products = {}
        shops = {}
        with self.engine.begin() as connection:
            for header, details in observations:
                key = (header.platform, details.shop_uid)
                if key not in shops:
                    shops[key] = connection.execute(
                        tables["store"]
                        .insert()
                        .values(
                            entity_id=1,
                            platform=header.platform,
                            external_store_id=details.shop_uid,
                            name=f"联调店铺 {len(shops) + 1}",
                        )
                    ).inserted_primary_key[0]
                for sku in sorted({line.sales_sku for line in details.lines}):
                    if sku not in products:
                        products[sku] = connection.execute(
                            tables["product"]
                            .insert()
                            .values(
                                local_sku=f"JZ-LIVE-{len(products) + 1}",
                                name="联调实物样例",
                                status="active",
                            )
                        ).inserted_primary_key[0]
                    sku_rule = tables["sku_rule"]
                    rule_id = connection.scalar(
                        select(sku_rule.c.id).where(
                            sku_rule.c.store_id == shops[key],
                            sku_rule.c.sales_sku == sku,
                        )
                    )
                    if rule_id is None:
                        rule_id = connection.execute(
                            sku_rule.insert().values(
                                store_id=shops[key],
                                sales_sku=sku,
                                revision=1,
                                effective_at=START,
                                status="active",
                            )
                        ).inserted_primary_key[0]
                        connection.execute(
                            tables["sku_component"]
                            .insert()
                            .values(
                                rule_id=rule_id,
                                product_id=products[sku],
                                component_role="sale",
                                units_per_pack=1,
                            )
                        )
            for index, product_id in enumerate(products.values(), start=1):
                post_receipt(
                    connection,
                    tables,
                    ReceiptInput(
                        batch_no=f"JZ-LIVE-B{index}",
                        product_id=product_id,
                        quantity=1000,
                        purchase_price="12.5",
                        received_at=(start - timedelta(days=2)).replace(tzinfo=UTC),
                    ),
                    1,
                    "live-demo-receipt",
                )
        return list(products.values())

    def test_cross_batch_cost_and_duplicate_sync(self) -> None:
        product = self.seed_product("CROSS-001")
        later = self.receipt(product, "CROSS-B02", 2, 5, "20", shipping_cost="5")
        earlier = self.receipt(
            product, "CROSS-B01", 1, 3, "10", shipping_cost="6", other_cost="3"
        )
        self.success("POST", RECEIPTS, later)
        self.assertEqual(
            Decimal(self.success("POST", RECEIPTS, earlier)["unit_cost"]), Decimal(13)
        )
        self.assertTrue(self.success("POST", RECEIPTS, earlier)["duplicate"])
        self.assertEqual(
            self.request("POST", RECEIPTS, {**earlier, "quantity": 4})[0], 409
        )
        snapshot = self.order("CROSS-001", "ORDER-0001", 3, 5)
        result = self.success("POST", SYNC, snapshot)
        self.assertEqual(result["outcome"], "posted")
        repeat = self.success(
            "POST",
            SYNC,
            {**snapshot, "paid_at": "2026-12-03T02:00:00Z", "order_price": "150"},
        )
        self.assertEqual(
            (repeat["outcome"], repeat["order_id"]), ("duplicate", result["order_id"])
        )
        cost = self.costs(result)
        self.assertEqual(
            (Decimal(cost["actual_cost"]), cost["cost_state"]), (Decimal(81), "actual")
        )
        self.assertEqual(
            [
                (row["batch_no"], row["quantity"], Decimal(row["cost_amount"]))
                for row in cost["components"][0]["allocations"]
            ],
            [("CROSS-B01", 3, Decimal(39)), ("CROSS-B02", 2, Decimal(42))],
        )
        self.balance(product, 3, 3)
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    text(
                        "SELECT COUNT(*),SUM(qty_delta) FROM stock_movement WHERE product_id=:id AND action='sale'"
                    ),
                    {"id": product},
                ).one(),
                (1, -5),
            )

    def test_concurrent_delivery_posts_once(self) -> None:
        product = self.seed_product("CONCURRENT", units_per_pack=2)
        self.success(
            "POST", RECEIPTS, self.receipt(product, "CONCURRENT-01", 1, 10, "7.5")
        )
        payload = self.order("CONCURRENT", "CONCURRENT-ORDER", 2, 2, store_id=2)
        barrier = Barrier(6)

        def deliver(_):
            barrier.wait(timeout=5)
            return self.success("POST", SYNC, payload)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(deliver, range(6)))
        self.assertCountEqual(
            [result["outcome"] for result in results], ["posted", *["duplicate"] * 5]
        )
        self.assertEqual(len({result["order_id"] for result in results}), 1)
        cost = self.costs(results[0])
        self.assertEqual(
            (
                cost["order_currency"],
                cost["cost_currency"],
                Decimal(cost["actual_cost"]),
            ),
            ("MXN", "CNY", Decimal(30)),
        )
        self.balance(product, 6, 6)

    def test_non_eligible_snapshots_and_posted_refund(self) -> None:
        product = self.seed_product("GATING")
        self.success("POST", RECEIPTS, self.receipt(product, "GATING-01", 1, 10, "3"))
        snapshot = self.order("GATING", "GATE-ORDER", 3, 2)
        unpaid = self.success("POST", SYNC, {**snapshot, "paid_at": None})
        self.assertEqual(unpaid["reason_code"], "unpaid")
        unknown = self.success("POST", SYNC, {**snapshot, "refund_state": "unknown"})
        self.assertEqual(unknown["reason_code"], "refund_status_unknown")
        refunded = self.success(
            "POST",
            SYNC,
            {
                **snapshot,
                "external_order_no": "ALREADY-REFUNDED",
                "refund_state": "refunded",
            },
        )
        self.assertEqual(refunded["refund_review_state"], "pending")
        self.balance(product, 10, 10)
        posted = self.success("POST", SYNC, snapshot)
        self.assertEqual(
            (posted["outcome"], posted["order_id"]), ("posted", unpaid["order_id"])
        )
        self.success("POST", SYNC, {**snapshot, "refund_state": "refunded"})
        self.assertEqual(
            self.success("POST", SYNC, snapshot)["refund_review_state"], "pending"
        )
        self.assertEqual(Decimal(self.costs(posted)["actual_cost"]), Decimal(6))
        self.balance(product, 8, 8)

    def test_unknown_sku_does_not_partially_post(self) -> None:
        product = self.seed_product("KNOWN-SKU")
        self.success("POST", RECEIPTS, self.receipt(product, "KNOWN-B01", 1, 5, "7"))
        payload = self.order("KNOWN-SKU", "MAPPING-ORDER", 2, 2)
        payload["lines"].append(
            {"source_line_key": "002", "sales_sku": "LATER-MAPPED", "packs": 1}
        )
        pending = self.success("POST", SYNC, payload)
        self.assertEqual(pending["reason_code"], "sku_unmapped")
        self.balance(product, 5, 5)
        second_product = self.seed_product("LATER-MAPPED")
        self.success(
            "POST", RECEIPTS, self.receipt(second_product, "KNOWN-B02", 1, 3, "9")
        )
        posted = self.success("POST", SYNC, payload)
        self.assertEqual(
            (posted["order_id"], posted["outcome"]), (pending["order_id"], "posted")
        )
        self.assertEqual(Decimal(self.costs(posted)["actual_cost"]), Decimal(23))

    def test_late_order_reallocates_across_shops(self) -> None:
        product = self.seed_product("LATE-SKU")
        self.success("POST", RECEIPTS, self.receipt(product, "LATE-B01", 1, 2, "10"))
        self.success("POST", RECEIPTS, self.receipt(product, "LATE-B02", 2, 2, "30"))
        later = self.success(
            "POST", SYNC, self.order("LATE-SKU", "LATER-PAYMENT", 4, 2, store_id=2)
        )
        self.assertEqual(Decimal(self.costs(later)["actual_cost"]), Decimal(20))
        earlier = self.success(
            "POST", SYNC, self.order("LATE-SKU", "EARLIER-PAYMENT", 3, 2)
        )
        self.assertEqual(Decimal(self.costs(earlier)["actual_cost"]), Decimal(20))
        self.assertEqual(Decimal(self.costs(later)["actual_cost"]), Decimal(60))
        self.balance(product, 0, 0)

    def test_jingzhi_payment_time_changes_replay_fifo_and_preserve_monthly_versions(
        self,
    ):
        shop_key, other_key = "PAYMENT-TIME-SHOP", "PAYMENT-TIME-SIBLING"
        shop, other = self.seed_cny_store(shop_key), self.seed_cny_store(other_key)
        same, cross = "PAYMENT-TIME-SAME", "PAYMENT-TIME-CROSS"
        same_product = self.seed_product(same, stores=(shop, other))
        cross_product = self.seed_product(cross, stores=(shop,))
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
        for product, sku, month in (
            (same_product, same, "08"),
            (cross_product, cross, "09"),
        ):
            for index, (qty, cost) in enumerate(((1, "10"), (2, "30")), start=1):
                self.success(
                    "POST",
                    RECEIPTS,
                    self.receipt(
                        product,
                        f"{sku}-LOT-{index}",
                        index,
                        qty,
                        cost,
                        received_at=f"2026-{month}-0{index}T09:00:00+08:00",
                    ),
                )
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                PAYMENT_TIME_REVIEW,
                "sales.orders.read",
                "reports.profit_loss.read",
                "expenses.payroll",
                "reports.profit_loss.confirm",
            ),
        )
        source = {
            "PAY-SAME": (shop_key, same, "2026-08-10 10:00:00", 100),
            "PAY-SAME-OTHER": (other_key, same, "2026-08-11 10:00:00", 80),
            "PAY-CROSS": (shop_key, cross, "2026-09-30 23:59:00", 120),
            "PAY-CROSS-OTHER": (shop_key, cross, "2026-10-01 00:00:00", 90),
        }
        versions = dict.fromkeys(source, "2026-12-02 10:00:00")

        def transport(request):
            if request.url.path.endswith("/order/page"):
                rows = [
                    {
                        "orderNo": key,
                        "shopOrderNo": f"P-{key}",
                        "shopSource": "demo",
                        "payTime": paid,
                        "modifyTime": versions[key],
                        "orderPrice": amount,
                        "goodsNumber": 1,
                        "labelRefund": "0",
                    }
                    for key, (_, _, paid, amount) in source.items()
                ]
                data = {"records": rows, "total": len(rows)}
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                key = json.loads(request.content)["orderNo"]
                store, sku, _, _ = source[key]
                data = [
                    {
                        "orderNo": key,
                        "shopOrderNo": f"P-{key}",
                        "shopSource": "demo",
                        "shopUid": store,
                        "goodsNo": f"G-{key}",
                        "skuCode": sku,
                        "goodsCount": 1,
                        "labelRefund": "0",
                    }
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def ok(method, path, *, body=None, **params):
            response = finance.request(method, path, json=body, params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        report = "/api/v1/reports/store-profit-loss"
        months = ("2026-08", "2026-09", "2026-10", "2026-11")

        def report_read(month, endpoint=""):
            return ok("GET", report + endpoint, store_id=shop, month=month)

        def confirm(month):
            self.zero_expenses(shop, month)
            preview = report_read(month, "/confirmation")
            return ok(
                "POST",
                report + "/confirmation",
                store_id=shop,
                month=month,
                body={
                    "request_key": f"payment-time-{month}",
                    "preview_version": preview["preview_version"],
                },
            )

        def measures(row):
            return tuple(
                Decimal(row[key]) for key in ("revenue_cny", "net_sales_cost_cny")
            )

        def revise(key, paid, *, tick="11", amount=None):
            store, sku, _, previous = source[key]
            source[key] = (store, sku, paid, previous if amount is None else amount)
            versions[key] = f"2026-12-02 {tick}:00:00"

        settings = JingzhiSettings(
            "offline-token", account="payment-time-worker", history_days=0
        )
        with JingzhiClient(
            settings, transport=httpx.MockTransport(transport)
        ) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            start = datetime(2026, 12, 1, 16)

            def sync():
                result = worker.run(
                    "orders", (start, start + timedelta(days=1, seconds=-1))
                )
                self.assertIsNone(result.error)
                return result

            self.assertEqual(sync().applied_count, 4)
            order = tables["sales_order"]
            checkpoint = tables["provision_checkpoint"]

            def settle(day):
                return write_transaction(
                    self.engine,
                    lambda connection: settle_product(
                        connection,
                        tables,
                        same_product,
                        first=date(2026, 8, 9),
                        through=day,
                        entity=1,
                        timezone=ZoneInfo("Asia/Shanghai"),
                        actor=1,
                        now=datetime(2026, 12, 2),
                    ),
                )

            self.assertEqual(settle(date(2026, 8, 12))[0], 4)
            with self.engine.connect() as connection:
                before_provision = connection.scalar(
                    select(checkpoint.c.inventory_digest).where(
                        checkpoint.c.product_id == same_product
                    )
                )
                identifiers = {
                    row.external_order_no: {"order_id": str(row.id)}
                    for row in connection.execute(
                        select(order.c.id, order.c.external_order_no).where(
                            order.c.source_account_id == worker.account_id
                        )
                    )
                }
            frozen = {month: confirm(month) for month in months}
            same_original = self.costs(identifiers["PAY-SAME"])
            cross_original = self.costs(identifiers["PAY-CROSS"])
            self.assertEqual(
                [measures(frozen[month]["report"]) for month in months],
                [(100, 10), (120, 10), (90, 30), (0, 0)],
            )

            revise("PAY-SAME", "2026-08-12 10:00:00")
            revise("PAY-CROSS", "2026-10-01 00:01:00")
            updated = sync()
            self.assertEqual(
                (
                    updated.applied_count,
                    updated.outcomes["payment_time_review_pending"],
                ),
                (1, 1),
            )
            primary = self.costs(identifiers["PAY-SAME"])
            neighbor = self.costs(identifiers["PAY-SAME-OTHER"])
            self.assertEqual(
                (Decimal(primary["actual_cost"]), Decimal(neighbor["actual_cost"])),
                (30, 10),
            )
            self.assertEqual(
                primary["components"][0]["component_id"],
                same_original["components"][0]["component_id"],
            )
            self.assertEqual(
                primary["components"][0]["allocations"][0]["batch_no"], same + "-LOT-2"
            )
            self.assertEqual(measures(report_read("2026-08")), (100, 30))
            with self.engine.connect() as connection:
                self.assertNotEqual(
                    connection.scalar(
                        select(checkpoint.c.inventory_digest).where(
                            checkpoint.c.product_id == same_product
                        )
                    ),
                    before_provision,
                )
            self.assertEqual(settle(date(2026, 8, 13))[0], 1)
            self.assertEqual(self.costs(identifiers["PAY-CROSS"]), cross_original)
            for month in months[1:]:
                self.assertEqual(report_read(month), frozen[month]["report"])
                self.assertEqual(
                    report_read(month, "/versions")["items"], [frozen[month]["version"]]
                )

            listed = ok(
                "GET", f"/api/v1/stores/{shop}/orders", payment_time_pending=True
            )["items"]
            self.assertEqual(
                [item["external_order_no"] for item in listed], ["PAY-CROSS"]
            )
            order_id = identifiers["PAY-CROSS"]["order_id"]
            path = f"/api/v1/sales-orders/{order_id}/payment-time-changes"
            proposal = ok("GET", path)["items"][0]
            self.assertEqual(
                (proposal["mode"], proposal["state"]),
                ("cross_month", "pending_finance"),
            )
            self.assertEqual(
                (proposal["old_month"], proposal["new_month"]),
                ("2026-09-01", "2026-10-01"),
            )
            self.assertEqual(sync().outcomes["duplicate"], 4)
            self.assertEqual(ok("GET", path)["items"], [proposal])
            review_path = f"{path}/{proposal['revision']}/review"
            review = {"action": "approve", "reason": "精致付款凭据确认"}
            self.assertEqual(
                self.request("POST", review_path, review),
                (403, {"code": "payment_time_permission_denied"}),
            )
            approved = ok("POST", review_path, body=review)
            self.assertEqual(approved["state"], "approved")
            updated_cross = self.costs(identifiers["PAY-CROSS"])
            self.assertEqual(Decimal(updated_cross["actual_cost"]), Decimal(30))
            self.assertEqual(
                updated_cross["order_currency"], cross_original["order_currency"]
            )
            self.assertEqual(
                updated_cross["components"][0]["component_id"],
                cross_original["components"][0]["component_id"],
            )

            def published():
                return {
                    month: report_read(month, "/versions")["items"] for month in months
                }

            results = published()
            self.assertEqual(
                [measures(report_read(month)) for month in months],
                [(100, 30), (0, 0), (210, 40), (0, 0)],
            )
            self.assertEqual([len(results[month]) for month in months], [2, 2, 2, 1])
            for month in months:
                version = frozen[month]["version"]
                self.assertEqual(results[month][-1], version)
                self.assertEqual(
                    report_read(month, f"/versions/{version['revision_id']}")["report"],
                    frozen[month]["report"],
                )
            self.assertEqual(
                ok("POST", review_path, body=review), {**approved, "duplicate": True}
            )
            self.assertEqual(sync().outcomes["duplicate"], 4)
            self.assertEqual(published(), results)
            for product in (same_product, cross_product):
                self.balance(product, 1, 1)
                movement = tables["stock_movement"]
                with self.engine.connect() as connection:
                    counts = {
                        key: (count, qty)
                        for key, count, qty in connection.execute(
                            select(
                                movement.c.action,
                                func.count(),
                                func.sum(movement.c.qty_delta),
                            )
                            .where(movement.c.product_id == product)
                            .group_by(movement.c.action)
                        )
                    }
                self.assertEqual(
                    {
                        key: counts[key]
                        for key in ("sale", "sale_time_reverse", "sale_time_repost")
                    },
                    {
                        "sale": (2, -2),
                        "sale_time_reverse": (1, 1),
                        "sale_time_repost": (1, -1),
                    },
                )

            # A later snapshot reverting to an older payment time is new evidence. Another field change
            # supersedes that request before finance can use its stale approval.
            revise("PAY-CROSS", "2026-09-30 23:59:00", tick="12")
            self.assertEqual(sync().outcomes["payment_time_review_pending"], 1)
            revert = ok("GET", path)["items"][0]
            revise("PAY-CROSS", "2026-09-30 23:59:00", tick="13", amount=121)
            self.assertEqual(sync().outcomes["posted_order_changed"], 1)
            obsolete = finance.post(f"{path}/{revert['revision']}/review", json=review)
            self.assertEqual(
                (obsolete.status_code, obsolete.json()),
                (409, {"code": "payment_time_revision_conflict"}),
            )
            self.assertEqual(self.costs(identifiers["PAY-CROSS"]), updated_cross)
            self.assertEqual(published(), results)

        print(
            "PAYMENT TIME Aug costs 10->30 (neighbor 30->10); Sep revenue/cost 120/10->0/0; "
            "Oct 90/30->210/40 after review; version counts 2/2/2/1; stock and replay verified"
        )

    def test_payment_time_correction_holds_when_confirmed_count_would_change(self):
        shop = self.seed_cny_store("PAYMENT-TIME-COUNT-SHOP")
        sku = "PAYMENT-TIME-COUNT"
        product = self.seed_product(sku, stores=(shop,))
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            connection.execute(
                text(
                    "INSERT INTO role_permission(role_id,permission_id) SELECT 1,id FROM permission"
                    " WHERE code IN ('inventory.read','inventory.count.submit')"
                    " ON DUPLICATE KEY UPDATE permission_id=role_permission.permission_id"
                )
            )
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                PAYMENT_TIME_REVIEW,
                "sales.orders.read",
            ),
        )
        batch = self.success(
            "POST",
            RECEIPTS,
            self.receipt(
                product,
                "PAY-TIME-COUNT-LOT",
                5,
                3,
                "10",
                received_at="2026-09-05T09:00:00+08:00",
            ),
        )
        snapshot = self.order(
            sku,
            "PAY-TIME-COUNT-ORDER",
            10,
            1,
            store_id=shop,
            paid_at="2026-09-10T10:00:00+08:00",
        )
        order = self.success("POST", SYNC, snapshot)
        original = self.costs(order)
        basis = self.success("GET", f"/api/v1/inventory/products/{product}/stock-basis")
        with patch(
            "fifo_app.stock_changes.utc_now", return_value=datetime(2026, 9, 11, 4)
        ):
            status, count = self.request(
                "POST",
                "/api/v1/stock-counts",
                {
                    "product_id": str(product),
                    "basis_version": basis["basis_version"],
                    "request_key": "paid-time-count",
                    "batches": [{"batch_id": batch["batch_id"], "actual_qty": 2}],
                },
            )
        self.assertEqual((status, count["state"]), (201, "no_change"))
        self.assertEqual(count["actual_qty"], 2)

        proposed = {**snapshot, "paid_at": "2026-09-12T10:00:00+08:00"}
        held = self.success("POST", SYNC, proposed)
        self.assertEqual(
            (held["outcome"], held["reason_code"]),
            ("review", "payment_time_inventory_review"),
        )
        self.assertEqual(self.costs(order), original)
        path = f"/api/v1/sales-orders/{order['order_id']}/payment-time-changes"
        pending = finance.get(path).json()["items"][0]
        self.assertEqual(
            (pending["mode"], pending["state"], pending["reason_code"]),
            ("same_month", "pending_finance", "payment_time_count_conflict"),
        )
        confirm = finance.post(
            f"{path}/{pending['revision']}/review",
            json={
                "action": "approve",
                "reason": "尝试复核盘点前后的付款时点",
            },
        )
        self.assertEqual(
            (confirm.status_code, confirm.json()),
            (409, {"code": "payment_time_count_conflict"}),
        )
        self.assertEqual(self.success("POST", SYNC, proposed)["outcome"], "duplicate")
        self.assertEqual(finance.get(path).json()["items"], [pending])
        self.assertEqual(self.costs(order), original)
        self.balance(product, 2, 2)

    def test_jingzhi_sale_detail_changes_post_only_the_difference_and_preserve_reports(
        self,
    ):
        shop_key = "DETAIL-CHANGE-SHOP"
        shop = self.seed_cny_store(shop_key)
        quantity_sku, old_sku, new_sku, held_sku = (
            "DETAIL-QTY",
            "DETAIL-OLD",
            "DETAIL-NEW",
            "DETAIL-HELD",
        )
        qty_product, old_product, new_product, held_product = [
            self.seed_product(sku, stores=(shop,))
            for sku in (quantity_sku, old_sku, new_sku, held_sku)
        ]
        for product, date_and_day, qty, cost in (
            (qty_product, "08-01", 1, "10"),
            (qty_product, "08-02", 1, "20"),
            (old_product, "09-01", 2, "11"),
            (new_product, "09-01", 2, "30"),
            (held_product, "10-01", 8, "5"),
        ):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"DETAIL-{product}-{date_and_day}",
                    1,
                    qty,
                    cost,
                    received_at=f"2026-{date_and_day}T09:00:00+08:00",
                ),
            )
        tables = Tables(self.engine)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
        reviewer = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                SALE_DETAIL_REVIEW,
                "sales.orders.read",
                "reports.profit_loss.read",
                "reports.profit_loss.confirm",
                "expenses.payroll",
            ),
        )

        data = {
            "CHANGE-QUANTITY": ("2026-08-03 10:00:00", quantity_sku, 3, 90),
            "CHANGE-SKU": ("2026-09-03 10:00:00", old_sku, 2, 200),
            "HOLD-SHIPPED": ("2026-10-03 10:00:00", held_sku, 2, 20),
            "HOLD-UNKNOWN": ("2026-10-04 10:00:00", held_sku, 2, 20),
            "HOLD-PARTIAL": ("2026-10-05 10:00:00", held_sku, 2, 20),
        }
        evidence = {}

        def respond(request):
            if request.url.path.endswith("/order/page"):
                rows = [
                    {
                        "orderNo": number,
                        "shopOrderNo": f"PL-{number}",
                        "shopSource": "demo",
                        "payTime": paid,
                        "orderPrice": amount,
                        "goodsNumber": packs,
                        "labelRefund": "0",
                        "orderStatus": 10,
                        "orderStatusDesc": evidence.get(number, ("", "10"))[0],
                        "modifyTime": f"2026-12-02 {evidence.get(number, ('', '10'))[1]}:00:00",
                    }
                    for number, (paid, _, packs, amount) in data.items()
                ]
                result = {"records": rows, "total": len(rows)}
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                number = json.loads(request.content)["orderNo"]
                _, sku, packs, _ = data[number]
                result = [
                    {
                        "orderNo": number,
                        "shopOrderNo": f"PL-{number}",
                        "shopSource": "demo",
                        "shopUid": shop_key,
                        "goodsNo": f"G-{number}",
                        "skuCode": sku,
                        "goodsCount": packs,
                        "labelRefund": "0",
                    }
                ]
                if number == "HOLD-PARTIAL" and number in evidence:
                    result[0]["orderStatusDesc"] = "已发货"
            return httpx.Response(
                200, json={"success": True, "code": 0, "data": result}
            )

        report = "/api/v1/reports/store-profit-loss"
        months = ("2026-08", "2026-09", "2026-10")

        def request(method, path, *, body=None, **params):
            result = reviewer.request(method, path, params=params, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        def read_month(month, suffix=""):
            return request("GET", report + suffix, store_id=shop, month=month)

        def money(row):
            return tuple(
                Decimal(row[key]) for key in ("revenue_cny", "net_sales_cost_cny")
            )

        settings = JingzhiSettings(
            "offline-token", account="sale-detail-worker", history_days=0
        )
        with JingzhiClient(settings, transport=httpx.MockTransport(respond)) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))

            def sync():
                result = worker.run("orders", window)
                self.assertIsNone(result.error)
                return result

            def edit(
                number,
                status,
                *,
                sku=None,
                packs=None,
                price=None,
                tick="11",
                paid_at=None,
            ):
                paid, existing, qty, amount = data[number]
                data[number] = (
                    paid_at or paid,
                    sku or existing,
                    packs or qty,
                    price if price is not None else amount,
                )
                evidence[number] = (status, tick)

            self.assertEqual(sync().applied_count, 5)
            self.balance(qty_product, -1, 0, 1)

            def settle_quantity(through):
                return write_transaction(
                    self.engine,
                    lambda connection: settle_product(
                        connection,
                        tables,
                        qty_product,
                        first=date(2026, 8, 1),
                        through=through,
                        entity=1,
                        timezone=ZoneInfo("Asia/Shanghai"),
                        actor=1,
                        now=datetime(2026, 12, 2),
                    ),
                )

            self.assertEqual(settle_quantity(date(2026, 8, 3))[0], 3)
            order_table, movement = tables["sales_order"], tables["stock_movement"]
            with self.engine.connect() as connection:
                order_ids = dict(
                    connection.execute(
                        select(order_table.c.external_order_no, order_table.c.id).where(
                            order_table.c.source_account_id == worker.account_id
                        )
                    )
                    .tuples()
                    .all()
                )
            frozen = {}
            for month in months:
                self.zero_expenses(shop, month)
                preview = read_month(month, "/confirmation")
                frozen[month] = request(
                    "POST",
                    report + "/confirmation",
                    store_id=shop,
                    month=month,
                    body={
                        "request_key": f"sale-detail-confirm-{month}",
                        "preview_version": preview["preview_version"],
                    },
                )
            self.assertEqual(
                [money(frozen[month]["report"]) for month in months],
                [(90, 50), (200, 22), (60, 30)],
            )

            edit("CHANGE-QUANTITY", "未发货", packs=2, price=80)
            edit("CHANGE-SKU", "未发货", sku=new_sku, packs=1, price=110)
            edit("HOLD-SHIPPED", "已发货", packs=1)
            edit("HOLD-UNKNOWN", "已扫码", packs=1)
            edit("HOLD-PARTIAL", "未发货", packs=1)
            amended = sync()
            self.assertEqual(
                (
                    amended.applied_count,
                    amended.outcomes["sale_detail_review_required"],
                ),
                (2, 3),
            )
            self.balance(qty_product, 0, 0)
            self.balance(old_product, 2, 2)
            self.balance(new_product, 1, 1)
            self.balance(held_product, 2, 2)
            self.assertEqual(settle_quantity(date(2026, 8, 4))[0], 1)

            def current(number):
                return self.costs({"order_id": order_ids[number]})

            qty, swap = current("CHANGE-QUANTITY"), current("CHANGE-SKU")
            self.assertEqual(
                (qty["unmatched_qty"], Decimal(qty["actual_cost"])), (0, 30)
            )
            self.assertEqual(Decimal(swap["actual_cost"]), Decimal(30))
            self.assertEqual(
                [item["product_id"] for item in swap["components"]], [str(new_product)]
            )
            self.assertEqual(
                [money(read_month(month)) for month in months],
                [(80, 30), (110, 30), (60, 30)],
            )

            def revisions():
                return {
                    month: read_month(month, "/versions")["items"] for month in months
                }

            def stock_deltas():
                with self.engine.connect() as connection:
                    rows = connection.execute(
                        select(
                            movement.c.product_id,
                            movement.c.qty_delta,
                        ).where(
                            movement.c.product_id.in_(
                                (qty_product, old_product, new_product, held_product)
                            ),
                            movement.c.action == "sale_detail_delta",
                        )
                    ).all()
                    return sorted(tuple(row) for row in rows)

            baseline = revisions()
            deltas = sorted([(qty_product, 1), (old_product, 2), (new_product, -1)])
            self.assertEqual(stock_deltas(), deltas)
            self.assertEqual([len(baseline[month]) for month in months], [2, 2, 1])
            for month in months:
                prior = frozen[month]["version"]
                self.assertEqual(baseline[month][-1], prior)
                self.assertEqual(
                    read_month(month, f"/versions/{prior['revision_id']}")["report"],
                    frozen[month]["report"],
                )
            self.assertEqual(sync().outcomes["duplicate"], 5)
            self.assertEqual(revisions(), baseline)
            self.assertEqual(stock_deltas(), deltas)

            queue = request(
                "GET", f"/api/v1/stores/{shop}/orders", detail_change_pending=True
            )
            self.assertEqual(
                {item["external_order_no"] for item in queue["items"]},
                {"HOLD-SHIPPED", "HOLD-UNKNOWN", "HOLD-PARTIAL"},
            )

            def history(number):
                path = f"/api/v1/sales-orders/{order_ids[number]}/detail-changes"
                row = request("GET", path)["items"][0]
                return row, f"{path}/{row['revision']}/review"

            dispatched, dispatched_path = history("HOLD-SHIPPED")
            partial, _ = history("HOLD-PARTIAL")
            unknown, unknown_path = history("HOLD-UNKNOWN")
            self.assertEqual(
                (
                    dispatched["fulfillment_state"],
                    partial["fulfillment_state"],
                    unknown["fulfillment_state"],
                ),
                ("shipped", "partially_shipped", "unknown"),
            )
            self.assertEqual(
                (unknown["old_lines"][0]["packs"], unknown["new_lines"][0]["packs"]),
                (2, 1),
            )
            verify = {"action": "confirm_unshipped", "reason": "本地仓库复核凭证"}
            denied = reviewer.post(dispatched_path, json=verify)
            self.assertEqual(
                (denied.status_code, denied.json()),
                (409, {"code": "sale_detail_confirmation_blocked"}),
            )
            self.assertEqual(
                self.request("POST", unknown_path, verify),
                (403, {"code": "sale_detail_permission_denied"}),
            )
            verified = request("POST", unknown_path, body=verify)
            self.assertEqual(verified["state"], "detail_amended")
            self.assertEqual(
                request("POST", unknown_path, body=verify),
                {**verified, "duplicate": True},
            )
            self.assertEqual(
                history("HOLD-UNKNOWN")[0]["evidence_ref"], "warehouse_review"
            )
            self.balance(held_product, 3, 3)

            # A later genuine change can restore a past detail; another re-sync remains a duplicate.
            edit("CHANGE-SKU", "未发货", sku=old_sku, packs=2, price=200, tick="12")
            edit("HOLD-SHIPPED", "未发货", packs=1, tick="12")
            restored = sync()
            self.assertEqual(
                (
                    restored.applied_count,
                    restored.outcomes["sale_detail_review_required"],
                ),
                (1, 1),
            )
            self.assertEqual(
                history("HOLD-SHIPPED")[0]["reason_code"], "sale_detail_dispatched"
            )
            self.balance(old_product, 0, 0)
            self.balance(new_product, 2, 2)
            self.assertEqual(
                [row["version_no"] for row in revisions()["2026-09"]], [3, 2, 1]
            )
            self.assertEqual(sync().outcomes["duplicate"], 5)

            # The payment-time flow can move an amended order whose components had no original sale rows.
            edit("CHANGE-QUANTITY", "未发货", paid_at="2026-08-03 11:00:00", tick="13")
            self.assertEqual(sync().applied_count, 1)
            self.assertIn("03:00:00", current("CHANGE-QUANTITY")["paid_at"])
            self.balance(qty_product, 0, 0)

            stock_before_unmapped, invoices_before_unmapped = (
                stock_deltas(),
                revisions(),
            )
            edit("CHANGE-SKU", "未发货", sku="DETAIL-UNMAPPED", packs=1, tick="14")
            self.assertEqual(sync().outcomes["sale_detail_review_required"], 1)
            self.assertEqual(
                history("CHANGE-SKU")[0]["reason_code"], "sale_detail_sku_unmapped"
            )
            self.assertEqual(stock_deltas(), stock_before_unmapped)
            self.assertEqual(revisions(), invoices_before_unmapped)
            self.balance(old_product, 0, 0)
            self.balance(new_product, 2, 2)
        print(
            "SALE DETAILS quantity 3->2 delta +1 shortage 1->0 cost 50->30; "
            "exchange 2 old->1 new delta +2/-1 cost 22->30; pending fulfillment and frozen reports verified"
        )

    def test_jingzhi_amount_below_refunds_requires_finance_before_publishing(self):
        tables = Tables(self.engine)
        shop_key, external_no = "AMOUNT-REFUND-SHOP", "AMOUNT-REFUND-ORDER"
        shop = self.seed_cny_store(shop_key)
        other = self.seed_cny_store("AMOUNT-REFUND-OTHER")
        sale_month, refund_month, later_month = "2026-09", "2026-10", "2026-11"
        skus = ("AMOUNT-REFUND-A", "AMOUNT-REFUND-B")
        products = tuple(self.seed_product(sku, stores=(shop,)) for sku in skus)
        for product, price in zip(products, ("10", "20"), strict=True):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"AMOUNT-REFUND-LOT-{product}",
                    29,
                    20,
                    price,
                    received_at="2026-09-29T09:00:00+08:00",
                ),
            )
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                "sales.orders.read",
                "sales.refund.confirm",
                "reports.product_margin.read",
                "reports.profit_loss.read",
                "reports.profit_loss.confirm",
                "expenses.payroll",
            ),
        )
        outside = self.cancellation_client(
            other, costs=False, extra_permissions=("sales.refund.confirm",)
        )

        def call(method, path, body=None, **params):
            result = finance.request(method, path, json=body, params=params)
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        price, flag, minute = "150", "0", 0

        def respond(request):
            identity = {
                "orderNo": external_no,
                "shopOrderNo": f"PL-{external_no}",
                "shopSource": "demo",
            }
            if request.url.path.endswith("/order/page"):
                data = {
                    "total": 1,
                    "records": [
                        {
                            **identity,
                            "labelRefund": flag,
                            "payTime": "2026-09-30 10:00:00",
                            "modifyTime": f"2026-12-02 12:{minute:02d}:00",
                            "goodsNumber": 6,
                            "orderPrice": price,
                        }
                    ],
                }
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                data = [
                    {
                        **identity,
                        "shopUid": shop_key,
                        "goodsNo": sku,
                        "skuCode": sku,
                        "goodsCount": units,
                        "labelRefund": flag,
                    }
                    for sku, units in zip(skus, (4, 2), strict=True)
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        settings = JingzhiSettings(
            "offline-token", account="amount-refund-worker", history_days=0
        )
        with JingzhiClient(settings, transport=httpx.MockTransport(respond)) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))

            def sync(amount, version_minute, refund_flag="2"):
                nonlocal price, flag, minute
                price, flag, minute = amount, refund_flag, version_minute
                run = worker.run("orders", window)
                self.assertIsNone(run.error)
                self.assertEqual(run.read_count, 1)
                return run

            self.assertEqual(sync("150", 0, "0").applied_count, 1)
            order = tables["sales_order"]
            with self.engine.connect() as connection:
                order_id = str(
                    connection.scalar(
                        select(order.c.id).where(
                            order.c.source_account_id == worker.account_id,
                            order.c.external_order_no == external_no,
                        )
                    )
                )
            sync("150", 1)
            order_path = f"/api/v1/sales-orders/{order_id}"
            refund_path, review_path = (
                order_path + "/refunds",
                order_path + "/amount-refund-reviews",
            )
            report_path = "/api/v1/reports/store-profit-loss"

            def confirm_refund(amount, day, key):
                current = call("GET", refund_path)
                return call(
                    "POST",
                    refund_path,
                    {
                        "amount": amount,
                        "refunded_on": day,
                        "order_revision_no": current["order_revision_no"],
                        "expected_refund_count": current["expected_refund_count"],
                        "request_key": key,
                    },
                )

            first = confirm_refund("108", "2026-10-08", "amount-refund-oct")
            confirm_refund("12", "2026-11-05", "amount-refund-nov")

            def profit(month, suffix=""):
                return call("GET", report_path + suffix, month=month, store_id=shop)

            def product_figures(month):
                return {
                    item["product_id"]: tuple(
                        Decimal(item[key])
                        for key in (
                            "revenue_cny",
                            "refunds_cny",
                            "gross_profit_cny",
                        )
                    )
                    for item in self.product_margin(shop, month)["items"]
                }

            def queue():
                return call(
                    "GET",
                    f"/api/v1/stores/{shop}/orders",
                    amount_refund_review_pending=True,
                )["items"]

            def stock_facts():
                with self.engine.connect() as connection:
                    return [
                        connection.execute(
                            select(table)
                            .where(table.c.product_id.in_(products))
                            .order_by(*table.primary_key)
                        ).all()
                        for table in (
                            tables[name]
                            for name in (
                                "inventory_batch",
                                "stock_movement",
                                "fifo_revision",
                                "sale_cost_detail",
                                "stock_shortage",
                            )
                        )
                    ]

            def review_input(history, action):
                return {
                    "action": action,
                    "reason": "已逐笔核对实际退款凭证",
                    "request_key": f"amount-refund-{action}",
                    "refunds": [
                        {"refund_id": item["refund_id"], "revision": item["revision"]}
                        for item in history["refunds"]
                    ],
                }

            frozen = {}
            for month in (sale_month, refund_month, later_month):
                self.zero_expenses(shop, month)
                preview = profit(month, "/confirmation")
                frozen[month] = call(
                    "POST",
                    report_path + "/confirmation",
                    {
                        "preview_version": preview["preview_version"],
                        "request_key": f"amount-conflict-confirm-{month}",
                    },
                    month=month,
                    store_id=shop,
                )
            original_margin = {month: product_figures(month) for month in frozen}
            stock = stock_facts()
            costs = self.costs({"order_id": order_id})
            self.assertEqual(Decimal(costs["total_cost"]), 80)
            self.assertEqual(Decimal(profit(sale_month)["operating_profit_cny"]), 70)

            sync("90", 1)
            sync("90", 1)
            self.assertEqual(queue(), [])
            self.assertEqual(sync("90", 2).outcomes["refund_amount_review_pending"], 1)
            sync("90", 2)
            sync("90", 3)
            self.assertEqual([item["id"] for item in queue()], [order_id])
            history = call("GET", review_path)
            (task,) = history["items"]
            self.assertEqual(
                (
                    Decimal(task["old_amount"]),
                    Decimal(task["proposed_amount"]),
                    Decimal(task["observed_refund_total"]),
                    history["can_adopt"],
                ),
                (150, 90, 120, False),
            )
            target = f"{review_path}/{task['revision']}/review"
            body = review_input(history, "adopt")
            denied = outside.post(target, json=body)
            self.assertEqual(
                (denied.status_code, denied.json()),
                (403, {"code": "refund_permission_denied"}),
            )
            incompatible = finance.post(target, json=body)
            self.assertEqual(
                (incompatible.status_code, incompatible.json()),
                (409, {"code": "sale_amount_below_refunds"}),
            )
            for month, saved in frozen.items():
                self.assertEqual(profit(month), saved["report"])
                self.assertEqual(product_figures(month), original_margin[month])
                self.assertEqual(len(profit(month, "/versions")["items"]), 1)

            self.assertEqual(sync("85", 4).outcomes["refund_amount_review_pending"], 1)
            stale = finance.post(target, json=body)
            self.assertEqual(
                (stale.status_code, stale.json()),
                (409, {"code": "sale_amount_review_conflict"}),
            )
            replacement = call("GET", review_path)
            self.assertEqual(
                [item["state"] for item in replacement["items"]],
                ["pending", "superseded"],
            )
            kept_path = f"{review_path}/{replacement['items'][0]['revision']}/review"
            kept = call("POST", kept_path, review_input(replacement, "keep"))
            self.assertEqual(
                (kept["state"], kept["action"], kept["applied_revision"]),
                ("reviewed", "keep", None),
            )
            sync("85", 5)
            self.assertEqual(queue(), [])
            self.assertEqual(profit(sale_month), frozen[sale_month]["report"])

            sync("90", 6)
            history = call("GET", review_path)
            self.assertEqual(
                [item["state"] for item in history["items"]],
                ["pending", "reviewed", "superseded"],
            )
            target = f"{review_path}/{history['items'][0]['revision']}/review"
            sync("90", 7)
            correction = {
                "amount": "78",
                "refunded_on": "2026-10-08",
                "expected_revision": first["revision"],
                "reason": "核对实际退款凭据后更正金额",
                "request_key": "amount-conflict-fix-refund",
            }
            item_path = f"{refund_path}/{first['refund_id']}"
            corrected = call("PUT", item_path, correction)
            self.assertEqual(Decimal(profit(refund_month)["operating_profit_cny"]), -78)
            self.assertEqual(profit(sale_month), frozen[sale_month]["report"])
            self.assertEqual(profit(later_month), frozen[later_month]["report"])
            stale_refunds = finance.post(target, json=review_input(history, "adopt"))
            self.assertEqual(
                (stale_refunds.status_code, stale_refunds.json()),
                (409, {"code": "sale_amount_review_refunds_changed"}),
            )
            rechecked = call("GET", review_path)
            self.assertEqual(
                (Decimal(rechecked["confirmed_refund_total"]), rechecked["can_adopt"]),
                (90, True),
            )
            with self.engine.connect() as connection:
                cursor = connection.scalar(
                    select(order.c.source_version).where(order.c.id == int(order_id))
                )
            barrier = Barrier(2)

            def approve(_):
                barrier.wait(timeout=10)
                return call("POST", target, review_input(rechecked, "adopt"))

            with ThreadPoolExecutor(max_workers=2) as pool:
                applied, replay = sorted(
                    pool.map(approve, range(2)), key=lambda item: item["duplicate"]
                )
            self.assertEqual(replay, {**applied, "duplicate": True})
            self.assertEqual(
                (
                    applied["state"],
                    applied["action"],
                    Decimal(applied["reviewed_refund_total"]),
                ),
                ("reviewed", "adopt", 90),
            )
            with self.engine.connect() as connection:
                self.assertEqual(
                    connection.scalar(
                        select(order.c.source_version).where(
                            order.c.id == int(order_id)
                        )
                    ),
                    cursor,
                )
            sync("90", 7)
            sync("90", 8)
            self.assertEqual(queue(), [])
            after = profit(sale_month)
            self.assertEqual(
                tuple(
                    Decimal(after[key])
                    for key in (
                        "revenue_cny",
                        "net_sales_cost_cny",
                        "operating_profit_cny",
                    )
                ),
                (90, 80, 10),
            )
            self.assertEqual(
                product_figures(sale_month),
                dict(zip(map(str, products), ((60, 0, 20), (30, 0, -10)), strict=True)),
            )
            self.assertEqual(
                product_figures(refund_month),
                dict(
                    zip(map(str, products), ((0, 52, -52), (0, 26, -26)), strict=True)
                ),
            )
            self.assertEqual(product_figures(later_month), original_margin[later_month])
            self.assertEqual(stock_facts(), stock)
            self.assertEqual(
                self.costs({"order_id": order_id}),
                {**costs, "order_amount": after["revenue_cny"]},
            )
            self.assertEqual(
                [len(profit(month, "/versions")["items"]) for month in frozen],
                [2, 2, 1],
            )
            for month, saved in frozen.items():
                version = saved["version"]["revision_id"]
                self.assertEqual(
                    profit(month, f"/versions/{version}")["report"], saved["report"]
                )
            over = finance.put(
                item_path,
                json={
                    **correction,
                    "amount": "79",
                    "expected_revision": corrected["revision"],
                    "request_key": "amount-conflict-exceeds-current",
                },
            )
            self.assertEqual(
                (over.status_code, over.json()),
                (409, {"code": "refund_amount_requires_review"}),
            )

        print(
            "AMOUNT VS REFUNDS: one task, original September proceeds 150 until approval, then 90; FIFO 80 unchanged; "
            "October reflects approved refund 108->78, November stays 12; frozen report versions 1/1/1 preserved"
        )

    def test_jingzhi_amount_only_correction_reallocates_revenue_without_touching_fifo(
        self,
    ):
        store_key = "AMOUNT-CORRECTION-SHOP"
        shop = self.seed_cny_store(store_key)
        sku_a, sku_b, sku_gift, combo = (
            "AMOUNT-A",
            "AMOUNT-B",
            "AMOUNT-GIFT",
            "AMOUNT-COMBO",
        )
        product_a, product_b, gift = [
            self.seed_product(sku, stores=(shop,)) for sku in (sku_a, sku_b, sku_gift)
        ]
        products = (product_a, product_b, gift)
        tables = Tables(self.engine)
        rules, parts = tables["sku_rule"], tables["sku_component"]
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            rule_id = connection.execute(
                rules.insert().values(
                    store_id=shop,
                    sales_sku=combo,
                    revision=1,
                    effective_at=START,
                    status="active",
                )
            ).inserted_primary_key[0]
            connection.execute(
                parts.insert(),
                [
                    {
                        "rule_id": rule_id,
                        "product_id": product,
                        "component_role": role,
                        "units_per_pack": qty,
                    }
                    for product, role, qty in (
                        (product_a, "sale", 2),
                        (product_b, "sale", 1),
                        (product_a, "gift", 1),
                        (gift, "gift", 1),
                    )
                ],
            )
        for product, price in zip(products, ("10", "20", "3"), strict=True):
            self.success(
                "POST",
                RECEIPTS,
                self.receipt(
                    product,
                    f"AMOUNT-CORRECTION-LOT-{product}",
                    1,
                    20,
                    price,
                    received_at="2026-09-26T09:00:00+08:00",
                ),
            )
        finance = self.cancellation_client(
            shop,
            costs=False,
            extra_permissions=(
                "sales.orders.read",
                "reports.profit_loss.read",
                "reports.profit_loss.confirm",
                "reports.product_margin.read",
                "expenses.payroll",
            ),
        )
        report = "/api/v1/reports/store-profit-loss"
        sale_month, following_month = "2026-09", "2026-10"
        external_no = "AMOUNT-ONLY-ORDER"
        price, modified, refund_code = "210.00", "2026-12-02 10:00:00", "0"

        def respond(request):
            if request.url.path.endswith("/order/page"):
                data = {
                    "total": 1,
                    "records": [
                        {
                            "orderNo": external_no,
                            "shopOrderNo": f"PL-{external_no}",
                            "shopSource": "demo",
                            "payTime": "2026-09-28 10:00:00",
                            "modifyTime": modified,
                            "goodsNumber": 3,
                            "orderPrice": price,
                            "labelRefund": refund_code,
                            "orderStatusDesc": "已发货",
                        }
                    ],
                }
            else:
                self.assertTrue(request.url.path.endswith("/order/goods"))
                data = [
                    {
                        "orderNo": external_no,
                        "shopOrderNo": f"PL-{external_no}",
                        "shopSource": "demo",
                        "shopUid": store_key,
                        "goodsNo": key,
                        "skuCode": sku,
                        "goodsCount": count,
                        "labelRefund": refund_code,
                    }
                    for key, sku, count in (("combo", combo, 2), ("one", sku_a, 1))
                ]
            return httpx.Response(200, json={"success": True, "code": 0, "data": data})

        def report_call(method, suffix="", month=sale_month, body=None):
            response = finance.request(
                method,
                report + suffix,
                params={"store_id": shop, "month": month},
                json=body,
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def inventory_facts():
            with self.engine.connect() as connection:
                return {
                    name: connection.execute(
                        select(table)
                        .where(table.c.product_id.in_(products))
                        .order_by(*table.primary_key)
                    ).all()
                    for name in (
                        "inventory_batch",
                        "stock_movement",
                        "fifo_revision",
                        "sale_cost_detail",
                        "stock_shortage",
                    )
                    for table in (tables[name],)
                }

        def margin_amounts():
            margins = {
                row["product_id"]: row
                for row in self.product_margin(shop, sale_month)["items"]
            }
            return [
                (
                    line["sale_units"],
                    line["gift_units"],
                    Decimal(line["revenue_cny"]),
                    Decimal(line["fifo_sales_cost_cny"]),
                    Decimal(line["gross_profit_cny"]),
                )
                for line in (margins[str(product)] for product in products)
            ]

        def store_amounts(month=sale_month):
            result = report_call("GET", month=month)
            return tuple(
                Decimal(result[key])
                for key in (
                    "revenue_cny",
                    "net_sales_cost_cny",
                    "gross_profit_cny",
                    "operating_profit_cny",
                )
            )

        settings = JingzhiSettings(
            "offline-token", account="sale-amount-worker", history_days=0
        )
        with JingzhiClient(settings, transport=httpx.MockTransport(respond)) as client:
            worker = JingzhiWorker(self.engine, tables, client, settings, "fifo-test")
            window = (datetime(2026, 12, 1, 16), datetime(2026, 12, 2, 15, 59, 59))

            def sync():
                run = worker.run("orders", window)
                self.assertIsNone(run.error)
                return run

            self.assertEqual(sync().applied_count, 1)
            order, revision, component = (
                tables[name]
                for name in ("sales_order", "sales_order_revision", "sales_component")
            )
            with self.engine.connect() as connection:
                initial = (
                    connection.execute(
                        select(order).where(
                            order.c.source_account_id == worker.account_id,
                            order.c.external_order_no == external_no,
                        )
                    )
                    .mappings()
                    .one()
                )
            sale = {"order_id": str(initial["id"])}
            original_cost = self.costs(sale)
            balances = [7, 2, 2]
            for product, sold in zip(products, balances, strict=True):
                self.balance(product, 20 - sold, 20 - sold)
            ledger = inventory_facts()
            self.assertEqual(
                margin_amounts(),
                [(5, 2, 150, 70, 80), (2, 0, 60, 40, 20), (0, 2, 0, 6, -6)],
            )
            self.zero_expenses(shop, sale_month)
            self.zero_expenses(shop, following_month)
            preview = report_call("GET", "/confirmation")
            original = report_call(
                "POST",
                "/confirmation",
                body={
                    "request_key": "sale-amount-first-month",
                    "preview_version": preview["preview_version"],
                },
            )
            after_month = report_call("GET", month=following_month)
            self.assertEqual(store_amounts(), (210, 116, 94, 94))

            # Retroactive master-data changes must not reinterpret this posted sale.
            with self.engine.begin() as connection:
                parallel = connection.execute(
                    rules.insert().values(
                        store_id=shop,
                        sales_sku=combo,
                        revision=2,
                        effective_at=datetime(2026, 9, 27),
                        status="active",
                    )
                ).inserted_primary_key[0]
                connection.execute(
                    parts.insert().values(
                        rule_id=parallel,
                        product_id=product_b,
                        component_role="sale",
                        units_per_pack=1,
                    )
                )
                connection.execute(
                    tables["store_currency_revision"]
                    .insert()
                    .values(
                        store_id=shop,
                        revision=2,
                        effective_from=date(2026, 9, 1),
                        currency="USD",
                        recorded_by=1,
                        recorded_at=START,
                        request_key="amount-correction-retro-currency",
                    )
                )

            price = "245.01"
            self.assertEqual(sync().outcomes["source_version_conflict"], 1)
            self.assertEqual(self.costs(sale), original_cost)
            self.assertEqual(
                report_call("GET", "/versions")["items"], [original["version"]]
            )
            modified = "2026-12-02 11:00:00"
            self.assertEqual(sync().applied_count, 1)
            self.assertEqual(
                margin_amounts(),
                [
                    (5, 2, Decimal("175.01"), 70, Decimal("105.01")),
                    (2, 0, 70, 40, 30),
                    (0, 2, 0, 6, -6),
                ],
            )
            self.assertEqual(
                store_amounts(),
                (Decimal("245.01"), 116, Decimal("129.01"), Decimal("129.01")),
            )
            self.assertEqual(report_call("GET", month=following_month), after_month)
            self.assertEqual(
                {**original_cost, "order_amount": "245.010000"}, self.costs(sale)
            )
            self.assertEqual(inventory_facts(), ledger)

            with self.engine.connect() as connection:
                active = (
                    connection.execute(select(order).where(order.c.id == initial["id"]))
                    .mappings()
                    .one()
                )
                applied = (
                    connection.execute(
                        select(revision).where(
                            revision.c.order_id == initial["id"],
                            revision.c.revision_no == active["applied_revision_no"],
                        )
                    )
                    .mappings()
                    .one()
                )
                split = connection.execute(
                    select(
                        component.c.product_id,
                        component.c.component_role,
                        func.sum(component.c.revenue_basis_units),
                        func.sum(component.c.allocated_revenue),
                    )
                    .where(
                        component.c.order_id == initial["id"],
                        component.c.revision_no == active["applied_revision_no"],
                    )
                    .group_by(component.c.product_id, component.c.component_role)
                ).all()
            self.assertEqual(active["stock_revision_no"], initial["stock_revision_no"])
            self.assertNotEqual(
                active["applied_revision_no"], active["stock_revision_no"]
            )
            self.assertEqual(
                (applied["currency"], applied["unallocated_revenue"]), ("CNY", 0)
            )
            self.assertEqual(
                {(row[0], row[1]): tuple(row[2:]) for row in split},
                {
                    (product_a, "sale"): (5, Decimal("175.01")),
                    (product_b, "sale"): (2, 70),
                    (product_a, "gift"): (0, 0),
                    (gift, "gift"): (0, 0),
                },
            )
            versions = report_call("GET", "/versions")["items"]
            self.assertEqual(
                [(row["version_no"], row["reason_code"]) for row in versions],
                [(2, "sales_amount_change"), (1, "confirmation")],
            )
            self.assertEqual(versions[1], original["version"])
            self.assertEqual(
                report_call("GET", f"/versions/{original['version']['revision_id']}")[
                    "report"
                ],
                original["report"],
            )
            self.assertEqual(sync().outcomes["duplicate"], 1)
            modified = "2026-12-02 12:00:00"
            self.assertEqual(sync().outcomes["duplicate"], 1)
            self.assertEqual(report_call("GET", "/versions")["items"], versions)
            self.assertEqual(inventory_facts(), ledger)
            with self.engine.connect() as connection:
                self.assertEqual(
                    connection.scalar(
                        select(func.count())
                        .select_from(revision)
                        .where(
                            revision.c.order_id == initial["id"],
                            revision.c.state == "amount_amended",
                        )
                    ),
                    1,
                )
                self.assertEqual(
                    connection.scalar(
                        select(order.c.applied_revision_no).where(
                            order.c.id == initial["id"],
                        )
                    ),
                    active["applied_revision_no"],
                )

            # A later refund uses the updated amount and the matching frozen units,
            # while an accompanying orderPrice change is never applied as a sale adjustment.
            modified, price, refund_code = "2026-12-02 13:00:00", "200.00", "2"
            self.assertEqual(sync().applied_count, 0)
            refund_path = f"/api/v1/sales-orders/{initial['id']}/refunds"
            context = self.success("GET", refund_path)
            self.assertEqual(
                (Decimal(context["original_amount"]), context["currency"]),
                (Decimal("245.01"), "CNY"),
            )
            refund = self.success(
                "POST",
                refund_path,
                {
                    "amount": "7.00",
                    "refunded_on": "2026-10-02",
                    "order_revision_no": context["order_revision_no"],
                    "expected_refund_count": 0,
                    "request_key": "sale-amount-following-refund",
                },
            )
            self.assertEqual(
                (refund["total_units"], Decimal(refund["allocated_amount"])), (7, 7)
            )
            self.assertEqual(report_call("GET", "/versions")["items"], versions)
            self.assertEqual(inventory_facts(), ledger)
        print(
            "SALE AMOUNT 210.00 -> 245.01; product revenue 150/60 -> 175.01/70; "
            "FIFO 116 unchanged; operating profit 94.00 -> 129.01; monthly versions 1/2 verified"
        )

    def test_shortage_estimate_and_receipt_replaces_estimate(self) -> None:
        product = self.seed_product("SHORT-SKU")
        self.success("POST", RECEIPTS, self.receipt(product, "SHORT-B01", 1, 2, "10"))
        order = self.success("POST", SYNC, self.order("SHORT-SKU", "SHORT-ORDER", 2, 5))
        estimate = self.costs(order)
        self.assertEqual(
            (
                estimate["cost_state"],
                estimate["unmatched_qty"],
                Decimal(estimate["total_cost"]),
            ),
            ("estimated", 3, Decimal(50)),
        )
        self.balance(product, -3, 0, 3)
        self.success("POST", RECEIPTS, self.receipt(product, "SHORT-B02", 3, 4, "20"))
        actual = self.costs(order)
        self.assertEqual(
            (
                actual["cost_state"],
                actual["unmatched_qty"],
                Decimal(actual["actual_cost"]),
            ),
            ("actual", 0, Decimal(80)),
        )
        self.assertTrue(actual["components"][0]["allocations"][-1]["from_shortage"])
        self.balance(product, 1, 1)

    def test_rounding_preserves_purchase_total(self) -> None:
        product = self.seed_product("ROUND-SKU")
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(product, "ROUND-01", 1, 3, "10", other_cost="0.01"),
        )
        first = self.success(
            "POST", SYNC, self.order("ROUND-SKU", "ROUND-ORDER-1", 2, 2)
        )
        last = self.success(
            "POST", SYNC, self.order("ROUND-SKU", "ROUND-ORDER-2", 3, 1)
        )
        costs = [Decimal(self.costs(order)["actual_cost"]) for order in (first, last)]
        self.assertEqual(costs, [Decimal("20.006667"), Decimal("10.003333")])
        self.assertEqual(sum(costs), Decimal("30.01"))
        self.balance(product, 0, 0)

    def test_workspace_scope_and_cost_visibility(self) -> None:
        product = self.seed_product("WORKSPACE-SCOPE")
        self.success(
            "POST",
            RECEIPTS,
            self.receipt(product, "WORKSPACE-READ-BATCH", 1, 3, "19.25"),
        )
        tables = Tables(self.engine)
        with self.engine.connect() as connection:
            transaction = connection.begin()
            try:
                actor = connection.execute(
                    tables["app_user"]
                    .insert()
                    .values(
                        login_name="workspace-test-scope",
                        display_name="工作台验收",
                        status="active",
                        locale="zh-CN",
                    )
                ).inserted_primary_key[0]
                for code, kind in (
                    ("sales.orders.read", "store"),
                    ("inventory.read", "global"),
                ):
                    role = connection.execute(
                        tables["role"]
                        .insert()
                        .values(code=f"test-{code}", name=code, status="active")
                    ).inserted_primary_key[0]
                    register = tables["permission"]
                    permission = connection.scalar(
                        select(register.c.id).where(register.c.code == code)
                    )
                    if permission is None:
                        permission = connection.execute(
                            register.insert().values(code=code, scope_type=kind)
                        ).inserted_primary_key[0]
                    connection.execute(
                        tables["role_permission"]
                        .insert()
                        .values(role_id=role, permission_id=permission)
                    )
                    binding = connection.execute(
                        tables["user_role"]
                        .insert()
                        .values(
                            user_id=actor,
                            role_id=role,
                            store_scope="selected" if kind == "store" else "all",
                        )
                    ).inserted_primary_key[0]
                    if kind == "store":
                        connection.execute(
                            tables["user_role_store"]
                            .insert()
                            .values(user_role_id=binding, store_id=1)
                        )
                reader = connection, tables, actor
                self.assertEqual(
                    [item["id"] for item in workspace(reader)["stores"]], ["1"]
                )
                with self.assertRaisesRegex(
                    BusinessError, "workspace_permission_denied"
                ):
                    orders(reader, store_id=2)
                row = batches(reader, search="WORKSPACE-READ-BATCH")["items"][0]
                self.assertEqual(row["remaining_qty"], 3)
                self.assertNotIn("unit_cost", row)
                self.assertNotIn("purchase_price", row)
            finally:
                transaction.rollback()

    def test_invalid_split_rolls_back_whole_order(self) -> None:
        product = self.seed_product("ROLLBACK-SKU")
        self.seed_product("ROLLBACK-OVERFLOW", units_per_pack=2)
        self.success("POST", RECEIPTS, self.receipt(product, "ROLLBACK-B01", 1, 4, "8"))
        payload = self.order("ROLLBACK-SKU", "ROLLBACK-ORDER", 2, 2)
        payload["lines"].append(
            {
                "source_line_key": "002",
                "sales_sku": "ROLLBACK-OVERFLOW",
                "packs": 2_147_483_647,
            }
        )
        self.assertEqual(
            self.request("POST", SYNC, payload),
            (422, {"code": "component_quantity_out_of_range"}),
        )
        self.balance(product, 4, 4)
        with self.engine.connect() as connection:
            self.assertIsNone(
                connection.scalar(
                    text(
                        "SELECT id FROM sales_order WHERE external_order_no='ROLLBACK-ORDER'"
                    )
                )
            )
        payload["lines"].pop()
        posted = self.success("POST", SYNC, payload)
        self.assertEqual(Decimal(self.costs(posted)["actual_cost"]), Decimal(16))
        self.balance(product, 2, 2)

    def test_authorized_shop_rollups(self) -> None:
        store_a, store_b, store_c = (
            self.seed_cny_store(f"rollup-{key}") for key in "abc"
        )
        product = self.seed_product("ROLLUP-SKU", stores=(store_a, store_b, store_c))
        self.success(
            "POST", RECEIPTS, self.receipt(product, "ROLLUP-BATCH", 1, 10, "10")
        )
        orders_by_shop = {}
        for shop, key, amount, quantity in (
            (store_a, "A", "125.50", 2),
            (store_b, "B", "74.50", 1),
            (store_c, "C", "1000.00", 1),
        ):
            orders_by_shop[shop] = self.success(
                "POST",
                SYNC,
                self.order(
                    "ROLLUP-SKU",
                    f"SCOPED-ROLLUP-{key}",
                    2,
                    quantity,
                    store_id=shop,
                    order_price=amount,
                ),
            )["order_id"]
        tables = app.state.tables
        password = secrets.token_urlsafe(20)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            history_at = datetime(2026, 12, 21, 11)
            history_checkpoint = connection.execute(
                tables["sync_checkpoint"].insert().values(
                    source_account_id=1, stream="order_history"
                )
            ).lastrowid
            connection.execute(
                tables["sync_run"].insert().values(
                    checkpoint_id=history_checkpoint,
                    window_start=history_at - timedelta(days=3),
                    window_end=history_at,
                    run_mode="scheduled",
                    request_key="scoped-history-status",
                    lease_version=1,
                    started_at=history_at,
                    ended_at=history_at + timedelta(seconds=1),
                    status="succeeded",
                    read_count=8,
                )
            )
            actor = connection.execute(
                tables["app_user"]
                .insert()
                .values(
                    login_name="rollup-reader",
                    display_name="分店汇总验收",
                    locale="zh-CN",
                    status="active",
                )
            ).lastrowid
            set_password(
                connection,
                tables,
                actor,
                "rollup-reader",
                hash_password(SecretStr(password)),
            )
            for key, permissions, stores in (
                (
                    "rollup-orders-and-margin",
                    [
                        "sales.orders.read",
                        "reports.product_margin.read",
                        "reports.profit_loss.read",
                    ],
                    (store_a, store_b),
                ),
                ("rollup-payroll", ["expenses.payroll"], (store_a, store_b)),
                ("rollup-profit-only", ["reports.profit_loss.read"], (store_c,)),
            ):
                role = connection.execute(
                    tables["role"].insert().values(code=key, name=key, status="active")
                ).lastrowid
                replace_permissions(connection, tables, role, permissions)
                assignment = connection.execute(
                    tables["user_role"]
                    .insert()
                    .values(user_id=actor, role_id=role, store_scope="selected")
                ).lastrowid
                connection.execute(
                    tables["user_role_store"].insert(),
                    [{"user_role_id": assignment, "store_id": shop} for shop in stores],
                )
        with httpx.Client(base_url=self.base, headers={"Origin": self.base}) as browser:
            self.assertEqual(
                browser.post(
                    "/api/v1/auth/login",
                    json={"login_name": "rollup-reader", "password": password},
                ).status_code,
                204,
            )
            listed = browser.get(
                "/api/v1/workspace/orders", params={"search": "SCOPED-ROLLUP"}
            )
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(
                {row["id"] for row in listed.json()["items"]},
                {orders_by_shop[store_a], orders_by_shop[store_b]},
            )
            self.assertEqual(
                browser.get(f"/api/v1/stores/{store_c}/orders").status_code, 403
            )
            self.assertEqual(
                browser.get(
                    f"/api/v1/sales-orders/{orders_by_shop[store_c]}"
                ).status_code,
                403,
            )
            month = {"month": "2026-12"}
            profit = browser.get(
                "/api/v1/reports/store-profit-loss/summary", params=month
            )
            margin = browser.get("/api/v1/reports/product-margin/summary", params=month)
            expected = {str(store_a), str(store_b)}
            for response in (profit, margin):
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(
                    {row["store_id"] for row in result["stores"]}, expected
                )
                gross = Decimal(result["totals"]["gross_profit_cny"])
                self.assertEqual(gross, Decimal("170.00"))
                self.assertEqual(
                    gross,
                    sum(
                        Decimal(row["amounts"]["gross_profit_cny"])
                        for row in result["stores"]
                    ),
                )
            self.assertEqual(len(margin.json()["items"]), 1)
            self.assertEqual(margin.json()["items"][0]["product_id"], str(product))
            sync = browser.get("/api/v1/workspace/jingzhi/orders")
            self.assertEqual(sync.status_code, 200, sync.text)
            self.assertNotIn("read_count", sync.json())
            history = browser.get("/api/v1/workspace/jingzhi/order_history")
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual(history.json()["status"], "succeeded")
            self.assertIsNotNone(history.json()["last_success_at"])
            self.assertTrue(
                {"read_count", "applied_count", "pending_mappings"}.isdisjoint(history.json())
            )
            self.seed_product("ROLLUP-PENDING", stores=(store_b,))
            self.success("POST", SYNC, self.order(
                "ROLLUP-PENDING", "SCOPED-ROLLUP-PENDING", 3, 1, store_id=store_b
            ))
            pending = browser.get("/api/v1/reports/store-profit-loss/summary", params=month)
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["status"], "pending")
            self.assertIsNone(pending.json()["totals"]["gross_profit_cny"])

    def test_super_admin_role_protects_accounts_and_delegation(self) -> None:
        tables = app.state.tables
        admin_login, delegate_login = "test-system-super", "test-delegate-admin"
        password = secrets.token_urlsafe(20)
        with self.engine.begin() as connection:
            register_permissions(connection, tables)
            admin, delegate = [
                connection.execute(
                    tables["app_user"]
                    .insert()
                    .values(
                        login_name=name,
                        display_name=name,
                        locale="zh-CN",
                        status="active",
                    )
                ).lastrowid
                for name in (admin_login, delegate_login)
            ]
            for actor, name in ((admin, admin_login), (delegate, delegate_login)):
                set_password(
                    connection, tables, actor, name, hash_password(SecretStr(password))
                )
            role = connection.execute(
                tables["role"]
                .insert()
                .values(code="delegation-fixture", name="权限维护验收", status="active")
            ).lastrowid
            replace_permissions(connection, tables, role, [ACCESS_MANAGE])
            connection.execute(
                tables["user_role"]
                .insert()
                .values(user_id=delegate, role_id=role, store_scope="all")
            )
            grant_first_super_admin(connection, tables, admin_login)
            grant_first_super_admin(connection, tables, admin_login)
            protected_role = connection.scalar(
                select(tables["role"].c.id).where(
                    tables["role"].c.system_admin.is_(True)
                )
            )

        def release_protected_fixture():
            with self.engine.begin() as connection:
                connection.execute(
                    tables["user_role"]
                    .delete()
                    .where(tables["user_role"].c.role_id == protected_role)
                )
                connection.execute(
                    tables["role"].delete().where(tables["role"].c.id == protected_role)
                )

        self.addCleanup(release_protected_fixture)
        with httpx.Client(base_url=self.base, headers={"Origin": self.base}) as browser:

            def login(name):
                response = browser.post(
                    "/api/v1/auth/login",
                    json={"login_name": name, "password": password},
                )
                self.assertEqual(response.status_code, 204, response.text)

            login(delegate_login)
            secured = browser.get(f"/api/v1/admin/users/{admin}").json()
            change = browser.put(
                f"/api/v1/admin/users/{admin}/status",
                json={"revision": secured["revision"], "status": "disabled"},
            )
            self.assertEqual(
                (change.status_code, change.json()["code"]),
                (403, "super_admin_protected"),
            )
            attempt = browser.post(
                "/api/v1/admin/roles",
                json={
                    "code": "outside-delegation",
                    "name": "未授权角色",
                    "permissions": ["expenses.payroll"],
                },
            )
            self.assertEqual(
                (attempt.status_code, attempt.json()["code"]),
                (403, "access_delegation_denied"),
            )
            attempt = browser.post(
                "/api/v1/admin/users",
                json={
                    "login_name": "unauthorized-super",
                    "display_name": "权限验收",
                    "password": password,
                    "roles": [
                        {
                            "role_id": str(protected_role),
                            "store_scope": "all",
                            "store_ids": [],
                        }
                    ],
                },
            )
            self.assertEqual(
                (attempt.status_code, attempt.json()["code"]),
                (403, "super_admin_protected"),
            )

            login(admin_login)
            context = browser.get("/api/v1/workspace").json()
            self.assertTrue(context["system_admin"])
            self.assertIn("catalog.read", context["permissions"])
            self.assertTrue(
                all(
                    "expenses.payroll" in shop["permissions"]
                    for shop in context["stores"]
                )
            )
            revoke = browser.put(
                f"/api/v1/admin/users/{admin}",
                json={
                    "display_name": admin_login,
                    "locale": "zh-CN",
                    "revision": secured["revision"],
                    "roles": [],
                },
            )
            self.assertEqual(
                (revoke.status_code, revoke.json()["code"]), (409, "last_super_admin")
            )

        previous_login = app.state.login_name
        try:
            app.state.login_name = admin_login
            service_context = self.success("GET", "/api/v1/workspace")
            self.assertFalse(service_context["system_admin"])
            self.assertEqual(service_context["permissions"], [])
        finally:
            app.state.login_name = previous_login


if __name__ == "__main__":
    unittest.main()
