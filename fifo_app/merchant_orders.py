"""Normalize shop snapshots, serialize by shop/order and count verified refund units."""

import os
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.mysql import insert

from fifo_app.contracts import MAX_QUANTITY, OrderLineInput, OrderSnapshot
from fifo_app.jingzhi_client import (
    JingzhiError,
    content_fingerprint,
    identifier,
    positive_integer,
    source_amount,
    source_time,
)
from fifo_app.operations import (
    as_database_time,
    audit,
    business_calendar,
    utc_now,
)
from fifo_app.sale_amounts import apply_pending_currency
from fifo_app.sale_inventory import current_sku_rules
from fifo_app.sales import SourceEvidence, snapshot_hash, synchronize_order


class ShopOrderConflict(JingzhiError):
    def __init__(self, code, store_id):
        super().__init__(code)
        self.store_id = store_id


def timestamp(value):
    stamp = identifier(value)
    if stamp and len(stamp) in (10, 13) and stamp.isascii() and stamp.isdigit():
        return datetime.fromtimestamp(int(stamp) / (1000 if len(stamp) == 13 else 1), UTC)
    return source_time(value)


def db_stamp(value):
    stamp = timestamp(value)
    return as_database_time(stamp) if stamp else None


def shop_identity(header, rows, field):
    values = {identifier(row.get(field)) for row in [header, *rows]} - {None}
    if len(values) != 1:
        raise JingzhiError("merchant_identity_missing")
    return values.pop()


def resolve_store(conn, tables, account_id, header, rows, *, remember=True):
    uid = shop_identity(header, rows, "shopUid")
    merchant = shop_identity(header, rows, "merchantUid")
    store, link, account = (tables[k] for k in ("store", "merchant_shop", "source_account"))
    if not conn.scalar(select(account.c.id).where(account.c.id == account_id, account.c.active.is_(True))):
        raise JingzhiError("source_account_unavailable")
    entity, _, _ = business_calendar(conn, tables)
    query = (
        select(store.c.id, store.c.platform, link.c.merchant_uid)
        .join(link, link.c.store_id == store.c.id)
        .where(
            func.coalesce(link.c.source_shop_uid, store.c.external_store_id) == uid,
            store.c.entity_id == entity,
            store.c.active == 1,
            link.c.account_id == account_id,
            link.c.active.is_(True),
        )
    )
    platform = identifier(header.get("shopSource"), 32)
    if platform:
        query = query.where(store.c.platform == platform)
    matches = conn.execute(query.with_for_update()).all()
    if len(matches) != 1:
        raise JingzhiError("shop_unmapped")
    match = matches[0]
    if match.merchant_uid and match.merchant_uid != merchant:
        raise JingzhiError("merchant_identity_conflict")
    history = tables["merchant_shop_identity"]
    upstream = (history.c.account_id == account_id, history.c.source_shop_uid == uid)
    if platform:
        upstream += (history.c.platform == platform,)
    bindings = conn.execute(select(history.c.platform, history.c.store_id).where(*upstream)).all()
    if any(row.store_id != match.id for row in bindings):
        raise JingzhiError("merchant_shop_reassignment_conflict")
    if remember and not any(row.platform == match.platform for row in bindings):
        # The current route can be disabled, but its previous orders still belong to this store.
        conn.execute(
            insert(history).values(account_id=account_id, platform=match.platform, source_shop_uid=uid, store_id=match.id)
            .on_duplicate_key_update(store_id=history.c.store_id)
        )
        if conn.scalar(select(history.c.store_id).where(*upstream, history.c.store_id != match.id).limit(1)):
            raise JingzhiError("merchant_shop_reassignment_conflict")
    if remember and not match.merchant_uid:
        conn.execute(
            link.update()
            .where(link.c.store_id == match.id, link.c.account_id == account_id)
            .values(merchant_uid=merchant)
        )
    return match.id


def order_identity(conn, tables, store_id, header):
    """Resolve only proven id aliases. The store is locked by resolve_store."""
    number = identifier(header.get("orderNo"), 160)
    source_id = identifier(header.get("id"), 160)
    if not source_id:
        if not number:
            raise JingzhiError("order_number_invalid")
        return number, None
    table = tables["merchant_order"]
    known = conn.scalar(
        select(table.c.order_no).where(
            table.c.store_id == store_id, table.c.source_order_id == source_id
        )
    )
    if known:
        if number and number != known:
            raise JingzhiError("merchant_order_identity_conflict")
        return known, source_id
    if not number:
        raise JingzhiError("merchant_order_number_missing")
    if number != source_id and conn.scalar(
        select(table.c.order_no).where(
            table.c.store_id == store_id,
            table.c.order_no == source_id,
            table.c.source_order_id.is_(None),
        )
    ):
        # A pre-upgrade order may have been posted using the bare id as its number.
        raise JingzhiError("merchant_order_identity_conflict")
    return number, source_id


