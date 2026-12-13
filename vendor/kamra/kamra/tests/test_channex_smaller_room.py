"""HR-483b: a room type kept at its full rate while a smaller one is free, on
the channel side, night by night. The Triple (100 for two, 30 a head up to
three, full_price_while_smaller_free) goes to Channex priced per person: for
one and two guests at the price of three on the nights a Double can still be
sold, at its own price only on the nights none can. In doubt - the Double's
minimum stay or closed arrival - the Triple keeps its full price. A change of
rooms on such a property moves price too, and a booking's row does not wait
the batch window. No HTTP here: FakeChannex stands in for channex._send."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe.tests import IntegrationTestCase

from kamra.tests.test_channex_outbox import FakeChannex, _AriFixture, _AriWorkerMixin, channex_plan, day

TRIPLE_PLAN = "rp-triple-bar"
OCCUPANCIES = {TRIPLE_PLAN: [1, 2, 3]}
FULL = [{"occupancy": 1, "rate": "130.00"}, {"occupancy": 2, "rate": "130.00"},
        {"occupancy": 3, "rate": "130.00"}]
OWN = [{"occupancy": 1, "rate": "100.00"}, {"occupancy": 2, "rate": "100.00"},
       {"occupancy": 3, "rate": "130.00"}]


class _SmallerRoomFixture(_AriFixture):
	"""An Ecuador/USD property: Triple (3 rooms, marked), Double (2 rooms, for
	two) and Apartment (1 room, for five: not smaller), each mapped on its
	base price to a Channex connection; the Triple's plan priced per person
	(1, 2 and 3 guests), the others per room."""

	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		tag = frappe.generate_hash(length=6).upper()
		self.property = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST SMALLER " + tag, "country": "Ecuador",
			"currency": "USD"}).insert(ignore_permissions=True).name
		self.triple = self._typed("TRP" + tag, "Triple", 3, 3, base_occupancy=2, base_price=100,
			extra_adult_price=30, child_price=30, children_within_base_occupancy=1,
			single_occupancy_price=0, full_price_while_smaller_free=1)
		self.double = self._typed("DBL" + tag, "Double", 2, 2, base_price=80)
		self.apartment = self._typed("APT" + tag, "Apartment", 5, 1, base_price=200)
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection",
			"property": self.property, "provider": "Channex", "active": 1,
			"external_property_id": "cx-test", "webhook_secret": "ut-hook",
			"ari_batch_seconds": 0}).insert(ignore_permissions=True)
		for rt, ext in ((self.triple, "triple"), (self.double, "double"), (self.apartment, "apt")):
			frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
				"room_type": rt, "external_room_id": f"rt-{ext}",
				"external_rate_id": f"rp-{ext}-bar"}).insert(ignore_permissions=True)
		self.fake = FakeChannex()
		self.fake.rate_plans = [
			channex_plan(TRIPLE_PLAN, "rt-triple", "per_person", occupancies=(1, 2, 3)),
			channex_plan("rp-double-bar", "rt-double"), channex_plan("rp-apt-bar", "rt-apt")]
		self.clock = [1_900_000_000.0]
		self.clear_cache()

	def _typed(self, code, name, sleeps, rooms, **prices) -> str:
		rt = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": code, "room_type_name": name, "adults_capacity": sleeps,
			"max_total_occupants": sleeps, **prices}).insert(ignore_permissions=True).name
		frappe.clear_document_cache("Room Type", rt)
		for i in range(rooms):
			frappe.get_doc({"doctype": "Room", "property": self.property, "room_type": rt,
				"room_number": f"{code}-{i + 1}"}).insert(ignore_permissions=True)
		return rt

	def triple_rates(self, n: int) -> list[dict]:
		"""What restriction_cells gives the Triple's plan on day n, as Channex reads it."""
		from kamra import channel_ari
		cell = channel_ari.restriction_cells(self.conn, day(n), day(n), OCCUPANCIES)[TRIPLE_PLAN][day(n)]
		return [{"occupancy": r["occupancy"], "rate": f"{Decimal(r['rate']):.2f}"} for r in cell["rates"]]

	def restriction(self, name, n: int, **flags):
		return frappe.get_doc({"doctype": "Rate Restriction", "property": self.property,
			"restriction_name": name, "room_type": self.double, "start_date": day(n),
			"end_date": day(n), **flags}).insert(ignore_permissions=True)


