import os
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from fifo_app import merchant_accounts, merchant_reviews, opening
from fifo_app.access import (
    RECEIPT_POST,
    NewRole,
    NewUser,
    RoleEdit,
    UserEdit,
    UserStatus,
    change_user_status,
    ensure_merchant_staff_roles,
    lock_access,
    require_access,
    save_role,
    save_user,
)
from fifo_app.auth import LoginAttempts, authenticated, request_actor
from fifo_app.auth import router as auth_router
from fifo_app.batch_allocation import (
    BatchAllocation,
    BatchAllocationChange,
    BatchAllocationResult,
    change_batch_allocation,
    read_batch_allocation,
)
from fifo_app.cancellations import (
    CancellationConfirmation,
    CancellationInput,
    CancellationPreview,
    CancellationResult,
    confirm_cancellation,
    preview_cancellation,
)
from fifo_app.catalog_auto_link import (
    CatalogAutoLinkConfirm,
    CatalogLinkReview,
    confirm_auto_links,
    review_catalog_link,
)
from fifo_app.catalog_management import (
    CatalogLinkInput,
    SalesSkuInput,
    configure_sales_sku,
    link_catalog_product,
)
from fifo_app.catalog_match_evidence import (
    CatalogEvidenceError,
    CatalogEvidenceInput,
    import_catalog_evidence,
)
from fifo_app.catalog_usage import CatalogOrderSkuInput, configure_catalog_order_sku
from fifo_app.contracts import (
    MAX_ID,
    MAX_QUANTITY,
    CatalogReceiptInput,
    DbId,
    InventoryBalance,
    OrderCostResult,
    OrderSnapshot,
    OrderSyncResult,
    ReceiptInput,
    ReceiptResult,
)
from fifo_app.costs import read_order_cost
from fifo_app.count_reconciliation import (
    CountEvidenceInput,
    KeepCountInput,
    read_review,
)
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.expenses import (
    ExpenseEdit,
    ExpenseWriteResult,
    StoreExpenses,
    read_store_expenses,
    update_store_expense,
)
from fifo_app.financial_inventory import include_impairment_stock_values
from fifo_app.fx_rates import Currency, FxEdit, FxWriteResult, update_rate
from fifo_app.impairment_report import ImpairmentReport, ReportScope, read_impairment
from fifo_app.inbound_charge_changes import ChargeChangePost, post_charge_change
from fifo_app.inbound_charges import InboundChargePost, post_inbound_charge
from fifo_app.inventory import post_catalog_receipt, post_receipt, read_balance
from fifo_app.manual_returns import (
    ManualReturnAttribution,
    ManualReturnInput,
    ManualReturnResult,
    UnattributedReturnReport,
    assign_manual_return,
    confirm_manual_return,
    read_unattributed_returns,
)
from fifo_app.master_data import (
    ProductSkuEdit,
    StoreAliasEdit,
    update_product_sku,
    update_store_alias,
)
from fifo_app.monthly_reports import (
    ConfirmationResult,
    ReportConfirmationInput,
    confirm_report,
)
from fifo_app.oa_client import ExpenseCategory, Month, month_start
from fifo_app.operations import (
    BusinessError,
    business_calendar,
    has_permission,
    write_transaction,
)
from fifo_app.payment_time import (
    PaymentReviewInput,
    PaymentReviewResult,
    review_payment_change,
)
from fifo_app.product_margin import ProductMarginReport, read_product_margin
from fifo_app.profit_loss import StoreProfitLoss, read_profit_loss
from fifo_app.provision_rules import (
    ProductRuleEdit,
    ProvisionPolicyEdit,
    change_rule_schedule,
)
from fifo_app.purchase_costs import PurchaseCostInput, revise_purchase_cost
from fifo_app.refund_corrections import (
    RefundCorrection,
    RefundHistory,
    RefundRevisionRequest,
    correct_refund,
    read_refund_history,
    reverse_refund,
)
from fifo_app.refund_withdrawals import (
    RefundWithdrawalInput,
    RefundWithdrawalReview,
    finish_withdrawal_review,
)
from fifo_app.refunds import (
    RefundContext,
    RefundInput,
    RefundItem,
    RefundQueue,
    backfill_refund_allocation,
    confirm_refund,
    read_refund_context,
    read_refund_queue,
)
from fifo_app.returns import (
    ReturnConfirmation,
    ReturnInput,
    ReturnPreview,
    ReturnResult,
    confirm_return,
    preview_return,
)
from fifo_app.sale_amount_review import (
    AmountReview,
    AmountReviewInput,
    finish_amount_review,
)
from fifo_app.sale_details import DetailReview, DetailReviewResult, review_detail_change
from fifo_app.sale_inventory import record_warehouse_evidence, retain_warehouse_count
from fifo_app.sales import synchronize_order
from fifo_app.stock_changes import (
    AdjustmentInput,
    CountInput,
    Rejection,
    review_adjustment,
    submit_adjustment,
    submit_count,
)
from fifo_app.store_currency import (
    CurrencyWriteResult,
    StoreCurrencyEdit,
    update_currency,
)
from fifo_app.warehouse_policy import PolicyEdit, WarehouseKind, edit_warehouse_policy
from fifo_app.workspace import CATALOG_READ, COST_READ, INVENTORY_READ, ORDERS_READ
from fifo_app.workspace import router as workspace_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    token = os.environ.get("FIFO_API_TOKEN", "")
    if len(token) < 32 or not token.isascii() or any(char.isspace() for char in token):
        raise RuntimeError(
            "Set FIFO_API_TOKEN to a random ASCII credential of at least 32 characters"
        )
    engine = create_db_engine(database_url())
    try:
        app.state.tables = Tables(engine)
        app.state.engine = engine
        app.state.token = token.encode("ascii")
        app.state.login_name = os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev")
        app.state.login_attempts = LoginAttempts()
        yield
    finally:
        engine.dispose()


