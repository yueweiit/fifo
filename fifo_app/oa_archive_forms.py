"""Parse OA amounts using the archive form rules and the reporting periods."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple

from fifo_app.oa_client import (
    PAYROLL_TYPES,
    WARNING_CODES,
    ExpenseType,
    valid_department,
)

OA_OFFICE_SPACE_EXPENSE = "办公场地总费用Gastos de local de oficinas"


OA_CHINA_SALARY_EXPENSE = "工资中国Salario en China"


OA_SHARED_ADMIN_COMPONENT = "平摊人事+财务管理费用"


OA_EXPENSE_MONTH_COMPONENT = "费用所属月份"


OA_MATTER_DESCRIPTION_FIELDS = {"事项说明", "事项说明Explicación de asuntos"}
OA_MANAGEMENT_COMPONENT = "管理支出Gastos de operación"
OA_APPLICATION_DATE_COMPONENT = "申请日期Fecha de solicitud"


OA_OFFICE_SPACE_TABLE_ID = "TableField_9KUR3Y1BQYW0"


LATIN_GO_DEPARTMENT_ID = "1089990115"


OFFICE_DETAIL_VALUES = {"租金Alquiler", "电费Electricidad"}


_CHINESE_YEAR_MONTH = re.compile(
    r"(?<![0-9])([0-9]{4})\s*年\s*([0-9]{1,2})\s*月(?:份)?"
)
_PAYROLL_TERM = re.compile(r"薪资|工资|薪酬|月薪|\bsalario\b|\bnómina\b", re.IGNORECASE)
_PAYROLL_REFERENCE = re.compile(
    r"参考|参照|比照|对照|沿用|详见|参见|工资标准|薪资标准|"
    r"(?:按|以|依据)\s*(?=[0-9]{4}\s*年)|\breferencia\b",
    re.IGNORECASE,
)
_AS_PAYROLL_REFERENCE = re.compile(
    r"(?:作为|用作|仅作|仅供|供)\s*(?:本月|本期|本次)?\s*(?:参考|参照|比照|对照)"
)
_PAYROLL_MONTH_LABEL = re.compile(
    r"(?:(?:本次|本期)\s*)?(?:工资|薪资|薪酬|月薪|费用)\s*(?:所属|归属)?\s*(?:年月|月份)\s*(?:[:：]|为|是)?"
)
_PAYROLL_PAYMENT_LEAD = re.compile(
    r"(?:(?:本次|本期)\s*)?(?:申请(?:发放)?|发放|补发|支付|计提|核算)?"
)


def _decode(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith(("[", "{", '"')):
        try:
            return json.loads(text, parse_float=Decimal)
        except ValueError:
            pass  # Keep malformed input distinguishable from an empty field.
    return text


def _json_list(value: Any) -> list[dict[str, Any]]:
    parsed = _decode(value)
    return (
        [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, list)
        else []
    )


def _department_id(cell: dict[str, Any] | None) -> str:
    if not isinstance(cell, dict):
        return ""
    identity = _json_list(cell.get("extendValue"))
    if len(identity) == 1:
        return str(identity[0].get("id") or identity[0].get("itemId") or "").strip()
    return ""


def _cell(cells: list[Any], *keywords: str) -> dict[str, Any] | None:
    normalized_keywords = tuple(keyword.casefold() for keyword in keywords)
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        label = str(cell.get("label") or cell.get("name") or "").casefold()
        if any(keyword in label for keyword in normalized_keywords):
            return cell
    return None


def _department_name(cell: dict[str, Any] | None) -> str | None:
    """None denotes an empty selector, an empty string a filled but unresolved one."""
    if not isinstance(cell, dict):
        return None
    names, ids, display_values = set(), set(), set()
    for source in ("value", "extendValue", "extValue"):
        entry = _decode(cell.get(source))
        if isinstance(entry, list):
            if len(entry) > 1:
                return ""
            entry = entry[0] if entry else None
        if entry is None or entry == "":
            continue
        if isinstance(entry, str):
            text = entry.strip()
            if text.startswith(("[", "{", '"')):
                return ""
            if text:
                display_values.add(text)
        elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
            ids.add(str(entry))
        elif isinstance(entry, dict):
            if not entry:
                continue
            raw_id = next(
                (
                    entry[k]
                    for k in ("id", "itemId", "deptId", "dept_id")
                    if entry.get(k) is not None
                ),
                "",
            )
            raw_name = entry.get("name") or entry.get("label") or ""
            if (
                not isinstance(raw_name, str)
                or not isinstance(raw_id, (str, int, float))
                or isinstance(raw_id, bool)
            ):
                return ""
            ident, label = str(raw_id).strip(), raw_name.strip()
            if not ident and not label:
                return ""
            if ident:
                ids.add(ident)
            if label:
                names.add(label)
        else:
            return ""
    for display in display_values - ids:
        if display not in names and re.fullmatch(r"[0-9]+", display):
            ids.add(display)
        else:
            names.add(display)
    if not names and not ids:
        return None
    return next(iter(names)) if len(names) == 1 and len(ids) <= 1 else ""


def _component_name(component: dict[str, Any]) -> str:
    return str(component.get("name") or component.get("label") or "").strip()


def _parse_expense_month(value: str) -> date | None:
    chinese_month = _CHINESE_YEAR_MONTH.fullmatch(value)
    if chinese_month:
        year, month = map(int, chinese_month.groups())
        value = f"{year:04d}-{month:02d}"
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        value += "-01"
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value).replace(day=1)
    except ValueError:
        return None


def _salary_months_in_description(description: str) -> Iterator[str]:
    # Match the OA reporting service: an explicit period in a salary statement
    # counts; a month mentioned only as a reference does not.
    for clause in re.split(r"[。！？；;，,\r\n]+", description):
        statement = re.sub(
            r"^(?:[（(][0-9]+[)）]|[0-9]+[.．、)）])\s*", "", clause.strip()
        )
        first = _CHINESE_YEAR_MONTH.search(statement)
        if first is None:
            continue
        lead = statement[: first.start()].strip()
        detail = statement[first.end() :]
        reference = _PAYROLL_REFERENCE.search(detail)
        as_reference = _AS_PAYROLL_REFERENCE.search(detail)
        if as_reference and reference and as_reference.start() < reference.start():
            continue
        payroll = _PAYROLL_TERM.search(detail)
        cutoff = first.end() + reference.start() if reference else len(statement)
        if not _PAYROLL_MONTH_LABEL.fullmatch(lead) and (
            not _PAYROLL_PAYMENT_LEAD.fullmatch(lead)
            or not payroll
            or first.end() + payroll.start() >= cutoff
        ):
            continue
        yield from (
            match.group()
            for match in _CHINESE_YEAR_MONTH.finditer(statement)
            if match.start() < cutoff
        )


class ExpensePeriod(NamedTuple):
    month: date | None
    outside: bool


def _texts(form: list[dict], names: set[str]) -> list[str]:
    return [
        value.strip()
        for field in form
        if _component_name(field) in names
        and isinstance(value := field.get("value"), str)
        and value.strip()
    ]


def _stated_period(
    form: list[dict], salary: bool, first: date, last: date
) -> ExpensePeriod | None:
    values = _texts(form, {OA_EXPENSE_MONTH_COMPONENT})
    if not values:
        for description in _texts(form, OA_MATTER_DESCRIPTION_FIELDS):
            values.extend(
                _salary_months_in_description(description)
                if salary
                else (
                    match.group() for match in _CHINESE_YEAR_MONTH.finditer(description)
                )
            )
    if not values:
        return None
    months = {_parse_expense_month(value) for value in values}
    outside = all(month is not None and not first <= month <= last for month in months)
    return ExpensePeriod(next(iter(months)) if len(months) == 1 else None, outside)


_SOCIAL_HOUSING = re.compile(r"^社保\s*[+＋]?\s*公积金")


_EMPLOYER_AMOUNT = re.compile(r"^社保\s*[+＋]\s*公积金\s*[（(]公司[）)]")


_CURRENCY_LABEL = re.compile(
    r"^(?:(?:币种|货币(?:类型|种类)?)(?:currency|moneda|tipodemoneda)?|currency|moneda|tipodemoneda)$",
    re.IGNORECASE,
)


_CNY = re.compile(
    r"(?:\b(?:CNY|RMB|CNH|yuan)\b|人民币|(?:^|[（(])元(?:[）)]|$))",
    re.IGNORECASE | re.ASCII,
)


_FOREIGN = re.compile(
    r"\b(?:MXN|USD|EUR|HKD|GBP|JPY|COP|PEN|CLP|BRL|VES|KRW|CAD|AUD|TWD|SGD|CHF|INR|THB|VND|IDR|MYR|AED|SAR|ZAR|RUB|ARS|NZD)\b"
    r"|比索|美元|美金|欧元|港[币幣元]|英镑|日[元圆]|韩元|加元|澳元|台币|泰铢|日圓|peso|d[oó]lar|dollar|MX\$|US\$",
    re.IGNORECASE | re.ASCII,
)


def _list(value):
    value = _decode(value)
    return value if isinstance(value, list) else []


def _choice(field):
    value = (field or {}).get("value")
    if isinstance(value, str) and not value.lstrip().startswith("["):
        return value.strip()
    options = _list(value)
    return (
        options[0].strip() if len(options) == 1 and isinstance(options[0], str) else ""
    )


def _selection(form):
    def option(pattern):
        return _choice(
            next((f for f in form if re.search(pattern, _component_name(f))), None)
        )

    management = option(r"(?i)^管理支出(?:\s*Gastos de operaci[oó]n)?$")
    tax = option(r"(?i)^税费(?:\s*Impuestos)?$")
    if (not management or management.startswith("税费")) and re.match(
        r"^(?:薪资税/个税|个人所得税|个税)(?:$|[ (（A-Za-z])", tax
    ):
        return "individual_income_tax"
    return "employer_contributions" if _SOCIAL_HOUSING.match(management) else None


def _table_rows(value):
    table = _decode(value)
    if isinstance(table, dict):
        table = next(
            (
                rows
                for key in ("rows", "details", "value")
                if (rows := _list(table.get(key)))
            ),
            [],
        )
    for raw in _list(table):
        row = _decode(raw)
        number = ""
        if isinstance(row, dict):
            number = (
                str(row["rowNumber"]).strip()
                if row.get("rowNumber") is not None
                else ""
            )
            cells = next(
                (
                    items
                    for key in ("rowValue", "values", "value")
                    if (items := _json_list(row.get(key)))
                ),
                [],
            )
        else:
            cells = _json_list(row)
        yield number, cells


class _PayrollLine(NamedTuple):
    number: str
    shop: str | None
    amounts: list[dict]
    currencies: list[str]


def _field_key(cell):
    return str(cell.get("id") or cell.get("key") or "")


_ZERO_AMOUNT = re.compile(
    r"[+-]?(?:0+(?:,000)*(?:\.0*)?|\.0+)(?:e[+-]?\d+)?", re.IGNORECASE | re.ASCII
)


def _amount_currencies(amount, cells):
    explicit = [
        v
        for key in ("currency", "currencyCode")
        if isinstance(v := amount.get(key), str) and v.strip()
    ]
    hints = [
        v
        for key in ("label", "name", "unit", "value")
        if isinstance(v := amount.get(key), str)
        and (_CNY.search(v) or _FOREIGN.search(v))
    ]
    return explicit + _currencies(cells) + hints


def _payroll_rows(table, kind):
    def lines(value):
        for number, cells in _table_rows(value):
            department = _cell(cells, "部门", "departamento") or next(
                (c for c in cells if _field_key(c).startswith("DepartmentField_")), None
            )
            shop = _department_name(department)
            money = [
                c
                for c in cells
                if isinstance(c.get("value"), (str, int, float, Decimal))
                and not isinstance(c["value"], bool)
                and str(c["value"]).strip()
                and (
                    _field_key(c).startswith("MoneyField_")
                    or re.search(
                        r"金额|monto|importe", _component_name(c), re.IGNORECASE
                    )
                    or _SOCIAL_HOUSING.match(_component_name(c))
                )
            ]
            if shop is None and all(
                _ZERO_AMOUNT.fullmatch(str(c["value"]).strip()) for c in money
            ):
                continue  # Empty selector and default zeros in a hidden table.
            amounts = (
                money
                if kind == "individual_income_tax"
                else [
                    c
                    for c in money
                    if _field_key(c) == "MoneyField_IR71DYOSO8O0"
                    or _EMPLOYER_AMOUNT.match(_component_name(c))
                ]
            )
            currencies = _amount_currencies(
                amounts[0] if len(amounts) == 1 else {}, cells
            )
            yield _PayrollLine(number, shop, amounts, currencies)

    current = list(lines(table.get("details")))
    if not current:
        return list(lines(table.get("value")))
    archived = list(lines(table.get("value")))
    if not archived:
        return current

    by_number = all(r.number for r in current) and all(r.number for r in archived)

    def unique_rows(rows):
        index = {}
        for row in rows:
            key = row.number if by_number else row.shop
            if key:
                index[key] = None if key in index else row
        return index

    originals, mirrors = unique_rows(current), unique_rows(archived)
    for i, row in enumerate(current):
        if row.shop == "" or len(row.amounts) > 1:
            continue
        key = row.number if by_number else row.shop
        other = mirrors.get(key) if originals.get(key) is row else None
        if not key and not by_number and len(current) == len(archived) == 1:
            other = archived[0]
        if (
            not other
            or not other.shop
            or len(other.amounts) != 1
            or (row.shop and row.shop != other.shop)
        ):
            continue
        if row.amounts and str(row.amounts[0]["value"]) != str(
            other.amounts[0]["value"]
        ):
            continue
        # Preserve row-level currency metadata even if it exists in only one representation.
        base = row if row.shop and row.amounts else other
        current[i] = base._replace(currencies=row.currencies + other.currencies)
    return current


def _lines(form, kind):
    tax = kind == "individual_income_tax"
    dedicated, generic = [], []
    for table in form:
        label = _component_name(table)
        if (tax and label.startswith("薪酬税费总支出")) or (
            not tax
            and (
                table.get("id") == "TableField_G2ELEALN0S80"
                or _SOCIAL_HOUSING.match(label)
            )
        ):
            dedicated.extend(_payroll_rows(table, kind))
        elif table.get("id") == "TableField_1T6MS9XEQUE80" or re.fullmatch(
            r"明细(?:detalle)?", "".join(label.split()), re.IGNORECASE
        ):
            generic.extend(_payroll_rows(table, kind))
    rows = dedicated or (generic if tax else [])
    if not rows:
        yield "", None, []
    for row in rows:
        yield (
            row.shop or "",
            row.amounts[0] if len(row.amounts) == 1 else None,
            row.currencies,
        )


def _currencies(fields):
    return [
        f["value"].strip()
        for f in fields
        if _CURRENCY_LABEL.match("".join(_component_name(f).split()))
        and isinstance(f.get("value"), str)
        and f["value"].strip()
    ]


def _cny_amount(amount, currencies, form_currencies):
    if not amount or amount.get("value") in ("", None):
        return None, "PAYROLL_DETAIL_UNRESOLVED"
    if any(
        _FOREIGN.search(v) or not _CNY.search(v)
        for v in (currencies or form_currencies)
    ):
        return None, "EXPENSE_CURRENCY_UNSUPPORTED"
    original = amount["value"]
    raw = str(original).strip()
    if re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", raw, re.ASCII):
        raw = raw.replace(",", "")
    match = re.fullmatch(r"[+-]?(\d*)(?:\.(\d*))?(?:[Ee][+-]?\d+)?", raw, re.ASCII)
    if not match or not 1 <= len(match[1]) + len(match[2] or "") <= 100:
        return None, "PAYROLL_DETAIL_UNRESOLVED"
    try:
        value = Decimal(raw)
        if value.is_finite() and abs(value.as_tuple().exponent) <= 100:
            return value, None
    except InvalidOperation:
        pass
    return None, "PAYROLL_DETAIL_UNRESOLVED"


@dataclass(frozen=True)
class ArchiveLine:
    kind: ExpenseType
    month: date | None
    department: str | None
    amount: Decimal | None = None
    warning: WARNING_CODES | None = None


def _application_period(form: list[dict], first: date, last: date) -> ExpensePeriod:
    values = [
        re.sub(r"^([0-9]{4})([0-9]{2})([0-9]{2})$", r"\1-\2-\3", value)
        for value in _texts(form, {OA_APPLICATION_DATE_COMPONENT})
    ]
    dates = {
        _parse_expense_month(value)
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
        else None
        for value in values
    }
    bounds = (first.isoformat()[:7], last.isoformat()[:7])
    prefixes = [
        re.match(r"^(?!0000)([0-9]{4})-(0?[1-9]|1[0-2])(?:-|$)", value)
        for value in values
    ]
    outside = bool(prefixes) and all(
        prefix and not bounds[0] <= f"{prefix[1]}-{prefix[2].zfill(2)}" <= bounds[1]
        for prefix in prefixes
    )
    return ExpensePeriod(dates.pop() if len(dates) == 1 else None, outside)


def _office_lines(form: list[dict]):
    for table in form:
        if table.get("id") != OA_OFFICE_SPACE_TABLE_ID:
            continue
        for _, cells in _table_rows(table.get("value")):
            department = _cell(cells, "部门")
            detail = _cell(cells, "费用明细Detalle de gastos")
            amount = _cell(cells, "金额（元）Monto (yuan)")
            if (
                _department_id(department) == LATIN_GO_DEPARTMENT_ID
                and _choice(detail) in OFFICE_DETAIL_VALUES
            ):
                yield amount, _amount_currencies(amount or {}, cells)


def _department_lines(form: list[dict]):
    for table in form:
        label = _component_name(table).casefold()
        if "明细" in label or "detalle" in label:
            for _, cells in _table_rows(table.get("value")):
                department = _department_name(_cell(cells, "部门", "departamento"))
                yield department, cells


def _line(
    kind: ExpenseType,
    month: date | None,
    department: str | None,
    field: dict | None,
    currencies: list[str],
    form_currencies: list[str],
) -> ArchiveLine:
    if department is not None and not valid_department(department):
        department = None
    if month is None:
        warning = (
            "EXPENSE_MONTH_UNRESOLVED"
            if kind == "shared_admin"
            else "APPLICATION_MONTH_UNRESOLVED"
        )
        return ArchiveLine(kind, month, department, warning=warning)
    if kind != "office_space" and department is None:
        amount, issue = None, "PAYROLL_DETAIL_UNRESOLVED"
    else:
        amount, issue = _cny_amount(field, currencies, form_currencies)
    if issue == "PAYROLL_DETAIL_UNRESOLVED" and kind not in PAYROLL_TYPES:
        issue = "EXPENSE_DETAIL_UNRESOLVED"
    return ArchiveLine(kind, month, department, amount, issue)


def _within(month: date | None, first: date, last: date) -> bool:
    return month is None or first <= month <= last


def _reports_amount(field: dict | None) -> bool:
    value = str((field or {}).get("value") or "").strip()
    return bool(value and not _ZERO_AMOUNT.fullmatch(value))


def archive_lines(
    components: Any, submitted: date | None, first: date, last: date
) -> Iterator[ArchiveLine]:
    form = _json_list(components)
    form_currencies = _currencies(form)
    supplement = _selection(form)
    if supplement:
        month = submitted.replace(day=1) if submitted else None
        if month and supplement == "individual_income_tax":
            month = (month - timedelta(days=1)).replace(day=1)
        if _within(month, first, last):
            for department, amount, currencies in _lines(form, supplement):
                yield _line(
                    supplement, month, department, amount, currencies, form_currencies
                )

    management = {
        value
        for field in form
        if field.get("name") == OA_MANAGEMENT_COMPONENT
        and isinstance(value := field.get("value"), str)
    }
    has_salary = OA_CHINA_SALARY_EXPENSE in management
    shared = [
        field
        for field in form
        if _component_name(field) == OA_SHARED_ADMIN_COMPONENT
        and _reports_amount(field)
    ]
    application = _application_period(form, first, last)
    stated = (
        _stated_period(form, has_salary, first, last) if has_salary or shared else None
    )
    if OA_OFFICE_SPACE_EXPENSE in management and not application.outside:
        for amount, currencies in _office_lines(form):
            yield _line(
                "office_space",
                application.month,
                None,
                amount,
                currencies,
                form_currencies,
            )

    salary_period = stated or application
    if has_salary and not salary_period.outside:
        has_rows = False
        for department, cells in _department_lines(form):
            amount = _cell(cells, "金额", "monto", "importe")
            if department is None and not _reports_amount(amount):
                continue
            has_rows = True
            yield _line(
                "china_salary",
                salary_period.month,
                department,
                amount,
                _amount_currencies(amount or {}, cells),
                form_currencies,
            )
        if not has_rows:
            yield _line(
                "china_salary", salary_period.month, None, None, [], form_currencies
            )

    if shared and (stated is None or not stated.outside):
        month = stated.month if stated else None
        # Keep an unresolved selector alongside known departments. Dropping it
        # would publish a partial allocation as a complete source snapshot.
        departments = {
            name
            for name, cells in _department_lines(form)
            if name is not None
            or _reports_amount(_cell(cells, "金额", "monto", "importe"))
        }
        for amount in shared:
            for department in departments or {None}:
                yield _line(
                    "shared_admin",
                    month,
                    department,
                    amount,
                    _amount_currencies(amount, []),
                    form_currencies,
                )
