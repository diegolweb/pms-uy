"""A booking keeps the terms it was sold on (kamra.sold_terms).

Marking a season non-refundable or raising the free cancellation days used to
reach the bookings already sold: cancelling one went from 0 to the whole stay.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, getdate, now_datetime, nowdate

from kamra import api, public_api, sold_terms
from kamra import assistant_changes as ac
from kamra import channel_payments as cp
from kamra.business_date import get_business_date
from kamra.night_audit import eod_mark_no_show, no_show_preview
from kamra.patches.v48 import keep_the_terms_each_booking_was_sold_on as patch
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

SOLD = {"free_cancel_days": 7, "cancellation_fee": "Full Stay", "no_show_charge": "Full Stay"}


def d(n: int) -> str:
	"""n days from today: the free window is counted from the real day."""
	return str(add_days(nowdate(), n))


class TestSoldTerms(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		make_property(PROP_A, **SOLD)
		self.rt = make_room_type(PROP_A, "SLD", base_price=1000)
		for n in range(1, 5):
			make_room(PROP_A, self.rt, f"S10{n}")

	def book(self, start: int = 20, nights: int = 2) -> str:
		return make_reservation(PROP_A, self.rt, d(start), d(start + nights)).name

	def fee(self, res: str) -> float:
		return api.cancellation_preview(res)["estimated_fee"]

	def non_refundable(self, start: int, end: int) -> str:
		return frappe.get_doc({
			"doctype": "Season", "property": PROP_A, "season_name": "Year end", "start_date": d(start),
			"end_date": d(end), "adjustment_type": "Percent", "adjustment_value": 0,
			"non_refundable": 1}).insert(ignore_permissions=True).name

	def version(self, doctype: str, name: str, field: str, old, new, when) -> None:
		v = frappe.get_doc({"doctype": "Version", "ref_doctype": doctype, "docname": name,
		                    "data": json.dumps({"changed": [[field, old, new]]})}).insert(ignore_permissions=True)
		frappe.db.set_value("Version", v.name, "creation", when, update_modified=False)

	def test_a_policy_changed_after_the_sale_is_for_new_bookings(self):
		by_days, by_season = self.book(), self.book()
		self.assertEqual((self.fee(by_days), self.fee(by_season)), (0, 0))

		make_property(PROP_A, free_cancel_days=30)
		self.non_refundable(15, 40)
		for res in (by_days, by_season):
			# a later save does not bring the new terms in
			frappe.get_doc("Reservation", res).save(ignore_permissions=True)
			self.assertEqual(self.fee(res), 0)
			self.assertEqual(api.cancellation_preview(res)["free_cancel_days"], 7)
		self.assertEqual(api.cancel_reservation(by_days)["fee"], 0)

		# the new ones are sold on the new terms, and said so
		new = self.book()
		preview = api.cancellation_preview(new)
		total = float(frappe.db.get_value("Reservation", new, "amount_after_tax"))
		self.assertTrue(preview["non_refundable"])
		self.assertAlmostEqual(preview["estimated_fee"], total, places=2)
		self.assertIn("non-refundable", ac._terms(frappe._dict(kind="cancel", property=PROP_A, reservation=new)))
		# the booking page, on the way to pay it
		self.assertEqual([public_api.booking_status(public_api.booking_status_token(r))["non_refundable"]
		                  for r in (new, by_season)], [True, False])
		self.assertIn("up to 7 days",
		              ac._terms(frappe._dict(kind="cancel", property=PROP_A, reservation=by_season)))

		# and lifting it gives nothing away on the ones sold without refund
		frappe.db.set_value("Season", {"property": PROP_A, "season_name": "Year end"}, "non_refundable", 0)
		self.assertAlmostEqual(self.fee(new), total, places=2)

	def test_not_arriving_costs_what_the_booking_was_sold_on(self):
		due = str(get_business_date(PROP_A))
		res = make_reservation(PROP_A, self.rt, due, str(add_days(due, 2))).name
		total = float(frappe.db.get_value("Reservation", res, "amount_after_tax"))
		make_property(PROP_A, no_show_charge="None")
		self.assertAlmostEqual(no_show_preview(res)["fee_total"], total, places=2)
		self.assertGreater(eod_mark_no_show(res)["fee_amount"], 0)

	def test_new_dates_move_the_deadline_with_the_days_it_was_sold_on(self):
		res = self.book(8)
		make_property(PROP_A, free_cancel_days=30)
		doc = frappe.get_doc("Reservation", res)
		doc.update({"check_in_date": d(7), "check_out_date": d(9)}).save(ignore_permissions=True)
		self.assertEqual(self.fee(res), 0)
		doc.update({"check_in_date": d(6), "check_out_date": d(8)}).save(ignore_permissions=True)
		self.assertGreater(self.fee(res), 0)
		# a platform's change that brings no penalty of its own: the same days
		cp.apply_to(doc, {"channel": "Booking.com", "payment_collect": "property"})
		doc.check_in_date = d(20)
		cp.apply_to(doc, {"channel": "Booking.com", "payment_collect": "property"})
		self.assertEqual(getdate(doc.ota_free_cancel_until), getdate(d(13)))

	def test_nobody_rewrites_them_and_a_quote_is_not_sold_yet(self):
		doc = frappe.get_doc("Reservation", self.book())
		sold = doc.sold_terms
		doc.sold_terms = json.dumps(dict(json.loads(sold), free_cancel_days=0))
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Reservation", doc.name, "sold_terms"), sold)

		quoted = make_reservation(PROP_A, self.rt, d(20), d(22), status="Quoted")
		make_property(PROP_A, free_cancel_days=3)
		quoted.status = "Confirmed"
		quoted.save(ignore_permissions=True)
		self.assertEqual(sold_terms.of(quoted)["free_cancel_days"], 3)

	def test_a_stay_past_its_free_days_is_told_before_paying_by_the_account_that_charges(self):
		make_property(PROP_A, booking_engine_enabled=1)

		def told(start):
			(row,) = public_api.search_stay(PROP_A, d(start), d(start + 2))
			res = self.book(start)
			status = public_api.booking_status(public_api.booking_status_token(res))["late_cancel_days"]
			self.assertEqual(row["quote"]["late_cancel_days"], status)
			return status, self.fee(res) > 0

		# the edge: 7 days left is still free, 6 is the whole stay, the arrival day too
		self.assertEqual([told(n) for n in (20, 7, 6, 0)], [(0, False), (0, False), (7, True), (7, True)])
		# another charge, non-refundable dates (they say it themselves) or tiers: not in these words
		make_property(PROP_A, cancellation_fee="First Night")
		self.assertEqual(told(6), (0, True))
		make_property(PROP_A, cancellation_fee="Full Stay")
		self.non_refundable(3, 5)
		self.assertEqual(told(4), (0, True))
		terms = sold_terms.build(SOLD, [{"days_before": 0, "charge_pct": 100.0, "label": None}])
		self.assertEqual(sold_terms.late_cancel_days(terms, d(1)), 0)
		self.assertEqual(sold_terms.late_cancel_days(sold_terms.build(SOLD, []), d(-1)), 0)

	def test_the_day_of_the_sale_is_kept(self):
		quoted = make_reservation(PROP_A, self.rt, d(5), d(7), status="Quoted")
		kept = dict(sold_terms.kept(quoted), sold_on=d(-10))
		frappe.db.set_value("Reservation", quoted.name, {"sold_terms": json.dumps(kept), "creation": d(-10)})
		quoted = frappe.get_doc("Reservation", quoted.name)
		self.assertEqual(sold_terms.sold_on(quoted), getdate(d(-10)))
		quoted.status = "Confirmed"
		quoted.save(ignore_permissions=True)
		self.assertEqual(sold_terms.sold_on(quoted), getdate(nowdate()))
		# one sold before the day was kept: the day it was made
		quoted.sold_terms = json.dumps(sold_terms.build(SOLD, []))
		self.assertEqual(sold_terms.sold_on(quoted), getdate(d(-10)))

	def test_the_patch_reads_the_day_of_the_sale_from_the_history(self):
		now = now_datetime()
		day = lambda n: add_days(now, -n)  # noqa: E731
		before, between, after = self.book(), self.book(), self.book()
		for res, when in ((before, day(10)), (between, day(4)), (after, day(1))):
			frappe.db.set_value("Reservation", res, {"creation": when, "sold_terms": None}, update_modified=False)
		# 5 days until 5 days ago, 10 until 3 days ago, then 7
		self.version("Property", PROP_A, "free_cancel_days", 5, 10, day(5))
		self.version("Property", PROP_A, "free_cancel_days", 10, 7, day(3))
		season = self.non_refundable(15, 40)
		frappe.db.set_value("Season", season, "creation", day(2), update_modified=False)
		modified = frappe.db.get_value("Reservation", before, "modified")

		patch.execute()
		patch.execute()
		terms = {r: sold_terms.kept(frappe.get_doc("Reservation", r)) for r in (before, between, after)}
		self.assertEqual([terms[r]["free_cancel_days"] for r in (before, between, after)], [5, 10, 7])
		self.assertEqual([terms[r]["non_refundable"] for r in (before, between, after)], [False, False, True])
		self.assertEqual(terms[before]["cancellation_fee"], "Full Stay")
		self.assertEqual(frappe.db.get_value("Reservation", before, "modified"), modified)

		# tiers changed since: nobody knows what it was, so it is left alone
		self.assertIsNone(patch.policy_on(SOLD, [(now, {"added": [["cancellation_tiers", {}]]})], day(1)))
