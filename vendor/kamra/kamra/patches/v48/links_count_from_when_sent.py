"""A payment link's time counts from when it is sent (Payment Link Record
.sent_at), and a desk booking nobody has sent a link is not released on its own.
The links already open were sent under the old rule: they keep their end. The
desk bookings waiting for a payment with no open link stop their clock and the
desk is reminded. Safe to rerun."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "payment_link_record")
	frappe.reload_doc("kamra", "doctype", "reservation")
	from kamra.api import DESK_HOLD_SOURCES
	from kamra.link_watch import first_reminder

	frappe.db.sql("""UPDATE `tabPayment Link Record` SET sent_at = creation
	                 WHERE state = 'Open' AND sent_at IS NULL AND expires_at IS NULL""")
	frappe.db.sql(
		"""UPDATE `tabReservation` r SET r.hold_expires_on = NULL, r.link_reminder_on = %s
		   WHERE r.status = 'Pending Payment' AND r.source IN %s AND r.hold_expires_on IS NOT NULL
		     AND NOT EXISTS (SELECT 1 FROM `tabPayment Link Record` l
		                     WHERE l.reservation = r.name AND l.state IN ('Open', 'Paid'))""",
		(first_reminder(), DESK_HOLD_SOURCES))
