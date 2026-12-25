"""The website's optional non-refundable rate (kamra.non_refundable): a Rate
Plan marked non_refundable, a percentage off the flexible price, sold on the
hotel's own website only and never mapped to a channel. A booking made on it
keeps it as the terms it was sold on (sold_terms): cancelling costs the whole
stay, whatever is done to the plan afterwards. A platform booking never is
non-refundable by plan, and dates already non-refundable get no second option.

Runs with `bench run-tests --module kamra.tests.test_non_refundable_rate`.
"""

from __future__ import annotations

import json

import frappe

from kamra import api, non_refundable, public_api, sold_terms
from kamra.channel_manager import _import_rate_plan_mappings, _norm
from kamra.pricing import quote
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_reservation, make_room, make_room_type

PROP = "UT Web Non Refundable"
PHONE = "919800056801"


def nights_sum(res) -> float:
	"""The stay's locked nights as the bill posts them, tax in."""
	return round(sum(float(r.rate) * (1 + float(r.gst_rate or 0) / 100) for r in res.night_rates), 2)


def billed(name: str) -> float:
	"""What the guest folio will hold at check-out."""
	return round(float(api._checkout_projection([name])[name].total), 2)


class NonRefundableCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		# paid at the hotel: a web booking is Confirmed at once, so its cancellation is the policy's
		make_property(PROP, country="India", booking_engine_enabled=1, booking_payment_mode="Pay at hotel",
		              booking_mode="Instant", hold_minutes=30, advance_percent=0, registration_fee=0,
		              cleaning_fee=0, minimum_nights=1, maximum_nights=0, free_cancel_days=7,
		              cancellation_fee="Full Stay", no_show_charge="Full Stay")
		# prices with cents, so a rounding done anywhere but once shows
		self.dbl = make_room_type(PROP, "NRD", base_price=90.37, base_occupancy=2, adults_capacity=2,
		                          children_capacity=1, max_total_occupants=2)
		self.trp = make_room_type(PROP, "NRT", base_price=100.11, base_occupancy=2, adults_capacity=3,
		                          children_capacity=2, max_total_occupants=3, extra_adult_price=30.07,
		                          child_price=30, children_within_base_occupancy=1, single_occupancy_price=0)
		for n in ("ND1", "ND2"):
			make_room(PROP, self.dbl, n)
		for n in ("NT1", "NT2", "NT3"):
			make_room(PROP, self.trp, n)
		for rt in (self.dbl, self.trp):
			frappe.clear_document_cache("Room Type", rt)
		self.ci, self.co = d(20), d(23)  # three nights

	def offer(self, pct: float = 10, on: int = 1) -> str:
		return non_refundable.set_offer(PROP, on, pct)["plan"]

	def season(self) -> str:
		return frappe.get_doc({
			"doctype": "Season", "property": PROP, "season_name": "UT Year end", "start_date": self.ci,
			"end_date": self.co, "adjustment_type": "Percent", "adjustment_value": 0, "minimum_nights": 0,
			"non_refundable": 1}).insert(ignore_permissions=True).name

	def row(self, room_type: str, adults: int = 2) -> dict:
		rows = public_api.search_stay(PROP, self.ci, self.co, adults, 0)
		return next(r for r in rows if r["room_type"] == room_type)

	def search(self, guests: int) -> dict:
		return public_api.search_rooms(PROP, self.ci, self.co, guests)

	def book(self, **kw) -> dict:
		args = {"property": PROP, "room_type": self.dbl, "check_in_date": self.ci, "check_out_date": self.co,
		        "guest_name": "UT NR Guest", "phone": PHONE, "email": "nr-guest@example.com", "adults": 2}
		args.update(kw)
		return public_api.book(**args)

	def book_rooms(self, rooms: list[tuple[str, int]], **kw) -> dict:
		args = {"property": PROP, "rooms": json.dumps([{"room_type": rt, "guests": g} for rt, g in rooms]),
		        "check_in_date": self.ci, "check_out_date": self.co, "guest_name": "UT NR Party",
		        "phone": PHONE, "email": "nr-party@example.com"}
		args.update(kw)
		return public_api.book_rooms(**args)

	def nr_seen(self, rooms: list[tuple[str, int]]) -> float:
		types = {t["room_type"]: t for t in self.search(sum(g for _rt, g in rooms))["types"]}
		return round(sum(types[rt]["by_guests"][str(g)]["nr_amount"] for rt, g in rooms), 2)

	def bookings(self) -> int:
		return frappe.db.count("Reservation", {"property": PROP})


