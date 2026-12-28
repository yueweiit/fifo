"""Preview and apply catalog links backed by verified identity or specifications."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, or_, select
from sqlalchemy.engine import Row

from fifo_app.access import CATALOG_LINK_MANAGE
from fifo_app.bootstrap_catalog import latest_catalog_seed_receipts
from fifo_app.catalog_management import (
    active_product,
    catalog_link_result,
    latest_catalog_link_id,
    record_catalog_link,
    usable_catalog_item,
)
from fifo_app.catalog_match_evidence import SPEC_FIELDS, known_specification
from fifo_app.catalog_seed_matching import source_identity_matches
from fifo_app.contracts import DbId
from fifo_app.jingzhi_client import catalog_key, content_fingerprint
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)

MatchVersion = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class CatalogAutoLinkConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_version: MatchVersion
    request_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class CatalogLinkReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: DbId
    expected_link_id: DbId
    review_version: MatchVersion
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]


@dataclass(frozen=True)
class OriginDecision:
    entries: tuple[Row, ...] = ()
    conflict: str | None = None

    @property
    def product_id(self):
        return (
            self.entries[0].product_id if self.entries and not self.conflict else None
        )

    @property
    def proof(self):
        return self.entries[0].proof if self.entries and not self.conflict else None


@dataclass
class Match:
    item: Row
    status: str
    reason: str
    product: Row | None = None
    candidates: int = 0
    evidence: dict | None = None
    origin: OriginDecision = OriginDecision()
    review_version: str | None = None

    def public(self):
        item, product = self.item, self.product
        return {
            "id": str(item.id),
            "name": item.name,
            "code": item.code,
            "specification": item.specification,
            "source_fields": item.match_specification,
            "account": item.account_key,
            "status": self.status,
            "reason": self.reason,
            "candidates": self.candidates,
            "product_id": str(product.id) if product else None,
            "product_name": product.name if product else None,
            "local_sku": product.local_sku if product else None,
            "product_status": product.status if product else None,
            "product_fields": (product.catalog_spec_evidence or {}).get("fields")
            if product
            else None,
            "linked": item.linked_product_id is not None,
            "evidence": self.evidence,
            "link_id": str(item.link_id) if item.link_id is not None else None,
            "review_version": self.review_version,
            "source_conflict": item.match_conflict_details
            if item.match_conflict
            else None,
        }


def specification_result(source, local):
    source, local = known_specification(source), known_specification(local)
    if any(source[key] != local[key] for key in source.keys() & local.keys()):
        return "specification_mismatch"
    if len(source) != len(SPEC_FIELDS) or len(local) != len(SPEC_FIELDS):
        return "specification_missing"
    return None


def seed_origin_conflict(item, origin, receipt, registered):
    receipt_id = str(receipt.id) if receipt else None
    for entry in origin.entries:
        proof = entry.proof
        if "initial_sku_rule_ids" in proof or (
            "seed_receipt_id" in proof and proof["seed_receipt_id"] != receipt_id
        ):
            return "seed_origin_unverified"
    if not registered:
        return None
    expected = registered[0]
    if (
        len(registered) != 1
        or expected["name"] != item.name
        or not source_identity_matches(expected["identity"], item.source_identity)
        or (
            origin.product_id is not None
            and expected["product_id"] != str(origin.product_id)
        )
    ):
        return "seed_identity_conflict"
    return None


def match_item(
    item, products, by_name, origin, *, ambiguous_code, seed_conflict, seed_registered
):
    linked = products.get(item.linked_product_id)
    if item.match_conflict:
        return Match(item, "conflict", "source_conflict", linked)
    if origin.conflict:
        return Match(item, "conflict", origin.conflict, linked)
    if ambiguous_code:
        return Match(item, "conflict", "source_code_conflict", linked)
    if seed_conflict:
        return Match(item, "conflict", seed_conflict, linked)
    source_spec = item.match_specification or {}
    if linked is not None:
        if linked.status != "active":
            return Match(item, "conflict", "linked_product_inactive", linked)
        if origin.product_id is not None and origin.product_id != linked.id:
            return Match(
                item,
                "conflict",
                "existing_link_conflict",
                linked,
                evidence=origin.proof,
            )
        proof = linked.catalog_spec_evidence or {}
        if (
            specification_result(source_spec, proof.get("fields", {}))
            == "specification_mismatch"
        ):
            return Match(
                item, "conflict", "specification_mismatch", linked, evidence=proof
            )
        return Match(item, "linked", "existing_link", linked)
    if item.link_id is not None:
        return Match(item, "conflict", "previous_unlink")

    if origin.product_id is not None:
        product = products.get(origin.product_id)
        if product is None or product.status != "active":
            return Match(item, "conflict", "origin_product_inactive")
        local_spec = (product.catalog_spec_evidence or {}).get("fields", {})
        if specification_result(source_spec, local_spec) == "specification_mismatch":
            return Match(item, "conflict", "specification_mismatch", product, 1)
        return Match(item, "auto", "verified_origin", product, 1, origin.proof)

    if seed_registered:
        return Match(item, "pending", "seed_evidence_pending")
    candidates = by_name[item.name]
    if not candidates:
        return Match(item, "pending", "no_exact_name")
    if len(candidates) != 1:
        return Match(item, "conflict", "ambiguous_name", candidates=len(candidates))
    product = candidates[0]
    proof = product.catalog_spec_evidence or {}
    difference = specification_result(source_spec, proof.get("fields", {}))
    if difference:
        status = "pending" if difference == "specification_missing" else "conflict"
        return Match(item, status, difference, product, 1)
    return Match(item, "auto", "verified_specification", product, 1, proof)


def catalog_origin_keys(item):
    yield item.source_key
    identity = item.source_identity
    if identity and identity["id"] and identity["productUid"]:
        yield catalog_key({**identity, "id": None})
        yield catalog_key({**identity, "productUid": None})


def catalog_origins(connection, origin, items):
    proofs = {
        (row.source_account_id, row.source_key): row
        for row in connection.execute(
            select(origin).where(
                origin.c.source_account_id.in_(
                    {item.source_account_id for item in items}
                )
            )
        )
    }
    if not proofs:
        return {}
    item_keys = {
        item.id: [
            (item.source_account_id, key)
            for key in catalog_origin_keys(item)
            if (item.source_account_id, key) in proofs
        ]
        for item in items
    }
    key_counts = Counter(key for keys in item_keys.values() for key in keys)
    unknown_identities = Counter(
        (item.source_account_id, item.code)
        for item in items
        if not item.source_identity
    )
    decisions = {}
    for item in items:
        keys = item_keys[item.id]
        if not keys:
            continue
        entries = tuple(proofs[key] for key in keys)
        unknown_siblings = unknown_identities[(item.source_account_id, item.code)] - (
            not item.source_identity
        )
        if any(key_counts[key] > 1 for key in keys) or (
            unknown_siblings
            and any(
                not all(
                    entry.proof["identity"].get(field) for field in ("id", "productUid")
                )
                for entry in entries
            )
        ):
            decisions[item.id] = OriginDecision(entries, "origin_ambiguous")
        elif len({entry.product_id for entry in entries}) != 1:
            decisions[item.id] = OriginDecision(entries, "origin_conflict")
        else:
            decisions[item.id] = OriginDecision(entries)
    return decisions


def catalog_matches(connection, tables, *, account_id=None, item_ids=None):
    item, account, link, origin = (
        tables[name]
        for name in (
            "catalog_item",
            "source_account",
            "catalog_link",
            "catalog_origin_evidence",
        )
    )
    product = tables["product"]
    latest_link_id = latest_catalog_link_id(item, link)
    query = (
        select(
            item.c.id,
            item.c.source_account_id,
            account.c.account_key,
            item.c.source_key,
            item.c.name,
            item.c.code,
            item.c.specification,
            item.c.match_specification,
            item.c.source_identity,
            item.c.source_modified_at,
            item.c.status.label("source_status"),
            item.c.match_conflict,
            item.c.match_conflict_details,
            item.c.code_ambiguous,
            link.c.id.label("link_id"),
            link.c.revision.label("link_revision"),
            link.c.product_id.label("linked_product_id"),
            link.c.review_context,
        )
        .select_from(
            item.join(account, account.c.id == item.c.source_account_id).outerjoin(
                link, and_(link.c.item_id == item.c.id, link.c.id == latest_link_id)
            )
        )
        .where(
            account.c.source_code == "jingzhi",
            account.c.active.is_(True),
            usable_catalog_item(item),
        )
        .order_by(item.c.id)
    )
    if account_id is not None:
        query = query.where(item.c.source_account_id == account_id)
    items = connection.execute(query).all()
    if not items:
        return []
    origins = catalog_origins(connection, origin, items)
    receipts = latest_catalog_seed_receipts(
        connection, tables, {row.source_account_id for row in items}
    )
    code_counts = Counter(
        (row.source_account_id, row.code) for row in items if row.code
    )
    if item_ids is not None:
        items = [row for row in items if row.id in item_ids]
    names = {
        row.name
        for row in items
        if row.link_id is None and not row.match_conflict and row.id not in origins
    }
    product_ids = {
        origins[row.id].product_id
        for row in items
        if row.id in origins and origins[row.id].product_id is not None
    } | {row.linked_product_id for row in items if row.linked_product_id is not None}
    products = {
        row.id: row
        for row in connection.execute(
            select(
                product.c.id,
                product.c.name,
                product.c.local_sku,
                product.c.status,
                product.c.catalog_spec_evidence,
            )
            .where(
                or_(
                    product.c.id.in_(product_ids),
                    and_(product.c.status == "active", product.c.name.in_(names)),
                ),
            )
            .order_by(product.c.id)
        )
    }
    by_name = defaultdict(list)
    for row in products.values():
        if row.status == "active":
            by_name[row.name].append(row)
    matches = []
    for row in items:
        decision = origins.get(row.id, OriginDecision())
        receipt = receipts.get(row.source_account_id)
        registered = (
            receipt.after_values["seed_identities"].get(row.code, ()) if receipt else ()
        )
        result = match_item(
            row,
            products,
            by_name,
            decision,
            ambiguous_code=row.code_ambiguous
            or code_counts[(row.source_account_id, row.code)] > 1,
            seed_conflict=seed_origin_conflict(row, decision, receipt, registered),
            seed_registered=bool(registered),
        )
        result.origin = decision
        if result.status == "conflict" and row.linked_product_id is not None:
            reviewed = row.review_context or {}
            version = content_fingerprint(review_snapshot(result, result.product))
            if (
                reviewed.get("acknowledged_version") == version
                and result.product
                and result.product.status == "active"
            ):
                result.status, result.reason = "linked", "existing_link"
            else:
                result.review_version = version
        matches.append(result)
    return matches


def source_snapshot(item):
    return {
        "id": str(item.id),
        "account": item.account_key,
        "source_key": item.source_key,
        "identity": item.source_identity,
        "name": item.name,
        "code": item.code,
        "specification": item.specification,
        "fields": item.match_specification,
        "status": item.source_status,
        "modified_at": item.source_modified_at.isoformat()
        if item.source_modified_at
        else None,
    }


def review_snapshot(match, product):
    return {
        "source": source_snapshot(match.item),
        "has_source_conflict": bool(match.item.match_conflict),
        "source_conflict": match.item.match_conflict_details
        if match.item.match_conflict
        else None,
        "origin_conflict": match.origin.conflict,
        **(
            {"matching_conflict": match.reason}
            if match.reason
            in (
                "source_code_conflict",
                "seed_origin_unverified",
                "seed_identity_conflict",
            )
            else {}
        ),
        "origin_evidence": [
            [entry.source_key, str(entry.product_id), entry.proof]
            for entry in match.origin.entries
        ],
        "target": [str(product.id), product.status, product.catalog_spec_evidence]
        if product
        else None,
    }


def preview_version(ready):
    return content_fingerprint(
        [
            [
                source_snapshot(r.item),
                [r.product.id, r.product.name, r.product.local_sku],
                r.reason,
                r.evidence,
            ]
            for r in ready
        ]
    )


def auto_link_enabled(connection, tables, entity_id):
    settings = tables["business_settings"]
    return bool(
        connection.scalar(
            select(settings.c.catalog_auto_link).where(settings.c.id == entity_id)
        )
    )


def read_auto_links(connection, tables, actor, offset, limit):
    if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    entity, _, _ = business_calendar(connection, tables)
    groups = {key: [] for key in ("auto", "conflict", "pending", "linked")}
    for result in catalog_matches(connection, tables):
        groups[result.status].append(result)
    rows = groups["auto"] + groups["conflict"] + groups["pending"]
    return {
        "enabled": auto_link_enabled(connection, tables, entity),
        "counts": {status: len(results) for status, results in groups.items()},
        "items": [r.public() for r in rows[offset : offset + limit]],
        "next_offset": offset + limit if offset + limit < len(rows) else None,
        "preview_version": preview_version(groups["auto"]),
    }


def review_catalog_link(connection, tables, command, actor, request_id, item_id):
    if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    business_calendar(connection, tables, for_update=True)
    catalog = tables["catalog_item"]
    account = connection.scalar(
        select(catalog.c.source_account_id).where(catalog.c.id == item_id)
    )
    if account is None:
        raise BusinessError("catalog_item_not_found", 404)
    match = next(
        (
            row
            for row in catalog_matches(connection, tables, account_id=account)
            if row.item.id == item_id
        ),
        None,
    )
    if match is None:
        raise BusinessError("catalog_link_review_changed")
    item = match.item
    previous = item.review_context or {}
    submission = {
        "previous_link_id": str(command.expected_link_id),
        "review_version": command.review_version,
        "reason": command.reason,
    }
    product_table = tables["product"]
    if item.linked_product_id == command.product_id and all(
        previous.get(key) == value for key, value in submission.items()
    ):
        product = active_product(connection, product_table, command.product_id)
        return catalog_link_result(product, changed=False)
    if (
        item.link_id != command.expected_link_id
        or match.review_version != command.review_version
    ):
        raise BusinessError("catalog_link_review_changed")
    product = active_product(connection, product_table, command.product_id)
    review = {
        **submission,
        "previous_product_id": str(item.linked_product_id),
        "conflict": match.reason,
        "acknowledged_version": content_fingerprint(review_snapshot(match, product)),
    }
    record_catalog_link(
        connection,
        tables,
        actor,
        request_id,
        item_id,
        product,
        revision=item.link_revision + 1,
        evidence=review_snapshot(match, match.product),
        review=review,
        before_values={
            "product_id": str(match.product.id),
            "name": match.product.name,
            "local_sku": match.product.local_sku,
            "revision": item.link_revision,
        },
    )
    return catalog_link_result(product, changed=True)


def write_auto_links(
    connection, tables, actor, request_id, matches, *, actor_type="user"
):
    for result in matches:
        item = result.item
        proof = {
            "basis": result.reason,
            "source_account_id": str(item.source_account_id),
            "source_key": item.source_key,
            "evidence": result.evidence,
        }
        record_catalog_link(
            connection,
            tables,
            actor,
            request_id,
            item.id,
            result.product,
            evidence=proof,
            actor_type=actor_type,
        )
    return len(matches)


def confirm_auto_links(connection, tables, command, actor, _request_id):
    if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    entity, _, _ = business_calendar(connection, tables, for_update=True)
    journal = tables["audit_log"]
    request_id = f"catalog-auto:{command.request_key}"
    applied = connection.scalar(
        select(journal.c.after_values).where(
            journal.c.request_id == request_id,
            journal.c.action == "settings.catalog.auto.confirm",
            journal.c.entity_id == str(entity),
        )
    )
    if applied is not None:
        if applied["preview_version"] != command.preview_version:
            raise BusinessError("catalog_auto_preview_changed")
        return {**applied, "duplicate": True}
    ready = [r for r in catalog_matches(connection, tables) if r.status == "auto"]
    if preview_version(ready) != command.preview_version:
        raise BusinessError("catalog_auto_preview_changed")
    count = write_auto_links(connection, tables, actor, request_id, ready)
    settings = tables["business_settings"]
    if not auto_link_enabled(connection, tables, entity):
        connection.execute(
            settings.update()
            .where(settings.c.id == entity)
            .values(catalog_auto_link=True)
        )
    values = {
        "preview_version": command.preview_version,
        "linked_count": count,
        "enabled": True,
    }
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        action="settings.catalog.auto.confirm",
        entity_type="business_settings",
        entity_id=entity,
        values=values,
        recorded_at=utc_now(),
    )
    return {**values, "duplicate": False}
