"""Scoped read models for the browser workspace."""

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import Integer, String, and_, case, cast, func, literal, or_, select

from fifo_app import merchant_accounts, merchant_reviews, opening
from fifo_app.access import (
    ACCESS_MANAGE,
    AUDIT_READ,
    BATCH_ALLOCATION_MANAGE,
    CATALOG_READ,
    IMPAIRMENT_COMPANY_READ,
    SETTINGS_READ,
    delegation_scope,
    read_role,
    read_user,
    require_access,
    role_profiles,
    role_query,
    user_profiles,
    user_query,
)
from fifo_app.auth import request_actor
from fifo_app.batch_provision_allocation import allocation_on, allocation_versions
from fifo_app.catalog_auto_link import read_auto_links
from fifo_app.catalog_management import latest_catalog_link_id, read_sales_sku
from fifo_app.catalog_usage import enabled_merchant_catalog
from fifo_app.contracts import MAX_ID, MAX_QUANTITY, BatchNumber, DbId, Sku
from fifo_app.count_reconciliation import evidence_options, read_review, reviews_list
from fifo_app.financial_attachments import financial_attachment
from fifo_app.fx_rates import Currency, FxView, read_rate
from fifo_app.fx_sync import list_rates
from fifo_app.inbound_charge_changes import ChargeChangeInput, preview_charge_change
from fifo_app.inbound_charge_queries import charge_list_query
from fifo_app.inbound_charges import (
    InboundChargeInput,
    preview_inbound_charge,
    read_inbound_charge,
)
from fifo_app.jingzhi_retry import MAPPING_ISSUES, ORDER_STREAMS
from fifo_app.monthly_report_excel import (
    EXCEL_MEDIA_TYPE,
    REPORT_EXPORT,
    workbook_bytes,
)
from fifo_app.monthly_reports import (
    ConfirmationPreview,
    VersionComparison,
    VersionDetail,
    VersionPage,
    compare_versions,
    list_versions,
    preview_confirmation,
    read_version,
)
from fifo_app.oa_client import Month, month_start
from fifo_app.opening_costs import pending_batches
from fifo_app.operations import (
    BusinessError,
    as_database_time,
    business_calendar,
    has_permission,
    is_super_admin,
    permission_scopes,
    stores_with_permissions,
    utc_now,
)
from fifo_app.payment_time import PaymentHistory, open_payment_changes, payment_history
from fifo_app.provision_rules import read_rule_schedule
from fifo_app.purchase_costs import read_purchase_cost, require_cost_manager
from fifo_app.refund_withdrawals import RefundWithdrawalHistory, read_withdrawal_reviews
from fifo_app.refunds import REFUND_CONFIRM, pending_withdrawal, refund_heads
from fifo_app.report_statements import (
    MarginPeriodReport,
    ProfitLossStatement,
    read_margin_statement,
    read_profit_statement,
)
from fifo_app.report_summaries import (
    ProductMarginSummary,
    ProfitLossSummary,
    read_product_margin_summary,
    read_profit_loss_summary,
)
from fifo_app.sale_amount_review import (
    AmountReviewHistory,
    pending_amount_review,
    read_amount_reviews,
)
from fifo_app.sale_details import PENDING as DETAIL_PENDING
from fifo_app.sale_details import DetailHistory, detail_history
from fifo_app.stock_changes import (
    adjustments_list,
    counts_list,
    read_adjustment,
    read_count,
    stock_basis,
)
from fifo_app.store_currency import (
    MAX_REVISION,
    CurrencySettings,
    currency_on_query,
    read_currency_settings,
)
from fifo_app.warehouse_policy import warehouse_policies

INVENTORY_READ = "inventory.read"
COST_READ = "inventory.cost.read"
ORDERS_READ = "sales.orders.read"
ORDER_PICKER_PERMISSIONS = {
    "return": "inventory.return.confirm",
    "cancel": "inventory.cancel.confirm",
}

router = APIRouter(prefix="/api/v1", tags=["Workspace"])
BeforeId = Annotated[int, Query(ge=0, le=MAX_ID)]
Limit = Annotated[int, Query(ge=1, le=100)]
Search = Annotated[str, Query(max_length=128)]


class OrderFilters(BaseModel):
    before_id: int = Field(0, ge=0, le=MAX_ID)
    limit: int = Field(25, ge=1, le=100)
    search: str = Field("", max_length=128)
    refund_review_state: Literal["all", "none", "pending", "confirmed", "history"] = (
        "all"
    )
    merchant_refunds: bool = False
    payment_time_pending: bool = False
    detail_change_pending: bool = False
    refund_withdrawal_pending: bool = False
    amount_refund_review_pending: bool = False
    stock_action: Literal["return", "cancel"] | None = None
    date_from: date | None = None
    date_to: date | None = None
    date_basis: Literal["payment", "refund"] = "payment"


DEFAULT_ORDER_FILTERS = OrderFilters()


def browser_reader(request: Request):
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        yield (
            connection,
            state.tables,
            request_actor(connection, request),
        )


Reader = Annotated[tuple, Depends(browser_reader)]


def value_for_browser(key, value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC)
    if isinstance(value, Decimal):
        return str(value)
    if value is not None and (key == "id" or key.endswith("_id")):
        return str(value)
    return value


def record(row):
    return {key: value_for_browser(key, value) for key, value in row._mapping.items()}


def page(connection, query, key, before_id, limit):
    if before_id:
        query = query.where(key < before_id)
    rows = connection.execute(query.order_by(key.desc()).limit(limit + 1)).all()
    return {
        "items": [record(row) for row in rows[:limit]],
        "next_before_id": str(rows[limit - 1].id) if len(rows) > limit else None,
    }


def require(reader, permission, store_id=None):
    connection, tables, actor = reader
    if not has_permission(connection, tables, actor, permission, store_id):
        raise BusinessError("workspace_permission_denied", 403)


@router.get("/stores/{store_id}/currency")
def store_currency(
    reader: Reader,
    store_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_REVISION)] = 0,
    limit: Limit = 25,
) -> CurrencySettings:
    return read_currency_settings(*reader, store_id, before_revision, limit)


@router.get("/stores/{store_id}/report-rates/{month}")
def report_rate_list(reader: Reader, store_id: DbId, month: Month) -> list[FxView]:
    return list_rates(*reader, store_id, month_start(month))


@router.get("/stores/{store_id}/report-rates/{month}/{currency}")
def report_rate(
    reader: Reader, store_id: DbId, month: Month, currency: Currency
) -> FxView:
    return read_rate(*reader, store_id, month_start(month), currency)


@router.get("/reports/store-profit-loss/summary")
def profit_loss_summary(reader: Reader, month: Month) -> ProfitLossSummary:
    return read_profit_loss_summary(*reader, month)


