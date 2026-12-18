"""HR-524: la reserva web de varias habitaciones (Kamra, `public_api.book_rooms`) es UNA reserva para el huésped.

Kamra la guarda como un Group Booking con una reserva por habitación; la primera que pidió es la principal
(`master_reservation`): en ella está el enlace, el pago de todas y su token. Para el hotel, lo que el huésped ve va una
vez y desde la principal: el IVA de todas (kamra_uy.booking.residence), un uso del cupón (kamra_uy.booking.voucher), y el
correo, la copia al hotel y el recibo (kamra_uy.notifications.confirmation). Las demás habitaciones no avisan solas.
"""

from __future__ import annotations

import frappe

SOURCE = "Website"


def habitaciones(res) -> list | None:
	"""Las habitaciones de la reserva web de varias habitaciones cuya principal es `res`, la principal primero (sin las
	que recepción canceló por su cuenta mientras la principal sigue: kamra.public_api._web_group); None con cualquier otra
	reserva, y con la que se quedó en una sola habitación."""
	from kamra import public_api

	rooms = public_api._web_group(res)
	return rooms if rooms and len(rooms) > 1 else None


def principal_de(res) -> str | None:
	"""La principal de la reserva web de varias habitaciones de la que `res` es OTRA habitación; None si `res` es la
	principal, una reserva suelta o de otro grupo (los de recepción no son de la web). Mientras Kamra las guarda, el grupo
	aún no tiene principal: None."""
	group = res.get("group_booking")
	if not group or res.get("source") != SOURCE:
		return None
	main = frappe.db.get_value("Group Booking", group, "master_reservation")
	if not main or main == res.name or frappe.db.get_value("Reservation", main, "source") != SOURCE:
		return None
	return main


def de_varias(res) -> str | None:
	"""HR-524D: el grupo de la reserva web de varias habitaciones de la que `res` es una habitación (la principal o
	cualquier otra, viva o cancelada); None con una reserva suelta, de otro grupo o que se quedó en una sola."""
	group = res.get("group_booking")
	if not group or res.get("source") != SOURCE:
		return None
	main = frappe.db.get_value("Group Booking", group, "master_reservation")
	if not main or frappe.db.get_value("Reservation", main, "source") != SOURCE:
		return None
	return group if frappe.db.count("Reservation", {"group_booking": group, "source": SOURCE}) > 1 else None


def referencia(group: str, guest: str | None = None) -> str | None:
	"""HR-524D: la referencia que el huésped conoce, la de la habitación que le mandó la confirmación (la principal al
	reservar), aunque luego recepción la cancelara y la principal pasara a otra; si no salió ninguna, la principal.
	HR-534: con `guest`, solo una de ese huésped (recepción puede juntar en un grupo reservas web de dos huéspedes), y
	None si no hay ninguna."""
	from kamra_uy.notifications.confirmation import SENT_FIELD

	filtros = {"group_booking": group, "source": SOURCE, SENT_FIELD: ("is", "set"), **({"guest": guest} if guest else {})}
	return frappe.db.get_value("Reservation", filtros, "name", order_by="creation asc") \
		or (None if guest else frappe.db.get_value("Group Booking", group, "master_reservation"))
