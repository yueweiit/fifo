"""Load confirmed stores, physical products and Jingzhi sale SKUs into a ledger."""

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert

from fifo_app.access import NEW_LOGIN
from fifo_app.catalog_management import ensure_initial_sku_rule
from fifo_app.contracts import Quantity, Sku
from fifo_app.database import Tables, create_db_engine, database_url
from fifo_app.jingzhi_client import content_fingerprint
from fifo_app.master_data import reject_retired_catalog_skus
from fifo_app.operations import (
    BusinessError,
    active_actor,
    as_database_time,
    audit,
    business_calendar,
    utc_now,
    write_transaction,
)
from fifo_app.store_currency import TRADE_CURRENCIES

Platform = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
]
ShopUid = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class SeedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoreSeed(SeedModel):
    platform: Platform
    shop_uid: ShopUid
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=192)
    ]
    currency: Annotated[
        str,
        StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z]{3}$"),
    ]
    currency_from: Annotated[date, Field(ge=date(1000, 1, 1))]


class JingzhiIdentitySeed(SeedModel):
    productCode: Sku
    id: Sku | None = None
    productUid: Sku | None = None

    @model_validator(mode="after")
    def require_original_identifier(self) -> Self:
        if self.id is None and self.productUid is None:
            raise ValueError("Supply an original Jingzhi ID or UID")
        return self


class ProductSeed(SeedModel):
    sku: Sku
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    jingzhi_identity: JingzhiIdentitySeed | None = None


class SkuComponentSeed(SeedModel):
    product_sku: Sku
    role: Literal["sale", "gift"]
    units_per_pack: Quantity


class SkuRuleSeed(SeedModel):
    platform: Platform
    shop_uid: ShopUid
    sales_sku: Sku
    components: Annotated[list[SkuComponentSeed], Field(min_length=1)]