@router.get("/reports/store-profit-loss/statement")
def profit_loss_statement(reader: Reader, store_id: DbId, month: Month) -> ProfitLossStatement:
    return read_profit_statement(*reader, store_id, month)


@router.get("/reports/product-margin/statement")
def product_margin_statement(
    reader: Reader,
    month: Month,
    store_id: DbId | None = None,
    after_product_id: BeforeId = 0,
    limit: Limit = 25,
) -> MarginPeriodReport:
    return read_margin_statement(*reader, store_id, month, after_product_id, limit)


@router.get("/reports/financial-attachments/export")
def export_financial_attachment(
    reader: Reader, store_id: DbId, month: Month, report_date: date | None = None
) -> Response:
    through, output = financial_attachment(*reader, store_id, month, report_date)
    filename = f"financial_attachments_{through:%Y%m%d}.xlsx"
    return Response(
        output, media_type=EXCEL_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/reports/product-margin/summary")
def product_margin_summary(
    reader: Reader,
    month: Month,
    after_product_id: BeforeId = 0,
    limit: Limit = 50,
) -> ProductMarginSummary:
    return read_product_margin_summary(*reader, month, after_product_id, limit)


@router.get("/reports/store-profit-loss/versions")
def profit_loss_versions(
    reader: Reader,
    store_id: DbId,
    month: Month,
    before_id: BeforeId = 0,
    limit: Limit = 25,
) -> VersionPage:
    return list_versions(*reader, store_id, month, before_id, limit)


@router.get("/reports/store-profit-loss/versions/{revision_id}")
def profit_loss_version(
    reader: Reader, store_id: DbId, month: Month, revision_id: DbId
) -> VersionDetail:
    return read_version(*reader, store_id, month, revision_id)


@router.get("/reports/store-profit-loss/comparison")
def profit_loss_comparison(
    reader: Reader, store_id: DbId, month: Month, base_id: DbId, comparison_id: DbId
) -> VersionComparison:
    return compare_versions(*reader, store_id, month, base_id, comparison_id)


@router.get("/reports/store-profit-loss/versions/{revision_id}/export")
def export_profit_loss_version(
    reader: Reader,
    store_id: DbId,
    month: Month,
    revision_id: DbId,
    locale: Literal["zh-CN"] = "zh-CN",
) -> Response:
    require(reader, REPORT_EXPORT, store_id)
    detail = read_version(*reader, store_id, month, revision_id)
    _, _, timezone = business_calendar(reader[0], reader[1])
    filename = f"store-{store_id}-profit-loss-{month}-v{detail.version.version_no}.xlsx"
    return Response(
        workbook_bytes(detail, timezone, locale),
        media_type=EXCEL_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/reports/store-profit-loss/confirmation")
def profit_loss_confirmation(
    reader: Reader, store_id: DbId, month: Month
) -> ConfirmationPreview:
    return preview_confirmation(*reader, store_id, month)


@router.get("/workspace")
def workspace(reader: Reader, request: Request = None) -> dict:
    connection, tables, actor = reader
    entity, start, timezone = business_calendar(connection, tables)
    now = utc_now().replace(tzinfo=UTC).astimezone(timezone)
    user, store, currency = (
        tables["app_user"],
        tables["store"],
        tables["store_currency_revision"],
    )
    scopes = permission_scopes(connection, tables, actor)
    merchant_manage = merchant_accounts.can_manage(connection, tables, actor)
    applicable = currency_on_query(tables, store.c.id, now.date())
    current_currency_id = applicable.with_only_columns(
        applicable.selected_columns.id
    ).scalar_subquery()
    shops = (
        select(
            store.c.id,
            store.c.name,
            store.c.display_alias,
            store.c.platform,
            store.c.active,
            currency.c.currency,
            currency.c.effective_from.label("currency_effective_from"),
        )
        .select_from(store.outerjoin(currency, currency.c.id == current_currency_id))
        .where(store.c.entity_id == entity)
        .order_by(store.c.active.desc(), store.c.id)
    )
    if (
        not scopes.all_stores
        and not {
            SETTINGS_READ,
            ACCESS_MANAGE,
            IMPAIRMENT_COMPANY_READ,
            BATCH_ALLOCATION_MANAGE,
        }
        & scopes.global_codes
    ):
        shops = shops.where(store.c.id.in_(scopes.selected.keys()))
    return {
        "actor": record(
            connection.execute(
                select(user.c.id, user.c.display_name, user.c.locale).where(
                    user.c.id == actor
                )
            ).one()
        ),
        "timezone": timezone.key,
        "business_started_at": start.replace(tzinfo=UTC),
        "opening_enabled": opening.enabled(connection, tables, entity),
        "current_month": now.strftime("%Y-%m"),
        "auth_kind": request.state.auth_kind if request else "service",
        "system_admin": is_super_admin(connection, tables, actor),
        "merchant_manage": merchant_manage,
        "merchant_staff": not merchant_manage,
        "permissions": sorted(scopes.global_codes),
        "stores": [
            {**record(row), "permissions": sorted(scopes.for_store(row.id))}
            for row in connection.execute(shops)
        ],
    }


@router.get("/inventory/opening/template")
def opening_template(reader: Reader):
    opening.require_writer(*reader)
    connection, tables, _ = reader
    entity, _, _ = business_calendar(connection, tables)
    if not opening.enabled(connection, tables, entity):
        raise BusinessError("opening_disabled")
    return Response(
        opening.template(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="opening.xlsx"'},
    )


@router.get("/products")
def products(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    status: Literal["all", "active", "inactive"] = "all",
    view: Literal["default", "catalog", "stock"] = "default",
) -> dict:
    require(reader, CATALOG_READ)
    if view == "stock":
        require(reader, INVENTORY_READ)
    connection, tables, actor = reader
    product, balance = tables["product"], tables["stock_balance"]
    source = product
    filters = []
    if search.strip():
        match = search.strip()
        filters.append(
            or_(
                product.c.name.contains(match, autoescape=True),
                product.c.local_sku.contains(match, autoescape=True),
            )
        )
    if status == "active":
        filters.append(product.c.status == "active")
    elif status == "inactive":
        filters.append(product.c.status != "active")
    columns = [product.c.id, product.c.name, product.c.local_sku, product.c.status]
    summary = None
    incomplete = False
    filtered_incomplete = False
    if view != "catalog" and has_permission(connection, tables, actor, INVENTORY_READ):
        source = product.outerjoin(balance, balance.c.product_id == product.c.id)
        if view == "stock":
            counts = tables["opening_stock"]
            source = source.outerjoin(counts, counts.c.product_id == product.c.id)
            columns += [
                counts.c.quantity.label("opening_qty"),
                (counts.c.batch_id.is_not(None) & counts.c.unit_cost.is_(None)).label(
                    "opening_pending"
                ),
            ]
        stock = [
            balance.c.book_qty,
            balance.c.batch_remaining_qty,
            balance.c.unmatched_qty,
        ]
        columns += stock
        shop_ids = [
            r.id
            for r in stores_with_permissions(connection, tables, actor, ORDERS_READ)
        ]
        enabled = tables["merchant_shop"]
        if shop_ids and connection.scalar(
            select(enabled.c.store_id).where(enabled.c.store_id.in_(shop_ids)).limit(1)
        ):
            entry, order = tables["merchant_refund_item"], tables["merchant_order"]
            refunds = (
                select(entry.c.product_id, func.sum(entry.c.quantity).label("qty"))
                .join(order, order.c.order_id == entry.c.order_id)
                .where(order.c.store_id.in_(shop_ids))
                .group_by(entry.c.product_id)
                .subquery()
            )
            source = source.outerjoin(refunds, refunds.c.product_id == product.c.id)
            refund_qty = cast(func.coalesce(refunds.c.qty, 0), Integer).label(
                "refund_qty"
            )
            columns.append(refund_qty)
            stock.append(refund_qty)
            pending = (order.c.store_id.in_(shop_ids), order.c.refund_incomplete.is_(True))
            incomplete = bool(
                connection.scalar(
                    select(order.c.store_id).where(*pending).limit(1)
                )
            )
            if incomplete and view == "stock":
                # Only a saved refund entry ties a pending review to a product.
                # The store-wide flag also covers refunds with unknown products.
                filtered_incomplete = bool(
                    connection.scalar(
                        select(entry.c.product_id)
                        .select_from(
                            entry.join(order, order.c.order_id == entry.c.order_id)
                            .join(product, product.c.id == entry.c.product_id)
                        )
                        .where(*pending, entry.c.quantity > 0, *filters)
                        .limit(1)
                    )
                )
        summary = record(
            connection.execute(
                select(
                    *(func.coalesce(func.sum(col), 0).label(col.name) for col in stock)
                )
                .select_from(source)
                .where(*filters)
            ).one()
        )
    result = page(
        connection,
        select(*columns).select_from(source).where(*filters),
        product.c.id,
        before_id,
        limit,
    )
    if view == "stock":
        summary.setdefault("refund_qty", 0)
        for item in result["items"]:
            item.setdefault("refund_qty", 0)
        result["filtered_refund_incomplete"] = filtered_incomplete
        result["can_price_opening"] = opening.can_price(*reader)
        result["opening_at"] = business_calendar(connection, tables)[1].replace(
            tzinfo=UTC
        )
    if view == "catalog":
        return result
    return {**result, "summary": summary, "refund_incomplete": incomplete}


@router.get("/products/{product_id}/impairment-rule")
def product_impairment_rule(reader: Reader, product_id: DbId) -> dict:
    return read_rule_schedule(*reader, product_id)


@router.get("/stores/{store_id}/sales-sku")
def read_store_sales_sku(reader: Reader, store_id: DbId, sales_sku: Sku) -> dict:
    return read_sales_sku(*reader, store_id, sales_sku)


@router.get("/catalog/items")
def catalog(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    unlinked_only: bool = False,
    linked_only: bool = False,
) -> dict:
    require(reader, CATALOG_READ)
    if not merchant_accounts.can_manage(*reader):
        return {"items": [], "next_before_id": None}
    connection, tables, _ = reader
    item, link, product = (
        tables[name] for name in ("catalog_item", "catalog_link", "product")
    )
    query = select(
        item.c.id,
        item.c.name,
        item.c.code,
        item.c.original_sku,
        item.c.source_account_id,
        item.c.specification,
        item.c.source_modified_at,
        item.c.status,
        link.c.id.label("link_id"),
        product.c.id.label("product_id"),
        product.c.name.label("product_name"),
        product.c.status.label("product_status"),
        product.c.local_sku,
    ).select_from(
        item.outerjoin(
            link,
            (link.c.item_id == item.c.id)
            & (link.c.id == latest_catalog_link_id(item, link)),
        ).outerjoin(product, product.c.id == link.c.product_id)
    ).where(enabled_merchant_catalog(tables))
    if unlinked_only:
        query = query.where(product.c.id.is_(None))
    if linked_only:
        query = query.where(product.c.status == "active")
    if search.strip():
        match = search.strip()
        query = query.where(
            or_(
                item.c.name.contains(match, autoescape=True),
                item.c.code.contains(match, autoescape=True),
                item.c.original_sku.contains(match, autoescape=True),
                product.c.local_sku.contains(match, autoescape=True),
            )
        )
    return page(connection, query, item.c.id, before_id, limit)


@router.get("/catalog/auto-links/preview")
def auto_links_preview(
    reader: Reader, offset: Annotated[int, Query(ge=0, le=MAX_ID)] = 0, limit: Limit = 40
) -> dict:
    require(reader, CATALOG_READ)
    return read_auto_links(*reader, offset, limit)


@router.get("/workspace/jingzhi/{stream}")
def jingzhi_status(
    reader: Reader, stream: Literal["catalog", "orders", "order_history"]
) -> dict:
    connection, tables, actor = reader
    scopes = permission_scopes(connection, tables, actor)
    if stream == "catalog":
        require(reader, CATALOG_READ)
        show_counts = True
    else:
        if ORDERS_READ not in scopes.codes():
            raise BusinessError("workspace_permission_denied", 403)
        show_counts = ORDERS_READ in scopes.all_stores
    run, checkpoint, account, issue = (
        tables[name]
        for name in ("sync_run", "sync_checkpoint", "source_account", "sync_issue")
    )
    merchant = tables["merchant_account"]
    source = (
        run.join(checkpoint, checkpoint.c.id == run.c.checkpoint_id)
        .join(account, account.c.id == checkpoint.c.source_account_id)
        .join(merchant, merchant.c.account_id == account.c.id)
    )
    criteria = (
        checkpoint.c.stream == stream,
        account.c.source_code == "jingzhi",
        account.c.active == 1,
    )
    if not merchant_accounts.can_manage(connection, tables, actor):
        shop, store = tables["merchant_shop"], tables["store"]
        sources = select(shop.c.account_id).join(store, store.c.id == shop.c.store_id).where(
            shop.c.active.is_(True), store.c.active.is_(True),
            store.c.entity_id == business_calendar(connection, tables)[0],
        )
        if ORDERS_READ not in scopes.all_stores:
            sources = sources.where(shop.c.store_id.in_(
                store_id for store_id, codes in scopes.selected.items() if ORDERS_READ in codes
            ))
        criteria += (account.c.id.in_(sources),)
        show_counts = False
    latest = connection.execute(
        select(
            run.c.status,
            run.c.started_at,
            run.c.ended_at,
            run.c.error_code,
            run.c.read_count,
            run.c.applied_count,
            checkpoint.c.lease_until,
        )
        .select_from(source)
        .where(*criteria)
        .order_by(run.c.started_at.desc(), run.c.id.desc())
        .limit(1)
    ).one_or_none()
    last_success = connection.scalar(
        select(func.max(run.c.ended_at))
        .select_from(source)
        .where(*criteria, run.c.status == "succeeded")
    )
    info = {
        "status": "never",
        "last_success_at": value_for_browser("last_success_at", last_success),
    }
    if latest is None:
        return info
    info.update(
        status=latest.status,
        started_at=value_for_browser("started_at", latest.started_at),
    )
    if latest.status == "running" and (
        latest.lease_until is None or latest.lease_until <= utc_now()
    ):
        info["status"] = "stale"
    if show_counts:
        info.update(
            read_count=latest.read_count,
            applied_count=latest.applied_count,
            error_code=latest.error_code,
        )
        if stream != "catalog":
            latest_pending = (
                select(
                    issue.c.reason_code,
                    func.row_number()
                    .over(
                        partition_by=(account.c.id, issue.c.object_key),
                        order_by=issue.c.id.desc(),
                    )
                    .label("position"),
                )
                .select_from(source.join(issue, issue.c.run_id == run.c.id))
                .where(
                    account.c.source_code == "jingzhi",
                    account.c.active == 1,
                    checkpoint.c.stream.in_(ORDER_STREAMS),
                    issue.c.state == "pending",
                    issue.c.reason_code.in_(MAPPING_ISSUES),
                )
                .subquery()
            )
            info["pending_mappings"] = [
                record(row)
                for row in connection.execute(
                    select(latest_pending.c.reason_code, func.count().label("count"))
                    .where(latest_pending.c.position == 1)
                    .group_by(latest_pending.c.reason_code)
                )
            ]
    return info


@router.get("/workspace/merchant-order-reviews")
def merchant_order_reviews(
    reader: Reader, store_id: DbId | None = None, before_id: BeforeId = 0, limit: Limit = 25,
    status: Literal["pending", "resolved"] = "pending",
) -> dict:
    connection, tables, actor = reader
    review, store, account = (tables[k] for k in ("merchant_order_review", "store", "merchant_account"))
    query = select(
        review.c.id, review.c.store_id, review.c.reason_code, review.c.updated_at, review.c.resolution,
        store.c.name.label("store_name"), store.c.display_alias.label("store_display_alias"),
        review.c.account_id, (account.c.username if merchant_accounts.can_manage(connection, tables, actor)
                              else literal(None)).label("merchant_username"),
        func.json_unquote(func.json_extract(review.c.payload, "$.orderDto.orderNo")).label("order_no"),
        func.json_unquote(func.json_extract(review.c.payload, "$.orderDto.shopOrderNo")).label("platform_order_no"),
    ).select_from(review.outerjoin(store, store.c.id == review.c.store_id).join(
        account, account.c.account_id == review.c.account_id,
    )).where(
        merchant_reviews.review_scope(connection, tables, actor),
        review.c.resolution.is_(None) if status == "pending" else review.c.resolution.is_not(None),
    )
    if store_id is not None:
        query = query.where(review.c.store_id == store_id)
    return page(connection, query, review.c.id, before_id, limit)


@router.get("/workspace/merchant-order-reviews/{review_id}")
def merchant_order_review_detail(reader: Reader, review_id: DbId) -> dict:
    connection, tables, actor = reader
    review, account = tables["merchant_order_review"], tables["merchant_account"]
    row = connection.execute(select(review, account.c.username.label("merchant_username"))
        .join(account, account.c.account_id == review.c.account_id)
        .where(review.c.id == review_id, merchant_reviews.review_scope(connection, tables, actor))).one_or_none()
    if not row:
        raise BusinessError("merchant_review_not_found", 404)
    result = record(row)
    if not merchant_accounts.can_manage(connection, tables, actor):
        result.pop("merchant_username")
    result["revision"] = str(row.revision)
    result["candidates"] = merchant_reviews.review_candidates(connection, tables, row)
    return result


@router.get("/inventory/batches")
def batches(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    product_id: DbId | None = None,
    purchase_only: bool = False,
) -> dict:
    require(reader, INVENTORY_READ)
    connection, tables, actor = reader
    batch, product = tables["inventory_batch"], tables["product"]
    columns = [
        batch.c.id,
        batch.c.product_id,
        batch.c.batch_no,
        batch.c.receipt_type,
        batch.c.received_at,
        batch.c.quantity,
        batch.c.remaining_qty,
        batch.c.currency,
        batch.c.prior_stock_days,
        batch.c.voided_at,
        product.c.name.label("product_name"),
        product.c.local_sku,
    ]
    if has_permission(connection, tables, actor, COST_READ):
        columns += [
            batch.c.purchase_price,
            batch.c.shipping_cost,
            batch.c.other_cost,
            batch.c.unit_cost,
            batch.c.remaining_cost,
        ]
    counts = tables["opening_stock"]
    is_opening = (
        select(counts.c.product_id).where(counts.c.batch_id == batch.c.id).exists()
    )
    query = select(*columns, is_opening.label("is_opening")).join(
        product, product.c.id == batch.c.product_id
    )
    if purchase_only:
        query = query.where(~is_opening)
        query = query.where(
            batch.c.receipt_type == "purchase",
            batch.c.currency == "CNY",
            batch.c.voided_at.is_(None),
        )
    if product_id is not None:
        query = query.where(batch.c.product_id == product_id)
    if search.strip():
        match = search.strip()
        query = query.where(
            or_(
                batch.c.batch_no.contains(match, autoescape=True),
                product.c.name.contains(match, autoescape=True),
                product.c.local_sku.contains(match, autoescape=True),
            )
        )
    result = page(connection, query, batch.c.id, before_id, limit)
    pending = pending_batches(
        connection, tables, {int(item["product_id"]) for item in result["items"]}
    )
    for item in result["items"]:
        if int(item["id"]) in pending:
            item["cost_pending"] = True
            for name in ("unit_cost", "purchase_price", "remaining_cost"):
                if name in item:
                    item[name] = None
    if result["items"] and has_permission(
        connection, tables, actor, BATCH_ALLOCATION_MANAGE
    ):
        entity, _, timezone = business_calendar(connection, tables)
        today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
        histories = allocation_versions(
            connection, tables, {int(item["id"]) for item in result["items"]}, entity
        )
        for item in result["items"]:
            version = allocation_on(histories[int(item["id"])], today)
            item["impairment_store_ids"] = (
                [str(shop) for shop in version.stores] if version else []
            )
    return result


@router.get("/inventory/batches/{batch_id}/cost")
def purchase_batch_cost(reader: Reader, batch_id: DbId) -> dict:
    return read_purchase_cost(*reader, batch_id)


@router.get("/inbound-charges")
def inbound_charges(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    batch_id: DbId | None = None,
) -> dict:
    require_cost_manager(*reader)
    connection, tables, _ = reader
    charge = tables["inbound_charge"]
    query = charge_list_query(tables, batch_id=batch_id)
    if search.strip():
        query = query.where(
            charge.c.source_ref.contains(search.strip(), autoescape=True)
        )
    return page(connection, query, charge.c.id, before_id, limit)


@router.post("/inbound-charges/preview")
def inbound_charge_preview(reader: Reader, body: InboundChargeInput) -> dict:
    return preview_inbound_charge(*reader, body)


@router.get("/inbound-charges/{charge_id}")
def inbound_charge_detail(
    reader: Reader, charge_id: DbId, revision_id: DbId | None = None
) -> dict:
    return read_inbound_charge(*reader, charge_id, revision_id)


@router.post("/inbound-charges/{charge_id}/changes/preview")
def inbound_charge_change_preview(
    reader: Reader, charge_id: DbId, body: ChargeChangeInput
) -> dict:
    return preview_charge_change(*reader, charge_id, body)


@router.get("/inventory/activity")
def inventory_activity(reader: Reader) -> list[dict]:
    require(reader, INVENTORY_READ)
    require(reader, AUDIT_READ)
    require(reader, ACCESS_MANAGE)
    connection, tables, _ = reader
    movement, product = tables["stock_movement"], tables["product"]
    counts = tables["opening_stock"]
    rows = connection.execute(
        select(
            movement.c.id,
            movement.c.product_id,
            case(
                (counts.c.batch_id.is_not(None), "opening"), else_=movement.c.action
            ).label("action"),
            movement.c.qty_delta,
            movement.c.effective_at,
            product.c.name.label("product_name"),
        )
        .join(product, product.c.id == movement.c.product_id)
        .outerjoin(
            counts,
            (movement.c.source_type == "inventory_batch")
            & (movement.c.source_line_id == counts.c.batch_id),
        )
        .order_by(movement.c.id.desc())
        .limit(6)
    )
    return [record(row) for row in rows]


@router.get("/inventory/products/{product_id}/stock-basis")
def warehouse_basis(
    reader: Reader, product_id: DbId, batch_no: BatchNumber | None = None
) -> dict:
    return stock_basis(*reader, product_id, batch_no)


@router.get("/stock-counts")
def warehouse_counts(
    reader: Reader, before_id: BeforeId = 0, limit: Limit = 25, search: Search = ""
) -> dict:
    return counts_list(*reader, before_id, limit, search)


@router.get("/stock-counts/{count_id}")
def warehouse_count(reader: Reader, count_id: DbId) -> dict:
    connection, tables, actor = reader
    return read_count(connection, tables, count_id, actor)


CountReviewState = Literal[
    "all",
    "pending_review",
    "awaiting_order",
    "applied",
    "no_change",
    "kept",
    "superseded",
]


@router.get("/count-reviews")
def count_reviews(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    state: CountReviewState = "all",
) -> dict:
    return reviews_list(*reader, before_id, limit, search, state)


@router.get("/count-reviews/{review_id}")
def count_review_detail(reader: Reader, review_id: DbId) -> dict:
    return read_review(*reader, review_id)


@router.get("/stock-counts/{count_id}/reviews")
def reviews_for_count(
    reader: Reader, count_id: DbId, before_id: BeforeId = 0, limit: Limit = 25
) -> dict:
    return reviews_list(*reader, before_id, limit, "", "all", count_id=count_id)


@router.get("/stock-counts/{count_id}/evidence-options")
def count_evidence_options(reader: Reader, count_id: DbId) -> dict:
    return evidence_options(*reader, count_id)


@router.get("/inventory/adjustments")
def warehouse_adjustments(
    reader: Reader,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
    state: Literal["all", "pending", "stale", "posted", "rejected"] = "all",
) -> dict:
    return adjustments_list(*reader, before_id, limit, search, state)


@router.get("/inventory/adjustments/{adjustment_id}")
def warehouse_adjustment(reader: Reader, adjustment_id: DbId) -> dict:
    connection, tables, actor = reader
    return read_adjustment(connection, tables, adjustment_id, actor)


@router.get("/admin/warehouse-policies")
def warehouse_policy_settings(reader: Reader) -> list[dict]:
    return warehouse_policies(*reader)


@router.get("/admin/provision-policy")
def provision_policy_settings(reader: Reader) -> dict:
    return read_rule_schedule(*reader)


@router.get("/sales-orders/{order_id}/payment-time-changes")
def order_payment_history(
    reader: Reader,
    order_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_QUANTITY)] = 0,
    limit: Limit = 25,
) -> PaymentHistory:
    return payment_history(*reader, order_id, before_revision, limit)


@router.get("/sales-orders/{order_id}/detail-changes")
def order_detail_history(
    reader: Reader,
    order_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_QUANTITY)] = 0,
    limit: Limit = 25,
) -> DetailHistory:
    return detail_history(*reader, order_id, before_revision, limit)


