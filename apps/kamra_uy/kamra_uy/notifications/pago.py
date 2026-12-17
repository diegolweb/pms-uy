"""El correo al huésped cuando se registra un pago (HR-413).

El fundador, el 03-12: «Si marco un pago a mano, quiero que se le envie un email al cliente, siempre y cuando tengamos el
email. El email que se debe de enviar debe ser el mismo de confirmación de la reserva, indicando que el pago ya fue
realizado.» Y, a sus dos preguntas, el mismo día: también las reservas de Booking y las OTAS cuando el hotel le cobra al
huésped (C-1, `Reservation.ota_collect == "Hotel"`; nunca con la tarjeta virtual ni cuando cobra la plataforma: ahí el
huésped no nos pagó a nosotros; HR-466: por nuestro enlace sí, y ese pago lleva su correo venga de donde venga), y también los pagos que no son a mano: el enlace de Mercado Pago y la tarjeta de la web
sobre una reserva que ya estaba confirmada (C-2, el aviso `payment.approved` de core: kamra_uy.payments.webhook._apply).

Por qué un envoltorio. «A mano» es lo que recepción registra en Kamra: `kamra.api.record_advance` (el panel «Pago de la
reserva», en la reserva, al crearla y en el check-in) y `kamra.api.add_folio_payment` («Añadir pago» del folio y de la
estadía). `record_advance` confirma la reserva ANTES de asentar el pago (`_confirm_status` → `add_folio_payment` →
`advance_paid +=`): el gancho de la reserva (confirmation.on_reservation_update) mandaba la confirmación sin «Pagado» y
sin el recibo, y una reserva web retenida no la recibía nunca. Kamra no se toca: hooks.py cambia esos dos métodos por los
de aquí (`override_whitelisted_methods`, como `residence.book`), que llaman al original con los mismos argumentos
(`frappe.call`: su permiso, el PIN de caja y la réplica por `idempotency_key` siguen siendo los suyos) y, con todo
asentado y en la misma transacción, deciden UN correo (`tras_pago`). Mientras dura, el gancho de la reserva no manda ni
la confirmación ni la copia al hotel de esa reserva (`en_curso` / `a_mano`). Las llamadas por Python (la IA, el MCP, los
scripts) no pasan por aquí: no son «a mano».

Qué correo (`tras_pago`, D-S413-1..11 del kickoff): solo si la reserva queda Confirmed (antes de la llegada) y la línea es
un cobro (Payment o Advance; la garantía y las devoluciones, nada), con el correo del huésped. Si el pago la confirmó o
nunca recibió su confirmación: la confirmación de siempre (confirmation.send), con la entrada «Recibimos tu pago…», lo
pagado, lo que falta y el recibo de esa línea; y la copia al hotel, con su regla de siempre (HR-408). Si ya la tenía: el
correo «pago» (confirmation.send_pago), con su asunto y su entrada, el importe de ese pago, lo pagado hasta hoy y su
recibo; no cambia la marca ni la huella de la confirmación (HR-398b). Una de plataforma que cobra el hotel recibe
siempre el correo «pago», sin la política de cancelación (manda la de la plataforma), y nunca la marca. Un correo por
pago, nunca dos; una réplica (doble clic) no manda nada; y el correo nunca frena el pago: su propio savepoint y, si no
sale, su porqué al Error Log sin datos personales (HR-21).

HR-427 (el fundador, 05-12, «Haz ese arreglo también»): el enlace de recepción pagado con el huésped ya alojado (Checked
In; «Pagar tu reserva» le promete el recibo por correo) también manda el correo «pago» con su recibo: el aviso de core
llama a `tras_pago` con `ENLACE_ALOJADO` como estado de antes. Lo que registra recepción durante la estancia sigue sin
correo (D-S413-4): sus envoltorios pasan el estado de verdad, nunca esa marca.
"""

from __future__ import annotations

from contextlib import contextmanager

import frappe
from frappe.utils import flt

from kamra.lost_race import asked_property, folio_property, retry_lost_race, stay_property
from kamra_uy.notifications import confirmation
from kamra_uy.savepoint import deshaz_hasta

