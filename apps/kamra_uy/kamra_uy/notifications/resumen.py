"""«Enviar información de la reserva»: el resumen de la reserva al correo del huésped (HR-473).

La dirección, el 10-12: «1: los totales · 2: También a las OTAs · Ok al plan. Ten cuidado con las comidas, el hotel solo
ofrece desayuno (gratuito) a todas las habitaciones, pero no hay más servicios de comidas».

Por qué un envoltorio, como HR-419 (kamra_uy.notifications.enlace). El botón del panel de la reserva llama a
`kamra.api.email_booking_summary`, que manda un correo neutro de Kamra; hooks.py lo cambia por el de aquí
(`override_whitelisted_methods`). El permiso es el de enviar un enlace de pago (`require_perm("Folio", "bill")`, con el
ámbito de la propiedad de Kamra), el tope de Kamra por reserva (5 por hora) y la comprobación, la de Kamra
(`kamra.api.booking_summary_to_email`): la reserva está hecha (no una lista de espera, consulta, presupuesto, solicitud ni
retenida), el huésped tiene un correo suyo (`kamra.guest_email.of_booking`: el de relevo de una plataforma solo en las
de plataforma) y la cuenta se puede calcular ahora: con la cuenta bloqueada por otro proceso no sale nada.

Las cifras son SOLO las de `kamra.api._stay_balance` y `kamra.channel_payments.collection` de la reserva en ese momento,
las mismas que enseñan el cajón de la reserva, «Hoy» y la salida (el alojado, con las noches por cargar). Aquí se eligen
campos (`importes`); no se recalcula nada. El total es el del huésped, como en su página de pago: sin lo que paga una
empresa a crédito (`pure.link_page.guest_total`). Solo totales: ni noches ni consumos uno a uno. A un
huésped de plataforma, nunca el precio que ya cobró la plataforma: solo lo que deba en el hotel.

El correo, como los demás al huésped (HR-374, HR-413, HR-419): en el idioma de la reserva, con el marco de la marca, el
cuerpo de la confirmación (`confirmation.render` con sus claves del resumen), desde reservas@ y con las respuestas a él;
al de una plataforma, en texto (HR-425). Dice siempre «Desayuno incluido» (el hotel no ofrece otro régimen: nunca el
`meal_plan`). Nunca lleva datos del documento ni el teléfono o el correo del huésped, el enlace de pago (D-HR-109), el de
cambiar o cancelar (D-HR-104), el del check-in en línea, notas internas, el folio, el modo de pago ni la tarjeta virtual.
No toca la huella de la confirmación (`SENT_FIELD`, `SENT_TO_FIELD`). Queda en la Email Queue de la reserva y en el
registro de acciones de Kamra (`email_booking_summary`, sin la dirección). Textos: texts.RESUMEN.
"""

from __future__ import annotations

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import flt, get_datetime
from kamra.authz import require_perm

from kamra_uy.branding import correo, marca
from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.notifications.texts import TEXTOS
from kamra_uy.pure.link_page import guest_total

LOG_TITLE = "kamra_uy: correo de la información de la reserva sin enviar"
ANTIDOBLE = 60  # segundos: un segundo envío de la misma reserva devuelve el primero sin encolar otro
_CENT = 0.005
# como la confirmación: la política de cancelación y el aviso del IVA, solo a una reserva que todavía no empezó
POR_VENIR = ("Pending Payment", "Confirmed")
CLAVES = ("total", "pagado", "pendiente", "pendiente_hotel", "a_favor")


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@rate_limit(key="reservation", limit=5, seconds=3600)
def email_booking_summary(reservation: str) -> dict:
	"""`kamra.api.email_booking_summary` con la marca: UN correo al huésped de la reserva con su información de ahora."""
	from kamra import api

	datos = api.booking_summary_to_email(reservation)
	res = datos["reservation"]
	mail = compose(res, datos["money"], datos["collection"])
	clave = frappe.cache.make_key(f"kamra_uy:resumen:{res.name}")
	if not frappe.cache.set(clave, mail["to"], ex=ANTIDOBLE, nx=True):
		return {"sent_to": mail["to"]}  # el doble clic: ya salió uno hace menos de un minuto
	try:
		confirmation.encolar(mail, res)  # HR-425: al de una plataforma, en texto
	except confirmation.CorreoNoValido:
		frappe.cache.delete(clave)
		frappe.throw("The guest's email address is not valid: correct it in their profile and try again.")
	except Exception as e:
		frappe.cache.delete(clave)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		frappe.throw("The email could not be sent: try again in a moment.")
	api.log_booking_summary_email(res)
	return {"sent_to": mail["to"]}


def paga_el_grupo(res, money: dict) -> bool:
	"""La habitación la paga la cuenta común de su grupo: lo dice la cuenta (`source` «group») o, alojada o ya ida, la
	regla de Kamra de a qué folio va la noche (kamra.folio.paid_by_group)."""
	if money.get("source") == "group":
		return True
	if not res.get("group_booking"):
		return False
	from kamra.folio import paid_by_group

	return paid_by_group(res)


