"""88G: lo que sale hacia Expedia, sin los signos que Expedia estropea (kamra_uy.pure.expedia)."""

import pytest

from kamra_uy.pure.expedia import SIGNOS, sin_signos

WEB = "https://hotelrooseveltpunta.com"
KAMRA = "https://reservas.hotelrooseveltpunta.com"
UUID = "0b0c1d2e-1111-4222-8333-777777777777"
FIRMA = "ab" * 16
HOTEL = "reservas@hotelrooseveltpunta.com"
PAGINAS = {f"{WEB}/es/reserva/pagar": f"{KAMRA}/pagar/es", f"{WEB}/pt/pago": f"{KAMRA}/pagar/pt",
           f"{WEB}/en/reserva/cambio": f"{KAMRA}/cambio/en", f"{WEB}/reservar": f"{KAMRA}/reservar/es",
           f"{WEB}/pt/reservar": f"{KAMRA}/reservar/pt", f"{WEB}/en/book": f"{KAMRA}/reservar/en"}
PRECIO = "aB3_dE-6hI9jK2mN5pQ8rS"


@pytest.mark.parametrize("antes, despues", [
    # nuestros enlaces
    (f"{KAMRA}/recibo?n=HR-R-44&k={FIRMA}", f"{KAMRA}/recibo/HR-R-44/{FIRMA}"),
    (f"El recibo ({KAMRA}/recibo?n=HR-R-13&k={FIRMA}).", f"El recibo ({KAMRA}/recibo/HR-R-13/{FIRMA})."),
    (f"Pague aquí: {WEB}/es/reserva/pagar#t={UUID}.0.{FIRMA}\nEl enlace vale 24 horas.",
     f"Pague aquí: {KAMRA}/pagar/es#{UUID}.0.{FIRMA}\nEl enlace vale 24 horas."),
    (f"{WEB}/pt/pago#t={UUID}.{FIRMA}.", f"{KAMRA}/pagar/pt#{UUID}.{FIRMA}."),
    ("hotelrooseveltpunta.com/en/reserva/cambio#t=abc_DEF-123", f"{KAMRA}/cambio/en#abc_DEF-123"),
    # la de otra web no es nuestra, aunque se le parezca
    ("https://otra.example/es/reserva/pagar#t=abc", "https://otra.example/es/reserva/pagar#t=abc"),
    # los de otros: solo lo que tiene otra forma
    ("https://maps.app.goo.gl/aB3", "https://maps.app.goo.gl/aB3"),
    ("https://www.google.com/maps/@-34.9,-54.9", "https://www.google.com/maps/%40-34.9,-54.9"),
    ("https://wa.me/59842483344?text=Hola+que", "https://wa.me/59842483344?text=Hola%20que"),
    # teléfonos
    ("WhatsApp: +598 4248 3344", "WhatsApp: (598) 4248 3344"),
    ("+598-99-123-456 o +59842483344", "(598) 99-123-456 o 0059842483344"),
    ("+55 (48) 99999-1234", "(55) (48) 99999-1234"),
    ("+1 305 555 0100", "(1) 305 555 0100"),
    # comillas y apóstrofos
    ("We've sent \"the link\" to the guests' room", "We’ve sent “the link” to the guests’ room"),
    ("'Hola', dijo (\"sí\")", "‘Hola’, dijo (“sí”)"),
    # los demás signos
    ("2 noches = US$ 300 + IVA", "2 noches: US$ 300 y IVA"),
    ("Desayuno & playa", "Desayuno y playa"),
    ("Solo +18", "Solo más de 18"),
    ("Entrada -> 14:00 <hoy>", "Entrada → 14:00 ‹hoy›"),
    ("Síguenos en @hotelroosevelt", "Síguenos en hotelroosevelt"),
    # el correo del hotel, solo en su línea; y el de otro, como estaba
    (f"Contacto\n+598 4248 3344\n{HOTEL}\n\nTe esperamos.", "Contacto\n(598) 4248 3344\n\nTe esperamos."),
    (f"Hola\n\nCorreo: {HOTEL}\n\nAdiós", "Hola\n\nAdiós"),
    ("¿Es este?\nana+viaje@example.com", "¿Es este?\nana+viaje@example.com"),
    ("Hola, ¿a qué hora llegan? Check-in: 14:00 · 100% (sin costo)", "Hola, ¿a qué hora llegan? Check-in: 14:00 · 100% (sin costo)"),
])
def test_como_sale_cada_cosa_y_la_segunda_vez_no_cambia_nada(antes, despues):
    assert sin_signos(antes, "es", [HOTEL], PAGINAS) == despues
    assert sin_signos(despues, "es", [HOTEL], PAGINAS) == despues


