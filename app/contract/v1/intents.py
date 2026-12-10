"""Per-intent `fields` models. One utterance = one mutation in v1.

Every field is optional so that a partial extraction can still be returned; anything
the intent needs but the user did not say is listed in ``missingFields`` instead.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self, Union

from pydantic import Field, model_validator
from pydantic.alias_generators import to_camel

from app.contract.v1.common import (
    Amount,
    ContractModel,
    DateExpr,
    Intent,
    LineItem,
    Mention,
    OrderReference,
    Quantity,
    ReferenceText,
    Unit,
)

Items = list[LineItem]
MAX_ITEMS = 50


# ---------------------------------------------------------------- orders / dispatch (P04)


class CreateOrderFields(ContractModel):
    customer_mention: Mention | None = None
    godown_mention: Mention | None = None
    items: Items = Field(default_factory=list, max_length=MAX_ITEMS)
    requested_date: DateExpr | None = None
    promised_date: DateExpr | None = None


class OrderChangeOp(StrEnum):
    ADD_ITEM = "ADD_ITEM"
    REMOVE_ITEM = "REMOVE_ITEM"
    CHANGE_QUANTITY = "CHANGE_QUANTITY"
    CHANGE_REQUESTED_DATE = "CHANGE_REQUESTED_DATE"
    CHANGE_PROMISED_DATE = "CHANGE_PROMISED_DATE"


_ITEM_OPS = {OrderChangeOp.ADD_ITEM, OrderChangeOp.REMOVE_ITEM, OrderChangeOp.CHANGE_QUANTITY}


class OrderChange(ContractModel):
    op: OrderChangeOp
    product_mention: Mention | None = None
    quantity: Quantity | None = None
    unit: Unit | None = None
    date: DateExpr | None = None

    @model_validator(mode="after")
    def _fields_match_op(self) -> Self:
        if self.op in _ITEM_OPS:
            if self.date is not None:
                raise ValueError(f"{self.op} cannot carry a date")
            if self.op is OrderChangeOp.REMOVE_ITEM and (self.quantity is not None or self.unit is not None):
                raise ValueError("REMOVE_ITEM cannot carry quantity or unit")
        elif any(v is not None for v in (self.product_mention, self.quantity, self.unit)):
            raise ValueError(f"{self.op} can only carry a date")
        return self


class ModifyOrderFields(ContractModel):
    order_reference: OrderReference | None = None
    changes: list[OrderChange] = Field(default_factory=list, max_length=MAX_ITEMS)


class CreateDispatchFields(ContractModel):
    customer_mention: Mention | None = None
    godown_mention: Mention | None = None
    order_reference: OrderReference | None = None
    items: Items = Field(default_factory=list, max_length=MAX_ITEMS)
    dispatch_date: DateExpr | None = None


class MarkOrderCompleteFields(ContractModel):
    order_reference: OrderReference | None = None


# ---------------------------------------------------------------- payments (P05)


class RecordCashReceiptFields(ContractModel):
    customer_mention: Mention | None = None
    amount: Amount | None = None
    currency: Literal["INR"] = "INR"
    method: Literal["CASH"] = "CASH"
    received_date: DateExpr | None = None


class ClaimMethod(StrEnum):
    UPI = "UPI"
    BANK_TRANSFER = "BANK_TRANSFER"
    OTHER = "OTHER"


class SubmitPaymentClaimFields(ContractModel):
    """The customer *says* they paid electronically. Never a verified payment."""

    customer_mention: Mention | None = None
    amount: Amount | None = None
    currency: Literal["INR"] = "INR"
    method: ClaimMethod | None = None
    reference_mention: ReferenceText | None = Field(default=None, description="UTR / transaction ref as spoken.")
    claimed_date: DateExpr | None = None


class RecordChequeFields(ContractModel):
    customer_mention: Mention | None = None
    amount: Amount | None = None
    currency: Literal["INR"] = "INR"
    cheque_number_mention: ReferenceText | None = None
    bank_mention: Mention | None = None
    cheque_date: DateExpr | None = None


class AllocateVerifiedCreditFields(ContractModel):
    customer_mention: Mention | None = None
    amount: Amount | None = None
    currency: Literal["INR"] = "INR"
    invoice_mention: ReferenceText | None = None
    payment_reference_mention: ReferenceText | None = None


class QueryOutstandingFields(ContractModel):
    customer_mention: Mention | None = None


# ---------------------------------------------------------------- inventory / queries (P06)


class RecordStockInwardFields(ContractModel):
    godown_mention: Mention | None = None
    supplier_mention: Mention | None = None
    items: Items = Field(default_factory=list, max_length=MAX_ITEMS)
    received_date: DateExpr | None = None


class RecordReturnFields(ContractModel):
    customer_mention: Mention | None = None
    godown_mention: Mention | None = None
    dispatch_reference_mention: ReferenceText | None = None
    items: Items = Field(default_factory=list, max_length=MAX_ITEMS)
    return_date: DateExpr | None = None


class QueryStockBalanceFields(ContractModel):
    product_mention: Mention | None = None
    godown_mention: Mention | None = None


class QueryOrderStatusFields(ContractModel):
    order_reference: OrderReference | None = None


FIELDS_BY_INTENT: dict[Intent, type[ContractModel]] = {
    Intent.CREATE_ORDER: CreateOrderFields,
    Intent.MODIFY_ORDER: ModifyOrderFields,
    Intent.CREATE_DISPATCH: CreateDispatchFields,
    Intent.MARK_ORDER_COMPLETE: MarkOrderCompleteFields,
    Intent.RECORD_CASH_RECEIPT: RecordCashReceiptFields,
    Intent.SUBMIT_PAYMENT_CLAIM: SubmitPaymentClaimFields,
    Intent.RECORD_CHEQUE: RecordChequeFields,
    Intent.ALLOCATE_VERIFIED_CREDIT: AllocateVerifiedCreditFields,
    Intent.QUERY_OUTSTANDING: QueryOutstandingFields,
    Intent.RECORD_STOCK_INWARD: RecordStockInwardFields,
    Intent.RECORD_RETURN: RecordReturnFields,
    Intent.QUERY_STOCK_BALANCE: QueryStockBalanceFields,
    Intent.QUERY_ORDER_STATUS: QueryOrderStatusFields,
}

assert set(FIELDS_BY_INTENT) == set(Intent), "every intent needs a fields model"

IntentFields = Union[  # noqa: UP007 - explicit Union keeps the OpenAPI oneOf readable
    CreateOrderFields,
    ModifyOrderFields,
    CreateDispatchFields,
    MarkOrderCompleteFields,
    RecordCashReceiptFields,
    SubmitPaymentClaimFields,
    RecordChequeFields,
    AllocateVerifiedCreditFields,
    QueryOutstandingFields,
    RecordStockInwardFields,
    RecordReturnFields,
    QueryStockBalanceFields,
    QueryOrderStatusFields,
]


def top_level_field_names(intent: Intent) -> frozenset[str]:
    """camelCase names allowed as the first segment of a FieldPath for this intent."""
    return frozenset(to_camel(name) for name in FIELDS_BY_INTENT[intent].model_fields)
