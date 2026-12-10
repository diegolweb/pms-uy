"""HR-457 (D-HR-121): en el hotel, «bebé» es de 0 o 1 año; desde los 2, un niño es una persona más. Lo que eso hace con el
precio y la capacidad lo prueba kamra.tests.test_children_and_infants."""

from __future__ import annotations

import frappe
from kamra.pricing import party_by_age
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room_type

from kamra_uy.patches.v1_0.bebes_hasta_un_anio import execute

PROP = "UT Ninos UY"


class TestNinos(AuditTestCase):
	properties = (PROP,)

	def test_los_tipos_cargados_y_los_nuevos_cuentan_a_los_ninos_desde_los_dos_anios(self):
		make_property(PROP, country="Uruguay", currency="USD")
		viejo = make_room_type(PROP, "TPL", free_child_age=5)
		for _ in range(2):  # repetirlo no cambia nada
			execute()
			self.assertEqual(party_by_age(frappe.get_cached_doc("Room Type", viejo), 2, [0, 1, 2, 5]), (2, 2, 2))
		nuevo = make_room_type(PROP, "DBL")
		self.assertEqual(frappe.db.get_value("Room Type", nuevo, "free_child_age"), 1)
