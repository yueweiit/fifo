from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal

from fifo_app.contracts import MONEY_STEP

CENT = Decimal("0.01")


def amount_step(amount: Decimal) -> Decimal:
    return CENT if amount == amount.quantize(CENT) else MONEY_STEP


def apportion[K](
    amount: Decimal, weights: dict[K, int], step: Decimal
) -> dict[K, Decimal]:
    """Spread the exact total by weight, using stable keys to break remainder ties."""
    if not weights:
        return {}
    ticks = int(amount / step)
    total_weight = sum(weights.values())
    ratios = {
        key: divmod(ticks * weight, total_weight) for key, weight in weights.items()
    }
    return distribute_remainders(ratios, ticks, step)


def equal_provision_shares(amount: Decimal, stores) -> dict[int, Decimal]:
    shares = apportion(abs(amount), dict.fromkeys(stores, 1), MONEY_STEP)
    return {shop: -value for shop, value in shares.items()} if amount < 0 else shares


def round_shares[K](
    shares: dict[K, Decimal], total: Decimal, step: Decimal
) -> dict[K, Decimal]:
    """Round exact shares to the already rounded transaction total."""
    ratios = {key: divmod(value, step) for key, value in shares.items()}
    return distribute_remainders(ratios, int(total / step), step)


def distribute_remainders[K](
    ratios: Mapping[K, tuple[int | Decimal, int | Decimal]], ticks: int, step: Decimal
) -> dict[K, Decimal]:
    leftover = ticks - int(sum(whole for whole, _ in ratios.values()))
    extras = set(sorted(ratios, key=lambda key: (-ratios[key][1], key))[:leftover])
    return {key: (whole + (key in extras)) * step for key, (whole, _) in ratios.items()}


def product_units(components) -> dict[int, int]:
    units: dict[int, int] = defaultdict(int)
    for part in components:
        units[part.product_id] += part.units
    return dict(units)


def apportion_order_components(amount: Decimal, components) -> dict[int, Decimal]:
    """Close rounding at product level, then within its source lines."""
    step = amount_step(amount)
    by_product = apportion(amount, product_units(components), step)
    lines = defaultdict(dict)
    for part in components:
        lines[part.product_id][part.source_line_key, part.id] = part.units
    return {
        key[1]: share
        for product, weights in lines.items()
        for key, share in apportion(by_product[product], weights, step).items()
    }
