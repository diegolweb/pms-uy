"""HR-479b (D-HR-32, solo alojamiento): un módulo apagado no acepta altas por la API. Recreación (apagada por el paquete
de Uruguay, `SERVICES_OFF`) y Banquetes («events», `MODULES_OFF`) rechazan, dentro de una petición, el alta de recepción
por su método y por `/api/resource` (`frappe.client.insert`); fuera de una petición (migraciones, parches) no se mira."""

import frappe
from frappe import client

from kamra import recreation
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user
from kamra.tests.test_service_accounts import _request
from kamra_uy.payments.tests.fixtures import make_uy_property

PROP = "UT UY Apagados"
RECEPCION = "ut-479-recepcion@example.com"


class ModulosApagados(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		frappe.db.set_value("Property", PROP, "enabled_modules", "")
		frappe.clear_document_cache("Property", PROP)
		self.recepcion = ensure_user(RECEPCION, ["Front Desk"])
		self.addCleanup(setattr, frappe.local, "request", None)

	def tearDown(self):
		frappe.local.request = None
		super().tearDown()

	def en_peticion(self, cmd: str) -> None:
		frappe.local.request = _request(f"/api/method/{cmd}", "POST")

	def clientes(self) -> int:
		return frappe.db.count("Recreation Customer", {"property": PROP})

	def apagado(self, fn, *args, **kwargs) -> None:
		with self.assertRaises(frappe.PermissionError) as caso:
			fn(*args, **kwargs)
		self.assertIn("turned off", str(caso.exception))

	def test_recreacion_apagada_no_acepta_altas_de_recepcion(self):
		antes = self.clientes()
		frappe.set_user(self.recepcion)  # nosemgrep: frappe-setuser -- el papel que se prueba
		self.en_peticion("kamra.recreation.register_customer")
		self.apagado(recreation.register_customer, property=PROP, full_name="UT Cliente Externo")
		self.en_peticion("frappe.client.insert")
		self.apagado(client.insert, {"doctype": "Recreation Customer", "property": PROP,
		                             "full_name": "UT Cliente Externo"})
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- contar lo que quedó
		self.assertEqual(self.clientes(), antes)

	def test_banquetes_apagados_rechazan_y_encendidos_aceptan(self):
		frappe.set_user(self.recepcion)  # nosemgrep: frappe-setuser -- el papel que se prueba
		self.en_peticion("frappe.client.insert")
		salon = {"doctype": "Venue", "property": PROP, "venue_name": "UT Salón 479"}
		self.apagado(client.insert, dict(salon))

		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- la propiedad elige sus módulos
		frappe.db.set_value("Property", PROP, "enabled_modules", "front-desk,admin,events")
		frappe.clear_document_cache("Property", PROP)
		frappe.set_user(self.recepcion)  # nosemgrep: frappe-setuser -- el papel que se prueba
		hecho = client.insert(dict(salon))
		self.assertEqual(hecho["venue_name"], "UT Salón 479")

	def test_fuera_de_una_peticion_no_se_mira(self):
		frappe.local.request = None
		antes = self.clientes()
		frappe.set_user(self.recepcion)  # nosemgrep: frappe-setuser -- el papel que se prueba
		recreation.register_customer(property=PROP, full_name="UT Cliente de Migración")
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- contar lo que quedó
		self.assertEqual(self.clientes(), antes + 1)
