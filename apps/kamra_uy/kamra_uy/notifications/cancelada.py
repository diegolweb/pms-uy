"""El aviso de cancelación al huésped (HR-374; el fundador, 26-11: «Te doy el ok a esos otros 2 emails»).

Cuando una reserva confirmada pasa a Cancelled (kamra.api.cancel_reservation, desde recepción o desde la web), kamra_uy
encola UN correo al huésped con la misma plantilla que la confirmación (kamra_uy.branding.correo.envolver), en el idioma
de la reserva, desde el correo de la Property y con las respuestas al mismo. Lleva la referencia, el número de
cancelación, las fechas, la habitación y, si Kamra cobró algo al cancelar, cuánto. Mismas reglas que la confirmación:
solo si el huésped tiene correo, solo las de la web y las de recepción, nunca una de plataforma (les escribe la
plataforma), y una sola vez (`uy_cancellation_mail_on`). Una reserva que nunca se confirmó (retenida que caduca o se
suelta) no lo lleva: no llegó a ser suya. Sus textos van tras texts.BORRADORES_OK: apagado, no sale. Y nunca
frena la cancelación: si no puede encolarse, se deshace solo el correo y su porqué va al Error Log de la reserva.

HR-417 (el fundador, 04-12: «Necesito que las cancelaciones tambien lleguen al correo reservas@, al igual que lo hacen
todas las reservas nuevas. Que lleguen todas, tanto de OTAs como de la web»): al pasar de Confirmed a Cancelled una
reserva de CUALQUIER origen (la web, recepción o una plataforma, también la baja de una modificación de Booking), el
hotel recibe en el correo de la Property, el de su «Nueva Reserva» (HR-408), una copia con el asunto «Reserva Cancelada:
<nombre> - <tipo de habitación> - dd/mm/aaaa-dd/mm/aaaa - Origen: <origen>» y el mismo cuerpo que aquella, con arriba
del todo que está cancelada y cuándo (hora de Uruguay). Una vez por reserva (`uy_hotel_cancellation_mail_on`), sin
depender del aviso al huésped ni de sus textos; no la lleva lo que nunca fue una reserva confirmada (una retenida que
caduca o se suelta, una solicitud sin confirmar), ni la carga de la planilla ni una instalación (como la de HR-408), y
nunca frena la cancelación (su propio savepoint; su porqué, sin datos personales, al Error Log de la reserva).
"""

from __future__ import annotations

from html import escape
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import flt, get_datetime, get_system_timezone, now_datetime
from kamra.lost_race import LOST

from kamra_uy.booking import grupo
from kamra_uy.branding import correo, marca
from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.notifications.texts import TEXTOS

MODULE = confirmation.MODULE
SENT_FIELD = "uy_cancellation_mail_on"
LOG_TITLE = "kamra_uy: aviso de cancelación sin enviar"
_SAVEPOINT = "kamra_uy_cancellation_mail"
SOURCES = (confirmation.SOURCE, *confirmation.RECEPCION)
HOTEL_FIELD = "uy_hotel_cancellation_mail_on"  # HR-417: la copia al hotel de la cancelación, encolada
HOTEL_LOG_TITLE = "kamra_uy: copia al hotel de la cancelación sin enviar"
_HOTEL_SAVEPOINT = "kamra_uy_hotel_cancellation_mail"
URUGUAY = "America/Montevideo"  # sin horario de verano desde 2015
CANCELADA_EL = "Cancelada el {fecha} a las {hora} (hora de Uruguay)."

FIELDS = {
	"Reservation": [
		{"fieldname": SENT_FIELD, "label": "Aviso de cancelación encolado", "fieldtype": "Datetime", "read_only": 1,
		 "no_copy": 1, "print_hide": 1, "insert_after": confirmation.SENT_FIELD, "module": MODULE,
		 "description": "Cuándo se encoló el aviso de cancelación al huésped: sale una sola vez."},
		{"fieldname": HOTEL_FIELD, "label": "Copia al hotel de la cancelación encolada", "fieldtype": "Datetime",
		 "read_only": 1, "no_copy": 1, "print_hide": 1, "insert_after": SENT_FIELD, "module": MODULE,
		 "description": "Cuándo se encoló la copia de la cancelación al correo del hotel (HR-417): sale una sola vez."},
	],
}


