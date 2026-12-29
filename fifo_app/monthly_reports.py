"""Publish and confirm immutable snapshots of each store's monthly profit and loss."""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from fifo_app.costs import confirmed_adjustment
from fifo_app.fx_rates import FX_REFRESH_SOURCE
from fifo_app.oa_client import month_start
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import BusinessError, audit, business_calendar, utc_now
from fifo_app.profit_loss import (
    StoreProfitLoss,
    calculate_profit_loss,
    month_bounds,
    profit_loss_scope,
)
from fifo_app.report_periods import lock_report_month

REPORT_TYPE = "store_profit_loss"
POLICY_VERSION = "store_profit_loss_v1"
VERSION_AMOUNT_FIELDS = (
    "revenue_cny",
    "refunds_cny",
    "net_revenue_cny",
    "actual_fifo_cost_cny",
    "estimated_fifo_cost_cny",
    "fifo_sales_cost_cny",
    "return_cost_reversal_cny",
    "cancel_actual_cost_reversal_cny",
    "cancel_estimated_cost_reversal_cny",
    "net_sales_cost_cny",
    "gross_profit_cny",
    "regular_impairment_cny",
    "cancel_impairment_catchup_cny",
    "inventory_impairment_cny",
    "operating_expenses_cny",
    "operating_profit_cny",
)


class ReportConfirmationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
    ]
    preview_version: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class VersionItem(BaseModel):
    revision_id: str
    version_no: int
    reason_code: str
    created_at: datetime
    confirmed_at: datetime | None
    confirmed_by: str | None
    status: str
    net_sales_cost_cny: Decimal | None
    inventory_impairment_cny: Decimal
    operating_profit_cny: Decimal | None


class VersionPage(BaseModel):
    items: list[VersionItem]
    next_before_id: str | None


class VersionDetail(BaseModel):
    version: VersionItem
    report: StoreProfitLoss


class VersionAmountDifference(BaseModel):
    field: str
    base_amount: Decimal | None
    comparison_amount: Decimal | None
    difference: Decimal | None


class VersionComparison(BaseModel):
    store_name: str
    month: str
    currency: str
    base: VersionItem
    comparison: VersionItem
    items: list[VersionAmountDifference]


class ConfirmationPreview(BaseModel):
    report: StoreProfitLoss
    version: VersionItem | None
    preview_version: str


class ConfirmationResult(VersionDetail):
    duplicate: bool


@dataclass(frozen=True)
class Publication:
    report: StoreProfitLoss
    comparison_hash: str
    version_no: int


def decimal_string(value):
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, Decimal):
        raise TypeError(f"Unsupported report value: {type(value).__name__}")
    if not value:
        return "0"
    amount = format(value, "f")
    return amount.rstrip("0").rstrip(".") if "." in amount else amount


