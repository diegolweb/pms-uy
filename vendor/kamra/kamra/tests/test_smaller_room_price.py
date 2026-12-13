"""A room type marked full_price_while_smaller_free (HR-483, D-HR-151): a party
smaller than the room pays the full-room price while a smaller room type that
sleeps it can be sold for the stay, and the price for its size only when none
can. What the booking page shows is what is booked, billed and charged; a
party priced otherwise between the search and the booking is refused
(PriceChanged). The channel sync still prices the party (HR-483b does Booking).

Runs with `bench run-tests --module kamra.tests.test_smaller_room_price`.
"""

from __future__ import annotations

import frappe

from kamra import channel_ari, public_api, rates
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Smaller Room Price"
PHONE = "919800048301"


class TestSmallerRoomPrice(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, booking_engine_enabled=1, booking_payment_mode="Advance percent",
		              advance_percent=20, booking_mode="Instant", hold_minutes=60,
		              minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0)
		# the triple: 100 for two, +30 up to three (D-HR-81), with the rule on
		self.trp = make_room_type(
			PROP, "TRP", base_price=100, base_occupancy=2, adults_capacity=3, children_capacity=2,
			max_total_occupants=3, extra_adult_price=30, child_price=30,
			children_within_base_occupancy=1, single_occupancy_price=0,
			full_price_while_smaller_free=1)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2,
		                          children_capacity=1, max_total_occupants=2)
		self.apt = make_room_type(PROP, "APT", base_price=200, base_occupancy=2, adults_capacity=5,
		                          children_capacity=4, max_total_occupants=5)
		for n in ("T1", "T2", "T3", "T4"):
			make_room(PROP, self.trp, n)
		self.doubles = [make_room(PROP, self.dbl, n) for n in ("D1", "D2")]
		make_room(PROP, self.apt, "A1")
		for rt in (self.trp, self.dbl, self.apt):
			frappe.clear_document_cache("Room Type", rt)
		self.ci, self.co = d(20), d(22)  # two nights

	def sell_the_doubles(self):
		for room in self.doubles:
			make_reservation(PROP, self.dbl, self.ci, self.co, room=room)

	def row(self, adults: int) -> dict:
		(row,) = [r for r in public_api.search_stay(PROP, self.ci, self.co, adults, 0)
		          if r["room_type"] == self.trp]
		self.assertTrue(row["available"], row.get("reason"))
		return row

	def night(self, adults: int) -> float:
		q = self.row(adults)["quote"]
		return q["room_total"] / q["nights"]

	def book(self, adults: int, **kw) -> dict:
		return public_api.book(property=PROP, room_type=self.trp, check_in_date=self.ci,
		                       check_out_date=self.co, guest_name="UT Smaller Guest", phone=PHONE,
		                       email="smaller-guest@example.com", adults=adults, **kw)

	def assert_booked_as_searched(self, adults: int, rate: float):
		q = self.row(adults)["quote"]
		self.assertEqual(q["room_total"], 2 * rate)
		out = self.book(adults, seen_priced_guests=q["priced_guests"])
		self.assertAlmostEqual(out["amount_after_tax"], q["amount_after_tax"], places=2)
		self.assertAlmostEqual(out["advance_due"], q["advance_due"], places=2)
		self.assertGreater(out["advance_due"], 0)
		nights = frappe.get_all("Reservation Night Rate", filters={"parent": out["reservation"]},
		                        pluck="rate", order_by="stay_date asc")
		self.assertEqual([float(r) for r in nights], [rate, rate])

	def test_1_two_guests_with_a_double_free_pay_the_triple_full(self):
		self.assertEqual(self.row(2)["quote"]["priced_guests"], 3)
		# the desk's booking dialog shows the nights the booking is saved at
		opts = rates.rate_options(PROP, self.trp, self.ci, self.co, adults=2)
		self.assertEqual([n["rate"] for n in opts["nights"]], [130, 130])
		self.assertEqual(sum(n["rate"] for n in opts["nights"]), opts["plain"]["room_total"])
		self.assert_booked_as_searched(2, 130)

	def test_2_two_guests_with_both_doubles_sold_pay_the_price_for_two(self):
		self.sell_the_doubles()
		self.assertEqual(self.row(2)["quote"]["priced_guests"], 2)
		self.assert_booked_as_searched(2, 100)

	def test_3_a_double_that_cannot_take_the_stay_does_not_count(self):
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Double Min",
		                "room_type": self.dbl, "start_date": self.ci, "end_date": self.co,
		                "adjustment_type": "Absolute", "adjustment_value": 90, "minimum_nights": 3,
		                "priority": 10}).insert(ignore_permissions=True)
		self.assertEqual(self.night(2), 100)

	def test_4_three_guests_always_pay_the_price_for_three(self):
		self.assertEqual(self.night(3), 130)
		self.sell_the_doubles()
		self.assertEqual(self.night(3), 130)

	def test_5_one_guest_as_two(self):
		self.assertEqual(self.night(1), 130)
		self.sell_the_doubles()
		self.assertEqual(self.night(1), 100)

	def test_6_the_last_double_sold_after_the_search_refuses_the_booking(self):
		seen = self.row(2)["quote"]["priced_guests"]
		self.assertEqual(seen, 3)
		booked = self.book(2, seen_priced_guests=seen, idempotency_key="ut-hr483-retry")
		self.sell_the_doubles()
		# a retry of a booking already made gets it back, whatever is free now
		again = self.book(2, seen_priced_guests=seen, idempotency_key="ut-hr483-retry")
		self.assertEqual((again["reservation"], again["idempotent_replay"]), (booked["reservation"], 1))
		before = frappe.db.count("Reservation", {"property": PROP})
		with self.assertRaises(public_api.PriceChanged):
			self.book(2, seen_priced_guests=seen)
		self.assertEqual(frappe.db.count("Reservation", {"property": PROP}), before)

	def test_7_the_channel_sync_still_prices_the_party(self):
		self.assertEqual(channel_ari._plan_night_rate(PROP, self.trp, None, self.ci, adults=2), 100)
