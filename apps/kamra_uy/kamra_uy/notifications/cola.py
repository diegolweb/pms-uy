"""Los correos que no salen a la primera (HR-454): se reintentan durante un día y, si al final no salen, recepción se entera.

Frappe prueba cada correo de la cola cuatro veces en 12 minutos (frappe.email.queue.flush, `get_email_retry_limit`) y lo
deja en «Error» para siempre: si Resend, su clave o la red fallaban ese rato, la confirmación, la copia a reservas@ o la
consulta de la web no salían nunca y nadie lo sabía.

`reintenta`, cada 30 minutos (hooks.py), devuelve a la cola los que están en «Error» y se encolaron en las últimas
`HORAS`: Frappe hace con cada uno un intento más (ya no le quedan) y, si falla, vuelve a «Error» hasta la pasada
siguiente. A quien ya lo recibió no se le repite: cada destinatario guarda el suyo (Email Queue Recipient). Se deja de
intentar (`RENDIDO` en `retry`, un número al que Frappe no llega) y suena una vez la campana de recepción cuando:
- pasaron las `HORAS`; o
- la reserva se canceló después de encolarse: un «Tu reserva está confirmada» que llega detrás del «está cancelada»
  confunde más que no llegar;
- las fechas de la reserva cambiaron después y al mismo destinatario ya se le escribió con las nuevas; o
- es el del enlace de pago y el enlace venció.
El del enlace que ya se pagó, se anuló o se cambió por otro tampoco sale, y sin campana (`CALLADO`): no hay nada que decirle
al huésped. El agradecimiento de después de la salida (85B) nunca suena: si se deshizo la salida o pasaron las `HORAS`, se
calla.

Los que ya estaban en «Error» cuando esto llega al sitio no salen nunca: los marca `VIEJO` el parche
kamra_uy.patches.v1_0.correos_viejos_en_error.

La señal «correo» del vigía (kamra_uy.health.checks) sale de `atascados`.
"""

from __future__ import annotations

from email import policy
from email.parser import HeaderParser

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

HORAS = 24
RENDIDO = 100  # en Email Queue.retry: ya no se intenta y la campana sonó (el tope de Frappe es de 3)
VIEJO = 101  # estaba en «Error» antes de HR-454: ni se intenta ni se avisa
CALLADO = 102  # el del enlace de pago que ya no está abierto, y el agradecimiento que se deja: ídem
ENLACE_PREFIX = "kamra-uy-enlace."  # el Message-Id del correo de un enlace lleva su Payment Link Record
CANCELADAS = ("Cancelled", "No Show")
FECHAS = ("check_in_date", "check_out_date")
BELL_HUESPED = "No salió el correo «{asunto}» a {para}: avísale por otro medio."
BELL_CONSULTA = "No llegó al hotel el correo «{asunto}»: escríbele a {para}."
BELL_HOTEL = "No salió el correo «{asunto}» a {para}."
LOG_TITLE = "kamra_uy: un correo sin salir que no se pudo reintentar"


def reintenta() -> None:
	"""Cada 30 minutos: otro intento para cada correo en «Error» de las últimas `HORAS`, y la campana del que se deja."""
	if frappe.are_emails_muted() or cint(frappe.db.get_default("suspend_email_queue")):
		return
	limite = add_to_date(now_datetime(), hours=-HORAS)
	filas = frappe.get_all("Email Queue", filters={"status": "Error", "retry": ["<", RENDIDO]},
	                       fields=["name", "creation", "message_id", "reference_doctype", "reference_name"], order_by="creation asc")
	for fila in filas:
		frappe.db.savepoint("kamra_uy_cola")
		try:
			enlace = _enlace(fila)
			if enlace and enlace.state != "Open":
				frappe.db.set_value("Email Queue", fila.name, "retry", CALLADO)
			elif _es_gracias(fila) and (get_datetime(fila.creation) < limite or not _salio(fila)):
				frappe.db.set_value("Email Queue", fila.name, "retry", CALLADO)
			elif get_datetime(fila.creation) < limite or _ya_no_vale(fila, enlace):
				_se_rinde(fila)
			else:
				_otra_vez(fila.name)
		except Exception as e:
			frappe.db.rollback(save_point="kamra_uy_cola")
			frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Email Queue",
			                 reference_name=fila.name)  # sin traza: ni el destinatario ni el cuerpo (HR-21)


def message_id_del_enlace(link_id: str) -> str | None:
	"""El Message-Id del correo del enlace `link_id`: con él se sabe, al reintentarlo, si el enlace sigue abierto. Lleva el
	nombre de su registro (al azar), nunca el `link_id`. None si no tiene registro."""
	registro = frappe.db.get_value("Payment Link Record", {"link_id": link_id}, "name")
	return f"{ENLACE_PREFIX}{registro}.{frappe.generate_hash(length=10)}@{frappe.local.site}" if registro else None


def _enlace(fila):
	"""{state, expires_at} del enlace de pago que lleva el correo, o None si no es el de un enlace."""
	if not (fila.message_id or "").startswith(ENLACE_PREFIX):
		return None
	registro = fila.message_id.removeprefix(ENLACE_PREFIX).partition(".")[0]
	return frappe.db.get_value("Payment Link Record", registro, ["state", "expires_at"], as_dict=True)


