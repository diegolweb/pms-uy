"""A check-out typed with the wrong year is refused before any night is walked: it
used to price thousands of them and the server stopped answering everybody.

Runs with `bench run-tests --module kamra.tests.test_stay_length`.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, assistant_changes, crs, rates
from kamra.stay_length import MOST_NIGHTS
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type

PROP = "UT Stay Length"
TOO_LONG = f"cannot be longer than {MOST_NIGHTS} nights"


class TestStayLength(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, minimum_nights=1, maximum_nights=0)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2)
		make_room(PROP, self.dbl, "D1")
		self.first = str(add_days(nowdate(), 5))
		self.next = str(add_days(nowdate(), 6))

	@contextmanager
	def refused(self, what: str):
		"""Said in under a second, and with no night walked: walking one fails here."""
		def walked(*a, **kw):
			raise AssertionError(f"{what}: a night was walked")
		places = ("kamra.pricing.add_days", "kamra.rates.add_days", "kamra.rates.explain_night",
		          "kamra.siu.availability.add_days", "kamra.group_blocks.add_days")
		patches = [patch(p, walked) for p in places]
		started = time.monotonic()
		for p in patches:
			p.start()
		try:
			with self.subTest(what), self.assertRaisesRegex(frappe.ValidationError, TOO_LONG):
				yield
		finally:
			for p in patches:
				p.stop()
		self.assertLess(time.monotonic() - started, 1, what)

	def test_a_wrong_year_is_refused_before_walking_the_nights(self):
		booked = api.create_booking(PROP, self.dbl, self.first, self.next, "UT Long Guest", phone="+59899000303")
		res = booked["reservation"]
		block = [{"room_type": self.dbl, "rooms_blocked": 1}]
		rooms = [{"room_type": self.dbl, "count": 2}]
		group = api.create_group_with_rooming_list(PROP, "UT Group", self.next, str(add_days(self.next, 2)), block, [],
		                                           company=None)["group_booking"]
		far = str(add_days(self.first, MOST_NIGHTS + 1))
		for ci, co in ((self.first, far), (self.first, "9026-12-30"), (self.first, "122026-12-30"),
		               ("122026-12-28", "122026-12-30")):
			for what, ask in {
				"get_quote": lambda: api.get_quote(PROP, self.dbl, ci, co),
				"rate_options": lambda: rates.rate_options(PROP, self.dbl, ci, co),
				"available_rooms": lambda: api.available_rooms(PROP, self.dbl, ci, co),
				"rooms_to_sell": lambda: api.rooms_to_sell(PROP, ci, co),
				"inventory_availability": lambda: api.inventory_availability(PROP, ci, co),
				"movable_rooms": lambda: api.movable_rooms(res, ci, co),
				"amend_stay_preview": lambda: api.amend_stay_preview(res, ci, co),
				"amend_stay": lambda: api.amend_stay(res, ci, co, confirm_price=1),
				"group_price_preview": lambda: api.group_price_preview(PROP, ci, co, block),
				"create_group_booking": lambda: api.create_group_booking(PROP, "UT Long Group", ci, co, rooms, "UT Long Guest"),
				"create_group_with_rooming_list": lambda: api.create_group_with_rooming_list(
					PROP, "UT Long Group", ci, co, block, []),
				"group_amend_dates": lambda: api.group_amend_dates(group, ci, co, confirm_price=1),
				"create_booking": lambda: api.create_booking(PROP, self.dbl, ci, co, "UT Long Guest"),
				"create_group_block": lambda: api.create_group_block(PROP, "UT Long Group", ci, co, block),
				"crs_search": lambda: crs.crs_search(ci, co),
			}.items():
				with self.refused(f"{what} {ci} {co}"):
					ask()
		frappe.db.set_value("Reservation", res, "source", "Website")
		with patch("kamra.pricing.add_days", side_effect=AssertionError("a night was walked")):
			self.assertEqual(assistant_changes._dates_preview(res, self.first, far, 0), ("unavailable", None))

	def test_the_longest_stay_is_still_searched_and_an_old_longer_one_still_saved(self):
		self.assertEqual(len(api.available_rooms(PROP, self.dbl, self.first, str(add_days(self.first, MOST_NIGHTS)))), 1)
		name = api.create_booking(PROP, self.dbl, self.first, self.next, "UT Old Guest",
		                          phone="+59899000304")["reservation"]
		frappe.db.set_value("Reservation", name, "check_out_date", add_days(self.first, MOST_NIGHTS + 50))
		old = frappe.get_doc("Reservation", name)
		old._doc_before_save = frappe.get_doc("Reservation", name)
		old.validate_dates()  # its dates do not change: not measured

	def test_what_looks_further_than_a_stay_is_not_measured(self):
		"""The channels are sent 500 days, and a group saved with a wrong departure still
		lets the house sell and can be put right."""
		from kamra.siu.availability import capacity_by_night
		self.assertEqual(capacity_by_night(PROP, self.dbl, nowdate(), str(add_days(nowdate(), 500))), [1] * 500)
		make_room(PROP, self.dbl, "D2")
		block = [{"room_type": self.dbl, "rooms_blocked": 1}]
		group = api.create_group_with_rooming_list(PROP, "UT Old Group", self.first, str(add_days(self.first, 2)), block, [],
		                                           company=None)["group_booking"]
		frappe.db.set_value("Group Booking", group, {
			"status": "Confirmed", "cutoff_date": self.first, "check_out_date": add_days(self.first, MOST_NIGHTS + 50)})
		self.assertEqual(len(api.available_rooms(PROP, self.dbl, self.first, self.next)), 1)
		api.group_amend_dates(group, self.first, str(add_days(self.first, 2)), confirm_price=1)
		self.assertEqual(str(frappe.db.get_value("Group Booking", group, "check_out_date")), str(add_days(self.first, 2)))

	def test_a_platform_s_booking_comes_in_whatever_its_length(self):
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "UT Platform Guest"}).insert(ignore_permissions=True).name
		res = frappe.get_doc({
			"doctype": "Reservation", "property": PROP, "guest": guest, "room_type": self.dbl, "status": "Confirmed",
			"source": "OTA", "adults": 2, "auto_price": 0, "amount_after_tax": 4000, "check_in_date": self.first,
			"check_out_date": str(add_days(self.first, MOST_NIGHTS + 5))}).insert(ignore_permissions=True)
		res.check_out_date = str(add_days(self.first, MOST_NIGHTS + 6))
		res.save(ignore_permissions=True)
		self.assertEqual(res.nights, MOST_NIGHTS + 6)
		self.assertTrue(api.available_rooms(PROP, self.dbl, str(add_days(self.first, 500)), str(add_days(self.first, 501))))
