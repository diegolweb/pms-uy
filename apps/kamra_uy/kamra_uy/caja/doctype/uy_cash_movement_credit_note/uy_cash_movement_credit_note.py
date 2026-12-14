# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYCashMovementCreditNote(Document):
	"""Una nota de crédito de la factura de un movimiento de caja (HR-484). La copia de su fila UY CFE el código de la
	factura del movimiento (HR-485); nadie la escribe a mano."""
