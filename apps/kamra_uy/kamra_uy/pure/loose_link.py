"""Los enlaces de pago sueltos (HR-525), sin frappe: su token y su dirección en la web.

Un enlace suelto es solo un importe: no es de ninguna reserva. Lleva a `https://<web>/<idioma>/pago#t=<token>`, la página
hermana de «Pagar tu reserva» (`pure/link_page.py`), con un token de otra forma, `<link_id>.<firma>`, y con otra firma:
ninguno de los dos abre la página del otro. La firma, los 32 primeros hex del HMAC-SHA256 con la clave de cifrado del sitio
de `"kamra-uy-loose-payment:<código de la propiedad>:<link_id>"`; el importe no va en el token: es el que guarda core.
"""

from __future__ import annotations

import hashlib
import hmac
import re

from kamra_uy.pure import link_page

SIGNING_PREFIX = "kamra-uy-loose-payment"
HOURS = 72  # lo que vale un enlace suelto
# la forma que también exige la web (booking/pagar.ts): el UUID de core y 32 hex; sin los céntimos de los de una reserva
TOKEN = re.compile(r"([0-9a-f-]{36})\.([0-9a-f]{32})")
RESERVATION_PATH, PATH = "/{lang}/reserva/pagar", "/{lang}/pago"


def signature(key: str, property_code: str, link_id: str) -> str:
    message = f"{SIGNING_PREFIX}:{property_code}:{link_id}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()[:link_page.SIGNATURE_HEX]


def make_token(key: str, property_code: str, link_id: str) -> str:
    """El token de un enlace. ValueError si `link_id` no es un UUID de core (nunca un token que la web no acepte)."""
    link_id = str(link_id or "").strip().lower()
    token = f"{link_id}.{signature(key, property_code, link_id)}"
    if not is_token(token):
        raise ValueError("el enlace no tiene la forma de un enlace de core")
    return token


def is_token(token) -> bool:
    """Si tiene la forma de uno suelto (la firma se mira en `parse_token`)."""
    return isinstance(token, str) and bool(TOKEN.fullmatch(token.strip()))


def parse_token(key: str, property_codes, token) -> tuple[str, str] | None:
    """(código de la propiedad, link_id) del token, si lo firmó una de ellas; si no, None. En tiempo constante."""
    if not is_token(token):
        return None
    link_id, sig = token.strip().split(".")
    for code in property_codes:
        if hmac.compare_digest(sig, signature(key, code, link_id)):
            return code, link_id
    return None


def page(reservation_template, lang) -> str | None:
    """La página de los enlaces sueltos en `lang`, en la misma web que la de «Pagar tu reserva» (`hr_payment_page_url`); None
    si esa dirección no vale o no es la de esa página."""
    if not link_page.template_is_valid(reservation_template):
        return None
    template = reservation_template.strip()
    if not template.endswith(RESERVATION_PATH):
        return None
    return (template.removesuffix(RESERVATION_PATH) + PATH).replace("{lang}", link_page.page_language(lang))
