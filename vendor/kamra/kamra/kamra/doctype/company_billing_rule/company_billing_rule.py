# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class CompanyBillingRule(Document):
	def validate(self):
		"""A rule saved on its own (the generic API writes a child row without its
		company) asks for the same right as the company's terms. Saved with the
		company this does not run: the company compares them itself."""
		from kamra.kamra.doctype.corporate_account.corporate_account import may_set_terms, refuse_terms
		if not self.flags.ignore_permissions and not may_set_terms():
			refuse_terms()
