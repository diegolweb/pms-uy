"""HR-483 (revisión, C1): el parche triple_precio_completo_con_doble_libre marca la casilla en un tipo con la forma de
D-HR-81 y encola el cambio a los canales de su propiedad (todo el horizonte, `both`), para que Booking no espere al
barrido nocturno; una segunda pasada no marca ni encola nada."""

from __future__ import annotations

import frappe
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room_type

from kamra_uy.patches.v1_0 import triple_precio_completo_con_doble_libre as parche

PROP = "UT Triple Precio Completo UY"


class TestTriplePrecioCompleto(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD")
		self.tipo = make_room_type(
			PROP, "UTTRP", base_price=100, base_occupancy=2, adults_capacity=3, children_capacity=2,
			max_total_occupants=3, extra_adult_price=30, child_price=30, children_within_base_occupancy=1,
			single_occupancy_price=0, full_price_while_smaller_free=0)
		self.conn = frappe.get_doc({
			"doctype": "Channel Manager Connection", "property": PROP, "provider": "Channex", "active": 1,
			"external_property_id": "cx-ut-hr483", "webhook_secret": "ut-hook", "ari_batch_seconds": 0,
		}).insert(ignore_permissions=True).name
		# lo que encolaron las altas de arriba no cuenta: solo lo que encola el parche
		frappe.db.delete("Channel ARI Outbox", {"connection": self.conn})
		frappe.local.kamra_ari_queued = set()

	def filas(self) -> list:
		return frappe.get_all("Channel ARI Outbox", filters={"connection": self.conn},
		                      fields=["kinds", "status", "reason", "full"])

	def test_marca_la_triple_y_avisa_a_booking_una_sola_vez(self):
		self.assertGreaterEqual(parche.execute(), 1)
		self.assertEqual(frappe.db.get_value("Room Type", self.tipo, "full_price_while_smaller_free"), 1)
		self.assertEqual([(f.kinds, f.status, f.reason) for f in self.filas()], [("both", "Pending", "HR-483")])
		# otra vez: nada que marcar, nada que encolar
		frappe.local.kamra_ari_queued = set()
		self.assertEqual(parche.execute(), 0)
		self.assertEqual(len(self.filas()), 1)
