"""Las vistas previas que cambian el precio de una reserva dicen el total que queda guardado, con el IVA del documento
(HR-441): precios por noche, fechas, habitación, llegada anticipada y el cargo por cancelar. Todas pasan por la misma
cotización que el guardado (Reservation.requote → residence.quote_stay), también con el huésped en casa.

Y cancelar tarde o no llegar cuesta exactamente el total de la reserva: con su cupón una vez y el IVA de cada noche, en
la pantalla, en la reserva, en la cuenta y en lo que queda por devolver."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate
from kamra import api
from kamra import channel_manager as cm
from kamra.night_audit import eod_mark_no_show, no_show_preview
from kamra.tests.audit_fixtures import (AuditTestCase, guest_folio, make_property, make_reservation, make_room,
                                        make_room_type)

from kamra_uy.booking import residence
from kamra_uy.fiscal import connector

PROP = "UT Vista Previa UY"


def _proximo(month: int, day: int) -> date:
	today = getdate(nowdate())
	return next(date(y, month, day) for y in (today.year, today.year + 1) if date(y, month, day) > today + timedelta(1))


class TestVistaPrevia(AuditTestCase):
	properties = (PROP,)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              advance_percent=0, registration_fee=0, cleaning_fee=0)
		self.rt = make_room_type(PROP, "VIS", base_price=90, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "V101")
		self.suite = make_room(PROP, make_room_type(PROP, "VSU", base_price=140.05, adults_capacity=2), "V201")
		self.enero = _proximo(1, 8)

	# --- ayudas ---

	def reserva(self, documento, llegada: date, noches: int, **kw) -> str:
		"""Una reserva de recepción, a 90 la noche, con lo que se marcó del documento."""
		return api.create_booking(property=PROP, room_type=self.rt, check_in_date=str(llegada),
		                          check_out_date=str(llegada + timedelta(days=noches)), guest_name="UT Vista Previa",
		                          phone=f"+5989962{uuid.uuid4().int % 10000:04d}", adults=2, tax_resident=documento,
		                          **kw)["reservation"]

	def res(self, name: str):
		return frappe.get_doc("Reservation", name)

	def total(self, name: str) -> float:
		return float(self.res(name).amount_after_tax)

	def ivas(self, name: str) -> list[float]:
		return [float(r.gst_rate) for r in sorted(self.res(name).night_rates, key=lambda r: str(r.stay_date))]

	def precios(self, name: str, precio: float, dias: list[int]) -> dict:
		"""Como la pantalla: la vista previa y el guardado con el total que enseñó. Devuelve la vista previa."""
		llegada = getdate(self.res(name).check_in_date)
		noches = [{"date": str(llegada + timedelta(days=i)), "price": precio} for i in dias]
		shown = api.stay_prices_preview(name, noches)
		api.set_stay_prices(name, noches, expected_total=shown["new_amount"])
		self.assertEqual(self.total(name), shown["new_amount"])
		return shown

	def fechas(self, name: str, llegada: date, noches: int) -> float:
		"""Las fechas nuevas, con su vista previa; devuelve el total que enseñó, que es el que queda."""
		dates = (str(llegada), str(llegada + timedelta(days=noches)))
		shown = api.amend_stay_preview(name, *dates)
		self.assertTrue(shown["needs_confirmation"])
		api.amend_stay(name, *dates, confirm_price=1)
		self.assertEqual(self.total(name), shown["new_amount"])
		return shown["new_amount"]

	# --- precios por noche ---

	def test_los_precios_por_noche_ensenan_el_total_con_su_iva_y_solo_se_guardan_con_el(self):
		name = self.reserva("1", self.enero, 7)
		noches = [{"date": str(self.enero + timedelta(days=i)), "price": 150.05} for i in range(7)]
		shown = api.stay_prices_preview(name, noches)
		self.assertEqual((shown["current_amount"], shown["new_amount"], shown["difference"]), (693.0, 1155.39, 462.39))
		self.assertEqual((shown["paid"], shown["new_balance"]), (0.0, 1155.39))
		for otro in (None, 1050.35):  # sin el total, o con el que enseñaba antes, sin IVA
			self.assertRaises(api.PriceConfirmationRequired, api.set_stay_prices, name, noches, expected_total=otro)
		self.assertEqual(self.total(name), 693.0)
		api.set_stay_prices(name, noches, expected_total=1155.39)
		res = self.res(name)
		self.assertEqual((float(res.amount_before_tax), float(res.tax_amount), float(res.amount_after_tax)),
		                 (1050.35, 105.04, 1155.39))

	def test_con_documento_extranjero_o_sin_el_no_llevan_iva(self):
		for documento in ("0", None):
			with self.subTest(documento=documento):
				name = self.reserva(documento, self.enero, 7)
				self.assertEqual(self.precios(name, 150.05, list(range(7)))["new_amount"], 1050.35)
				api.cancel_reservation(name)  # deja libre la habitación

	def test_con_noches_dentro_y_fuera_de_temporada_cada_una_lleva_el_suyo(self):
		name = self.reserva("1", _proximo(11, 13), 6)  # 3 noches sin IVA y 3 con él desde el 16 de noviembre
		# la tarifa sube después: las noches que no se tocan siguen a 90, con su IVA
		frappe.db.set_value("Room Type", self.rt, "base_price", 95)
		self.addCleanup(frappe.clear_document_cache, "Room Type", self.rt)  # la caché no vuelve atrás con la transacción
		frappe.clear_document_cache("Room Type", self.rt)
		self.assertEqual(self.precios(name, 120.35, [1, 4])["new_amount"], 630.74)  # 600,70 + 10 % de 300,35
		self.assertEqual(self.ivas(name), [0, 0, 0, 10, 10, 10])

	# --- fechas y habitación ---

	def test_alargar_y_mover_a_la_temporada(self):
		name = self.reserva("1", self.enero, 3)
		self.assertEqual(self.fechas(name, self.enero, 5), 495.0)
		noviembre = _proximo(11, 5)
		name = self.reserva("1", noviembre, 3)
		self.assertEqual(self.total(name), 270.0)
		self.assertEqual(self.fechas(name, noviembre + timedelta(days=11), 3), 297.0)

	def test_un_precio_total_que_gana_noches(self):
		salida = self.enero + timedelta(days=12)
		res = make_reservation(PROP, self.rt, str(self.enero), str(salida), auto_price=0, amount_after_tax=1810)
		cm.lock_channel_rates(res, 1810)
		res.save(ignore_permissions=True)
		api.declare_residence(res.name, "1")
		self.assertEqual(self.total(res.name), 1991.0)
		self.assertEqual(self.fechas(res.name, self.enero, 14), 2189.0)  # dos noches a 90 más su IVA
		self.assertEqual(self.ivas(res.name), [10] * 14)

	def importes(self, name: str) -> tuple[float, float, float]:
		res = self.res(name)
		return float(res.amount_before_tax), float(res.tax_amount), float(res.amount_after_tax)

	def plataforma(self, llegada: date, noches: int) -> str:
		"""Una reserva de precio total, a 90 la noche, sin desglose."""
		total = 90 * noches
		res = make_reservation(PROP, self.rt, str(llegada), str(llegada + timedelta(days=noches)), auto_price=0,
		                       amount_after_tax=total)
		cm.lock_channel_rates(res, total)
		res.save(ignore_permissions=True)
		self.assertEqual(self.importes(res.name), (0.0, 0.0, float(total)))
		return res.name

	def test_un_precio_total_sin_desglose_que_gana_noches_con_iva_queda_con_el(self):
		self.politica("Full Stay")
		name = self.plataforma(_proximo(11, 5), 3)
		api.declare_residence(name, "1")  # fuera de temporada: no cambia nada
		self.assertEqual(self.fechas(name, _proximo(11, 5) + timedelta(days=11), 3), 297.0)
		self.assertEqual(self.importes(name), (270.0, 27.0, 297.0))
		self.cancela(name, 297.0)
		# alargar hacia la temporada: dos noches con IVA y tres sin él
		name = self.plataforma(_proximo(11, 13), 3)
		api.declare_residence(name, "1")
		self.assertEqual(self.fechas(name, _proximo(11, 13), 5), 468.0)
		self.assertEqual((self.importes(name), self.ivas(name)), ((450.0, 18.0, 468.0), [0, 0, 0, 10, 10]))
		self.cancela(name, 468.0)

	def test_una_plataforma_sin_declarar_que_llega_antes_con_documento_uruguayo(self):
		hoy = getdate(nowdate())

		def core(doc, timeout=None):
			rates = {str(getdate(r.stay_date)): Decimal(10) for r in doc.night_rates}
			connector.apply_room_rates(doc, rates)
			return {}

		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True), \
				patch.object(connector, "adjust_iva", side_effect=core):
			name = self.plataforma(hoy + timedelta(days=1), 3)
			self.documento_uruguayo(name)
			api.check_in(name, room=self.room, early_arrival=1, confirm_price=1)
			self.assertEqual((self.importes(name), self.ivas(name)), ((360.0, 36.0, 396.0), [10] * 4))

	def test_una_noche_que_vuelve_lleva_el_iva_del_documento(self):
		name = self.plataforma(self.enero, 5)
		self.assertEqual(self.fechas(name, self.enero, 3), 270.0)
		api.declare_residence(name, "1")
		self.assertEqual(self.total(name), 297.0)
		self.assertEqual(self.fechas(name, self.enero, 5), 495.0)
		self.assertEqual((self.importes(name), self.ivas(name)), ((450.0, 45.0, 495.0), [10] * 5))

	def cupon(self) -> str:
		if not frappe.db.exists("Discount Voucher", {"property": PROP, "voucher_code": "VISTA10"}):
			frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "VISTA10",
			                "discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(
				ignore_permissions=True)
		return "VISTA10"

	def test_con_cupon_el_iva_es_el_del_precio_rebajado(self):
		name = self.reserva("1", self.enero, 4, voucher_code=self.cupon())
		self.assertEqual(self.total(name), 356.4)
		self.assertEqual(self.fechas(name, self.enero, 6), 534.6)  # 540 − 54, más el 10 % de 486

	def test_otra_habitacion_de_otro_tipo(self):
		name = self.reserva("1", self.enero, 3)
		shown = api.room_move_preview(name, self.suite)
		self.assertEqual((shown["current_amount"], shown["new_amount"]), (297.0, 462.17))  # 420,15 + 42,02
		self.assertRaises(api.PriceConfirmationRequired, api.move_reservation, name, self.suite)
		api.move_reservation(name, self.suite, confirm_price=1)
		self.assertEqual(self.total(name), 462.17)

	# --- en casa ---

	def documento_uruguayo(self, name: str) -> None:
		frappe.db.set_value("Guest", self.res(name).guest, {"id_type": "Passport", "id_number": "UY441",
		                                                    "uy_document_country": "Uruguay"})

	def test_en_casa_la_noche_que_cambia_de_precio_conserva_su_iva_y_la_nueva_nace_con_el(self):
		hoy = getdate(nowdate())
		# core no cambia nada: el IVA de cada noche ya es el suyo
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True), \
				patch.object(connector, "adjust_iva", return_value={}):
			name = self.reserva("1", hoy, 4)
			self.documento_uruguayo(name)
			api.check_in(name, room=self.room)
			shown = self.precios(name, 150.05, [2])
			self.assertEqual((shown["current_amount"], shown["new_amount"]), (396.0, 462.06))  # 420,05 + 42,01
			self.assertAlmostEqual(shown["new_balance"], 462.06, delta=0.011)
			self.assertEqual(self.ivas(name), [10] * 4)
			self.assertEqual(self.fechas(name, hoy, 5), 561.06)  # 510,05 + 51,01
			self.assertEqual(self.ivas(name), [10] * 5)

	def test_la_salida_anticipada_no_cobra_las_noches_que_no_usa(self):
		# HR-448 (C-5, D-HR-65): con cupón y documento uruguayo, 4 noches y se va tras la primera
		hoy = getdate(nowdate())
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True), \
				patch.object(connector, "adjust_iva", return_value={}):
			name = self.reserva("1", hoy, 4, voucher_code=self.cupon())
			self.documento_uruguayo(name)
			api.check_in(name, room=self.room)
			out = api.early_departure(name, "Se va antes")
			self.assertEqual((out["fee"], out["amount"]), ("None", 0.0))
			self.assertEqual((self.total(name), api.stay_account(name)["total"]), (89.1, 89.1))

	def test_llegar_antes_de_la_fecha(self):
		hoy = getdate(nowdate())
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True), \
				patch.object(connector, "adjust_iva", return_value={}):
			name = self.reserva("1", hoy + timedelta(days=2), 2)
			self.documento_uruguayo(name)
			shown = api.amend_stay_preview(name, str(hoy), str(hoy + timedelta(days=4)), early_arrival=1)
			self.assertEqual((shown["current_amount"], shown["new_amount"]), (198.0, 396.0))
			api.check_in(name, room=self.room, early_arrival=1, confirm_price=1)
			self.assertEqual((self.total(name), self.ivas(name)), (396.0, [10] * 4))

	# --- cancelar ---

	def politica(self, cargo: str) -> None:
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 3650, "cancellation_fee": cargo,
		                                       "no_show_charge": cargo})
		frappe.clear_document_cache("Property", PROP)

	def cuenta(self, name: str) -> tuple[float, float]:
		"""Lo que suma la cuenta del huésped y su saldo (en negativo, lo que hay que devolverle)."""
		total, saldo = frappe.db.get_value("Folio", guest_folio(name), ["grand_total", "balance"])
		return round(float(total), 2), round(float(saldo), 2)

	def cancela(self, name: str, cargo: float, pagado: float = 0.0, **kw) -> None:
		"""Cancela: la pantalla, la reserva (de donde leen la carta y los correos), la cuenta y lo que queda por devolver
		dicen el mismo cargo."""
		if pagado:
			api.record_advance(name, pagado)
		if not kw:
			self.assertEqual(api.cancellation_preview(name)["estimated_fee"], cargo)
		self.assertEqual(api.cancel_reservation(name, **kw)["fee"], cargo)
		self.assertEqual(float(self.res(name).cancellation_fee), cargo)
		self.assertEqual(self.cuenta(name), (cargo, round(cargo - pagado, 2)))

	def tasas(self, name: str) -> list[tuple[float, float]]:
		"""(sin IVA, tasa) de las líneas del cargo."""
		return [(round(float(c.amount), 2), float(c.gst_rate))
		        for c in frappe.get_doc("Folio", guest_folio(name)).charges
		        if c.description.startswith(("Cancellation fee (", "No-show charge ("))]

	def test_cancelar_tarde_cuesta_el_total_con_el_cupon_una_vez(self):
		self.politica("Full Stay")
		# sin pagar, pagado entero (por devolver, 0) y pagado de más (por devolver, lo de más)
		for pagado in (0.0, 534.6, 600.0):
			with self.subTest(pagado=pagado):
				name = self.reserva("1", self.enero, 6, voucher_code=self.cupon())
				self.cancela(name, 534.6, pagado)
				self.assertEqual(self.tasas(name), [(486.0, 10.0)])

	def test_cancelar_tarde_lleva_el_iva_de_cada_noche(self):
		self.politica("Full Stay")
		name = self.reserva("1", _proximo(11, 14), 5)  # 2 noches sin IVA y 3 con él
		self.cancela(name, 477.0)
		self.assertEqual(self.tasas(name), [(270.0, 10.0), (180.0, 0.0)])
		# con cupón, las dos cosas a la vez: 450 − 45, más el 10 % de 243
		name = self.reserva("1", _proximo(11, 14), 5, voucher_code=self.cupon())
		self.cancela(name, 429.3, 429.3)
		self.assertEqual(self.tasas(name), [(243.0, 10.0), (162.0, 0.0)])

	def test_perdonar_el_cargo_devuelve_lo_pagado(self):
		self.politica("Full Stay")
		name = self.reserva("1", self.enero, 6, voucher_code=self.cupon())
		self.cancela(name, 0.0, 534.6, waive_fee=1)

	def test_la_primera_noche_lleva_su_parte_del_cupon(self):
		self.politica("First Night")
		self.cancela(self.reserva("1", self.enero, 6, voucher_code=self.cupon()), 89.1)  # 90 − 9, más su IVA

	def test_no_llegar_cuesta_el_total(self):
		self.politica("Full Stay")
		hoy = getdate(nowdate())
		# la primera noche con IVA y las demás sin él
		with patch("kamra_uy.pure.turismo.en_alta_temporada", side_effect=lambda dia: dia == hoy):
			name = self.reserva("1", hoy, 3, voucher_code=self.cupon())
			self.assertEqual(self.total(name), 251.1)  # 270 − 27, más el 10 % de 81
			api.record_advance(name, 260)
			shown = no_show_preview(name)
			self.assertEqual((shown["fee_total"], shown["credit_after"]), (251.1, 8.9))
			self.assertEqual(eod_mark_no_show(name)["credit"], 8.9)
			self.assertEqual((self.cuenta(name), self.tasas(name)), ((251.1, -8.9), [(81.0, 10.0), (162.0, 0.0)]))

	def test_cancelar_dice_lo_que_cobra_la_cuenta(self):
		self.politica("First Night")
		for documento, cargo in (("1", 99.0), ("0", 90.0)):
			with self.subTest(documento=documento):
				name = self.reserva(documento, self.enero, 3)
				self.assertEqual(api.cancellation_preview(name)["estimated_fee"], cargo)
				self.assertEqual(api.cancel_reservation(name)["fee"], cargo)
				# de aquí salen la carta, el correo al huésped y lo que se le devuelve
				self.assertEqual(float(self.res(name).cancellation_fee), cargo)
				self.assertEqual(round(float(frappe.db.get_value("Folio", guest_folio(name), "grand_total")), 2), cargo)
