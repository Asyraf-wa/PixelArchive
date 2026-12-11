from pixelarchive.analysis.ocr.tesseract import lines_from_tsv

HEAD = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def _w(line: int, n: int, left: int, conf: float, text: str) -> str:
    return f"5\t1\t1\t1\t{line}\t{n}\t{left}\t{100 * line}\t80\t40\t{conf}\t{text}"


def test_words_become_lines_with_boxes() -> None:
    tsv = "\n".join(
        [
            HEAD,
            "4\t1\t1\t1\t1\t0\t100\t100\t300\t40\t-1\t",
            _w(1, 1, 100, 96, "Selamat"),
            _w(1, 2, 200, 90, "Datang"),
            _w(2, 1, 100, 30, "blur"),  # unsure: dropped
            _w(3, 1, 100, 95, "~;|"),  # punctuation noise: dropped
            _w(4, 1, 100, 91, "No."),
            _w(4, 2, 190, 93, "12"),
        ]
    )
    lines = lines_from_tsv(tsv, 1000, 500, 0.6)
    assert [x.text for x in lines] == ["Selamat Datang", "No. 12"]
    first = lines[0]
    assert first.confidence == 0.93
    assert first.bbox == (0.1, 0.2, 0.18, 0.08)


def test_empty_output() -> None:
    assert lines_from_tsv(HEAD + "\n", 100, 100, 0.6) == []
