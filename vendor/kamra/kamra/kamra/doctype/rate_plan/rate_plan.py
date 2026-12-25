# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt


class RatePlan(Document):
	def validate(self):
		if cint(self.non_refundable):
			self._validate_non_refundable()

	def _validate_non_refundable(self):
		"""A non-refundable plan is a plain nightly percentage discount, never the default, one live per property."""
		if self.modifier_type != "Percent":
			frappe.throw(_("A non-refundable rate plan must use a Percent modifier."))
		if not (-90 <= flt(self.modifier_value) < 0):
			frappe.throw(_("A non-refundable rate plan needs a discount between 0% and 90% (Modifier Value from -90 to below 0)."))
		if self.billing_basis not in (None, "", "Nightly"):
			frappe.throw(_("A non-refundable rate plan must bill nightly."))
		if cint(self.is_default):
			frappe.throw(_("A non-refundable rate plan cannot be the default rate plan."))
		if not cint(self.disabled):
			other = frappe.db.exists(
				"Rate Plan",
				{
					"property": self.property,
					"non_refundable": 1,
					"disabled": 0,
					"name": ("!=", self.name or ""),
				},
			)
			if other:
				frappe.throw(
					_("Property {0} already has an active non-refundable rate plan ({1}).").format(self.property, other)
				)
