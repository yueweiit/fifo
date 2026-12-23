"""Publish OA expense and allocation versions by expense month."""

import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection, Engine

from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.expenses import (
    EXPENSE_SYNC,
    OA_SOURCE,
    current_pulls,
    oa_corp,
    require_expense,
)
from fifo_app.oa_client import (
    CATEGORIES,
    ExpenseRow,
    ExpenseWarning,
    OaPostgresSettings,
    OaResponse,
    OaSettings,
    OaSourceSettings,
    expense_category,
    month_start,
    months_in,
    read_operating_expenses,
)
from fifo_app.operations import (
    BusinessError,
    active_actor,
    audit,
    business_calendar,
    utc_now,
    write_transaction,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh


@dataclass(frozen=True)
class Share:
    store_id: int
    amount: Decimal
    basis: str
    mapping_id: int | None = None


@dataclass(frozen=True)
class MonthImport:
    month: date
    revision: int
    rows: int
    shares: int
    review_items: int
    outcome: str


def equal_office_shares(
    amount: Decimal, store_ids: list[int], basis: str
) -> list[Share]:
    stores = sorted(set(store_ids))
    if not stores:
        return []
    # Use cents for normal CNY amounts and preserve more precise source amounts.
    scale = max(2, -amount.normalize().as_tuple().exponent)
    step = Decimal(1).scaleb(-scale)
    per_store, residual = divmod(int(abs(amount) / step), len(stores))
    sign = -1 if amount < 0 else 1
    return [
        Share(store_id, (per_store + (index < residual)) * step * sign, basis)
        for index, store_id in enumerate(stores)
    ]


def authorize_sync(
    connection: Connection, tables: Tables, login: str, corp: str, *, bind: bool = False
):
    actor = active_actor(connection, tables, login)
    require_expense(connection, tables, actor, EXPENSE_SYNC)
    entity, start, timezone = business_calendar(connection, tables)
    settings = tables["business_settings"]
    if bind:
        connection.execute(
            select(settings.c.id).where(settings.c.id == entity).with_for_update()
        ).scalar_one()
    current = oa_corp(connection, tables)
    if current is not None and current != corp:
        raise BusinessError("oa_entity_conflict")
    account = tables["source_account"]
    account_row = connection.execute(
        select(account.c.active).where(
            account.c.source_code == OA_SOURCE,
            account.c.account_key == corp,
        )
    ).scalar_one_or_none()
    if account_row == 0:
        raise BusinessError("oa_source_disabled")
    if bind and account_row is None:
        connection.execute(
            insert(account).values(source_code=OA_SOURCE, account_key=corp)
        )
    return actor, entity, start.replace(tzinfo=UTC).astimezone(timezone)


def office_roster(
    connection: Connection,
    tables: Tables,
    corp: str,
    entity: int,
    month: date,
    current_month: date,
    explicit: tuple[int, ...] | None,
) -> tuple[list[int], str]:
    store = tables["store"]
    if explicit is not None:
        ids = connection.scalars(
            select(store.c.id).where(
                store.c.entity_id == entity, store.c.id.in_(explicit)
            )
        ).all()
        if set(ids) != set(explicit):
            raise BusinessError("oa_office_store_invalid", 422)
        return ids, "office_selected"
    pull, row, share = (
        tables[name]
        for name in ("oa_expense_pull", "oa_expense_row", "oa_expense_share")
    )
    latest = connection.scalar(
        select(row.c.id)
        .select_from(
            row.join(pull, row.c.pull_id == pull.c.id).join(
                share, share.c.row_id == row.c.id
            )
        )
        .where(
            pull.c.corp_id == corp,
            pull.c.expense_month == month,
            row.c.expense_type == "office_space",
        )
        .order_by(pull.c.revision.desc())
        .limit(1)
    )
    if latest is not None:
        shares = connection.execute(
            select(share.c.store_id, share.c.basis).where(share.c.row_id == latest)
        ).all()
        return [item.store_id for item in shares], shares[0].basis
    if month != current_month:
        return [], "office_auto"
    return connection.scalars(
        select(store.c.id).where(store.c.entity_id == entity, store.c.active == 1)
    ).all(), "office_auto"


def expense_plan(
    connection: Connection,
    tables: Tables,
    corp: str,
    entity: int,
    month: date,
    current_month: date,
    rows: list[ExpenseRow],
    warnings: list[ExpenseWarning],
    office_stores: tuple[int, ...] | None,
    business_start: datetime,
):
    mapping, store = tables["oa_store_mapping"], tables["store"]
    departments = {row.departmentName for row in rows if row.departmentName is not None}
    mappings = defaultdict(list)
    if departments:
        for entry in connection.execute(
            select(mapping.c.id, mapping.c.department_name, mapping.c.store_id)
            .select_from(mapping.join(store, mapping.c.store_id == store.c.id))
            .where(
                mapping.c.corp_id == corp,
                store.c.entity_id == entity,
                mapping.c.department_name.in_(departments),
                mapping.c.valid_from <= month,
                or_(mapping.c.valid_to.is_(None), month < mapping.c.valid_to),
            )
        ):
            mappings[entry.department_name].append(entry)
    plan = []
    issue_counts = Counter((expense_category(w.expenseType), w.code) for w in warnings)
    if business_start.date().replace(day=1) == month and (
        business_start.day != 1 or business_start.time() != time()
    ):
        issue_counts.update(
            {(category, "oa_first_month_partial_review"): 1 for category in CATEGORIES}
        )
    if office_stores is not None and not any(
        row.expenseType == "office_space" for row in rows
    ):
        raise BusinessError("oa_office_row_missing", 422)
    for row in sorted(
        rows, key=lambda item: (item.expenseType, item.departmentName or "")
    ):
        amount = row.decimal_amount()
        category = expense_category(row.expenseType)
        if row.expenseType == "office_space":
            ids, basis = office_roster(
                connection, tables, corp, entity, month, current_month, office_stores
            )
            shares = equal_office_shares(amount, ids, basis)
            if not shares:
                issue_counts[(category, "office_roster_missing")] += 1
        else:
            found = mappings[row.departmentName]
            if len(found) == 1:
                match = found[0]
                shares = [Share(match.store_id, amount, "department", match.id)]
            else:
                shares = []
                reason = (
                    "department_unmapped"
                    if not found
                    else "department_mapping_ambiguous"
                )
                issue_counts[(category, reason)] += 1
        if shares and sum(share.amount for share in shares) != amount:
            raise RuntimeError("OA expense plan does not reconcile")
        plan.append((row, amount, shares))
    return plan, [
        {"category": category, "code": code, "count": count}
        for (category, code), count in sorted(issue_counts.items())
    ]


def expense_fingerprint(
    plan, warnings: list[ExpenseWarning], issues: list[dict]
) -> str:
    payload = {
        "rows": [
            [
                row.expenseType,
                row.departmentName,
                str(amount),
                row.approvalCount,
                [
                    [share.store_id, str(share.amount), share.basis, share.mapping_id]
                    for share in shares
                ],
            ]
            for row, amount, shares in plan
        ],
        "warnings": sorted(warning_signature(warning) for warning in warnings),
        "issues": issues,
    }
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()
    ).hexdigest()


