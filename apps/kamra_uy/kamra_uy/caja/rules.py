"""Las reglas de un movimiento de Caja Mayor que valen por cualquier camino (HR-484; kickoff D-SC-3 y D-SC-8), y sus
textos. Las usan el controlador (`doctype/uy_cash_movement`) y la API (`caja/api.py`)."""

from __future__ import annotations

import frappe
from frappe.utils import cstr, flt

DOCTYPE = "UY Cash Movement"
CURRENCIES = ("UYU", "USD")
PAYMENT_METHODS = ("Tarjeta", "MO-TO MP", "Efectivo", "Transferencia", "Saldo MP", "Otro")
RESIDENT = ("Sí", "No")
YES, NO = INCLUDES_PAID = ("Sí", "No")  # si el monto ya incluye lo que se cobró antes en Kamra (HR-512)
FROM_KAMRA = "Saldo MP"  # el medio de un movimiento que documenta lo ya cobrado en Kamra
CARDS = PAYMENT_METHODS[:2]  # «Tarjeta» y «MO-TO MP», la cobrada con Mercado Pago escribiendo su número (`is_card`)
GUESTS_OWN = ("Efectivo", "Transferencia", FROM_KAMRA)  # dinero del huésped: nunca la tarjeta virtual (D-HR-170)
VIRTUAL_CARD_ANSWERS = (YES, NO)  # si una tarjeta u «Otro» fue la tarjeta virtual de la plataforma (HR-559, D-HR-169)

NO_RESERVATION = "No existe la reserva {name}."
NEEDS_PROPERTY = "Elija el hotel del movimiento."
AMOUNT_ZERO = "El monto no puede ser 0."
AMOUNT_POSITIVE = "El monto de un movimiento de reserva tiene que ser mayor que 0."
NO_DELETE_RESERVATION = "Un movimiento de reserva no se borra."
NO_DELETE_INVOICED = "Un movimiento que tuvo factura no se borra."
INVOICE_MISMATCH = "La factura ya no coincide con el movimiento"  # del plan (D-SC-8)
RESERVATION_TAKEN = "La reserva {name} ya tiene su movimiento de caja."
# HR-556: otra pantalla, que no vio el que ya se guardó, manda otro distinto para la misma reserva
RESERVATION_HAS_ONE = ("La reserva {name} ya tiene su movimiento de caja, {movement}, de {amount}: este no se guardó. "
                       "Para cambiarlo, ábralo desde la reserva.")
ONLY_ADMIN_MANUAL = "Solo el administrador ve y cambia los movimientos manuales."
DESK_WITH_INVOICE = "El movimiento ya tiene factura: solo el administrador lo cambia."
DESK_MOVES_RESERVATION = "Solo el administrador cambia la reserva de un movimiento."
NO_AGENT = "El conserje no usa la caja."
BAD_FIELD = "Valor no válido en «{field}»: {value}"
BAD_DATE = "Fecha no válida: {value}"
# D-HR-231: lo que recepción dice que pagó Airbnb o Despegar
PLATFORM_PART = "Lo que pagó {platform} no puede ser más que el importe del movimiento."
# HR-559 (D-HR-169): una tarjeta (`is_card`) u «Otro» en una reserva con la tarjeta virtual por cobrar; Kamra pregunta, no adivina
ASK_VIRTUAL_CARD = "¿Es la tarjeta virtual de {channel}? Contéstelo antes de guardar el movimiento."
NO_ASK_VIRTUAL_CARD = "Este movimiento no se cobró con tarjeta: no hay nada que contestar."
NOTHING_TO_GIVE_BACK = ("A este movimiento no le queda nada por devolver al huésped. Lo suyo se devuelve una vez cobrada "
                        "la tarjeta virtual de la plataforma.")


class CajaConflict(frappe.ValidationError):
	"""Lo pedido choca con el estado del movimiento (409)."""

	http_status_code = 409


class InvoiceMismatch(CajaConflict):
	"""El cambio deja el movimiento distinto de su factura viva y no vino confirmado (409 `invoice_mismatch`)."""


def default_description(reservation: str) -> str:
	return f"Reserva {reservation}"  # D-SC-3: el número que ve recepción en la ficha


def guest_name(res) -> str:
	"""El huésped de la reserva: su ficha o, sin ella, el nombre escrito en la reserva."""
	name = frappe.db.get_value("Guest", res.guest, "full_name") if res.get("guest") else None
	return cstr(name or res.get("guest_name")).strip()


def is_card(method) -> bool:
	"""Si ese medio es una tarjeta: pasada en el POS («Tarjeta») o escrita en Mercado Pago («MO-TO MP»). Cuentan igual en todo."""
	return method in CARDS


def amount_problem(amount, with_reservation: bool) -> str | None:
	amount = flt(amount, 2)
	if amount == 0:
		return AMOUNT_ZERO
	if with_reservation and amount < 0:
		return AMOUNT_POSITIVE
	return None


def fully_credited(doc) -> bool:
	"""Una nota de crédito acredita la factura entera: ya no está viva (vuelve «Generar factura»)."""
	total = flt(doc.get("invoice_amount"), 2)
	return total > 0 and flt(doc.get("invoice_credited"), 2) >= total


def live_invoice(doc) -> bool:
	"""Tiene una factura original pendiente o emitida que ninguna nota acreditó por entero."""
	return bool(doc.get("invoice_cfe")) and not fully_credited(doc)


def mismatch(doc) -> bool:
	"""D-SC-8: con factura viva, el monto, la moneda o la residencia ya no son los de su CFE. El monto se compara con lo
	vivo de la factura (su total menos lo que acreditaron sus notas, L39X-4): una nota parcial por la diferencia la deja
	en el monto del movimiento y quita la marca. La factura es por toda la venta: lo que lleva además del monto
	(`invoice_apart`: lo cobrado en Kamra, menos lo que se devuelve) no es una diferencia, ni la nota por lo que se devolvió
	desde entonces, en Kamra (69H) o en mano según lo contestado en ella (`saldo.beyond_amount`, 74C)."""
	from kamra_uy.caja.saldo import beyond_amount

	if not live_invoice(doc):
		return False
	diff, left = beyond_amount(doc)
	return (bool(diff and left)
	        or cstr(doc.get("currency")) != cstr(doc.get("invoice_currency"))
	        or cstr(doc.get("resident")) != cstr(doc.get("invoice_resident")))


def delete_problem(doc) -> str | None:
	"""D-SC-8: los de reserva nunca se borran; los manuales, solo si nunca tuvieron factura (ni anulada)."""
	if doc.get("reservation"):
		return NO_DELETE_RESERVATION
	if doc.get("had_invoice") or doc.get("invoice_cfe"):
		return NO_DELETE_INVOICED
	return None
