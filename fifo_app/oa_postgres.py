"""Read the legacy OA approval archive using a scoped read-only transaction."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

import asyncpg
from pydantic import ValidationError

from fifo_app.oa_archive_forms import (
    OA_CHINA_SALARY_EXPENSE,
    OA_OFFICE_SPACE_EXPENSE,
    OA_SHARED_ADMIN_COMPONENT,
    archive_lines,
)
from fifo_app.oa_client import (
    ExpenseRow,
    ExpenseType,
    ExpenseWarning,
    OaPostgresSettings,
    OaResponse,
    months_in,
    validate_rows,
)
from fifo_app.operations import BusinessError

# Keep the SQL month hints compatible with the whitespace accepted in OA form text.
_SPACE = r"[[:space:]\u001c-\u001f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]"
_MANAGEMENT_NAME = rf"^管理支出({_SPACE}*Gastos de operaci[oó]n)?$"

_FORM_FIELDS = rf"""
    CROSS JOIN LATERAL (
        SELECT
            bool_or(f->>'name' = '管理支出Gastos de operación' AND f->>'value' = $3) AS office,
            bool_or(f->>'name' = '管理支出Gastos de operación' AND f->>'value' = $4) AS salary,
            bool_or(
                name = $5 AND field_value <> ''
                AND field_value !~ '^[+-]?(0+(,000)*(\.0*)?|\.0+)([eE][+-]?[0-9]+)?$'
            ) AS shared_admin,
            bool_or(
                name ~* '^税费({_SPACE}*Impuestos)?$'
                AND choice ~ '^(薪资税/个税|个人所得税|个税)($|[ (（A-Za-z])'
            ) AS payroll_tax,
            bool_or(
                name ~* '{_MANAGEMENT_NAME}' AND choice ~ '^社保{_SPACE}*[+＋]?{_SPACE}*公积金'
            ) AS company_contributions,
            bool_or(
                name ~* '{_MANAGEMENT_NAME}' AND choice <> '' AND choice NOT LIKE '税费%'
            ) AS non_tax_management,
            array_agg(field_value) FILTER (
                WHERE name = '申请日期Fecha de solicitud'
                  AND jsonb_typeof(f->'value') = 'string' AND field_value <> ''
            ) AS application_dates,
            array_agg(field_value) FILTER (
                WHERE name = '费用所属月份'
                  AND jsonb_typeof(f->'value') = 'string' AND field_value <> ''
            ) AS stated_dates,
            array_agg(f->>'value') FILTER (
                WHERE name IN ('事项说明', '事项说明Explicación de asuntos')
                  AND jsonb_typeof(f->'value') = 'string'
            ) AS notes
          FROM jsonb_array_elements(
              CASE WHEN jsonb_typeof(source.form_component_values) = 'array'
                   THEN source.form_component_values ELSE '[]'::jsonb END
          ) AS f
          CROSS JOIN LATERAL (
              SELECT
                  regexp_replace(coalesce(nullif(f->>'name', ''), f->>'label'),
                      '^{_SPACE}+|{_SPACE}+$', '', 'g') AS name,
                  regexp_replace(f->>'value', '^{_SPACE}+|{_SPACE}+$', '', 'g') AS field_value
          ) AS labels
          CROSS JOIN LATERAL (
              SELECT regexp_replace(field_value, '^({_SPACE}|\[|\")+|({_SPACE}|\]|\")+$', '', 'g') AS choice
          ) AS options
    ) AS form
"""

_TEMPLATE_IN_SCOPE = f"""
    SELECT EXISTS (
        SELECT 1
        FROM public.ding_approval_instance AS source
        {_FORM_FIELDS}
        WHERE source.corp_id = $1 AND source.process_code = $2
          AND (
              form.office OR form.salary OR form.shared_admin OR form.company_contributions
              OR (form.payroll_tax AND NOT COALESCE(form.non_tax_management, false))
          )
    )