def source_observation(conn, tables, account_id, store_id, header):
    link = tables["merchant_order_source"]
    number = identifier(header.get("orderNo"), 160)
    source_id = identifier(header.get("id"), 160)
    if not number and not source_id:
        return None
    candidates = [link.c.external_order_no == number] if number else []
    if source_id:
        candidates.append(link.c.external_order_id == source_id)
    rows = conn.execute(select(link).where(
        link.c.account_id == account_id, link.c.store_id == store_id, or_(*candidates),
    ).limit(2)).all()
    if not rows:
        return None
    row = rows[0]
    if len(rows) > 1 or (number and number != row.external_order_no) or (
        source_id and row.external_order_id and source_id != row.external_order_id
    ):
        raise JingzhiError("merchant_order_identity_conflict")
    return row


def remember_source(conn, tables, account_id, store_id, order_no, header, existing):
    link = tables["merchant_order_source"]
    source_id = identifier(header.get("id"), 160)
    raw_number = identifier(header.get("orderNo"), 160)
    if existing:
        if existing.order_no != order_no:
            raise JingzhiError("merchant_order_identity_conflict")
        if source_id and existing.external_order_id is None:
            conn.execute(link.update().where(
                link.c.store_id == store_id, link.c.account_id == account_id,
                link.c.external_order_no == existing.external_order_no,
            ).values(external_order_id=source_id))
    elif raw_number:
        conn.execute(link.insert().values(
            store_id=store_id, account_id=account_id, external_order_no=raw_number,
            external_order_id=source_id, order_no=order_no,
        ))


def platform_candidates(conn, tables, store_id, platform_number, *, account_id=None, paid_at=None):
    order, sale = (tables[k] for k in ("merchant_order", "sales_order"))
    criteria = [order.c.platform_order_no == platform_number] if platform_number else []
    if account_id is not None and paid_at is not None:
        # Paid orders from before a second source was connected may lack the platform number.
        same_payment = select(sale.c.id).where(sale.c.id == order.c.order_id, sale.c.paid_at == paid_at).exists()
        missing_number = (order.c.platform_order_no.is_(None),) if platform_number else ()
        criteria.append(and_(order.c.account_id != account_id, same_payment, *missing_number))
    if not criteria:
        return []
    return conn.execute(select(order.c.order_no, order.c.account_id, order.c.order_id)
        .where(order.c.store_id == store_id, or_(*criteria))
        .order_by(order.c.order_no)).all()


def competing_shop_source(conn, tables, store_id, account_id):
    shop, account, order = (tables[k] for k in ("merchant_shop", "source_account", "merchant_order"))
    return bool(conn.scalar(select(shop.c.store_id).join(account, account.c.id == shop.c.account_id).where(
        shop.c.store_id == store_id, shop.c.account_id != account_id,
        shop.c.active.is_(True), account.c.active.is_(True),
    ).limit(1)) or conn.scalar(select(order.c.store_id).where(
        order.c.store_id == store_id, order.c.account_id != account_id,
    ).limit(1)))


def legacy_sale(conn, tables, store_id, order_no, source_id, platform_number):
    """Resolve an original sale within the shop already locked by the reader."""
    sale, source, merchant = (
        tables[name] for name in ("sales_order", "source_account", "merchant_account")
    )
    numbers = {order_no, source_id} - {None}
    candidates = [sale.c.external_order_no.in_(numbers)]
    if platform_number:
        candidates.append(sale.c.platform_order_no == platform_number)
    rows = conn.execute(
        select(sale)
        .join(source, source.c.id == sale.c.source_account_id)
        .outerjoin(merchant, merchant.c.account_id == source.c.id)
        .where(
            sale.c.store_id == store_id,
            source.c.source_code == "jingzhi",
            merchant.c.account_id.is_(None),
            or_(*candidates),
        )
        .limit(2)
        .with_for_update()
    ).all()
    if not rows:
        return None
    match = rows[0]
    if len(rows) != 1 or match.external_order_no != order_no or (
        platform_number and match.platform_order_no not in (None, platform_number)
    ):
        raise JingzhiError("merchant_order_identity_conflict")
    return match


def legacy_line_keys(conn, tables, order, lines, *, revision_no=None):
    """Match a verified revision to its original line keys for refund conversion."""
    old = tables["sales_order_line"]
    prior = conn.execute(
        select(old.c.source_line_key, old.c.sales_sku, old.c.packs, old.c.line_type)
        .where(old.c.order_id == order.id, old.c.revision_no == (revision_no or order.stock_revision_no))
    ).all()
    if len(prior) != len(lines):
        return None
    unmatched = {
        row.source_line_key: (row.sales_sku, row.packs, row.line_type) for row in prior
    }
    mapping = {}
    for line in lines:
        signature = line.sales_sku, line.packs, line.line_type
        if unmatched.get(line.source_line_key) == signature:
            mapping[line.source_line_key] = line.source_line_key
            unmatched.pop(line.source_line_key)
    remaining = defaultdict(list)
    for key, signature in unmatched.items():
        remaining[signature].append(key)
    for line in lines:
        if line.source_line_key in mapping:
            continue
        signature = line.sales_sku, line.packs, line.line_type
        matches = remaining[signature]
        if len(matches) != 1:
            return None
        mapping[line.source_line_key] = matches.pop()
    return mapping


