"""El token y la dirección de un enlace de pago suelto (HR-525), sin frappe."""

import pytest

from kamra_uy.pure import link_page
from kamra_uy.pure import loose_link as rules

KEY, LINK = "clave-de-prueba", "8c3d1e22-1111-4222-8333-666666666666"
TEMPLATE = "https://web.example.com/{lang}/reserva/pagar"


def test_the_token_is_only_good_for_its_link_its_property_and_this_site():
    token = rules.make_token(KEY, "HR-A", LINK)
    assert rules.parse_token(KEY, ["HR-B", "HR-A"], token) == ("HR-A", LINK)
    other = LINK.replace("8c3d", "8c3e")
    for key, codes, wrong in ((KEY, ["HR-B"], token), ("otra", ["HR-A"], token), (KEY, [], token), (KEY, ["HR-A"], None),
                              (KEY, ["HR-A"], token.replace(LINK, other))):
        assert rules.parse_token(key, codes, wrong) is None


def test_neither_token_opens_the_other_page():
    loose, booking = rules.make_token(KEY, "HR-A", LINK), link_page.make_token(KEY, LINK, 0)
    assert link_page.parse_token(KEY, loose) is None
    assert not rules.is_token(booking)
    sig = booking.rsplit(".", 1)[1]
    assert rules.parse_token(KEY, ["HR-A", "0", ""], f"{LINK}.{sig}") is None


def test_a_link_that_is_not_of_core_has_no_token():
    with pytest.raises(ValueError):
        rules.make_token(KEY, "HR-A", "plink_TEST1")


def test_the_page_is_on_the_same_website_in_its_language():
    assert rules.page(TEMPLATE, "es") == "https://web.example.com/es/pago"
    assert rules.page(f" {TEMPLATE} ", "pt-BR") == "https://web.example.com/pt/pago"
    for wrong in (None, "", "http://web.example.com/{lang}/reserva/pagar", "https://web.example.com/{lang}/otra"):
        assert rules.page(wrong, "es") is None