def ensure_fields() -> None:
	"""El campo de la Reservation (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


def _cancelled_now(doc) -> bool:
	if not texts.BORRADORES_OK or doc.get("source") not in SOURCES or confirmation.de_plataforma(doc):
		return False
	if doc.get("status") != "Cancelled" or doc.get(SENT_FIELD) or confirmation._quiet():
		return False
	if grupo.de_varias(doc):
		return False  # HR-524D: una habitación de una reserva web de varias: UN correo, de la principal (grupo_cambio)
	if doc.flags.get("kamra_assistant_change"):
		from kamra.assistant_changes import holder_email

		if holder_email(doc.name):
			return False  # HR-454: la pidió el huésped a la IA: se lo dice «Cambio aplicado», con lo que se le devuelve
	before = doc.get_doc_before_save()
	return bool(before) and before.get("status") == "Confirmed"


def _hotel_copy_due(doc) -> bool:
	"""HR-417: una reserva confirmada de cualquier origen que pasa a Cancelled y no tiene todavía su copia al hotel. Como
	la de HR-408: nada con la carga de la planilla (`kamra_uy_sin_copia_al_hotel`) ni en una instalación o migración."""
	if doc.get("status") != "Cancelled" or doc.get(HOTEL_FIELD):
		return False
	if confirmation._loading() or frappe.flags.get(confirmation.HOTEL_QUIET):
		return False
	before = doc.get_doc_before_save()
	if not before:
		return False
	# HR-454: la vendida sin confirmar por la que el hotel ya recibió su «Nueva Reserva» (o la perdió al cambiar de fechas)
	return before.get("status") == "Confirmed" or (before.get("status") == "Requested" and bool(
		doc.get(confirmation.HOTEL_FIELD)) and confirmation.de_plataforma(doc))


def on_reservation_update(doc, method=None) -> None:
	"""on_update de Reservation: la reserva confirmada que se cancela se lleva su aviso, una vez; y el hotel, su copia
	(HR-417), con su propia marca."""
	hotel = _hotel_copy_due(doc)
	if _cancelled_now(doc):
		send(doc)
	if hotel:
		send_to_the_hotel(doc)


def send(res) -> bool:
	"""Encola el aviso de `res` y lo marca. False si no hay a quién o no pudo encolarse (Error Log)."""
	frappe.db.savepoint(_SAVEPOINT)
	try:
		mail = None if frappe.db.get_value("Reservation", res.name, SENT_FIELD, for_update=True) else compose(res)
		if mail:
			confirmation.encolar(mail, res)
			sent = now_datetime()
			frappe.db.set_value("Reservation", res.name, SENT_FIELD, sent, update_modified=False)
	except confirmation.CorreoNoValido:
		frappe.db.rollback(save_point=_SAVEPOINT)
		confirmation.avisa_correo_no_valido(res)
		return False
	except LOST:
		raise  # la base ya deshizo la transacción entera, y la cancelación con ella
	except Exception as e:
		frappe.db.rollback(save_point=_SAVEPOINT)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)  # sin traza: ni el destinatario ni las variables locales
		return False
	frappe.db.release_savepoint(_SAVEPOINT)
	if not mail:
		return False
	res.set(SENT_FIELD, sent)
	return True


def compose(res) -> dict | None:
	to = confirmation.guest_email(res)
	if not to:
		return None
	prop = frappe.db.get_value("Property", res.property, confirmation.PROPERTY_FIELDS, as_dict=True)
	idioma = marca.idioma(res.get(confirmation.LANGUAGE_FIELD) or prop.booking_language)
	datos = {
		"hotel": prop.property_name or res.property,
		"nombre": (res.get("guest_name") or "").strip(),
		"referencia": res.name,
		"numero": (res.get("cancellation_number") or "").strip(),
		"llegada": res.check_in_date,
		"salida": res.check_out_date,
		"habitacion": confirmation.room_name(res, idioma),
		"cargo": flt(res.get("cancellation_fee")),
		"moneda": (prop.currency or "").upper(),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
	}
	subject, html = render(datos, idioma)
	return {"to": to, "subject": subject, "message": correo.envolver(html, idioma),
	        "sender": confirmation.sender(prop), "reply_to": datos["correo"] or None, "idioma": idioma}


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) en `idioma`, con las piezas de la confirmación. Todo lo de la reserva va escapado."""
	t, b = TEXTOS[idioma], texts.BORRADORES[idioma]
	filas = [(t["referencia"], datos["referencia"])]
	if datos["numero"]:
		filas.append((b["numero_cancelacion"], datos["numero"]))
	filas += [
		(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		(t["salida"], formato.fecha_corta(datos["salida"], idioma)),
		# HR-524D: la reserva web de varias habitaciones que se queda sin ninguna, «Habitaciones» y una línea por tipo
		*([(texts.GRUPO[idioma]["habitaciones"] if i == 0 else "", linea)
		   for i, linea in enumerate(datos["habitaciones"])] if datos.get("habitaciones")
		  else [(t["habitacion"], datos["habitacion"])]),
	]
	if datos["cargo"] > 0.005:
		filas.append((b["cargo_cancelacion"], formato.importe(datos["cargo"], datos["moneda"], idioma)))
	partes = [
		f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(b["cancelada"])}</h1>',
		f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
		f"<p>{escape(b['intro_cancelada'])}</p>",
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		'style="border-collapse:collapse;margin:16px 0 24px 0;">'
		+ "".join(confirmation._fila(*f) for f in filas) + "</table>",
	]
	contacto = [escape(datos["telefono"])] if datos["telefono"] else []
	if datos["correo"]:
		contacto.append(correo.enlace(datos["correo"], f"mailto:{datos['correo']}"))
	if contacto:
		partes.append(f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(t["contacto"])}</h2>'
		              f'<p style="margin:0;">{" · ".join(contacto)}</p>')
	partes.append(f'<p style="margin-top:24px;">{escape(b["ayuda_cancelada"])}</p>')
	partes.append(f"<p>{escape(b['despedida_cancelada'].format(hotel=datos['hotel']))}</p>")
	return b["asunto_cancelada"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)