def importes(res, money: dict, col: dict | None, de_grupo: bool | None = None) -> dict:
	"""{"filas": [(clave, valor)], "nota": str | None} del resumen de `res`, con `money` = _stay_balance y `col` =
	collection de esa reserva (D-S473-M); clave en CLAVES, la nota en el idioma de nadie: una clave de texts.RESUMEN
	(«nota_grupo» o «nota_plataforma»). Pura con `de_grupo` dado (sin él, `paga_el_grupo`)."""
	if money.get("unknown"):
		frappe.throw("The bill of this booking is being updated: try again in a minute.")
	cobra = res.get("ota_collect")
	if paga_el_grupo(res, money) if de_grupo is None else de_grupo:
		# HR-501: alojada, lo que la ficha y su página de pago le piden (lo suyo y, si es la última, lo del grupo)
		clave = "pendiente_hotel" if cobra in ("OTA", "Virtual card") else "pendiente"
		debe = flt(money.get("due")) if res.get("status") == "Checked In" else 0.0
		# HR-514: a la última, que paga lo que queda del grupo, no se le dice que la estadía va a la cuenta del grupo
		nota = None if debe > _CENT and flt(money.get("group_part")) > _CENT else "nota_grupo"
		return {"filas": [(clave, debe)] if debe > _CENT else [], "nota": nota}
	filas = []
	if cobra in ("OTA", "Virtual card"):
		nota = "nota_plataforma"  # lo pagó en la plataforma: nunca el total ni lo pagado
		if cobra == "OTA":
			filas.append(("pendiente_hotel", flt(money.get("due"))))
		elif col and col.get("collector") == "Hotel" and col.get("state") == "to_collect":
			filas.append(("pendiente_hotel", flt(col.get("due"))))  # la tarjeta ya se cobró: lo que queda es suyo
	else:
		nota = None
		filas += [("total", guest_total(money)), ("pagado", flt(money.get("paid"))),
		          ("pendiente", flt(money.get("due")))]
	if col and col.get("state") == "refund_due":
		filas.append(("a_favor", flt(col.get("guest_refund"))))  # HR-530: nunca lo que vuelve a la tarjeta de la plataforma
	return {"filas": [(clave, valor) for clave, valor in filas if valor > _CENT], "nota": nota}


def compose(res, money: dict, col: dict | None) -> dict:
	"""{to, subject, message, sender, reply_to, idioma, texto, llano} del resumen de `res` (money y col, como importes)."""
	from kamra.folio import paid_for_group

	if del_grupo := paid_for_group(res.name, flt(money.get("paid"))):  # HR-514: lo que pagó por la cuenta de su grupo, también lo pagó él
		money = {**money, "total": flt(money.get("total")) + del_grupo, "paid": flt(money.get("paid")) + del_grupo}
	prop = confirmation._property(res)
	idioma = marca.idioma(res.get(confirmation.LANGUAGE_FIELD) or prop.booking_language)
	r, t = texts.RESUMEN[idioma], TEXTOS[idioma]
	datos = confirmation._datos(res, prop, idioma)
	# las cifras son las de la cuenta (importes), nunca las de la confirmación
	datos.pop("total", None)
	datos.pop("pagado", None)
	estado = res.get("status")
	filas_estado = [(r["estado"], r["estados"][estado])]
	if estado == "Pending Payment" and res.get("hold_expires_on"):
		vence = get_datetime(res.hold_expires_on)
		fecha = formato.fecha_corta(vence.date(), idioma)
		filas_estado.append((r["guardada"], r["guardada_hasta"].format(
			fecha=fecha if idioma == "en" else fecha.lower(), hora=formato.hora(vence.time()))))
	if estado == "Checked In" and res.get("room"):  # el número, solo al que ya está en ella
		numero = frappe.db.get_value("Room", res.room, "room_number") or res.room
		datos["habitacion"] = " · ".join(x for x in (datos["habitacion"], numero) if x)
	estadia = [(r["comidas"], r["desayuno"])]  # siempre el desayuno, y nunca otro régimen (V-3)
	if eta := (res.get("eta") or "").strip():
		estadia.append((r["llegada_estimada"], eta))
	dinero = importes(res, money, col)
	rotulos = {"total": t["total"], "pagado": t["pagado"], "pendiente": texts.PAGO[idioma]["pendiente"],
	           "pendiente_hotel": r["pendiente_hotel"], "a_favor": r["a_favor"]}
	notas = []
	if dinero["nota"] == "nota_grupo":
		notas.append(r["nota_grupo"])
	elif dinero["nota"]:
		notas.append(r["nota_plataforma"].format(canal=confirmation._una_linea(res.get("channel")) or r["plataforma"]))
	if any(clave in ("pendiente", "pendiente_hotel") for clave, _ in dinero["filas"]):
		notas.append(r["pedir_enlace"])  # nunca el enlace (D-HR-109): se lo pide al hotel
	datos.update(
		titulo=r["titulo"], intro=r["intro"], estado=filas_estado, estadia=estadia,
		filas_dinero=[(rotulos[clave], formato.importe(valor, datos["moneda"], idioma)) for clave, valor in dinero["filas"]],
		nota=notas, sin_aviso_iva=estado not in POR_VENIR,
		cancelacion=datos["cancelacion"] if estado in POR_VENIR and not confirmation.de_plataforma(res) else None,
	)
	_, html = confirmation.render(datos, idioma)
	return {"to": confirmation.guest_email(res), "subject": r["asunto"].format(hotel=datos["hotel"]),
	        "message": correo.envolver(html, idioma), "sender": confirmation.sender(prop),
	        "reply_to": datos["correo"] or None, "idioma": idioma,
	        "texto": confirmation.texto_si_plataforma(res, html, idioma), "llano": correo.texto(html, idioma)}

