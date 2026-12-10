"""Who may change what the hotel sells by.

The desk adds and corrects companies but not their rate, credit or billing
rules, and cannot write demand tiers or exchange rates, not even through the
REST API. The property's currency and name stay put while there are bookings."""

from __future__ import annotations

import frappe

from kamra import api, ledger, settings
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_reservation,
	make_room_type,
)

PROP = "UT Locked Hotel"
DESK = "ut.locks.desk@example.com"
TAX_ID = "211234560019"


class DeskCompaniesAndLocksTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, business_date=TODAY, currency="USD")
		self.rt = make_room_type(PROP, "STD", base_price=100)
		ensure_user(DESK, ["Front Desk"])

	def as_desk(self):
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the role under test

	def company(self, **fields):
		return frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Locks Company",
		                       "gstin": TAX_ID, **fields}).insert()

	def test_the_desk_adds_and_corrects_a_company(self):
		self.as_desk()
		doc = self.company()
		doc.contact_email = "facturas@example.com"
		doc.company_name = "UT Locks Company SA"
		doc.save()
		self.assertFalse(frappe.db.exists("Corporate Account", "UT Locks Company"))
		self.assertEqual(
			frappe.db.get_value("Corporate Account", "UT Locks Company SA", ["company_name", "contact_email", "gstin"]),
			("UT Locks Company SA", "facturas@example.com", TAX_ID))

	def test_the_desk_does_not_set_a_companys_terms(self):
		self.as_desk()
		with self.assertRaises(frappe.PermissionError):
			self.company(company_name="UT Locks Credit", credit_allowed=1)
		doc = self.company()
		with self.assertRaises(frappe.PermissionError):
			api.set_billing_rules(doc.name, [{"charge_type": "Room", "pay_by": "Company"}])
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Corporate Account", doc.name).update({"credit_allowed": 1}).save()
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("Corporate Account", doc.name)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to who may
		frappe.get_doc("Corporate Account", doc.name).update({"credit_allowed": 1}).save()
		# what Finance set does not stop the desk from correcting the rest
		self.as_desk()
		frappe.get_doc("Corporate Account", doc.name).update({"contact_name": "Ana"}).save()
		self.assertEqual(frappe.db.get_value("Corporate Account", doc.name, "credit_allowed"), 1)

	def test_the_desk_does_not_write_a_billing_rule_on_its_own(self):
		"""PUT and POST /api/resource/Company Billing Rule save the row, not its company."""
		doc = self.company(billing_rules=[{"charge_type": "Room", "pay_by": "Guest"}])
		row = doc.billing_rules[0].name
		new = {"doctype": "Company Billing Rule", "parent": doc.name, "parenttype": "Corporate Account",
		       "parentfield": "billing_rules", "charge_type": "Minibar", "pay_by": "Company"}
		self.as_desk()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Company Billing Rule", row).update({"pay_by": "Company"}).save()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(new).insert()
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to who may
		self.assertEqual(api.get_billing_rules(doc.name), [{"charge_type": "Room", "pay_by": "Guest"}])
		api.set_billing_rules(doc.name, [{"charge_type": "Room", "pay_by": "Company"}])
		self.assertEqual(api.get_billing_rules(doc.name), [{"charge_type": "Room", "pay_by": "Company"}])

	def test_the_desk_cannot_write_tiers_or_exchange_rates(self):
		rate = {"doctype": "Exchange Rate", "property": PROP, "currency": "UYU", "rate_date": TODAY,
		        "buy_rate": 0.025, "sell_rate": 0.026}
		tier = {"doctype": "Hurdle Rate", "property": PROP, "occupancy_from": 50, "premium_pct": 10}
		kept = [frappe.get_doc(x).insert(ignore_permissions=True) for x in (rate, tier)]
		self.as_desk()
		for row in (rate, tier):
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(row).insert()
		for doc, change in zip(kept, ({"buy_rate": 40.71}, {"premium_pct": 90}), strict=True):
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(doc.doctype, doc.name).update(change).save()
		with self.assertRaises(frappe.PermissionError):
			api.save_hurdle_rate(PROP, 50, 90)
		# and still reads what it converts a payment at
		self.assertEqual(ledger.list_exchange_rates(PROP)["rates"][0].buy_rate, 0.025)

	def test_currency_and_name_wait_for_the_bookings_to_end(self):
		res = make_reservation(PROP, self.rt, d(5), d(7), status="Confirmed")
		for change in ({"currency": "UYU"}, {"property_name": "UT Locked Hotel 2"}):
			with self.assertRaises(frappe.ValidationError):
				settings.save_settings(PROP, "general", change)
		frappe.clear_document_cache("Property", PROP)
		self.assertEqual(frappe.db.get_value("Property", PROP, "currency"), "USD")
		# anything else still saves
		settings.save_settings(PROP, "general", {"city": "Montevideo"})
		frappe.db.set_value("Reservation", res.name, "status", "Cancelled")
		settings.save_settings(PROP, "general", {"currency": "UYU"})
		self.assertEqual(frappe.db.get_value("Property", PROP, "currency"), "UYU")

	def test_a_rate_the_wrong_way_round_is_refused(self):
		frappe.get_doc({"doctype": "Exchange Rate", "property": PROP, "currency": "UYU", "rate_date": d(-1),
		                "buy_rate": 0.0246, "sell_rate": 0.0246, "market_rate": 0.0246,
		                "source": "Online"}).insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			ledger.upsert_exchange_rate(PROP, "UYU", 40.71, 40.71)
		self.assertEqual(ledger.upsert_exchange_rate(PROP, "UYU", 0.025, 0.024)["buy_rate"], 0.025)
