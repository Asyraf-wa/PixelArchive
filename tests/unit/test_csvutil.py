from pixelarchive.services.csvutil import cell


def test_formulas_are_neutralised() -> None:
    assert cell("=SUM(A1)") == "'=SUM(A1)"
    assert cell("+60 12") == "'+60 12"
    assert cell("-1") == "'-1"
    assert cell("@user") == "'@user"
    assert cell("pantai") == "pantai"
    assert cell(None) == ""
    assert cell(3) == "3"
