"""Store-month amounts derived from published OA shares and local revisions."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import and_, case, func, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from fifo_app.contracts import exact_decimal
from fifo_app.database import Tables
from fifo_app.oa_client import CATEGORIES, PAYROLL_TYPES, ExpenseCategory, month_start
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh

OA_SOURCE = "dingtalk_oa"
EXPENSE_READ = "expenses.read"
EXPENSE_WRITE = "expenses.write"
EXPENSE_PAYROLL = "expenses.payroll"
EXPENSE_SYNC = "expenses.sync"


class ExpenseEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["override", "clear"]
    currency: Literal["CNY"] = "CNY"
    amount: (
        Annotated[
            Decimal,
            BeforeValidator(exact_decimal, json_schema_input_type=str | int),
            Field(max_digits=20, decimal_places=6, allow_inf_nan=False),
        ]
        | None
    ) = None
    revision: Annotated[int, Field(ge=0, le=2_147_483_646, strict=True)]
    oa_revision: Annotated[int, Field(gt=0, le=2_147_483_647, strict=True)] | None = (
        None
    )
    request_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
    ]
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]

    @model_validator(mode="after")
    def check_amount(self) -> "ExpenseEdit":
        if (self.action == "clear") != (self.amount is None):
            raise ValueError("Set an amount for override and omit it when clearing")
        return self


class ExpenseValue(BaseModel):
    category: ExpenseCategory
    currency: Literal["CNY"] = "CNY"
    oa_amount: Decimal | None
    manual_amount: Decimal | None
    effective_amount: Decimal | None
    effective_source: Literal["oa", "override", "pending"]
    oa_revision: int | None
    revision: int
    sync_state: Literal["current", "empty", "pending", "review", "stale"]
    fetched_at: datetime | None


class StoreExpenses(BaseModel):
    store_id: str
    month: str
    items: list[ExpenseValue]


class ExpenseWriteResult(BaseModel):
    saved_revision: int
    duplicate: bool
    current: ExpenseValue


def require_expense(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    code: str,
    store_id: int | None = None,
) -> None:
    if not has_permission(connection, tables, actor_id, code, store_id):
        raise BusinessError("expense_permission_denied", 403)


def business_store(connection: Connection, tables: Tables, store_id: int) -> int:
    entity, _, _ = business_calendar(connection, tables)
    store = tables["store"]
    if (
        connection.scalar(
            select(store.c.id).where(
                store.c.id == store_id, store.c.entity_id == entity
            )
        )
        is None
    ):
        raise BusinessError("store_not_found", 404)
    return entity


def oa_corp(connection: Connection, tables: Tables) -> str | None:
    account = tables["source_account"]
    ids = connection.scalars(
        select(account.c.account_key)
        .where(account.c.source_code == OA_SOURCE, account.c.active == 1)
        .limit(2)
    ).all()
    if len(ids) > 1:
        raise BusinessError("oa_entity_conflict")
    return ids[0] if ids else None


def current_pulls(
    connection: Connection, tables: Tables, corp: str | None, month: date
):
    if corp is None:
        return None, None
    pull = tables["oa_expense_pull"]
    query = select(pull).where(pull.c.corp_id == corp, pull.c.expense_month == month)
    active = (
        connection.execute(query.where(pull.c.status == "published"))
        .mappings()
        .one_or_none()
    )
    recent = (
        connection.execute(
            query.order_by(pull.c.fetched_at.desc(), pull.c.revision.desc()).limit(1)
        )
        .mappings()
        .one_or_none()
    )
    return active, recent


def store_values(
    connection: Connection,
    tables: Tables,
    store_id: int,
    month: date,
    categories: tuple[ExpenseCategory, ...] = CATEGORIES,
) -> list[ExpenseValue]:
    active, recent = current_pulls(
        connection, tables, oa_corp(connection, tables), month
    )
    automatic = {}
    flagged = set()
    if active is not None:
        row, share = tables["oa_expense_row"], tables["oa_expense_share"]
        category = case(
            (row.c.expense_type.in_(PAYROLL_TYPES), "payroll"), else_=row.c.expense_type
        )
        totals = connection.execute(
            select(category.label("category"), func.sum(share.c.amount).label("amount"))
            .select_from(row.join(share, share.c.row_id == row.c.id))
            .where(
                row.c.pull_id == active["id"],
                share.c.store_id == store_id,
                row.c.currency == "CNY",
                category.in_(categories),
            )
            .group_by(category)
        )
        automatic = {total.category: total.amount for total in totals}
        flagged = {
            issue["category"] for issue in (active["quality"] or {}).get("issues", [])
        }
    inputs = tables["store_expense_input"]
    latest = (
        select(inputs.c.category, func.max(inputs.c.revision).label("revision"))
        .where(
            inputs.c.store_id == store_id,
            inputs.c.expense_month == month,
            inputs.c.currency == "CNY",
            inputs.c.category.in_(categories),
        )
        .group_by(inputs.c.category)
        .subquery()
    )
    actions = {
        item["category"]: item
        for item in connection.execute(
            select(inputs)
            .join(
                latest,
                and_(
                    latest.c.category == inputs.c.category,
                    latest.c.revision == inputs.c.revision,
                ),
            )
            .where(
                inputs.c.store_id == store_id,
                inputs.c.expense_month == month,
                inputs.c.currency == "CNY",
            )
        ).mappings()
    }

    values = []
    for name in categories:
        oa_amount = automatic.get(name)
        action = actions.get(name)
        manual_amount = (
            action["amount"] if action and action["action"] == "override" else None
        )
        if active is None:
            sync_state = "pending"
        elif recent["status"] == "failed":
            sync_state = "stale"
        elif name in flagged:
            sync_state = "review"
        else:
            sync_state = "current" if oa_amount is not None else "empty"
        values.append(
            ExpenseValue(
                category=name,
                oa_amount=oa_amount,
                manual_amount=manual_amount,
                effective_amount=manual_amount
                if manual_amount is not None
                else oa_amount,
                effective_source="override"
                if manual_amount is not None
                else ("oa" if oa_amount is not None else "pending"),
                oa_revision=active["revision"] if active else None,
                revision=action["revision"] if action else 0,
                sync_state=sync_state,
                fetched_at=active["fetched_at"].replace(tzinfo=UTC) if active else None,
            )
        )
    return values


def read_store_expenses(
    connection: Connection, tables: Tables, actor_id: int, store_id: int, month: str
) -> StoreExpenses:
    require_expense(connection, tables, actor_id, EXPENSE_READ, store_id)
    business_store(connection, tables, store_id)
    categories = (
        CATEGORIES
        if has_permission(connection, tables, actor_id, EXPENSE_PAYROLL, store_id)
        else (
            "office_space",
            "shared_admin",
        )
    )
    return StoreExpenses(
        store_id=str(store_id),
        month=month,
        items=store_values(
            connection,
            tables,
            store_id,
            month_start(month),
            categories,
        ),
    )


def update_store_expense(
    connection: Connection,
    tables: Tables,
    actor_id: int,
    request_id: str,
    store_id: int,
    month_value: str,
    category: ExpenseCategory,
    edit: ExpenseEdit,
) -> ExpenseWriteResult:
    require_expense(connection, tables, actor_id, EXPENSE_READ, store_id)
    require_expense(connection, tables, actor_id, EXPENSE_WRITE, store_id)
    if category == "payroll":
        require_expense(connection, tables, actor_id, EXPENSE_PAYROLL, store_id)
    entity = business_store(connection, tables, store_id)
    settings = tables["business_settings"]
    connection.execute(
        select(settings.c.id).where(settings.c.id == entity).with_for_update(read=True)
    ).scalar_one()
    month = month_start(month_value)
    period_id = lock_report_month(connection, tables, entity, month)
    inputs = tables["store_expense_input"]
    current = store_values(connection, tables, store_id, month, (category,))[0]
    existing = (
        connection.execute(
            select(inputs).where(inputs.c.request_key == edit.request_key)
        )
        .mappings()
        .one_or_none()
    )
    facts = {
        "store_id": store_id,
        "expense_month": month,
        "category": category,
        "currency": edit.currency,
        "action": edit.action,
        "amount": edit.amount,
        "observed_oa_revision": edit.oa_revision,
        "revision": edit.revision + 1,
        "reason": edit.reason,
        "operator_id": actor_id,
    }
    if existing is not None:
        if any(existing[key] != value for key, value in facts.items()):
            raise BusinessError("expense_request_conflict")
        return ExpenseWriteResult(
            saved_revision=existing["revision"], duplicate=True, current=current
        )
    if current.revision != edit.revision or current.oa_revision != edit.oa_revision:
        raise BusinessError("expense_version_conflict")
    active, _ = current_pulls(connection, tables, oa_corp(connection, tables), month)
    recorded = utc_now()
    try:
        input_id = connection.execute(
            inputs.insert().values(
                **facts,
                observed_pull_id=active["id"] if active else None,
                request_key=edit.request_key,
                recorded_at=recorded,
            )
        ).inserted_primary_key[0]
    except IntegrityError as error:
        if error.orig.args and error.orig.args[0] == 1062:
            raise BusinessError("expense_request_conflict") from None
        raise
    value = store_values(connection, tables, store_id, month, (category,))[0]
    if (value.effective_amount, value.effective_source) != (
        current.effective_amount,
        current.effective_source,
    ):
        queue_report_refresh(
            connection,
            tables,
            period_id,
            "store_expense_input",
            input_id,
            value.revision,
            f"store:{store_id}",
        )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor_id,
        action=f"expenses.{edit.action}",
        entity_type="store_expense_input",
        entity_id=input_id,
        recorded_at=recorded,
        values={
            "store_id": str(store_id),
            "month": month_value,
            "category": category,
            "revision": value.revision,
            "previous_source": current.effective_source,
            "effective_source": value.effective_source,
        },
    )
    return ExpenseWriteResult(
        saved_revision=value.revision, duplicate=False, current=value
    )
