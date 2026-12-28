"""«New booking» books below the minimum of nights (D-HR-202): the desk is told
what the dates ask for and may book fewer nights anyway, and that booking can be
changed later without the minimum getting in the way. Nobody else can (the web,
an agent, a booking made without `short_stay`), every other restriction holds,
and the price the desk is shown is the one that is saved: a Triple for two is
still sold whole while a Double is free, whatever the minimum of the dates.

Runs with `bench run-tests --module kamra.tests.test_short_stay`.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, flt, nowdate

from kamra import api, assistant_changes, public_api, rates
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property, make_room, make_room_type

PROP = "UT Short Stay"
DESK = "ut-short-stay-desk@kamra.local"
TOO_SHORT = "needs a stay of at least 3 nights"


class TestShortStay(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, booking_engine_enabled=1, booking_payment_mode="Pay at hotel", booking_mode="Instant",
		              minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0, deposit_pct=0)
		# the triple: 100 for two, 130 whole, and whole it is sold while a double is free (HR-483)
		self.trp = make_room_type(
			PROP, "TRP", base_price=100, base_occupancy=2, adults_capacity=3, children_capacity=2,
			max_total_occupants=3, extra_adult_price=30, child_price=30, children_within_base_occupancy=1,
			single_occupancy_price=0, full_price_while_smaller_free=1)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2,
		                          children_capacity=0, max_total_occupants=2)
		self.triples = [make_room(PROP, self.trp, n) for n in ("T1", "T2", "T3")]
		self.doubles = [make_room(PROP, self.dbl, n) for n in ("D1", "D2", "D3")]
		for rt in (self.trp, self.dbl):
			frappe.clear_document_cache("Room Type", rt)
		self.day = [str(add_days(nowdate(), n)) for n in range(40)]
		self.high = self.season("UT High", 0, 30)
		ensure_user(DESK, ["Front Desk"])
		self.desk()

	def desk(self):
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the counter books with its own role

	def as_admin(self, doc: dict):
		user = frappe.session.user
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		out = frappe.get_doc({"property": PROP, **doc}).insert(ignore_permissions=True)
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
		return out

	def season(self, name: str, first: int, last: int, nights: int = 3, **kw):
		return self.as_admin({
			"doctype": "Season", "season_name": name, "start_date": self.day[first], "end_date": self.day[last],
			"adjustment_type": "Percent", "adjustment_value": 0, "minimum_nights": nights, "priority": 10, **kw})

	def restriction(self, first: int, last: int, **kw):
		return self.as_admin({"doctype": "Rate Restriction", "restriction_name": "UT Rule",
		                      "start_date": self.day[first], "end_date": self.day[last], **kw})

	def book(self, room_type: str | None = None, first: int = 5, nights: int = 1, short_stay: int = 1, **kw):
		out = api.create_booking(PROP, room_type or self.dbl, self.day[first], self.day[first + nights],
		                         "UT Short Guest", phone="+59899000202", short_stay=short_stay, **kw)
		return frappe.get_doc("Reservation", out["reservation"])

	def quote(self, room_type: str, first: int = 5, nights: int = 1, **kw) -> dict:
		return api.get_quote(PROP, room_type, self.day[first], self.day[first + nights], adults=2, **kw)

	def amend(self, name: str, first: int, last: int):
		"""The new dates at the price the desk is shown first."""
		seen = api.amend_stay_preview(name, self.day[first], self.day[last])["new_amount"]
		api.amend_stay(name, self.day[first], self.day[last], confirm_price=1)
		res = frappe.get_doc("Reservation", name)
		self.assertAlmostEqual(flt(res.amount_after_tax), seen, places=2)
		self.assertEqual((str(res.check_in_date), str(res.check_out_date)), (self.day[first], self.day[last]))
		return res

	# --- booking ----------------------------------------------------------------

	def test_the_desk_books_one_night_where_the_season_asks_for_three(self):
		self.assertEqual(self.quote(self.dbl, short_stay=1)["minimum_nights"], 3)
		res = self.book()
		self.assertEqual((res.status, res.nights, res.short_stay), ("Confirmed", 1, 1))

		wait = self.book(waitlist=1)
		self.assertEqual((wait.status, wait.short_stay), ("Waitlist", 1))
		api.promote_waitlist(wait.name)
		self.assertEqual(frappe.db.get_value("Reservation", wait.name, "status"), "Confirmed")

		out = api.walk_in(PROP, self.dbl, self.doubles[2], self.day[1], "UT Short Walk", short_stay=1)
		self.assertEqual(frappe.db.get_value("Reservation", out["reservation"], ["status", "nights", "short_stay"]),
		                 ("Checked In", 1, 1))

	def test_a_booking_of_several_rooms_too(self):
		rooms = [{"room_type": self.dbl, "count": 1, "adults": 2}, {"room_type": self.trp, "count": 1, "adults": 3}]
		out = api.create_group_booking(PROP, "UT Short Group", self.day[5], self.day[6], rooms, "UT Short Guest",
		                               short_stay=1)
		self.assertEqual((len(out["created"]), out["skipped"]), (2, []))
		for name in out["created"]:
			self.assertEqual(frappe.db.get_value("Reservation", name, "short_stay"), 1)
		with self.assertRaisesRegex(frappe.ValidationError, TOO_SHORT):
			api.create_group_booking(PROP, "UT Short Group 2", self.day[5], self.day[6], rooms, "UT Short Guest")

	def test_nobody_else_books_below_it(self):
		with self.assertRaisesRegex(frappe.ValidationError, TOO_SHORT):
			self.book(short_stay=0)
		frappe.flags.kamra_agent_call = "MCP"
		try:
			with self.assertRaisesRegex(frappe.ValidationError, TOO_SHORT):
				self.book()
		finally:
			frappe.flags.kamra_agent_call = None
		with self.assertRaisesRegex(frappe.ValidationError, TOO_SHORT):
			self.book(source="AI Agent")
		frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- the booking page
		with self.assertRaisesRegex(frappe.ValidationError, "at least 3 nights"):
			public_api.book(property=PROP, room_type=self.dbl, check_in_date=self.day[5], check_out_date=self.day[6],
			                guest_name="UT Web Guest", phone="+59899000203", email="web@example.com", adults=2)

	def test_a_booking_that_reaches_the_minimum_is_not_marked(self):
		res = self.book(nights=3)
		self.assertEqual(res.short_stay, 0)
		self.assertNotIn("short_stay", res.quote_inputs())
		with self.assertRaisesRegex(frappe.ValidationError, TOO_SHORT):
			api.amend_stay(res.name, self.day[5], self.day[7], confirm_price=1)

	def test_the_property_minimum_and_a_restriction_let_it_through_too(self):
		frappe.db.set_value("Property", PROP, "minimum_nights", 2)
		frappe.clear_document_cache("Property", PROP)
		self.assertEqual(self.quote(self.dbl, first=33, short_stay=1)["minimum_nights"], 2)
		with self.assertRaisesRegex(frappe.ValidationError, "at least 2 nights"):
			self.book(first=33, short_stay=0)
		res = self.book(first=33)
		self.assertEqual(res.short_stay, 1)
		res.save(ignore_permissions=True)  # the property's own is checked on every save

		self.restriction(34, 36, min_nights=4)
		with self.assertRaisesRegex(frappe.ValidationError, "at least 4 nights"):
			self.quote(self.dbl, first=35)
		q = self.quote(self.dbl, first=35, short_stay=1)
		res = self.book(first=35)
		self.assertEqual((q["minimum_nights"], res.short_stay), (4, 1))
		self.assertAlmostEqual(flt(res.amount_after_tax), q["amount_after_tax"], places=2)
		opts = rates.rate_options(PROP, self.dbl, self.day[35], self.day[36], short_stay=1)
		self.assertIsNone(opts["plain"]["restriction"])

	def test_every_other_restriction_holds(self):
		self.restriction(5, 5, stop_sell=1)
		self.restriction(9, 9, closed_to_arrival=1)
		self.restriction(13, 13, closed_to_departure=1)
		self.restriction(20, 20, max_nights=1)
		for label, first, nights, why in (("closed", 5, 1, "closed for sale"), ("arrival", 9, 1, "Arrivals are closed"),
		                                  ("departure", 12, 1, "Departures are closed"), ("maximum", 20, 2, "at most 1")):
			for call in (self.quote, self.book):
				with self.subTest(label, call=call.__name__), self.assertRaisesRegex(frappe.ValidationError, why):
					call(self.dbl, first=first, nights=nights, short_stay=1)

	# --- afterwards -------------------------------------------------------------

	def test_it_is_changed_later_without_the_minimum(self):
		name = self.book(first=0).name
		self.amend(name, 0, 2)
		self.amend(name, 0, 1)
		self.amend(name, 4, 5)
		api.move_reservation(name, self.triples[0], confirm_price=1)
		self.assertEqual(frappe.db.get_value("Reservation", name, "room_type"), self.trp)
		res = self.amend(name, 0, 2)
		self.assertEqual(res.short_stay, 1)
		api.check_in(name)
		self.amend(name, 0, 1)
		self.assertEqual(frappe.db.get_value("Reservation", name, "status"), "Checked In")

	def test_arriving_early_too(self):
		name = self.book(first=1).name
		api.check_in(name, early_arrival=1, confirm_price=1)
		self.assertEqual(frappe.db.get_value("Reservation", name, ["status", "nights"]), ("Checked In", 2))

	def test_the_dates_a_guest_asks_for_still_meet_the_minimum(self):
		res = self.book(first=12)
		frappe.db.set_value("Reservation", res.name, "source", "Website")
		self.assertEqual(assistant_changes._dates_preview(res.name, self.day[14], self.day[16], 0)[0], "unavailable")
		self.assertIsNone(assistant_changes._dates_preview(res.name, self.day[14], self.day[17], 0)[0])

	# --- the price --------------------------------------------------------------

	def whole_triple(self, res, nights: int):
		self.assertEqual([flt(r.rate) for r in res.night_rates], [130] * nights)

	def test_the_price_shown_is_the_price_saved(self):
		q = self.quote(self.trp, short_stay=1)
		self.assertEqual((q["room_total"], q["priced_guests"]), (130, 3))
		opts = rates.rate_options(PROP, self.trp, self.day[5], self.day[6], adults=2, short_stay=1)
		self.assertEqual((opts["plain"]["room_total"], [n["rate"] for n in opts["nights"]]), (130, [130]))
		res = self.book(self.trp, adults=2)
		self.assertAlmostEqual(flt(res.amount_after_tax), q["amount_after_tax"], places=2)
		self.whole_triple(res, 1)
		self.whole_triple(self.amend(res.name, 5, 7), 2)

	def test_also_when_only_the_double_has_the_minimum(self):
		frappe.db.set_value("Season", self.high.name, "room_type", self.dbl)
		q = self.quote(self.trp, short_stay=1)
		self.assertEqual((q["room_total"], q["minimum_nights"]), (130, 1))
		res = self.book(self.trp, adults=2)
		self.assertAlmostEqual(flt(res.amount_after_tax), q["amount_after_tax"], places=2)
		self.whole_triple(self.amend(res.name, 5, 7), 2)

	def test_a_site_booking_is_shown_at_the_price_it_is_saved(self):
		# keyed in from the site's email without its total: priced for the two who come, a double free or not
		q = self.quote(self.trp, short_stay=1, booked_via="Booking.com")
		opts = rates.rate_options(PROP, self.trp, self.day[5], self.day[6], short_stay=1, booked_via="Booking.com")
		res = self.book(self.trp, booked_via="Booking.com", ota_ref="UT-SHORT-1")
		self.assertEqual((res.source, res.short_stay), ("OTA", 0))
		self.assertEqual((q["room_total"], opts["plain"]["room_total"], [n["rate"] for n in opts["nights"]]),
		                 (100, 100, [100]))
		self.assertAlmostEqual(flt(res.amount_after_tax), q["amount_after_tax"], places=2)

	def test_a_booking_made_before_keeps_its_key_and_its_total(self):
		res = self.book(self.trp, nights=3, short_stay=0, adults=2)
		key, total = res.rate_lock_key, res.amount_after_tax
		self.assertNotIn("short_stay", res.quote_inputs())
		frappe.db.set_value("Room Type", self.trp, "base_price", 500)
		res.reload()
		res.special_requests = "Quiet room"
		res.save(ignore_permissions=True)
		self.assertEqual((res.rate_lock_key, res.amount_after_tax), (key, total))
