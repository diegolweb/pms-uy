import frappe
from frappe.model.document import Document


class ChannelProviderConnection(Document):
	def validate(self):
		# Enforce one active connection per (property, channel). Two live voice
		# lines on the same property would confuse inbound routing.
		if self.active:
			existing = frappe.get_all(
				"Channel Provider Connection",
				filters={
					"property": self.property,
					"channel": self.channel,
					"active": 1,
					"name": ["!=", self.name],
				},
				pluck="name",
				limit=1,
			)
			if existing:
				frappe.throw(
					frappe._("Another active {0} connection already exists for {1}: {2}. "
						"Deactivate it first.").format(self.channel, self.property, existing[0])
				)
			if (self.channel == "WhatsApp" and self.provider == "Meta Business"
					and not self.get("app_secret")):
				frappe.msgprint(
					frappe._("Set the Meta App Secret: inbound WhatsApp messages are "
					"rejected until it is configured."),
					indicator="orange", alert=True)
