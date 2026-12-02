# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYConserjeDelivery(Document):
	"""Un envío al conserje (HR-386): el aviso de un mensaje nuevo, los ajustes o la supresión de un huésped. Lo crea y
	lo entrega solo kamra_uy.conserje.outbox, siempre con la misma clave; nadie lo edita a mano (in_create)."""
