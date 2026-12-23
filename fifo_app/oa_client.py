"""Load the selected OA source and validate its monthly expense totals."""

import os
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
from typing import Annotated, Literal

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from fifo_app.contracts import MAX_UNIT_COST, MONEY_STEP
from fifo_app.operations import BusinessError

EXPENSE_ROUTE = "/api/v1/reporting/operating-expenses"
DEFAULT_OA_PROCESS = "PROC-E7BC3316-E618-4812-BDCC-7A655A7C694B"
MONTH_PATTERN = r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$"
Month = Annotated[str, StringConstraints(pattern=MONTH_PATTERN)]
ExpenseType = Literal[
    "office_space",
    "china_salary",
    "shared_admin",
    "individual_income_tax",
    "employer_contributions",
]
ExpenseCategory = Literal["office_space", "payroll", "shared_admin"]
CATEGORIES: tuple[ExpenseCategory, ...] = ("office_space", "payroll", "shared_admin")
PAYROLL_TYPES = {"china_salary", "individual_income_tax", "employer_contributions"}
WARNING_CODES = Literal[
    "EXPENSE_MONTH_UNRESOLVED",
    "APPLICATION_MONTH_UNRESOLVED",
    "EXPENSE_CURRENCY_UNSUPPORTED",
    "EXPENSE_DETAIL_UNRESOLVED",
    "PAYROLL_DETAIL_UNRESOLVED",
]


def expense_category(expense_type: ExpenseType) -> ExpenseCategory:
    if expense_type in PAYROLL_TYPES:
        return "payroll"
    return expense_type


def month_start(value: str) -> date:
    if not re.fullmatch(MONTH_PATTERN, value):
        raise BusinessError("expense_month_invalid", 422)
    return date.fromisoformat(value + "-01")


def months_in(start: str, end: str) -> list[date]:
    a, b = month_start(start), month_start(end)
    first, last = a.year * 12 + a.month - 1, b.year * 12 + b.month - 1
    if not 0 <= last - first < 12:
        raise BusinessError("expense_month_range_invalid", 422)
    return [
        date(ordinal // 12, ordinal % 12 + 1, 1) for ordinal in range(first, last + 1)
    ]


@dataclass(frozen=True)
class OaPostgresSettings:
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False)
    corp_id: str = field(repr=False)
    process_code: str = DEFAULT_OA_PROCESS
    sslmode: str = "prefer"

    @classmethod
    def from_env(cls, values: dict[str, str], corp_id: str) -> "OaPostgresSettings":
        host = values["OA_DB_HOST"].strip()
        database = values["OA_DB_DATABASE"].strip()
        user = values["OA_DB_USER"].strip()
        password = values["OA_DB_PASSWORD"]
        if not all((host, database, user, password, corp_id)):
            raise BusinessError("oa_config_missing")
        try:
            port = int(values["OA_DB_PORT"].strip() or "5432")
        except ValueError:
            raise BusinessError("oa_config_invalid") from None
        process = values["OA_EXPENSE_PROCESS_CODE"].strip() or DEFAULT_OA_PROCESS
        sslmode = values["OA_DB_SSLMODE"].strip().lower() or "prefer"
        if (
            not 1 <= port <= 65535
            or len(corp_id) > 64
            or len(process) > 128
            or sslmode
            not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
        ):
            raise BusinessError("oa_config_invalid")
        return cls(host, port, database, user, password, corp_id, process, sslmode)


@dataclass(frozen=True)
class OaSettings:
    endpoint: str
    corp_id: str = field(repr=False)
    token: str = field(repr=False)

    @classmethod
    def load(cls, legacy_env: Path | None = None) -> "OaSourceSettings":
        keys = (
            "OA_EXPENSE_API_BASE_URL",
            "OA_EXPENSE_API_CORP_ID",
            "OA_EXPENSE_API_TOKEN",
            "OA_DB_HOST",
            "OA_DB_PORT",
            "OA_DB_DATABASE",
            "OA_DB_USER",
            "OA_DB_PASSWORD",
            "OA_DB_SSLMODE",
            "OA_EXPENSE_PROCESS_CODE",
        )
        saved = {}
        if legacy_env is not None:
            matcher = re.compile(r"^\s*(?:export\s+)?(?:" + "|".join(keys) + r")\s*=")
            try:
                with legacy_env.open(encoding="utf-8-sig") as handle:
                    selected = StringIO(
                        "".join(line for line in handle if matcher.match(line))
                    )
            except (OSError, UnicodeError):
                raise BusinessError("oa_legacy_config_unreadable") from None
            saved = dotenv_values(stream=selected, interpolate=False)
        values = {key: os.environ.get(key, saved.get(key)) or "" for key in keys}
        base_url, corp_id, token = (values[key].strip() for key in keys[:3])
        if not base_url:
            return OaPostgresSettings.from_env(values, corp_id)
        if not corp_id or not token:
            raise BusinessError("oa_config_missing")
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise BusinessError("oa_url_invalid") from None
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise BusinessError("oa_url_invalid")
        if len(corp_id) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
            raise BusinessError("oa_config_invalid")
        return cls(base_url.rstrip("/") + EXPENSE_ROUTE, corp_id, token)