def sale_rows(rows, parts):
    """Exclude only proven copies of the outer goodMultiDtos descriptions."""
    if parts is None or parts == []:
        return rows
    if not isinstance(parts, list):
        return []

    def identity(row):
        return (
            identifier(row.get("originalGoodNo"), 160),
            identifier(row.get("originalSkuCode")),
        )

    unmatched = {}
    for part in parts:
        if not isinstance(part, dict):
            return []
        key = identity(part)
        if not all(key) or key in unmatched or not positive_integer(part.get("count")):
            return []
        unmatched[key] = part
    sales = []
    for row in rows:
        # Real sale lines have their own identity, even when skuCode is blank.
        if any(
            identifier(row.get(field), 160)
            for field in (
                "id",
                "goodsNo",
                "goodNo",
                "skuCode",
                "merchantSKuCode",
                "orderNo",
                "merchantUid",
                "shopUid",
                "labelRefund",
                "status",
            )
        ):
            sales.append(row)
            continue
        part = unmatched.pop(identity(row), None)
        if (
            not part
            or positive_integer(row.get("goodCount"))
            != positive_integer(part.get("count"))
            or any(
                identifier(row.get(field), 160) != identifier(part.get(field), 160)
                for field in ("goodUid", "subGoodUid", "originalSkuId")
            )
        ):
            return []
    return [] if unmatched else sales


def normalize_lines(rows, parts=None):
    rows = sale_rows(rows, parts)
    lines, by_key = [], {}
    for row in rows:
        sku = identifier(row.get("skuCode")) or identifier(row.get("merchantSKuCode"))
        count = positive_integer(row.get("goodCount"))
        key = identifier(row.get("goodsNo") or row.get("goodNo") or row.get("id"), 160)
        if not key and len(rows) == 1:
            key = "single"
        if (
            not key
            or key in by_key
            or not sku
            or count is None
            or row.get("goodMultiDtos")
        ):
            return [], {}, "merchant_lines_unverified"
        by_key[key] = row
        lines.append(OrderLineInput(source_line_key=key, sales_sku=sku, packs=count))
    return lines, by_key, None if lines else "merchant_lines_unverified"


def sales_codes(conn, tables, account_id, owner, store_id, paid, lines, by_key):
    """Explicit shop rules win. A simple alias never multiplies the ordered quantity."""
    if not lines or not paid:
        return lines
    direct = current_sku_rules(
        conn,
        tables,
        store_id,
        lines,
        max(as_database_time(paid), business_calendar(conn, tables)[1]),
    )
    missing = {}
    for line in lines:
        if line.sales_sku in direct:
            continue
        row = by_key[line.source_line_key]
        original = identifier(row.get("originalSkuCode"))
        merchant_code = identifier(row.get("merchantSKuCode"))
        if original:
            # A historical skuCode can differ from the merchant's mapping.
            # Never infer a product change from the current catalog alone.
            if merchant_code or original == line.sales_sku:
                missing[line.source_line_key] = (original, merchant_code)
        else:
            missing[line.source_line_key] = (line.sales_sku, merchant_code)
    if not missing:
        return lines
    catalog = tables["catalog_item"]
    aliases = {}
    ambiguous = set()
    for row in conn.execute(
        select(
            catalog.c.original_sku,
            catalog.c.code,
            catalog.c.source_identity,
            catalog.c.status,
        ).where(
            catalog.c.source_account_id == account_id,
            catalog.c.original_sku.in_({key for key, _ in missing.values()}),
        )
    ):
        info = row.source_identity or {}
        if info.get("merchantUid") != owner:
            continue
        if (
            row.status != "active"
            or info.get("parentSkuCode")
            or info.get("childCount") not in (None, "0", "1")
            or row.original_sku in aliases
        ):
            ambiguous.add(row.original_sku)
        elif row.code:
            aliases[row.original_sku] = row.code
    result = []
    for line in lines:
        source, expected = missing.get(line.source_line_key, (None, None))
        code = aliases.get(source)
        if code and source not in ambiguous and (not expected or expected == code):
            line = line.model_copy(update={"sales_sku": code})
        result.append(line)
    return result


def refund_packs(lines, by_key, status):
    # The partial-count field is opt-in until a real cumulative line field is verified.
    field = os.environ.get("FIFO_MERCHANT_REFUND_COUNT_FIELD")
    if status != "2":
        return None
    amounts = {}
    for line in lines:
        row = by_key[line.source_line_key]
        flag = identifier(row.get("labelRefund"))
        # Unknown quantity indicators must never be interpreted as a full-line refund.
        if not field and any(
            row.get(name) is not None
            for name in ("refundQty", "refundCount", "refundNum")
        ):
            return None
        if field and field in row:
            raw = row[field]
            qty = 0 if str(raw) == "0" else positive_integer(raw)
            if qty is None or qty > line.packs or (qty and flag != "2"):
                return None
        elif field:
            return None
        elif flag == "2":
            qty = line.packs
        elif flag == "0":
            qty = 0
        else:
            return None
        if qty:
            amounts[line.source_line_key] = qty
    return amounts or None


