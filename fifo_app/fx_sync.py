"""Fetch and publish monthly ECB quotes using the legacy Frankfurter rule."""

import argparse
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from time import sleep
from uuid import uuid4

import httpx
from sqlalchemy import and_, func, select

from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.fx_rates import (
    FX_LIMIT,
    FX_LOOKBACK_DAYS,
    FX_STEP,
    FX_SYNC,
    MonthQuote,
    effective_rate,
    fx_store,
    fx_view,
    latest_rates,
    month_last,
    publish_quote,
    valid_quote_date,
)
from fifo_app.oa_client import month_start
from fifo_app.operations import (
    BusinessError,
    active_actor,
    business_calendar,
    has_permission,
    utc_now,
    write_transaction,
)
from fifo_app.profit_loss import month_bounds, month_order_query, refund_month_facts

FRANKFURTER = "https://api.frankfurter.dev/v1"


class QuoteUnavailable(Exception):
    pass


def fetch_month_quote(client: httpx.Client, currency: str, cutoff: date) -> MonthQuote:
    first = cutoff - timedelta(days=FX_LOOKBACK_DAYS)
    try:
        response = client.get(
            f"{FRANKFURTER}/{first.isoformat()}..{cutoff.isoformat()}",
            params={"base": currency, "symbols": "CNY"},
        )
        response.raise_for_status()
        payload = response.json(parse_float=Decimal)
    except (httpx.HTTPError, ValueError) as error:
        raise QuoteUnavailable from error
    if (
        not isinstance(payload, dict)
        or payload.get("base") != currency
        or not isinstance(payload.get("rates"), dict)
    ):
        raise QuoteUnavailable

    quotes = []
    for raw_date, values in payload["rates"].items():
        try:
            day = date.fromisoformat(raw_date)
            rate = Decimal(str(values["CNY"]))
        except (TypeError, KeyError, ValueError, InvalidOperation):
            continue
        if (
            not valid_quote_date(day, cutoff)
            or not rate.is_finite()
            or not 0 < rate < FX_LIMIT
        ):
            continue
        rounded = rate.quantize(FX_STEP, rounding=ROUND_HALF_UP)
        if 0 < rounded < FX_LIMIT:
            quotes.append(MonthQuote(rounded, day))
    if not quotes:
        raise QuoteUnavailable
    return max(quotes, key=lambda item: item.day)


def used_currencies(connection, tables, entity, month, timezone, store_id=None):
    start, stop, end = month_bounds(month, timezone)
    order, origin, refund, store = (
        tables[name]
        for name in (
            "sales_order",
            "sales_order_revision",
            "sales_refund_revision",
            "store",
        )
    )
    posted = (
        month_order_query(tables, store_id, start, stop)
        .where(order.c.stock_state == "posted")
        .subquery()
    )
    sales = (
        select(posted.c.store_id, origin.c.currency)
        .select_from(
            posted.join(
                origin,
                and_(
                    origin.c.order_id == posted.c.id,
                    origin.c.revision_no == posted.c.applied_revision_no,
                ),
            ).join(store, store.c.id == posted.c.store_id)
        )
        .where(
            store.c.entity_id == entity,
            origin.c.currency != "CNY",
            origin.c.source_order_amount != 0,
        )
    )
    refunds = (
        refund_month_facts(
            tables, store_id, month, end, origin.c.store_id, refund.c.currency
        )
        .join(
            store,
            store.c.id == origin.c.store_id,
        )
        .where(
            store.c.entity_id == entity,
            refund.c.currency != "CNY",
            refund.c.amount != 0,
        )
    )
    return {
        (row.store_id, row.currency) for row in connection.execute(sales.union(refunds))
    }


def configured_currencies(connection, tables, entity, month, store_id=None):
    store, revision = tables["store"], tables["store_currency_revision"]
    query = (
        select(
            revision.c.store_id,
            revision.c.currency,
            func.row_number()
            .over(
                partition_by=revision.c.store_id,
                order_by=(revision.c.effective_from.desc(), revision.c.revision.desc()),
            )
            .label("position"),
        )
        .select_from(revision.join(store, store.c.id == revision.c.store_id))
        .where(
            store.c.entity_id == entity, revision.c.effective_from <= month_last(month)
        )
    )
    query = (
        query.where(store.c.active == 1)
        if store_id is None
        else query.where(store.c.id == store_id)
    )
    ranked = query.subquery()
    return {
        (row.store_id, row.currency)
        for row in connection.execute(select(ranked).where(ranked.c.position == 1))
    }


