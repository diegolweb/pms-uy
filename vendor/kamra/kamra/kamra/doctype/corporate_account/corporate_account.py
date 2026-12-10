# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


def may_set_terms() -> bool:
	return bool(frappe.has_permission("Corporate Account", "set_credit", ignore_share_permissions=True))


def refuse_terms():
	frappe.throw(_("Only Finance or a Hotel Admin sets a company's rate plan, credit and billing rules."),
	             frappe.PermissionError)


class CorporateAccount(Document):
	def validate(self):
		self._check_who_sets_the_terms()
		# the name is the record's ID, so Frappe puts a plain edit of it back:
		# a corrected name renames the company once the rest is saved
		self.company_name = " ".join((self.company_name or "").split())
		self.flags.renamed_to = self.company_name if not self.is_new() and self.company_name != self.name else None

	def on_update(self):  # nosemgrep: frappe-modifying-but-not-comitting, frappe-modifying-but-not-committing -- rename_doc writes the new name; self.name only follows it in memory
		new_name = self.flags.pop("renamed_to", None)
		if new_name:
			frappe.rename_doc("Corporate Account", self.name, new_name, force=True, show_alert=False)
			self.name = self.company_name = new_name

	def _check_who_sets_the_terms(self):
		"""The desk adds a company and corrects its details. What the company
		pays and how (its rate plan, credit, what it is billed for) stays with
		whoever holds `set_credit`: Finance and Hotel Admin."""
		if self.flags.ignore_permissions or may_set_terms():
			return
		before = self.get_doc_before_save()

		def terms(doc):
			return (doc.negotiated_rate_plan or "", int(doc.credit_allowed or 0),
			        [(r.charge_type, r.pay_by) for r in doc.billing_rules or []]) if doc else ("", 0, [])

		if terms(self) != terms(before):
			refuse_terms()
