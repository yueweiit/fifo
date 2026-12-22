from datetime import UTC, date

from sqlalchemy import case, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.engine import Connection

from fifo_app.database import Tables

REPORT_PERIODS_TO_PUBLISH = "fifo.report_periods_to_publish"


def lock_report_month(
    connection: Connection, tables: Tables, entity: int, month: date
) -> int:
    period = tables["report_period"]
    connection.execute(
        insert(period)
        .values(entity_id=entity, report_month=month)
        .on_duplicate_key_update(id=period.c.id)
    )
    return connection.scalar(
        select(period.c.id)
        .where(period.c.entity_id == entity, period.c.report_month == month)
        .with_for_update()
    )


def queue_report_refresh(
    connection: Connection,
    tables: Tables,
    period_id: int,
    source: str,
    source_id: int | str,
    revision: int,
    scope_key: str,
) -> None:
    period, job = tables["report_period"], tables["report_refresh"]
    connection.execute(
        period.update()
        .where(period.c.id == period_id)
        .values(data_revision=period.c.data_revision + 1)
    )
    connection.execute(
        job.insert().values(
            period_id=period_id,
            source_type=source,
            source_id=str(source_id),
            scope_key=scope_key,
            source_version=str(revision),
            job_key=f"{source}:{source_id}",
            state="pending",
        )
    )
    periods = connection.info.get(REPORT_PERIODS_TO_PUBLISH)
    if periods is not None:
        periods[period_id] = tables


def sales_cost_months(connection, tables, component_ids, timezone):
    if not component_ids:
        return set()
    component, revision, order = (
        tables[name]
        for name in ("sales_component", "sales_order_revision", "sales_order")
    )
    paid_at = case(
        (order.c.stock_revision_no == component.c.revision_no, order.c.paid_at),
        else_=revision.c.paid_at,
    ).label("paid_at")
    return {
        (
            row.paid_at.replace(tzinfo=UTC).astimezone(timezone).date().replace(day=1),
            row.store_id,
        )
        for row in connection.execute(
            select(revision.c.store_id, paid_at)
            .join(
                component,
                (component.c.order_id == revision.c.order_id)
                & (component.c.revision_no == revision.c.revision_no),
            )
            .join(order, order.c.id == component.c.order_id)
            .where(component.c.id.in_(component_ids))
        )
    }


def queue_store_months(connection, tables, entity, source, reference, revision, months):
    for month, store_id in sorted(months, key=lambda entry: (entry[0], entry[1] or 0)):
        period_id = lock_report_month(connection, tables, entity, month)
        queue_report_refresh(
            connection,
            tables,
            period_id,
            source,
            f"{reference}:{store_id}:{month.isoformat()}",
            revision,
            f"store:{store_id}" if store_id is not None else "company",
        )
