"""Waiving a cancellation fee is the manager's call (authz.FEE_WAIVER_ROLES).

The cancel panel's "Waive the fee (logged - manager's call)" used to be
ticked by anyone at the desk. cancel_reservation now refuses waive_fee from
a Front Desk user, who can still cancel with the fee; the hotel admin waives
it. cancellation_preview says which of the two the user is.

And a fee on the whole stay is the booking's total, to the cent: a booking
priced as a whole has no amount before tax (cancelling it late used to cost
nothing, HR-438), a voucher comes off once and every night brings its own tax
(HR-441). What is shown, the booking's cancellation_fee, the folio and what is
left to give back are one figure.
"""

from __future__ import annotations

import frappe

from kamra import api
from kamra import channel_manager as cm
from kamra.folio import fee_total, policy_fee
from kamra.night_audit import eod_mark_no_show, no_show_preview
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	d,
	ensure_user,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

DESK = "ut-waiver-desk@kamra.local"
MANAGER = "ut-waiver-manager@kamra.local"


class TestFeeWaiver(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		# a year of notice and a first-night fee: any cancel is inside the window
		make_property(PROP_A, free_cancel_days=3650, cancellation_fee="First Night")
		self.rt = make_room_type(PROP_A, "WVR", base_price=1000)
		make_room(PROP_A, self.rt, "W101")
		make_room(PROP_A, self.rt, "W102")
		ensure_user(DESK, ["Front Desk"])
		ensure_user(MANAGER, ["Hotel Admin"])

	def book(self, n: int) -> str:
		return api.create_booking(
			property=PROP_A, room_type=self.rt, check_in_date=d(10),
			check_out_date=d(12), guest_name=f"UT Waiver Guest {n}",
			phone=f"+91 90000 7{n:04d}")["reservation"]

	def test_only_the_manager_waives_the_fee(self):
		desk_res, manager_res = self.book(1), self.book(2)

		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- test fixture
		self.assertFalse(api.cancellation_preview(desk_res)["can_waive"])
		with self.assertRaises(frappe.PermissionError):
			api.cancel_reservation(desk_res, waive_fee=1)
		self.assertEqual(frappe.db.get_value("Reservation", desk_res, "status"), "Confirmed")
		# the desk still cancels, and the policy fee lands
		out = api.cancel_reservation(desk_res)
		self.assertGreater(out["fee"], 0)
		self.assertFalse(out["waived"])

		frappe.set_user(MANAGER)  # nosemgrep: frappe-setuser -- test fixture
		self.assertTrue(api.cancellation_preview(manager_res)["can_waive"])
		out = api.cancel_reservation(manager_res, waive_fee=1)
		self.assertEqual(out["fee"], 0)
		self.assertTrue(out["waived"])

	def test_the_whole_stay_of_a_whole_price_booking_is_its_total(self):
		make_property(PROP_A, free_cancel_days=3650, cancellation_fee="Full Stay")
		res = make_reservation(PROP_A, self.rt, d(10), d(14), auto_price=0, amount_after_tax=1810)
		cm.lock_channel_rates(res, 1810)
		res.save(ignore_permissions=True)
		self.assertEqual((res.amount_before_tax or 0, res.amount_after_tax), (0, 1810))
		self.assertEqual(fee_total(res, "", pct=50), 905.0)
		# the tax its nights carry is inside the total the platform sold
		self.cancels_for(res.name, 1810.0)
		[line] = [c for c in frappe.get_doc("Folio", guest_folio(res.name)).charges
		          if c.description == "Cancellation fee (Full Stay)"]
		self.assertEqual(float(line.gst_rate), float(res.night_rates[0].gst_rate))
		# one with its breakdown: the amount before tax, as always
		priced = frappe.get_doc("Reservation", self.book(3))
		self.assertGreater(priced.amount_before_tax, 0)
		self.assertAlmostEqual(policy_fee(priced, "Full Stay"), float(priced.amount_before_tax), places=2)

	# the whole stay costs the booking's total ------------------------------

	def cancels_for(self, res: str, fee: float, paid: float = 0.0, **kw):
		"""Cancel `res`: the screen, the booking, the folio and what is left to
		give back all say `fee`."""
		if not kw:
			self.assertEqual(api.cancellation_preview(res)["estimated_fee"], fee)
		self.assertEqual(api.cancel_reservation(res, **kw)["fee"], fee)
		self.assertEqual(float(frappe.db.get_value("Reservation", res, "cancellation_fee")), fee)
		folio = guest_folio(res)
		total, balance = frappe.db.get_value("Folio", folio, ["grand_total", "balance"]) if folio else (0, 0)
		self.assertEqual((round(float(total), 2), round(float(balance), 2)), (fee, round(fee - paid, 2)))

	def book_with_extras(self, n: int, check_in: str, nights: int = 2) -> tuple[str, float]:
		"""(a booking with a voucher and a cleaning fee, its total)."""
		make_property(PROP_A, free_cancel_days=3650, cancellation_fee="Full Stay",
		              no_show_charge="Full Stay", cleaning_fee=300)
		code = f"WAIVER{n}"
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP_A, "voucher_code": code,
		                "discount_type": "Percent", "value": 10}).insert(ignore_permissions=True)
		res = api.create_booking(
			property=PROP_A, room_type=self.rt, check_in_date=check_in,
			check_out_date=str(frappe.utils.add_days(check_in, nights)),
			guest_name=f"UT Waiver Guest {n}", phone=f"+91 90000 7{n:04d}",
			voucher_code=code)["reservation"]
		doc = frappe.get_doc("Reservation", res)
		self.assertGreater(float(doc.discount_amount), 0)
		return res, round(float(doc.amount_after_tax), 2)

	def test_a_voucher_and_a_cleaning_fee_count_once(self):
		res, total = self.book_with_extras(10, d(10))
		self.cancels_for(res, total)
		# paid beforehand: the folio was open with both lines on it
		for n, over in ((11, 0.0), (12, 50.0)):
			with self.subTest(over=over):
				res, total = self.book_with_extras(n, d(10))
				api.record_advance(res, total + over)
				self.cancels_for(res, total, paid=total + over)

	def test_a_waived_fee_gives_back_what_was_paid(self):
		res, total = self.book_with_extras(13, d(10))
		api.record_advance(res, total)
		self.cancels_for(res, 0.0, paid=total, waive_fee=1)

	def test_a_no_show_with_a_voucher_costs_the_total(self):
		res, total = self.book_with_extras(14, d(0))
		# the arrival is due on the open business day (undone with the test)
		frappe.db.set_value("Property", PROP_A, "business_date", d(0))
		api.record_advance(res, total + 50)
		shown = no_show_preview(res)
		self.assertEqual((shown["fee_total"], shown["credit_after"]), (total, 50.0))
		self.assertEqual(eod_mark_no_show(res)["credit"], 50.0)
		self.assertAlmostEqual(
			float(frappe.db.get_value("Folio", guest_folio(res), "grand_total")), total, places=2)
