"""A season does what its form says: a percentage moves the price in force that
night, the form is told what will happen before saving, and no season can leave
a night without a price. The booking page, the desk, the calendar and the
channel manager all read the same number."""

from __future__ import annotations

import json
from decimal import Decimal

import frappe
from frappe.utils import add_days, getdate, nowdate

from kamra import api, channel_ari, pricing, public_api, rates, seasons
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, make_property, make_room


class SeasonPricesTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.double = self.room_type("UTSD", "UT Season Double", adults_capacity=2,
		                             max_total_occupants=2)
		self.triple = self.room_type("UTST", "UT Season Triple", adults_capacity=3,
		                             max_total_occupants=3, extra_adult_price=20, child_price=20)
		make_room(PROP_A, self.double, "UTS1")
		self.day = str(getdate(add_days(nowdate(), 40)))
		self.next = str(add_days(self.day, 1))
		self.last = str(add_days(self.day, 9))
		# the high season in force: 190, and 230 for three in the triple
		self.season("UT January", self.double, 190, priority=0)
		self.season("UT January", self.triple, 190, priority=0, extra_adult_price=40)

	def room_type(self, code, name, **kw):
		rt = frappe.get_doc({"doctype": "Room Type", "property": PROP_A, "room_type_code": code,
			"room_type_name": name, "base_occupancy": 2, "base_price": 90,
			"children_within_base_occupancy": 1, "single_occupancy_price": 0, **kw}).insert(
				ignore_permissions=True).name
		frappe.clear_document_cache("Room Type", rt)
		self.addCleanup(frappe.clear_document_cache, "Room Type", rt)
		return rt

	def season(self, name, room_type, value, kind="Absolute", **kw):
		return frappe.get_doc({"doctype": "Season", "property": PROP_A, "season_name": name,
			"room_type": room_type, "start_date": self.day, "end_date": self.last,
			"adjustment_type": kind, "adjustment_value": value, **kw}).insert(ignore_permissions=True)

	def night(self, room_type, adults=2, date=None, **kw):
		date = date or self.day
		return float(pricing.quote(PROP_A, room_type, date, str(add_days(date, 1)), adults=adults,
		                           **kw)["room_total"])

	def preview(self, **season):
		return seasons.season_preview(PROP_A, json.dumps(
			{"season_name": "UT New", "start_date": self.day, "end_date": self.day, **season}, default=str))

	# a percentage, over the price in force

	def test_a_percentage_moves_the_price_in_force_everywhere(self):
		self.season("UT Weekend", self.double, 20, "Percent", priority=5)
		self.season("UT Weekend", self.triple, 20, "Percent", priority=5)
		self.assertEqual([self.night(self.double), self.night(self.triple), self.night(self.triple, 3)],
		                 [228, 228, 276])
		calendar = {r["room_type"]: r["nights"][0]["rate"]
		            for r in rates.rate_calendar(PROP_A, self.day, 1, adults=3)["room_types"]}
		self.assertEqual(calendar[self.triple], 276)
		tape = api.availability_calendar(PROP_A, self.day, 1)
		rows = tape["room_types"] if isinstance(tape, dict) else tape
		double = next(r for r in rows if self.double in (r.get("room_type"), r.get("name")))
		cells = double.get("cells") or double.get("days") or double.get("dates")
		self.assertEqual(cells[0]["rate"], 228)
		web = next(r for r in public_api.search_stay(PROP_A, self.day, self.next, 2)
		           if r["room_type"] == self.double)
		self.assertEqual(web["quote"]["room_total"], 228)
		self.assertEqual([channel_ari._plan_night_rate(PROP_A, self.triple, None, self.day, adults=n)
		                  for n in (2, 3)], [Decimal("228.00"), Decimal("276.00")])

	def test_an_amount_and_a_second_percentage_go_over_what_they_find(self):
		self.season("UT Weekend", self.double, -10, "Amount", priority=5)
		self.assertEqual(self.night(self.double), 180)
		self.season("UT Concert", self.double, 50, "Percent", priority=6)
		self.assertEqual(self.night(self.double), 270)
		# a fixed price on top sets the night whatever lies beneath
		self.season("UT Fixed", self.double, 300, priority=7)
		self.assertEqual(self.night(self.double), 300)

	def test_without_a_season_under_it_a_percentage_moves_the_base_price(self):
		after = str(add_days(self.last, 3))
		self.season("UT Later", self.double, 20, "Percent", start_date=after, end_date=after)
		self.assertEqual(self.night(self.double, date=after), 108)

	# what cannot be saved

	def test_a_season_without_a_price_is_not_saved(self):
		for kind, value in (("Absolute", None), ("Percent", None), ("Absolute", 0), ("Absolute", -5),
		                    ("Percent", -100), ("Percent", -150), ("Amount", -190)):
			with self.subTest(kind=kind, value=value), self.assertRaises(frappe.ValidationError):
				self.season("UT Wrong", self.double, value, kind, priority=5)
		self.assertEqual(self.night(self.double), 190)

	def test_a_season_that_only_carries_rules_is_still_saved(self):
		self.season("UT Rules", self.double, 0, "Percent", priority=5, minimum_nights=3)
		self.assertEqual(self.night(self.double), 190)

	def test_the_dates_and_the_days_have_to_make_sense(self):
		with self.assertRaises(frappe.ValidationError):
			self.season("UT Back", self.double, 300, start_date=self.last, end_date=self.day)
		with self.assertRaises(frappe.ValidationError):
			self.season("UT Days", self.double, 300, days_of_week="vie, sáb")
		self.assertEqual(self.season("UT Days", self.double, 300, days_of_week="Saturday,fri").days_of_week,
		                 "fri, sat")

	def test_the_triple_needs_both_prices(self):
		with self.assertRaises(frappe.ValidationError):
			self.season("UT Triple", self.triple, 250, priority=5)
		with self.assertRaises(frappe.ValidationError):
			self.season("UT All", None, 250, priority=5)
		self.season("UT Triple", self.triple, 250, priority=5, extra_adult_price=40)
		self.assertEqual([self.night(self.triple), self.night(self.triple, 3),
		                  self.night(self.triple, 2, children=1)], [250, 290, 290])
		self.assertEqual([channel_ari._plan_night_rate(PROP_A, self.triple, None, self.day, adults=n)
		                  for n in (2, 3)], [Decimal("250.00"), Decimal("290.00")])

	def test_the_rate_an_agent_sets_keeps_what_the_third_person_pays(self):
		api.set_room_rate(PROP_A, self.triple, self.day, self.day, 250)
		self.assertEqual([self.night(self.triple), self.night(self.triple, 3)], [250, 290])

	def test_a_blank_priority_goes_over_the_season_it_overlaps(self):
		self.season("UT High", self.double, 250, priority=7)
		new = self.season("UT Newer", self.double, 300)
		self.assertEqual((new.priority, self.night(self.double)), (8, 300))

	def test_the_guardrails_hold_a_season(self):
		rail = frappe.get_doc({"doctype": "Rate Guardrail", "property": PROP_A, "room_type": self.double,
			"floor_price": 150, "ceiling_price": 240}).insert(ignore_permissions=True)
		for value in (149, 241):
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				self.season("UT Out", self.double, value, priority=5)
		self.season("UT In", self.double, 20, "Percent", priority=5)
		self.assertEqual(self.night(self.double), 228)
		rail.floor_price = 300
		self.assertRaises(frappe.ValidationError, rail.save, ignore_permissions=True)

	# a price set wrong some other way is never sold

	def test_a_night_at_zero_is_not_sold_by_the_web_or_the_desk(self):
		wrong = self.season("UT Wrong", self.double, 200, priority=5, end_date=self.day)
		wrong.db_set("adjustment_value", 0)
		frappe.clear_messages()
		leave = str(add_days(self.day, 2))  # one night at 0, the other at 190
		web = next(r for r in public_api.search_stay(PROP_A, self.day, leave, 2)
		           if r["room_type"] == self.double)
		self.assertEqual((web["available"], web["quote"]), (False, None))
		self.assertFalse([m for m in frappe.local.message_log if "Seasons" in str(m)])
		with self.assertRaises(pricing.NightWithoutPrice):
			api.get_quote(PROP_A, self.double, self.day, leave)
		with self.assertRaises(pricing.NightWithoutPrice):
			api.create_booking(PROP_A, self.double, self.day, leave, "UT Zero", phone="+59899000001")
		self.assertIsNone(channel_ari._plan_night_rate(PROP_A, self.double, None, self.day))
		# a booking a platform already sold still comes in
		self.assertEqual(pricing.quote(PROP_A, self.double, self.day, leave, require_price=False)["room_total"], 190)

	def test_a_full_voucher_still_gives_a_free_stay(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP_A, "voucher_code": "UTFREE",
			"discount_type": "Percent", "value": 100}).insert(ignore_permissions=True)
		web = next(r for r in public_api.search_stay(PROP_A, self.day, self.next, 2, voucher_code="UTFREE")
		           if r["room_type"] == self.double)
		self.assertEqual((web["available"], web["quote"]["amount_after_tax"]), (True, 0))

	# what the form shows before saving

	def test_the_preview_says_each_price_before_and_after(self):
		out = self.preview(room_type=self.triple, adjustment_type="Percent", adjustment_value=20)
		self.assertEqual((out["problem"], out["priority"]), (None, 1))
		room = out["rooms"][0]
		self.assertEqual((room["covered"], room["changed"]), (1, 1))
		self.assertEqual(room["examples"][0]["prices"], [{"adults": 2, "before": 190, "after": 228},
		                                                 {"adults": 3, "before": 230, "after": 276}])
		self.assertEqual(self.night(self.triple), 190)  # nothing was saved
		saved = self.season("UT Saved", self.triple, 20, "Percent", end_date=self.day)
		self.assertEqual([self.night(self.triple), self.night(self.triple, 3)], [228, 276])
		# and what taking it away does
		gone = self.preview(name=saved.name, disabled=1)["rooms"][0]
		self.assertEqual(gone["examples"][0]["prices"][1], {"adults": 3, "before": 276, "after": 230})

	def test_the_preview_says_which_season_covers_it(self):
		out = self.preview(room_type=None, adjustment_type="Percent", adjustment_value=20, priority=100)
		room = next(r for r in out["rooms"] if r["room_type"] == self.double)
		self.assertEqual((room["covered"], room["acts"], room["changed"]), (1, 0, 0))
		self.assertEqual([(c["season"], c["from"], c["to"]) for c in room["covered_by"]],
		                 [("UT January", self.day, self.day)])

	def test_the_preview_says_why_it_cannot_be_saved(self):
		told = len(frappe.local.message_log)
		self.assertTrue(self.preview(room_type=self.double, adjustment_type="Absolute")["problem"])
		bad = self.preview(room_type=self.double, adjustment_type="Percent", adjustment_value=-150)
		self.assertTrue(bad["problem"])
		self.assertEqual(bad["rooms"][0]["examples"][0]["prices"][0]["after"], -95)
		self.assertEqual(len(frappe.local.message_log), told)  # the form says it, not a pop-up

	# the calendar and the restrictions screen

	def test_the_calendar_shows_the_price_of_two_and_of_three(self):
		row = next(r for r in rates.rate_calendar(PROP_A, self.day, 1)["room_types"]
		           if r["room_type"] == self.triple)
		self.assertEqual((row["nights"][0]["rate"], row["nights"][0]["others"], row["base_others"]),
		                 (190, [{"adults": 3, "rate": 230}], [110]))

	def test_both_kinds_of_restriction_are_listed_and_marked(self):
		frappe.get_doc({"doctype": "Rate Restriction", "property": PROP_A, "restriction_name": "UT Closed",
			"start_date": self.day, "end_date": self.day, "stop_sell": 1}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Restriction", "property": PROP_A, "date_from": self.day,
			"date_to": self.day, "min_stay_through": 4, "note": "UT Long"}).insert(ignore_permissions=True)
		self.season("UT Minimum", self.double, 0, "Percent", minimum_nights=3)
		from kamra.channel_restrictions import list_restrictions
		listed = {r["note"]: (r.get("kind"), r["stop_sell"], r["min_stay_through"])
		          for r in list_restrictions(PROP_A, self.day, self.day)}
		self.assertEqual(listed, {"UT Closed": ("rate", 1, 0), "UT Long": (None, 0, 4)})
		night = next(r for r in rates.rate_calendar(PROP_A, self.day, 1)["room_types"]
		             if r["room_type"] == self.double)["nights"][0]
		self.assertEqual({r["name"]: (r["stop_sell"], r["min_nights"]) for r in night["restrictions"]},
		                 {"UT Closed": (True, 0), "UT Long": (False, 4), "UT Minimum": (False, 3)})

	def test_the_bell_says_when_nights_on_sale_have_no_season(self):
		def told():
			return frappe.get_all("Kamra Notification", filters={"property": PROP_A, "route": "/seasons"},
			                      pluck="subject")
		seasons.warn_missing_seasons()
		self.assertEqual(len(told()), 1)
		self.assertIn(getdate(nowdate()).strftime("%d/%m/%Y"), told()[0])
		self.season("UT Always", None, 100, extra_adult_price=20, start_date=nowdate(),
		            end_date=add_days(nowdate(), 800))
		seasons.warn_missing_seasons()
		self.assertEqual(len(told()), 1)
