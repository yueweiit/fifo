"""Store-month exchange-rate revisions shared by the accounting reports."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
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
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from fifo_app.contracts import exact_decimal
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)
from fifo_app.report_periods import lock_report_month, queue_report_refresh

FX_MANAGE = "reports.fx.manage"
FX_SYNC = "reports.fx.sync"
FX_REFRESH_SOURCE = "store_fx"
FX_LOOKBACK_DAYS = 14
FX_SOURCE = "Frankfurter/ECB"
FX_STEP = Decimal("0.00000001")
FX_LIMIT = Decimal(10_000_000_000)
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Rate = Annotated[
    Decimal,
    BeforeValidator(exact_decimal),
    Field(gt=0, max_digits=18, decimal_places=8, allow_inf_nan=False),
]


class FxEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "manual"]
    manual_rate: Rate | None = None
    expected_revision: Annotated[int, Field(ge=0, le=2_147_483_646, strict=True)]
    request_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""

    @model_validator(mode="after")
    def matching_mode(self):
        if (self.mode == "manual") != (self.manual_rate is not None):
            raise ValueError("Supply a positive rate in manual mode only")
        return self


class FxView(BaseModel):
    store_id: str
    month: str
    currency: str
    mode: Literal["fixed", "auto", "manual"]
    revision: int
    rate_to_cny: Decimal | None
    manual_rate: Decimal | None = None
    quote_date: date | None = None
    source: str | None = None
    status: Literal["available", "month_not_closed", "missing"]
    is_provisional: bool = False
    recorded_at: datetime | None = None
    note: str = ""


class FxWriteResult(BaseModel):
    saved_revision: int
    duplicate: bool
    current: FxView


@dataclass(frozen=True)
class ExchangeRate:
    rate: Decimal
    revision: int | None = None
    provisional: bool = False
    source: str | None = None
    quote_date: date | None = None


@dataclass(frozen=True)
class MonthQuote:
    rate: Decimal
    day: date


def month_last(month):
    return month.replace(day=monthrange(month.year, month.month)[1])


def valid_quote_date(day, month_end):
    return (
        day is not None
        and month_end - timedelta(days=FX_LOOKBACK_DAYS) <= day <= month_end
    )


def effective_rate(row, month_end, today):
    if row is None or row.rate_to_cny is None or row.rate_to_cny <= 0:
        return None
    if row.mode == "manual":
        return ExchangeRate(row.rate_to_cny, row.revision, today <= month_end, "manual")
    if (
        today >= month_end
        and valid_quote_date(row.quote_date, month_end)
        and row.source
    ):
        return ExchangeRate(
            row.rate_to_cny, row.revision, source=row.source, quote_date=row.quote_date
        )
    return None


def latest_rate_rows(connection, tables, entity, months, store_ids=None):
    rate, period = tables["store_fx_revision"], tables["report_period"]
    query = (
        select(
            rate,
            period.c.report_month,
            func.row_number()
            .over(
                partition_by=(rate.c.period_id, rate.c.store_id, rate.c.currency),
                order_by=rate.c.revision.desc(),
            )
            .label("position"),
        )
        .select_from(rate.join(period, period.c.id == rate.c.period_id))
        .where(period.c.entity_id == entity, period.c.report_month.in_(months))
    )
    if store_ids is not None:
        query = query.where(rate.c.store_id.in_(store_ids))
    ranked = query.subquery()
    return connection.execute(select(ranked).where(ranked.c.position == 1))


def latest_rates(connection, tables, entity, month, store_id=None):
    shops = None if store_id is None else (store_id,)
    return {
        (row.store_id, row.currency): row
        for row in latest_rate_rows(connection, tables, entity, (month,), shops)
    }


def monthly_rates(connection, tables, entity, store_id, month, month_end, today):
    rates = {"CNY": ExchangeRate(Decimal(1))}
    for (_, currency), row in latest_rates(
        connection, tables, entity, month, store_id
    ).items():
        active = effective_rate(row, month_end, today)
        if active is not None:
            rates[currency] = active
    return rates


def period_rates(connection, tables, entity, shops, month_ends, today):
    result = {}
    for row in latest_rate_rows(connection, tables, entity, list(month_ends), shops):
        active = effective_rate(row, month_ends[row.report_month], today)
        if active is not None:
            result.setdefault((row.report_month, row.store_id), {})[row.currency] = active
    return result


def fx_store(connection, tables, actor, store_id, *, edit=False):
    allowed = has_permission(connection, tables, actor, FX_MANAGE, store_id)
    if not allowed and (
        edit
        or not has_permission(
            connection, tables, actor, "reports.profit_loss.read", store_id
        )
    ):
        raise BusinessError("report_fx_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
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
    return entity, utc_now().replace(tzinfo=UTC).astimezone(timezone).date(), timezone


def fx_view(store_id, month, currency, today, row=None):
    common = {
        "store_id": str(store_id),
        "month": month.isoformat()[:7],
        "currency": currency,
    }
    if currency == "CNY":
        return FxView(
            **common,
            mode="fixed",
            revision=0,
            rate_to_cny=Decimal(1),
            source="CNY",
            status="available",
        )
    end = month_last(month)
    active = effective_rate(row, end, today)
    return FxView(
        **common,
        mode=row.mode if row else "auto",
        revision=row.revision if row else 0,
        rate_to_cny=active.rate if active else None,
        manual_rate=row.rate_to_cny if row and row.mode == "manual" else None,
        quote_date=active.quote_date if active else None,
        source=active.source if active else None,
        status="available"
        if active
        else "month_not_closed"
        if today < end
        else "missing",
        is_provisional=active.provisional if active else False,
        recorded_at=row.recorded_at.replace(tzinfo=UTC) if row else None,
        note=(row.note or "") if row else "",
    )


def read_rate(connection, tables, actor, store_id, month, currency):
    entity, today, _ = fx_store(connection, tables, actor, store_id)
    row = latest_rates(connection, tables, entity, month, store_id).get(
        (store_id, currency)
    )
    return fx_view(store_id, month, currency, today, row)


def rate_history(tables, store_id, period_id, currency):
    rate = tables["store_fx_revision"]
    return select(rate).where(
        rate.c.store_id == store_id,
        rate.c.period_id == period_id,
        rate.c.currency == currency,
    )


def evidence(active):
    if active is None:
        return None
    return active.rate, active.source, active.quote_date, active.provisional


def append_rate(
    connection,
    tables,
    *,
    store_id,
    period_id,
    month,
    currency,
    current,
    today,
    mode,
    amount,
    quote_date,
    source,
    actor,
    request_id,
    request_key,
    note,
    automated=False,
):
    rates = tables["store_fx_revision"]
    revision = (current.revision if current else 0) + 1
    if revision > 2_147_483_647:
        raise BusinessError("report_fx_revision_exhausted")
    now = utc_now()
    try:
        identifier = connection.execute(
            rates.insert().values(
                store_id=store_id,
                period_id=period_id,
                currency=currency,
                revision=revision,
                mode=mode,
                rate_to_cny=amount,
                quote_date=quote_date,
                source=source,
                operator_id=None if automated else actor,
                note=note,
                recorded_at=now,
                request_key=request_key,
            )
        ).inserted_primary_key[0]
    except IntegrityError as error:
        if error.orig.args and error.orig.args[0] == 1062:
            raise BusinessError("report_fx_request_conflict") from error
        raise
    row = connection.execute(select(rates).where(rates.c.id == identifier)).one()
    end = month_last(month)
    if evidence(effective_rate(current, end, today)) != evidence(
        effective_rate(row, end, today)
    ):
        queue_report_refresh(
            connection,
            tables,
            period_id,
            FX_REFRESH_SOURCE,
            identifier,
            revision,
            f"store:{store_id}",
        )
    before = fx_view(store_id, month, currency, today, current)
    after = fx_view(store_id, month, currency, today, row)
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        actor_type="task" if automated else "user",
        action="reports.fx.quote" if automated else "reports.fx.update",
        entity_type="store_fx_revision",
        entity_id=identifier,
        before_values=before.model_dump(mode="json"),
        values=after.model_dump(mode="json"),
        recorded_at=now,
    )
    return after


def update_rate(connection, tables, actor, request_id, store_id, month, currency, edit):
    entity, today, _ = fx_store(connection, tables, actor, store_id, edit=True)
    if currency == "CNY":
        raise BusinessError("report_fx_cny_fixed", 422)
    period_id = lock_report_month(connection, tables, entity, month)
    rates = tables["store_fx_revision"]
    history = rate_history(tables, store_id, period_id, currency)
    row = connection.execute(
        history.order_by(rates.c.revision.desc()).limit(1)
    ).one_or_none()
    existing = connection.execute(
        select(rates).where(rates.c.request_key == edit.request_key)
    ).one_or_none()
    if existing:
        if (
            existing.store_id,
            existing.period_id,
            existing.currency,
            existing.operator_id,
            existing.mode,
            (existing.note or ""),
            existing.revision,
        ) != (
            store_id,
            period_id,
            currency,
            actor,
            edit.mode,
            edit.note,
            edit.expected_revision + 1,
        ) or (edit.mode == "manual" and existing.rate_to_cny != edit.manual_rate):
            raise BusinessError("report_fx_request_conflict")
        return FxWriteResult(
            saved_revision=existing.revision,
            duplicate=True,
            current=fx_view(store_id, month, currency, today, row),
        )
    if edit.expected_revision != (row.revision if row else 0):
        raise BusinessError("report_fx_version_conflict")
    quote = None
    end = month_last(month)
    if edit.mode == "auto" and today >= end:
        quote = connection.execute(
            history.where(
                rates.c.mode == "auto",
                rates.c.rate_to_cny > 0,
                rates.c.source.is_not(None),
                rates.c.quote_date.between(end - timedelta(days=FX_LOOKBACK_DAYS), end),
            )
            .order_by(rates.c.quote_date.desc(), rates.c.revision.desc())
            .limit(1)
        ).one_or_none()
    current = append_rate(
        connection,
        tables,
        store_id=store_id,
        period_id=period_id,
        month=month,
        currency=currency,
        current=row,
        today=today,
        mode=edit.mode,
        amount=quote.rate_to_cny if quote else edit.manual_rate,
        quote_date=quote.quote_date if quote else None,
        source=quote.source if quote else "manual" if edit.mode == "manual" else None,
        actor=actor,
        request_id=request_id,
        request_key=edit.request_key,
        note=edit.note,
    )
    return FxWriteResult(
        saved_revision=current.revision, duplicate=False, current=current
    )


def publish_quote(
    connection,
    tables,
    entity,
    actor,
    store_id,
    month,
    currency,
    expected_revision,
    quote: MonthQuote,
    today,
    request_id,
):
    end = month_last(month)
    if currency == "CNY" or today < end or not valid_quote_date(quote.day, end):
        return False
    period_id = lock_report_month(connection, tables, entity, month)
    rates = tables["store_fx_revision"]
    row = connection.execute(
        rate_history(tables, store_id, period_id, currency)
        .order_by(rates.c.revision.desc())
        .limit(1)
    ).one_or_none()
    if (row.revision if row else 0) != expected_revision or (
        row and row.mode == "manual"
    ):
        return False
    active = effective_rate(row, end, today)
    if active and (
        active.quote_date > quote.day
        or (active.quote_date, active.rate, active.source)
        == (quote.day, quote.rate, FX_SOURCE)
    ):
        return False
    append_rate(
        connection,
        tables,
        store_id=store_id,
        period_id=period_id,
        month=month,
        currency=currency,
        current=row,
        today=today,
        mode="auto",
        amount=quote.rate,
        quote_date=quote.day,
        source=FX_SOURCE,
        actor=actor,
        request_id=request_id,
        request_key=f"fx:{store_id}:{period_id}:{currency}:{expected_revision}",
        note=row.note if row else None,
        automated=True,
    )
    return True