class TestNonRefundableRate(NonRefundableCase):
	def test_1_a_web_booking_on_the_plan_keeps_it_and_a_platform_one_never_is(self):
		self.assertEqual(non_refundable.get_offer(PROP), {"offered": False, "discount_pct": 10.0, "plan": None})
		plan = self.offer()
		out = self.book(non_refundable=1)
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual(res.rate_plan, plan)
		self.assertEqual((sold_terms.of(res)["non_refundable"], sold_terms.of(res)["rate_plan"]), (True, plan))
		# a platform booking that came with the plan is ruled by the platform's policy
		ota = make_reservation(PROP, self.trp, d(30), d(32), source="OTA", channel="Booking.com", rate_plan=plan)
		self.assertEqual((sold_terms.of(ota)["non_refundable"], sold_terms.of(ota)["rate_plan"]), (False, None))

		# switched off, then another %: the booking keeps what it was sold on, whoever saves it
		self.assertEqual(non_refundable.set_offer(PROP, 0, 10)["offered"], False)
		self.assertEqual(non_refundable.set_offer(PROP, 0, 25),
		                 {"offered": False, "discount_pct": 25.0, "plan": plan})
		frappe.get_doc("Reservation", res.name).save(ignore_permissions=True)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual((sold_terms.of(res)["non_refundable"], sold_terms.of(res)["rate_plan"]), (True, plan))
		status = public_api.booking_status(public_api.booking_status_token(res.name))
		self.assertEqual((status["non_refundable"], status["non_refundable_rate"]), (True, True))

	def test_2_the_plan_is_its_percent_off_and_the_bill_adds_up_to_it(self):
		plan = self.offer(10)
		flexible = quote(PROP, self.trp, self.ci, self.co, 3, 0)["amount_after_tax"]
		nr = quote(PROP, self.trp, self.ci, self.co, 3, 0, rate_plan=plan)["amount_after_tax"]
		self.assertEqual(round(nr, 2), round(flexible * 0.9, 2))
		row = self.row(self.trp, adults=3)
		self.assertEqual(row["quote"]["non_refundable_offer"]["amount_after_tax"], nr)
		out = self.book(room_type=self.trp, adults=3, non_refundable=1,
		                seen_priced_guests=row["quote"]["priced_guests"])
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual(float(res.amount_after_tax), public_api._money(PROP, nr))
		self.assertEqual(len(res.night_rates), 3)
		self.assertEqual(nights_sum(res), float(res.amount_after_tax))
		self.assertEqual(billed(res.name), float(res.amount_after_tax))

	def test_3_book_and_book_rooms_on_the_plan_or_nothing_is_booked(self):
		plan = self.offer()
		one = self.book(non_refundable=1)
		rooms = [(self.dbl, 2), (self.trp, 3)]
		group = self.book_rooms(rooms, non_refundable=1, seen_total=self.nr_seen(rooms))
		names = [one["reservation"]] + frappe.get_all("Reservation", {"group_booking": group["group_booking"]},
		                                              pluck="name")
		self.assertEqual(len(names), 3)
		for name in names:
			self.assertEqual(frappe.db.get_value("Reservation", name, "rate_plan"), plan)
			preview = api.cancellation_preview(name)
			total = float(frappe.db.get_value("Reservation", name, "amount_after_tax"))
			self.assertEqual((preview["tier"]["charge_pct"], preview["non_refundable_rate"]), (100.0, True))
			self.assertEqual(preview["tier"]["label"], non_refundable.PLAN_NAME)
			self.assertAlmostEqual(preview["estimated_fee"], total, places=2)  # nothing to give back

		before = self.bookings()

		def refused():
			with self.assertRaises(non_refundable.NonRefundableNotOffered):
				self.book(room_type=self.trp, non_refundable=1)
			with self.assertRaises(non_refundable.NonRefundableNotOffered):
				self.book_rooms([(self.dbl, 2), (self.trp, 2)], non_refundable=1, seen_total=1)
			self.assertEqual(self.bookings(), before)

		self.offer(on=0)  # switched off
		refused()
		self.offer()
		season = self.season()  # the dates are non-refundable already
		refused()
		frappe.delete_doc("Season", season, ignore_permissions=True, force=True)
		frappe.flags[public_api.AGREED_NIGHT_PRICES] = [[{"date": self.ci, "price": 50}]] * 2
		try:  # nights a site app agreed for the booking
			refused()
		finally:
			frappe.flags.pop(public_api.AGREED_NIGHT_PRICES, None)

	def test_4_the_search_offers_it_only_while_on_and_on_refundable_dates(self):
		def offers() -> tuple:
			q = self.row(self.dbl)["quote"]
			found = self.search(2)
			by = next(t for t in found["types"] if t["room_type"] == self.dbl)["by_guests"]["2"]
			return q["non_refundable_offer"], found["non_refundable_rate"], by.get("nr_amount"), q, by

		self.assertEqual(offers()[:3], (None, False, None))
		plan = self.offer(10)
		offer, on, nr_amount, q, by = offers()
		priced = quote(PROP, self.dbl, self.ci, self.co, 2, 0, rate_plan=plan)
		self.assertTrue(on)
		self.assertEqual(offer["amount_after_tax"], priced["amount_after_tax"])
		self.assertEqual(offer["saving"], public_api._money(PROP, q["amount_after_tax"] - priced["amount_after_tax"]))
		self.assertEqual(nr_amount, public_api._money(PROP, priced["amount_after_tax"]))
		self.assertEqual(by["nr_advance_due"], 0)  # paid at the hotel
		self.assertLess(nr_amount, by["amount"])

		season = self.season()
		self.assertEqual(offers()[:3], (None, True, None))
		frappe.delete_doc("Season", season, ignore_permissions=True, force=True)
		self.offer(on=0)
		self.assertEqual(offers()[:3], (None, False, None))

	def test_5_no_channel_is_mapped_to_it(self):
		plan = self.offer()
		mapping = frappe.get_doc({"doctype": "Channel Room Mapping", "room_type": self.dbl, "rate_plan": plan,
		                          "external_room_id": "UT-R1", "external_rate_id": "UT-NR"})
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be mapped to a channel"):
			mapping.validate()
		# «Importar»: a Channex rate called as the plan is not paired with it
		details = {"rooms": [{"room_id": "UT-R1", "room_name": "UT NRD", "rateplans": [
			{"rateplan_id": "UT-STD", "rateplan_name": "Standard"},
			{"rateplan_id": "UT-NR", "rateplan_name": non_refundable.PLAN_NAME},
			{"rateplan_id": "UT-NRC", "rateplan_name": non_refundable.PLAN_CODE}]}]}
		out = _import_rate_plan_mappings(frappe._dict(name="UT none", property=PROP), details,
		                                 {_norm("UT-R1"): self.dbl}, 1)
		self.assertFalse([r for r in out["created"] + out["updated"] if r.get("rate_plan") == plan])
		self.assertEqual(len(out["unmatched"]), 3)

	def test_6_a_quote_on_the_plan_is_never_free_to_cancel(self):
		plan = self.offer()
		free = api.cancellation_outlook(PROP, self.dbl, self.ci, self.co)
		self.assertTrue(free["free_now"])
		nr = api.cancellation_outlook(PROP, self.dbl, self.ci, self.co, rate_plan=plan)
		self.assertEqual((nr["free_now"], nr["non_refundable_rate"], nr["fee_basis"]), (False, True, "100% of stay"))
