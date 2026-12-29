"""Publish an amount-only sale revision using the frozen order components."""

from datetime import UTC
from decimal import Decimal

from sqlalchemy import func, literal, select

from fifo_app.allocations import apportion_order_components
from fifo_app.cost_replay import report_month
from fifo_app.operations import audit, utc_now
from fifo_app.report_periods import queue_store_months
from fifo_app.store_currency import currency_on_query


def change_sale_amount(
    connection,
    tables,
    order,
    previous,
    amount,
    version,
    source_version,
    digest,
    fulfillment,
    evidence_ref,
    calendar,
    actor,
    request_id,
    now,
    *,
    from_sync,
    advance_source=True,
    currency_basis=None,
):
    header, revision, line, part = (
        tables[key]
        for key in (
            "sales_order",
            "sales_order_revision",
            "sales_order_line",
            "sales_component",
        )
    )
    order_id = order["id"]
    # Copy the basis into this financial revision so a later refund can reference
    # both the corrected amount and its matching components via the existing FK.
    basis_no = order["stock_revision_no"]
    basis = connection.execute(
        select(part, line.c.source_line_key)
        .join(line, line.c.id == part.c.line_id)
        .where(part.c.order_id == order_id, part.c.revision_no == basis_no)
        .order_by(line.c.source_line_key, part.c.product_id, part.c.component_role)
    ).all()
    paid = [row for row in basis if row.component_role == "sale"]
    shares = apportion_order_components(amount, paid)
    currency_id, currency = currency_basis or (
        previous["currency_revision_id"], previous["currency"]
    )
    connection.execute(
        revision.insert().values(
            order_id=order_id,
            revision_no=version,
            base_revision_no=order["applied_revision_no"],
            source_version=source_version,
            content_hash=digest,
            store_id=order["store_id"],
            paid_at=order["paid_at"],
            refund_state=order["refund_state"],
            fee_state=previous["fee_state"],
            fulfillment_state=fulfillment,
            evidence_ref=evidence_ref,
            observed_at=now,
            state="amount_amended",
            source_order_amount=amount,
            goods_amount=amount,
            currency_revision_id=currency_id,
            currency=currency,
            unallocated_revenue=Decimal(0) if shares else amount,
            revenue_state="allocated" if shares else "unallocated",
        )
    )
    fields = [
        "order_id",
        "source_line_key",
        "sales_sku",
        "packs",
        "sku_rule_id",
        "catalog_link_id",
        "line_type",
        "source_line_amount",
        "amount_state",
    ]
    connection.execute(
        line.insert().from_select(
            [*fields, "revision_no"],
            select(*(line.c[key] for key in fields), literal(version)).where(
                line.c.order_id == order_id, line.c.revision_no == basis_no
            ),
        )
    )
    if basis:
        line_ids = dict(
            connection.execute(
                select(line.c.source_line_key, line.c.id).where(
                    line.c.order_id == order_id,
                    line.c.revision_no == version,
                )
            )
            .tuples()
            .all()
        )
        connection.execute(
            part.insert(),
            [
                {
                    "order_id": order_id,
                    "revision_no": version,
                    "line_id": line_ids[row.source_line_key],
                    "product_id": row.product_id,
                    "component_role": row.component_role,
                    "role_source": row.role_source,
                    "role_evidence_ref": row.role_evidence_ref,
                    "units_per_pack": row.units_per_pack,
                    "units": row.units,
                    "revenue_basis_units": row.units if row.id in shares else 0,
                    "amount_source": "order_units"
                    if row.id in shares
                    else "gift_excluded",
                    "allocated_revenue": shares.get(row.id, Decimal(0)),
                }
                for row in basis
            ],
        )
    changes = {"applied_revision_no": version}
    if advance_source:
        changes["source_version"] = source_version
    connection.execute(header.update().where(header.c.id == order_id).values(**changes))
    entity, _, timezone = calendar
    queue_store_months(
        connection,
        tables,
        entity,
        "sales_amount_change",
        f"{order_id}:{version}",
        version,
        {(report_month(order["paid_at"], timezone), order["store_id"])},
    )
    old_amount = previous["source_order_amount"]
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="sales.order.amount",
        entity_type="sales_order",
        entity_id=order_id,
        actor_type="task" if from_sync else "user",
        recorded_at=now,
        before_values={
            "revision": previous["revision_no"],
            "order_amount": str(old_amount) if old_amount is not None else None,
            "order_currency": previous["currency"],
        },
        values={
            "revision": version,
            "stock_revision": basis_no,
            "order_amount": str(amount),
            "order_currency": currency,
            "basis_units": sum(row.units for row in paid),
            "source_version": source_version,
        },
    )


def apply_pending_currency(connection, tables, order, amount, calendar, actor, request_id):
    """Publish the preserved source amount once the shop currency is known."""
    revision = tables["sales_order_revision"]
    key = revision.c.order_id == order["id"]
    previous = connection.execute(
        select(revision).where(key, revision.c.revision_no == order["applied_revision_no"])
    ).mappings().one()
    if previous["revenue_state"] not in ("pending_currency", "pending_amount"):
        return
    basis = (previous["currency_revision_id"], previous["currency"])
    if basis[0] is None:
        paid_on = order["paid_at"].replace(tzinfo=UTC).astimezone(calendar[2]).date()
        currency = connection.execute(
            currency_on_query(tables, order["store_id"], paid_on)
        ).one_or_none()
        if currency is None:
            return
        basis = (currency.id, currency.currency)
    number = connection.scalar(select(func.max(revision.c.revision_no)).where(key)) + 1
    change_sale_amount(
        connection, tables, order, previous, amount, number,
        previous["source_version"], previous["content_hash"],
        previous["fulfillment_state"], previous["evidence_ref"],
        calendar, actor, request_id, utc_now(),
        from_sync=True, advance_source=False, currency_basis=basis,
    )
