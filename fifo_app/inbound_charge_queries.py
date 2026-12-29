"""Read the current revision and active batch allocation of shared inbound fees."""

from decimal import Decimal

from sqlalchemy import Numeric, String, and_, case, cast, func, or_, select

SOURCE_TYPE = "shared_inbound"
CHARGE_REVISION_CATEGORY = "inbound_charge"
CHARGE_CORRECTION_CATEGORY = "inbound_charge_correction"
CHARGE_REVERSAL_CATEGORY = "inbound_charge_reversal"
CHARGE_STATES = {
    CHARGE_REVISION_CATEGORY: "posted",
    CHARGE_CORRECTION_CATEGORY: "corrected",
    CHARGE_REVERSAL_CATEGORY: "reversed",
}
CHARGE_REVISION_CATEGORIES = tuple(CHARGE_STATES)
CHARGE_COST_FIELDS = {"shipping": "shipping_cost", "other": "other_cost"}


def shared_charge_query(tables):
    charge = tables["inbound_charge"]
    return select(charge).where(charge.c.source_type == SOURCE_TYPE)


def charge_list_query(tables, batch_id=None):
    charge, revision = tables["inbound_charge"], tables["cost_revision"]
    candidate = revision.alias("charge_history")
    latest = (
        select(candidate.c.id)
        .where(
            candidate.c.charge_id == charge.c.id,
            candidate.c.category.in_(CHARGE_REVISION_CATEGORIES),
        )
        .order_by(candidate.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    posted = revision.c.category == CHARGE_REVISION_CATEGORY
    query = (
        shared_charge_query(tables)
        .join_from(charge, revision, revision.c.id == latest)
        .with_only_columns(
            charge.c.id,
            charge.c.source_ref,
            charge.c.document_date,
            charge.c.category,
            charge.c.currency,
            case(
                (posted, cast(charge.c.amount, String)),
                else_=revision.c.charge_context["amount"].as_string(),
            ).label("amount"),
            case(
                (posted, charge.c.allocation_basis),
                else_=revision.c.charge_context["allocation_basis"].as_string(),
            ).label("allocation_basis"),
            case(CHARGE_STATES, value=revision.c.category).label("state"),
        )
    )
    if batch_id is None:
        return query

    original = tables["inbound_charge_line"]
    line = tables["cost_revision_line"]
    revised = line.c.change_context["charge_allocation"]
    return (
        query.join_from(
            revision,
            line,
            and_(line.c.revision_id == revision.c.id, line.c.batch_id == batch_id),
        )
        .outerjoin_from(
            charge,
            original,
            and_(original.c.charge_id == charge.c.id, original.c.batch_id == batch_id),
        )
        .where(
            or_(
                and_(posted, original.c.batch_id.is_not(None)),
                and_(~posted, revised["included"].as_boolean().is_(True)),
            )
        )
        .add_columns(
            case(
                (posted, cast(original.c.allocated_amount, String)),
                else_=revised["allocated_amount"].as_string(),
            ).label("allocated_amount")
        )
    )


def batch_allocated_fees(connection, tables, batch_id):
    allocations = charge_list_query(tables, batch_id).subquery()
    totals = dict(
        connection.execute(
            select(
                allocations.c.category,
                func.sum(cast(allocations.c.allocated_amount, Numeric(20, 6))),
            ).group_by(allocations.c.category)
        ).all()
    )
    return {
        field: totals.get(category, Decimal(0))
        for category, field in CHARGE_COST_FIELDS.items()
    }