@pytest.mark.parametrize("consulta, datos", [
    # el de precio a medida, con etiqueta y sin ella
    (f"precio={PRECIO}&src=correo-ana", f"precio/{PRECIO}/src/correo-ana"),
    (f"precio={PRECIO}", f"precio/{PRECIO}"),
    # el normal, con una habitación o varias, como los escribe hotelBookingLink.ts (URLSearchParams)
    ("llegada=2027-01-10&salida=2027-01-13&huespedes=2&tipo=HR-TRIPLE&src=wa",
     "llegada/2027-01-10/salida/2027-01-13/huespedes/2/tipo/HR-TRIPLE/src/wa"),
    ("llegada=2027-01-10&salida=2027-01-13&huespedes=5&habitaciones=HR-DOBLE%3A1%2CHR-Habitaci%C3%B3n+Triple%3A2",
     "llegada/2027-01-10/salida/2027-01-13/huespedes/5/habitaciones/HR-DOBLE:1,HR-Habitaci%C3%B3n%20Triple:2"),
    # el de cupón, solo y con fechas; un código con signos, en su %
    ("cupon=VERANO10", "cupon/VERANO10"),
    ("llegada=2027-01-10&salida=2027-01-13&huespedes=2&cupon=2%2B1%2FD%26N%3D&src=fb",
     "llegada/2027-01-10/salida/2027-01-13/huespedes/2/cupon/2%2B1%2FD%26N%3D/src/fb"),
    # lo que la web no lee no va
    ("cupon=VERANO10&fbclid=abc", "cupon/VERANO10"),
])
def test_91a_un_enlace_de_reserva_sale_por_la_pagina_que_lleva_a_la_web_en_los_tres_idiomas(consulta, datos):
    for web, kamra in (("/reservar", "/reservar/es"), ("/pt/reservar", "/reservar/pt"), ("/en/book", "/reservar/en")):
        sale = f"Puede reservar aquí:\n\n{KAMRA}{kamra}#{datos}/fin\n\nGracias."
        assert not set(SIGNOS) & set(sale)
        for origen in (WEB, WEB.removeprefix("https://")):
            assert sin_signos(f"Puede reservar aquí:\n\n{origen}{web}?{consulta}\n\nGracias.", "es", [HOTEL], PAGINAS) == sale
        assert sin_signos(sale, "es", [HOTEL], PAGINAS) == sale
    ajeno = f"https://otra.example/reservar?{consulta.replace('+', '%20')}"
    assert sin_signos(ajeno, "es", [HOTEL], PAGINAS) == ajeno


def test_91a_lo_que_no_tiene_la_forma_de_un_enlace_de_reserva_se_queda_como_esta():
    for resto in ("", "?booking=abc", "?precio=corto", "?llegada=manana&cupon=X", f"?huespedes=0&precio={PRECIO}"):
        assert sin_signos(f"{WEB}/reservar{resto}", "es", [HOTEL], PAGINAS) == f"{WEB}/reservar{resto}"


def test_en_el_idioma_del_huesped_y_sin_ningun_signo():
    todo = f"a & b + c = d <e> \"f\" 'g' `h` @i +598 4248 3344 {KAMRA}/recibo?n=HR-R-1&k={FIRMA}"
    for idioma, y in (("es", " y "), ("pt", " e "), ("en", " and "), ("de", " y "), (None, " y ")):
        sale = sin_signos(todo, idioma)
        assert not set(SIGNOS) & set(sale), sale
        assert f"a{y}b{y}c: d" in sale
