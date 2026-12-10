"""HR-453: WhatsApp Message.answered says which guest messages still wait for
the hotel. The ones from before the field with a message of the hotel's after
them are answered, as the inbox showed them; the rest wait. Safe to rerun."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "whatsapp_message")
	last_reply: dict[tuple, object] = {}
	for r in frappe.db.sql("""select property, to_number, max(creation) as at from `tabWhatsApp Message`
			where direction = 'Outbound' and ifnull(to_number, '') != ''
			group by property, to_number""", as_dict=True):
		key = (r.property, r.to_number.lstrip("+"))
		last_reply[key] = max(r.at, last_reply.get(key, r.at))
	for (property, number), at in last_reply.items():
		frappe.db.set_value("WhatsApp Message", {
			"property": property, "direction": "Inbound", "answered": 0,
			"from_number": ("in", [number, f"+{number}"]), "creation": ("<=", at)},
			"answered", 1, update_modified=False)
