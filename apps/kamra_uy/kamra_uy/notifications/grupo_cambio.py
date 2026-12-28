"""HR-524D: recepción cancela o cambia alguna habitación de una reserva web de varias (el fundador, 17-12, respuesta 5:
«Acepto A»): el huésped recibe UN correo, de la principal, con lo que se canceló o cambió, lo que se le devuelve y cómo
queda su reserva. Nada por cada habitación.

El dinero lo pone Kamra (kamra.group_money): cancelada una dentro de plazo, lo suyo queda por devolver en la cuenta donde
se pagó; fuera de plazo, su penalidad se paga con lo del grupo; cambiada de fechas o de tipo, la diferencia se pide o se
devuelve contra el pago del grupo, como con una sola. Si la que se cancela es la principal, Kamra pasa lo de las demás a
la cuenta del grupo y otra pasa a ser la principal (kamra.public_api.on_room_ended).

Cómo: al validar el primer cambio de una habitación confirmada del grupo (cancelada, o con otras fechas o tipo), se
guarda cómo estaba la reserva entera y lo que había por devolver; al confirmar la transacción (`before_commit`), se
compara con cómo quedó y sale un correo por grupo, aunque recepción haya tocado varias habitaciones de una vez
(kamra.api.group_cancel, group_amend_dates). Si no queda ninguna, es el aviso de cancelación de siempre
(notifications/cancelada.py), con «Habitaciones». Sale desde la principal, con la referencia que el huésped conoce
(booking/grupo.referencia). Mismas guardas que el aviso de cancelación: solo las de la web, nunca lo que hace una
plataforma o la IA (que avisa ella), y nunca frena el cambio: si no puede encolarse, su porqué va al Error Log.
"""

from __future__ import annotations

from functools import partial
from html import escape

import frappe
from frappe.utils import flt, getdate
from kamra.lost_race import LOST

from kamra_uy.booking import grupo
from kamra_uy.branding import correo, marca
from kamra_uy.notifications import cancelada, confirmation, formato, texts

LOG_TITLE = "kamra_uy: correo de cambios de una reserva de varias habitaciones sin enviar"
_SAVEPOINT = "kamra_uy_group_change_mail"
_FLAG = "kamra_uy_grupo_antes"
LIVE = ("Confirmed", "Pending Payment", "Held", "Checked In")
_FIELDS = ["name", "status", "check_in_date", "check_out_date", "room_type", "adults", "children", "amount_after_tax",
           "cancellation_fee", "cancellation_number", "tax_amount"]


def _rooms(group: str) -> dict:
	return {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group, "source": grupo.SOURCE},
	                                          fields=_FIELDS, order_by="name asc")}


def _over(group: str) -> float:
	"""Lo que el grupo tiene por devolver ahora (kamra.group_money)."""
	from kamra.group_money import in_the_end

	position = in_the_end(group)
	return round(sum(flt(x) for _n, _f, x in position.over()), 2) if position else 0.0


def _stay(r) -> tuple:
	return (str(getdate(r.check_in_date)), str(getdate(r.check_out_date)), r.room_type)


def on_reservation_validate(doc, method=None) -> None:
	"""validate de Reservation: antes del primer cambio de una habitación confirmada de una reserva web de varias, cómo
	estaba la reserva entera."""
	before = doc.get_doc_before_save()
	if not before or before.status != "Confirmed" or not texts.BORRADORES_OK or confirmation._quiet():
		return
	if not (doc.status == "Cancelled" or (doc.status == "Confirmed" and _stay(doc) != _stay(before))):
		return
	if confirmation.de_plataforma(doc) or any(frappe.flags.get(f) for f in (
			"kamra_from_channel", "kamra_public_booking")) or doc.flags.get("kamra_assistant_change") or doc.flags.get("kamra_room_swap"):
		return  # el intercambio de habitaciones (kamra.room_swap) lo cuenta el hotel, no un correo
	group = grupo.de_varias(doc)
	antes = frappe.flags.get(_FLAG)
	if antes is None:
		antes = frappe.flags[_FLAG] = {}
	if not group or group in antes:
		return
	antes[group] = {"rooms": _rooms(group), "over": _over(group)}
	frappe.db.before_commit.add(partial(_avisa, group))
	frappe.db.before_rollback.add(partial(_olvida, group))