# --- la copia al hotel (HR-417) ----------------------------------------------------------------------------------


def send_to_the_hotel(res) -> bool:
	"""Encola la «Reserva Cancelada» al correo de la Property y la marca (HR-417). False si no pudo (Error Log; si la
	Property no tiene correo, solo un aviso en el log del proceso, como la de HR-408). Si no se puede montar o encolar,
	se deshace solo ella, nunca la cancelación ni el aviso al huésped."""
	frappe.db.savepoint(_HOTEL_SAVEPOINT)
	try:
		if frappe.db.get_value("Reservation", res.name, HOTEL_FIELD, for_update=True):
			mail = None
		else:
			mail = compose_for_the_hotel(res)
			frappe.sendmail(recipients=[mail["to"]], subject=mail["subject"], message=mail["message"],
			                sender=mail["sender"])
			sent = now_datetime()
			frappe.db.set_value("Reservation", res.name, HOTEL_FIELD, sent, update_modified=False)
	except confirmation.PropertySinCorreo:
		frappe.db.rollback(save_point=_HOTEL_SAVEPOINT)
		frappe.logger("kamra_uy").warning(f"copia al hotel de la cancelación sin enviar: la Property no tiene correo "
		                                  f"({res.name})")
		return False
	except LOST:
		raise  # la base ya deshizo la transacción entera, y la cancelación con ella
	except Exception as e:
		frappe.db.rollback(save_point=_HOTEL_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=HOTEL_LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_HOTEL_SAVEPOINT)
	if not mail:
		return False
	res.set(HOTEL_FIELD, sent)  # que otro save de esta misma copia no lo borre
	return True


def compose_for_the_hotel(res) -> dict:
	"""{to, subject, message, sender}: la copia de la «Nueva Reserva» (confirmation.compose_for_the_hotel) con el asunto
	«Reserva Cancelada: …» y, arriba del todo, cuándo se canceló."""
	return confirmation.compose_for_the_hotel(res, cancelada=cancelada_el(res.get("cancelled_on") or now_datetime()))


def cancelada_el(cuando) -> str:
	"""«Cancelada el dd/mm/aaaa a las hh:mm (hora de Uruguay).» de `cuando`, que Kamra guarda en la hora del sistema."""
	return CANCELADA_EL.format(**cuando_fue(cuando))


def cuando_fue(momento) -> dict:
	"""{fecha: dd/mm/aaaa, hora: hh:mm}, en la hora de Uruguay, de un momento en la hora del sistema."""
	momento = get_datetime(momento)
	if momento.tzinfo is None:
		momento = momento.replace(tzinfo=ZoneInfo(get_system_timezone() or "UTC"))
	local = momento.astimezone(ZoneInfo(URUGUAY))
	return {"fecha": local.strftime("%d/%m/%Y"), "hora": local.strftime("%H:%M")}
