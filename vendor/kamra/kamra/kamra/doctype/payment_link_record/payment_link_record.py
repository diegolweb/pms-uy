# One payment link the desk (or a booking page) sent for a folio, with what
# became of it: still open, paid, annulled by the desk or replaced by a newer
# link (kamra.payments). The folio keeps only its current link; this keeps
# them all. Written by kamra.payments only, never from the interface.

from frappe.model.document import Document


class PaymentLinkRecord(Document):
	pass