"""

# Filter only when the date hints rule out the period. Keep ambiguous dates for
# the Python form parser to review. Notes are a conservative prefilter: Python
# decides whether a date actually states a salary period or is just a reference.
_APPROVED_FORMS = rf"""
    SELECT source.process_instance_id, source.form_component_values,
           (source.create_time AT TIME ZONE 'Asia/Shanghai')::date AS submitted
    FROM public.ding_approval_instance AS source
    {_FORM_FIELDS}
    CROSS JOIN LATERAL (
        SELECT
            NOT COALESCE((
                SELECT bool_and(parts IS NOT NULL
                    AND parts[1] || '-' || lpad(parts[2], 2, '0') NOT BETWEEN $6 AND $7)
                FROM unnest(form.application_dates) AS value(raw)
                CROSS JOIN LATERAL (
                    SELECT regexp_match(
                        regexp_replace(raw, '^([0-9]{{4}})([0-9]{{2}})([0-9]{{2}})$', '\1-\2-\3'),
                        '^(?!0000)([0-9]{{4}})-(0?[1-9]|1[0-2])(?:-|$)'
                    ) AS parts
                ) AS hint
            ), false) AS application_possible,
            NOT COALESCE((
                SELECT bool_and(month_hint IS NOT NULL AND month_hint NOT BETWEEN $6 AND $7)
                FROM unnest(form.stated_dates) AS value(raw)
                CROSS JOIN LATERAL (
                    SELECT CASE
                        WHEN raw ~ '^[1-9][0-9]{{3}}-(0[1-9]|1[0-2])$' THEN raw
                        WHEN raw ~ '^[1-9][0-9]{{3}}-(0[1-9]|1[0-2])-[0-9]{{2}}$' THEN
                            CASE WHEN right(raw, 2)::int BETWEEN 1 AND extract(day FROM
                                (left(raw, 7) || '-01')::date + interval '1 month' - interval '1 day')
                            THEN left(raw, 7) END
                        WHEN parts IS NOT NULL THEN parts[1] || '-' || lpad(parts[2], 2, '0')
                    END AS month_hint
                    FROM (SELECT regexp_match(raw,
                        '^([1-9][0-9]{{3}}){_SPACE}*年{_SPACE}*(0?[1-9]|1[0-2]){_SPACE}*月(?:份)?$'
                    ) AS parts) AS chinese
                ) AS hint
            ), false) AS stated_possible,
            (
                SELECT bool_or(parts[1] = '0000' OR parts[2]::int NOT BETWEEN 1 AND 12
                    OR parts[1] || '-' || lpad(parts[2], 2, '0') BETWEEN $6 AND $7)
                FROM unnest(form.notes) AS note(raw)
                CROSS JOIN LATERAL regexp_matches(raw,
                    '(?<![0-9])([0-9]{{4}}){_SPACE}*年{_SPACE}*([0-9]{{1,2}}){_SPACE}*月', 'g'
                ) AS hint(parts)
            ) AS note_possible
    ) AS period
    WHERE source.corp_id = $1 AND source.process_code = $2
      AND source.deleted_at IS NULL
      AND upper(source.status) = 'COMPLETED'
      AND lower(source.result) IN ('agree', 'approved', '同意', '通过')
      AND (
          (form.office AND period.application_possible)
          OR (form.salary AND CASE WHEN form.stated_dates IS NOT NULL THEN period.stated_possible
                                   ELSE COALESCE(period.note_possible, false) OR period.application_possible END)
          OR (form.shared_admin AND CASE WHEN form.stated_dates IS NOT NULL THEN period.stated_possible
                                         WHEN form.salary THEN true
                                         ELSE COALESCE(period.note_possible, true) END)
          OR ((form.payroll_tax OR form.company_contributions) AND (
              source.create_time IS NULL OR (
                  source.create_time >= ($8::date::timestamp AT TIME ZONE 'Asia/Shanghai')
                  AND source.create_time < (($9::date + interval '2 months') AT TIME ZONE 'Asia/Shanghai')
              )
          ))
      )
"""


@dataclass
class Subtotal:
    amount: Decimal = Decimal(0)
    approvals: set[str] = field(default_factory=set)

    def add(self, amount: Decimal, approval: str) -> None:
        with localcontext() as ctx:
            ctx.prec = (
                max(self.amount.adjusted(), amount.adjusted())
                - min(self.amount.as_tuple().exponent, amount.as_tuple().exponent)
                + 2
            )
            self.amount += amount
        self.approvals.add(approval)


async def _read_archive(
    settings: OaPostgresSettings, start: str, end: str
) -> OaResponse:
    months = months_in(start, end)
    totals: defaultdict[tuple[str, ExpenseType, str | None], Subtotal] = defaultdict(
        Subtotal
    )
    reviews: defaultdict[tuple[str, str, ExpenseType, str | None], set[str | None]] = (
        defaultdict(set)
    )
    connection = await asyncpg.connect(
        host=settings.host,
        port=settings.port,
        database=settings.database,
        user=settings.user,
        password=settings.password,
        ssl=settings.sslmode,
        timeout=5,
        command_timeout=15,
        server_settings={
            "default_transaction_read_only": "on",
            "statement_timeout": "15000",
        },
    )
    try:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            scope = (
                settings.corp_id,
                settings.process_code,
                OA_OFFICE_SPACE_EXPENSE,
                OA_CHINA_SALARY_EXPENSE,
                OA_SHARED_ADMIN_COMPONENT,
            )
            if not await connection.fetchval(_TEMPLATE_IN_SCOPE, *scope):
                raise BusinessError("oa_response_scope_mismatch", 502)
            async for row in connection.cursor(
                _APPROVED_FORMS,
                *scope,
                start,
                end,
                months[0],
                months[-1],
            ):
                approval = row["process_instance_id"]
                for line in archive_lines(
                    row["form_component_values"],
                    row["submitted"],
                    months[0],
                    months[-1],
                ):
                    month = line.month.isoformat()[:7] if line.month else None
                    if line.warning:
                        reviews[(line.warning, approval, line.kind, month)].add(
                            line.department
                        )
                    elif month is not None and line.amount is not None:
                        totals[(month, line.kind, line.department)].add(
                            line.amount, approval
                        )
    finally:
        await connection.close(timeout=5)

    rows = [
        ExpenseRow(
            expenseType=kind,
            month=month,
            departmentName=department,
            amount=format(total.amount, "f"),
            currency="CNY",
            approvalCount=len(total.approvals),
        )
        for (month, kind, department), total in sorted(totals.items())
    ]
    warnings = [
        ExpenseWarning(
            code=code,
            expenseType=kind,
            processInstanceId=approval,
            month=month,
            departmentNames=[] if None in departments else sorted(departments),
        )
        for (code, approval, kind, month), departments in reviews.items()
    ]
    result = OaResponse(
        success=True,
        corpId=settings.corp_id,
        startMonth=start,
        endMonth=end,
        data=rows,
        warnings=warnings,
    )
    validate_rows(result)
    return result


def read_postgres_expenses(
    settings: OaPostgresSettings, start: str, end: str
) -> OaResponse:
    try:
        return asyncio.run(_read_archive(settings, start, end))
    except asyncpg.InvalidAuthorizationSpecificationError:
        raise BusinessError("oa_unauthorized", 502) from None
    except (TimeoutError, asyncpg.QueryCanceledError):
        raise BusinessError("oa_upstream_timeout", 502) from None
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        raise BusinessError("oa_upstream_unavailable", 502) from None
    except ValidationError:
        raise BusinessError("oa_response_invalid", 502) from None
