import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import asyncpg

from fifo_app.oa_archive_forms import (
    LATIN_GO_DEPARTMENT_ID,
    OA_CHINA_SALARY_EXPENSE,
    OA_OFFICE_SPACE_EXPENSE,
    OA_OFFICE_SPACE_TABLE_ID,
    OA_SHARED_ADMIN_COMPONENT,
    archive_lines,
)
from fifo_app.oa_client import OaPostgresSettings, OaSettings
from fifo_app.oa_postgres import _APPROVED_FORMS, _TEMPLATE_IN_SCOPE
from fifo_app.operations import BusinessError


def field(name, value, **extra):
    return {"name": name, "value": value, **extra}


def details(*cells, label="明细", **extra):
    return field(label, [{"rowValue": list(cells)}], **extra)


class TestOaPostgres(unittest.TestCase):
    def test_old_database_settings_and_http_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "legacy.env"
            legacy.write_text(
                "OA_DB_HOST=archive.test\nOA_DB_DATABASE=archive\n"
                "OA_DB_USER=read_only\nOA_DB_PASSWORD='fixture test'\n"
                "OA_EXPENSE_API_CORP_ID=fixture-corp\nOA_EXPENSE_PROCESS_CODE=fixture-flow\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = OaSettings.load(legacy)
                self.assertIsInstance(settings, OaPostgresSettings)
                self.assertEqual(
                    (settings.port, settings.process_code), (5432, "fixture-flow")
                )
                self.assertEqual(settings.password, "fixture test")
                self.assertNotIn(settings.password, repr(settings))
                os.environ["OA_EXPENSE_API_BASE_URL"] = "https://oa.test"
                with self.assertRaisesRegex(BusinessError, "oa_config_missing"):
                    OaSettings.load(legacy)
                os.environ["OA_EXPENSE_API_TOKEN"] = "t" * 32
                self.assertIsInstance(OaSettings.load(legacy), OaSettings)

    def test_legacy_application_and_expense_months(self):
        august = date(2026, 8, 1)
        application = field("申请日期Fecha de solicitud", "2026-08-14")
        office_form = [
            application,
            field("管理支出Gastos de operación", OA_OFFICE_SPACE_EXPENSE),
            details(
                field("部门", "场地", extendValue=[{"id": LATIN_GO_DEPARTMENT_ID}]),
                field("费用明细Detalle de gastos", "租金Alquiler"),
                field("金额（元）Monto (yuan)", "100.01"),
                id=OA_OFFICE_SPACE_TABLE_ID,
            ),
        ]
        office = list(archive_lines(office_form, date(2026, 9, 2), august, august))
        self.assertEqual(
            [(row.month, row.amount) for row in office], [(august, Decimal("100.01"))]
        )

        salary_form = [
            application,
            field("管理支出Gastos de operación", OA_CHINA_SALARY_EXPENSE),
            details(field("部门", "甲店"), field("金额（元）", "15.20")),
            details(field("部门", "乙店"), field("币种", "MXN"), field("金额", "99")),
        ]
        salary = list(archive_lines(salary_form, date(2026, 9, 2), august, august))
        self.assertEqual(
            [(row.department, row.amount, row.warning) for row in salary],
            [
                ("甲店", Decimal("15.20"), None),
                ("乙店", None, "EXPENSE_CURRENCY_UNSUPPORTED"),
            ],
        )

        admin_form = [
            field(OA_SHARED_ADMIN_COMPONENT, "600"),
            field("费用所属月份", "2026年8月"),
            field("事项说明", "2026年9月审批"),
            details(field("部门", "甲店")),
            details(field("部门", "乙店")),
            details(field("部门", "甲店")),
        ]
        admin = list(archive_lines(admin_form, date(2026, 9, 2), august, august))
        self.assertEqual(
            sorted((row.department, row.month, row.amount) for row in admin),
            [
                ("乙店", august, Decimal(600)),
                ("甲店", august, Decimal(600)),
            ],
        )
        september = date(2026, 9, 1)
        self.assertEqual(
            list(archive_lines(admin_form, september, september, september)), []
        )

    def test_payroll_supplement_months_and_company_amount(self):
        december, january = date(2026, 12, 1), date(2027, 1, 1)
        filed = date(2027, 1, 16)
        tax = [
            field("税费Impuestos", "个人所得税"),
            details(
                field("部门", "甲店"), field("金额（元）", "20"), label="薪酬税费总支出"
            ),
        ]
        company = [
            field("管理支出Gastos de operación", "社保+公积金"),
            details(
                field("部门", "甲店"),
                field("社保+公积金（公司）", "101"),
                field("社保+公积金（个人）", "37"),
                label="社保+公积金明细",
            ),
        ]
        (tax_line,) = archive_lines(tax, filed, december, january)
        (company_line,) = archive_lines(company, filed, december, january)
        self.assertEqual(
            (tax_line.kind, tax_line.month, tax_line.amount),
            ("individual_income_tax", december, Decimal(20)),
        )
        self.assertEqual(
            (company_line.kind, company_line.month, company_line.amount),
            ("employer_contributions", january, Decimal(101)),
        )

    def test_salary_period_matches_oa_reporting_period(self):
        october, november = date(2026, 10, 1), date(2026, 11, 1)
        form = [
            field("申请日期Fecha de solicitud", "20261102"),
            field("管理支出Gastos de operación", OA_CHINA_SALARY_EXPENSE),
            details(field("部门", "甲店"), field("金额（元）", "2000")),
        ]
        explicit = [
            *form,
            field("费用所属月份", "2026年10月"),
            field("事项说明", "2026年11月工资"),
        ]
        self.assertEqual(list(archive_lines(explicit, None, november, november)), [])
        (salary,) = archive_lines(explicit, None, october, october)
        self.assertEqual((salary.month, salary.amount), (october, Decimal(2000)))
        (salary,) = archive_lines(
            [*form, field("事项说明", "申请发放2026年10月工资")],
            None,
            october,
            november,
        )
        self.assertEqual(salary.month, october)
        (salary,) = archive_lines(
            [*form, field("事项说明", "参考2026年10月工资标准")],
            None,
            october,
            november,
        )
        self.assertEqual(salary.month, november)
        (unknown,) = archive_lines(
            [*form, field("费用所属月份", "待核对")], None, october, november
        )
        self.assertEqual(
            (unknown.month, unknown.warning), (None, "APPLICATION_MONTH_UNRESOLVED")
        )

    def test_incomplete_department_and_salary_amount_are_reported(self):
        september = date(2026, 9, 1)
        management = [
            field(OA_SHARED_ADMIN_COMPONENT, "600"),
            field("费用所属月份", "2026-09"),
            details(field("部门", "甲店")),
            details(field("部门", "乙店", extendValue=[{"id": "1"}, {"id": "2"}])),
        ]
        lines = list(archive_lines(management, None, september, september))
        self.assertEqual([line.department for line in lines if line.amount], ["甲店"])
        self.assertEqual(
            [line.warning for line in lines if line.warning],
            ["EXPENSE_DETAIL_UNRESOLVED"],
        )
        salary = [
            field("申请日期Fecha de solicitud", "2026-09-07"),
            field("管理支出Gastos de operación", OA_CHINA_SALARY_EXPENSE),
            details(field("部门", "甲店"), field("金额", "100")),
            details(field("部门", "乙店"), field("金额", "")),
            details(field("部门", ""), field("金额", "0")),
        ]
        lines = list(archive_lines(salary, None, september, september))
        self.assertEqual(
            [(line.department, line.amount, line.warning) for line in lines],
            [
                ("甲店", Decimal(100), None),
                ("乙店", None, "PAYROLL_DETAIL_UNRESOLVED"),
            ],
        )


@unittest.skipUnless(
    os.environ.get("FIFO_TEST_OA_LIVE") == "1", "PostgreSQL SQL check is opt-in"
)
class TestOaPostgresQuery(unittest.IsolatedAsyncioTestCase):
    async def test_live_oa_postgres_filters_approvals_by_kind_and_period(self):
        settings = OaSettings.load()
        if not isinstance(settings, OaPostgresSettings):
            self.skipTest("requires the PostgreSQL source")

        def application(day):
            return field("申请日期Fecha de solicitud", day)

        def office(day):
            return [
                application(day),
                field("管理支出Gastos de operación", OA_OFFICE_SPACE_EXPENSE),
                field(OA_SHARED_ADMIN_COMPONENT, "0.00"),
            ]

        def salary(day, *extra):
            return [
                application(day),
                field("管理支出Gastos de operación", OA_CHINA_SALARY_EXPENSE),
                *extra,
            ]

        def admin(period_field, period_value):
            return [
                field(OA_SHARED_ADMIN_COMPONENT, "150"),
                field(period_field, period_value),
            ]

        fixture = [
            ("office", "expense", office("20260814"), "2026-09-05"),
            ("older-office", "expense", office("2026-07-14"), "2026-08-01"),
            (
                "late-salary",
                "expense",
                salary("2026-09-14", field("费用所属月份", "2026年8月")),
                "2026-09-16",
            ),
            (
                "next-month-salary",
                "expense",
                salary("2026-08-14", field("费用所属月份", "2026-09-01")),
                "2026-08-16",
            ),
            (
                "stated-in-note",
                "expense",
                salary("2026-09-14", field("事项说明", "发放2026年8月工资")),
                "2026-09-16",
            ),
            (
                "invalid-period",
                "expense",
                salary("2026-09-14", field("费用所属月份", "2026-07-32")),
                "2026-09-16",
            ),
            (
                "invalid-explicit-format",
                "expense",
                salary("2026-09-14", field("费用所属月份", "[]")),
                "2026-09-16",
            ),
            (
                "late-admin",
                "expense",
                admin("费用所属月份", "2026-08-20"),
                "2026-12-12",
            ),
            (
                "late-admin-note",
                "expense",
                admin("事项说明", "补记2026年\u00a08月管理费"),
                "2026-12-12",
            ),
            (
                "older-admin-note",
                "expense",
                admin("事项说明", "2026年7月管理费"),
                "2026-12-12",
            ),
            (
                "tax",
                "expense",
                [field("税费Impuestos", ["个人所得税"])],
                "2026-08-31 16:00:00+00",
            ),
            (
                "later-tax",
                "expense",
                [field("税费Impuestos", ["个人所得税"])],
                "2026-09-30 16:00:00+00",
            ),
            (
                "unrelated",
                "other",
                [
                    field("税费用途", "个人所得税"),
                    field("管理支出Gastos de operación", "设备采购"),
                    field("税费Impuestos", ["个人所得税"]),
                    field(OA_SHARED_ADMIN_COMPONENT, "0"),
                ],
                "2026-08-01",
            ),
        ]
        source = json.dumps(
            [
                {
                    "process_instance_id": identity,
                    "process_code": process,
                    "form_component_values": form,
                    "create_time": submitted,
                }
                for identity, process, form, submitted in fixture
            ]
        )

        def with_fixture(query, param):
            # Exercise the production SQL in a SELECT with synthetic rows only.
            return f"""
                WITH fixture AS (
                    SELECT fixture_rows.*, 'fixture-corp' AS corp_id, 'COMPLETED' AS status,
                           'agree' AS result, NULL::timestamptz AS deleted_at
                    FROM jsonb_to_recordset(${param}::jsonb) AS fixture_rows (
                        process_instance_id text, process_code text, form_component_values jsonb, create_time timestamptz
                    )
                )
            """ + query.replace("public.ding_approval_instance", "fixture")

        connection = await asyncpg.connect(
            host=settings.host,
            port=settings.port,
            database=settings.database,
            user=settings.user,
            password=settings.password,
            ssl=settings.sslmode,
            timeout=5,
            command_timeout=15,
        )
        try:
            async with connection.transaction(readonly=True):
                scope = (
                    OA_OFFICE_SPACE_EXPENSE,
                    OA_CHINA_SALARY_EXPENSE,
                    OA_SHARED_ADMIN_COMPONENT,
                )
                template = with_fixture(_TEMPLATE_IN_SCOPE, 6)
                self.assertFalse(
                    await connection.fetchval(
                        template, "fixture-corp", "other", *scope, source
                    )
                )
                self.assertTrue(
                    await connection.fetchval(
                        template, "fixture-corp", "expense", *scope, source
                    )
                )
                april, august = date(2026, 4, 1), date(2026, 8, 1)
                rows = with_fixture(_APPROVED_FORMS, 10)
                for month, expected in (
                    (april, {"invalid-period", "invalid-explicit-format"}),
                    (
                        august,
                        {
                            "office",
                            "late-salary",
                            "stated-in-note",
                            "invalid-period",
                            "invalid-explicit-format",
                            "late-admin",
                            "late-admin-note",
                            "tax",
                        },
                    ),
                ):
                    key = month.isoformat()[:7]
                    selected = await connection.fetch(
                        rows,
                        "fixture-corp",
                        "expense",
                        *scope,
                        key,
                        key,
                        month,
                        month,
                        source,
                    )
                    self.assertEqual(
                        {row["process_instance_id"] for row in selected}, expected
                    )
        finally:
            await connection.close(timeout=5)