app = FastAPI(title="FIFO Inventory API", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def private_api_response(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/v1/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path.startswith("/app/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def write(request: Request, operation, payload, *, session_permission=None):
    state = request.app.state
    request_id = uuid4().hex

    def execute(connection):
        actor = request_actor(connection, request)
        if (
            session_permission
            and request.state.auth_kind == "session"
            and not has_permission(
                connection,
                state.tables,
                actor,
                session_permission,
            )
        ):
            raise BusinessError("workspace_permission_denied", 403)
        return operation(connection, state.tables, payload, actor, request_id)

    return write_transaction(state.engine, execute)


def access_write(request: Request, operation):
    state = request.app.state
    request_id = uuid4().hex

    def execute(connection):
        tables = state.tables
        entity = lock_access(connection, tables)
        actor = request_actor(connection, request)
        require_access(connection, tables, actor, write=True)
        return operation(connection, tables, actor, request_id, entity)

    return write_transaction(state.engine, execute)


@app.post("/api/v1/admin/merchant-accounts", dependencies=[Depends(authenticated)], status_code=201)
def create_merchant_account(request: Request, body: merchant_accounts.AccountInput) -> dict:
    def create(conn, tables, actor, request_id, entity):
        account = merchant_accounts.save_account(conn, tables, actor, request_id, entity, body)
        ensure_merchant_staff_roles(conn, tables)
        return account

    return access_write(request, create)


@app.put("/api/v1/admin/merchant-accounts/{account_id}", dependencies=[Depends(authenticated)])
def edit_merchant_account(request: Request, account_id: DbId, body: merchant_accounts.AccountInput) -> dict:
    return access_write(request, lambda conn, tables, actor, request_id, entity:
                        merchant_accounts.save_account(conn, tables, actor, request_id, entity, body, account_id))


@app.post("/api/v1/workspace/merchant-order-reviews/{review_id}/resolve", dependencies=[Depends(authenticated)])
def confirm_merchant_order_review(request: Request, review_id: DbId, body: merchant_reviews.ReviewInput) -> dict:
    return write(request, merchant_reviews.resolve_review, (review_id, body))


@app.post("/api/v1/admin/users", dependencies=[Depends(authenticated)], status_code=201)
def create_user(request: Request, body: NewUser) -> dict:
    return access_write(
        request,
        lambda connection, tables, actor, request_id, entity: save_user(
            connection, tables, actor, request_id, entity, body
        ),
    )


@app.put("/api/v1/admin/users/{user_id}", dependencies=[Depends(authenticated)])
def edit_user(request: Request, user_id: DbId, body: UserEdit) -> dict:
    return access_write(
        request,
        lambda connection, tables, actor, request_id, entity: save_user(
            connection, tables, actor, request_id, entity, body, user_id
        ),
    )


@app.put("/api/v1/admin/users/{user_id}/status", dependencies=[Depends(authenticated)])
def edit_user_status(request: Request, user_id: DbId, body: UserStatus) -> dict:
    return access_write(
        request,
        lambda connection, tables, actor, request_id, _: change_user_status(
            connection, tables, actor, request_id, user_id, body
        ),
    )


@app.post("/api/v1/admin/roles", dependencies=[Depends(authenticated)], status_code=201)
def create_role(request: Request, body: NewRole) -> dict:
    return access_write(
        request,
        lambda connection, tables, actor, request_id, _: save_role(
            connection, tables, actor, request_id, body
        ),
    )


@app.put("/api/v1/admin/roles/{role_id}", dependencies=[Depends(authenticated)])
def edit_role(request: Request, role_id: DbId, body: RoleEdit) -> dict:
    return access_write(
        request,
        lambda connection, tables, actor, request_id, _: save_role(
            connection, tables, actor, request_id, body, role_id
        ),
    )


@app.exception_handler(BusinessError)
async def handle_business_error(request: Request, error: BusinessError):
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    body = {"code": error.code}
    if isinstance(error, CatalogEvidenceError):
        body["line"] = error.line
    return JSONResponse(body, status_code=error.status, headers=headers)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, error: RequestValidationError):
    fields = [{"loc": issue["loc"], "type": issue["type"]} for issue in error.errors()]
    return JSONResponse({"code": "invalid_request", "fields": fields}, status_code=422)


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/inventory/opening/preview", dependencies=[Depends(authenticated)])
def preview_opening(request: Request, body: opening.OpeningInput) -> dict:
    return write(request, opening.opening, body, session_permission=RECEIPT_POST)


@app.post("/api/v1/inventory/opening/confirm", dependencies=[Depends(authenticated)])
def confirm_opening(request: Request, body: opening.OpeningInput) -> dict:
    return write(
        request, opening.confirm_opening, body, session_permission=RECEIPT_POST
    )


@app.post("/api/v1/inventory/opening/price", dependencies=[Depends(authenticated)])
def price_opening(request: Request, body: opening.OpeningPrice) -> dict:
    return write(request, opening.price_opening, body)


@app.post("/api/v1/inventory/opening/finish", dependencies=[Depends(authenticated)])
def finish_opening(request: Request) -> dict:
    return write(request, opening.finish_opening, None)


@app.post("/api/v1/inventory/receipts", dependencies=[Depends(authenticated)])
def receive(request: Request, body: ReceiptInput) -> ReceiptResult:
    return write(request, post_receipt, body, session_permission=RECEIPT_POST)


@app.post("/api/v1/inventory/catalog-receipts", dependencies=[Depends(authenticated)])
def receive_catalog_product(request: Request, body: CatalogReceiptInput) -> ReceiptResult:
    return write(request, post_catalog_receipt, body, session_permission=RECEIPT_POST)


@app.get(
    "/api/v1/inventory/batches/{batch_id}/allocation",
    dependencies=[Depends(authenticated)],
)
def batch_allocation(request: Request, batch_id: DbId) -> BatchAllocation:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_batch_allocation(
            connection, state.tables, batch_id, request_actor(connection, request)
        )


@app.put(
    "/api/v1/inventory/batches/{batch_id}/allocation",
    dependencies=[Depends(authenticated)],
)
def edit_batch_allocation(
    request: Request, batch_id: DbId, body: BatchAllocationChange
) -> BatchAllocationResult:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: change_batch_allocation(
            connection,
            tables,
            batch_id,
            command,
            actor,
            request_id,
        ),
        body,
    )


@app.put(
    "/api/v1/inventory/batches/{batch_id}/cost", dependencies=[Depends(authenticated)]
)
def edit_purchase_batch_cost(
    request: Request, batch_id: DbId, body: PurchaseCostInput
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: revise_purchase_cost(
            connection,
            tables,
            command,
            actor,
            request_id,
            batch_id,
        ),
        body,
    )


@app.post("/api/v1/inbound-charges", dependencies=[Depends(authenticated)])
def receive_inbound_charge(request: Request, body: InboundChargePost) -> dict:
    return write(request, post_inbound_charge, body)


@app.post(
    "/api/v1/inbound-charges/{charge_id}/changes", dependencies=[Depends(authenticated)]
)
def receive_inbound_charge_change(
    request: Request, charge_id: DbId, body: ChargeChangePost
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: post_charge_change(
            connection,
            tables,
            command,
            actor,
            request_id,
            charge_id,
        ),
        body,
    )


@app.post(
    "/api/v1/stock-counts", dependencies=[Depends(authenticated)], status_code=201
)
def create_stock_count(request: Request, body: CountInput) -> dict:
    return write(request, submit_count, body)


@app.post(
    "/api/v1/stock-counts/{count_id}/evidence", dependencies=[Depends(authenticated)]
)
def count_evidence(request: Request, count_id: DbId, body: CountEvidenceInput) -> dict:
    def operation(connection, tables, payload, actor, request_id):
        identifier = record_warehouse_evidence(
            connection, tables, count_id, payload, actor, request_id
        )
        return read_review(connection, tables, actor, identifier)

    return write(request, operation, body)


@app.post(
    "/api/v1/count-reviews/{review_id}/keep", dependencies=[Depends(authenticated)]
)
def keep_count(request: Request, review_id: DbId, body: KeepCountInput) -> dict:
    def operation(connection, tables, payload, actor, request_id):
        identifier = retain_warehouse_count(
            connection, tables, review_id, actor, request_id, payload
        )
        return read_review(connection, tables, actor, identifier)

    return write(request, operation, body)


@app.post(
    "/api/v1/inventory/adjustments",
    dependencies=[Depends(authenticated)],
    status_code=201,
)
def create_adjustment(request: Request, body: AdjustmentInput) -> dict:
    return write(request, submit_adjustment, body)


@app.post(
    "/api/v1/inventory/adjustments/{adjustment_id}/confirm",
    dependencies=[Depends(authenticated)],
)
def confirm_adjustment(request: Request, adjustment_id: DbId) -> dict:
    return write(
        request,
        lambda connection, tables, _, actor, request_id: review_adjustment(
            connection, tables, adjustment_id, actor, request_id
        ),
        None,
    )


@app.post(
    "/api/v1/inventory/adjustments/{adjustment_id}/reject",
    dependencies=[Depends(authenticated)],
)
def reject_adjustment(request: Request, adjustment_id: DbId, body: Rejection) -> dict:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: review_adjustment(
            connection, tables, adjustment_id, actor, request_id, payload
        ),
        body,
    )


