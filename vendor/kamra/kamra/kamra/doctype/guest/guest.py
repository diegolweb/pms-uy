# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate


class Guest(Document):
	def before_save(self):
		parts = [self.first_name or "", self.last_name or ""]
		self.full_name = " ".join(p.strip() for p in parts if p.strip())

	def validate(self):
		# consent changes only through kamra.privacy.set_marketing_consent,
		# which records the source and logs the change
		if self.has_value_changed("marketing_consent") \
				and (self.marketing_consent or not self.is_new()):
			frappe.throw(_("Marketing consent is changed from the guest profile, "
			               "the booking page or a STOP / START reply."))
		# a document cannot expire before it was issued; a typo here would
		# otherwise show every check-in a false "expired" warning
		if self.id_issue_date and self.id_expiry_date \
				and getdate(self.id_expiry_date) < getdate(self.id_issue_date):
			frappe.throw(_("The ID cannot expire before the day it was issued."))

	def on_update(self):
		# the name is copied onto the guest's bookings and bills when those are
		# saved (fetch_from guest.full_name); a new name reaches the open ones now
		if not self.is_new() and self.has_value_changed("full_name"):
			align_copied_names(self.name)


# Where a guest's name is copied, and which of those documents are still open:
# the copy on an open or future one follows the guest; a closed one keeps the
# name it was billed and declared under (HR-472).
_CLOSED_STAY = ("Checked Out", "Cancelled", "No Show")
_OPEN = {
	"Reservation": "r.status not in %(closed_stay)s",
	"Folio": "r.status = 'Open'",
	"Service Ticket": "r.status in ('Open', 'In Progress')",
	# an itinerary has no state of its own: open while it holds an open stay, or none yet
	"Itinerary": "(not exists (select 1 from `tabReservation` s where s.itinerary = r.name)"
	             " or exists (select 1 from `tabReservation` s where s.itinerary = r.name"
	             " and s.status not in %(closed_stay)s))",
}


def align_copied_names(guest: str | None = None) -> dict[str, int]:
	"""Write the guest's current full_name on the open documents that copy it
	and hold another one; `guest` None does every guest. Only the copied
	column changes: nothing is saved, so no hook (money, availability, channel)
	runs and `modified` stays, as the guest's own pending changes check it
	(assistant_changes). Returns how many of each doctype were changed."""
	args = {"closed_stay": _CLOSED_STAY, "guest": guest}
	one = " and g.name = %(guest)s" if guest else ""
	done: dict[str, int] = {}
	# a guest's laundry ticket copies the booking's name: it follows while it
	# still reads the name the booking had, before the booking is aligned below
	rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the interpolated text is a constant of this module; values are parameterized
		f"""select l.name, g.full_name from `tabLaundry Order` l
		join `tabReservation` b on b.name = l.reservation join `tabGuest` g on g.name = b.guest
		where l.order_type = 'Guest' and l.status not in ('Delivered', 'Cancelled')
		and ifnull(g.full_name, '') != '' and l.guest_name = b.guest_name
		and binary b.guest_name != binary g.full_name{one}""", args)
	for name, full_name in rows:
		frappe.db.set_value("Laundry Order", name, "guest_name", full_name, update_modified=False)
	if rows:
		done["Laundry Order"] = len(rows)
	for doctype, is_open in _OPEN.items():
		rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- doctype and condition are constants of this module; values are parameterized
			f"""select r.name, g.full_name from `tab{doctype}` r join `tabGuest` g on g.name = r.guest
			where ifnull(g.full_name, '') != '' and binary ifnull(r.guest_name, '') != binary g.full_name
			and {is_open}{one}""", args)
		for name, full_name in rows:
			frappe.db.set_value(doctype, name, "guest_name", full_name, update_modified=False)
		if rows:
			done[doctype] = len(rows)
	return done
