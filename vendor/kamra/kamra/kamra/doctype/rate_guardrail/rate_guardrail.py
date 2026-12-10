# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class RateGuardrail(Document):
	def validate(self):
		if flt(self.ceiling_price) and flt(self.floor_price) > flt(self.ceiling_price):
			frappe.throw(_("The lowest price is above the highest one."))
