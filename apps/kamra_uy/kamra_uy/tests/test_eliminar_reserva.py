"""Eliminar una reserva (kamra.api.delete_reservation, HR-491): lo fiscal y la caja la retienen siempre.

Una reserva cancelada sin dinero se puede eliminar, pero no si un CFE, un recibo o un movimiento de Caja Mayor la nombra,
en cualquier estado: la ley los guarda y no pueden quedar huérfanos (FISCAL_DOCTYPES del paquete de Uruguay).
"""

from __future__ import annotations

import frappe
from frappe.utils import nowdate
from kamra import api
from kamra.tests.audit_fixtures import AuditTestCase, make_reservation, make_room, make_room_type

from kamra_uy.payments.tests.fixtures import PROP, make_uy_property


class EliminarReservaFiscalTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		for number in ("101", "102", "103", "104"):
			make_room(PROP, self.rt, number)

	def cancelada(self) -> str:
		res = make_reservation(PROP, self.rt, "2031-03-20", "2031-03-22", source="Website")
		frappe.db.set_value("Reservation", res.name, "status", "Cancelled", update_modified=False)
		return res.name

	def test_con_un_cfe_un_recibo_o_un_movimiento_de_caja_no_se_elimina(self):
		documentos = {
			"UY CFE": lambda n: {"kind": "Original", "status": "Not needed"},
			"UY Receipt": lambda n: {"number": 491},
			"UY Cash Movement": lambda n: {"movement_date": nowdate(), "amount": 100, "currency": "UYU",
			                               "description": "UT caja", "payment_method": "Efectivo"},
		}
		for tipo, campos in documentos.items():
			with self.subTest(tipo):
				nombre = self.cancelada()
				self.assertTrue(api.reservation_detail(nombre)["actions"]["can_delete"])
				doc = frappe.get_doc({"doctype": tipo, "property": PROP, "reservation": nombre, **campos(nombre)})
				doc.flags.ignore_validate = True
				doc.flags.ignore_links = True
				doc.insert(ignore_permissions=True)
				self.assertFalse(api.reservation_detail(nombre)["actions"]["can_delete"])
				with self.assertRaisesRegex(frappe.ValidationError, "invoice or a receipt|factura o un recibo"):
					api.delete_reservation(nombre)
				self.assertTrue(frappe.db.exists("Reservation", nombre))
				self.assertTrue(frappe.db.exists(tipo, doc.name))
