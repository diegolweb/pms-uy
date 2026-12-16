"""La página «Pagar tu reserva» de la web (HR-418), sin frappe: el token del enlace, su dirección y por qué no se paga.

Los dos botones de recepción de Kamra («Enviar enlace de pago» del panel de la reserva y el enlace del folio) mandan al
huésped a `https://<web>/<idioma>/reserva/pagar#t=<token>` en vez de a la página de Mercado Pago. El token es
`<link_id>.<paid_cents>.<firma>`:

- `link_id`, el UUID del enlace en core (el que guarda el folio en `payment_link_id`);
- `paid_cents`, lo pagado en el folio (`payments_total`, en céntimos) al crear el enlace: si después entra otro pago en
  la reserva, el enlace deja de valer (`paid_since`), y así nunca cobra de más;
- la firma, los 32 primeros hex del HMAC-SHA256 con la clave de cifrado del sitio de
  `"kamra-uy-payment-page:<link_id>:<paid_cents>"`: no se puede adivinar ni pasar a otro enlace o a otra foto.

El token viaja solo en el fragmento de la dirección (`#t=`, el navegador no lo manda a ningún servidor) y en cuerpos
POST; nunca en una consulta ni en un log.

Los rechazos van en el orden de D-S418-3, el primero que aplique: `invalid` (forma o firma) · `replaced` (ningún folio
tiene ese enlace: recepción mandó otro) · `annulled` (recepción lo anuló, HR-429) · `outdated` (se
anuló porque la reserva cambió y queda algo por pagar, HR-456) · `cancelled` · `closed` · `paid` ·
`payment_in_process` (ya hay un pago que Mercado Pago no resolvió, HR-444) · `expired` · `paid_since` · `changed` (el enlace
pide más de lo que queda por pagar: la reserva cambió, HR-444) · `unavailable` (core no contesta). `invalid`, `replaced`, `annulled` y `outdated` no dan datos (HTTP 403);
los demás, sí.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

SIGNING_PREFIX = "kamra-uy-payment-page"
SIGNATURE_HEX = 32
LANGUAGES = ("es", "pt", "en")
DEFAULT_LANGUAGE = "es"
# la forma que también exige la web (booking/pagar.ts): el UUID de core, hasta 12 cifras de céntimos y 32 hex
TOKEN = re.compile(r"([0-9a-f-]{36})\.(\d{1,12})\.([0-9a-f]{32})")
# los rechazos, en su orden; los cuatro primeros no enseñan nada de la reserva
REFUSALS = ("invalid", "replaced", "annulled", "outdated", "cancelled", "closed", "paid", "payment_in_process",
            "expired", "paid_since", "changed", "unavailable")
FORBIDDEN = ("invalid", "replaced", "annulled", "outdated")
# los códigos que da la página, además de los del cobro con tarjeta (`payments.CARD_CODES`)
PAGE_CODES = ("replaced", "annulled", "outdated", "cancelled", "closed", "paid", "expired", "paid_since", "changed")
CANCELLED_STATUSES = ("Cancelled", "No Show")
# un pago posterior se nota a partir de medio céntimo (lo que redondea un float de Frappe no cuenta)
TOLERANCE = Decimal("0.005")


def paid_cents(payments_total) -> int:
    """Lo pagado en el folio, en céntimos enteros (redondeo comercial). Un valor que no es un número cuenta 0."""
    try:
        total = Decimal(str(payments_total or 0))
    except InvalidOperation:
        return 0
    if not total.is_finite():
        return 0
    return int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def signature(key: str, link_id: str, cents: int) -> str:
    """Los 32 primeros hex del HMAC-SHA256 con `key` de "kamra-uy-payment-page:<link_id>:<cents>"."""
    message = f"{SIGNING_PREFIX}:{link_id}:{int(cents)}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()[:SIGNATURE_HEX]


def make_token(key: str, link_id: str, cents: int) -> str:
    """El token del enlace. ValueError si `link_id` no es un UUID de core o `cents` no cabe (nunca un token que la web
    no acepte)."""
    link_id = str(link_id or "").strip().lower()
    token = f"{link_id}.{int(cents)}.{signature(key, link_id, cents)}"
    if int(cents) < 0 or not TOKEN.fullmatch(token):
        raise ValueError("el enlace no tiene la forma de un enlace de core")
    return token


def parse_token(key: str, token) -> tuple[str, int] | None:
    """(link_id, paid_cents) de un token con su forma y su firma, o None (es `invalid`). Compara en tiempo constante."""
    if not isinstance(token, str):
        return None
    m = TOKEN.fullmatch(token.strip())
    if not m:
        return None
    link_id, cents, sig = m.group(1), int(m.group(2)), m.group(3)
    if not hmac.compare_digest(sig, signature(key, link_id, cents)):
        return None
    return link_id, cents


def page_language(value) -> str:
    """El idioma de la página: el de la reserva web (`uy_booking_language`) si es es, pt o en; si no, es."""
    lang = str(value or "").strip().lower()[:2]
    return lang if lang in LANGUAGES else DEFAULT_LANGUAGE


def template_is_valid(template) -> bool:
    """Si la plantilla de `hr_payment_page_url` vale: https, con `{lang}` en la ruta, sin consulta ni fragmento."""
    if not isinstance(template, str):
        return False
    t = template.strip()
    if not t.startswith("https://") or "{lang}" not in t or "?" in t or "#" in t or any(c.isspace() for c in t):
        return False
    host = t[len("https://"):].split("/", 1)
    return len(host) == 2 and bool(host[0]) and "{lang}" in host[1] and "{lang}" not in host[0]


def page_url(template, token: str, lang) -> str | None:
    """La dirección de la página: la plantilla con su idioma y `#t=<token>`. None si la plantilla no vale (sin ella,
    los botones de recepción siguen dando la página de Mercado Pago) o el token no tiene forma."""
    if not template_is_valid(template) or not isinstance(token, str) or not TOKEN.fullmatch(token):
        return None
    return template.strip().replace("{lang}", page_language(lang)) + "#t=" + token


def local_refusal(reservation_status, folio_status) -> str | None:
    """Lo que se sabe sin preguntar a core: `cancelled` (reserva cancelada o no-show) y luego `closed` (folio cerrado)."""
    if reservation_status in CANCELLED_STATUSES:
        return "cancelled"
    if folio_status == "Closed":
        return "closed"
    return None


def expired_at(expires_at, now: datetime) -> bool:
    """Si la caducidad de core (ISO 8601 con zona) ya pasó en `now` (con zona). Sin una fecha legible, False: core
    también la comprueba al cobrar (409 `link_not_payable`) y lo que diga su `status` manda."""
    if not isinstance(expires_at, str) or not expires_at.strip():
        return False
    try:
        when = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        return False
    return when <= now


def in_zone(instant, timezone: str) -> str | None:
    """Una fecha de core (ISO 8601 con zona) en la zona del sitio, con su desfase y sin fracciones (como `hold_expires_on`
    de la reserva web): la web pinta la fecha y la hora tal cual. None si no es una fecha con zona."""
    if not isinstance(instant, str) or not instant.strip():
        return None
    try:
        when = datetime.fromisoformat(instant.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(ZoneInfo(timezone)).replace(microsecond=0).isoformat()


def paid_since(payments_total, cents: int) -> bool:
    """Si entró otro pago en la reserva después de crear el enlace: lo pagado hoy supera la foto en más de medio céntimo."""
    try:
        now = Decimal(str(payments_total or 0))
    except InvalidOperation:
        return False
    if not now.is_finite():
        return False
    return now > Decimal(int(cents)) / 100 + TOLERANCE


def charges_too_much(link_amount, due) -> bool:
    """Si el enlace pide más de lo que queda por pagar de la reserva (HR-444). Sin una de las dos cifras, no se sabe:
    False."""
    try:
        amount, left = Decimal(str(link_amount)), Decimal(str(due))
    except InvalidOperation:
        return False
    return amount.is_finite() and left.is_finite() and amount > left + TOLERANCE


def guest_total(account: dict) -> float:
    """El total que se le enseña al huésped de su cuenta (`kamra.api.stay_account` o `_stay_balance`): lo suyo, sin lo que
    paga por él una empresa a crédito o la principal de su grupo (`covered`) y, en la principal, con lo de las habitaciones
    que paga. Mientras debe algo, total − pagado = pendiente; con todo pagado, lo que costó (si pagó de más, se ve)."""
    due = float(account.get("due") or 0)
    if due > 0:
        return round(float(account.get("paid") or 0) + due, 2)
    return round(float(account.get("total") or 0) - float(account.get("covered") or 0), 2)


def remote_refusal(link_status, expired: bool, payments_total, cents: int, in_process: bool = False) -> str | None:
    """Lo que falta tras los rechazos locales, en su orden: `paid` (core lo dio por pagado), `payment_in_process` (hay un
    pago en revisión, también con el enlace ya vencido), `expired` (core no lo tiene `pending`, o su caducidad pasó),
    `paid_since` y `unavailable`. `link_status` None: core no contestó; entonces solo
    `paid_since` (que se sabe sin core) gana a `unavailable`."""
    if link_status == "paid":
        return "paid"
    if link_status is not None and in_process:
        return "payment_in_process"
    if link_status is not None and (link_status != "pending" or expired):
        return "expired"
    if paid_since(payments_total, cents):
        return "paid_since"
    if link_status is None:
        return "unavailable"
    return None