class CatalogSeed(SeedModel):
    business_start_at: AwareDatetime
    business_timezone: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
    ]
    jingzhi_account: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ] = "default"
    stores: Annotated[list[StoreSeed], Field(min_length=1)]
    products: Annotated[list[ProductSeed], Field(min_length=1)]
    sku_rules: Annotated[list[SkuRuleSeed], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        try:
            timezone = ZoneInfo(self.business_timezone)
            business_date = self.business_start_at.astimezone(timezone).date()
        except (ZoneInfoNotFoundError, ValueError, OverflowError):
            raise ValueError("Invalid business timezone or start time") from None
        if any(
            item.currency not in TRADE_CURRENCIES or item.currency_from > business_date
            for item in self.stores
        ):
            raise ValueError(
                "Each store needs a supported currency covering the business start date"
            )
        stores = {(item.platform, item.shop_uid) for item in self.stores}
        products = {item.sku for item in self.products}
        rules = {
            (item.platform, item.shop_uid, item.sales_sku) for item in self.sku_rules
        }
        if (len(stores), len(products), len(rules)) != (
            len(self.stores),
            len(self.products),
            len(self.sku_rules),
        ):
            raise ValueError("Duplicate store, product or sales SKU")
        for rule in self.sku_rules:
            parts = {(part.product_sku, part.role) for part in rule.components}
            if (rule.platform, rule.shop_uid) not in stores or any(
                sku not in products for sku, _ in parts
            ):
                raise ValueError(
                    "Each sales SKU must reference a listed store and listed products"
                )
            if len(parts) != len(rule.components):
                raise ValueError("Duplicate sales SKU component")
        return self


def catalog_seed_fingerprint(seed):
    return content_fingerprint(seed.model_dump(mode="json"))


def latest_catalog_seed_receipts(connection, tables, account_ids):
    journal = tables["audit_log"]
    source_id = journal.c.after_values["source_account_id"].as_string()
    query = (
        select(journal.c.id, journal.c.after_values)
        .where(
            journal.c.action == "settings.catalog.bootstrap",
            journal.c.entity_type == "business_settings",
            source_id.in_([str(value) for value in account_ids]),
        )
        .order_by(journal.c.id.desc())
    )
    receipts = {}
    for row in connection.execute(query):
        receipts.setdefault(int(row.after_values["source_account_id"]), row)
    return receipts


def initialize_catalog(connection, tables, seed: CatalogSeed, login_name: str):
    now = utc_now()
    start_at = as_database_time(seed.business_start_at)
    settings, users = (tables[name] for name in ("business_settings", "app_user"))
    first = connection.scalar(select(settings.c.id).limit(1).with_for_update()) is None
    create_actor = (
        first
        and connection.scalar(
            select(users.c.id).where(users.c.login_name == login_name)
        )
        is None
    )
    if create_actor:
        connection.execute(
            insert(users)
            .values(
                login_name=login_name,
                display_name=login_name,
                status="active",
                locale="zh-CN",
            )
            .on_duplicate_key_update(id=users.c.id)
        )
    actor = active_actor(connection, tables, login_name)
    if first:
        connection.execute(
            insert(settings)
            .values(
                id=1,
                business_start_at=start_at,
                business_timezone=seed.business_timezone,
                activated_by=actor,
                activated_at=now,
            )
            .on_duplicate_key_update(id=settings.c.id)
        )
    entity, ledger_start, timezone = business_calendar(
        connection, tables, for_update=True
    )
    if (
        create_actor
        and connection.scalar(
            select(settings.c.activated_by).where(settings.c.id == entity)
        )
        != actor
    ):
        raise BusinessError("catalog_initial_actor_conflict")
    if (ledger_start, timezone.key) != (start_at, seed.business_timezone):
        raise BusinessError("catalog_business_settings_conflict")

    reject_retired_catalog_skus(
        connection, tables, [item.sku for item in seed.products]
    )
    created = Counter()

    def ensure(name, key, required, extra=None):
        table = tables[name]
        row = (
            connection.execute(select(table).filter_by(**key)).mappings().one_or_none()
        )
        if row is None:
            created[name] += 1
            return connection.execute(
                table.insert().values(**key, **required, **(extra or {}))
            ).inserted_primary_key[0], True
        if any(row[field] != value for field, value in required.items()):
            raise BusinessError(f"catalog_{name}_conflict")
        return row["id"], False

    source_account_id, _ = ensure(
        "source_account",
        {"source_code": "jingzhi", "account_key": seed.jingzhi_account},
        {"active": 1},
    )
    stores = {}
    for item in seed.stores:
        store_id, _ = ensure(
            "store",
            {
                "entity_id": entity,
                "platform": item.platform,
                "external_store_id": item.shop_uid,
            },
            {"name": item.name, "active": 1},
        )
        stores[item.platform, item.shop_uid] = store_id
        ensure(
            "store_currency_revision",
            {"store_id": store_id, "revision": 1},
            {"currency": item.currency, "effective_from": item.currency_from},
            {
                "recorded_by": actor,
                "recorded_at": now,
                "request_key": "initial-store-currency",
            },
        )

    products = {
        item.sku: ensure(
            "product", {"local_sku": item.sku}, {"name": item.name, "status": "active"}
        )[0]
        for item in seed.products
    }
    for rule in seed.sku_rules:
        parts = {
            (products[item.product_sku], item.role, item.units_per_pack)
            for item in rule.components
        }
        _, new = ensure_initial_sku_rule(
            connection,
            tables,
            stores[rule.platform, rule.shop_uid],
            rule.sales_sku,
            start_at,
            parts,
        )
        if new:
            created["sku_rule"] += 1
            created["sku_component"] += len(parts)

    fingerprint = catalog_seed_fingerprint(seed)
    receipts = latest_catalog_seed_receipts(connection, tables, (source_account_id,))
    receipt = receipts.get(source_account_id)
    if (
        receipt is None
        or receipt.after_values["seed_fingerprint"] != fingerprint
        or created
    ):
        identities = defaultdict(list)
        for item in seed.products:
            identity = item.jingzhi_identity
            if identity is not None:
                identities[identity.productCode].append(
                    {
                        "product_id": str(products[item.sku]),
                        "name": item.name,
                        "identity": identity.model_dump(),
                    }
                )
        audit(
            connection,
            tables,
            request_id=uuid4().hex,
            actor_id=actor,
            action="settings.catalog.bootstrap",
            entity_type="business_settings",
            entity_id=entity,
            values={
                **created,
                "source_account_id": str(source_account_id),
                "seed_fingerprint": fingerprint,
                "seed_identities": dict(identities),
            },
            recorded_at=now,
        )
    return dict(created)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--file", type=Path, required=True, help="Confirmed UTF-8 JSON seed file"
    )
    parser.add_argument(
        "--database", help="Expected database name when applying the seed"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Write the seed in one transaction"
    )
    args = parser.parse_args()
    try:
        seed = CatalogSeed.model_validate_json(
            args.file.read_text(encoding="utf-8-sig")
        )
        login_name = TypeAdapter(NEW_LOGIN).validate_python(
            os.environ.get("FIFO_ACTOR_LOGIN", "fifo-dev")
        )
    except ValidationError as error:
        for item in error.errors(
            include_input=False, include_url=False, include_context=False
        ):
            print(f"{'.'.join(map(str, item['loc'])) or 'file'}: {item['msg']}")
        parser.exit(2, "Master data validation failed.\n")
    except (OSError, UnicodeError):
        parser.exit(2, "Could not read the seed file.\n")
    if not args.apply:
        print(
            json.dumps(
                {
                    "stores": len(seed.stores),
                    "products": len(seed.products),
                    "sku_rules": len(seed.sku_rules),
                }
            )
        )
        return
    url = database_url()
    if args.database != url.database:
        parser.exit(2, "Set --database to the intended database name.\n")
    engine = create_db_engine(url)
    try:
        tables = Tables(engine)
        result = write_transaction(
            engine,
            lambda connection: initialize_catalog(connection, tables, seed, login_name),
        )
    except BusinessError as error:
        parser.exit(2, f"Initialization failed ({error.code}).\n")
    finally:
        engine.dispose()
    print(json.dumps({"created": result}))


if __name__ == "__main__":
    main()