PAGO_FLAG = "kamra_uy_pago_a_mano"  # frappe.flags[PAGO_FLAG]: set de nombres de reserva con un pago a mano en curso
MOSTRADOR_FLAG = "kamra_uy_llega_sin_reserva"
COBROS = ("Payment", "Advance")  # lo recibido para la estadía (receipts.model.MONEY_IN); la garantía, fuera
LOG_TITLE = confirmation.PAGO_LOG_TITLE
# HR-427: el «antes» con que el aviso de core pide el correo de un enlace pagado con el huésped alojado (no es un estado)
ENLACE_ALOJADO = "enlace con el huésped alojado"
ALOJADO = "Checked In"
_SAVEPOINT = "kamra_uy_pago_mail"


# --- los envoltorios (hooks.py, override_whitelisted_methods) ------------------------------------------------------


@frappe.whitelist(methods=["POST"])
@retry_lost_race(turn=stay_property)
def record_advance(reservation: str, amount: float, **kwargs) -> dict:
	"""`kamra.api.record_advance` y, con todo asentado, el correo de ese pago."""
	from kamra import api

	antes = frappe.db.get_value("Reservation", reservation, "status")
	with en_curso(reservation):
		out = frappe.call(api.record_advance, reservation=reservation, amount=amount, **kwargs)
	if out.get("idempotent_replay"):
		return out  # S11: el mismo pago otra vez (doble clic, reintento): no se asentó nada
	fila = _fila(out.get("folio"), kwargs.get("idempotency_key"), ultima_de="Advance")
	tras_pago(reservation, antes, fila)
	return out


@frappe.whitelist(methods=["POST"])
@retry_lost_race(turn=folio_property)
def add_folio_payment(folio: str, mode: str, amount: float, **kwargs) -> dict:
	"""`kamra.api.add_folio_payment` y, si el folio es de una reserva, el correo de ese pago."""
	from kamra import api

	reservation = frappe.db.get_value("Folio", folio, "reservation")
	if not reservation:  # S21: un folio de grupo o de casa no tiene a quién escribir
		return frappe.call(api.add_folio_payment, folio=folio, mode=mode, amount=amount, **kwargs)
	antes = frappe.db.get_value("Reservation", reservation, "status")
	with en_curso(reservation):
		out = frappe.call(api.add_folio_payment, folio=folio, mode=mode, amount=amount, **kwargs)
	if out.get("idempotent_replay"):
		return out
	filas = out.get("payments") or []
	fila = _fila(folio, kwargs.get("idempotency_key")) or (filas[-1].get("name") if filas else None)
	tras_pago(reservation, antes, fila)
	return out


@frappe.whitelist(methods=["POST"])
@retry_lost_race(turn=asked_property)
def walk_in(property: str, **kwargs) -> dict:
	"""`kamra.api.walk_in` (llega sin reserva) y, con todo asentado, su correo (HR-454). Kamra la crea confirmada y cobra
	después, por dentro: la confirmación salía sin «Pagado» y sin el recibo."""
	from kamra import api

	frappe.flags[MOSTRADOR_FLAG] = True
	try:
		out = frappe.call(api.walk_in, property=property, **kwargs)
	finally:
		frappe.flags[MOSTRADOR_FLAG] = False
	if not out.get("idempotent_replay"):
		fila = _fila(out.get("folio"), None, ultima_de="Advance") if flt(out.get("paid")) > 0 else None
		_sin_frenar(out["reservation"], lambda: _del_mostrador(out["reservation"], fila))
	return out


def en_el_mostrador() -> bool:
	"""Si se está dando entrada a quien llega sin reserva: el gancho de la reserva no manda nada (`_del_mostrador`)."""
	return bool(frappe.flags.get(MOSTRADOR_FLAG))


