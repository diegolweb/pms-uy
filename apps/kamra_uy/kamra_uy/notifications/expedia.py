"""Lo que el hotel manda a un huésped por Expedia (88G): el correo a su dirección de relevo y el chat, por la misma función
(`kamra_uy.pure.expedia.sin_signos`, que dice qué estropea Expedia). Hoteles.com es Expedia. A las demás plataformas no se
les cambia nada.
"""

from __future__ import annotations

import frappe
from frappe.utils import get_url
from kamra.channel_manager import canonical_channel

from kamra_uy.pure import expedia

RELEVO = "expediapartnercentral.com"  # las direcciones que Expedia le da al hotel (@m.expediapartnercentral.com)


def es_su_canal(nombre: str | None) -> bool:
	canal = (canonical_channel(nombre) or "").lower()
	return canal == "expedia" or canal.startswith(("hotels.com", "hoteles.com"))


def es_su_reserva(res) -> bool:
	"""Si `res`, de una plataforma, es de Expedia: por su canal o, sin él, por la dirección de relevo de su huésped."""
	from kamra_uy.notifications import confirmation

	if es_su_canal(res.get("channel")):
		return True
	dominio = confirmation.guest_email(res).lower().rpartition("@")[2]
	return dominio == RELEVO or dominio.endswith(f".{RELEVO}")


def destinos(idioma: str) -> dict[str, str]:
	"""Las páginas de la web que abren un enlace nuestro, en `idioma`, de la configuración del sitio y de ningún otro
	lado: {"reserva": la de pagar una reserva, "suelto": la de un pago sin reserva, "cambio": la de confirmar un cambio,
	"reservar": la de un «Enlace de reserva»}. Sin las que el sitio no tenga."""
	from kamra_uy.booking import enlace as motor
	from kamra_uy.payments import link_page
	from kamra_uy.pure import enlace
	from kamra_uy.pure import link_page as reglas
	from kamra_uy.pure import loose_link

	pagar, cambio = frappe.conf.get(link_page.CONF_KEY), frappe.conf.get("kamra_change_page_url")
	out = {}
	if reglas.template_is_valid(pagar):
		out["reserva"] = pagar.strip().replace("{lang}", idioma)
	if suelto := loose_link.page(pagar, idioma):
		out["suelto"] = suelto
	if reglas.template_is_valid(cambio):
		out["cambio"] = cambio.strip().replace("{lang}", idioma)
	if web := enlace.paginas(motor._origenes()):
		out["reservar"] = web[idioma]
	return out


def paginas() -> dict[str, str]:
	"""{página de la web: la de Kamra que lleva a ella sin signos (www/pagar.py)}, en los tres idiomas."""
	ruta = {"cambio": "cambio", "reservar": "reservar"}
	return {url: get_url(f"/{ruta.get(cual, 'pagar')}/{idioma}")
	        for idioma in ("es", "pt", "en") for cual, url in destinos(idioma).items()}


def sin_signos(texto: str, idioma: str, property: str | None) -> str:
	from kamra_uy.branding import marca

	correos = [frappe.db.get_value("Property", property, "email") if property else None]
	correos += [dato["href"].removeprefix("mailto:") for dato in (marca.guardada() or {}).get("contacto") or ()
	            if dato["href"].startswith("mailto:")]
	return expedia.sin_signos(texto, idioma, correos, paginas())


def message_text(property: str, provider: str | None, reservation: str | None, text: str) -> str | None:
	"""El gancho `kamra_platform_message_text` de Kamra (kamra.channel_messages.outgoing): lo que escriben recepción y el
	asistente en el chat de la plataforma. None: tal cual."""
	from kamra_uy.branding import marca
	from kamra_uy.notifications import confirmation

	if not es_su_canal(provider):
		return None
	idioma = frappe.db.get_value("Reservation", reservation, confirmation.LANGUAGE_FIELD) if reservation else None
	idioma = idioma or frappe.db.get_value("Property", property, "booking_language")
	return sin_signos(text, marca.idioma(idioma), property)