@router.get("/sales-orders/{order_id}/refund-withdrawals")
def order_refund_withdrawals(
    reader: Reader,
    order_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_QUANTITY)] = 0,
    limit: Limit = 25,
) -> RefundWithdrawalHistory:
    return read_withdrawal_reviews(*reader, order_id, before_revision, limit)


@router.get("/sales-orders/{order_id}/amount-refund-reviews")
def order_amount_refund_reviews(
    reader: Reader,
    order_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_QUANTITY)] = 0,
    limit: Limit = 25,
) -> AmountReviewHistory:
    return read_amount_reviews(*reader, order_id, before_revision, limit)


@router.get("/stores/{store_id}/orders")
def orders(
    reader: Reader,
    store_id: DbId,
    filters: Annotated[OrderFilters, Query()] = DEFAULT_ORDER_FILTERS,
) -> dict:
    require(reader, ORDERS_READ, store_id)
    if filters.stock_action is not None:
        require(reader, ORDER_PICKER_PERMISSIONS[filters.stock_action], store_id)
    if (
        filters.date_basis == "refund"
        or filters.refund_withdrawal_pending
        or filters.amount_refund_review_pending
    ):
        require(reader, REFUND_CONFIRM, store_id)
    connection, tables, actor = reader
    finance = (
        [store_id]
        if has_permission(connection, tables, actor, REFUND_CONFIRM, store_id)
        else []
    )
    return order_page(reader, [store_id], finance, filters)


