"""HR-469: muchas reservas de la web sin pagar a la vez suenan una vez en la campana de recepción, y no frenan ninguna."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type

from kamra_uy.booking import bloqueo, residence

PROP = "UT Bloqueo UY"


class Redis:
	"""Lo que usa `bloqueo` de redis, en memoria (el del sitio no se deshace con la prueba)."""

	def __init__(self):
		self.filas = {}
		self._real = frappe.cache

	def __getattr__(self, name):  # lo demás (la meta, los idiomas) va al del sitio
		return getattr(self.__dict__["_real"], name)

	def make_key(self, key):
		return key

	def get(self, key):
		return self.filas.get(key)

	def set(self, key, value, ex=None, nx=False):
		if nx and key in self.filas:
			return None
		self.filas[key] = value
		return True


class TestBloqueo(AuditTestCase):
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
		self.rt = make_room_type(PROP, "BLQ", base_price=100, adults_capacity=2)
		for n in range(7):
			make_room(PROP, self.rt, f"B10{n}")
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()
		self.redis = Redis()

	def book(self, n: int, ip: str, phone: str | None = None) -> str:
		check_in = getdate(nowdate()) + timedelta(days=40)
		real = bloqueo.tras_reservar

		def con_redis(*a):
			with patch.object(bloqueo.frappe, "cache", self.redis), patch.object(frappe.local, "request_ip", ip, create=True):
				real(*a)

		with patch.object(bloqueo, "tras_reservar", con_redis):
			out = residence.book(property=PROP, room_type=self.rt, check_in_date=str(check_in),
			                     check_out_date=str(check_in + timedelta(days=2)), guest_name=f"UT Persona Bloqueo {n}",
			                     phone=phone or f"+5989967000{n}", adults=2, uy_resident="1")
		self.assertEqual(out["status"], "Pending Payment")
		return out["reservation"]

	def bells(self) -> list[str]:
		return [s for s in frappe.get_all("Kamra Notification", filters={"property": PROP}, pluck="subject")
		        if any(s.startswith(t.split(":")[0]) for t in bloqueo.TEXTO.values())]

	def test_cinco_a_la_vez_suenan_una_vez_y_dicen_cuales(self):
		names = [self.book(n, f"203.0.113.{n}") for n in range(4)]
		self.assertEqual(self.bells(), [])
		names.append(self.book(4, "203.0.113.4"))
		(bell,) = self.bells()
		for name in names:
			self.assertIn(name, bell)
		self.book(5, "203.0.113.5")  # la sexta se vende igual y no vuelve a sonar
		self.assertEqual(len(self.bells()), 1)

	def test_cuatro_de_la_misma_conexion_o_del_mismo_telefono(self):
		for n in range(3):
			self.book(n, "203.0.113.9")
		self.assertEqual(self.bells(), [])
		self.book(3, "203.0.113.9")
		self.assertEqual(len(self.bells()), 1)
		filas = [{"name": str(n), "phone": "+598 99 670 001" if n else "099", "email": ""} for n in range(5)]
		self.assertEqual(bloqueo.sospechosas(filas[:4], {}), [])
		self.assertEqual(bloqueo.sospechosas(filas[1:], {}), ["1", "2", "3", "4"])

	def test_la_pagada_o_caducada_no_cuenta(self):
		names = [self.book(n, f"203.0.113.{n}") for n in range(3)]
		frappe.db.set_value("Reservation", names[0], "hold_expires_on", "2020-01-01 00:00:00")
		frappe.db.set_value("Reservation", names[1], "status", "Confirmed")
		for n in (3, 4):
			self.book(n, f"203.0.113.{n}")
		self.assertEqual(self.bells(), [])
