from pixelarchive.i18n import current_locale, gettext, ngettext, pick_locale


def test_pick_locale_order() -> None:
    assert pick_locale("ms", "en", "en-GB") == "ms"
    assert pick_locale(None, "ms", "en") == "ms"
    assert pick_locale("xx", None, "ms-MY,en;q=0.8") == "ms"
    assert pick_locale(None, None, None) == "en"


def test_translate_with_fallback_and_plurals() -> None:
    token = current_locale.set("ms")
    try:
        assert gettext("Photos") == "Gambar"
        assert gettext("Welcome back, %(name)s!", name="Aina") == "Selamat kembali, Aina!"
        assert gettext("Not a known string") == "Not a known string"
        assert ngettext("%(num)s photo", "%(num)s photos", 3) == "3 gambar"
    finally:
        current_locale.reset(token)
    assert ngettext("%(num)s photo", "%(num)s photos", 1) == "1 photo"
    assert ngettext("%(num)s photo", "%(num)s photos", 2) == "2 photos"
