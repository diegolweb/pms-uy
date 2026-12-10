"""La página «Pagar tu reserva» (HR-418), sin frappe: el token firmado del enlace, su dirección y el orden de los rechazos.

Es dinero: un token que se pudiera alterar (otro enlace, otra foto de lo pagado) o un rechazo fuera de su orden cobraría
lo que no toca. Una prueba por comportamiento (handoff §4.1 y el orden de D-S418-3).
"""

from datetime import UTC, datetime

import pytest

from kamra_uy.pure import link_page as rules

KEY = "clave-de-cifrado-del-sitio-de-prueba"
LINK = "0b0c1d2e-1111-4222-8333-777777777777"
OTHER = "0b0c1d2e-1111-4222-8333-888888888888"
TEMPLATE = "https://web.example.com/{lang}/reserva/pagar"


def test_a_token_reads_back_its_link_and_what_was_paid() -> None:
    token = rules.make_token(KEY, LINK, rules.paid_cents(1810.0))
    assert token.startswith(f"{LINK}.181000.") and len(token.rsplit(".", 1)[1]) == 32
    assert rules.parse_token(KEY, token) == (LINK, 181000)
    assert rules.parse_token(KEY, f"  {token} ") == (LINK, 181000)


def test_altering_the_link_the_paid_cents_or_the_signature_makes_it_invalid() -> None:
    token = rules.make_token(KEY, LINK, 50000)
    link, cents, sig = token.split(".")
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    for wrong in (f"{OTHER}.{cents}.{sig}", f"{link}.50001.{sig}", f"{link}.0.{sig}", f"{link}.{cents}.{flipped}",
                  rules.make_token("otra-clave", LINK, 50000), token.upper(), token + "0", "", "nada", None, 12):
        assert rules.parse_token(KEY, wrong) is None, wrong


def test_a_link_that_is_not_one_of_core_gets_no_token() -> None:
    for wrong in ("link-1", "plink_TEST0000000000", ""):
        with pytest.raises(ValueError):
            rules.make_token(KEY, wrong, 0)
    with pytest.raises(ValueError):
        rules.make_token(KEY, LINK, -1)


@pytest.mark.parametrize("value,cents", [(0, 0), (None, 0), (1810.0, 181000), (0.1 + 0.2, 30), (12.345, 1235),
                                         ("99.99", 9999), ("nope", 0), (float("nan"), 0), (float("inf"), 0)])
def test_paid_cents_rounds_to_whole_cents(value, cents) -> None:
    assert rules.paid_cents(value) == cents


def test_the_page_url_carries_the_token_only_in_the_fragment_and_in_the_language_of_the_booking() -> None:
    token = rules.make_token(KEY, LINK, 0)
    assert rules.page_url(TEMPLATE, token, "pt") == f"https://web.example.com/pt/reserva/pagar#t={token}"
    assert rules.page_url(TEMPLATE, token, "en-GB") == f"https://web.example.com/en/reserva/pagar#t={token}"
    assert rules.page_url(f" {TEMPLATE} ", token, "de") == f"https://web.example.com/es/reserva/pagar#t={token}"
    assert rules.page_url(TEMPLATE, token, None).startswith("https://web.example.com/es/")


@pytest.mark.parametrize("template", [None, "", 5, "http://web.example.com/{lang}/reserva/pagar",
                                      "https://web.example.com/es/reserva/pagar", "https://web.example.com/{lang}/x?a=1",
                                      "https://web.example.com/{lang}/x#t=", "https://{lang}.example.com/x",
                                      "https://web.example.com/{lang}/re serva", "https:///{lang}/x"])
def test_without_a_valid_template_there_is_no_page_and_the_desk_keeps_mercado_pago(template) -> None:
    assert rules.page_url(template, rules.make_token(KEY, LINK, 0), "es") is None


def test_without_a_token_of_its_form_there_is_no_page() -> None:
    assert rules.page_url(TEMPLATE, "otra-cosa", "es") is None
    assert rules.page_url(TEMPLATE, None, "es") is None


@pytest.mark.parametrize("status,folio,code", [
    ("Cancelled", "Open", "cancelled"), ("No Show", "Closed", "cancelled"), ("Confirmed", "Closed", "closed"),
    ("Pending Payment", "Open", None), ("Checked In", "Open", None),
])
def test_the_local_refusals_go_first_cancelled_then_closed(status, folio, code) -> None:
    assert rules.local_refusal(status, folio) == code


@pytest.mark.parametrize("link_status,expired,paid_now,code", [
    ("paid", True, 999, "paid"),  # pagado gana a todo lo que sigue
    ("expired", False, 999, "expired"),
    ("cancelled", False, 0, "expired"),
    ("pending", True, 999, "expired"),  # caducado gana a paid_since
    ("pending", False, 500.01, "paid_since"),
    ("pending", False, 500.004, None),  # medio céntimo no es un pago
    (None, False, 500.01, "paid_since"),  # sin core, paid_since se sabe igual
    (None, False, 500, "unavailable"),
    ("pending", False, 400, None),  # una devolución después: sigue pagable
])
def test_the_remote_refusals_keep_their_order(link_status, expired, paid_now, code) -> None:
    assert rules.remote_refusal(link_status, expired, paid_now, 50000) == code


def test_paid_since_ignores_what_is_not_a_number() -> None:
    assert rules.paid_since("nope", 0) is False
    assert rules.paid_since(float("nan"), 0) is False


def test_expiry_is_read_with_its_zone() -> None:
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    assert rules.expired_at("2026-12-04T11:59:59.000Z", now) is True
    assert rules.expired_at("2026-12-04T09:00:01-03:00", now) is False
    assert rules.expired_at("2026-12-04T12:00:00+00:00", now) is True
    for unreadable in (None, "", "mañana", "2026-12-04T11:00:00"):
        assert rules.expired_at(unreadable, now) is False


def test_core_instants_are_shown_in_the_site_zone() -> None:
    assert rules.in_zone("2026-12-07T15:30:00.123Z", "America/Montevideo") == "2026-12-07T12:30:00-03:00"
    for unreadable in (None, "", "x", "2026-12-07T15:30:00"):
        assert rules.in_zone(unreadable, "America/Montevideo") is None


def test_the_codes_of_the_page_and_their_order() -> None:
    assert rules.REFUSALS == ("invalid", "replaced", "annulled", "outdated", "cancelled", "closed", "paid",
                              "payment_in_process", "expired", "paid_since", "changed", "unavailable")
    assert set(rules.FORBIDDEN) | set(rules.PAGE_CODES) | {"payment_in_process", "unavailable"} == set(rules.REFUSALS)


def test_a_payment_in_process_wins_over_an_expired_link_and_never_over_a_paid_one() -> None:
    assert rules.remote_refusal("expired", True, 0, 0, in_process=True) == "payment_in_process"
    assert rules.remote_refusal("paid", False, 0, 0, in_process=True) == "paid"


def test_a_link_never_charges_more_than_what_is_left() -> None:
    assert rules.charges_too_much("330.00", 220.0) is True
    assert rules.charges_too_much("330.00", 330.0) is False
    assert rules.charges_too_much("330.00", 363.0) is False
    assert rules.charges_too_much("330.00", None) is False  # no se sabe lo pendiente
