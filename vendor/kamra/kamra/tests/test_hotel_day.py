"""The hotel's day is not the clock's: until the night audit closes it, past
midnight is still the same night (kamra.business_date.hotel_today). And a
booking waiting for its payment takes its room wherever the desk looks."""

from __future__ import annotations

import frappe
from frappe.utils import get_system_timezone

from kamra import api, payments, rooms, settings
from kamra.business_date import hotel_today
from kamra.folio import open_folio
from kamra.night_audit import check_arrivals_pending, check_departures_due
from kamra.scripts import seed_history
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	YESTERDAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestHotelDay(AuditTestCase):
	"""01:30 on TODAY; the day still open is YESTERDAY."""

	def setUp(self):
		super().setUp()
		# one clock for every module, and nothing queued
		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(TODAY, 1, 30)
		# the clock above is the site's: the property keeps the same one
		make_property(PROP_A, business_date=YESTERDAY, timezone=get_system_timezone())
		settings.write_kv(PROP_A, "use_cashier_tills", 0)
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache, PROP_A)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.rooms = [make_room(PROP_A, self.rt, f"10{i}") for i in range(1, 6)]

	def stay(self, check_in, check_out, status="Confirmed", **kw):
		return make_reservation(PROP_A, self.rt, check_in, check_out, status=status, **kw)

	def listed(self, key, date=None):
		return {r.name for r in api.front_desk_snapshot(PROP_A, date)[key]}

	def test_the_day_turns_with_the_audit_or_at_its_hour(self):
		self.assertEqual(hotel_today(PROP_A), YESTERDAY)
		seed_history.at(TODAY, 9)  # an audit held past its hour does not hide today
		self.assertEqual(hotel_today(PROP_A), TODAY)
		seed_history.at(TODAY, 1, 30)
		for open_day in (TODAY, d(-4)):  # closed already; or nobody closes the day here
			frappe.db.set_value("Property", PROP_A, "business_date", open_day)
			self.assertEqual(hotel_today(PROP_A), TODAY)

	def test_who_is_still_to_come_or_to_leave_is_on_the_list_past_midnight(self):
		tonight = self.stay(YESTERDAY, d(2))
		held = self.stay(d(-2), d(2))
		self.stay(TODAY, d(2))  # the next day's
		due = self.stay(d(-3), YESTERDAY, "Checked In", room=self.rooms[0])
		forgotten = self.stay(d(-5), d(-3), "Checked In", room=self.rooms[1])
		self.stay(d(-3), TODAY, "Checked In", room=self.rooms[2])
		self.assertEqual(self.listed("arrivals"), {tonight.name, held.name})
		self.assertEqual(self.listed("departures"), {due.name, forgotten.name})
		# the same on the room board and in the close of the day
		board = [r["stay"]["reservation"] for r in rooms.rooms_board(PROP_A)["rooms"]
		         if r["stay"] and r["stay"]["departing_today"]]
		self.assertEqual(set(board), {due.name, forgotten.name})
		self.assertEqual(check_departures_due(PROP_A, YESTERDAY)["count"], 2)
		self.assertEqual(check_arrivals_pending(PROP_A, YESTERDAY)["count"], 2)

	def test_another_day_lists_who_stays_that_day(self):
		now = self.stay(d(-3), d(1), "Checked In", room=self.rooms[0])
		later = self.stay(d(4), d(6))
		self.assertEqual(self.listed("in_house"), {now.name})
		self.assertEqual(self.listed("in_house", d(5)), {later.name})
		self.assertEqual(self.listed("in_house", d(6)), set())  # gone that morning

	def test_the_night_in_course_is_on_sale_until_the_close(self):
		out = api.walk_in(PROP_A, self.rt, self.rooms[0], TODAY, "UT Night Owl", phone="+919800045901")
		stay = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual((str(stay.check_in_date), str(stay.check_out_date), stay.status, stay.nights),
		                 (YESTERDAY, TODAY, "Checked In", 1))
		self.assertIsNone(api._reverse_check_in_blocker(stay))  # no audit has run since
		booked = api.create_booking(PROP_A, self.rt, YESTERDAY, TODAY, "UT Night Call", phone="+919800045902")
		self.assertTrue(booked["reservation"])
		seed_history.at(TODAY, 9)
		with self.assertRaisesRegex(frappe.ValidationError, "already passed"):
			api.create_booking(PROP_A, self.rt, YESTERDAY, TODAY, "UT Too Late", phone="+919800045903")

	def test_a_guest_of_the_day_that_begins_pays_the_night_they_add(self):
		res = self.stay(TODAY, d(2), room=self.rooms[0])
		self.assertRaises(api.EarlyArrival, api.check_in, res.name)

	def test_a_link_paid_past_midnight_is_in_the_till_of_the_open_day(self):
		res = self.stay(d(5), d(7))
		folio = open_folio(res)
		self.assertTrue(payments.settle_payment_link(folio, "ut-link-0130", 100, reference="ut-pay-0130"))
		payments.record_gateway_refund(folio, "refund:ut-pay-0130", 100, "Payment Link", "UT")
		self.assertEqual({str(p.posting_date) for p in frappe.get_doc("Folio", folio).payments}, {YESTERDAY})

	# a booking waiting for its payment -------------------------------------

	def test_an_unpaid_booking_takes_its_room_wherever_the_desk_looks(self):
		room = self.rooms[0]
		res = self.stay(YESTERDAY, d(2), "Pending Payment", room=room)
		row = next(r for r in api.front_desk_snapshot(PROP_A)["arrivals"] if r.name == res.name)
		self.assertEqual(row.status, "Pending Payment")
		tape = api.tape_chart(PROP_A)
		bars = {r.name: [b.name for b in r["bookings"]] for r in tape["rooms"]}
		self.assertEqual((bars[room], tape["position"][0]["sold"]), ([res.name], 1))
		self.assertEqual(rooms.room_availability(room, days=3)["summary"]["booked"], 3)
		self.assertNotIn(room, [r.name for r in api._available_rooms_raw(PROP_A, self.rt, YESTERDAY, TODAY)])
		board = {r.name: r for r in rooms.rooms_board(PROP_A)["rooms"]}
		self.assertEqual(board[room]["arrival"]["status"], "Pending Payment")
		self.assertEqual(check_arrivals_pending(PROP_A, YESTERDAY)["count"], 1)
		with self.assertRaisesRegex(frappe.ValidationError, "Room is booked"):
			api.create_room_block(PROP_A, room, TODAY, d(1), "Maintenance")
		self.assertRaises(frappe.ValidationError, api.check_in, res.name)  # not before it is confirmed

	def test_the_last_room_a_stay_without_a_number_needs_cannot_be_blocked(self):
		for room in self.rooms[:3]:
			self.stay(d(3), d(5), room=room)
		self.stay(d(4), d(5))  # sold by a platform: no number yet
		block = api.create_room_block(PROP_A, self.rooms[3], d(3), d(5), "Maintenance")["name"]
		frappe.get_doc("Room Block", block).save()  # its own nights do not count against it
		with self.assertRaisesRegex(frappe.ValidationError, "Every room of this type is booked"):
			api.create_room_block(PROP_A, self.rooms[4], d(3), d(5), "Maintenance")
		api.create_room_block(PROP_A, self.rooms[4], d(3), d(4), "Maintenance")  # the night it is not needed

	def test_a_guest_past_their_departure_still_has_the_room_on_the_chart(self):
		res = self.stay(d(-5), d(-3), "Checked In", room=self.rooms[0])
		bars = [b for r in api.tape_chart(PROP_A)["rooms"] for b in r["bookings"]]
		self.assertEqual([(b.name, b.overdue) for b in bars], [(res.name, 1)])
		self.assertEqual([c["state"] for c in rooms.room_availability(self.rooms[0], days=2)["cells"]],
		                 ["booked", "free"])

	def test_what_a_bill_opens_with_goes_on_the_day_still_open(self):
		"""The extras chosen at booking, the cleaning fee and the pets, charged at 01:30: with the payment
		taken then, so the close of the day has both (L45-17)."""
		frappe.db.set_value("Property", PROP_A, {"cleaning_fee": 40, "pets_allowed": 1, "pet_charge": 15,
		                                         "pet_charge_basis": "Per stay"})
		frappe.clear_document_cache("Property", PROP_A)
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP_A, "experience_name": "UT Night Bike",
		                        "price": 50}).insert(ignore_permissions=True)
		res = self.stay(d(2), d(4), pets=1, addons=[{
			"experience": extra.name, "description": "UT Night Bike", "qty": 1, "rate": 50, "amount": 50}])
		folio = open_folio(res)
		api.add_folio_payment(folio, "Cash", 50, kind="Advance")
		doc = frappe.get_doc("Folio", folio)
		self.assertEqual({r.charge_type: str(r.posting_date) for r in doc.charges},
		                 {"Misc": YESTERDAY, "Cleaning Fee": YESTERDAY, "Pet Charge": YESTERDAY})
		self.assertEqual([str(p.posting_date) for p in doc.payments], [YESTERDAY])
