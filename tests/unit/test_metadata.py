from datetime import UTC, datetime

import pytest

from pixelarchive.media.metadata import parse_exif_datetime, to_metadata


@pytest.mark.parametrize(
    ("value", "tz", "expected", "known"),
    [
        ("2024:03:12 14:05:33+08:00", "UTC", datetime(2024, 3, 12, 6, 5, 33, tzinfo=UTC), True),
        ("2024:03:12 14:05:33Z", "UTC", datetime(2024, 3, 12, 14, 5, 33, tzinfo=UTC), True),
        (
            "2024:03:12 14:05:33.25-0500",
            "UTC",
            datetime(2024, 3, 12, 19, 5, 33, 250000, tzinfo=UTC),
            True,
        ),
        (
            "2024:03:12 14:05:33",
            "Asia/Kuala_Lumpur",
            datetime(2024, 3, 12, 6, 5, 33, tzinfo=UTC),
            False,
        ),
        ("2024:03:12 14:05:33", "UTC", datetime(2024, 3, 12, 14, 5, 33, tzinfo=UTC), False),
        ("2024-03-12", "UTC", datetime(2024, 3, 12, tzinfo=UTC), False),
    ],
)
def test_parse_exif_datetime(value: str, tz: str, expected: datetime, known: bool) -> None:
    assert parse_exif_datetime(value, tz) == (expected, known)


@pytest.mark.parametrize("bad", ["0000:00:00 00:00:00", "", "garbage", "1700:01:01 00:00:00", 12])
def test_parse_exif_datetime_rejects_junk(bad: object) -> None:
    assert parse_exif_datetime(bad) is None


def test_to_metadata_maps_fields() -> None:
    md = to_metadata(
        {
            "ExifIFD:DateTimeOriginal": "2024:03:12 14:05:33",
            "ExifIFD:OffsetTimeOriginal": "+08:00",
            "IFD0:Make": "Canon ",
            "IFD0:Model": "EOS R6",
            "ExifIFD:ISO": 400,
            "ExifIFD:FNumber": 2.8,
            "Composite:GPSLatitude": -6.2,
            "Composite:GPSLongitude": 106.8,
            "IFD0:Orientation": 6,
            "XMP-dc:Creator": ["A", "B"],
            "IPTC:Keywords": ["launch", "2024", "launch"],
        }
    )
    assert md.taken_at == datetime(2024, 3, 12, 6, 5, 33, tzinfo=UTC)
    assert md.offset_known
    assert md.taken_at_source == "ExifIFD:DateTimeOriginal"
    assert (md.camera_make, md.camera_model, md.iso, md.f_number) == ("Canon", "EOS R6", 400, 2.8)
    assert (md.gps_lat, md.gps_lon) == (-6.2, 106.8)
    assert md.orientation == 6
    assert md.artist == "A, B"
    assert md.keywords == ["2024", "launch"]


def test_gps_zero_zero_is_ignored() -> None:
    md = to_metadata({"Composite:GPSLatitude": 0, "Composite:GPSLongitude": 0})
    assert md.gps_lat is None


def test_quicktime_dates_are_utc() -> None:
    md = to_metadata(
        {"QuickTime:CreateDate": "2024:03:12 14:05:33"}, default_tz="Asia/Kuala_Lumpur"
    )
    assert md.taken_at == datetime(2024, 3, 12, 14, 5, 33, tzinfo=UTC)
    assert md.offset_known


def test_no_date() -> None:
    md = to_metadata({"IFD0:Make": "X"})
    assert md.taken_at is None