def warning_signature(warning: ExpenseWarning) -> tuple:
    return (
        warning.expenseType,
        warning.code,
        warning.month or "",
        warning.processInstanceId,
        tuple(sorted(set(warning.departmentNames))),
    )


def create_pull(
    connection: Connection,
    tables: Tables,
    corp: str,
    month: date,
    fingerprint: str,
    fetched_at: datetime,
    status: str,
    quality: dict,
) -> tuple[int, int]:
    pull = tables["oa_expense_pull"]
    latest = connection.scalar(
        select(func.max(pull.c.revision)).where(
            pull.c.corp_id == corp,
            pull.c.expense_month == month,
        )
    )
    revision = (latest or 0) + 1
    pull_id = connection.execute(
        pull.insert().values(
            corp_id=corp,
            expense_month=month,
            revision=revision,
            payload_hash=fingerprint,
            status=status,
            fetched_at=fetched_at,
            quality=quality,
        )
    ).inserted_primary_key[0]
    return pull_id, revision


def failed_pull(
    connection: Connection,
    tables: Tables,
    corp: str,
    month: date,
    fetched_at: datetime,
    error_code: str,
    issues: list[dict] | None = None,
) -> int:
    quality: dict = {"error_code": error_code}
    if issues is not None:
        quality["issues"] = issues
    _, revision = create_pull(
        connection,
        tables,
        corp,
        month,
        hashlib.sha256(error_code.encode()).hexdigest(),
        fetched_at,
        "failed",
        quality,
    )
    return revision


