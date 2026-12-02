# One conversation the guest-messages assistant knows (kamra.assistant_conversations):
# its state (active, paused by the staff, handed to the desk), the current
# draft and the ids of what the assistant sent. Never the guest's text.

from frappe.model.document import Document


class AssistantConversation(Document):
	def autoname(self):
		from kamra.assistant_conversations import row_name

		self.name = row_name(self.property, self.channel, self.conversation)
