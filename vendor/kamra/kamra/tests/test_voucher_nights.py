"""The bill always charges what the booking says, voucher included.

The voucher goes on the bill with each night, at that night's tax, so a longer
or shorter stay, another price or another total leaves the booking and the bill
at the same figure up to the check-out. New dates keep the nights already sold
at their price, and a guest in house can leave before any minimum stay."""

from __future__ import annotations

import frappe

from kamra import api, ledger
from kamra import folio as folio_mod
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	charges,
	d,
	guest_folio,
	make_property,
	make_room,
	make_room_type,
)
from kamra.tests.test_stay_total import set_total

PROP = "UT Voucher Nights"


class TestVoucherNights(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin")
		make_property(PROP, business_date=TODAY, free_cancel_days=3650, cancellation_fee="Full Stay",
		              whole_price_follows_dates=1)
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		self.room = make_room(PROP, self.rt, "101")
		self.guests = 0

	def voucher(self, kind="Percent", value=10, **fields) -> str:
		code = "VN" + frappe.generate_hash(length=6).upper()
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": code,
		                "discount_type": kind, "value": value, "min_nights": 1, "max_uses": 0,
		                **fields}).insert(ignore_permissions=True)
		return code

	def book(self, check_in=0, nights=3, **kw) -> str:
		self.guests += 1
		return api.create_booking(
			PROP, self.rt, d(check_in), d(check_in + nights), f"UT Voucher Guest {self.guests}",
			phone=f"+91 90000 8{self.guests:04d}", **kw)["reservation"]

	def res(self, name):
		return frappe.get_doc("Reservation", name)

	def price(self, value):
		frappe.db.set_value("Room Type", self.rt, "base_price", value)
		self.addCleanup(frappe.clear_document_cache, "Room Type", self.rt)
		frappe.clear_document_cache("Room Type", self.rt)

	def net(self, name) -> float:
		"""The booking's total before its tax: the figures below are easier to read."""
		return round(float(self.res(name).amount_before_tax), 2)

	def dates(self, name, check_in, check_out) -> float:
		shown = api.amend_stay_preview(name, d(check_in), d(check_out))["new_amount"]
		api.amend_stay(name, d(check_in), d(check_out), confirm_price=1)
		self.assertAlmostEqual(float(self.res(name).amount_after_tax), shown, places=2)
		return self.net(name)

	def old_folio(self, name) -> None:
		"""The folio as it was opened before: one line for the whole stay."""
		res = self.res(name)
		folio = frappe.get_doc("Folio", folio_mod.open_folio(res))
		folio.append("charges", {
			"posting_date": TODAY, "charge_type": "Discount", "description": folio_mod.VOUCHER_LINE, "qty": 1,
			"rate": -float(res.discount_amount), "amount": -float(res.discount_amount),
			"gst_rate": folio_mod._room_gst(res), "auto_posted": 1})
		folio_mod.save_folios({folio.name: folio})

	def checks_out_even(self, name) -> None:
		"""The guest who paid the booking's total leaves with nothing owed."""
		total = round(float(self.res(name).amount_after_tax), 2)
		self.assertEqual(api.stay_account(name)["total"], total)
		folio_mod.post_remaining_nights(self.res(name))
		folio = frappe.get_doc("Folio", guest_folio(name))
		folio_mod._recalculate(folio)
		self.assertLess(abs(float(folio.grand_total) - total), 0.01)

	def test_the_bill_follows_the_booking_through_longer_and_shorter_stays(self):
		number = 200
		for old in (False, True):
			for kind, value, longer, shorter in (("Percent", 10, 4500.0, 1800.0), ("Amount", 300, 4700.0, 1700.0)):
				with self.subTest(kind=kind, old=old):
					number += 1
					name = self.book(voucher_code=self.voucher(kind, value))
					if old:
						self.old_folio(name)
					api.check_in(name, room=make_room(PROP, self.rt, str(number)))
					folio_mod.post_room_night(self.res(name), d(0))
					self.assertEqual(self.dates(name, 0, 5), longer)
					folio_mod.post_room_night(self.res(name), d(1))
					self.assertEqual(self.dates(name, 0, 2), shorter)
					self.checks_out_even(name)

	def test_new_dates_keep_the_nights_sold_at_their_price(self):
		for code, longer, shorter in ((None, 4500.0, 2000.0), (self.voucher(), 4050.0, 1800.0)):
			with self.subTest(voucher=bool(code)):
				self.price(1000)
				name = self.book(10, voucher_code=code)
				self.price(1500)
				self.assertEqual(self.dates(name, 10, 14), longer)  # 3 x 1000 + 1500
				self.assertEqual(self.dates(name, 10, 12), shorter)
				self.checks_out_even(name)
				api.cancel_reservation(name, waive_fee=1)

	def test_a_total_set_by_hand_follows_the_dates_with_its_voucher(self):
		name = self.book(10, 10, voucher_code=self.voucher())
		folio_mod.open_folio(self.res(name))
		total = round(float(self.res(name).amount_after_tax) * 0.9, 0)
		set_total(name, total)
		self.assertEqual(float(self.res(name).amount_after_tax), total)
		self.dates(name, 10, 18)
		self.assertAlmostEqual(float(self.res(name).amount_after_tax), total * 0.8, delta=0.02)
		self.dates(name, 10, 20)  # back to what it was
		self.assertAlmostEqual(float(self.res(name).amount_after_tax), total, delta=0.02)
		before = self.net(name)
		self.assertAlmostEqual(self.dates(name, 10, 22), before + 1800, delta=0.02)
		self.checks_out_even(name)

	def test_a_guest_in_house_leaves_before_the_minimum_stay(self):
		code = self.voucher(min_nights=3)
		name = self.book(0, 5, voucher_code=code)
		later = self.book(20, 5)
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT High", "start_date": d(0),
		                "end_date": d(40), "adjustment_type": "Percent", "adjustment_value": 0,
		                "minimum_nights": 5}).insert(ignore_permissions=True)
		frappe.db.set_value("Property", PROP, "minimum_nights", 2)
		frappe.clear_document_cache("Property", PROP)
		api.check_in(name, room=self.room)
		folio_mod.post_room_night(self.res(name), d(0))
		self.assertEqual(self.dates(name, 0, 1), 900.0)
		self.res(name).save(ignore_permissions=True)  # and nothing refuses it afterwards
		self.checks_out_even(name)
		# what is still to be sold keeps its minimum
		with self.assertRaisesRegex(frappe.ValidationError, "at least"):
			api.amend_stay(later, d(20), d(22), confirm_price=1)

	def test_nights_billed_in_advance_do_not_stay_next_to_the_cancellation_fee(self):
		for waive in (0, 1):
			with self.subTest(waive=waive):
				name = self.book(10, voucher_code=self.voucher())
				total = round(float(self.res(name).amount_after_tax), 2)
				api.record_advance(name, total)
				self.assertEqual(len(ledger.force_advance_bill(name)["nights_posted"]), 3)
				self.assertEqual(api.stay_due(name), 0.0)
				api.cancel_reservation(name, waive_fee=waive)
				billed, balance = frappe.db.get_value("Folio", guest_folio(name), ["grand_total", "balance"])
				fee = 0.0 if waive else total
				self.assertEqual((round(float(billed), 2), round(float(balance), 2)), (fee, round(fee - total, 2)))

	def test_each_night_has_one_voucher_line(self):
		name = self.book(voucher_code=self.voucher())
		self.assertFalse(charges(name, "Discount"))
		folio_mod.post_room_night(self.res(name), d(0))
		folio_mod.post_room_night(self.res(name), d(0))
		folio_mod.post_remaining_nights(self.res(name))
		self.assertEqual([float(c.amount) for c in charges(name, "Discount")], [-100.0] * 3)

	def test_a_bill_with_the_old_single_line_owes_the_same(self):
		name = self.book(10, voucher_code=self.voucher())
		self.old_folio(name)
		total = round(float(self.res(name).amount_after_tax), 2)
		self.assertEqual(api.stay_due(name), total)
		api.record_advance(name, total)
		self.assertEqual(api.stay_due(name), 0.0)
		api.amend_stay(name, d(10), d(14), confirm_price=1)
		self.assertEqual(api.stay_due(name), round(float(self.res(name).amount_after_tax) - total, 2))

	def test_the_reports_take_each_night_s_voucher_off_its_night(self):  # HR-452
		"""Four nights, the third dearer, 10% off: each is worth the same to the
		reports before it is posted, once it is and when the stay is over."""
		worth = [900.0, 900.0, 1800.0, 900.0]
		for old in (False, True):
			with self.subTest(old=old):
				name = self.book(nights=4, voucher_code=self.voucher())
				row = self.res(name).night_rates[2]
				frappe.db.set_value("Reservation Night Rate", row.name, "rate", 2000)
				frappe.db.set_value("Reservation", name, "discount_amount", 500)
				if old:
					self.old_folio(name)
				api.check_in(name, room=self.room)
				for i, value in enumerate(worth):
					rooms, revenue = folio_mod.nights_to_post(PROP, d(i))
					self.assertEqual((rooms, round(revenue, 2)), (1, value))
					folio_mod.post_room_night(self.res(name), d(i))
					off = folio_mod.vouchers_by_night(PROP, d(0), d(i))
					self.assertEqual([round(v, 2) for _day, v in sorted(off.items())],
					                 [-100.0, -100.0, -200.0, -100.0][:i + 1])
					self.assertEqual(folio_mod.nights_to_post(PROP, d(i)), (0, 0.0))
				frappe.db.set_value("Reservation", name, {"status": "Checked Out", "room": None})
				for folio in frappe.get_all("Folio", filters={"reservation": name}, pluck="name"):
					frappe.db.set_value("Folio", folio, "property", None)  # out of the next round's way
