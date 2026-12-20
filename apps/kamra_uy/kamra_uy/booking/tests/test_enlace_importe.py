"""«El huésped deberá pagar» de «Enlace de reserva» (HR-529, kamra_uy.booking.enlace.importe): lo que dice es lo que cobra la
web al reservar con esos datos (kamra_uy.booking.residence.book), con y sin cupón, con documento extranjero y uruguayo,
dentro y fuera de temporada, y con una temporada que pide solo una parte; y por qué no hay importe, si no lo hay.

Lo corre `bench run-tests --module kamra_uy.booking.tests.test_enlace_importe`.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type

from kamra_uy.booking import enlace, residence
from kamra_uy.fiscal import fx

PROP = "UT Importe del Enlace"


def _proximo(month: int, day: int) -> date:
	today = getdate(nowdate())
	return next(date(y, month, day) for y in (today.year, today.year + 1) if date(y, month, day) > today + timedelta(1))


class TestEnlaceImporte(AuditTestCase):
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
		self.doble = make_room_type(PROP, "IMD", base_price=117.35, adults_capacity=2)
		self.triple = make_room_type(PROP, "IMT", base_price=160, adults_capacity=3)
		for n in range(10):
			make_room(PROP, self.doble, f"D{n}")
		make_room(PROP, self.triple, "T1")
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "ENLACE15",
		                "discount_type": "Percent", "value": 15, "min_nights": 3, "max_uses": 0}).insert(
			ignore_permissions=True)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()
		cotizacion = patch.object(fx, "fiscal_rate", return_value=fx.FiscalRate(Decimal("40.1"), getdate(nowdate())))
		cotizacion.start()
		self.addCleanup(cotizacion.stop)

	def importe(self, llegada: date, noches: int = 3, adults: int = 2, **datos) -> dict:
		return enlace.importe(PROP, str(llegada), str(llegada + timedelta(days=noches)), adults=adults, **datos)

	def cobra(self, llegada: date, residente: str, cupon: str) -> float:
		"""Lo que pide pagar la web al terminar la reserva con esos mismos datos."""
		return residence.book(
			property=PROP, room_type=self.doble, check_in_date=str(llegada), check_out_date=str(llegada + timedelta(days=3)),
			guest_name="UT Persona Importe", phone=f"+5989966{uuid.uuid4().int % 10000:04d}", adults=2,
			uy_resident=residente, voucher_code=cupon)["advance_due"]

	def compara(self, llegada: date, en_temporada: bool) -> None:
		for cupon in ("", "ENLACE15"):
			with self.subTest(llegada=llegada, cupon=cupon):
				out = self.importe(llegada, room_type=self.doble, voucher_code=cupon)
				(fila,) = out["rooms"]
				self.assertIsNone(out["voucher"])
				self.assertEqual(fila["resident"] is not None, en_temporada)
				extranjero, uruguayo = fila["foreign"], fila["resident"] or fila["foreign"]
				self.assertGreater(extranjero["due"], 0)
				self.assertEqual(extranjero["due"], self.cobra(llegada, "0", cupon))
				self.assertEqual(uruguayo["due"], self.cobra(llegada, "1", cupon))
				self.assertEqual(extranjero["pesos"], round(extranjero["due"] * 40.1))

	def test_es_lo_que_cobra_la_web(self):
		self.compara(_proximo(1, 20), en_temporada=True)
		self.compara(_proximo(6, 10), en_temporada=False)

	def test_con_cualquier_habitacion_una_por_cada_una_que_se_puede_reservar(self):
		enero = _proximo(1, 20)
		self.assertEqual({r["room_type"] for r in self.importe(enero)["rooms"]}, {self.doble, self.triple})
		self.assertEqual([r["room_type"] for r in self.importe(enero, adults=3)["rooms"]], [self.triple])

	def test_dice_por_que_no_hay_importe_o_no_cuenta_el_cupon(self):
		enero = _proximo(1, 20)
		self.assertEqual(self.importe(enero, adults=3, room_type=self.doble)["reason"], {"code": "capacity", "n": 2})
		self.assertEqual(self.importe(enero, adults=7)["reason"], {"code": "party", "n": 3})
		self.assertEqual(self.importe(getdate(nowdate()) - timedelta(days=1))["reason"], {"code": "past"})
		corto = self.importe(enero, noches=2, room_type=self.doble, voucher_code="enlace15")
		self.assertEqual(corto["voucher"], {"reason": "noches", "min_nights": 3})
		self.assertEqual(corto["rooms"], self.importe(enero, noches=2, room_type=self.doble)["rooms"])
		frappe.db.set_value("Property", PROP, "minimum_nights", 4)
		frappe.clear_document_cache("Property", PROP)
		self.assertEqual(self.importe(enero)["reason"], {"code": "nights", "n": 4})
		frappe.db.set_value("Property", PROP, "minimum_nights", 1)
		frappe.clear_document_cache("Property", PROP)
		residence.book(property=PROP, room_type=self.triple, check_in_date=str(enero),
		               check_out_date=str(enero + timedelta(days=3)), guest_name="UT Persona Importe",
		               phone="+59899669999", adults=2, uy_resident="0")
		self.assertEqual(self.importe(enero, room_type=self.triple)["reason"], {"code": "full"})

	def test_una_temporada_que_pide_una_parte_dice_esa_parte(self):
		enero = _proximo(1, 20)
		frappe.db.set_value("Property", PROP, {"booking_payment_mode": "Advance percent", "advance_percent": 30})
		frappe.clear_document_cache("Property", PROP)
		(fila,) = self.importe(enero, room_type=self.doble)["rooms"]
		self.assertEqual(fila["resident"]["due"], self.cobra(enero, "1", ""))
		self.assertLess(fila["foreign"]["due"], 3 * 117.35)

	def test_varias_habitaciones_con_cupon_fijo_es_lo_que_cobra_book_rooms(self):
		"""HR-560: el importe de una combinación (dos habitaciones, con su reparto) con un cupón de importe fijo es lo que deja
		`book_rooms` con esa selección y ese cupón: el total y lo que se paga al reservar, con documento extranjero y uruguayo,
		y con una temporada que pide solo una parte."""
		import json

		from kamra import public_api

		enero = _proximo(1, 20)
		salida = enero + timedelta(days=3)
		for n in range(2, 6):  # una Triple por reserva
			make_room(PROP, self.triple, f"T{n}")
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "FIJO40", "discount_type": "Amount",
		                "value": 40, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		seleccion = [{"room_type": self.triple, "guests": 3}, {"room_type": self.doble, "guests": 2}]
		for modo in ({"booking_payment_mode": "Full online", "advance_percent": 0},
		             {"booking_payment_mode": "Advance percent", "advance_percent": 30}):
			frappe.db.set_value("Property", PROP, modo)
			frappe.clear_document_cache("Property", PROP)
			out = self.importe(enero, adults=5, voucher_code="fijo40", rooms=json.dumps([seleccion]))
			(fila,) = out["selections"]
			self.assertIsNone(out["voucher"])
			self.assertIsNone(fila["error"])
			self.assertEqual(fila["key"], f"{self.triple}:1,{self.doble}:1")
			self.assertIsNotNone(fila["resident"])  # enero: el residente suma su IVA
			tipos = {t["room_type"]: t for t in public_api.search_rooms(PROP, str(enero), str(salida), 5)["types"]}
			visto = round(sum(tipos[r["room_type"]]["by_guests"][str(r["guests"])]["amount"] for r in seleccion), 2)
			for residente, paga in (("0", fila["foreign"]), ("1", fila["resident"])):
				with self.subTest(modo=modo["booking_payment_mode"], residente=residente):
					hecho = residence.book_rooms(
						property=PROP, uy_resident=residente, rooms=json.dumps(seleccion), check_in_date=str(enero),
						check_out_date=str(salida), guest_name="UT Familia Importe",
						phone=f"+5989967{uuid.uuid4().int % 10000:04d}", voucher_code="FIJO40", seen_total=visto)
					self.assertEqual(hecho["uy_iva"]["discount_amount"], 40.0)
					self.assertEqual(paga["total"], hecho["amount_after_tax"])
					self.assertEqual(paga["due"], hecho["advance_due"])
					self.assertEqual(paga["pesos"], round(paga["due"] * 40.1))
					if modo["advance_percent"]:
						self.assertLess(paga["due"], paga["total"])