def digest(value) -> str:
    payload = json.dumps(
        value, default=decimal_string, sort_keys=True, ensure_ascii=False
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def comparison_hash(report: StoreProfitLoss) -> str:
    rate_reference = {"__all__": {"rate_revision"}}
    values = report.model_dump(
        exclude={
            "store_name": True,
            "expense_items": True,
            "revenue_by_currency": rate_reference,
            "refunds_by_currency": rate_reference,
        }
    )
    # An OA pull observed under an override is reference data. Keep it in the
    # snapshot without treating a change to it as a new accounting result.
    values["expense_items"] = [
        (
            item.category,
            item.effective_amount,
            item.effective_source,
            item.sync_state if item.effective_source != "override" else None,
        )
        for item in report.expense_items
    ]
    return digest(values)


def store_scope(store_id):
    return f"store/{store_id}"


def snapshot_query(tables, period_id):
    revision, snapshot, confirmation = (
        tables[name]
        for name in ("report_revision", "report_snapshot", "report_confirmation")
    )
    return (
        select(
            revision.c.id.label("revision_id"),
            revision.c.created_at,
            revision.c.reason_code,
            snapshot.c.store_id,
            snapshot.c.payload,
            confirmation.c.confirmed_at,
            confirmation.c.operator_id,
            confirmation.c.request_key,
            confirmation.c.preview_version,
        )
        .select_from(
            revision.join(snapshot, snapshot.c.revision_id == revision.c.id).outerjoin(
                confirmation,
                and_(
                    confirmation.c.revision_id == revision.c.id,
                    confirmation.c.scope_key == snapshot.c.scope_key,
                ),
            )
        )
        .where(
            revision.c.period_id == period_id,
            snapshot.c.report_type == REPORT_TYPE,
            snapshot.c.part_no == 1,
        )
    )


def store_snapshot_query(tables, period_id, store_id):
    return snapshot_query(tables, period_id).where(
        tables["report_snapshot"].c.scope_key == store_scope(store_id)
    )


def latest_snapshot(connection, tables, period_id, store_id):
    revision = tables["report_revision"]
    return connection.execute(
        store_snapshot_query(tables, period_id, store_id)
        .order_by(revision.c.id.desc())
        .limit(1)
    ).one_or_none()


def get_period(connection, tables, entity, month):
    period = tables["report_period"]
    return connection.execute(
        select(period).where(
            period.c.entity_id == entity, period.c.report_month == month
        )
    ).one_or_none()


def saved_report(row) -> StoreProfitLoss:
    return StoreProfitLoss.model_validate(row.payload["report"])


def saved_comparison_hash(row):
    if row.payload.get("schema_version") == 2:
        return row.payload["comparison_hash"]
    return comparison_hash(saved_report(row))


def version_item(row, report) -> VersionItem:
    return VersionItem(
        revision_id=str(row.revision_id),
        version_no=row.payload["version_no"],
        reason_code=row.reason_code,
        created_at=row.created_at.replace(tzinfo=UTC),
        confirmed_at=row.confirmed_at.replace(tzinfo=UTC) if row.confirmed_at else None,
        confirmed_by=str(row.operator_id) if row.operator_id is not None else None,
        status=report.status,
        net_sales_cost_cny=report.net_sales_cost_cny,
        inventory_impairment_cny=report.inventory_impairment_cny,
        operating_profit_cny=report.operating_profit_cny,
    )


def list_versions(connection, tables, actor, store_id, month_value, before_id, limit):
    entity, _, _ = profit_loss_scope(connection, tables, actor, store_id)
    period = get_period(connection, tables, entity, month_start(month_value))
    if period is None:
        return VersionPage(items=[], next_before_id=None)
    key = tables["report_revision"].c.id
    query = store_snapshot_query(tables, period.id, store_id)
    if before_id:
        query = query.where(key < before_id)
    rows = connection.execute(query.order_by(key.desc()).limit(limit + 1)).all()
    return VersionPage(
        items=[version_item(row, saved_report(row)) for row in rows[:limit]],
        next_before_id=str(rows[limit - 1].revision_id) if len(rows) > limit else None,
    )


def read_version(connection, tables, actor, store_id, month_value, revision_id):
    entity, _, _ = profit_loss_scope(connection, tables, actor, store_id)
    period = get_period(connection, tables, entity, month_start(month_value))
    row = (
        None
        if period is None
        else connection.execute(
            store_snapshot_query(tables, period.id, store_id).where(
                tables["report_revision"].c.id == revision_id
            )
        ).one_or_none()
    )
    if row is None:
        raise BusinessError("report_version_not_found", 404)
    report = saved_report(row)
    return VersionDetail(version=version_item(row, report), report=report)


def compare_amounts(base: StoreProfitLoss, comparison: StoreProfitLoss):
    items = []
    with localcontext(prec=64):
        for field in VERSION_AMOUNT_FIELDS:
            left = getattr(base, field)
            right = getattr(comparison, field)
            items.append(
                VersionAmountDifference(
                    field=field,
                    base_amount=left,
                    comparison_amount=right,
                    difference=right - left
                    if left is not None and right is not None
                    else None,
                )
            )
    return items


def compare_versions(
    connection, tables, actor, store_id, month_value, base_id, comparison_id
):
    entity, _, _ = profit_loss_scope(connection, tables, actor, store_id)
    if base_id == comparison_id:
        raise BusinessError("report_comparison_same_version", 422)
    period = get_period(connection, tables, entity, month_start(month_value))
    if period is None:
        raise BusinessError("report_version_not_found", 404)
    rows = {
        row.revision_id: row
        for row in connection.execute(
            store_snapshot_query(tables, period.id, store_id).where(
                tables["report_revision"].c.id.in_((base_id, comparison_id))
            )
        )
    }
    if len(rows) != 2:
        raise BusinessError("report_version_not_found", 404)
    base = saved_report(rows[base_id])
    comparison = saved_report(rows[comparison_id])
    return VersionComparison(
        store_name=comparison.store_name,
        month=comparison.month,
        currency=comparison.currency,
        base=version_item(rows[base_id], base),
        comparison=version_item(rows[comparison_id], comparison),
        items=compare_amounts(base, comparison),
    )


def append_revision(connection, tables, period, publications, reason, source_ref, now):
    period_table = tables["report_period"]
    sequence = (period.current_version_no or 0) + 1
    revision_id = connection.execute(
        tables["report_revision"]
        .insert()
        .values(
            period_id=period.id,
            version_no=sequence,
            data_revision=period.data_revision,
            job_key=f"profit-loss:{period.data_revision}:{sequence}",
            reason_code=reason,
            source_ref=source_ref,
            policy_version=POLICY_VERSION,
            result_hash=digest(
                [(item.report.store_id, item.comparison_hash) for item in publications]
            ),
            quality_state=max(
                (item.report.status for item in publications),
                key=("calculated", "provisional", "pending").index,
            ),
            created_at=now,
        )
    ).inserted_primary_key[0]
    connection.execute(
        tables["report_snapshot"].insert(),
        [
            {
                "revision_id": revision_id,
                "scope_key": store_scope(item.report.store_id),
                "store_id": int(item.report.store_id),
                "report_type": REPORT_TYPE,
                "part_no": 1,
                "payload": {
                    "schema_version": 2,
                    "version_no": item.version_no,
                    "comparison_hash": item.comparison_hash,
                    "report": item.report.model_dump(mode="json"),
                },
            }
            for item in publications
        ],
    )
    connection.execute(
        period_table.update()
        .where(period_table.c.id == period.id)
        .values(current_version_no=sequence)
    )
    return revision_id


def confirmation_data(connection, tables, scope, store_id, month, period):
    entity, name, timezone = scope
    head = latest_snapshot(connection, tables, period.id, store_id) if period else None
    live = calculate_profit_loss(
        connection, tables, entity, store_id, name, month, timezone
    )
    same = head is not None and saved_comparison_hash(head) == comparison_hash(live)
    report = saved_report(head) if same else live
    # Including the last version prevents a stale preview from confirming a
    # later version that happens to have returned to the same amounts.
    token = digest(
        [str(head.revision_id) if head else None, report.model_dump(mode="json")]
    )
    return head, ConfirmationPreview(
        report=report,
        version=version_item(head, report) if same else None,
        preview_version=token,
    )


def preview_confirmation(connection, tables, actor, store_id, month_value):
    scope = profit_loss_scope(connection, tables, actor, store_id, confirm=True)
    month = month_start(month_value)
    period = get_period(connection, tables, scope[0], month)
    return confirmation_data(connection, tables, scope, store_id, month, period)[1]


def complete_refreshes(connection, tables, period_id):
    jobs = tables["report_refresh"]
    connection.execute(
        jobs.update()
        .where(jobs.c.period_id == period_id, jobs.c.state == "pending")
        .values(state="done")
    )


def opening_costs_pending(connection, tables, store_id, start, end):
    unpriced = pending_batches(connection, tables)
    if not unpriced:
        return False
    sale, part, costs, gap, shortage = (
        tables[name] for name in (
            "sales_order", "sales_component", "sale_cost_detail",
            "open_shortage", "stock_shortage",
        )
    )
    waiting_allocation = select(costs.c.id).where(
        costs.c.component_id == part.c.id,
        costs.c.valid_to_rev.is_(None),
        costs.c.batch_id.in_(unpriced),
    ).exists()
    waiting_estimate = (
        select(gap.c.component_id)
        .join(shortage, shortage.c.id == gap.c.shortage_id)
        .where(
            gap.c.component_id == part.c.id,
            gap.c.unmatched_qty + gap.c.cancelled_qty > 0,
            shortage.c.estimate_batch_id.in_(unpriced),
        ).exists()
    )
    if connection.scalar(
        select(part.c.id)
        .join(sale, sale.c.id == part.c.order_id)
        .where(
            sale.c.store_id == store_id,
            sale.c.paid_at >= start,
            sale.c.paid_at < end,
            sale.c.stock_revision_no == part.c.revision_no,
            or_(waiting_allocation, waiting_estimate),
        ).limit(1)
    ):
        return True
    source, line, adjustment, revision = (
        tables[name] for name in (
            "return_source", "inventory_adjustment_line", "inventory_adjustment",
            "sales_order_revision",
        )
    )
    return bool(
        connection.scalar(
            select(source.c.id)
            .select_from(
                source.join(line, line.c.id == source.c.adjustment_line_id)
                .join(adjustment, adjustment.c.id == line.c.adjustment_id)
                .join(part, part.c.id == source.c.component_id)
                .join(revision, and_(
                    revision.c.order_id == part.c.order_id,
                    revision.c.revision_no == part.c.revision_no,
                ))
            )
            .where(
                revision.c.store_id == store_id,
                adjustment.c.kind == "return",
                adjustment.c.effective_at >= start,
                adjustment.c.effective_at < end,
                confirmed_adjustment(adjustment),
                source.c.origin_batch_id.in_(unpriced),
            ).limit(1)
        )
    )


def confirm_report(connection, tables, actor, request_id, store_id, month_value, body):
    scope = profit_loss_scope(connection, tables, actor, store_id, confirm=True)
    month = month_start(month_value)
    period_id = lock_report_month(connection, tables, scope[0], month)
    period = get_period(connection, tables, scope[0], month)
    confirmation = tables["report_confirmation"]
    receipt_key = f"pl:{store_id}:{body.request_key}"
    query = store_snapshot_query(tables, period_id, store_id)
    existing = connection.execute(
        query.where(confirmation.c.request_key == receipt_key)
    ).one_or_none()
    if existing is not None:
        if (
            existing.preview_version != body.preview_version
            or existing.operator_id != actor
        ):
            raise BusinessError("report_confirmation_request_conflict")
        report = saved_report(existing)
        return ConfirmationResult(
            version=version_item(existing, report), report=report, duplicate=True
        )

    start, end, _ = month_bounds(month, scope[2])
    if opening_costs_pending(connection, tables, store_id, start, end):
        raise BusinessError("opening_price_required")
    head, preview = confirmation_data(
        connection, tables, scope, store_id, month, period
    )
    if preview.preview_version != body.preview_version:
        raise BusinessError("report_confirmation_stale")
    if preview.version and preview.version.confirmed_at:
        return ConfirmationResult(
            version=preview.version, report=preview.report, duplicate=True
        )

    now = utc_now()
    if preview.version:
        revision_id = head.revision_id
    else:
        publication = Publication(
            preview.report,
            comparison_hash(preview.report),
            head.payload["version_no"] + 1 if head else 1,
        )
        revision_id = append_revision(
            connection, tables, period, [publication], "confirmation", receipt_key, now
        )
        complete_refreshes(connection, tables, period_id)
    try:
        connection.execute(
            confirmation.insert().values(
                revision_id=revision_id,
                scope_key=store_scope(store_id),
                operator_id=actor,
                confirmed_at=now,
                request_key=receipt_key,
                preview_version=body.preview_version,
            )
        )
    except IntegrityError as error:
        if error.orig.args and error.orig.args[0] == 1062:
            raise BusinessError("report_confirmation_request_conflict") from error
        raise
    row = connection.execute(
        query.where(tables["report_revision"].c.id == revision_id)
    ).one()
    item = version_item(row, preview.report)
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="reports.profit_loss.confirm",
        entity_type="report_revision",
        entity_id=revision_id,
        values={
            "store_id": str(store_id),
            "month": month_value,
            "version_no": item.version_no,
        },
        recorded_at=now,
    )
    return ConfirmationResult(version=item, report=preview.report, duplicate=False)


