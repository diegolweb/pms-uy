"""A guest still checked in after their departure date keeps the room: a
booking arriving today is not handed that room, since checking in would
refuse it, and the check-in's own list of free rooms leaves it out."""

import frappe

from kamra import api
from kamra.tests.test_roomless_availability import _Case


class TestOverdueRoomNotHandedOut(_Case):
	def room(self, number):
		return frappe.db.get_value(
			"Room", {"property": self.property, "room_number": number})

	def in_house(self, number, ci, co):
		stay = self.stay(room=self.room(number), ci=self.day(0), co=self.day(2))
		frappe.db.set_value("Reservation", stay.name, {"status": "Checked In",
			"check_in_date": ci, "check_out_date": co})
		return stay

	def desk_books_tonight(self):
		saved = api.create_booking(property=self.property, room_type=self.room_type,
			check_in_date=self.day(0), check_out_date=self.day(1),
			guest_name="Desk Guest", phone="+91 90000 74101")["reservation"]
		return frappe.db.get_value("Reservation", saved, "room")

	def test_an_overdue_guests_room_is_not_given_to_tonights_arrival(self):
		self.in_house("101", self.day(-6), self.day(-3))
		self.in_house("102", self.day(-5), self.day(-2))
		self.assertFalse(self.desk_books_tonight())

	def test_the_free_room_is_given_before_nothing(self):
		self.in_house("101", self.day(-6), self.day(-3))
		self.assertEqual(self.desk_books_tonight(), self.room("102"))

	def test_a_room_whose_guest_departs_today_is_still_the_last_choice(self):
		"""Unchanged: they are expected to leave today."""
		self.in_house("101", self.day(-2), self.day(0))
		self.in_house("102", self.day(-6), self.day(-3))
		self.assertEqual(self.desk_books_tonight(), self.room("101"))

	def test_the_check_in_list_leaves_out_the_overdue_guests_room(self):
		self.in_house("101", self.day(-6), self.day(-3))
		rooms = [r["name"] for r in api.available_rooms(self.property,
			self.room_type, self.day(0), self.day(1), ready_now=1)]
		self.assertEqual(rooms, [self.room("102")])