def refund_rules(conn, tables, order_id, store_id, paid, lines, posted_revision):
    if not posted_revision:
        if not paid:
            return {}
        rules = current_sku_rules(
            conn, tables, store_id, lines, max(paid, business_calendar(conn, tables)[1])
        )
        return {
            ln.source_line_key: rules.get(ln.sales_sku, (None, []))[1] for ln in lines
        }
    line, component = tables["sales_order_line"], tables["sales_component"]
    result = defaultdict(list)
    for row in conn.execute(
        select(
            line.c.source_line_key,
            component.c.product_id,
            component.c.component_role,
            component.c.units_per_pack,
        )
        .join(component, component.c.line_id == line.c.id)
        .where(line.c.order_id == order_id, line.c.revision_no == posted_revision)
    ):
        result[row.source_line_key].append(
            (row.product_id, row.component_role, row.units_per_pack)
        )
    return result


def reconcile_refunds(
    conn,
    tables,
    order_id,
    store_id,
    amounts,
    rules,
    actor,
    request_id,
    *,
    order_no,
    cancel=False,
    versioned=False,
    before_start=False,
):
    """Replace a verified cumulative snapshot. Never infer a reversal from absence."""
    table = tables["merchant_refund_item"]
    previous = {
        (r.line_key, r.product_id): r
        for r in conn.execute(
            select(table).where(table.c.order_id == order_id).with_for_update()
        )
    }
    target = {}
    if before_start:
        target = {key: (r.units_per_pack, 0) for key, r in previous.items()}
    elif cancel:
        if not previous or (
            not versioned and any(r.quantity for r in previous.values())
        ):
            return "merchant_refund_unverified"
        target = {key: (r.units_per_pack, 0) for key, r in previous.items()}
    elif amounts is None:
        return "merchant_refund_unverified"
    else:
        for key, count in amounts.items():
            factors = {
                pid: row.units_per_pack
                for (k, pid), row in previous.items()
                if k == key
            }
            if not factors:
                factors = defaultdict(int)
                for pid, _, factor in rules.get(key, []):
                    factors[pid] += factor
            if not factors:
                return "sku_unmapped"
            for pid, factor in factors.items():
                qty = count * factor
                if qty > MAX_QUANTITY:
                    return "merchant_refund_unverified"
                target[key, pid] = (factor, qty)
        for key, row in previous.items():
            if target.get(key, (0, 0))[1] < row.quantity:
                return "merchant_refund_unverified"
            if not row.quantity and key in target and not versioned:
                return "merchant_refund_unverified"
    if (
        previous
        and not versioned
        and not before_start
        and any(
            key not in previous or previous[key].quantity != qty
            for key, (_, qty) in target.items()
        )
    ):
        return "merchant_refund_unverified"
    product = tables["product"]
    changed = {
        pid
        for (line, pid), (_, qty) in target.items()
        if (line, pid) not in previous or previous[line, pid].quantity != qty
    }
    if not changed:
        return None
    skus = dict(
        conn.execute(
            select(product.c.id, product.c.local_sku).where(product.c.id.in_(changed))
        )
        .tuples()
        .all()
    )
    for key, (factor, qty) in target.items():
        before = previous[key].quantity if key in previous else 0
        if before == qty:
            continue
        line, pid = key
        now = utc_now()
        conn.execute(
            insert(table)
            .values(
                order_id=order_id,
                line_key=line,
                product_id=pid,
                units_per_pack=factor,
                quantity=qty,
                updated_at=now,
            )
            .on_duplicate_key_update(quantity=qty, updated_at=now)
        )
        audit(
            conn,
            tables,
            request_id=request_id,
            actor_id=actor,
            actor_type="task",
            action="inventory.merchant.refund",
            entity_type="sales_order",
            entity_id=order_id,
            before_values={"refund_qty": before},
            values={
                "product_id": str(pid),
                "local_sku": skus.get(pid),
                "order_no": order_no,
                "source_line_key": line,
                "store_id": str(store_id),
                "refund_qty": qty,
                "qty_delta": qty - before,
                **({"refund_basis": "before_start"} if before_start else {}),
            },
            recorded_at=now,
        )
    return None


def identify(conn, tables, account_id, payload, *, remember=True, store_id=None):
    header, rows = payload.get("orderDto"), payload.get("goodDtoList")
    if (
        not isinstance(header, dict)
        or not isinstance(rows, list)
        or not all(isinstance(r, dict) for r in rows)
    ):
        raise JingzhiError("merchant_payload_invalid")
    if store_id is None:
        store_id = resolve_store(conn, tables, account_id, header, rows, remember=remember)
    try:
        link = source_observation(conn, tables, account_id, store_id, header)
        if link:
            return store_id, link.order_no, identifier(header.get("id"), 160) or link.external_order_id
        order_no, source_id = order_identity(conn, tables, store_id, header)
    except JingzhiError as exc:
        raise ShopOrderConflict(str(exc), store_id) from None
    return store_id, order_no, source_id


