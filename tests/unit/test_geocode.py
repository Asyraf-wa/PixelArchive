from pixelarchive.media import geocode


def test_reverse_finds_nearest_place() -> None:
    kl = geocode.reverse(3.1390, 101.6869)
    assert kl is not None
    assert kl.country_code == "MY"
    assert kl.country == "Malaysia"
    assert kl.state == "Kuala Lumpur"
    assert kl.distance_km < 15

    paris = geocode.reverse(48.8566, 2.3522)
    assert paris is not None
    assert (paris.city, paris.country_code) == ("Paris", "FR")


def test_reverse_without_a_nearby_place() -> None:
    assert geocode.reverse(0.0, -150.0) is None  # middle of the Pacific
    assert geocode.reverse(91.0, 0.0) is None
