# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, date_diff, formatdate, getdate, nowdate

from kamra.business_date import hotel_today
from kamra.reservation_state import LIVE_STATUSES


class RoomBlock(Document):
	def validate(self):
		if getdate(self.to_date) <= getdate(self.from_date):
			frappe.throw(_("The block's 'To' date must be after its 'From' date."))
		self.validate_room_property()
		if self.block_status == "Active":
			self.validate_no_reservation_clash()
			self.validate_type_not_sold_out()

	def validate_room_property(self):
		room_prop = frappe.db.get_value("Room", self.room, "property")
		if room_prop and room_prop != self.property:
			frappe.throw(_("Room {0} is not in {1}.").format(
				self.room, self.property))

	def validate_no_reservation_clash(self):
		"""Can't hold a room that's already sold for an overlapping night, paid
		or not, nor one whose guest is still in it - move the guest first."""
		clash = frappe.db.sql(
			"""
			SELECT name, guest_name, check_in_date FROM `tabReservation`
			WHERE room = %(room)s
			  AND status IN %(live)s
			  AND check_in_date < %(to)s
			  AND GREATEST(check_out_date,
			               DATE_ADD(check_in_date, INTERVAL 1 DAY),
			               IF(status = 'Checked In', %(tomorrow)s, check_out_date)) > %(from)s
			LIMIT 1
			""",
			{"room": self.room, "from": self.from_date, "to": self.to_date,
			 "live": LIVE_STATUSES,
			 "tomorrow": add_days(hotel_today(self.property, nowdate()), 1)},
			as_dict=True,
		)
		if clash:
			c = clash[0]
			frappe.throw(_(
				"Room is booked ({0}, {1}, arriving {2}) during this window. "
				"Move or cancel that stay before holding the room."
			).format(c.name, c.guest_name or "guest", formatdate(c.check_in_date, "dd/MM/yyyy")))

	def validate_type_not_sold_out(self):
		"""A stay with no room number (a platform's, mostly) needs one of the
		type all the same: the last room left for it can't be held either."""
		from kamra.siu.availability import unsold_by_night
		room = frappe.db.get_value("Room", self.room, ["room_type", "housekeeping_status"], as_dict=True)
		if not room or room.housekeeping_status == "Out of Order":
			return  # already off sale
		nights = {str(add_days(self.from_date, i))
		          for i in range(date_diff(self.to_date, self.from_date))}
		# the nights a block has on this room already took it off sale
		for b in frappe.get_all("Room Block", fields=["from_date", "to_date"], filters={
				"room": self.room, "block_status": "Active",
				"from_date": ("<", self.to_date), "to_date": (">", self.from_date)}):
			nights = {n for n in nights if not str(b.from_date) <= n < str(b.to_date)}
		today = hotel_today(self.property, nowdate())
		nights = sorted(n for n in nights if n >= today)
		if not nights:
			return
		left = unsold_by_night(self.property, room.room_type, nights, allowance=False)
		full = next((n for n, free in zip(nights, left or [], strict=False) if free < 1), None)
		if full:
			frappe.throw(_(
				"Every room of this type is booked on {0}, counting the stays "
				"with no room number yet. Move or cancel one before holding the room."
			).format(formatdate(full)))
