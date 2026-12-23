"""«Reserva Modificada» a reservas@ (HR-466, G-4 de la auditoría; el fundador, 08-12, «Ok»: D-HR-129).

Cuando una plataforma cambia las fechas, la habitación o el importe de una reserva, el hotel recibe en el correo de la
Property, el de su «Nueva Reserva» (HR-408) y su «Reserva Cancelada» (HR-417), un correo con el antes y el después y los
datos de la reserva como queda. Sale del mismo guardado que la campana de HR-454 (kamra.channel_manager._change_stay, con
`flags.kamra_from_channel`): uno por cambio, y ninguno por una nota, una hora de llegada o una revisión repetida, que no
mueven esos campos. Lo que cambia recepción o el huésped no lo lleva, ni la carga de la planilla. Al huésped no se le
escribe nada. Como las otras dos copias, nunca frena el cambio: su propio savepoint y, si no sale, su porqué al Error Log,
sin datos personales.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt, getdate, now_datetime
from kamra.lost_race import LOST

from kamra_uy.notifications import cancelada, confirmation, formato, texts

LOG_TITLE = "kamra_uy: copia al hotel de la reserva modificada sin enviar"
_SAVEPOINT = "kamra_uy_hotel_change_mail"


def on_reservation_update(doc, method=None) -> None:
	"""on_update de Reservation: lo que cambia la plataforma llega al hotel."""
	if not doc.flags.get("kamra_from_channel") or frappe.flags.get(confirmation.HOTEL_QUIET) or confirmation._loading():
		return
	before = doc.get_doc_before_save()
	if not before or (doc.get(confirmation.HOTEL_FIELD) and not before.get(confirmation.HOTEL_FIELD)):
		return  # recién entrada, o su «Nueva Reserva» sale en este mismo guardado (confirmation._ota_arrival)
	if _cambia(doc, before):
		send_to_the_hotel(doc, before)


def _cambia(doc, before) -> bool:
	return (any(getdate(doc.get(f)) != getdate(before.get(f)) for f in ("check_in_date", "check_out_date"))
	        or doc.get("room_type") != before.get("room_type")
	        or abs(flt(doc.get("amount_after_tax")) - flt(before.get("amount_after_tax"))) >= 0.01)


def send_to_the_hotel(res, before) -> bool:
	"""Encola la «Reserva Modificada» al correo de la Property. False si no pudo."""
	frappe.db.savepoint(_SAVEPOINT)
	try:
		mail = confirmation.compose_for_the_hotel(res, modificada=_cambio(res, before))
		frappe.sendmail(recipients=[mail["to"]], subject=mail["subject"], message=mail["message"], sender=mail["sender"])
	except confirmation.PropertySinCorreo:
		frappe.db.rollback(save_point=_SAVEPOINT)
		frappe.logger("kamra_uy").warning(f"copia al hotel del cambio sin enviar: la Property no tiene correo ({res.name})")
		return False
	except LOST:
		raise  # la base ya deshizo la transacción entera, y el cambio con ella
	except Exception as e:
		frappe.db.rollback(save_point=_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_SAVEPOINT)
	return True


def _cambio(res, before) -> dict:
	"""{frase, filas: [(rótulo, antes, ahora)]}: quién la cambió y cuándo, y solo lo que cambió."""
	from kamra.folio import beyond_total

	t = texts.TEXTOS["es"]
	# el de ahora, el mismo que dice el cuerpo; el de antes, lo que cambió sobre él
	ahora = confirmation.total_de(res)
	cuesta = [flt(x.amount_after_tax) + beyond_total(x) for x in (before, res)]
	antes = round(ahora - cuesta[1] + cuesta[0], 2)
	moneda = (frappe.get_cached_value("Property", res.property, "currency") or "").upper()
	filas = [(rotulo, *(valor(x) for x in (before, res))) for rotulo, valor in (
		(t["llegada"], lambda x: formato.fecha_corta(getdate(x.check_in_date), "es")),
		(t["salida"], lambda x: formato.fecha_corta(getdate(x.check_out_date), "es")),
		(t["habitacion"], lambda x: confirmation.room_name(x, "es")),
		(t["total"], lambda x: formato.importe(ahora if x is res else antes, moneda, "es")),
	)]
	return {"frase": texts.MODIFICADA["frase"].format(canal=confirmation._origen(res), **cancelada.cuando_fue(now_datetime())),
	        "filas": [f for f in filas if f[1] != f[2]]}
