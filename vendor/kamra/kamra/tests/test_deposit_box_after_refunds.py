"""The reservation's deposit box after payments and refunds of every kind: it
counts what the guest bill holds, refunds taken off - the money block, the
Today board and check-out's figure - so it never asks again for money that
was paid (a Payment the box missed, a refund it took off the advance)."""

from __future__ import annotations

import frappe

from kamra import api
from kamra import channel_payments as cp
from kamra.tests.audit_fixtures import (AuditTestCase, d, guest_folio, make_guest, make_property, make_reservation,
                                        make_room, make_room_type)

PROP = "UT Deposit Box"


class DepositBoxAfterRefundsTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP)
		self.rt = make_room_type(PROP, "DBX", base_price=475)
		self.room = make_room(PROP, self.rt, "DBX-1")

	def booked_paid_in_full(self):
		res = make_reservation(PROP, self.rt, d(20), d(22), room=self.room, guest=make_guest("UT Deposit Box"),
		                       auto_price=1)
		total = round(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), 2)
		# booked on the page, to be paid in full before arrival
		frappe.db.set_value("Reservation", res.name, {"source": "Website", "payment_policy": "Full",
		                                               "advance_due": total})
		return res, total

	def box(self, name):
		return api._deposit_state(frappe.get_doc("Reservation", name))

	def test_a_payment_and_refunds_against_both_leave_nothing_to_take(self):
		# as at the desk (HR-448d): part as the booking's payment, the rest in another way, too much, and the
		# change given back against each
		res, total = self.booked_paid_in_full()
		api.record_advance(res.name, total - 300, "Cash", reference="UT dollars")
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "Cash", 450)
		api.refund_folio_payment(folio, 100, "Cash", "change")
		api.refund_folio_payment(folio, 50, "Cash", "change")
		box = self.box(res.name)
		self.assertEqual((box["paid"], box["due"]), (total, 0.0))
		self.assertEqual(box["paid"], api._stay_balance(res.name)["paid"])
		self.assertIsNone(next((r for r in cp.to_collect(PROP)["rows"] if r["name"] == res.name), None))

	def test_what_is_still_missing_is_what_the_bill_lacks(self):
		res, total = self.booked_paid_in_full()
		api.record_advance(res.name, 200, "Cash", reference="UT")
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "Cash", 300)
		api.refund_folio_payment(folio, 100, "Cash", "change")
		box = self.box(res.name)
		self.assertEqual((box["paid"], box["due"]), (400.0, round(total - 400, 2)))

	def test_an_extra_paid_on_the_bill_does_not_secure_the_room(self):
		res, total = self.booked_paid_in_full()
		folio = guest_folio(res.name) if frappe.db.exists("Folio", {"reservation": res.name}) else None
		if not folio:
			from kamra.folio import open_folio
			folio = open_folio(frappe.get_doc("Reservation", res.name))
		api.add_folio_charge(folio, "Misc", "UT airport transfer", 40, posting_date=frappe.utils.nowdate())
		api.add_folio_payment(folio, "Cash", 40)
		box = self.box(res.name)
		self.assertEqual((box["paid"], box["due"]), (40.0, total))
