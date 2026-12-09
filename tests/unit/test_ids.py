from pixelarchive.ids import uuid7


def test_uuid7_version_and_variant() -> None:
    u = uuid7()
    assert u.version == 7
    assert u.variant == "specified in RFC 4122"


def test_uuid7_is_time_ordered() -> None:
    ids = [uuid7() for _ in range(200)]
    # Same-millisecond ids are random within the ms, so compare the 48-bit timestamp prefix.
    stamps = [u.int >> 80 for u in ids]
    assert stamps == sorted(stamps)
    assert len(set(ids)) == len(ids)