def list_rates(connection, tables, actor, store_id, month):
    entity, today, timezone = fx_store(connection, tables, actor, store_id)
    rows = latest_rates(connection, tables, entity, month, store_id)
    pairs = (
        rows.keys()
        | used_currencies(connection, tables, entity, month, timezone, store_id)
        | configured_currencies(
            connection,
            tables,
            entity,
            month,
            store_id,
        )
    )
    currencies = {currency for _, currency in pairs} | {"CNY"}
    return [
        fx_view(store_id, month, currency, today, rows.get((store_id, currency)))
        for currency in sorted(currencies)
    ]


@dataclass(frozen=True)
class QuoteTarget:
    month: date
    store_id: int
    currency: str
    revision: int


@dataclass(frozen=True)
class SyncResult:
    targets: int
    quotes: int
    saved: int
    unavailable: list[str]


def due_quotes(connection, tables, entity, timezone, today, requested_month):
    current = today.replace(day=1)
    recent = {current, (current - timedelta(days=1)).replace(day=1)}
    if requested_month is None:
        period = tables["report_period"]
        months = (
            set(
                connection.scalars(
                    select(period.c.report_month).where(
                        period.c.entity_id == entity,
                        period.c.report_month <= current,
                    )
                )
            )
            | recent
        )
    else:
        months = {requested_month}

    targets = []
    for month in sorted(months):
        cutoff = month_last(month)
        if today < cutoff:
            continue
        revisit = requested_month is not None or month in recent
        latest = latest_rates(connection, tables, entity, month)
        pairs = (
            used_currencies(connection, tables, entity, month, timezone) | latest.keys()
        )
        if revisit:
            pairs |= configured_currencies(connection, tables, entity, month)
        for store_id, currency in sorted(pairs):
            row = latest.get((store_id, currency))
            if currency == "CNY" or (row is not None and row.mode == "manual"):
                continue
            if revisit or effective_rate(row, cutoff, today) is None:
                targets.append(
                    QuoteTarget(month, store_id, currency, row.revision if row else 0)
                )
    return targets


def sync_month_rates(
    engine, tables, client, login, *, requested_month=None, today=None
):
    with engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        actor = active_actor(connection, tables, login)
        if not has_permission(connection, tables, actor, FX_SYNC):
            raise BusinessError("report_fx_sync_permission_denied", 403)
        entity, _, timezone = business_calendar(connection, tables)
        today = today or utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
        targets = due_quotes(
            connection, tables, entity, timezone, today, requested_month
        )

    quotes = {}
    unavailable = []
    saved = 0
    for target in targets:
        key = (target.currency, target.month)
        if key not in quotes:
            try:
                quotes[key] = fetch_month_quote(
                    client, target.currency, month_last(target.month)
                )
            except QuoteUnavailable:
                quotes[key] = None
                unavailable.append(f"{target.currency} {target.month.isoformat()[:7]}")
        quote = quotes[key]
        if quote is not None:
            request_id = uuid4().hex
            saved += write_transaction(
                engine,
                lambda connection, target=target, quote=quote, request_id=request_id: (
                    publish_quote(
                        connection,
                        tables,
                        entity,
                        actor,
                        target.store_id,
                        target.month,
                        target.currency,
                        target.revision,
                        quote,
                        today,
                        request_id,
                    )
                ),
            )
    return SyncResult(len(targets), len(quotes) - len(unavailable), saved, unavailable)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once", action="store_true", help="Fetch eligible monthly rates once"
    )
    parser.add_argument("--month", help="Recheck an eligible month in YYYY-MM format")
    parser.add_argument(
        "--interval-seconds",
        default=21600,
        type=int,
        help="Interval between scheduled runs",
    )
    args = parser.parse_args()
    if args.interval_seconds <= 0:
        parser.error("--interval-seconds must be positive")
    login = os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev")
    engine = create_db_engine(database_url())
    try:
        tables = Tables(engine)
        requested_month = month_start(args.month) if args.month else None
        with httpx.Client(
            timeout=20,
            headers={"Accept": "application/json", "User-Agent": "FIFO-Inventory/1.0"},
        ) as client:
            while True:
                result = sync_month_rates(
                    engine, tables, client, login, requested_month=requested_month
                )
                print(json.dumps(asdict(result)), flush=True)
                if args.once:
                    return int(bool(result.unavailable))
                sleep(args.interval_seconds)
    except BusinessError as error:
        print(json.dumps({"code": error.code}), flush=True)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
