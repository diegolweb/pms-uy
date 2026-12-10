# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate


class Season(Document):
	def validate(self):
		self.check()

	def check(self):
		"""Everything a season must be before it prices a night; the form's
		preview (kamra.seasons.season_preview) runs it too."""
		# the advance is a share of the bill, from 25% to all of it: over
		# 100% would charge more than the stay costs (the booking page takes
		# it online). Empty or 0 means the property's usual deposit %.
		pct = float(self.get("advance_percent") or 0)
		if pct and not 25 <= pct <= 100:
			frappe.throw(_("Advance % at booking is between 25 and 100. Leave it "
			               "empty to use the property's usual deposit."))
		from kamra import seasons
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("The end date is before the start date."))
		self.days_of_week = seasons.normal_days(self.days_of_week)
		self.check_value(seasons)
		self.set_priority(seasons)
		if not cint(self.disabled):
			seasons.check_season_prices(self)

	def check_value(self, seasons):
		if self.adjustment_value in (None, ""):
			frappe.throw(_("Write the value of the season: without it there is no price."))
		if self.adjustment_type in ("Percent", "Amount"):
			return
		if flt(self.adjustment_value) <= 0:
			frappe.throw(_("The price per night must be above 0."))
		# a fixed price where more guests pay more needs both prices: without
		# the extra, a party of three would pay what two pay
		by_person = [rt for rt in seasons.season_room_types(self.property, self.room_type)
		             if seasons.priced_by_person(rt)]
		if not by_person:
			return
		if self.extra_adult_price in (None, "") or (
				not cint(self.priced_by_occupancy) and not flt(self.extra_adult_price)):
			frappe.throw(_("{0} charges by the number of guests: write the price of the extra person too.").format(
				", ".join(rt.room_type_name for rt in by_person)))
		if flt(self.extra_adult_price) < 0 or flt(self.child_price) < 0:
			frappe.throw(_("The price of the extra person cannot be below 0."))
		self.priced_by_occupancy = 1
		# a child pays as the room types say: what the extra adult pays, or their own price
		same = all(flt(rt.child_price) == flt(rt.extra_adult_price) for rt in by_person)
		old = frappe.db.get_value("Season", self.name, ["child_price", "extra_adult_price"],
		                          as_dict=True) if self.name and not self.is_new() else None
		followed = old and flt(old.child_price) == flt(old.extra_adult_price) == flt(self.child_price)
		if self.child_price in (None, "") or (same and followed):
			self.child_price = self.extra_adult_price if same else by_person[0].child_price

	def set_priority(self, seasons):
		"""A blank priority means "this is the one I want": over the seasons it
		overlaps. A 0 somebody wrote stays a 0."""
		if self.priority in (None, ""):
			self.priority = seasons.free_priority(self)