def _olvida(group: str) -> None:
	(frappe.flags.get(_FLAG) or {}).pop(group, None)


def _avisa(group: str) -> None:
	"""before_commit: el correo de lo que cambió en `group` desde la foto. Nunca frena la transacción."""
	antes = (frappe.flags.get(_FLAG) or {}).pop(group, None)
	if not antes:
		return
	frappe.db.savepoint(_SAVEPOINT)
	try:
		sent = send(group, antes)
	except LOST:
		raise
	except Exception as e:
		frappe.db.rollback(save_point=_SAVEPOINT)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Group Booking",
		                 reference_name=group)  # sin traza: ni el destinatario ni las variables locales
		return
	frappe.db.release_savepoint(_SAVEPOINT)
	return sent


def send(group: str, antes: dict) -> bool:
	"""Encola el correo y marca las habitaciones canceladas (su aviso, una vez). False si no hubo nada que decir o a
	quién."""
	ahora = _rooms(group)
	before = antes["rooms"]
	cancelled = [ahora[n] for n, r in before.items() if r.status == "Confirmed" and n in ahora
	             and ahora[n].status == "Cancelled"]
	changed = [(before[n], ahora[n]) for n, r in before.items() if r.status == "Confirmed" and n in ahora
	           and ahora[n].status in LIVE and _stay(ahora[n]) != _stay(r)]
	if not cancelled and not changed:
		return False
	main = frappe.get_doc("Reservation", frappe.db.get_value("Group Booking", group, "master_reservation"))
	ref = frappe.get_doc("Reservation", grupo.referencia(group))
	try:
		mail = compose(main, ref, cancelled, changed, [r for r in ahora.values() if r.status in LIVE],
		               round(_over(group) - antes["over"], 2))
		if mail:
			confirmation.encolar(mail, main)
	except confirmation.CorreoNoValido:
		confirmation.avisa_correo_no_valido(main)
		return False
	for r in cancelled:
		frappe.db.set_value("Reservation", r.name, cancelada.SENT_FIELD, frappe.utils.now_datetime(),
		                    update_modified=False)
	return bool(mail)


def compose(main, ref, cancelled: list, changed: list, live: list, refund: float) -> dict | None:
	to = confirmation.guest_email(ref) or confirmation.guest_email(main)
	if not to:
		return None
	prop = frappe.db.get_value("Property", main.property, confirmation.PROPERTY_FIELDS, as_dict=True)
	idioma = marca.idioma(ref.get(confirmation.LANGUAGE_FIELD) or prop.booking_language)
	datos = {
		"hotel": prop.property_name or main.property,
		"nombre": (ref.get("guest_name") or "").strip(),
		"referencia": ref.name,
		"numero": ", ".join(r.cancellation_number for r in cancelled if r.cancellation_number),
		"cargo": round(sum(flt(r.cancellation_fee) for r in cancelled), 2),
		"moneda": (prop.currency or "").upper(),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
	}
	if not live:
		# no queda ninguna: el aviso de cancelación de siempre, con las habitaciones que tenía
		datos.update(llegada=min(getdate(r.check_in_date) for r in cancelled),
		             salida=max(getdate(r.check_out_date) for r in cancelled),
		             habitaciones=confirmation.lineas_de(cancelled, idioma), habitacion="")
		subject, html = cancelada.render(datos, idioma)
	else:
		datos.update(
			canceladas=confirmation.lineas_de(cancelled, idioma) if cancelled else [],
			cambios=[(_linea(a, idioma), _linea(b, idioma)) for a, b in changed],
			llegada=min(getdate(r.check_in_date) for r in live), salida=max(getdate(r.check_out_date) for r in live),
			habitaciones=confirmation.lineas_de(live, idioma) if len(live) > 1 else [],
			habitacion=confirmation.room_name(live[0], idioma),
			total=confirmation.total_de_todas(live),
			devuelto=max(0.0, refund),
			pendiente=_pendiente(live))
		subject, html = render(datos, idioma)
	return {"to": to, "subject": subject, "message": correo.envolver(html, idioma),
	        "sender": confirmation.sender(prop), "reply_to": datos["correo"] or None, "idioma": idioma}


