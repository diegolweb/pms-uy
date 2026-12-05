"""El perfil de una reserva de la web con el teléfono y el nombre de uno que ya está en Kamra (HR-426, kamra_uy/booking/
perfil.py): con otro correo, perfil NUEVO con el escrito y el viejo intacto; con el mismo correo, el mismo perfil; y un
teléfono de la lista negra sigue recibiendo el rechazo de Kamra, escriba el correo que escriba."""

from __future__ import annotations

import uuid
from datetime import timedelta

import frappe
from frappe.utils import getdate, nowdate
from kamra.tests.audit_fixtures import AuditTestCase, make_guest, make_property, make_room, make_room_type

from kamra_uy.booking import residence

PROP = "UT Perfil Web UY"


class TestPerfilWeb(AuditTestCase):
	properties = (PROP,)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              booking_engine_enabled=1, booking_mode="Instant", booking_payment_mode="Full online",
		              hold_minutes=30, advance_percent=0, registration_fee=0, cleaning_fee=0, booking_language="")
		self.rt = make_room_type(PROP, "PWB", base_price=100, adults_capacity=2)
		for n in ("P101", "P102", "P103"):
			make_room(PROP, self.rt, n)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()
		self.phone = f"+5989965{uuid.uuid4().int % 10000:04d}"
		self.old = make_guest("UT Vuelve", last_name="Directo", phone=self.phone, email="viejo@example.test")

	def book(self, email: str, days: int = 10) -> str:
		start = getdate(nowdate()) + timedelta(days=days)
		out = residence.book(property=PROP, room_type=self.rt, check_in_date=str(start),
		                     check_out_date=str(start + timedelta(days=2)), guest_name="UT Vuelve Directo",
		                     phone=self.phone, email=email, adults=2, uy_resident="0")
		return frappe.db.get_value("Reservation", out["reservation"], "guest")

	def test_otro_correo_va_a_un_perfil_nuevo_y_el_viejo_no_cambia(self):
		guest = self.book("nuevo@example.test")
		self.assertNotEqual(guest, self.old)
		self.assertEqual(frappe.db.get_value("Guest", guest, ["full_name", "email"]),
		                 ("UT Vuelve Directo", "nuevo@example.test"))
		self.assertEqual(frappe.db.get_value("Guest", self.old, "email"), "viejo@example.test")
		# la siguiente con ese correo vuelve al perfil nuevo, no crea otro
		self.assertEqual(self.book("Nuevo@Example.test", days=20), guest)

	def test_el_mismo_correo_reutiliza_el_perfil(self):
		self.assertEqual(self.book("VIEJO@example.test"), self.old)
		self.assertEqual(frappe.db.get_value("Guest", self.old, "email"), "viejo@example.test")

	def test_un_telefono_de_la_lista_negra_sigue_rechazado(self):
		frappe.db.set_value("Guest", self.old, {"blacklisted": 1, "blacklist_reason": "UT"})
		guests = frappe.db.count("Guest", {"phone": self.phone})
		with self.assertRaises(frappe.ValidationError):
			self.book("otro@example.test")
		self.assertEqual(frappe.db.count("Guest", {"phone": self.phone}), guests)