@router.get("/workspace/orders")
def all_store_orders(reader: Reader, filters: Annotated[OrderFilters, Query()]) -> dict:
    codes = (ORDERS_READ,)
    if filters.stock_action is not None:
        codes += (ORDER_PICKER_PERMISSIONS[filters.stock_action],)
    stores = [row.id for row in stores_with_permissions(*reader, *codes)]
    finance = [
        row.id for row in stores_with_permissions(*reader, *codes, REFUND_CONFIRM)
    ]
    if (
        filters.date_basis == "refund"
        or filters.refund_withdrawal_pending
        or filters.amount_refund_review_pending
    ):
        stores = finance
    if not stores:
        raise BusinessError("workspace_permission_denied", 403)
    return order_page(reader, stores, finance, filters)


def order_page(reader, store_ids, finance_store_ids, filters):
    connection, tables, _ = reader
    merchant = tables["merchant_order"]
    entity, _, timezone = business_calendar(connection, tables)
    start, end = filters.date_from, filters.date_to
    if start and end and start > end:
        raise BusinessError("order_date_range_invalid", 422)
    sale, revision, store = (
        tables[name] for name in ("sales_order", "sales_order_revision", "store")
    )
    latest = (
        select(func.max(revision.c.revision_no))
        .where(revision.c.order_id == sale.c.id)
        .correlate(sale)
        .scalar_subquery()
    )
    payment_pending = (
        select(revision.c.order_id)
        .where(revision.c.order_id == sale.c.id, *open_payment_changes(revision))
        .correlate(sale)
        .exists()
    )
    detail_pending = (
        select(revision.c.order_id)
        .where(
            revision.c.order_id == sale.c.id,
            revision.c.state == DETAIL_PENDING,
        )
        .correlate(sale)
        .exists()
    )
    withdrawal_pending = (
        and_(
            sale.c.store_id.in_(finance_store_ids),
            pending_withdrawal(tables, sale.c.id)
            .where(revision.c.store_id == sale.c.store_id)
            .correlate(sale)
            .exists(),
        )
        if finance_store_ids
        else literal(False)
    )
    amount_pending = (
        and_(
            sale.c.store_id.in_(finance_store_ids),
            pending_amount_review(tables, sale.c.id)
            .where(revision.c.store_id == sale.c.store_id)
            .correlate(sale)
            .exists(),
        )
        if finance_store_ids
        else literal(False)
    )
    query = (
        select(
            sale.c.id,
            sale.c.store_id,
            store.c.name.label("store_name"),
            store.c.display_alias.label("store_display_alias"),
            func.coalesce(merchant.c.order_no, sale.c.external_order_no).label(
                "external_order_no"
            ),
            merchant.c.shipping_at.label("logistics_at"),
            merchant.c.order_status.label("merchant_status"),
            merchant.c.refund_status.label("merchant_refund_status"),
            merchant.c.refund_basis,
            select(tables["merchant_refund_item"].c.order_id)
            .where(
                tables["merchant_refund_item"].c.order_id == sale.c.id,
                tables["merchant_refund_item"].c.quantity == 0,
                    func.coalesce(merchant.c.refund_basis, "") != "before_start",
            )
                .correlate(sale, merchant)
            .exists()
            .label("merchant_cancelled"),
            merchant.c.attention.label("merchant_attention"),
            merchant.c.refund_incomplete,
            sale.c.platform_order_no,
            sale.c.paid_at,
            sale.c.stock_state,
            sale.c.refund_state,
            sale.c.refund_review_state,
            sale.c.order_scope,
            payment_pending.label("payment_time_pending"),
            detail_pending.label("detail_change_pending"),
            withdrawal_pending.label("refund_withdrawal_pending"),
            amount_pending.label("amount_refund_review_pending"),
            revision.c.observed_at,
            func.coalesce(revision.c.source_order_amount, merchant.c.reported_amount).label(
                "order_amount"
            ),
            revision.c.currency,
        )
        .select_from(
            sale.join(store, store.c.id == sale.c.store_id)
            .outerjoin(merchant, merchant.c.order_id == sale.c.id)
            .outerjoin(
                revision,
                and_(
                    revision.c.order_id == sale.c.id,
                    revision.c.revision_no
                    == func.coalesce(sale.c.applied_revision_no, latest),
                ),
            )
        )
        .where(store.c.entity_id == entity, sale.c.store_id.in_(store_ids))
    )
    if filters.merchant_refunds:
        refunded = tables["merchant_refund_item"]
        query = query.where(
            or_(
                merchant.c.refund_incomplete.is_(True),
                select(refunded.c.order_id)
                .where(refunded.c.order_id == sale.c.id, refunded.c.quantity > 0)
                .exists(),
            )
        )
    if filters.search.strip():
        match = filters.search.strip()
        query = query.where(
            or_(
                sale.c.external_order_no.contains(match, autoescape=True),
                merchant.c.order_no.contains(match, autoescape=True),
                sale.c.platform_order_no.contains(match, autoescape=True),
                store.c.name.contains(match, autoescape=True),
                store.c.display_alias.contains(match, autoescape=True),
            )
        )
    receipts = None
    if filters.date_basis == "refund":
        receipt = tables["sales_refund_revision"]
        receipts = refund_heads(
            tables, receipt.c.order_id, receipt.c.refunded_on, receipt.c.state
        ).where(receipt.c.state.in_(("confirmed", "reversed")))
        if start:
            receipts = receipts.where(receipt.c.refunded_on >= start)
        if end:
            receipts = receipts.where(receipt.c.refunded_on <= end)
        query = query.where(receipts.where(receipt.c.order_id == sale.c.id).exists())
    else:
        if start:
            query = query.where(
                sale.c.paid_at
                >= as_database_time(datetime.combine(start, time.min, timezone))
            )
        if end and end < date.max:
            through = datetime.combine(end + timedelta(days=1), time.min, timezone)
            query = query.where(sale.c.paid_at < as_database_time(through))
        elif end:
            query = query.where(sale.c.paid_at.is_not(None))
    if filters.refund_review_state == "history" and receipts is None:
        query = query.where(sale.c.refund_review_state.in_(("confirmed", "reversed")))
    elif filters.refund_review_state not in ("all", "history"):
        query = query.where(sale.c.refund_review_state == filters.refund_review_state)
    if filters.payment_time_pending:
        query = query.where(payment_pending)
    if filters.detail_change_pending:
        query = query.where(detail_pending)
    if filters.refund_withdrawal_pending:
        query = query.where(withdrawal_pending)
    if filters.amount_refund_review_pending:
        query = query.where(amount_pending)
    if filters.stock_action is not None:
        query = query.where(sale.c.stock_state == "posted")
    result = page(connection, query, sale.c.id, filters.before_id, filters.limit)
    observed_ids = [
        int(row["id"]) for row in result["items"] if row["merchant_status"] is not None
    ]
    if observed_ids:
        part, credit = tables["sales_component"], tables["merchant_refund_item"]
        shipped = dict(
            connection.execute(
                select(part.c.order_id, func.sum(part.c.units))
                .join(sale, sale.c.id == part.c.order_id)
                .where(
                    part.c.order_id.in_(observed_ids),
                    part.c.revision_no == sale.c.stock_revision_no,
                )
                .group_by(part.c.order_id)
            )
            .tuples()
            .all()
        )
        refunded = dict(
            connection.execute(
                select(credit.c.order_id, func.sum(credit.c.quantity))
                .where(credit.c.order_id.in_(observed_ids))
                .group_by(credit.c.order_id)
            )
            .tuples()
            .all()
        )
        for item in result["items"]:
            if item["merchant_status"] is not None:
                item["shipped_qty"] = int(shipped.get(int(item["id"]), 0))
                item["refund_qty"] = int(refunded.get(int(item["id"]), 0))
    if receipts is not None and result["items"]:
        by_order = defaultdict(list)
        order_ids = [int(row["id"]) for row in result["items"]]
        for row in connection.execute(
            receipts.where(receipt.c.order_id.in_(order_ids)).order_by(
                receipt.c.refunded_on.desc(), receipt.c.refund_id.desc()
            )
        ):
            by_order[str(row.order_id)].append(
                {"refunded_on": row.refunded_on.isoformat(), "state": row.state}
            )
        for row in result["items"]:
            row["refund_records"] = by_order[row["id"]]
    return result