@app.put(
    "/api/v1/admin/warehouse-policies/{kind}", dependencies=[Depends(authenticated)]
)
def update_warehouse_policy(
    request: Request, kind: WarehouseKind, body: PolicyEdit
) -> dict:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: edit_warehouse_policy(
            connection, tables, kind, payload, actor, request_id
        ),
        body,
    )


@app.put("/api/v1/admin/provision-policy", dependencies=[Depends(authenticated)])
def update_provision_policy(request: Request, body: ProvisionPolicyEdit) -> dict:
    return write(request, change_rule_schedule, body)


@app.put(
    "/api/v1/products/{product_id}/impairment-rule",
    dependencies=[Depends(authenticated)],
)
def update_product_impairment_rule(
    request: Request, product_id: DbId, body: ProductRuleEdit
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: change_rule_schedule(
            connection, tables, command, actor, request_id, product_id
        ),
        body,
    )


@app.put(
    "/api/v1/products/{product_id}/local-sku", dependencies=[Depends(authenticated)]
)
def edit_product_sku(request: Request, product_id: DbId, body: ProductSkuEdit) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: update_product_sku(
            connection, tables, command, actor, request_id, product_id
        ),
        body,
    )


@app.put("/api/v1/catalog/items/{item_id}/link", dependencies=[Depends(authenticated)])
def save_catalog_link(request: Request, item_id: DbId, body: CatalogLinkInput) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: link_catalog_product(
            connection, tables, command, actor, request_id, item_id
        ),
        body,
    )


