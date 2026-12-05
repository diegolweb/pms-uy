"""HR-426 (D-426-3): recepción devuelve efectivo sin tope, como hasta la 2.8.2. Kamra 2.8.6 pediría un supervisor por
encima de 5000 (`kamra.api._check_cash_refund_limit`); el valor por defecto del sitio es 0 (hooks.py,
kamra_setting_defaults) y el parche sin_tope_efectivo pone a 0 lo que ya estaba guardado."""

from __future__ import annotations

import json

import frappe
from kamra import api
from kamra.cashier import ensure_cashier
from kamra.settings import clear_cache, get_setting
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property

from kamra_uy.patches.v1_0 import sin_tope_efectivo

PROP = "UT Sin Tope UY"
DESK = "ut-sin-tope-recepcion@example.test"


class TestSinTopeEfectivo(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD")
		ensure_user(DESK, ["Front Desk"])
		frappe.db.delete("Property Setting", {"property": PROP, "setting_key": "max_cash_refund"})
		frappe.db.delete("Cashier", {"property": PROP})
		clear_cache(PROP)

	def refund_check(self, amount: float) -> None:
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- recepción devuelve; tearDown vuelve a Administrator
		try:
			api._check_cash_refund_limit(PROP, amount, None, None)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta del test

	def test_sin_nada_guardado_no_hay_tope(self):
		self.assertEqual(get_setting(PROP, "max_cash_refund"), 0)
		cashier = ensure_cashier(PROP, DESK)
		self.assertEqual(frappe.db.get_value("Cashier", cashier, "max_cash_refund"), 0)
		self.refund_check(6000)  # sin supervisor

	def test_el_parche_quita_el_tope_que_ya_estaba_guardado(self):
		frappe.get_doc({"doctype": "Property Setting", "property": PROP, "setting_key": "max_cash_refund",
		                "value": json.dumps(5000)}).insert(ignore_permissions=True)
		clear_cache(PROP)
		cashier = ensure_cashier(PROP, DESK)
		frappe.db.set_value("Cashier", cashier, "max_cash_refund", 5000)
		with self.assertRaises(frappe.PermissionError):  # la trampa de la 2.8.6: recepción pediría un supervisor
			self.refund_check(6000)
		sin_tope_efectivo.execute()
		self.assertEqual(frappe.db.get_value("Cashier", cashier, "max_cash_refund"), 0)
		self.assertEqual(get_setting(PROP, "max_cash_refund"), 0)
		self.refund_check(6000)
		sin_tope_efectivo.execute()  # idempotente
