"""El correo con que recepción inicia una conversación con el huésped (HR-430).

El fundador, el 07-12: «Poder iniciar conversaciones desde el panel de Kamra […] que haya enlace para iniciar
conversacion desde la ficha del cliente, y desde su reserva también». El cuadro «Iniciar conversación» del panel ofrece
la plataforma, WhatsApp o el correo (kamra.guest_contact); el correo de Kamra es neutro y hooks.py lo cambia por este
(`override_whitelisted_methods`), como HR-419 con el enlace de pago. Sobre las respuestas, su respuesta: «Si, a
reservas@»: sale del correo de la Property y las respuestas van a él; Kamra no recibe correo.

A quién: la comprobación es la de Kamra (`guest_contact._context`): la reserva es de esa propiedad (o el huésped tiene
una estadía en ella; desde su ficha, la reserva de referencia es la en curso, si no la próxima, si no la última), y el
destinatario es el correo del huésped, leído del servidor (nunca del navegador). Mismo permiso que el de Kamra.

El correo, como los demás al huésped (HR-374, HR-419): en el idioma de la reserva (`cambio._idioma`; sin reserva, el de
la propiedad), con el marco de la marca (branding.correo, cuyo pie lleva el contacto). Asunto con la referencia de la
reserva (o «Mensaje de {hotel}» sin ella); cuerpo: «Hola {nombre},» y el texto de recepción escapado, párrafo a párrafo.
Nunca el folio, importes ni documento. Al huésped de una reserva de plataforma, en texto llano (HR-425). Textos:
texts.CONTACTO. Si no se puede encolar, quien pulsó lo sabe y su porqué va al Error Log, sin datos personales (HR-21).

`reservation_language` es el hook `kamra_reservation_language` de Kamra: el idioma con que se reservó en la web, para
la plantilla de WhatsApp de Kamra.
"""

from __future__ import annotations

from html import escape

import frappe
from frappe import _
from kamra.authz import require_perm

from kamra_uy.branding import correo, marca
from kamra_uy.notifications import cambio, confirmation
from kamra_uy.notifications.texts import CONTACTO

LOG_TITLE = "kamra_uy: correo de contacto al huésped sin enviar"


def reservation_language(doc) -> str | None:
	"""El hook `kamra_reservation_language`: el idioma de la reserva web (es, pt, en), o None."""
	return doc.get(confirmation.LANGUAGE_FIELD) or None


@frappe.whitelist(methods=["POST"])
@require_perm("Channel Message Thread", "reply_messages")
def start_email(property: str, text: str, reservation: str | None = None, guest: str | None = None) -> dict:
	"""`kamra.guest_contact.start_email` con la marca: UN correo al huésped de la reserva (o al huésped)."""
	from kamra import guest_contact

	texto = (text or "").strip()
	if not texto:
		frappe.throw(_("Nothing to send."))
	ctx = guest_contact._context(property, reservation, guest)
	to = ((ctx.guest.email if ctx.guest else "") or "").strip()
	if not to:
		frappe.throw(_("No email address"))
	if not frappe.utils.validate_email_address(to):
		frappe.throw(_("Enter a valid email address."))  # HR-454: Frappe no lo encolaría ni lo diría
	mail = compose(ctx, texto, to)
	res = ctx.reservation
	ref = ("Reservation", res.name) if res else ("Guest", ctx.guest.name)
	try:
		cola = frappe.sendmail(recipients=[to], subject=mail["subject"], message=mail["message"],
		                       sender=mail["sender"], reply_to=mail["reply_to"], reference_doctype=ref[0],
		                       reference_name=ref[1])
		if mail.get("texto"):
			correo.solo_texto(cola, mail["texto"])  # HR-425: al de una plataforma, en texto
	except Exception as e:
		# sin traza: ni el destinatario ni el texto (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype=ref[0], reference_name=ref[1])
		frappe.throw(_("The email could not be sent: try again in a moment."))
	return {"sent_to": to}


def compose(ctx, texto: str, to: str) -> dict:
	"""{to, subject, message, sender, reply_to, idioma, texto} del correo de contacto de `ctx` (guest_contact._context)."""
	res = ctx.reservation
	if res:
		prop = confirmation._property(res)
		idioma = cambio._idioma(res, prop)
	else:
		prop = frappe.db.get_value("Property", ctx.property, confirmation.PROPERTY_FIELDS, as_dict=True)
		idioma = marca.idioma(prop.booking_language)
	g = ctx.guest
	nombre = ((g.first_name or g.full_name) if g else "") or ((res.get("guest_name") or "") if res else "")
	subject, html = render({"hotel": prop.property_name or ctx.property, "nombre": nombre.strip(),
	                        "referencia": res.name if res else None, "texto": texto}, idioma)
	return {"to": to, "subject": subject, "message": correo.envolver(html, idioma),
	        "sender": confirmation.sender(prop), "reply_to": (prop.email or "").strip() or None, "idioma": idioma,
	        "texto": confirmation.texto_si_plataforma(res, html, idioma) if res else None}


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) en `idioma`: el saludo y el texto de recepción escapado, párrafo a párrafo."""
	from kamra.guest_contact import paragraphs_html

	c = CONTACTO[idioma]
	if datos["referencia"]:
		asunto = c["asunto"].format(hotel=datos["hotel"], ref=datos["referencia"])
	else:
		asunto = c["asunto_sin_reserva"].format(hotel=datos["hotel"])
	saludo = c["saludo"].format(nombre=datos["nombre"]) if datos["nombre"] else c["saludo_sin_nombre"]
	return asunto, f"<p>{escape(saludo)}</p>" + paragraphs_html(datos["texto"])
