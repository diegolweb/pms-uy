# The guest-messages assistant of one property (kamra.assistant_conversations):
# the main switch and, per platform, Off, Draft or Auto. Kamra enforces the
# mode on every call of the connected assistant; no row means all off.

from frappe.model.document import Document


class MessagingAssistantSettings(Document):
	pass
