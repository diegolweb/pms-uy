"""The vouchers the booking form lists are the ones a booking made today can use."""

from __future__ import annotations

import frappe
from frappe.utils import add_days, nowdate

from kamra.api import booking_options
from kamra.pricing import validate_voucher
from kamra.tests.audit_fixtures import PROP_A, PROP_B, AuditTestCase, ensure_user, make_property

DESK = "ut.new.booking.desk@test.local"


class TestTheVouchersOfTheForm(AuditTestCase):
	properties = (PROP_A, PROP_B)

	def test_only_the_ones_a_booking_made_today_can_use(self):
		ensure_user(DESK, ["Front Desk", "Housekeeping"])
		for p in (PROP_A, PROP_B):
			make_property(p)
		today, past, future = nowdate(), str(add_days(nowdate(), -1)), str(add_days(nowdate(), 1))
		for code, prop, more in (
			("UTOK", PROP_A, {"valid_from": today, "valid_to": today, "max_uses": 2, "times_used": 1}),
			("UTLONG", PROP_A, {"min_nights": 4, "discount_type": "Amount", "value": 200}),
			("UTPAST", PROP_A, {"valid_to": past}), ("UTFUTURE", PROP_A, {"valid_from": future}),
			("UTUSED", PROP_A, {"max_uses": 1, "times_used": 1}), ("UTOFF", PROP_A, {"disabled": 1}),
			("UTOTHER", PROP_B, {}),
		):
			frappe.get_doc({"doctype": "Discount Voucher", "property": prop, "voucher_code": code,
			                "discount_type": "Percent", "value": 10, **more}).insert(ignore_permissions=True)
			if more.get("times_used"):
				frappe.db.set_value("Discount Voucher", {"property": prop, "voucher_code": code}, "times_used", more["times_used"])
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the role under test
		listed = booking_options(PROP_A)["vouchers"]
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture's user
		self.assertEqual(listed, [
			{"code": "UTLONG", "discount_type": "Amount", "value": 200.0, "min_nights": 4},
			{"code": "UTOK", "discount_type": "Percent", "value": 10.0, "min_nights": 1}])
		# the list and the check of a code are one rule
		for code in ("UTPAST", "UTFUTURE", "UTUSED", "UTOFF", "UTOTHER"):
			with self.subTest(code), self.assertRaises(frappe.ValidationError):
				validate_voucher(PROP_A, code, 9)
		validate_voucher(PROP_A, "UTOK", 1)