@app.put(
    "/api/v1/catalog/items/{item_id}/order-sku", dependencies=[Depends(authenticated)]
)
def save_catalog_order_sku(
    request: Request, item_id: DbId, body: CatalogOrderSkuInput
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: (
            configure_catalog_order_sku(
                connection, tables, command, actor, request_id, item_id
            )
        ),
        body,
    )


@app.put(
    "/api/v1/catalog/items/{item_id}/link-review", dependencies=[Depends(authenticated)]
)
def save_catalog_link_review(
    request: Request, item_id: DbId, body: CatalogLinkReview
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: review_catalog_link(
            connection, tables, command, actor, request_id, item_id
        ),
        body,
    )


@app.post("/api/v1/catalog/auto-links/evidence", dependencies=[Depends(authenticated)])
def save_catalog_evidence(request: Request, body: CatalogEvidenceInput) -> dict:
    return write(request, import_catalog_evidence, body)


@app.post("/api/v1/catalog/auto-links/confirm", dependencies=[Depends(authenticated)])
def apply_auto_links(request: Request, body: CatalogAutoLinkConfirm) -> dict:
    return write(request, confirm_auto_links, body)


@app.put(
    "/api/v1/products/{product_id}/sales-sku", dependencies=[Depends(authenticated)]
)
def save_product_sales_sku(
    request: Request, product_id: DbId, body: SalesSkuInput
) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: configure_sales_sku(
            connection, tables, command, actor, request_id, product_id
        ),
        body,
    )


