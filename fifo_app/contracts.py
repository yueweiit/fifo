from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

MAX_QUANTITY = 2_147_483_647
MAX_ID = 18_446_744_073_709_551_615
MONEY_STEP = Decimal("0.000001")
MAX_UNIT_COST = Decimal("99999999999999.999999")


def exact_decimal(value: object) -> object:
    if isinstance(value, str | Decimal) or type(value) is int:
        return value
    raise ValueError("Use a decimal string for amounts")


def id_input(value: object) -> object:
    if isinstance(value, str) or type(value) is int:
        return value
    raise ValueError("Use an integer identifier")


DbId = Annotated[
    int,
    BeforeValidator(id_input, json_schema_input_type=str | int),
    Field(gt=0, le=MAX_ID),
]
Quantity = Annotated[int, Field(gt=0, le=MAX_QUANTITY, strict=True)]
Money = Annotated[
    Decimal,
    BeforeValidator(exact_decimal, json_schema_input_type=str | int),
    Field(ge=0, max_digits=20, decimal_places=6, allow_inf_nan=False),
]
BatchNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]
ExternalKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
Sku = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class ReceiptFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_no: BatchNumber
    received_at: AwareDatetime
    quantity: Quantity
    purchase_price: Money
    shipping_cost: Money = Decimal(0)
    other_cost: Money = Decimal(0)
    currency: Literal["CNY"] = "CNY"
    impairment_store_ids: list[DbId] | None = None


class ReceiptInput(ReceiptFields):
    product_id: DbId


class CatalogReceiptInput(ReceiptFields):
    catalog_item_id: DbId
    expected_link_id: DbId | None = None
    existing_product_id: DbId | None = None
    confirm_new: bool = False

    @model_validator(mode="after")
    def check_product_choice(self) -> "CatalogReceiptInput":
        if self.existing_product_id is not None and self.confirm_new:
            raise ValueError("Select an existing product or confirm a new product")
        return self


class OrderLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_line_key: ExternalKey
    sales_sku: Sku | None = None
    packs: Quantity
    line_type: Literal["physical", "service"] = "physical"


class OrderSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_account_id: DbId
    external_order_no: ExternalKey
    store_id: DbId
    paid_at: AwareDatetime | None = None
    refund_state: Literal["none", "refunded", "unknown"]
    order_price: Money | None = None
    lines: list[OrderLineInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_line_keys(self) -> "OrderSnapshot":
        if len({line.source_line_key for line in self.lines}) != len(self.lines):
            raise ValueError("Each source line key must be unique")
        return self


class ReceiptResult(BaseModel):
    batch_id: str
    batch_no: str
    product_id: str
    quantity: int
    remaining_qty: int
    unit_cost: Decimal
    total_cost: Decimal
    currency: str
    duplicate: bool


class OrderSyncResult(BaseModel):
    order_id: str
    outcome: Literal["posted", "pending", "duplicate", "review"]
    stock_state: str
    refund_review_state: str
    reason_code: str | None


class CostAllocation(BaseModel):
    batch_id: str
    batch_no: str
    quantity: int
    unit_cost: Decimal | None
    cost_amount: Decimal | None
    matched_at: datetime
    from_shortage: bool


class ComponentCost(BaseModel):
    component_id: str
    product_id: str
    product_name: str | None = None
    local_sku: str | None = None
    source_line_key: str
    component_role: str
    quantity: int
    actual_cost: Decimal | None
    estimated_cost: Decimal | None
    total_cost: Decimal | None
    unmatched_qty: int
    cost_state: Literal["actual", "estimated", "pending"]
    allocations: list[CostAllocation]


class OrderSourceLine(BaseModel):
    source_line_key: str
    sales_sku: str | None
    packs: int | None


class OrderCostResult(BaseModel):
    order_id: str
    logistics_at: datetime | None = None
    merchant_status: str | None = None
    merchant_attention: str | None = None
    store_id: str | None = None
    external_order_no: str
    stock_state: str
    refund_review_state: str
    paid_at: datetime | None
    order_amount: Decimal | None
    order_currency: str | None
    cost_currency: str = "CNY"
    actual_cost: Decimal | None
    estimated_cost: Decimal | None
    total_cost: Decimal | None
    unmatched_qty: int
    cost_state: Literal["actual", "estimated", "pending"]
    components: list[ComponentCost]
    reason_code: str | None = None
    source_lines: list[OrderSourceLine] = Field(default_factory=list)


class InventoryBalance(BaseModel):
    product_id: str
    book_qty: int
    batch_remaining_qty: int
    unmatched_qty: int
    difference_qty: int
