"""The pre-check-in links already sent leave the stored WhatsApp messages, as
the new ones no longer hold them (whatsapp.without_checkin_link). Safe to rerun."""

import frappe

from kamra.whatsapp import without_checkin_link


def execute():
	for row in frappe.get_all("WhatsApp Message", filters={"content": ("like", "%/checkin/%")},
	                          fields=["name", "content"]):
		kept = without_checkin_link(row.content)
		if kept != row.content:
			frappe.db.set_value("WhatsApp Message", row.name, "content", kept, update_modified=False)