def _del_mostrador(reservation: str, fila: str | None) -> str | None:
	res = frappe.get_doc("Reservation", reservation)
	if confirmation.de_plataforma(res) or res.status not in ("Confirmed", ALOJADO):
		return None  # la de plataforma tecleada en el mostrador: su copia al hotel salió al crearla, como siempre
	antes = "Held"  # nace confirmada aquí: para las reglas, pasa a confirmarse ahora
	hotel = _copia_al_hotel(res, antes)
	if fila:
		que = _al_huesped(res, antes, fila)
	else:
		que = None
		if confirmation.texts.BORRADORES_OK and not confirmation._quiet() and confirmation.send(res):
			que = "confirmacion"
	if hotel:
		confirmation.send_to_the_hotel(res)
	return que


def _fila(folio: str | None, idempotency_key: str | None, ultima_de: str | None = None) -> str | None:
	"""La línea que acaba de asentar el pago: la de su `idempotency_key` (Kamra no deja dos con la misma en un folio); sin
	clave, la última de `ultima_de` del folio."""
	if not folio:
		return None
	key = (idempotency_key or "").strip()
	if key:
		return frappe.db.get_value("Folio Payment", {"parenttype": "Folio", "parent": folio, "idempotency_key": key},
		                           "name")
	if not ultima_de:
		return None
	filas = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": folio, "payment_kind": ultima_de},
	                       pluck="name", order_by="idx desc", limit=1)
	return filas[0] if filas else None


@contextmanager
def en_curso(reservation: str):
	"""Mientras dura el pago a mano de `reservation`, el gancho de la reserva no manda nada (lo decide `tras_pago`)."""
	curso = frappe.flags.get(PAGO_FLAG)
	if curso is None:
		curso = frappe.flags[PAGO_FLAG] = set()
	nuevo = reservation not in curso
	curso.add(reservation)
	try:
		yield
	finally:
		if nuevo:
			curso.discard(reservation)


def a_mano(reservation: str) -> bool:
	"""Si `reservation` tiene un pago a mano en curso (confirmation.on_reservation_update no manda nada)."""
	return reservation in (frappe.flags.get(PAGO_FLAG) or ())


# --- la decisión ---------------------------------------------------------------------------------------------------


def tras_pago(reservation: str, antes: str | None, fila: str | None, por_enlace: bool = False) -> str | None:
	"""El correo del pago `fila` de `reservation`, que antes del pago estaba en `antes`: «confirmacion», «pago» o None
	(no sale ninguno, por una de las reglas de abajo, o no pudo salir: Error Log). Nunca lanza por su correo: el pago
	ya está asentado; solo QueryDeadlockError, que ya se llevó el pago (lo repite `retry_lost_race` o el aviso de core). `por_enlace`: lo pagó el huésped con nuestro enlace (el aviso de core)."""
	return _sin_frenar(reservation, lambda: _decide(reservation, antes, fila, por_enlace))


def _sin_frenar(reservation: str, decide) -> str | None:
	frappe.db.savepoint(_SAVEPOINT)
	try:
		que = decide()
	except Exception as e:
		deshaz_hasta(_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=reservation)
		return None
	frappe.db.release_savepoint(_SAVEPOINT)
	return que


def _decide(reservation: str, antes: str | None, fila: str | None, por_enlace: bool = False) -> str | None:
	res = frappe.get_doc("Reservation", reservation)
	if antes == ENLACE_ALOJADO:
		# HR-427: el enlace pagado durante la estancia: el «pago» con su recibo, sin copia al hotel (no es reserva nueva)
		return _al_huesped(res, antes, fila, por_enlace) if res.status == ALOJADO else None
	if res.status != "Confirmed":
		return None  # D-S413-4: solo antes de la llegada; un pago que no confirma (desde el folio de una Held), nada
	# HR-408 (D-S413-10): la copia al hotel, con su regla de siempre y sin depender del correo del huésped; leída antes
	# de enviar nada (la confirmación marca la reserva)
	hotel = _copia_al_hotel(res, antes)
	que = _al_huesped(res, antes, fila, por_enlace)
	if hotel:
		confirmation.send_to_the_hotel(res)
	return que