@app.put(
    "/api/v1/stores/{store_id}/display-alias", dependencies=[Depends(authenticated)]
)
def edit_store_alias(request: Request, store_id: DbId, body: StoreAliasEdit) -> dict:
    return write(
        request,
        lambda connection, tables, command, actor, request_id: update_store_alias(
            connection, tables, command, actor, request_id, store_id
        ),
        body,
    )


@app.post("/api/v1/inventory/returns/preview", dependencies=[Depends(authenticated)])
def proposed_return(request: Request, body: ReturnInput) -> ReturnPreview:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return preview_return(
            connection, state.tables, body, request_actor(connection, request)
        )


@app.post("/api/v1/inventory/returns/confirm", dependencies=[Depends(authenticated)])
def receive_return(request: Request, body: ReturnConfirmation) -> ReturnResult:
    return write(request, confirm_return, body)


@app.post(
    "/api/v1/inventory/cancellations/preview", dependencies=[Depends(authenticated)]
)
def proposed_cancellation(
    request: Request, body: CancellationInput
) -> CancellationPreview:
    if request.state.auth_kind != "session":
        raise BusinessError("cancel_session_required", 403)
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return preview_cancellation(
            connection, state.tables, body, request_actor(connection, request)
        )


@app.post(
    "/api/v1/inventory/cancellations/confirm", dependencies=[Depends(authenticated)]
)
def post_cancellation(
    request: Request, body: CancellationConfirmation
) -> CancellationResult:
    if request.state.auth_kind != "session":
        raise BusinessError("cancel_session_required", 403)
    return write(request, confirm_cancellation, body)


@app.post(
    "/api/v1/inventory/returns/manual/confirm", dependencies=[Depends(authenticated)]
)
def receive_manual_return(
    request: Request, body: ManualReturnInput
) -> ManualReturnResult:
    return write(request, confirm_manual_return, body)


@app.post(
    "/api/v1/inventory/returns/{adjustment_id}/attribution",
    dependencies=[Depends(authenticated)],
)
def attribute_return(
    request: Request, adjustment_id: DbId, body: ManualReturnAttribution
) -> ManualReturnResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: assign_manual_return(
            connection, tables, adjustment_id, payload, actor, request_id
        ),
        body,
    )