OaSourceSettings = OaSettings | OaPostgresSettings


class ExpenseRow(BaseModel):
    expenseType: ExpenseType
    month: Month
    departmentName: str | None
    amount: Annotated[
        str, StringConstraints(pattern=r"^-?[0-9]+(\.[0-9]+)?$", max_length=64)
    ]
    currency: Literal["CNY"]
    approvalCount: Annotated[int, Field(gt=0, le=2_147_483_647)]

    def decimal_amount(self) -> Decimal:
        amount = Decimal(self.amount)
        try:
            rounded = amount.quantize(MONEY_STEP)
        except InvalidOperation:
            raise BusinessError("oa_amount_out_of_range", 502) from None
        if abs(amount) > MAX_UNIT_COST or amount != rounded:
            raise BusinessError("oa_amount_out_of_range", 502)
        return rounded if rounded else Decimal(0).quantize(MONEY_STEP)


class ExpenseWarning(BaseModel):
    code: WARNING_CODES
    expenseType: ExpenseType
    processInstanceId: Annotated[str, StringConstraints(min_length=1, max_length=192)]
    departmentNames: list[str]
    month: Month | None = None


class OaResponse(BaseModel):
    success: Literal[True]
    corpId: str
    startMonth: Month
    endMonth: Month
    data: list[ExpenseRow]
    warnings: list[ExpenseWarning]


def read_operating_expenses(
    settings: OaSourceSettings,
    start: str,
    end: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> OaResponse:
    months_in(start, end)
    if isinstance(settings, OaPostgresSettings):
        from fifo_app.oa_postgres import read_postgres_expenses

        return read_postgres_expenses(settings, start, end)
    try:
        with httpx.Client(
            timeout=httpx.Timeout(25, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = client.get(
                settings.endpoint,
                params={
                    "corpId": settings.corp_id,
                    "startMonth": start,
                    "endMonth": end,
                    "includePayroll": "1",
                },
                headers={"Authorization": f"Bearer {settings.token}"},
            )
        if response.status_code in {401, 403}:
            raise BusinessError("oa_unauthorized", 502)
        response.raise_for_status()
    except httpx.TimeoutException:
        raise BusinessError("oa_upstream_timeout", 502) from None
    except httpx.HTTPError:
        raise BusinessError("oa_upstream_unavailable", 502) from None
    try:
        payload = OaResponse.model_validate_json(response.content, strict=True)
    except ValidationError:
        raise BusinessError("oa_response_invalid", 502) from None
    if (payload.corpId, payload.startMonth, payload.endMonth) != (
        settings.corp_id,
        start,
        end,
    ):
        raise BusinessError("oa_response_scope_mismatch", 502)
    validate_rows(payload)
    return payload


def valid_department(name: str | None) -> bool:
    return bool(name and name.strip() == name and len(name) <= 192)


def validate_rows(payload: OaResponse) -> None:
    seen = set()
    for row in payload.data:
        key = (row.month, row.expenseType, row.departmentName)
        if key in seen or not payload.startMonth <= row.month <= payload.endMonth:
            raise BusinessError("oa_response_invalid", 502)
        seen.add(key)
        if row.expenseType == "office_space":
            if row.departmentName is not None:
                raise BusinessError("oa_response_invalid", 502)
        elif not valid_department(row.departmentName):
            raise BusinessError("oa_response_invalid", 502)
        row.decimal_amount()
    for warning in payload.warnings:
        if any(not valid_department(name) for name in warning.departmentNames):
            raise BusinessError("oa_response_invalid", 502)
        if (
            warning.month is not None
            and not payload.startMonth <= warning.month <= payload.endMonth
        ):
            raise BusinessError("oa_response_invalid", 502)
        if warning.expenseType == "office_space" and warning.departmentNames:
            raise BusinessError("oa_response_invalid", 502)
