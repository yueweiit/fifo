"""Track provisional opening costs along the same links as cost replay."""

from sqlalchemy import case, select


def pending_batches(conn, tables, products=None):
    opening = tables["opening_stock"]
    if products is not None and not products:
        return set()
    query = select(opening.c.product_id, opening.c.batch_id).where(
        opening.c.batch_id.is_not(None), opening.c.unit_cost.is_(None)
    )
    if products is not None:
        query = query.where(opening.c.product_id.in_(products))
    sources = dict(conn.execute(query).tuples().all())
    products = set(sources)
    pending = set(sources.values())
    if not pending:
        return pending
    line, adjustment, returned = (
        tables[key]
        for key in (
            "inventory_adjustment_line",
            "inventory_adjustment",
            "return_source",
        )
    )
    gains = (
        select(line.c.source_batch_id, line.c.batch_id)
        .join(adjustment, adjustment.c.id == line.c.adjustment_id)
        .where(
            line.c.product_id.in_(products),
            line.c.qty_delta > 0,
            line.c.source_batch_id.is_not(None),
            adjustment.c.kind.in_(("adjustment_in", "count_delta")),
        )
    )
    returns = select(returned.c.origin_batch_id, returned.c.batch_id).where(
        returned.c.product_id.in_(products), returned.c.issue_part_id.is_not(None)
    )
    children = {}
    for source, batch in conn.execute(gains.union_all(returns)):
        if batch:
            children.setdefault(source, set()).add(batch)
    queue = list(pending)
    while queue:
        for batch in children.get(queue.pop(), ()):
            if batch not in pending:
                pending.add(batch)
                queue.append(batch)
    return pending


def settle_opening_estimates(conn, tables, product_id, prices):
    """Settle placeholders in active shortages. Leave regular estimates frozen."""
    pending = pending_batches(conn, tables, {product_id})
    prices = {batch: price for batch, price in prices.items() if batch in pending}
    if not prices:
        return []
    shortage, part, sale = (
        tables[key] for key in ("stock_shortage", "sales_component", "sales_order")
    )
    basis = (
        shortage.c.product_id == product_id,
        shortage.c.valid_to_rev.is_(None),
        shortage.c.estimate_batch_id.in_(list(prices)),
    )
    periods = conn.execute(
        select(sale.c.paid_at, sale.c.store_id)
        .select_from(
            shortage.join(part, part.c.id == shortage.c.component_id)
            .join(sale, sale.c.id == part.c.order_id)
        )
        .where(*basis, sale.c.stock_revision_no == part.c.revision_no)
        .distinct()
    ).all()
    conn.execute(
        shortage.update().where(*basis).values(
            estimate_unit_cost=case(prices, value=shortage.c.estimate_batch_id)
        )
    )
    return periods