def pending_reason(attention):
    if attention in {
        "before_business_start",
        "merchant_waiting_pack",
        "merchant_closed",
        "refund_review_pending",
        "unpaid",
    }:
        return None
    return attention


def older_state(current, status, process, refund):
    """Without timestamps, version (often 0 or 1) cannot order two snapshots."""
    if current.refund_status == "2" and refund != "2":
        return True
    if current.order_status == "50":
        return status != "50"
    if current.order_status == "40":
        return status not in {"40", "50"}
    if current.order_status == "30":
        return status not in {"30", "40", "50"} or (
            status == "30" and current.process_status == "55" and process != "55"
        )
    return (
        current.order_status == status == "10"
        and current.process_status == "40"
        and process == "30"
    )


def refund_period(header, current, paid, start):
    """A verified success time wins. Payment is only a lower bound, never an event time."""
    field = os.environ.get("FIFO_MERCHANT_REFUND_TIME_FIELD")
    if (
        field
        and field not in {"updateAt", "modifyTime", "payTime", "logisticsTime"}
        and header.get(field) is not None
    ):
        try:
            stamp = db_stamp(header[field])
        except (ValueError, OSError, OverflowError, JingzhiError):
            stamp = None
        if not stamp or stamp > utc_now() or (paid and stamp < as_database_time(paid)):
            return None, "unknown"
        if current.refund_at and current.refund_at != stamp:
            return current.refund_at, "conflict"
        return stamp, "success_time" if stamp >= start else "before_start"
    if current.refund_at:
        return current.refund_at, current.refund_basis
    if current.refund_basis == "after_shipment" or (
        current.refund_status == "0"
        and current.shipping_at
        and start <= current.shipping_at <= utc_now()
        and current.order_status == "30"
        and current.process_status == "55"
    ):
        return None, "after_shipment"
    if paid and start <= as_database_time(paid) <= utc_now():
        return None, "paid_after_start"
    return None, "unknown"


def packing_evidence(current, prior, *, basis, digest, paid_at, shipped, packed):
    """Keep the last verified dispatch independent of the latest delivery status."""
    if packed and basis:
        return shipped, basis
    if (
        current.packed_at is None
        and prior
        and prior.reason_code in {"opening_required", "sku_unmapped"}
        and prior.logistics_at
        and prior.paid_at == paid_at
        and current.line_hash == digest
        and basis
    ):
        return prior.logistics_at, basis
    return current.packed_at, current.packed_basis


def prior_reported_amount(conn, tables, order, paid, lines, amount):
    """Recover an amount lost by an older version only when the original snapshot matches."""
    if amount is None:
        return None
    revision = tables["sales_order_revision"]
    stock = conn.execute(
        select(revision).where(
            revision.c.order_id == order.id,
            revision.c.revision_no == order.stock_revision_no,
            revision.c.revenue_state.in_(("pending_currency", "pending_amount")),
        )
    ).one_or_none()
    if stock is None:
        return None
    snapshot = OrderSnapshot(
        source_account_id=order.source_account_id,
        store_id=order.store_id,
        external_order_no=order.external_order_no,
        paid_at=paid,
        lines=lines,
        order_price=amount if stock.revenue_state == "pending_currency" else None,
        refund_state=stock.refund_state,
    )
    evidence = SourceEvidence(
        source_version=stock.source_version,
        platform_order_no=order.platform_order_no,
        refund_code="2" if stock.refund_state == "refunded" else "0",
        refund_label=None,
        attention=None,
        fulfillment_state=stock.fulfillment_state,
        merchant=True,
        logistics_at=order.logistics_at,
        source_lines=lines,
    )
    if snapshot_hash(snapshot, order.paid_at, evidence) == stock.content_hash:
        return amount
    return None


