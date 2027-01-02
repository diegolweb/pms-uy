"""HR-479: the amount the folio screen tells the desk to give back in another
currency (refund_fx_preview) is the amount the refund then records."""
from __future__ import annotations

import frappe

from kamra import api, cashier, ledger
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

# a rate with more decimals than the cents of the payment: dividing the home
# amount by it gives UYU 1,999.92 for a payment of UYU 2,000.00
RATE = 0.024371


class RefundPreviewTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY, currency="USD")
		frappe.db.delete("Exchange Rate", {"property": PROP_A})
		rt = make_room_type(PROP_A, "STD", base_price=100)
		res = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                       room=make_room(PROP_A, rt, "101"))
		self.folio = guest_folio(res.name)
		cashier.open_session(PROP_A, 500)
		ledger.upsert_exchange_rate(PROP_A, "UYU", RATE, RATE)
		owed = float(frappe.get_doc("Folio", self.folio).balance or 0)
		if owed > 0:
			api.add_folio_payment(self.folio, "Cash", owed)
		api.add_folio_payment(self.folio, "Cash", 2000, currency="UYU")
		self.pay = frappe.get_doc("Folio", self.folio).payments[-1]
		self.assertEqual((self.pay.currency, float(self.pay.fx_amount)), ("UYU", 2000.0))

	def refunded_fx(self, **kw) -> float:
		"""fx_amount of the lines one refund_folio_payment records."""
		before = {p.name for p in frappe.get_doc("Folio", self.folio).payments}
		api.refund_folio_payment(self.folio, reason="Overpaid", currency="UYU", **kw)
		rows = [p for p in frappe.get_doc("Folio", self.folio).payments if p.name not in before]
		self.assertTrue(rows)
		self.assertTrue(all(p.payment_kind == "Refund" and p.currency == "UYU" for p in rows))
		return round(sum(float(p.fx_amount) for p in rows), 2)

	def test_whole_payment_against_its_line(self):
		amount = float(self.pay.amount)
		shown = api.refund_fx_preview(self.folio, amount, "uyu", "Cash", payment_row=self.pay.name)
		self.assertEqual(shown, {"currency": "UYU", "fx_amount": 2000.0, "last_kept": False})
		self.assertEqual(self.refunded_fx(amount=amount, mode="Cash", payment_row=self.pay.name), -2000.0)

	def test_part_of_the_payment(self):
		shown = api.refund_fx_preview(self.folio, 10.0, "UYU", "Cash", payment_row=self.pay.name)
		self.assertGreater(shown["fx_amount"], 0)
		self.assertEqual(self.refunded_fx(amount=10.0, mode="Cash", payment_row=self.pay.name),
		                 -shown["fx_amount"])

	def test_without_a_payment_line(self):
		amount = float(self.pay.amount)
		shown = api.refund_fx_preview(self.folio, amount, "UYU", "Cash")
		self.assertEqual(shown["fx_amount"], 2000.0)
		self.assertEqual(self.refunded_fx(amount=amount, mode="Cash"), -shown["fx_amount"])
