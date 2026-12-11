import pytest
import pyvips

from pixelarchive.media import redact
from pixelarchive.services import sensitive


@pytest.mark.parametrize(
    "text",
    [
        "No. K/P: 900101-14-5678",
        "900101 14 5678",
        "MyKad 900101145678",
    ],
)
def test_finds_ic_numbers(text: str) -> None:
    assert sensitive.kind_of(text) == sensitive.MY_IC


def test_leap_day_in_either_century() -> None:
    assert sensitive.kind_of("000229-14-1234") == sensitive.MY_IC  # 2000 was a leap year
    assert sensitive.kind_of("010229-14-1234") == ""  # neither 1901 nor 2001 was


@pytest.mark.parametrize(
    "text",
    [
        "901301-14-5678",  # month 13
        "900132-14-5678",  # day 32
        "900101-00-5678",  # no such place code
        "900101-17-5678",
        "900101-14-56789",  # too long
        "Tel 012-345 6789",
        "Resit 202612110830",  # a date and time: month 26
        "SELAMAT DATANG KE PANTAI CENANG",
    ],
)
def test_ignores_look_alikes(text: str) -> None:
    assert sensitive.kind_of(text) == ""


def test_cards_need_a_valid_check_digit() -> None:
    assert sensitive.kind_of("Kad 4111 1111 1111 1111") == sensitive.CARD
    assert sensitive.kind_of("4111-1111-1111-1111") == sensitive.CARD
    assert sensitive.kind_of("4111 1111 1111 1112") == ""
    assert sensitive.kind_of("0000 0000 0000 0000") == ""


def test_mask_keeps_the_rest_of_the_line() -> None:
    assert sensitive.mask("No. K/P: 900101-14-5678 (Ali)") == "No. K/P: ••••••-••-•••• (Ali)"
    assert sensitive.mask("4111 1111 1111 1111") == "•••• •••• •••• ••••"
    assert sensitive.mask("Bilik 12, tingkat 3") == "Bilik 12, tingkat 3"
    both = sensitive.find("A 900101-14-5678 B 4111111111111111")
    assert [f.kind for f in both] == [sensitive.MY_IC, sensitive.CARD]


def _gradient(w: int = 200, h: int = 100) -> pyvips.Image:
    x = pyvips.Image.xyz(w, h)[0]
    band = (x * 255 / w).cast("uchar")
    return band.bandjoin([band, band]).copy(interpretation="srgb")


def test_redact_blacks_out_ids_and_pixelates_faces() -> None:
    img = _gradient()
    out = redact.apply(
        img,
        [
            redact.Region("id", (0.1, 0.1, 0.2, 0.2)),
            redact.Region("face", (0.6, 0.2, 0.3, 0.6)),
        ],
    )
    assert (out.width, out.height) == (img.width, img.height)
    assert out(40, 20) == [0.0, 0.0, 0.0]  # inside the ID box
    assert out(5, 90) == img(5, 90)  # outside both: untouched
    # The face is a few flat blocks: a row across it holds few values, the gradient many.
    before = {img(x, 50)[0] for x in range(125, 175)}
    after = {out(x, 50)[0] for x in range(125, 175)}
    assert len(before) > 30
    assert len(after) <= 8


def test_cards_need_a_number_and_card_words() -> None:
    assert sensitive.is_card(["KAD PENGENALAN", "MALAYSIA", "900101-14-5678", "ALI BIN ABU"])
    assert sensitive.is_card(["80000 KENINGAU WARGANEGARA", "900101-14-5678"])
    assert sensitive.is_card(["4111 1111 1111 1111", "VALID THRU 12/29"])
    assert not sensitive.is_card(["No. K/P: 900101-14-5678", "Borang permohonan"])  # a form
    assert not sensitive.is_card(["KAD PENGENALAN", "sila bawa semasa mengundi"])  # no number


def test_a_card_is_pixelated_whole() -> None:
    img = _gradient()
    out = redact.apply(img, [redact.Region("card", (0.0, 0.0, 1.0, 1.0))])
    row = {out(x, 50)[0] for x in range(img.width)}
    assert len(row) <= redact.CARD_BLOCKS
