"""Record independently verified specifications and Jingzhi identities."""

import csv
from io import StringIO
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    model_validator,
)
from sqlalchemy import select

from fifo_app.access import CATALOG_LINK_MANAGE
from fifo_app.contracts import Sku
from fifo_app.jingzhi_client import catalog_key
from fifo_app.operations import (
    BusinessError,
    audit,
    business_calendar,
    has_permission,
    utc_now,
)

SPEC_FIELDS = ("model", "color", "texture")
EMPTY_SPEC_VALUES = {"-", "--", "—", "n/a", "null", "unknown", "未知", "未填写"}
MAX_ROWS = 1000
COLUMNS = {
    "内部SKU": "sku",
    "商品名称": "name",
    "来源": "source",
    "来源依据": "reference",
    "型号": "model",
    "颜色": "color",
    "材质": "texture",
    "精致账号": "account",
    "精致ID": "source_id",
    "精致UID": "source_uid",
    "精致商品编码": "source_code",
}
SOURCE_NAMES = {"旧系统": "legacy", "首批资料": "initial"}
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
SourceKeyPart = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


def known_specification(values):
    return {
        field: values[field]
        for field in SPEC_FIELDS
        if values.get(field) and values[field].casefold() not in EMPTY_SPEC_VALUES
    }


class CatalogEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(min_length=1, max_length=262144)]


class EvidenceRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: Sku
    name: Text
    source: Literal["legacy", "initial"]
    reference: Text
    model: Text | None = None
    color: Text | None = None
    texture: Text | None = None
    account: SourceKeyPart | None = None
    source_id: SourceKeyPart | None = None
    source_uid: SourceKeyPart | None = None
    source_code: SourceKeyPart | None = None

    @model_validator(mode="after")
    def require_proof(self) -> Self:
        if any((self.account, self.source_id, self.source_uid, self.source_code)):
            if not (
                self.account
                and self.source_code
                and (self.source_id or self.source_uid)
            ):
                raise ValueError("Supply the original Jingzhi identity and its account")
        elif not self.specification():
            raise ValueError(
                "Supply independently verified specifications or an original identity"
            )
        return self

    def specification(self) -> dict:
        fields = known_specification(
            {field: getattr(self, field) for field in SPEC_FIELDS}
        )
        return (
            {"fields": fields, "source": self.source, "reference": self.reference}
            if fields
            else {}
        )


class CatalogEvidenceError(BusinessError):
    def __init__(self, code: str, line: int):
        super().__init__(code, 422)
        self.line = line


def parse_evidence(text):
    clean = text.lstrip("\ufeff")
    first = clean.splitlines()[0] if clean else ""
    reader = csv.reader(
        StringIO(clean), delimiter="\t" if "\t" in first else ",", strict=True
    )
    rows = []
    try:
        headings = [value.strip().replace(" ", "") for value in next(reader, [])]
        names = [COLUMNS.get(value, value) for value in headings]
        if (
            not {"sku", "name", "source", "reference"}.issubset(names)
            or len(set(names)) != len(names)
            or any(value not in EvidenceRow.model_fields for value in names)
        ):
            raise CatalogEvidenceError("catalog_evidence_header", 1)
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue
            if len(rows) == MAX_ROWS or len(cells) != len(names):
                raise CatalogEvidenceError("catalog_evidence_row", reader.line_num)
            values = {
                name: cell.strip()
                for name, cell in zip(names, cells, strict=True)
                if cell.strip()
            }
            source = values.get("source")
            if source in SOURCE_NAMES:
                values["source"] = SOURCE_NAMES[source]
            try:
                rows.append((reader.line_num, EvidenceRow.model_validate(values)))
            except ValidationError:
                raise CatalogEvidenceError(
                    "catalog_evidence_row", reader.line_num
                ) from None
    except csv.Error:
        raise CatalogEvidenceError("catalog_evidence_row", reader.line_num) from None
    if not rows:
        raise CatalogEvidenceError("catalog_evidence_empty", 1)
    return rows