def _linea(r, idioma: str) -> str:
	"""Una habitación y sus fechas: «1 × Doble, 2 personas · Jue 21 ene 2027 → Dom 24 ene 2027»."""  # noqa: RUF002
	from kamra_uy.notifications.cambio import _tramo

	return f"{confirmation.lineas_de([r], idioma)[0]} · {_tramo(r.check_in_date, r.check_out_date, idioma)}"


def _pendiente(live: list) -> float:
	"""Lo que falta pagar de lo que queda (kamra.api._stay_balances, la regla de la ficha y de «Hoy», con lo pagado en
	Caja Mayor: D-HR-172)."""
	from kamra.api import _stay_balances
	from kamra.channel_payments import paid_outside_shown

	money = paid_outside_shown(_stay_balances([r.name for r in live]))
	return round(sum(max(0.0, flt(m.get("due"))) for m in money.values()), 2)


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) del correo de cambios. Todo lo de la reserva va escapado."""
	t, b, c = texts.TEXTOS[idioma], texts.BORRADORES[idioma], texts.CAMBIO[idioma]
	g, r = texts.GRUPO_CAMBIO[idioma], texts.RESUMEN[idioma]
	moneda = datos["moneda"]
	filas = [(t["referencia"], datos["referencia"])]
	filas += [(g["cancelada"] if i == 0 else "", linea) for i, linea in enumerate(datos["canceladas"])]
	if datos["canceladas"]:
		if datos["numero"]:
			filas.append((b["numero_cancelacion"], datos["numero"]))
		filas.append((b["cargo_cancelacion"], formato.importe(datos["cargo"], moneda, idioma)
		              if datos["cargo"] > 0.005 else c["sin_cargo"]))
	for antes, ahora in datos["cambios"]:
		filas += [(c["antes"], antes), (c["ahora"], ahora)]
	queda = [
		(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		(t["salida"], formato.fecha_corta(datos["salida"], idioma)),
		*([(texts.GRUPO[idioma]["habitaciones"] if i == 0 else "", linea)
		   for i, linea in enumerate(datos["habitaciones"])] if datos["habitaciones"]
		  else [(t["habitacion"], datos["habitacion"])]),
		(c["total_nuevo"], formato.importe(datos["total"], moneda, idioma)),
	]
	if datos["devuelto"] > 0.005:
		queda.append((c["te_devolvemos"], formato.importe(datos["devuelto"], moneda, idioma)))
	if datos["pendiente"] > 0.005:
		queda.append((r["pendiente_hotel"], formato.importe(datos["pendiente"], moneda, idioma)))
	partes = [
		f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(g["titulo"])}</h1>',
		f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
		f"<p>{escape(g['intro'])}</p>",
		_tabla(filas),
		f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(g["queda"])}</h2>',
		_tabla(queda),
		f"<p>{escape(c['devolucion_medio'])}</p>" if datos["devuelto"] > 0.005 else "",
		f"<p>{escape(r['pedir_enlace'])}</p>" if datos["pendiente"] > 0.005 else "",
	]
	contacto = [escape(datos["telefono"])] if datos["telefono"] else []
	if datos["correo"]:
		contacto.append(correo.enlace(datos["correo"], f"mailto:{datos['correo']}"))
	if contacto:
		partes.append(f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(t["contacto"])}</h2>'
		              f'<p style="margin:0;">{" · ".join(contacto)}</p>')
	partes.append(f'<p style="margin-top:24px;">{escape(t["ayuda"])}</p>')
	partes.append(f"<p>{escape(t['despedida'].format(hotel=datos['hotel']))}</p>")
	return g["asunto"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)


def _tabla(filas: list[tuple[str, str]]) -> str:
	return ('<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
	        'style="border-collapse:collapse;margin:16px 0 24px 0;">'
	        + "".join(confirmation._fila(*f) for f in filas) + "</table>")