def observe(conn, tables, account_id, payload, actor, request_id, *, identity=None, resolution=None):
    store_id, order_no, source_id = identity or identify(
        conn, tables, account_id, payload
    )
    header, rows = payload["orderDto"], payload["goodDtoList"]
    table, sale = tables["merchant_order"], tables["sales_order"]
    platform_number = identifier(header.get("shopOrderNo"), 160)
    paid = timestamp(header.get("payTime"))
    paid_at = as_database_time(paid) if paid else None
    known_source = source_observation(conn, tables, account_id, store_id, header)
    key = (table.c.store_id == store_id) & (table.c.order_no == order_no)
    current = conn.execute(select(table).where(key).with_for_update()).one_or_none()
    if current is None and not resolution and not known_source:
        ambiguous_platform = any(
            row.account_id != account_id for row in platform_candidates(
                conn, tables, store_id, platform_number, account_id=account_id, paid_at=paid_at,
            )
        )
        if ambiguous_platform or (not platform_number and competing_shop_source(conn, tables, store_id, account_id)):
            raise JingzhiError("merchant_order_source_review")
    # Serialize the same shop order even when it appears under two different accounts.
    if current is None:
        conn.execute(insert(table).values(store_id=store_id, order_no=order_no, account_id=account_id))
        current = conn.execute(select(table).where(key).with_for_update()).one()
    if current.platform_order_no and platform_number and current.platform_order_no != platform_number:
        raise JingzhiError("merchant_order_identity_conflict")
    observing_other_source = account_id != current.account_id
    unverified_source = observing_other_source and known_source is None and not resolution
    if not known_source and not resolution and source_id and current.source_order_id and source_id != current.source_order_id:
        raise JingzhiError("merchant_order_identity_conflict")
    if observing_other_source and current.order_id and paid_at:
        original_paid = conn.scalar(select(sale.c.paid_at).where(sale.c.id == current.order_id))
        if original_paid and original_paid != paid_at:
            raise JingzhiError("merchant_order_identity_conflict")
    if source_id and not observing_other_source and not current.source_order_id and not resolution and (
        not known_source or not known_source.external_order_id
    ):
        conn.execute(table.update().where(key).values(source_order_id=source_id))
    if not unverified_source:
        remember_source(conn, tables, account_id, store_id, order_no, header, known_source)
    modified = db_stamp(header.get("updateAt")) or db_stamp(header.get("modifyTime"))
    if current.modified_at and (not modified or modified < current.modified_at):
        return "duplicate", pending_reason(current.attention)
    newer = bool(
        modified and (not current.modified_at or modified > current.modified_at)
    )
    status, process, refund = [
        identifier(header.get(name), 24)
        for name in ("orderStatus", "processStatus", "refundStatus")
    ]
    if not modified and older_state(current, status, process, refund):
        return "duplicate", pending_reason(current.attention)
    shipped = db_stamp(header.get("logisticsTime"))
    pay_amount = header.get("payAmount")
    observed_amount = source_amount(
        pay_amount if pay_amount is not None else header.get("orderPrice")
    )
    lines, by_key, attention = normalize_lines(rows, payload.get("goodMultiDtos"))
    source_lines = tuple(lines)
    digest = content_fingerprint(
        sorted((l.source_line_key, l.sales_sku, l.packs) for l in lines)
    )
    prior = (
        conn.execute(
            select(sale).where(sale.c.id == current.order_id).with_for_update()
        ).one()
        if current.order_id
        else None
    )
    if prior and prior.store_id != store_id:
        raise JingzhiError("merchant_order_identity_conflict")
    confirmed_independent = resolution == "independent"
    if known_source and prior and not prior.stock_revision_no:
        review = tables["merchant_order_review"]
        confirmed_independent = confirmed_independent or bool(conn.scalar(select(review.c.id).where(
            review.c.store_id == store_id, review.c.resolved_order_no == order_no,
            review.c.resolution == "independent",
        ).limit(1)))
    if not confirmed_independent and (prior is None or (
        not prior.stock_revision_no and prior.source_account_id == current.account_id
    )):
        legacy = legacy_sale(
            conn, tables, store_id, order_no, source_id, platform_number
        )
        if legacy:
            if prior or (paid_at and legacy.paid_at not in (None, paid_at)):
                raise JingzhiError("merchant_order_identity_conflict")
            if conn.scalar(
                select(table.c.order_id).where(table.c.order_id == legacy.id)
            ):
                raise JingzhiError("merchant_order_identity_conflict")
            prior = legacy
            conn.execute(table.update().where(key).values(order_id=prior.id))
            audit(
                conn,
                tables,
                actor_id=actor,
                actor_type="task",
                request_id=request_id,
                entity_type="sales_order",
                entity_id=prior.id,
                recorded_at=utc_now(),
                action="sales.merchant.link_legacy_order",
                values={
                    "account_id": str(current.account_id),
                    "store_id": str(store_id),
                    "order_no": order_no,
                },
            )
    inherited = prior is not None and prior.source_account_id != current.account_id
    posted = prior.stock_revision_no if prior else None
    if inherited and prior.platform_order_no and platform_number not in (
        None,
        prior.platform_order_no,
    ):
        raise JingzhiError("merchant_order_identity_conflict")
    if prior and not modified:
        if prior.platform_order_no and prior.platform_order_no != platform_number and (
            not inherited or platform_number is not None
        ):
            raise JingzhiError("merchant_order_identity_conflict")
        if (
            prior.paid_at and (not paid or prior.paid_at != as_database_time(paid))
        ) or (
            not posted
            and current.order_status in {"30", "40", "50"}
            and current.line_hash not in (None, digest, content_fingerprint([]))
        ):
            raise JingzhiError("source_version_conflict")
    if not posted:
        lines = sales_codes(
            conn,
            tables,
            account_id,
            shop_identity(header, rows, "merchantUid"),
            store_id,
            paid,
            lines,
            by_key,
        )
        if observing_other_source and prior:
            original = tables["sales_order_line"]
            revision = conn.scalar(select(func.max(original.c.revision_no)).where(original.c.order_id == prior.id))
            if revision is not None:
                aliases = legacy_line_keys(conn, tables, prior, lines, revision_no=revision)
                if not aliases:
                    raise JingzhiError(
                        "merchant_refund_identity_conflict" if "2" in (refund, current.refund_status)
                        else "merchant_order_identity_conflict"
                    )
                # Preserve the established keys for stock posting and cumulative refunds alike.
                by_key = {aliases[key]: row for key, row in by_key.items()}
                lines = [line.model_copy(update={"source_line_key": aliases[line.source_line_key]}) for line in lines]
                source_lines = tuple(
                    line.model_copy(update={"source_line_key": aliases[line.source_line_key]}) for line in source_lines
                )
                digest = content_fingerprint(sorted((line.source_line_key, line.sales_sku, line.packs) for line in source_lines))
        if unverified_source and current.line_hash not in (None, digest, content_fingerprint([])):
            raise JingzhiError("merchant_order_identity_conflict")
    packed_status = status == "30" and process == "55"
    valid_shipping = shipped is not None and shipped <= utc_now() and (
        paid_at is None or shipped >= paid_at
    )
    packed = packed_status and valid_shipping
    packed_at, packed_basis = current.packed_at, current.packed_basis
    calendar = business_calendar(conn, tables)
    start = calendar[1]
    reported_amount = current.reported_amount
    verified_legacy_lines = None
    if not posted:
        basis = (
            content_fingerprint([paid_at.isoformat(), digest])
            if paid_at and lines and attention is None
            else None
        )
        packed_at, packed_basis = packing_evidence(
            current, prior, basis=basis, digest=digest, paid_at=paid_at,
            shipped=shipped, packed=packed,
        )
        if (
            status in {"40", "50"}
            and packed_at
            and basis
            and basis == packed_basis
            and shipped in (None, packed_at)
        ):
            shipped = packed_at
            packed = valid_shipping = True
        if valid_shipping and shipped < start:
            attention = "before_business_start"
        elif packed_status and not packed:
            attention = "merchant_shipping_unverified"
        elif not packed:
            attention = (
                "merchant_waiting_pack"
                if status == "10"
                else "merchant_closed"
                if status == "50" and not shipped and not packed_at
                else "merchant_shipping_unverified"
            )
    elif inherited or observing_other_source:
        if not attention:
            verified_legacy_lines = legacy_line_keys(conn, tables, prior, source_lines)
        verified_shipping = current.shipping_at or prior.logistics_at
        if (
            not verified_legacy_lines
            or prior.paid_at != paid_at
            or (verified_shipping and shipped and shipped != verified_shipping)
            or (not observing_other_source and current.line_hash not in (None, digest))
        ):
            attention = "merchant_posted_changed"
        if observing_other_source:
            if attention:
                if unverified_source:
                    raise JingzhiError("merchant_order_identity_conflict")
                return "duplicate", "merchant_posted_changed"
            digest = content_fingerprint(sorted(
                (verified_legacy_lines[line.source_line_key], line.sales_sku, line.packs)
                for line in source_lines
            ))
    elif (shipped and shipped != prior.logistics_at) or current.line_hash != digest:
        attention = "merchant_posted_changed"
    if posted and status == "10" and attention is None:
        return "duplicate", None
    if (
        current.modified_at
        and not newer
        and (
            current.refund_status != refund
            or current.line_hash != digest
            or current.order_status != status
            or current.process_status != process
            or (shipped and current.shipping_at and current.shipping_at != shipped)
        )
    ):
        raise JingzhiError("source_version_conflict")
    if unverified_source:
        remember_source(conn, tables, account_id, store_id, order_no, header, known_source)
    if not posted:
        external = prior.external_order_no if prior else identifier(header.get("orderNo"), 160) or order_no
        if not prior:
            account = tables["source_account"]
            conn.execute(
                select(account.c.id)
                .where(account.c.id == current.account_id)
                .with_for_update()
            )
        if not prior and conn.scalar(
            select(sale.c.id).where(
                sale.c.source_account_id == current.account_id,
                sale.c.external_order_no == external,
            )
        ):
            external = "shop-" + content_fingerprint([store_id, order_no])
        snapshot = OrderSnapshot(
            source_account_id=current.account_id,
            store_id=store_id,
            external_order_no=external,
            paid_at=paid,
            lines=lines,
            order_price=observed_amount,
            refund_state="refunded"
            if refund == "2"
            else "none"
            if refund == "0"
            else "unknown",
        )
        evidence = SourceEvidence(
            source_version="jz@" + modified.isoformat(timespec="microseconds")
            if modified
            else "unknown",
            platform_order_no=platform_number or (
                prior.platform_order_no if inherited else None
            ),
            refund_code=refund,
            refund_label=None,
            attention=attention,
            fulfillment_state="shipped"
            if packed
            else "unshipped"
            if status == "10"
            else "unknown",
            merchant=True,
            logistics_at=shipped if packed or attention == "before_business_start" else None,
            source_lines=source_lines,
        )
        result = synchronize_order(
            conn,
            tables,
            snapshot,
            actor,
            request_id,
            evidence=evidence,
            existing_order_id=prior.id if inherited or (prior and observing_other_source) else None,
            observation_account_id=account_id if observing_other_source else None,
        )
        reported_amount = observed_amount
        order_id, outcome = int(result.order_id), result.outcome
        if not current.order_id:
            conn.execute(table.update().where(key).values(order_id=order_id))
        attention = result.reason_code
        posted = conn.scalar(
            select(sale.c.stock_revision_no).where(sale.c.id == order_id)
        )
        if posted and outcome == "posted":
            component = tables["sales_component"]
            totals = defaultdict(int)
            for row in conn.execute(
                select(component.c.product_id, component.c.units).where(
                    component.c.order_id == order_id, component.c.revision_no == posted
                )
            ):
                totals[row.product_id] += row.units
            for product, qty in totals.items():
                audit(
                    conn,
                    tables,
                    actor_id=actor,
                    actor_type="task",
                    request_id=request_id,
                    entity_type="sales_order",
                    entity_id=order_id,
                    recorded_at=utc_now(),
                    action="inventory.merchant.shipment",
                    values={
                        "product_id": str(product),
                        "quantity": -qty,
                        "order_no": order_no,
                        "store_id": str(store_id),
                    },
                )
    else:
        order_id, outcome = prior.id, "duplicate"
        if (
            (not inherited or prior.logistics_at)
            and attention is None
            and prior.paid_at == paid_at
        ):
            if reported_amount is None:
                reported_amount = prior_reported_amount(
                    conn, tables, prior, paid, source_lines, observed_amount
                )
            if reported_amount is not None:
                apply_pending_currency(
                    conn, tables, prior._mapping, reported_amount, calendar, actor, request_id
                )
    cancel_status = os.environ.get("FIFO_MERCHANT_REFUND_CANCEL_STATUS")
    cancel = bool(
        cancel_status and cancel_status not in ("0", "2") and refund == cancel_status
    )
    incomplete = current.refund_incomplete
    refund_at, basis = current.refund_at, current.refund_basis
    if (
        refund == "2"
        or cancel
        or any(identifier(r.get("labelRefund")) == "2" for r in rows)
    ):
        amounts = refund_packs(lines, by_key, refund) if lines and not cancel else None
        issue = "merchant_refund_unverified"
        if not cancel:
            refund_at, basis = refund_period(header, current, paid, start)
        if not cancel and basis == "before_start":
            issue = reconcile_refunds(
                conn, tables, order_id, store_id, None, {}, actor, request_id,
                order_no=order_no, before_start=True,
            )
        elif not cancel and basis in {"unknown", "conflict"}:
            issue = "merchant_refund_time_unknown"
        elif attention != "merchant_posted_changed" and (cancel or amounts):
            rules = refund_rules(
                conn,
                tables,
                order_id,
                store_id,
                as_database_time(paid) if paid else None,
                lines,
                posted,
            )
            canonical = True
            if amounts and (observing_other_source or inherited and posted):
                entry = tables["merchant_refund_item"]
                previous_keys = set(conn.scalars(select(entry.c.line_key).where(entry.c.order_id == order_id)))
                if posted and verified_legacy_lines:
                    if previous_keys <= rules.keys():
                        amounts = {verified_legacy_lines[k]: qty for k, qty in amounts.items()}
                    elif inherited and not observing_other_source and previous_keys <= verified_legacy_lines.keys():
                        # A previous merchant version may have keyed a factory refund by the original merchant's lines.
                        rules = {key: rules.get(old_key, []) for key, old_key in verified_legacy_lines.items()}
                    else:
                        canonical = False
                else:
                    canonical = previous_keys <= {line.source_line_key for line in lines}
            issue = (
                reconcile_refunds(
                    conn, tables, order_id, store_id, amounts, rules, actor, request_id,
                    order_no=order_no, cancel=cancel, versioned=newer,
                )
                if canonical else "merchant_refund_identity_conflict"
            )
        incomplete = bool(issue)
        attention = issue or attention
    elif current.refund_status == "2" and refund != "2":
        incomplete = True
        attention = "merchant_refund_unverified"
    saved_shipping, saved_lines = shipped or packed_at, digest
    if prior and prior.stock_revision_no:
        saved_shipping, saved_lines = prior.logistics_at, current.line_hash
        if inherited or observing_other_source:
            saved_shipping = current.shipping_at or saved_shipping or (
                shipped if packed and attention is None else None
            )
            if saved_lines is None and verified_legacy_lines:
                saved_lines = digest
    conn.execute(
        table.update()
        .where(key)
        .values(
            order_id=order_id,
            order_status=status,
            process_status=process,
            refund_status=refund,
            modified_at=modified,
            shipping_at=saved_shipping,
            packed_at=packed_at,
            packed_basis=packed_basis,
            reported_amount=reported_amount,
            line_hash=saved_lines,
            refund_incomplete=incomplete,
            refund_at=refund_at,
            refund_basis=basis,
            attention=attention,
            platform_order_no=current.platform_order_no or platform_number,
        )
    )
    return outcome, pending_reason(attention)
