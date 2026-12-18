"""El enlace de pago, por correo al huésped (HR-419).

El fundador, el 04-12, preguntó si «Enviar un enlace de pago» lo manda solo por correo: no, el panel crea el enlace y
enseña el mensaje con «Copiar mensaje» y «WhatsApp». A la propuesta de un botón «Enviar por correo» junto a esos dos (el
botón, no un envío automático), su respuesta: «2 sí, el botón».

Por qué un envoltorio, como HR-413 (kamra_uy.notifications.pago). El botón del panel «Pago de la reserva» y el del
folio llaman a `kamra.api.email_payment_link`, que manda un correo neutro de Kamra; hooks.py lo cambia por el de aquí
(`override_whitelisted_methods`). El permiso es el mismo que el de crear el enlace (`require_perm("Folio", "bill")`,
con el ámbito de la propiedad de Kamra), y la comprobación, la de Kamra (`kamra.api.payment_link_to_email`): el enlace
se lee del folio por su `link_id` (nunca una URL ni un importe del navegador), es el enlace vigente de un folio de ESA
reserva (o de ese folio), el folio está abierto, la reserva no está cancelada, el enlace no se pagó y el huésped tiene
correo. Aquí, además, si la propiedad cobra con Mercado Pago (no en modo prueba), core dice si el enlace sigue
pendiente (`GET /v1/payments/links/{id}`: `paid`, o `expired`/`cancelled`, no se manda): el pago de Mercado Pago se
asienta con la referencia del pago, no la del enlace, y el folio solo no lo sabe.

El correo, como los demás al huésped (HR-374, HR-413): en el idioma de la reserva (es, pt o en), con el marco de la
marca (branding.correo), sale del correo de la Property y las respuestas van a él. Lleva la referencia, las fechas, la
habitación y el importe a pagar con su moneda (el del enlace, como lo enseña el panel), el botón «Pagar» con el enlace,
el enlace también como texto y el contacto. Nunca el modo de pago, el `link_id` ni el folio. Textos: texts.ENLACE (los
nuevos, HR-419) y texts.TEXTOS. Queda en la Email Queue de la reserva y en el registro de acciones de Kamra
(`email_payment_link`, sin la dirección). Si no se puede encolar, quien pulsó el botón lo sabe (no es un aviso que
pueda perderse en silencio) y su porqué va al Error Log de la reserva, sin datos personales (HR-21).
"""

from __future__ import annotations

from html import escape

import frappe
from kamra.authz import require_perm
from kamra.lost_race import retry_lost_race

from kamra_uy.branding import correo, marca
from kamra_uy.notifications import cola, confirmation, formato, texts
from kamra_uy.notifications.texts import TEXTOS

LOG_TITLE = "kamra_uy: correo del enlace de pago sin enviar"
PENDIENTE = "pending"  # el estado de core de un enlace que todavía cobra (services/core: payment_links.status)


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(asks_again=True)  # HR-518: a core solo se le pregunta por el enlace y se alarga; el correo va en la cola
def email_payment_link(link_id: str, reservation: str | None = None, folio: str | None = None) -> dict:
	"""`kamra.api.email_payment_link` con la marca: UN correo al huésped de la reserva con ESE enlace."""
	from kamra import api
	from kamra.payments import RECORD, link_sent

	link = api.payment_link_to_email(link_id, reservation, folio)
	_pendiente_en_core(link)
	link_sent(link_id)  # HR-456: las 24 horas, la del enlace y la de la reserva, cuentan desde aquí
	link["vence"] = frappe.db.get_value(RECORD, {"link_id": link["link_id"]}, "expires_at")
	res = link["reservation"]
	mail = compose(res, link) | {"message_id": cola.message_id_del_enlace(link["link_id"])}  # HR-454: si no sale y se paga
	try:
		confirmation.encolar(mail, res)  # HR-425: al de una plataforma, en texto
	except Exception as e:
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		frappe.throw("The email could not be sent: try again in a moment, or copy the message.")
	api.log_payment_link_email(link)
	return {"sent_to": mail["to"], "link_id": link["link_id"]}


