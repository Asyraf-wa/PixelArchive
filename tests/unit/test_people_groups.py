import numpy as np

from pixelarchive.services.people import _groups


def _faces(sims: list[list[float]]) -> np.ndarray:
    """Unit vectors whose dot products are `sims` (from a Cholesky factor)."""
    m = np.asarray(sims, dtype=np.float64)
    return np.linalg.cholesky(m).astype(np.float32)


def test_small_library_finds_the_one_repeated_person() -> None:
    # Five faces from a real check: faces 2, 3 and 4 are one person (0.45-0.70 alike).
    sims = [
        [1.0, 0.10, 0.20, 0.15, 0.20],
        [0.10, 1.0, 0.07, 0.09, 0.11],
        [0.20, 0.07, 1.0, 0.45, 0.70],
        [0.15, 0.09, 0.45, 1.0, 0.54],
        [0.20, 0.11, 0.70, 0.54, 1.0],
    ]
    labels = _groups(_faces(sims), 0.4)
    assert labels[2] == labels[3] == labels[4]
    assert len({labels[0], labels[1], labels[2]}) == 3


def test_a_stricter_threshold_keeps_faces_apart() -> None:
    sims = [[1.0, 0.45], [0.45, 1.0]]
    assert _groups(_faces(sims), 0.4)[0] == _groups(_faces(sims), 0.4)[1]
    labels = _groups(_faces(sims), 0.6)
    assert labels[0] != labels[1]


def test_limits_follow_the_provider() -> None:
    from pixelarchive.config import Settings
    from pixelarchive.services import people

    s = Settings()
    assert people.limits(s) == people.LIMITS["sface"]
    s.analysis.faces_provider = "insightface"
    assert people.limits(s).match == people.LIMITS["insightface"].match
    s.analysis.faces_match = 0.5  # set by hand: wins over the provider's value
    assert people.limits(s).match == 0.5
    assert people.limits(s).cluster == people.LIMITS["insightface"].cluster


def test_only_faces_from_the_newest_model_are_compared() -> None:
    import uuid

    import numpy as np

    from pixelarchive.db.models import Face
    from pixelarchive.services import people

    def face(dim: int) -> Face:
        return Face(id=uuid.uuid4(), embedding=np.zeros(dim, dtype=np.float32).tobytes())

    old = [face(128), face(128)]
    new = face(512)
    new.id = uuid.UUID(int=max(f.id.int for f in old) + 1)
    assert people._one_model([*old, new]) == [new]
    assert people._one_model(old) == old