@router.get("/workspace/orders/{order_id}/lines")
def order_lines(reader: Reader, order_id: DbId):
    """Read business evidence without financial allocations or review APIs."""
    conn, tables, actor = reader
    sale, merchant, rev, line, part, refund, product, store = (
        tables[k]
        for k in (
            "sales_order",
            "merchant_order",
            "sales_order_revision",
            "sales_order_line",
            "sales_component",
            "merchant_refund_item",
            "product",
            "store",
        )
    )
    entity, _, _ = business_calendar(conn, tables)
    head = conn.execute(
        select(
            sale.c.store_id,
            sale.c.stock_revision_no,
            sale.c.reason_code,
            merchant.c.attention,
            merchant.c.shipping_at,
            merchant.c.refund_at,
            merchant.c.refund_basis,
            merchant.c.refund_incomplete,
        )
        .select_from(
            sale.join(store, store.c.id == sale.c.store_id).outerjoin(
                merchant, merchant.c.order_id == sale.c.id
            )
        )
        .where(sale.c.id == order_id, store.c.entity_id == entity)
    ).one_or_none()
    if not head:
        raise BusinessError("workspace_permission_denied", 403)
    require(reader, ORDERS_READ, head.store_id)
    version = head.stock_revision_no or conn.scalar(
        select(func.max(rev.c.revision_no)).where(rev.c.order_id == order_id)
    )
    labels = has_permission(conn, tables, actor, CATALOG_READ)
    source = conn.execute(
        select(
            line.c.source_line_key,
            line.c.sales_sku,
            line.c.packs,
            part.c.product_id,
            part.c.units_per_pack,
            part.c.units,
        )
        .select_from(line.outerjoin(part, part.c.line_id == line.c.id))
        .where(
            line.c.order_id == order_id,
            line.c.revision_no == version,
            line.c.line_type == "physical",
        )
        .order_by(line.c.id, part.c.id)
    ).all()
    credited = {
        (r.line_key, r.product_id): r
        for r in conn.execute(
            select(refund).where(refund.c.order_id == order_id, refund.c.quantity > 0)
        )
    }
    ids = {r.product_id for r in source if r.product_id} | {pid for _, pid in credited}
    names = (
        {r.id: r for r in conn.execute(select(product).where(product.c.id.in_(ids)))}
        if labels and ids
        else {}
    )
    items = {}
    for row in source:
        key = (row.source_line_key, row.product_id)
        item = items.setdefault(
            key,
            {
                "sales_sku": row.sales_sku,
                "packs": row.packs,
                "units_per_pack": None,
                "shipped": 0,
                "refunded": 0,
            },
        )
        if row.product_id:
            item["units_per_pack"] = (item["units_per_pack"] or 0) + row.units_per_pack
            if head.stock_revision_no:
                item["shipped"] += row.units
    for (key, pid), row in credited.items():
        base = items.get((key, None), {})
        items.setdefault(
            (key, pid),
            {
                "sales_sku": base.get("sales_sku"),
                "packs": base.get("packs"),
                "units_per_pack": row.units_per_pack,
                "shipped": 0,
            },
        )["refunded"] = row.quantity
    for key, pid in credited:
        items.pop((key, None), None)
    for (_, pid), item in items.items():
        if pid in names:
            item.update(name=names[pid].name, local_sku=names[pid].local_sku)
    return {
        "lines": list(items.values()),
        "attention": head.attention or head.reason_code,
        "shipping_at": value_for_browser("shipping_at", head.shipping_at),
        "refund_at": value_for_browser("refund_at", head.refund_at),
        "refund_basis": head.refund_basis,
        "refund_incomplete": bool(head.refund_incomplete),
    }