@app.get(
    "/api/v1/inventory/products/{product_id}/balance",
    dependencies=[Depends(authenticated)],
)
def inventory_balance(request: Request, product_id: DbId) -> InventoryBalance:
    state = request.app.state
    with state.engine.connect() as connection:
        actor = request_actor(connection, request)
        if request.state.auth_kind == "session" and not has_permission(
            connection,
            state.tables,
            actor,
            INVENTORY_READ,
        ):
            raise BusinessError("workspace_permission_denied", 403)
        return read_balance(connection, state.tables, product_id)


@app.post("/api/v1/sync/jingzhi/orders", dependencies=[Depends(authenticated)])
def sync_order(request: Request, body: OrderSnapshot) -> OrderSyncResult:
    if request.state.auth_kind != "service":
        raise BusinessError("service_credential_required", 403)
    return write(request, synchronize_order, body)


@app.get("/api/v1/sales-orders/{order_id}", dependencies=[Depends(authenticated)])
def sales_order_cost(request: Request, order_id: DbId) -> OrderCostResult:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        actor = request_actor(connection, request)
        if request.state.auth_kind == "session":
            tables = state.tables
            entity, _, _ = business_calendar(connection, tables)
            sale, store = tables["sales_order"], tables["store"]
            store_id = connection.scalar(
                select(sale.c.store_id)
                .join(
                    store,
                    store.c.id == sale.c.store_id,
                )
                .where(sale.c.id == order_id, store.c.entity_id == entity)
            )
            if store_id is None or not has_permission(
                connection, tables, actor, ORDERS_READ, store_id
            ):
                raise BusinessError("workspace_permission_denied", 403)
        detail = read_order_cost(
            connection,
            state.tables,
            order_id,
            include_product_labels=has_permission(
                connection, state.tables, actor, CATALOG_READ
            ),
        )
        if request.state.auth_kind == "session" and not has_permission(
            connection, state.tables, actor, COST_READ
        ):
            restricted = {
                "actual_cost",
                "estimated_cost",
                "total_cost",
                "cost_state",
                "cost_currency",
                "allocations",
            }
            return JSONResponse(
                detail.model_dump(
                    mode="json",
                    exclude={
                        **{key: True for key in restricted},
                        "components": {"__all__": restricted},
                    },
                )
            )
        return detail


@app.post(
    "/api/v1/sales-orders/{order_id}/detail-changes/{revision}/review",
    dependencies=[Depends(authenticated)],
)
def sale_detail_review(
    request: Request,
    order_id: DbId,
    revision: Annotated[int, PathParam(gt=0, le=MAX_QUANTITY)],
    body: DetailReview,
) -> DetailReviewResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: review_detail_change(
            connection, tables, order_id, revision, payload, actor, request_id
        ),
        body,
    )


@app.post(
    "/api/v1/sales-orders/{order_id}/payment-time-changes/{revision}/review",
    dependencies=[Depends(authenticated)],
)
def payment_time_review(
    request: Request,
    order_id: DbId,
    revision: Annotated[int, PathParam(gt=0, le=MAX_QUANTITY)],
    body: PaymentReviewInput,
) -> PaymentReviewResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: review_payment_change(
            connection, tables, order_id, revision, payload, actor, request_id
        ),
        body,
    )


@app.get("/api/v1/sales-orders", dependencies=[Depends(authenticated)])
def refund_queue(
    request: Request,
    store_id: DbId,
    refund_review_state: Literal["pending", "confirmed"] = "pending",
    after_id: Annotated[int, Query(ge=0, le=MAX_ID)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> RefundQueue:
    state = request.app.state
    with state.engine.connect() as connection:
        return read_refund_queue(
            connection,
            state.tables,
            request_actor(connection, request),
            store_id,
            refund_review_state,
            after_id,
            limit,
        )


@app.get(
    "/api/v1/sales-orders/{order_id}/refunds", dependencies=[Depends(authenticated)]
)
def order_refunds(request: Request, order_id: DbId) -> RefundContext:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_refund_context(
            connection, state.tables, request_actor(connection, request), order_id
        )


@app.post(
    "/api/v1/sales-orders/{order_id}/refunds", dependencies=[Depends(authenticated)]
)
def post_refund(request: Request, order_id: DbId, body: RefundInput) -> RefundItem:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: confirm_refund(
            connection, tables, order_id, payload, actor, request_id
        ),
        body,
    )


@app.post(
    "/api/v1/sales-orders/{order_id}/refunds/{refund_id}/allocations",
    dependencies=[Depends(authenticated)],
)
def allocate_existing_refund(
    request: Request, order_id: DbId, refund_id: DbId
) -> RefundItem:
    return write(
        request,
        lambda connection, tables, _, actor, request_id: backfill_refund_allocation(
            connection, tables, order_id, refund_id, actor, request_id
        ),
        None,
    )


@app.put(
    "/api/v1/sales-orders/{order_id}/refunds/{refund_id}",
    dependencies=[Depends(authenticated)],
)
def edit_refund(
    request: Request, order_id: DbId, refund_id: DbId, body: RefundCorrection
) -> RefundItem:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: correct_refund(
            connection, tables, order_id, refund_id, payload, actor, request_id
        ),
        body,
    )