def _copia_al_hotel(res, antes: str | None) -> bool:
	"""La copia de «Nueva Reserva» que el gancho de la reserva habría mandado al confirmarla este pago
	(confirmation._hotel_copy_due): pasa a Confirmed desde antes de la confirmación, sin copia ni confirmación previas,
	no es de plataforma ni de la planilla, y es de la web o de recepción."""
	if antes not in confirmation.BEFORE_CONFIRMED or res.get(confirmation.HOTEL_FIELD) or res.get(confirmation.SENT_FIELD):
		return False
	if frappe.flags.get(confirmation.HOTEL_QUIET) or confirmation._loading() or confirmation.de_plataforma(res):
		return False
	if res.get("source") == confirmation.SOURCE:
		return True
	return res.get("source") in confirmation.RECEPCION and bool(confirmation.texts.BORRADORES_OK)


def _al_huesped(res, antes: str | None, fila: str | None, por_enlace: bool = False) -> str | None:
	"""El correo del huésped por el pago `fila` (§3 del kickoff, en este orden): cada `return None` es una regla."""
	if not fila or confirmation._quiet():
		return None  # sin línea nueva, o la carga de la planilla y las instalaciones (`kamra_uy_sin_correo_al_huesped`)
	linea = frappe.db.get_value("Folio Payment", fila, ["payment_kind", "amount"], as_dict=True)
	if not linea or linea.payment_kind not in COBROS or flt(linea.amount) <= 0:
		return None  # S9/S10: la garantía o una devolución no son un pago de la estadía
	plataforma = confirmation.de_plataforma(res)
	if plataforma and res.get("ota_collect") != "Hotel" and not por_enlace:
		# S17: la tarjeta virtual de la plataforma o lo que cobró la plataforma: el huésped no nos pagó (HR-466, D-HR-129: por
		# nuestro enlace sí, y la página le promete el recibo)
		return None
	if not confirmation.destinatario(res)[0]:
		return None  # S14: sin correo, a nadie (HR-427: el de quien pagó el enlace, si lo escribió en la página)
	if plataforma or antes == ENLACE_ALOJADO:
		# C-1: el recibo de lo que nos pagó; nunca la confirmación (la manda la plataforma). HR-427: y el alojado, tampoco
		return "pago" if confirmation.send_pago(res, fila) else None
	if antes in confirmation.BEFORE_CONFIRMED or not res.get(confirmation.SENT_FIELD):
		# el pago la confirmó (S1, S2) o nunca recibió su confirmación (S5): la de siempre, con este pago
		return "confirmacion" if confirmation.send(res, por_pago=fila) else None
	return "pago" if confirmation.send_pago(res, fila) else None  # S3, S4, S6, S7, C-2


# --- lo pagado (D-S413-3) ------------------------------------------------------------------------------------------


def pagado(reservation: str) -> float:
	"""Lo recibido para la estadía de `reservation`: sus líneas Payment y Advance de sus folios (no el del grupo), menos
	toda devolución, diga o no qué pago devuelve (M-4). La garantía y lo que se le devuelve, fuera. En una
	reserva web coincide con `advance_paid`; un pago por el folio de una ya confirmada, que Kamra no suma a
	`advance_paid`, también cuenta (el de una en «Pago pendiente» sí lo suma: HR-452)."""
	from kamra.deposit import REFUND_REASON
	from kamra.folio import ADVANCE_FROM, ADVANCE_TO

	# HR-454: la cuenta común de un grupo cuelga de la reserva principal y lo suyo es de todas las habitaciones
	folios = frappe.get_all("Folio", filters={"reservation": reservation, "folio_type": ["!=", "Group"]}, pluck="name")
	if not folios:
		return 0.0
	filas = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": ["in", folios]},
	                       fields=["name", "payment_kind", "amount", "reference", "refund_of"])
	# lo que se pasó a la cuenta que lleva las noches (kamra.folio._move_advance) no es otro cobro ni una devolución
	filas = [f for f in filas if not (f.reference or "").startswith((ADVANCE_FROM, ADVANCE_TO))]
	fianzas = {f.name for f in filas if f.payment_kind == "Security Deposit"}
	total = 0.0
	for f in filas:
		de_fianza = f.refund_of in fianzas or (f.reference or "").startswith(REFUND_REASON)
		if f.payment_kind in COBROS or (f.payment_kind == "Refund" and not de_fianza):
			total += flt(f.amount)  # la devolución es negativa
	return round(total, 2)
