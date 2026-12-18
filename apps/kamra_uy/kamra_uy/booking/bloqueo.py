"""El aviso de muchas reservas de la web sin pagar a la vez (HR-469): «posible bloqueo de habitaciones».

Una reserva de la web guarda la habitación mientras se paga. Quien reserve sin pagar una y otra vez puede dejar el hotel
«sin disponibilidad» gratis. No se limita ninguna venta ni se pide cancelar nada: también pueden ser familias pagando. Suena
una vez la campana de recepción, con cuáles son. Suena cuando hay a la vez `TOTAL` reservas de la web sin pagar y con la habitación
aún guardada, o `MISMO` de la misma conexión, teléfono o correo; y no vuelve a sonar en `CALLA` segundos.

La conexión de cada reserva se guarda un día en redis, como huella (solo sirve para compararlas). Lo llama
`residence.book` tras cada reserva nueva. Nunca lanza.
HR-524: la de varias habitaciones (`residence.book_rooms`) guarda una habitación por reserva de Kamra, y así cuenta: cada
una es una habitación retenida sin pagar, con la misma conexión, teléfono y correo. Una familia que pide 4 o más hace
sonar la campana una vez (el aviso ya dice que pueden estar pagando); 20 personas de una vez sin pagar, también.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter

import frappe
from frappe.utils import now_datetime

TOTAL = 5
MISMO = 4
CALLA = 2 * 3600
DIA = 24 * 3600
NOMBRES = 5  # la campana corta la línea en 240 letras

TEXTO = {
	"es": "Posible bloqueo de habitaciones: {n} reservas de la web sin pagar a la vez. Pueden estar pagando; las que no se "
	      "paguen se liberan solas a las 2 horas. Son: {cuales}",
	"pt": "Possível bloqueio de quartos: {n} reservas do site sem pagar ao mesmo tempo. Podem estar pagando; as que não forem "
	      "pagas se liberam sozinhas em 2 horas. São: {cuales}",
	"en": "Possible room blocking: {n} unpaid website bookings at the same time. They may be paying now; any left unpaid are "
	      "released on their own after 2 hours. They are: {cuales}",
}


def tras_reservar(property: str, reservation: str | None) -> None:
	try:
		if reservation:
			_recuerda(reservation)
			_avisa(property)
	except Exception as e:
		# sin traza: lleva el teléfono y el correo del huésped
		frappe.log_error(title="kamra_uy: aviso de reservas sin pagar", message=type(e).__name__)


def tras_reservar_varias(property: str, main: str | None) -> None:
	"""HR-524: la reserva de varias habitaciones: la conexión de cada una y, después, el aviso, una vez."""
	try:
		if main:
			from kamra_uy.booking import grupo

			for room in grupo.habitaciones(frappe.get_doc("Reservation", main)) or [frappe._dict(name=main)]:
				_recuerda(room.name)
			_avisa(property)
	except Exception as e:
		frappe.log_error(title="kamra_uy: aviso de reservas sin pagar", message=type(e).__name__)


def sospechosas(filas: list, conexiones: dict) -> list[str]:
	"""Los nombres de las reservas que hay que mirar, o []. `filas`: name, phone, email. `conexiones`: name → conexión."""
	if len(filas) >= TOTAL:
		return [f["name"] for f in filas]
	for de in (lambda f: conexiones.get(f["name"]), lambda f: re.sub(r"\D", "", f.get("phone") or ""),
	           lambda f: (f.get("email") or "").strip().lower()):
		for valor, veces in Counter(filter(None, map(de, filas))).items():
			if veces >= MISMO:
				return [f["name"] for f in filas if de(f) == valor]
	return []


def _clave(reservation: str) -> bytes:
	return frappe.cache.make_key(f"uy_bloqueo:conexion:{reservation}")


def _recuerda(reservation: str) -> None:
	ip = getattr(frappe.local, "request_ip", None)
	if ip:
		frappe.cache.set(_clave(reservation), hashlib.sha256(ip.encode()).hexdigest(), ex=DIA)


def _avisa(property: str) -> None:
	from kamra.notifications import record

	filas = frappe.db.sql(
		"""SELECT r.name, g.phone, g.email FROM `tabReservation` r LEFT JOIN `tabGuest` g ON g.name = r.guest
		   WHERE r.property = %s AND r.source = 'Website' AND r.status = 'Pending Payment' AND r.hold_expires_on > %s
		   ORDER BY r.creation""", (property, now_datetime()), as_dict=True)
	if len(filas) < min(TOTAL, MISMO):
		return
	cuales = sospechosas(filas, {f.name: frappe.cache.get(_clave(f.name)) for f in filas})
	if not cuales or not frappe.cache.set(frappe.cache.make_key(f"uy_bloqueo:avisado:{property}"), 1, ex=CALLA, nx=True):
		return
	nombres = ", ".join(cuales[:NOMBRES]) + ("…" if len(cuales) > NOMBRES else "")
	record(property, "front-desk",
	       lambda: TEXTO.get((frappe.local.lang or "")[:2], TEXTO["es"]).format(n=len(cuales), cuales=nombres),
	       route="/reservations")