@app.get(
    "/api/v1/sales-orders/{order_id}/refunds/{refund_id}/versions",
    dependencies=[Depends(authenticated)],
)
def refund_versions(
    request: Request,
    order_id: DbId,
    refund_id: DbId,
    before_revision: Annotated[int, Query(ge=0, le=MAX_QUANTITY)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RefundHistory:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_refund_history(
            connection,
            state.tables,
            request_actor(connection, request),
            order_id,
            refund_id,
            before_revision,
            limit,
        )


@app.post(
    "/api/v1/sales-orders/{order_id}/refunds/{refund_id}/reversal",
    dependencies=[Depends(authenticated)],
)
def post_refund_reversal(
    request: Request, order_id: DbId, refund_id: DbId, body: RefundRevisionRequest
) -> RefundItem:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: reverse_refund(
            connection, tables, order_id, refund_id, payload, actor, request_id
        ),
        body,
    )


@app.post(
    "/api/v1/sales-orders/{order_id}/refund-withdrawals/{revision}/review",
    dependencies=[Depends(authenticated)],
)
def review_refund_withdrawal(
    request: Request,
    order_id: DbId,
    revision: Annotated[int, PathParam(ge=1, le=MAX_QUANTITY)],
    body: RefundWithdrawalInput,
) -> RefundWithdrawalReview:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: finish_withdrawal_review(
            connection, tables, order_id, revision, payload, actor, request_id
        ),
        body,
    )


@app.post(
    "/api/v1/sales-orders/{order_id}/amount-refund-reviews/{revision}/review",
    dependencies=[Depends(authenticated)],
)
def review_sale_amount_conflict(
    request: Request,
    order_id: DbId,
    revision: Annotated[int, PathParam(ge=1, le=MAX_QUANTITY)],
    body: AmountReviewInput,
) -> AmountReview:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: finish_amount_review(
            connection, tables, order_id, revision, payload, actor, request_id
        ),
        body,
    )


@app.get("/api/v1/stores/{store_id}/expenses", dependencies=[Depends(authenticated)])
def store_expenses(request: Request, store_id: DbId, month: Month) -> StoreExpenses:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_store_expenses(
            connection,
            state.tables,
            request_actor(connection, request),
            store_id,
            month,
        )


@app.put(
    "/api/v1/stores/{store_id}/expenses/{month}/{category}",
    dependencies=[Depends(authenticated)],
)
def change_store_expense(
    request: Request,
    store_id: DbId,
    month: Month,
    category: ExpenseCategory,
    body: ExpenseEdit,
) -> ExpenseWriteResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: update_store_expense(
            connection, tables, actor, request_id, store_id, month, category, payload
        ),
        body,
    )


@app.put("/api/v1/stores/{store_id}/currency", dependencies=[Depends(authenticated)])
def change_store_currency(
    request: Request, store_id: DbId, body: StoreCurrencyEdit
) -> CurrencyWriteResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: update_currency(
            connection, tables, actor, request_id, store_id, payload
        ),
        body,
    )