def latest_store_snapshots(connection, tables, period_id):
    snapshot, revision, store = (
        tables[name] for name in ("report_snapshot", "report_revision", "store")
    )
    latest = (
        select(func.max(snapshot.c.id))
        .select_from(revision.join(snapshot, snapshot.c.revision_id == revision.c.id))
        .where(revision.c.period_id == period_id, snapshot.c.report_type == REPORT_TYPE)
        .group_by(snapshot.c.store_id)
    )
    return connection.execute(
        select(snapshot.c.store_id, snapshot.c.payload, store.c.name)
        .select_from(snapshot.join(store, store.c.id == snapshot.c.store_id))
        .where(snapshot.c.id.in_(latest))
        .order_by(snapshot.c.store_id)
    ).all()


def refresh_reason(connection, tables, period_id):
    jobs = tables["report_refresh"]
    trigger = connection.execute(
        select(jobs.c.source_type, jobs.c.source_id, jobs.c.source_version)
        .where(jobs.c.period_id == period_id, jobs.c.state == "pending")
        .order_by(jobs.c.id.desc())
        .limit(1)
    ).one()
    reason = trigger.source_type
    if reason == "purchase_cost":
        cost = tables["cost_revision"]
        reason = (
            connection.scalar(
                select(cost.c.category).where(cost.c.id == int(trigger.source_version))
            )
            or reason
        )
    return reason, trigger.source_id


