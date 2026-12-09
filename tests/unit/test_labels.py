from pixelarchive.analysis.base import DetectionOut, tags_from_detections
from pixelarchive.analysis.labels import MS, all_names, canonical, translate


def test_old_coco_spellings_are_mapped() -> None:
    assert canonical(" PottedPlant ") == "potted plant"
    assert canonical("tvmonitor") == "tv"
    assert canonical("Dining  Table") == "dining table"
    assert len(MS) == 80


def test_translations() -> None:
    assert translate("car", "ms") == "kereta"
    assert translate("car", "en") == "car"
    assert translate("something new", "ms") == "something new"
    assert all_names("zebra") == ["zebra"]  # same word in both languages
    assert all_names("dog") == ["dog", "anjing"]


def test_tags_keep_best_confidence() -> None:
    found = [
        DetectionOut("person", (0, 0, 1, 1), 0.6),
        DetectionOut("person", (0, 0, 1, 1), 0.9),
        DetectionOut("pottedplant", (0, 0, 1, 1), 0.7),
    ]
    tags = tags_from_detections(found)
    assert [(t.name, t.confidence) for t in tags] == [("person", 0.9), ("potted plant", 0.7)]
