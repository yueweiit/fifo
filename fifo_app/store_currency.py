"""Effective-dated transaction currencies for each store."""

from datetime import UTC, date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from fifo_app.access import ACCESS_MANAGE, SETTINGS_READ, STORE_CURRENCY_MANAGE
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)

# ISO 4217 List One, 2026-09-17 revision. Currency entries with a numeric
# minor unit, excluding funds. Existing store codes remain visible in history.
# fmt: off
TRADE_CURRENCIES = frozenset((
    "AED", "AFN", "ALL", "AMD", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD",
    "BDT", "BHD", "BIF", "BMD", "BND", "BOB", "BRL", "BSD", "BTN", "BWP", "BYN",
    "BZD", "CAD", "CDF", "CHF", "CLP", "CNY", "COP", "CRC", "CUP", "CVE", "CZK",
    "DJF", "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD", "FKP", "GBP",
    "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF",
    "IDR", "ILS", "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS",
    "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD",
    "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU", "MUR",
    "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR", "NZD",
    "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RON", "RSD",
    "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SOS",
    "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB", "TJS", "TMT", "TND", "TOP",
    "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "UYU", "UZS", "VED", "VES",
    "VND", "VUV", "WST", "XAF", "XCD", "XCG", "XOF", "XPF", "YER", "ZAR", "ZMW",
    "ZWG",
))
# fmt: on
MAX_REVISION = 2_147_483_647


class StoreCurrencyEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    effective_from: Annotated[date, Field(ge=date(1000, 1, 1))]
    expected_revision: Annotated[int, Field(ge=0, le=MAX_REVISION, strict=True)]
    request_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
    ]


class CurrencyRevision(BaseModel):
    id: str
    revision: int
    currency: str
    effective_from: date
    recorded_by: str
    operator_name: str | None = None
    recorded_at: datetime


class CurrencySettings(BaseModel):
    store_id: str
    store_name: str
    business_date: date
    current: CurrencyRevision | None
    latest_revision: int
    allowed_currencies: list[str]
    history: list[CurrencyRevision]
    next_before_revision: int | None
    can_manage: bool


class CurrencyWriteResult(BaseModel):
    saved: CurrencyRevision
    duplicate: bool


def currency_on_query(tables, store_id, business_date):
    revision = tables["store_currency_revision"].alias("dated_currency")
    return (
        select(revision)
        .where(
            revision.c.store_id == store_id, revision.c.effective_from <= business_date
        )
        .order_by(revision.c.effective_from.desc(), revision.c.revision.desc())
        .limit(1)
    )


def can_manage_currency(connection, tables, actor, store_id):
    return has_permission(connection, tables, actor, STORE_CURRENCY_MANAGE, store_id)


def currency_store(connection, tables, actor, store_id, *, write=False):
    can_manage = can_manage_currency(connection, tables, actor, store_id)
    if not can_manage and (
        write
        or not any(
            has_permission(connection, tables, actor, permission)
            for permission in (SETTINGS_READ, ACCESS_MANAGE)
        )
    ):
        raise BusinessError("store_currency_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    store = tables["store"]
    query = select(store.c.name).where(
        store.c.id == store_id, store.c.entity_id == entity
    )
    name = connection.scalar(query.with_for_update() if write else query)
    if name is None:
        raise BusinessError("store_not_found", 404)
    today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
    return name, today, can_manage


def currency_revision(row):
    return CurrencyRevision(
        id=str(row.id),
        revision=row.revision,
        currency=row.currency,
        effective_from=row.effective_from,
        recorded_by=str(row.recorded_by),
        operator_name=row._mapping.get("operator_name"),
        recorded_at=row.recorded_at.replace(tzinfo=UTC),
    )


def read_currency_settings(connection, tables, actor, store_id, before_revision, limit):
    name, today, can_manage = currency_store(connection, tables, actor, store_id)
    revision, user = tables["store_currency_revision"], tables["app_user"]
    current = connection.execute(
        currency_on_query(tables, store_id, today)
    ).one_or_none()
    store_filter = revision.c.store_id == store_id
    latest = connection.scalar(
        select(func.max(revision.c.revision)).where(store_filter)
    )
    query = (
        select(revision, user.c.display_name.label("operator_name"))
        .join(user, user.c.id == revision.c.recorded_by)
        .where(store_filter)
    )
    if before_revision:
        query = query.where(revision.c.revision < before_revision)
    rows = connection.execute(
        query.order_by(revision.c.revision.desc()).limit(limit + 1)
    ).all()
    choices = []
    if can_manage:
        known_codes = connection.scalars(
            select(revision.c.currency).where(store_filter).distinct()
        )
        choices = sorted(TRADE_CURRENCIES.union(known_codes))
    return CurrencySettings(
        store_id=str(store_id),
        store_name=name,
        business_date=today,
        current=currency_revision(current) if current else None,
        latest_revision=latest or 0,
        allowed_currencies=choices,
        history=[currency_revision(row) for row in rows[:limit]],
        next_before_revision=rows[limit - 1].revision if len(rows) > limit else None,
        can_manage=can_manage,
    )


def update_currency(connection, tables, actor, request_id, store_id, edit):
    currency_store(connection, tables, actor, store_id, write=True)
    revision = tables["store_currency_revision"]
    store_filter = revision.c.store_id == store_id
    existing = connection.execute(
        select(revision).where(store_filter, revision.c.request_key == edit.request_key)
    ).one_or_none()
    if existing is not None:
        if (
            existing.currency,
            existing.effective_from,
            existing.recorded_by,
            existing.revision,
        ) != (
            edit.currency,
            edit.effective_from,
            actor,
            edit.expected_revision + 1,
        ):
            raise BusinessError("store_currency_request_conflict")
        return CurrencyWriteResult(saved=currency_revision(existing), duplicate=True)

    latest = (
        connection.scalar(select(func.max(revision.c.revision)).where(store_filter))
        or 0
    )
    if latest != edit.expected_revision:
        raise BusinessError("store_currency_version_conflict")
    if latest == MAX_REVISION:
        raise BusinessError("store_currency_revision_exhausted")
    if (
        edit.currency not in TRADE_CURRENCIES
        and connection.scalar(
            select(revision.c.id)
            .where(store_filter, revision.c.currency == edit.currency)
            .limit(1)
        )
        is None
    ):
        raise BusinessError("store_currency_unsupported", 422)

    previous = connection.execute(
        currency_on_query(tables, store_id, edit.effective_from)
    ).one_or_none()
    recorded_at = utc_now()
    identifier = connection.execute(
        revision.insert().values(
            store_id=store_id,
            revision=latest + 1,
            currency=edit.currency,
            effective_from=edit.effective_from,
            recorded_by=actor,
            recorded_at=recorded_at,
            request_key=edit.request_key,
        )
    ).inserted_primary_key[0]
    saved = CurrencyRevision(
        id=str(identifier),
        revision=latest + 1,
        currency=edit.currency,
        effective_from=edit.effective_from,
        recorded_by=str(actor),
        recorded_at=recorded_at.replace(tzinfo=UTC),
    )
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="store.currency.update",
        entity_type="store",
        entity_id=store_id,
        before_values=currency_revision(previous).model_dump(mode="json")
        if previous
        else None,
        values=saved.model_dump(mode="json"),
        recorded_at=recorded_at,
    )
    return CurrencyWriteResult(saved=saved, duplicate=False)
