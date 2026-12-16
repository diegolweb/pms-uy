"""El precio total puesto a mano (HR-438, kamra.api.set_stay_total) en una propiedad de Uruguay: lo tecleado lleva el IVA
del documento dentro y el guardado no lo mueve; sin documento, la vista previa dice en cuánto quedaría; y en una reserva
sin desglose (la de una plataforma) declarar el documento suma el 10 % al total en vez de dejarlo en solo el IVA. Y lo que
sale de ese total: el cargo por cancelar tarde o no llegar, lo que pagó la plataforma y lo que pide la web."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate
from kamra import api
from kamra import channel_manager as cm
from kamra import channel_payments as cp
from kamra.channels import channex
from kamra.checkout import settlement_position
from kamra.folio import post_remaining_nights
from kamra.night_audit import eod_mark_no_show
from kamra.tests.audit_fixtures import (AuditTestCase, guest_folio, make_property, make_reservation, make_room,
                                        make_room_type)

from kamra_uy.booking import residence
from kamra_uy.fiscal import connector
from kamra_uy.pure import turismo

PROP = "UT Precio Total UY"


def _proximo(month: int, day: int) -> date:
	today = getdate(nowdate())
	return next(date(y, month, day) for y in (today.year, today.year + 1) if date(y, month, day) > today + timedelta(1))


class TestPrecioTotal(AuditTestCase):
	properties = (PROP,)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              deposit_pct=100, advance_percent=0, registration_fee=0, cleaning_fee=0)
		self.rt = make_room_type(PROP, "TOT", base_price=150, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "T101")
		self.enero = _proximo(1, 8)  # 12 noches de temporada: todas con IVA si el documento es uruguayo

	# --- ayudas ---

	def total(self, total: float, llegada: date | None = None, noches: int = 12) -> str:
		"""Una reserva directa de precio total, sin documento declarado."""
		llegada = llegada or self.enero
		res = make_reservation(PROP, self.rt, str(llegada), str(llegada + timedelta(days=noches)), auto_price=0,
		                       amount_after_tax=total)
		cm.lock_channel_rates(res, total)
		res.save(ignore_permissions=True)
		return res.name

	def res(self, name: str):
		return frappe.get_doc("Reservation", name)

	def cambia(self, name: str, total: float) -> dict:
		"""Como la pantalla: la vista previa y el guardado con el total que enseñó. Devuelve la vista previa."""
		shown = api.stay_total_preview(name, total)
		api.set_stay_total(name, total, seen_total=shown["current_amount"])
		return shown

	def importes(self, name: str) -> tuple[float, float, float]:
		res = self.res(name)
		return float(res.amount_before_tax), float(res.tax_amount), float(res.amount_after_tax)

	def noches(self, name: str) -> float:
		return sum(float(r.rate) * (1 + float(r.gst_rate) / 100) for r in self.res(name).night_rates)

	def pide(self, name: str, total: float) -> None:
		"""El total de la reserva y lo que pide el panel de pago."""
		res = self.res(name)
		self.assertEqual((float(res.amount_after_tax), api._deposit_state(res)["due"]), (total, total))

	# --- el IVA, dentro de lo tecleado ---

	def test_con_documento_uruguayo_lo_tecleado_es_el_total_con_su_iva_dentro(self):
		name = self.total(1810)
		api.declare_residence(name, "1")
		shown = self.cambia(name, 1720)
		self.assertEqual((shown["amount_before_tax"], shown["tax_amount"], shown["total_if_home"]), (1563.64, 156.36, None))
		self.assertEqual(self.importes(name), (1563.64, 156.36, 1720.0))
		self.assertAlmostEqual(self.noches(name), 1720, delta=0.0055)
		self.res(name).save(ignore_permissions=True)
		self.assertEqual(self.importes(name), (1563.64, 156.36, 1720.0))

	def test_con_noches_dentro_y_fuera_de_temporada_tambien(self):
		name = self.total(900, _proximo(11, 13), 6)  # 3 noches sin IVA y 3 con él desde el 16 de noviembre
		api.declare_residence(name, "1")
		self.assertEqual(self.importes(name), (900.0, 45.0, 945.0))
		self.cambia(name, 800.01)
		self.pide(name, 800.01)
		self.assertEqual([float(r.gst_rate) for r in self.res(name).night_rates], [0, 0, 0, 10, 10, 10])
		self.assertAlmostEqual(self.noches(name), 800.01, delta=0.0055)

	def test_sin_documento_la_vista_previa_dice_en_cuanto_quedaria_y_asi_queda(self):
		name = self.total(1810)
		shown = self.cambia(name, 1720)
		self.assertEqual((shown["tax_amount"], shown["total_if_home"]), (0.0, 1892.0))
		self.pide(name, 1720)
		api.declare_residence(name, "1")
		self.pide(name, 1892)
		api.declare_residence(name, "0")
		self.pide(name, 1720)

	# --- la reserva sin desglose ---

	def conexion(self):
		conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
		                       "active": 1, "external_property_id": "hr438uy"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": conn.name, "room_type": self.rt,
		                "external_room_id": "tot"}).insert(ignore_permissions=True)
		return conn

	def booking(self, status: str, ref: str, conn, *, canal="Booking.com", cobra="property", llegada=None, noches=12,
	            total="1810.00", noche="150.83"):
		"""Una revisión de la plataforma; sin más, Booking.com con 1.810 por las 12 noches, que cobra el hotel."""
		llegada = llegada or self.enero
		dias = [str(llegada + timedelta(days=i)) for i in range(noches)]
		rev = {"id": f"rev-{uuid.uuid4().hex[:8]}", "ota_reservation_code": ref, "ota_name": canal,
		       "status": status, "amount": total, "currency": "USD", "payment_collect": cobra,
		       "customer": {"name": "UT", "surname": "Precio"},
		       "rooms": [{"checkin_date": dias[0], "checkout_date": str(llegada + timedelta(days=noches)),
		                  "room_type_id": "tot", "rate_plan_id": "rp", "amount": total,
		                  "days": {dia: noche for dia in dias}, "occupancy": {"adults": 2, "children": 0}}]}
		for e in channex.revision_events(rev):
			self.assertIn(cm._apply_event(conn, e)["result"], ("booked", "modified"))
		return frappe.db.get_value("Reservation", {"property": PROP, "ota_ref": ref})

	def test_declarar_el_documento_en_una_reserva_de_plataforma_suma_el_iva_al_total(self):
		conn = self.conexion()
		ref = f"UY438-{uuid.uuid4().hex[:8]}"
		name = self.booking("new", ref, conn)
		self.pide(name, 1810)
		api.declare_residence(name, "1")
		self.pide(name, 1991)  # quedaba en 181, solo el IVA
		self.booking("modified", ref, conn)
		self.pide(name, 1991)  # quedaba en 362: el IVA se sumaba en cada cambio
		api.declare_residence(name, "0")
		self.pide(name, 1810)  # quedaba en 0

	def test_la_ida_y_vuelta_del_documento_deja_el_total_de_partida_al_centimo(self):
		name = self.total(1234.35, noches=7)  # sumaba un céntimo en cada vuelta: 1.234,36, 1.234,37…
		for _ in range(3):
			api.declare_residence(name, "1")
			self.assertEqual(self.importes(name), (1234.35, 123.44, 1357.79))
			api.declare_residence(name, "0")
			self.assertEqual(self.importes(name), (1234.35, 0.0, 1234.35))
		# un total a mano cuyo IVA cae en medio céntimo: 82,55 en la reserva y 82,545 en las noches
		name = self.total(900, self.enero + timedelta(days=20), 4)
		api.declare_residence(name, "1")
		self.cambia(name, 908)
		for _ in range(3):
			api.declare_residence(name, "0")
			self.assertEqual(self.importes(name), (825.45, 0.0, 825.45))
			api.declare_residence(name, "1")
			self.assertEqual(self.importes(name), (825.45, 82.55, 908.0))

	# --- el cargo por cancelar tarde o no llegar ---

	def cargo(self, name: str) -> tuple[float, float, float]:
		"""El único cargo de la cuenta, su tasa de IVA y lo que suma la cuenta."""
		folio = frappe.get_doc("Folio", guest_folio(name))
		[fila] = folio.charges
		return float(fila.amount), float(fila.gst_rate), round(float(folio.grand_total), 2)

	def test_cancelar_tarde_o_no_llegar_cobra_la_estadia_entera_con_el_iva_del_documento(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 3650, "cancellation_fee": "Full Stay",
		                                       "no_show_charge": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		for documento, tasa, cuenta in ((None, 0.0, 1810.0), ("1", 10.0, 1991.0)):
			with self.subTest("cancelar", documento=documento):
				name = self.total(1810)
				if documento:
					api.declare_residence(name, documento)
				# lo que paga el huésped, con el IVA de la línea (HR-441)
				self.assertEqual(api.cancellation_preview(name)["estimated_fee"], cuenta)
				self.assertEqual(api.cancel_reservation(name)["fee"], cuenta)
				self.assertEqual(self.cargo(name), (1810.0, tasa, cuenta))
			with self.subTest("no llegar", documento=documento), \
					patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True):
				name = self.total(1810, getdate(nowdate()), 4)
				if documento:
					api.declare_residence(name, documento)
				self.assertEqual(eod_mark_no_show(name)["fee_amount"], 1810.0)
				self.assertEqual(self.cargo(name), (1810.0, tasa, cuenta))

	# --- lo que pagó la plataforma ---

	def test_airbnb_pago_lo_que_vendio_y_el_iva_del_documento_queda_pendiente(self):
		conn, ref, hoy = self.conexion(), f"UY438-{uuid.uuid4().hex[:8]}", getdate(nowdate())
		airbnb = {"canal": "Airbnb", "cobra": "ota", "llegada": hoy, "noche": "452.50"}
		name = self.booking("new", ref, conn, noches=4, **airbnb)
		frappe.db.set_value("Guest", self.res(name).guest, {"id_type": "Passport", "id_number": "UY438",
		                                                    "uy_document_country": "Uruguay"})

		def core(doc, timeout=None):
			"""Lo que contesta core con el documento uruguayo en temporada, caiga hoy donde caiga."""
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(10) for r in doc.night_rates})
			return {}

		def pagado() -> list[float]:
			return [float(p.amount) for p in frappe.get_doc("Folio", guest_folio(name)).payments
			        if p.mode == "OTA Prepaid"]

		with patch.object(connector, "adjust_iva", side_effect=core):
			api.check_in(name, room=self.room)
			self.assertEqual(self.importes(name), (1810.0, 181.0, 1991.0))
			self.assertEqual(pagado(), [1810.0])  # apuntaba 1.991 y el IVA no se pedía a nadie
			self.assertAlmostEqual(float(api._checkout_projection([name])[name].due), 181, places=2)
			# una noche más en Airbnb, con el huésped en casa: 2.262,50
			self.booking("modified", ref, conn, noches=5, total="2262.50", **airbnb)
		self.assertEqual(self.importes(name), (2262.5, 226.25, 2488.75))
		self.assertEqual(pagado(), [1810.0, 452.5])
		self.assertEqual(post_remaining_nights(self.res(name)), 5)
		self.assertAlmostEqual(float(frappe.db.get_value("Folio", guest_folio(name), "balance")), 226.25, places=2)

	def test_lo_que_cobra_la_plataforma_de_una_reserva_a_mano_es_lo_escrito_y_el_iva_se_debe_en_el_hotel(self):
		"""L45-1: con el precio por noche escrito (o el de la tarifa), el 10 % del residente se daba por cobrado por Airbnb."""
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		for numero in range(2, 14):
			make_room(PROP, self.rt, f"T1{numero:02d}")
		llegada = _proximo(11, 15)  # una noche sin IVA y otra con él
		noches = [str(llegada), str(llegada + timedelta(days=1))]
		a_mano = [{"date": noche, "price": 500} for noche in noches]
		datos = {"property": PROP, "check_in_date": noches[0], "check_out_date": str(llegada + timedelta(days=2)),
		         "guest_name": "UT L45-1", "booked_via": "Airbnb"}

		def mira(name: str, cobro: float, iva: float) -> None:
			res = self.res(name)
			self.assertEqual((res.ota_collect, float(res.amount_after_tax)), (cp.PLATFORM, cobro + iva))
			self.assertEqual((cp.paid_at_booking(res), cp._platform_line(res), cp.left_to_take_here(res)), (cobro, cobro, iva))
			dinero = api._stay_balances([name])[name]
			self.assertEqual((dinero["total"], dinero["paid"], dinero["due"]), (cobro + iva, cobro, iva))
			with self.assertRaisesRegex(frappe.ValidationError, "already collects"):
				cp.refuse_platform_money(name, iva + 0.01)
			if iva:
				cp.refuse_platform_money(name, iva)

		for caso, precio, cobro, iva in (
				("las noches, escritas", {"night_prices": a_mano}, 1000, 50),
				("el total, escrito", {"ota_total": 1000}, 1000, 50),
				("la tarifa", {}, 300, 15),
				("la tarifa, con huésped adicional", {"over_capacity_charge": 20, "over_capacity_reason": "UT",
				                                      "over_capacity_guests": 1}, 340, 17)):
			with self.subTest(caso):
				alta = {**datos, "room_type": self.rt, "ota_ref": f"UY451-{uuid.uuid4().hex[:8]}", **precio}
				al_reservar = api.create_booking(**alta, tax_resident="1")["reservation"]
				mira(al_reservar, cobro, iva)
				if "ota_total" not in precio:  # lo que dice la cotización antes de guardar
					cotiza = {k: v for k, v in precio.items() if k in ("night_prices", "over_capacity_charge")}
					antes = api.get_quote(PROP, self.rt, noches[0], datos["check_out_date"], tax_resident="1", **cotiza)
					self.assertEqual((antes["amount_after_tax"], antes["residence_tax"]), (cobro + iva, iva))
				despues = api.create_booking(**{**alta, "ota_ref": f"UY451-{uuid.uuid4().hex[:8]}"})["reservation"]
				mira(despues, cobro, 0)
				api.declare_residence(despues, "1")
				mira(despues, cobro, iva)
		with self.subTest("varias habitaciones"):
			hechas = api.create_group_booking(
				**datos, group_name="UT L45-1", ota_ref=f"UY451-{uuid.uuid4().hex[:8]}", tax_resident="1",
				rooms=[{"room_type": self.rt, "count": 2, "night_prices": a_mano}])["created"]
			self.assertEqual(len(hechas), 2)
			for name in hechas:
				mira(name, 1000, 50)

	# --- la plataforma cambia el precio con el uruguayo en casa ---

	def test_el_iva_del_uruguayo_en_casa_sigue_al_precio_que_cambia_la_plataforma(self):
		"""Entra sin IVA y sin cambiar las fechas de la reserva: se quedaba en 660, 840 y 780 (HR-451)."""
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		frappe.clear_document_cache("Property", PROP)
		conn, hoy = self.conexion(), getdate(nowdate())

		def core(doc, timeout=None):
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(10) for r in doc.stay_night_rows()})
			return {}

		for caso, noches, total, hotel, cambio, responde, queda in (
				("solo el precio", 3, 630, 3, (3, 660), core, (660.0, 66.0, 726.0)),
				("solo el precio, con core caído", 3, 630, 3, (3, 660), RuntimeError("core"), (660.0, 66.0, 726.0)),
				("las dos alargan lo mismo", 2, 420, 4, (4, 840), core, (840.0, 84.0, 924.0)),
				("el hotel tiene noches suyas", 2, 420, 4, (2, 450), core, (750.0, 75.0, 825.0))):
			with self.subTest(caso):
				ref = f"UY451-{uuid.uuid4().hex[:8]}"
				name = self.booking("new", ref, conn, llegada=hoy, noches=noches, total=f"{total}.00", noche="210.00")
				frappe.db.set_value("Guest", self.res(name).guest, {"id_type": "Passport", "id_number": "UY451",
				                                                    "uy_document_country": "Uruguay"})
				with patch.object(connector, "adjust_iva", side_effect=core):
					api.check_in(name, room=make_room(PROP, self.rt, ref))
					if hotel != noches:
						res = self.res(name)
						res.check_out_date = hoy + timedelta(days=hotel)
						res.save(ignore_permissions=True)
				# con core caído decide el calendario de Kamra: en temporada, caiga hoy donde caiga
				with patch.object(connector, "adjust_iva", side_effect=responde), \
						patch.object(turismo, "en_alta_temporada", return_value=True):
					self.booking("modified", ref, conn, llegada=hoy, noches=cambio[0], total=f"{cambio[1]}.00",
					             noche=f"{cambio[1] / cambio[0]:.2f}")
				self.assertEqual(self.importes(name), queda)
				self.assertEqual({float(r.gst_rate) for r in self.res(name).stay_night_rows()}, {10.0})
				self.assertEqual(post_remaining_nights(self.res(name)), hotel)
				self.assertAlmostEqual(float(frappe.db.get_value("Folio", guest_folio(name), "grand_total")), queda[2],
				                       places=2)

	# --- la salida ---

	def dia(self, fecha: date | None) -> None:
		frappe.db.set_value("Property", PROP, "business_date", fecha)
		frappe.clear_document_cache("Property", PROP)

	def en_casa(self, total: float, pagado: float) -> str:
		"""Documento uruguayo, el total tecleado y `pagado` antes de llegar; ya en casa, con todas las noches cargadas y en el
		día de salida (irse antes es otra cosa: no paga las noches que no usa; HR-448, D-HR-65)."""
		self.dia(None)
		name = self.total(1810, getdate(nowdate()), 4)
		api.declare_residence(name, "1")
		self.cambia(name, total)
		api.record_advance(name, pagado, "Cash", reference="UT HR438 salida")
		frappe.db.set_value("Guest", self.res(name).guest, {"id_type": "Passport", "id_number": "UY438",
		                                                    "uy_document_country": "Uruguay"})
		api.check_in(name, room=make_room(PROP, self.rt, f"S{total:.0f}"))
		self.assertEqual(post_remaining_nights(self.res(name)), 4)
		self.dia(self.res(name).check_out_date)
		return name

	def saldo(self, name: str) -> tuple[float, float]:
		pos = settlement_position(name)
		return pos["owed"], pos["refund_due"]

	def sale(self, name: str) -> None:
		self.assertEqual(self.saldo(name), (0, 0))
		api.check_out(name)
		self.assertEqual(self.res(name).status, "Checked Out")

	def test_pagado_el_total_tecleado_la_salida_no_pide_ni_devuelve_medio_centimo(self):
		def core(doc, timeout=None):
			"""Lo que contesta core con el documento uruguayo en temporada, caiga hoy donde caiga."""
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(10) for r in doc.night_rates})
			return {}

		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True), \
				patch.object(connector, "adjust_iva", side_effect=core):
			# no hay neto en céntimos que con su 10 % dé 1.700 ni 1.600: las noches suman medio céntimo de menos o de
			# más, y la cuenta dice lo reservado (el redondeo del IVA, HR-461e)
			for total in (1700, 1600):
				with self.subTest(total=total):
					name = self.en_casa(total, total)
					self.assertEqual(float(frappe.db.get_value("Folio", guest_folio(name), "grand_total")), total)
					self.sale(name)
			with self.subTest("faltan 2 céntimos de verdad"):
				name = self.en_casa(1650, 1649.98)
				self.assertEqual(self.saldo(name), (0.02, 0))
				with self.assertRaisesRegex(frappe.ValidationError, "0.02"):
					api.check_out(name)
				api.add_folio_payment(guest_folio(name), "Cash", 0.02)
				self.sale(name)

	# --- lo que pide la web ---

	def test_lo_que_pide_la_web_sigue_al_total_aunque_recepcion_corrija_el_documento(self):
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		frappe.local.form_dict = frappe._dict()
		rt = make_room_type(PROP, "WEB", base_price=250, adults_capacity=2)
		for numero in ("W101", "W102", "W103"):
			make_room(PROP, rt, numero)
		# (cómo cobra la web, lo declarado, lo que corrige recepción, lo que pedía, lo que pide con un total de 990). Al
		# corregir el documento, lo que pide ya es el total nuevo, con su IVA (HR-444, B-4): 1.000 + 10 %
		for modo, declara, corrige, pedia, pide in (("Full online", "0", "1", 1100.0, 990.0),
		                                            ("Advance percent", "0", None, 500.0, 495.0),
		                                            ("Advance percent", "1", None, 550.0, 495.0)):
			with self.subTest(modo=modo, declara=declara):
				make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
				              booking_engine_enabled=1, booking_mode="Instant", booking_payment_mode=modo, hold_minutes=30,
				              advance_percent=50, registration_fee=0, cleaning_fee=0, booking_language="")
				name = residence.book(property=PROP, room_type=rt, check_in_date=str(self.enero),
				                      check_out_date=str(self.enero + timedelta(days=4)), guest_name="UT Precio Web",
				                      phone=f"+5989943{uuid.uuid4().int % 10000:04d}", adults=2,
				                      uy_resident=declara)["reservation"]
				if corrige:
					api.declare_residence(name, corrige)
				self.assertEqual(float(self.res(name).advance_due), pedia)
				self.cambia(name, 990)
				res = self.res(name)
				self.assertEqual((float(res.amount_after_tax), float(res.advance_due)), (990.0, pide))