def publish_affected_reports(connection, periods):
    for period_id, tables in sorted(periods.items()):
        period_table = tables["report_period"]
        period = connection.execute(
            select(period_table).where(period_table.c.id == period_id)
        ).one()
        if period.current_version_no is None:
            continue
        _, _, timezone = business_calendar(connection, tables)
        jobs = tables["report_refresh"]
        scopes = connection.execute(
            select(jobs.c.source_type, jobs.c.scope_key)
            .distinct()
            .where(jobs.c.period_id == period.id, jobs.c.state == "pending")
        ).all()
        rate_scopes = (
            {row.scope_key for row in scopes}
            if scopes and all(row.source_type == FX_REFRESH_SOURCE for row in scopes)
            else None
        )
        publications = []
        for head in latest_store_snapshots(connection, tables, period.id):
            if rate_scopes is not None and f"store:{head.store_id}" not in rate_scopes:
                continue
            report = calculate_profit_loss(
                connection,
                tables,
                period.entity_id,
                head.store_id,
                head.name,
                period.report_month,
                timezone,
            )
            signature = comparison_hash(report)
            if signature != saved_comparison_hash(head):
                publications.append(
                    Publication(report, signature, head.payload["version_no"] + 1)
                )
        if publications:
            reason, source_ref = refresh_reason(connection, tables, period.id)
            append_revision(
                connection, tables, period, publications, reason, source_ref, utc_now()
            )
        complete_refreshes(connection, tables, period.id)