def publish_month(
    connection: Connection,
    tables: Tables,
    *,
    corp: str,
    entity: int,
    actor: int,
    month: date,
    rows: list[ExpenseRow],
    warnings: list[ExpenseWarning],
    office_stores: tuple[int, ...] | None,
    office_reason: str | None,
    business_start: datetime,
    fetched_at: datetime,
    request_id: str,
    hold_incomplete: bool = False,
) -> MonthImport:
    period_id = lock_report_month(connection, tables, entity, month)
    active, latest = current_pulls(connection, tables, corp, month)
    if latest and latest["fetched_at"] > fetched_at:
        return MonthImport(
            month, active["revision"] if active else 0, 0, 0, 0, "outdated"
        )
    if hold_incomplete and warnings:
        counts = Counter((expense_category(w.expenseType), w.code) for w in warnings)
        issues = [
            {"category": category, "code": code, "count": count}
            for (category, code), count in sorted(counts.items())
        ]
        revision = failed_pull(
            connection, tables, corp, month, fetched_at, "oa_archive_incomplete", issues
        )
        return MonthImport(month, revision, len(rows), 0, len(warnings), "failed")
    plan, issues = expense_plan(
        connection,
        tables,
        corp,
        entity,
        month,
        fetched_at.replace(tzinfo=UTC)
        .astimezone(business_start.tzinfo)
        .date()
        .replace(day=1),
        rows,
        warnings,
        office_stores,
        business_start,
    )
    fingerprint = expense_fingerprint(plan, warnings, issues)
    pull, row_table, share_table = (
        tables[name]
        for name in ("oa_expense_pull", "oa_expense_row", "oa_expense_share")
    )
    share_count = sum(len(shares) for _, _, shares in plan)
    review_count = sum(issue["count"] for issue in issues)
    if active and active["payload_hash"] == fingerprint:
        connection.execute(
            pull.update().where(pull.c.id == active["id"]).values(fetched_at=fetched_at)
        )
        return MonthImport(
            month, active["revision"], len(rows), share_count, review_count, "unchanged"
        )
    if active:
        connection.execute(
            pull.update().where(pull.c.id == active["id"]).values(status="superseded")
        )
    pull_id, revision = create_pull(
        connection,
        tables,
        corp,
        month,
        fingerprint,
        fetched_at,
        "published",
        {"issues": issues},
    )
    for row, amount, shares in plan:
        scope = (
            "all"
            if row.departmentName is None
            else "dept:" + hashlib.sha256(row.departmentName.encode()).hexdigest()
        )
        row_id = connection.execute(
            row_table.insert().values(
                pull_id=pull_id,
                expense_type=row.expenseType,
                scope_key=scope,
                department_name=row.departmentName,
                amount=amount,
                currency=row.currency,
                approval_count=row.approvalCount,
            )
        ).inserted_primary_key[0]
        if shares:
            connection.execute(
                share_table.insert(),
                [
                    {
                        "row_id": row_id,
                        "store_id": share.store_id,
                        "mapping_id": share.mapping_id,
                        "basis": share.basis,
                        "amount": share.amount,
                    }
                    for share in shares
                ],
            )
    queue_report_refresh(
        connection, tables, period_id, "oa_expense_pull", pull_id, revision, "all"
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="oa.expenses.publish",
        entity_type="oa_expense_pull",
        entity_id=pull_id,
        recorded_at=utc_now(),
        actor_type="task",
        values={
            "month": month.isoformat()[:7],
            "revision": revision,
            "rows": len(rows),
            "shares": share_count,
            "office_roster": list(office_stores) if office_stores else None,
            "office_reason": office_reason,
        },
    )
    return MonthImport(
        month, revision, len(rows), share_count, review_count, "published"
    )