def record_catalog_origin(
    connection, tables, actor, request_id, values, recorded_at, *, actor_type="user"
):
    connection.execute(tables["catalog_origin_evidence"].insert().values(**values))
    audit(
        connection,
        tables,
        request_id=request_id,
        actor_id=actor,
        actor_type=actor_type,
        action="settings.catalog.evidence.origin",
        entity_type="product",
        entity_id=values["product_id"],
        values={
            "source_account_id": str(values["source_account_id"]),
            "source_key": values["source_key"],
            **values["proof"],
        },
        recorded_at=recorded_at,
    )


def import_catalog_evidence(connection, tables, command, actor, request_id):
    if not has_permission(connection, tables, actor, CATALOG_LINK_MANAGE):
        raise BusinessError("workspace_permission_denied", 403)
    rows = parse_evidence(command.text)
    business_calendar(connection, tables, for_update=True)
    product, origin, account = (
        tables[name]
        for name in ("product", "catalog_origin_evidence", "source_account")
    )
    products = {
        row.local_sku: row
        for row in connection.execute(
            select(
                product.c.id,
                product.c.local_sku,
                product.c.name,
                product.c.catalog_spec_evidence,
            ).where(
                product.c.status == "active",
                product.c.local_sku.in_({row.sku for _, row in rows}),
            )
        )
    }
    accounts = dict(
        connection.execute(
            select(account.c.account_key, account.c.id).where(
                account.c.source_code == "jingzhi", account.c.active.is_(True)
            )
        ).all()
    )
    specs, origins = {}, {}
    for number, row in rows:
        target = products.get(row.sku)
        if target is None or target.name != row.name:
            raise CatalogEvidenceError("catalog_evidence_product", number)
        specification = row.specification()
        if specification:
            previous = specs.setdefault(target.id, (target, specification, number))[1]
            if previous["fields"] != specification["fields"]:
                raise CatalogEvidenceError("catalog_evidence_conflict", number)
        if row.account is not None:
            account_id = accounts.get(row.account)
            if account_id is None:
                raise CatalogEvidenceError("catalog_evidence_account", number)
            identity = {
                "id": row.source_id,
                "productUid": row.source_uid,
                "productCode": row.source_code,
            }
            key = account_id, catalog_key(identity)
            proof = {
                "source": row.source,
                "reference": row.reference,
                "identity": identity,
            }
            if origins.setdefault(key, (target.id, proof, number))[0] != target.id:
                raise CatalogEvidenceError("catalog_evidence_conflict", number)

    now = utc_now()
    specifications_updated = origins_added = 0
    for target, specification, number in specs.values():
        previous = (target.catalog_spec_evidence or {}).get("fields", {})
        proposed = specification["fields"]
        common = previous.keys() & proposed.keys()
        if any(previous[field] != proposed[field] for field in common):
            raise CatalogEvidenceError("catalog_evidence_conflict", number)
        if proposed.keys() <= previous.keys():
            continue
        if not previous.keys() <= proposed.keys():
            raise CatalogEvidenceError("catalog_evidence_incomplete", number)
        connection.execute(
            product.update()
            .where(product.c.id == target.id)
            .values(catalog_spec_evidence=specification)
        )
        audit(
            connection,
            tables,
            request_id=request_id,
            actor_id=actor,
            action="settings.catalog.evidence.specification",
            entity_type="product",
            entity_id=target.id,
            before_values=target.catalog_spec_evidence,
            values=specification,
            recorded_at=now,
        )
        specifications_updated += 1

    if origins:
        existing = {
            (row.source_account_id, row.source_key): row.product_id
            for row in connection.execute(
                select(origin).where(
                    origin.c.source_key.in_({key for _, key in origins})
                )
            )
        }
        for (account_id, key), (product_id, proof, number) in origins.items():
            previous = existing.get((account_id, key))
            if previous is not None:
                if previous != product_id:
                    raise CatalogEvidenceError("catalog_evidence_conflict", number)
                continue
            record_catalog_origin(
                connection,
                tables,
                actor,
                request_id,
                {
                    "source_account_id": account_id,
                    "source_key": key,
                    "product_id": product_id,
                    "proof": proof,
                },
                now,
            )
            origins_added += 1
    return {
        "specifications_updated": specifications_updated,
        "origins_added": origins_added,
    }