@app.put(
    "/api/v1/stores/{store_id}/report-rates/{month}/{currency}",
    dependencies=[Depends(authenticated)],
)
def edit_report_rate(
    request: Request, store_id: DbId, month: Month, currency: Currency, body: FxEdit
) -> FxWriteResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: update_rate(
            connection,
            tables,
            actor,
            request_id,
            store_id,
            month_start(month),
            currency,
            payload,
        ),
        body,
    )


@app.get("/api/v1/reports/store-profit-loss", dependencies=[Depends(authenticated)])
def store_profit_loss(
    request: Request, store_id: DbId, month: Month
) -> StoreProfitLoss:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_profit_loss(
            connection,
            state.tables,
            request_actor(connection, request),
            store_id,
            month,
        )


@app.post(
    "/api/v1/reports/store-profit-loss/confirmation",
    dependencies=[Depends(authenticated)],
)
def confirm_store_profit_loss(
    request: Request, store_id: DbId, month: Month, body: ReportConfirmationInput
) -> ConfirmationResult:
    return write(
        request,
        lambda connection, tables, payload, actor, request_id: confirm_report(
            connection, tables, actor, request_id, store_id, month, payload
        ),
        body,
    )


@app.get("/api/v1/reports/product-margin", dependencies=[Depends(authenticated)])
def product_margin(
    request: Request,
    store_id: DbId,
    month: Month,
    after_product_id: Annotated[int, Query(ge=0, le=MAX_ID)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ProductMarginReport:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_product_margin(
            connection,
            state.tables,
            request_actor(connection, request),
            store_id,
            month,
            after_product_id,
            limit,
        )


@app.get("/api/v1/reports/impairment", dependencies=[Depends(authenticated)])
def impairment_report(
    request: Request,
    month: Month,
    scope: ReportScope = "all",
    store_id: DbId | None = None,
    product_id: DbId | None = None,
    search: Annotated[str, Query(max_length=128)] = "",
    after_id: Annotated[int, Query(ge=0, le=MAX_ID)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    by_batch: bool = False,
    valuations: bool = False,
) -> ImpairmentReport:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        actor = request_actor(connection, request)
        report = read_impairment(
            connection,
            state.tables,
            actor,
            month,
            scope,
            store_id,
            product_id,
            search.strip(),
            after_id,
            limit,
            by_batch=by_batch,
        )
        if valuations:
            include_impairment_stock_values(
                connection, state.tables, actor, report, store_id, by_batch=by_batch or product_id is not None
            )
        return report


@app.get("/api/v1/reports/unattributed-returns", dependencies=[Depends(authenticated)])
def unattributed_returns(
    request: Request,
    month: Month,
    after_adjustment_id: Annotated[int, Query(ge=0, le=MAX_ID)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> UnattributedReturnReport:
    state = request.app.state
    with state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection:
        return read_unattributed_returns(
            connection,
            state.tables,
            request_actor(connection, request),
            month,
            after_adjustment_id,
            limit,
        )


app.include_router(auth_router)
app.include_router(workspace_router, dependencies=[Depends(authenticated)])

WEB_DIRECTORY = Path(__file__).with_name("web")


def workspace_assets_path(directory: Path) -> str:
    digest = sha256()
    for asset in sorted(directory.rglob("*")):
        if asset.is_file() and asset.suffix in {".css", ".js", ".svg"}:
            digest.update(asset.relative_to(directory).as_posix().encode("utf-8"))
            digest.update(asset.read_bytes())
    return f"/app/assets/{digest.hexdigest()[:16]}"


WORKSPACE_ASSETS = workspace_assets_path(WEB_DIRECTORY)


@app.get("/app/", include_in_schema=False)
@app.get("/app/index.html", include_in_schema=False)
def workspace_document() -> HTMLResponse:
    html = (WEB_DIRECTORY / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace('"./workspace.', f'"{WORKSPACE_ASSETS}/workspace.'))


app.mount(
    WORKSPACE_ASSETS, StaticFiles(directory=WEB_DIRECTORY), name="workspace-assets"
)
app.mount(
    "/app",
    StaticFiles(directory=WEB_DIRECTORY, html=True),
    name="workspace-ui",
)


@app.get("/", include_in_schema=False)
def workspace_home() -> RedirectResponse:
    return RedirectResponse("/app/")
