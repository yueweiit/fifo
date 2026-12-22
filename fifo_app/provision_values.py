"""Per-unit provision balances and exact booked amounts for FIFO layers."""

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from fifo_app.allocations import round_shares
from fifo_app.contracts import MONEY_STEP
from fifo_app.costs import ZERO
from fifo_app.fifo import prorated_cost


@dataclass(frozen=True)
class ProvisionLayer:
    quantity: int
    unit_cost: Decimal
    unit_provision: Decimal
    booked: Decimal

    def serialized(self):
        return [
            self.quantity,
            str(self.unit_cost),
            str(self.unit_provision),
            str(self.booked),
        ]

    def split(self, count: int):
        booked = prorated_cost(self.booked, count, self.quantity)
        return replace(self, quantity=count, booked=booked), replace(
            self,
            quantity=self.quantity - count,
            booked=self.booked - booked,
        )

    def accrue(self, rate, cap):
        change = min(
            self.unit_cost * rate, max(ZERO, self.unit_cost * cap - self.unit_provision)
        )
        if not change:
            return self
        provision = self.unit_provision + change
        booked = (provision * self.quantity).quantize(
            MONEY_STEP, rounding=ROUND_HALF_UP
        )
        return replace(self, unit_provision=provision, booked=max(self.booked, booked))


def unpack_layers(rows):
    return [
        ProvisionLayer(qty, Decimal(cost), Decimal(provision), Decimal(amount))
        for qty, cost, provision, amount in rows
    ]


def provision_layers(quantity, total_cost, total_provision, groups=None):
    unit_cost = total_cost / quantity
    groups = groups or [(quantity, total_provision / quantity)]
    amounts = round_shares(
        {index: count * balance for index, (count, balance) in enumerate(groups)},
        total_provision,
        MONEY_STEP,
    )
    return [
        ProvisionLayer(count, unit_cost, balance, amounts[index])
        for index, (count, balance) in enumerate(groups)
    ]
