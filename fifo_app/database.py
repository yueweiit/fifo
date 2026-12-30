import os

from sqlalchemy import MetaData, Table, create_engine
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import ArgumentError, NoSuchTableError


def database_url() -> URL:
    value = os.environ.get("FIFO_DATABASE_URL")
    if not value:
        raise RuntimeError("Set FIFO_DATABASE_URL before starting the API or Alembic")
    try:
        url = make_url(value)
    except ArgumentError:
        raise RuntimeError("FIFO_DATABASE_URL is not a valid SQLAlchemy URL") from None
    if url.drivername != "mysql+pymysql" or not url.database:
        raise RuntimeError(
            "FIFO_DATABASE_URL must specify mysql+pymysql and a database"
        )
    return url


def create_db_engine(url: URL) -> Engine:
    return create_engine(
        url,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        pool_recycle=1800,
        hide_parameters=True,
        connect_args={"charset": "utf8mb4"},
    )


class Tables:
    def __init__(self, engine: Engine) -> None:
        metadata = MetaData()
        names = (
            "app_user",
            "auth_identity",
            "auth_session",
            "business_settings",
            "store",
            "store_currency_revision",
            "store_fx_revision",
            "source_account",
            "merchant_account",
            "merchant_shop",
            "merchant_shop_identity",
            "merchant_user",
            "merchant_store_grant",
            "merchant_order",
            "merchant_order_source",
            "merchant_order_review",
            "merchant_refund_item",
            "sync_checkpoint",
            "sync_run",
            "sync_issue",
            "catalog_item",
            "catalog_link",
            "catalog_origin_evidence",
            "catalog_order_sku",
            "product",
            "opening_stock",
            "sku_rule",
            "sku_component",
            "product_rule",
            "provision_policy",
            "inventory_batch",
            "inbound_charge",
            "inbound_charge_line",
            "cost_revision",
            "cost_revision_line",
            "stock_movement",
            "sales_order",
            "sales_order_revision",
            "sales_refund",
            "sales_refund_revision",
            "refund_allocation",
            "sales_order_line",
            "sales_component",
            "fifo_revision",
            "stock_shortage",
            "sale_cost_detail",
            "issue_part",
            "stock_count",
            "count_review",
            "count_review_evidence",
            "warehouse_policy",
            "inventory_adjustment",
            "inventory_adjustment_line",
            "return_source",
            "cancel_source",
            "batch_allocation",
            "batch_allocation_store",
            "provision_movement",
            "provision_share",
            "provision_checkpoint",
            "stock_balance",
            "open_shortage",
            "audit_log",
            "role",
            "permission",
            "role_permission",
            "user_role",
            "user_role_store",
            "oa_expense_pull",
            "oa_expense_row",
            "oa_store_mapping",
            "oa_expense_share",
            "store_expense_input",
            "report_period",
            "report_refresh",
            "report_revision",
            "report_snapshot",
            "report_confirmation",
        )
        self.metadata = metadata
        with engine.connect() as connection:
            try:
                for name in names:
                    Table(name, metadata, autoload_with=connection, resolve_fks=False)
            except NoSuchTableError:
                raise RuntimeError(
                    "Apply Alembic migrations before starting the API"
                ) from None
        if (
            "cost_amount" not in metadata.tables["sale_cost_detail"].c
            or "quality" not in metadata.tables["oa_expense_pull"].c
            or metadata.tables["return_source"].c.reversed_cost.type.precision != 30
            or metadata.tables["provision_movement"].c.amount.type.precision != 30
            or not metadata.tables["provision_movement"].c.policy_revision.nullable
            or "provision_layers" not in metadata.tables["cancel_source"].c
            or "superseded_by_allocation_id" not in metadata.tables["provision_share"].c
            or "remaining_cost" not in metadata.tables["inventory_batch"].c
            or "change_context" not in metadata.tables["cost_revision_line"].c
            or "charge_context" not in metadata.tables["cost_revision"].c
            or "preview_version" not in metadata.tables["report_confirmation"].c
            or metadata.tables["inbound_charge_line"].c.basis_value.type.precision != 32
            or "proposal" not in metadata.tables["inventory_adjustment"].c
            or "review_context" not in metadata.tables["count_review"].c
            or "correction_reason" not in metadata.tables["sales_refund_revision"].c
            or "source_refund_state" not in metadata.tables["sales_order"].c
            or "refund_review_context" not in metadata.tables["sales_order_revision"].c
            or "system_admin" not in metadata.tables["role"].c
            or "display_alias" not in metadata.tables["store"].c
            or "require_opening" not in metadata.tables["business_settings"].c
            or "refund_basis" not in metadata.tables["merchant_order"].c
            or "catalog_auto_link" not in metadata.tables["business_settings"].c
            or "match_conflict_details" not in metadata.tables["catalog_item"].c
            or "source_identity" not in metadata.tables["catalog_item"].c
            or "code_ambiguous" not in metadata.tables["catalog_item"].c
            or "review_context" not in metadata.tables["catalog_link"].c
        ):
            raise RuntimeError("Apply Alembic migrations before starting the API")

    def __getitem__(self, name: str) -> Table:
        return self.metadata.tables[name]