def _pendiente_en_core(link: dict) -> None:
	"""Con Mercado Pago de verdad, el enlace tiene que seguir cobrando en core; en modo prueba (o sin Mercado Pago), basta
	la comprobación de Kamra."""
	from kamra_uy.core.client import CoreError
	from kamra_uy.payments import card, mercadopago

	settings = card._settings(link["reservation"].property)
	if not settings or settings.test_mode:
		return
	try:
		estado = (mercadopago.link_card(settings, link["link_id"]) or {}).get("status")
	except CoreError:
		frappe.throw("The payment link could not be checked: try again in a moment.")
	if estado == "paid":
		frappe.throw("This payment link has already been paid.")
	if estado != PENDIENTE:
		frappe.throw("This payment link has expired: create a new one.")


def compose(res, link: dict) -> dict:
	"""{to, subject, message, sender, reply_to, idioma} del correo del enlace `link` (payment_link_to_email)."""
	prop = confirmation._property(res)
	idioma = marca.idioma(res.get(confirmation.LANGUAGE_FIELD) or prop.booking_language)
	hotel = prop.property_name or res.property
	datos = {
		"hotel": hotel,
		"nombre": (res.get("guest_name") or "").strip(),
		"referencia": res.name,
		"llegada": res.check_in_date,
		"salida": res.check_out_date,
		"habitacion": confirmation.room_name(res, idioma),
		# el importe del enlace con la moneda de la propiedad, como lo enseña el panel
		"importe": formato.importe(link["amount"], link["currency"], idioma),
		"url": link["url"],
		"vence": link.get("vence"),
		"espera_pago": res.status in ("Pending Payment", "Held"),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
	}
	subject, html = render(datos, idioma)
	return {"to": link["email"], "subject": subject, "message": correo.envolver(html, idioma),
	        "sender": confirmation.sender(prop), "reply_to": datos["correo"] or None, "idioma": idioma,
	        "texto": confirmation.texto_si_plataforma(res, render(datos, idioma, en_texto=True)[1], idioma)}


def _plazo(datos: dict, e: dict, idioma: str) -> str:
	"""Hasta cuándo vale el enlace (HR-456) y, si la reserva espera ese pago, que sin él se cancela."""
	if not datos.get("vence"):
		return ""
	vence = frappe.utils.get_datetime(datos["vence"])
	fecha = formato.fecha_corta(vence.date(), idioma)
	texto = e["vence"].format(fecha=fecha if idioma == "en" else fecha.lower(), hora=formato.hora(vence.time()))
	if datos.get("espera_pago"):
		texto += " " + e["sin_pagar"]
	return f"<p>{escape(texto)}</p>"


def render(datos: dict, idioma: str, en_texto: bool = False) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) en `idioma`. Lo que viene de la reserva va escapado; el enlace, en el botón y como texto.
	`en_texto` (HR-425, el de una plataforma): en texto no hay botón, así que sin «Si el botón no funciona…» ni la URL
	repetida; el botón queda como «Pagar:» y la URL sola debajo."""
	t, e = TEXTOS[idioma], texts.ENLACE[idioma]
	filas = [
		(t["referencia"], datos["referencia"]),
		(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		(t["salida"], formato.fecha_corta(datos["salida"], idioma)),
		(t["habitacion"], datos["habitacion"]),
		(e["a_pagar"], datos["importe"]),
	]
	h2 = 'style="margin:24px 0 4px 0;font-size:18px;line-height:24px;"'
	partes = [
		f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(e["titulo"])}</h1>',
		f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
		f"<p>{escape(e['intro'])}</p>",
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		'style="border-collapse:collapse;margin:16px 0 8px 0;">'
		+ "".join(confirmation._fila(r, v) for r, v in filas if v) + "</table>",
		_plazo(datos, e, idioma),
		correo.boton(e["boton"], datos["url"]),
		# HR-528: la URL, sola en su párrafo, para poder copiarla
		"" if en_texto else (f'<p data-enlace>{escape(e["enlace"])}</p><p style="word-break:break-all;">'
		                     f'{correo.enlace(datos["url"], datos["url"])}</p>'),
	]
	contacto = [escape(datos["telefono"])] if datos["telefono"] else []
	if datos["correo"]:
		contacto.append(correo.enlace(datos["correo"], f"mailto:{datos['correo']}"))
	if contacto:
		partes.append(f'<h2 {h2}>{escape(t["contacto"])}</h2><p style="margin:0;">{" · ".join(contacto)}</p>')
	partes.append(f'<p style="margin-top:24px;">{escape(t["ayuda"])}</p>')
	partes.append(f"<p>{escape(t['despedida'].format(hotel=datos['hotel']))}</p>")
	return e["asunto"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)
