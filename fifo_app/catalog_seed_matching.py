"""Use the source identities registered with the original catalog import."""

from pathlib import Path

from pydantic import ValidationError

from fifo_app.bootstrap_catalog import (
    CatalogSeed,
    catalog_seed_fingerprint,
    latest_catalog_seed_receipts,
)
from fifo_app.operations import BusinessError, as_database_time

FIRST_CATALOG_FILE = Path("/etc/fifo/first-catalog.json")


def read_catalog_seed(path, *, account, business_start, timezone):
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise BusinessError("catalog_seed_missing") from None
    except (OSError, UnicodeError):
        raise BusinessError("catalog_seed_unreadable") from None
    try:
        seed = CatalogSeed.model_validate_json(text)
    except ValidationError:
        raise BusinessError("catalog_seed_invalid") from None
    if (
        seed.jingzhi_account,
        as_database_time(seed.business_start_at),
        seed.business_timezone,
    ) != (account, business_start, timezone.key):
        raise BusinessError("catalog_seed_scope_mismatch")
    return seed


def source_identity_matches(expected, observed):
    return (
        bool(observed)
        and expected["productCode"] == observed.get("productCode")
        and all(
            expected.get(field) is None or expected[field] == observed.get(field)
            for field in ("id", "productUid")
        )
    )


def first_catalog_origins(
    connection, tables, seed, *, account_id, matches, observed, reference
):
    receipt = latest_catalog_seed_receipts(connection, tables, (account_id,)).get(
        account_id
    )
    if receipt is None:
        raise BusinessError("catalog_seed_unregistered")
    if receipt.after_values["seed_fingerprint"] != catalog_seed_fingerprint(seed):
        raise BusinessError("catalog_seed_changed")
    registered = receipt.after_values["seed_identities"]
    results = []
    for match in matches:
        item = match.item
        if match.reason != "seed_evidence_pending" or item.source_key not in observed:
            continue
        candidates = registered.get(item.code, ())
        if len(candidates) != 1:
            continue
        target = candidates[0]
        if target["name"] != item.name or not source_identity_matches(
            target["identity"], item.source_identity
        ):
            continue
        results.append(
            {
                "source_account_id": item.source_account_id,
                "source_key": item.source_key,
                "product_id": int(target["product_id"]),
                "proof": {
                    "source": "initial",
                    "reference": reference,
                    "identity": item.source_identity,
                    "seed_receipt_id": str(receipt.id),
                },
            }
        )
    return results
