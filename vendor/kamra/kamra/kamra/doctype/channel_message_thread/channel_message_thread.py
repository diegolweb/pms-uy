# One row per guest conversation Channex brings in from an OTA (Booking.com,
# Expedia, Airbnb): ids, counts, who spoke last, the guest's name as the platform
# gives it and the reservation it belongs to. No message text or contact data: the
# conversation is read live from Channex when the desk opens it (kamra.channel_messages).

from frappe.model.document import Document


class ChannelMessageThread(Document):
	pass
