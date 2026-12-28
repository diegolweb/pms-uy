# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYThanksSettings(Document):
	def validate(self):
		from kamra_uy.notifications.gracias import valida_ajustes

		valida_ajustes(self)