class ChannexSmallerRoomCellsTestCase(_SmallerRoomFixture, IntegrationTestCase):
	def test_1_a_night_with_a_double_unsold_sells_the_triple_full_to_one_and_two(self):
		self.book(self.double, 5)  # one of the two Doubles: one is still left that night
		self.assertEqual(self.triple_rates(5), FULL)

	def test_2_a_night_with_both_doubles_sold_sells_the_triple_at_its_own_price(self):
		from kamra import channel_ari
		from kamra.channel_manager import _sellable_by_night
		self.book(self.double, 5)
		self.book(self.double, 5)
		self.assertEqual(self.triple_rates(5), OWN)
		self.assertEqual(self.triple_rates(6), FULL)  # the next night both are free again
		# the count the rule reads is the availability Channex gets for the Double, night by night
		sent = channel_ari.availability_cells(self.conn, day(4), day(6))["rt-double"]
		self.assertEqual(_sellable_by_night(self.property, self.double, day(4), day(7)),
		                 [sent[day(n)]["availability"] for n in (4, 5, 6)])
		self.assertEqual([sent[day(n)]["availability"] for n in (4, 5, 6)], [2, 0, 2])

	def test_3_a_night_the_double_is_stopped_for_sale_sells_the_triple_at_its_own_price(self):
		self.restriction("Double closed", 5, stop_sell=1)
		self.assertEqual(self.triple_rates(5), OWN)
		self.assertEqual(self.triple_rates(6), FULL)

	def test_4_the_doubles_minimum_stay_or_closed_arrival_keep_the_triple_full(self):
		"""The safe side (D-S483-5): a free Double the stay rules would refuse
		for some stays still keeps the Triple at its full price that night."""
		self.restriction("Double min 3", 5, min_nights=3, closed_to_arrival=1, closed_to_departure=1)
		self.assertEqual(self.triple_rates(5), FULL)


class ChannexSmallerRoomFlushTestCase(_AriWorkerMixin, _SmallerRoomFixture, IntegrationTestCase):
	BASELINE_DAYS = 12

	def baseline(self, days: int):
		frappe.db.delete("Channel ARI Outbox", {"connection": self.conn.name})
		end = day(days - 1)
		self.ari._remember(self.conn.name, "availability",
		                   self.ari.availability_cells(self.conn, day(0), end))
		self.ari._remember(self.conn.name, "restrictions",
		                   self.ari.restriction_cells(self.conn, day(0), end, OCCUPANCIES))

	def restrictions(self) -> list:
		return [v for call in self.fake.posts("restrictions") for v in call]

	def test_5_selling_the_last_double_lowers_the_triple_those_nights_and_cancelling_raises_it(self):
		from kamra import api
		self.book(self.double, 5, nights=2)
		self.flush()
		self.assertEqual(self.restrictions(), [])  # one Double is left: nothing moves
		last = self.book(self.double, 5, nights=2)
		self.assertEqual({r.kinds for r in self.rows(status="Pending")}, {"both"})
		self.flush()
		self.assertEqual(self.restrictions(), [
			{"property_id": "cx-test", "rate_plan_id": TRIPLE_PLAN, "date_from": day(5), "date_to": day(6),
			 "rates": OWN}])
		api.cancel_reservation(last.name, waive_fee=1)
		self.flush()
		self.assertEqual(len(self.fake.posts("restrictions")), 2)
		self.assertEqual(self.restrictions()[-1], {"property_id": "cx-test", "rate_plan_id": TRIPLE_PLAN,
			"date_from": day(5), "date_to": day(6), "rates": FULL})

	def test_6_a_room_block_on_the_last_double_queues_price_too_and_lowers_the_triple(self):
		self.book(self.double, 5, nights=2)
		self.flush()
		self.fake.calls.clear()
		booked = frappe.db.get_value("Reservation", {"room_type": self.double}, "room")
		room = frappe.get_all("Room", filters={"room_type": self.double, "name": ("!=", booked or "")},
		                      pluck="name", order_by="name asc")[0]
		frappe.get_doc({"doctype": "Room Block", "property": self.property, "room": room,
			"reason": "Maintenance", "from_date": day(5), "to_date": day(7)}).insert(ignore_permissions=True)
		self.assertEqual([r.kinds for r in self.rows(status="Pending")], ["both"])
		self.flush()
		self.assertEqual(self.restrictions(), [
			{"property_id": "cx-test", "rate_plan_id": TRIPLE_PLAN, "date_from": day(5), "date_to": day(6),
			 "rates": OWN}])

	def test_7_a_bookings_row_skips_the_batch_window_a_seasons_row_still_waits(self):
		self.conn.db_set("ari_batch_seconds", 30)
		self.book(self.double, 5)
		self.book(self.double, 5)
		out = self.flush()  # no tick: the booking's row goes at once
		self.assertEqual(out["restrictions"], {"sent": 1})
		self.assertEqual(self.restrictions()[-1]["rates"], OWN)
		self.season(self.apartment, 8)
		out = self.flush()
		self.assertIn("waiting", out["restrictions"])
		self.assertEqual(len(self.fake.posts("restrictions")), 1)
		self.tick(31)
		self.assertEqual(self.flush()["restrictions"], {"sent": 1})
		self.assertEqual(self.restrictions()[-1]["rate_plan_id"], "rp-apt-bar")
