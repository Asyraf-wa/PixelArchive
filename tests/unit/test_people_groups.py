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
