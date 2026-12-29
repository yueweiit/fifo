"""Match catalog identities recorded during an earlier import."""


def source_identity_matches(expected, observed):
    return (
        bool(observed)
        and expected["productCode"] == observed.get("productCode")
        and all(
            expected.get(field) is None or expected[field] == observed.get(field)
            for field in ("id", "productUid")
        )
    )
