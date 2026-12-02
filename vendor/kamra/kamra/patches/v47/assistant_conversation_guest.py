"""HR-384: Assistant Conversation rows made before their `guest` field get
it - the reservation's guest, or the guest Kamra matched the WhatsApp number
to - so erasing that guest finds them (assistant_conversations.on_action_log).
Safe to rerun."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "assistant_conversation")
	from kamra.assistant_conversations import DT, _forms

	for r in frappe.get_all(DT, filters={"guest": ("is", "not set")},
	                        fields=["name", "property", "channel", "conversation", "reservation"]):
		guest = frappe.db.get_value("Reservation", r.reservation, "guest") if r.reservation else None
		if not guest and r.channel == "whatsapp" and _forms(r.conversation):
			guest = frappe.db.get_value("WhatsApp Message", {
				"property": r.property, "from_number": ("in", _forms(r.conversation)),
				"guest": ("is", "set")}, "guest", order_by="creation desc")
		if guest:
			frappe.db.set_value(DT, r.name, "guest", guest, update_modified=False)