@router.get("/workspace/settings")
def settings(
    reader: Reader,
    section: Literal["profile", "users", "roles"] | None = None,
    before_id: BeforeId = 0,
    limit: Limit = 25,
    search: Search = "",
) -> dict:
    connection, tables, actor = reader
    require_access(connection, tables, actor)
    if section in {"users", "roles"}:
        if section == "users":
            item, query, read = tables["app_user"], user_query(tables), user_profiles
            labels = (item.c.login_name, item.c.display_name)
        else:
            item, query, read = tables["role"], role_query(tables), role_profiles
            query = query.where(~item.c.code.startswith("_merchant_", autoescape=True))
            labels = (item.c.name, item.c.code)
        if before_id:
            query = query.where(item.c.id < before_id)
        if search.strip():
            query = query.where(
                or_(
                    *(
                        label.contains(search.strip(), autoescape=True)
                        for label in labels
                    )
                )
            )
        rows = read(
            connection, tables, query.order_by(item.c.id.desc()).limit(limit + 1)
        )
        return {
            section: rows[:limit],
            "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    policy = tables["warehouse_policy"]
    warehouse = connection.execute(
        select(
            policy.c.id, policy.c.kind, policy.c.approval_mode, policy.c.effective_at
        )
        .where(policy.c.kind == "return", policy.c.effective_at <= utc_now())
        .order_by(policy.c.effective_at.desc(), policy.c.revision.desc())
        .limit(1)
    ).one_or_none()
    response = {"return_policy": record(warehouse) if warehouse is not None else None}
    if section is None:
        response["users"] = user_profiles(
            connection,
            tables,
            user_query(tables).order_by(tables["app_user"].c.id).limit(100),
        )
        response["roles"] = role_profiles(
            connection,
            tables,
            role_query(tables).order_by(tables["role"].c.id).limit(100),
        )
    return response


@router.get("/admin/merchant-accounts")
def merchant_configuration(reader: Reader) -> dict:
    connection, tables, actor = reader
    if not merchant_accounts.can_manage(connection, tables, actor):
        raise BusinessError("access_manage_denied", 403)
    store, user = (tables[name] for name in ("store", "app_user"))
    return {
        "items": merchant_accounts.options(connection, tables, include_inactive=True),
        "users": [record(row) for row in connection.execute(
            select(user.c.id, user.c.login_name, user.c.display_name, user.c.status)
            .order_by(user.c.display_name, user.c.id)
        )],
        "stores": [record(row) for row in connection.execute(select(
            store.c.id, store.c.name, store.c.display_alias, store.c.platform, store.c.external_store_id, store.c.active,
        ).where(store.c.entity_id == business_calendar(connection, tables)[0]).order_by(store.c.active.desc(), store.c.name, store.c.id))],
    }


@router.get("/admin/access-options")
def access_options(reader: Reader) -> dict:
    connection, tables, actor = reader
    require_access(connection, tables, actor, write=True)
    role, store, permission = (tables[name] for name in ("role", "store", "permission"))
    entity, _, _ = business_calendar(connection, tables)
    system_admin = is_super_admin(connection, tables, actor)
    scopes = delegation_scope(connection, tables, actor)
    roles = (
        select(role.c.id, role.c.code, role.c.name, role.c.status, role.c.system_admin)
        .order_by(role.c.name, role.c.id)
    )
    if not system_admin:
        roles = roles.where(role.c.system_admin.is_(False))
    stores = select(
        store.c.id,
        store.c.name,
        store.c.display_alias,
        store.c.active,
        store.c.external_store_id,
        store.c.platform,
    ).where(store.c.entity_id == entity)
    permissions = select(permission.c.code, permission.c.scope_type)
    if scopes is not None:
        permissions = permissions.where(permission.c.code.in_(scopes.codes()))
        if not scopes.all_stores:
            stores = stores.where(store.c.id.in_(scopes.selected.keys()))
    return {
        "merchants": merchant_accounts.options(connection, tables)
        if merchant_accounts.can_manage(connection, tables, actor)
        else None,
        "roles": [record(row) for row in connection.execute(roles)],
        "stores": [
            record(row)
            for row in connection.execute(
                stores.order_by(store.c.active.desc(), store.c.name, store.c.id)
            )
        ],
        "permissions": [
            record(row)
            for row in connection.execute(
                permissions.order_by(permission.c.scope_type, permission.c.code)
            )
        ],
    }


@router.get("/admin/users/{user_id}")
def user_settings(reader: Reader, user_id: DbId) -> dict:
    connection, tables, actor = reader
    require_access(connection, tables, actor)
    return read_user(connection, tables, user_id)


@router.get("/admin/roles/{role_id}")
def role_settings(reader: Reader, role_id: DbId) -> dict:
    connection, tables, actor = reader
    require_access(connection, tables, actor)
    return read_role(connection, tables, role_id)


@router.get("/workspace/audit-logs")
def audit_logs(
    reader: Reader, before_id: BeforeId = 0, limit: Limit = 25, search: Search = ""
) -> dict:
    require(reader, AUDIT_READ)
    require(reader, ACCESS_MANAGE)
    connection, tables, _ = reader
    audit, user = tables["audit_log"], tables["app_user"]
    visible_change = or_(
        audit.c.action.like("settings.%"),
        audit.c.action.in_(
            (
                "inventory.count.submit",
                "inventory.receipt.post",
                "inventory.return.manual.confirm",
                "inventory.return.confirm",
                "inventory.merchant.refund",
                "inventory.merchant.shipment",
                "inventory.adjustment.submit",
                "inventory.adjustment.post",
                "inventory.adjustment.reject",
                "inventory.count.evidence",
                "inventory.count.correct",
                "inventory.count.review",
                "inventory.count.keep_original",
                "reports.profit_loss.confirm",
                "reports.fx.update",
                "reports.fx.quote",
                "store.currency.update",
                "sales.payment_time.observe",
                "sales.payment_time.apply",
                "sales.payment_time.reject",
                "sales.detail_change.observe",
                "sales.detail_change.apply",
                "sales.detail_change.keep",
                "sales.order.amount",
                "sales.order.amount_conflict.observe",
                "sales.order.amount_conflict.review",
                "sales.refund.correct",
                "sales.refund.reverse",
                "sales.refund.withdrawal.observe",
                "sales.refund.withdrawal.restore",
                "sales.refund.withdrawal.review",
                "sales.merchant.review",
            )
        ),
    )
    query = select(
        audit.c.id,
        audit.c.action,
        audit.c.actor_type,
        audit.c.actor_id,
        user.c.display_name.label("actor_name"),
        audit.c.entity_type,
        audit.c.entity_id,
        audit.c.recorded_at,
        case((visible_change, audit.c.before_values), else_=None).label(
            "before_values"
        ),
        case((visible_change, audit.c.after_values), else_=None).label("after_values"),
    ).outerjoin(
        user,
        and_(audit.c.actor_type == "user", audit.c.actor_id == cast(user.c.id, String)),
    )
    if search.strip():
        query = query.where(
            or_(
                audit.c.action.contains(search.strip(), autoescape=True),
                audit.c.entity_id == search.strip(),
                user.c.display_name.contains(search.strip(), autoescape=True),
                cast(audit.c.recorded_at, String).startswith(
                    search.strip(), autoescape=True
                ),
                *[
                    audit.c.after_values[field]
                    .as_string()
                    .contains(search.strip(), autoescape=True)
                    for field in (
                        "product_id",
                        "local_sku",
                        "batch_no",
                        "order_no",
                        "return_reference",
                    )
                ],
            )
        )
    result = page(connection, query, audit.c.id, before_id, limit)
    for row in result["items"]:
        if row["action"] in {
            "inventory.receipt.post",
            "inventory.return.manual.confirm",
            "inventory.return.confirm",
        }:
            row["after_values"] = {
                k: v
                for k, v in (row["after_values"] or {}).items()
                if k
                in {
                    "product_id",
                    "local_sku",
                    "quantity",
                    "book_qty",
                    "qty_delta",
                    "return_reference",
                    "batch_no",
                    "order_id",
                }
            }
    return result
