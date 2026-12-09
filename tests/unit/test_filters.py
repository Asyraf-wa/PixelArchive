import uuid
from datetime import date

from pixelarchive.services.filters import Filters


def test_parse_and_round_trip() -> None:
    cid = uuid.uuid4()
    q = {
        "year": "2024",
        "month": "2024-03",
        "from": "2024-01-02",
        "to": "2024-12-31",
        "camera": " EOS R6 ",
        "orientation": "portrait",
        "mp": "12",
        "format": "JPEG",
        "collection": str(cid),
        "gps": "1",
        "bbox": "1,100,4,103",
        "trash": "1",
    }
    f = Filters.from_query(q)
    assert f.year == 2024
    assert f.month == "2024-03"
    assert f.date_from == date(2024, 1, 2)
    assert f.date_to == date(2024, 12, 31)
    assert f.camera == "EOS R6"
    assert f.format == "jpeg"
    assert f.orientation == "portrait"
    assert f.min_mp == 12
    assert f.collection == cid
    assert f.gps is True
    assert f.trash
    assert f.bbox == (1, 100, 4, 103)
    assert Filters.from_query(f.to_query()) == f


def test_bad_values_are_dropped() -> None:
    f = Filters.from_query(
        {
            "year": "abc",
            "month": "2024-13",
            "from": "yesterday",
            "orientation": "diagonal",
            "mp": "-3",
            "collection": "nope",
            "gps": "maybe",
            "bbox": "5,0,1,1",
        }
    )
    assert f == Filters()
    assert not f.active
    assert f.qs() == ""


def test_without_and_qs() -> None:
    f = Filters(year=2024, camera="X")
    assert f.without("year") == Filters(camera="X")
    assert f.qs(cursor="abc") == "?year=2024&camera=X&cursor=abc"
    assert f.qs(cursor="") == "?year=2024&camera=X"
