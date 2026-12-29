"""Lo que sale hacia Expedia (Hoteles.com es Expedia), sin frappe: el mismo mensaje sin los signos que Expedia estropea.

Expedia cambia en cada mensaje del hotel (el correo a su dirección de relevo y el chat) `=` por `&#61;`, `&` por `&amp;`,
`+` por `&#43;`, y lo mismo con `<` `>` `"` `'` `@` y la tilde invertida; y tapa los correos (`----@--------.---`). Un
enlace con ellos no se abre y un teléfono no se lee (el fundador, 29-12: RES-2026-00086). `sin_signos` escribe lo mismo de
otra forma:

- nuestros enlaces, en la suya sin signos: el recibo, `/recibo/<n>/<clave>` (`www/recibo.py`); los de pago y los de un
  cambio, que en la web llevan `#t=<token>`, por la página de Kamra que lleva a ellos (`www/pagar.py`, `#<token>`). En los
  de otras webs, el `+`, las comillas y la `@`, en su %; un `=` o un `&` no tienen otra forma en una consulta y se quedan;
- los teléfonos, `+598 4248 3344` → `(598) 4248 3344`, y `+59842483344` → `0059842483344`;
- comillas y apóstrofos, los tipográficos; los demás signos, con palabras o con el signo que se les parece;
- el correo del hotel, fuera cuando va solo en su línea: llega tapado. Otro correo se deja: tapado o no, es lo que se quiso
  escribir.

Vale pasarla dos veces: la segunda no cambia nada.
"""

from __future__ import annotations

import re

SIGNOS = "=&+<>\"'@`"

_Y = {"es": "y", "pt": "e", "en": "and"}
_MAS_DE = {"es": "más de", "pt": "mais de", "en": "over"}

_CORREO = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
# una dirección: con su esquema, o escrita sin él pero con ruta (hotel.com/es/pago#t=…); y un correo, que no es otra cosa
_ENTERO = re.compile(rf"(?P<correo>{_CORREO})|(?P<url>(?:https?://|\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{{2,}}/)[^\s<>]+)")
_COLA = re.compile(r"[.,;:!?)\]}»”’\"'`]+$")

_RECIBO = re.compile(r"^(.*?/recibo)\?n=([^&#=]+)&k=([^&#=]+)$")
_TOKEN = re.compile(r"^(?:https?://)?([^?#]+)#t=([A-Za-z0-9._-]+)(?:&e=[a-z]+)?$")
_EN_URL = {'"': "%22", "'": "%27", "`": "%60", "@": "%40"}


def _url(url: str, paginas: dict[str, str]) -> str:
    if m := _RECIBO.match(url):
        return f"{m[1]}/{m[2]}/{m[3]}"
    if (m := _TOKEN.match(url)) and (nuestra := paginas.get(f"https://{m[1]}")):
        return f"{nuestra}#{m[2]}"
    ruta, marca, consulta = url.partition("?")
    # en una consulta, «+» es un espacio; en la ruta, un «+»
    url = ruta.replace("+", "%2B") + marca + consulta.replace("+", "%20")
    return "".join(_EN_URL.get(c, c) for c in url)


def _telefono(m: re.Match) -> str:
    pais, separador = m[1], m[2]
    return f"({pais}) " if separador or m.string[m.end():m.end() + 1] == "(" else f"00{pais}"


def _prosa(texto: str, idioma: str, antes: str = "") -> str:
    """Un trozo sin direcciones; `antes`, el carácter que lo precede (una comilla tras una palabra cierra)."""
    y = f" {_Y[idioma]} "
    # los teléfonos: el país (1 a 3 cifras), un separador o nada, y al menos seis cifras más
    texto = re.sub(r"\+[ \t\xa0]?(\d{1,3})([ \t\xa0.\-]+|(?=\())(?=\(?\d(?:[ \t\xa0.\-()]*\d){5})", _telefono, texto)
    texto = re.sub(r"\+(\d{1,3})()(?=\d(?:[ \t\xa0.\-()]*\d){5})", _telefono, texto)
    texto = re.sub(r"(?<![\w.,)])\+(?=\d)", f"{_MAS_DE[idioma]} ", texto)  # «solo +18»
    texto = re.sub(r"(?m)^([ \t]*)\+[ \t]+", r"\1- ", texto)  # la viñeta de una lista
    texto = re.sub(r"[=-]+>", "→", texto)
    texto = re.sub(r"<[=-]+", "←", texto)
    texto = re.sub(r"={2,}", lambda m: "-" * len(m[0]), texto)
    texto = re.sub(r"[ \t]*=[ \t]*", ": ", texto)
    texto = re.sub(r"[ \t]*[&+]+[ \t]*", y, texto)
    texto = texto.replace("<", "‹").replace(">", "›").replace("@", "").replace("`", "'")
    # una comilla abre tras un espacio o un signo que abre; si no, cierra (o es un apóstrofo)
    abre = re.compile(r"""(^|[\s(\[{¿¡«“‘/—-])(["'])(?=\S)""")
    previo = antes if antes and not antes.isspace() else " "
    texto = abre.sub(lambda m: m[1] + ("“" if m[2] == '"' else "‘"), previo + texto)[1:]
    return texto.replace('"', "”").replace("'", "’")


def _linea_del_hotel(linea: str, correos: frozenset[str]) -> bool:
    """Si la línea es solo el correo del hotel, con su rótulo («Correo: …») o sin él."""
    m = re.fullmatch(rf"\W*(?:[^\W\d_][\w -]{{0,20}}:\s*)?({_CORREO})[\s.]*", linea)
    return bool(m) and m[1].lower() in correos


def sin_signos(texto: str, idioma: str = "es", correos=(), paginas: dict[str, str] | None = None) -> str:
    """`texto` como tiene que salir hacia Expedia. `correos`, los del hotel; `paginas`, {página de la web que lleva
    `#t=<token>`: la de Kamra que lleva a ella}."""
    idioma = idioma if idioma in _Y else "es"
    del_hotel = frozenset(str(c).strip().lower() for c in correos if c and str(c).strip())
    entero = str(texto or "")
    lineas = [linea for linea in entero.split("\n") if not _linea_del_hotel(linea, del_hotel)]
    if len(lineas) != len(entero.split("\n")):
        entero = re.sub(r"\n{3,}", "\n\n", "\n".join(lineas))
    out, desde = [], 0
    for m in _ENTERO.finditer(entero):
        crudo, fin = m[0], m.end()
        if m["url"] and (cola := _COLA.search(crudo)):
            crudo, fin = crudo[:cola.start()], m.start() + cola.start()
        out.append(_prosa(entero[desde:m.start()], idioma, entero[desde - 1:desde] if desde else ""))
        out.append(_url(crudo, paginas or {}) if m["url"] else crudo)
        desde = fin
    out.append(_prosa(entero[desde:], idioma, entero[desde - 1:desde] if desde else ""))
    return "".join(out)