def sync_operating_expenses(
    engine: Engine,
    tables: Tables,
    settings: OaSourceSettings,
    login: str,
    start: str,
    end: str,
    *,
    office_stores: tuple[int, ...] | None = None,
    office_reason: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[MonthImport]:
    months = months_in(start, end)
    if office_stores is not None:
        if (
            len(months) != 1
            or not office_stores
            or not office_reason
            or not office_reason.strip()
            or len(office_reason) > 500
        ):
            raise BusinessError("oa_office_selection_invalid", 422)
        office_stores = tuple(sorted(set(office_stores)))
    with engine.connect() as connection:
        authorize_sync(connection, tables, login, settings.corp_id)
    fetched_at = utc_now()
    request_id = uuid4().hex
    try:
        payload = read_operating_expenses(settings, start, end, transport=transport)
    except BusinessError as error:
        if error.status == 502:
            error_code = error.code

            def record_failure(connection: Connection) -> None:
                _, entity, _ = authorize_sync(
                    connection, tables, login, settings.corp_id, bind=True
                )
                for month in months:
                    lock_report_month(connection, tables, entity, month)
                    _, recent = current_pulls(
                        connection, tables, settings.corp_id, month
                    )
                    if recent is None or recent["fetched_at"] <= fetched_at:
                        failed_pull(
                            connection,
                            tables,
                            settings.corp_id,
                            month,
                            fetched_at,
                            error_code,
                        )

            write_transaction(engine, record_failure)
        raise
    return write_transaction(
        engine,
        lambda connection: publish_response(
            connection,
            tables,
            payload,
            login,
            months,
            fetched_at,
            request_id,
            office_stores,
            office_reason,
            hold_incomplete=isinstance(settings, OaPostgresSettings),
        ),
    )


def publish_response(
    connection: Connection,
    tables: Tables,
    payload: OaResponse,
    login: str,
    months: list[date],
    fetched_at: datetime,
    request_id: str,
    office_stores: tuple[int, ...] | None,
    office_reason: str | None,
    *,
    hold_incomplete: bool = False,
) -> list[MonthImport]:
    actor, entity, start = authorize_sync(
        connection, tables, login, payload.corpId, bind=True
    )
    rows_by_month = defaultdict(list)
    for row in payload.data:
        rows_by_month[month_start(row.month)].append(row)
    warnings = {warning_signature(warning): warning for warning in payload.warnings}
    results = []
    for month in months:
        applicable = [
            warning
            for warning in warnings.values()
            if warning.month is None or month_start(warning.month) == month
        ]
        results.append(
            publish_month(
                connection,
                tables,
                corp=payload.corpId,
                entity=entity,
                actor=actor,
                month=month,
                rows=rows_by_month[month],
                warnings=applicable,
                office_stores=office_stores,
                office_reason=office_reason,
                business_start=start,
                fetched_at=fetched_at,
                request_id=request_id,
                hold_incomplete=hold_incomplete,
            )
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read OA monthly operating expenses into FIFO"
    )
    parser.add_argument(
        "--legacy-env",
        type=Path,
        help="Read operating expense source settings from the old project",
    )
    parser.add_argument(
        "--from-month", required=True, help="First expense month (YYYY-MM)"
    )
    parser.add_argument("--to-month", help="Last expense month (inclusive)")
    parser.add_argument(
        "--office-store",
        type=int,
        action="append",
        help="Select a store for a single month's office fee",
    )
    parser.add_argument("--reason", help="Explain an explicit office membership change")
    args = parser.parse_args()
    try:
        settings = OaSettings.load(args.legacy_env)
        engine = create_db_engine(database_url())
        try:
            results = sync_operating_expenses(
                engine,
                Tables(engine),
                settings,
                os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev"),
                args.from_month,
                args.to_month or args.from_month,
                office_stores=tuple(args.office_store)
                if args.office_store is not None
                else None,
                office_reason=args.reason,
            )
        finally:
            engine.dispose()
    except BusinessError as error:
        print(f"status={error.code}")
        return 1
    except Exception:  # noqa: BLE001 - Keep database and OA response details out of the CLI log.
        print("status=oa_sync_failed")
        return 1
    for result in results:
        print(
            f"month={result.month:%Y-%m} status={result.outcome} revision={result.revision} "
            f"rows={result.rows} shares={result.shares} review={result.review_items}"
        )
    return int(any(result.outcome == "failed" for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
