"""82C: una habitación de un grupo paga en Caja Mayor justo lo que le faltaba y después pasa a ser para una persona más. Debe
la diferencia, y nada de lo que ya pagó se le vuelve a pedir (`saldo._priced_then`)."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from kamra import api, party_change

from kamra_uy.caja import api as caja
from kamra_uy.caja.tests import test_dinero_73d as d73


class TestCambioPersonas(d73.TestDinero73D):
	def test_one_more_guest_after_paying_what_was_missing_owes_only_the_difference(self):
		frappe.db.set_value("Room Type", self.rt, {"adults_capacity": 3, "max_total_occupants": 3, "base_occupancy": 2,
		                                           "extra_adult_price": 50})
		frappe.clear_document_cache("Room Type", self.rt)
		a, b = self.rooms_of(2)
		api.record_advance(a, 50, "Cash", reference="UT 82C")
		self.in_the_book(a, 150.0)  # lo que le faltaba de sus 200, sin decir si los 50 van dentro
		self.in_the_book(b, 200.0)
		self.assertEqual([self.dues(a), self.dues(b)], [[0.0] * 3] * 2)
		seen = party_change.party_preview(a, 3)
		self.assertEqual((seen["current_amount"], seen["new_amount"]), (200.0, 300.0))
		with patch.object(frappe, "in_test", False):  # en las pruebas, Frappe no guarda el registro de cambios
			party_change.change_party(a, 3, expected_total=seen["new_amount"])
		self.assertEqual(caja.paid_before(a, "150", "USD")["includes"], "No")  # reabierta la hoja, los 50 siguen aparte
		self.assertEqual([round(x + y, 2) for x, y in zip(self.dues(a), self.dues(b), strict=True)], [100.0] * 3)
		self.enter(a, b)
		self.until(2)
		self.assertEqual(self.leaves_paid(a)[0] + self.leaves_paid(b)[0], 100.0)


def load_tests(_loader, _tests, _pattern):
	"""Solo la de aquí: las que hereda ya corren en su módulo."""
	import unittest
	return unittest.TestSuite([TestCambioPersonas(
		"test_one_more_guest_after_paying_what_was_missing_owes_only_the_difference")])
