# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYBookingLinkPrice(Document):
	"""HR-561: el precio a medida de un «Enlace de reserva» (kamra_uy/booking/enlace.py: fija_precio lo crea, precio lo
	lee la web y residence.book / book_rooms lo exigen al reservar). Solo lo escribe el servidor."""
