"""HR-398: Messaging Assistant Settings rows made before the changes to a
booking (kamra.assistant_changes) get the documented defaults - every change
Off, new dates up to 5 days before arrival, the link also by WhatsApp - not
the bare column values (0 days, no WhatsApp). Only rows nobody has set up
for changes yet; the Assistant Change Request doctype itself comes with the
model sync."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "messaging_assistant_settings")
	frappe.reload_doc("kamra", "doctype", "assistant_change_request")
	dt = "Messaging Assistant Settings"
	for name in frappe.get_all(dt, pluck="name"):
		row = frappe.db.get_value(dt, name, ["changes_arrival", "changes_dates", "changes_cancel",
		                                     "change_min_days"], as_dict=True)
		if any(row.get(f) not in (None, "", "Off") for f in ("changes_arrival", "changes_dates", "changes_cancel")):
			continue  # already set up
		frappe.db.set_value(dt, name, {"changes_arrival": "Off", "changes_dates": "Off", "changes_cancel": "Off",
		                               "change_min_days": row.change_min_days or 5,
		                               "change_link_whatsapp": 1}, update_modified=False)