def _es_gracias(fila) -> bool:
	from kamra_uy.notifications import gracias

	return (fila.message_id or "").startswith(gracias.PREFIX)


def _salio(fila) -> bool:
	return frappe.db.get_value("Reservation", fila.reference_name, "status") == "Checked Out"


def _ya_no_vale(fila, enlace=None) -> bool:
	"""El correo de un enlace que venció, el de una reserva que se canceló (o no se presentó) después de encolarlo, el de una
	que ya se eliminó y el que lleva las fechas de antes cuando ya salió otro con las nuevas."""
	if enlace and enlace.expires_at and get_datetime(enlace.expires_at) <= now_datetime():
		return True
	if fila.reference_doctype != "Reservation" or not fila.reference_name:
		return False
	res = frappe.db.get_value("Reservation", fila.reference_name, ["status", "cancelled_on"], as_dict=True)
	if not res:
		return True
	# el aviso de la cancelación se encola al cancelar, en la misma petición: nunca antes de `cancelled_on`
	if res.status in CANCELADAS and res.cancelled_on and get_datetime(fila.creation) < get_datetime(res.cancelled_on):
		return True
	return _hay_otro_con_las_fechas_nuevas(fila)


def _hay_otro_con_las_fechas_nuevas(fila) -> bool:
	"""Si, después de encolar este correo, cambiaron las fechas de la reserva (su historial) y a alguno de sus destinatarios
	se le encoló otro de la misma reserva: todos se escriben con las fechas del momento."""
	historial = frappe.get_all("Version", filters={"ref_doctype": "Reservation", "docname": fila.reference_name,
	                                               "creation": [">", fila.creation]},
	                           fields=["creation", "data"], order_by="creation desc")
	cambio = next((v.creation for v in historial
	               if any(c[0] in FECHAS for c in frappe.parse_json(v.data or "{}").get("changed") or [])), None)
	if not cambio:
		return False
	nuevos = frappe.get_all("Email Queue", pluck="name", filters={
		"reference_doctype": "Reservation", "reference_name": fila.reference_name, "creation": [">=", cambio]})
	para = frappe.get_all("Email Queue Recipient", filters={"parent": fila.name, "status": ["!=", "Sent"]}, pluck="recipient")
	return bool(nuevos and para and frappe.db.exists("Email Queue Recipient", {
		"parent": ["in", nuevos], "recipient": ["in", para]}))


def _otra_vez(name: str) -> None:
	a_medias = frappe.db.exists("Email Queue Recipient", {"parent": name, "status": "Sent"})
	frappe.db.set_value("Email Queue", name, "status", "Partially Sent" if a_medias else "Not Sent")


def _se_rinde(fila) -> None:
	from kamra.notifications import record
	from kamra.public_api import default_property

	from kamra_uy.contact import form

	frappe.db.set_value("Email Queue", fila.name, "retry", RENDIDO)
	asunto, responder_a = _cabeceras(fila.name)
	para = ", ".join(frappe.get_all("Email Queue Recipient", filters={"parent": fila.name, "status": ["!=", "Sent"]},
	                                pluck="recipient"))
	texto = BELL_HUESPED if fila.reference_doctype in ("Reservation", "Guest") else BELL_HOTEL
	if (fila.message_id or "").startswith(form.MESSAGE_ID_PREFIX):
		texto, para = BELL_CONSULTA, responder_a  # recepción no la leyó: de quién es y cómo contestarle
	reserva = fila.reference_name if fila.reference_doctype == "Reservation" else None
	propiedad = frappe.db.get_value("Reservation", reserva, "property") if reserva else None
	record(propiedad or default_property(), "front-desk", texto.format(asunto=asunto[:120], para=para),
	       doctype="Email Queue", name=fila.name, route=f"/reservations?open={reserva}" if reserva else None)


def _cabeceras(name: str) -> tuple[str, str]:
	"""(asunto, Reply-To) del correo, descodificados y en una línea."""
	crudo = frappe.db.get_value("Email Queue", name, "message") or ""
	m = HeaderParser(policy=policy.default).parsestr(crudo)
	return tuple(" ".join(str(m.get(h) or "").split()) for h in ("Subject", "Reply-To"))


def atascados(now, minutos: int) -> dict:
	"""{"n", "desde"}: los correos de los últimos dos días que llevan más de `minutos` sin salir (en la cola, a medias o en
	«Error», se sigan intentando o no) y cuándo se encoló el más antiguo."""
	filas = frappe.get_all("Email Queue", filters=[
		["status", "in", ["Not Sent", "Sending", "Partially Sent", "Error"]], ["retry", "not in", [VIEJO, CALLADO]],
		["creation", ">=", add_to_date(now, hours=-2 * HORAS)], ["creation", "<", add_to_date(now, minutes=-minutos)]],
		or_filters=[["send_after", "is", "not set"], ["send_after", "<", add_to_date(now, minutes=-minutos)]],
		fields=["creation"], order_by="creation asc", limit=500)
	return {"n": len(filas), "desde": filas[0].creation if filas else None}
