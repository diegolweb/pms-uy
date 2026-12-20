"""HR-561: el «Enlace de reserva» con precio a medida (kamra_uy/booking/enlace.py: fija_precio, precio, con_precio) y su
garantía en el servidor (residence.book y book_rooms con `precio`): el huésped paga el precio del enlace, al céntimo, con
una habitación y con varias; el residente suma su IVA (C2, D-HR-173); otras fechas, personas, habitaciones, otra
propiedad, un token cambiado o un cupón no reservan nada; y el enlace sirve para UNA reserva viva (C1).

Lo corre `bench run-tests --module kamra_uy.booking.tests.test_precio_enlace`.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import frappe
from frappe.utils import add_to_date, getdate, now_datetime, nowdate
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type

from kamra_uy.booking import enlace, residence

PROP = "UT Precio del Enlace"
OTRA = "UT Precio del Enlace Otra"


def _enero() -> date:
	today = getdate(nowdate())
	return next(date(y, 1, 20) for y in (today.year, today.year + 1) if date(y, 1, 20) > today + timedelta(1))


class TestPrecioEnlace(AuditTestCase):
	properties = (PROP, OTRA)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()
		enlace.ensure_fields()

	def setUp(self):
		super().setUp()
		for nombre in (PROP, OTRA):
			make_property(nombre, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
			              booking_engine_enabled=1, booking_mode="Instant", booking_payment_mode="Full online",
			              hold_minutes=30, advance_percent=0, registration_fee=0, cleaning_fee=0, booking_language="")
		# 3 noches a 110 = 330 de habitual; la Triple, con céntimos
		self.doble = make_room_type(PROP, "PED", base_price=110, adults_capacity=2)
		self.triple = make_room_type(PROP, "PET", base_price=160.37, adults_capacity=3)
		for n in range(4):
			make_room(PROP, self.doble, f"PD{n}")
			make_room(PROP, self.triple, f"PT{n}")
		self.otra_doble = make_room_type(OTRA, "POD", base_price=110, adults_capacity=2)
		make_room(OTRA, self.otra_doble, "OD1")
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "PRECIO10", "discount_type": "Percent",
		                "value": 10, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()
		self.ci = _enero()
		self.co = self.ci + timedelta(days=3)

	# --- ayudas ---

	def fija(self, rooms: list[tuple[str, int]], total, **kw) -> str:
		return enlace.fija_precio(PROP, str(self.ci), str(self.co), sum(g for _t, g in rooms),
		                          json.dumps([{"room_type": t, "guests": g} for t, g in rooms]), total, **kw)["token"]

	def book(self, token: str, residente: str = "0", property: str = PROP, **kw) -> dict:
		datos = {"room_type": self.doble, "check_in_date": str(self.ci), "check_out_date": str(self.co), "adults": 2, **kw}
		return residence.book(property=property, uy_resident=residente, precio=token, guest_name="UT Persona Precio",
		                      phone=f"+5989968{uuid.uuid4().int % 10000:04d}", **datos)

	def book_rooms(self, token: str, rooms: list[tuple[str, int]], seen, residente: str = "0", **kw) -> dict:
		return residence.book_rooms(
			property=PROP, uy_resident=residente, precio=token, rooms=json.dumps([{"room_type": t, "guests": g} for t, g in rooms]),
			check_in_date=str(self.ci), check_out_date=str(self.co), guest_name="UT Familia Precio",
			phone=f"+5989969{uuid.uuid4().int % 10000:04d}", seen_total=seen, **kw)

	def reservas(self) -> int:
		return frappe.db.count("Reservation", {"property": ["in", [PROP, OTRA]]})

	def rechaza(self, fn, *a, **kw) -> None:
		antes = self.reservas()
		with self.assertRaises(enlace.LinkPriceRefused):
			fn(*a, **kw)
		self.assertEqual(self.reservas(), antes)

	# --- (1) una habitación ---

	def test_1_una_habitacion_a_300_con_habitual_330_paga_300_y_el_residente_suma_su_iva(self):
		token = self.fija([(self.doble, 2)], 300)
		oferta = frappe.get_doc(enlace.OFERTA, {"token": token})
		self.assertEqual((float(oferta.total), float(oferta.usual_total), oferta.max_uses), (300.0, 330.0, 1))
		self.assertEqual(token, self.fija([(self.doble, 2)], 300))  # el mismo, mientras nada cambie
		hecho = self.book(token, "0")
		self.assertEqual(hecho["amount_after_tax"], 300.0)
		self.assertEqual(hecho["advance_due"], 300.0)
		res = frappe.get_doc("Reservation", hecho["reservation"])
		self.assertEqual(res.uy_link_price, oferta.name)
		self.assertEqual(int(res.auto_price), 0)
		self.assertEqual(sorted(float(r.hand_price) for r in res.night_rates), [100.0, 100.0, 100.0])
		# C2: el residente, en enero, paga su 10 % encima: 330
		otro = self.fija([(self.doble, 2)], Decimal("300.00"), source_tag="otra vez")
		self.assertNotEqual(otro, token)
		self.assertEqual(self.book(otro, "1")["amount_after_tax"], 330.0)
		visto = enlace.precio(otro)
		self.assertEqual((visto["state"], visto["total"], visto["resident_total"]), ("used", 300.0, 330.0))

	# --- (2) varias habitaciones ---

	def test_2_dos_habitaciones_suman_el_total_del_enlace_al_centimo(self):
		rooms = [(self.triple, 3), (self.doble, 2)]
		token = self.fija(rooms, "555.55")
		visto = enlace.precio(token)
		self.assertEqual(visto["state"], "ok")
		self.assertEqual(visto["seleccion"], {"habitaciones": f"{self.triple}:1,{self.doble}:1"})
		self.assertEqual(visto["total"], 555.55)
		hecho = self.book_rooms(token, rooms, visto["total"])
		habs = frappe.get_all("Reservation", filters={"group_booking": hecho["group_booking"]},
		                      fields=["amount_after_tax", "uy_link_price", "advance_due"])
		self.assertEqual(len(habs), 2)
		self.assertEqual(sum(Decimal(str(h.amount_after_tax)) for h in habs), Decimal("555.55"))
		self.assertEqual(hecho["amount_after_tax"], 555.55)
		self.assertEqual(hecho["advance_due"], 555.55)
		self.assertEqual({h.uy_link_price for h in habs}, {frappe.db.get_value(enlace.OFERTA, {"token": token})})

	# --- (3) lo que no es la oferta ---

	def test_3_otras_fechas_personas_habitacion_propiedad_o_token_no_reservan_nada(self):
		token = self.fija([(self.doble, 2)], 300)
		self.rechaza(self.book, token, check_out_date=str(self.co + timedelta(days=1)))
		self.rechaza(self.book, token, check_in_date=str(self.ci + timedelta(days=1)))
		self.rechaza(self.book, token, adults=1)
		self.rechaza(self.book, token, children=1)
		self.rechaza(self.book, token, room_type=self.triple)
		self.rechaza(self.book, token, property=OTRA, room_type=self.otra_doble)
		self.rechaza(self.book, token[:-1] + ("A" if token[-1] != "A" else "B"))
		self.rechaza(self.book_rooms, token, [(self.doble, 1), (self.doble, 1)], 300)
		self.assertEqual(enlace.precio("x" * 22)["state"], "invalid")
		self.assertEqual(self.book(token)["amount_after_tax"], 300.0)  # y la buena, sí

	# --- (4) con cupón ---

	def test_4_con_cupon_no_reserva_nada_ni_gasta_el_vale(self):
		token = self.fija([(self.doble, 2)], 300)
		usos = frappe.db.get_value("Discount Voucher", {"voucher_code": "PRECIO10"}, "times_used")
		self.rechaza(self.book, token, voucher_code="PRECIO10")
		token2 = self.fija([(self.triple, 3), (self.doble, 2)], 500)
		self.rechaza(self.book_rooms, token2, [(self.triple, 3), (self.doble, 2)], 500, voucher_code="precio10")
		self.assertEqual(frappe.db.get_value("Discount Voucher", {"voucher_code": "PRECIO10"}, "times_used"), usos)

	# --- (5) usos ---

	def test_5_una_reserva_viva_si_cae_sin_pagar_el_enlace_vuelve_a_servir(self):
		token = self.fija([(self.doble, 2)], 300)
		primera = self.book(token)
		self.assertEqual(primera["status"], "Pending Payment")
		self.rechaza(self.book, token)
		self.assertEqual(enlace.precio(token)["state"], "used")
		frappe.db.set_value("Reservation", primera["reservation"], "hold_expires_on", add_to_date(now_datetime(), minutes=-5))
		expire_holds()
		self.assertEqual(frappe.db.get_value("Reservation", primera["reservation"], "status"), "Cancelled")
		self.assertEqual(enlace.precio(token)["state"], "ok")
		segunda = self.book(token)
		self.assertEqual(segunda["amount_after_tax"], 300.0)
		# un grupo cuenta una: con la de varias habitaciones viva, la segunda no
		rooms = [(self.triple, 3), (self.doble, 2)]
		varias = self.fija(rooms, 500)
		self.book_rooms(varias, rooms, 500)
		self.rechaza(self.book_rooms, varias, rooms, 500)

	# --- (6) el tope de noches de la web (D-HR-168; revisión del 66) ---

	def test_6_mas_noches_que_el_tope_de_la_web_ni_se_fija_ni_se_cotiza(self):
		"""fija_precio e importe(rooms=…), con precio o sin él, rechazan una estancia más larga que el tope de la propiedad
		antes de cotizar ninguna noche (_price_rooms empieza por _within_online_stay); dentro del tope, cotizan."""
		frappe.db.set_value("Property", PROP, "maximum_nights", 3)
		frappe.clear_document_cache("Property", PROP)
		largo = str(self.co + timedelta(days=1))  # 4 noches
		seleccion = json.dumps([[{"room_type": self.doble, "guests": 2}]])
		with self.assertRaisesRegex(frappe.ValidationError, "longer than 3 nights"):
			enlace.fija_precio(PROP, str(self.ci), largo, 2, json.dumps([{"room_type": self.doble, "guests": 2}]), 300)
		for precio in ("", "300"):
			with self.subTest(precio=precio):
				(fila,) = enlace.importe(PROP, str(self.ci), largo, adults=2, rooms=seleccion, price=precio)["selections"]
				self.assertIn("longer than 3 nights", fila["error"] or "")
				self.assertIsNone(fila["foreign"])
				(dentro,) = enlace.importe(PROP, str(self.ci), str(self.co), adults=2, rooms=seleccion,
				                           price=precio)["selections"]
				self.assertIsNone(dentro["error"])
		self.assertTrue(self.fija([(self.doble, 2)], 300))
