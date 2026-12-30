"""HR-561: el «Enlace de reserva» con precio a medida (kamra_uy/booking/enlace.py: fija_precio, precio, con_precio) y su
garantía en el servidor (residence.book y book_rooms con `precio`): el huésped paga el precio del enlace, al céntimo, con
una habitación y con varias; el residente suma su IVA (C2, D-HR-173); otras fechas, personas, habitaciones, otra
propiedad, un token cambiado o un cupón no reservan nada; y el enlace sirve para UNA reserva viva (C1).
82B: el enlace por menos noches que el mínimo («Permitir de todas formas»): solo con él se reserva por debajo, y caduca.
87A: recepción usa el generador entero; un agente de IA que actúa por ella no pone precios; Limpieza y Kamra Agent, nada.

Lo corre `bench run-tests --module kamra_uy.booking.tests.test_precio_enlace`.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import frappe
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime, nowdate
from kamra import public_api
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property, make_room, make_room_type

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


class TestEnlaceCorto(TestPrecioEnlace):
	"""82B: 3 noches en una temporada que pide 5, con la seña del 30 %."""

	def setUp(self):
		super().setUp()
		self.temporada = frappe.get_doc({
			"doctype": "Season", "property": PROP, "season_name": "UT Alta", "start_date": str(self.ci),
			"end_date": str(self.ci + timedelta(days=20)), "minimum_nights": 5, "advance_percent": 30,
			"adjustment_type": "Percent", "adjustment_value": 0, "price_adjustment_type": "Percent",
		}).insert(ignore_permissions=True)

	def corto(self, rooms, total, **kw) -> str:
		return self.fija(rooms, total, short_stay=1, **kw)

	def vence(self, token: str, minutos: int) -> None:
		frappe.db.set_value(enlace.OFERTA, {"token": token}, "expires_at", add_to_date(now_datetime(), minutes=minutos))

	def cae(self, reserva: str) -> None:
		frappe.db.set_value("Reservation", reserva, "hold_expires_on", add_to_date(now_datetime(), minutes=-5))
		expire_holds()

	def no_reserva(self, fn, *a, **kw) -> str:
		antes = self.reservas()
		with self.assertRaises(frappe.ValidationError) as e:
			fn(*a, **kw)
		self.assertEqual(self.reservas(), antes)
		return str(e.exception)

	def test_p1_sin_el_enlace_nadie_reserva_por_debajo_del_minimo(self):
		rooms = [(self.triple, 3), (self.doble, 2)]
		minimo = "at least 5 nights"
		self.assertIn(minimo, self.no_reserva(self.fija, [(self.doble, 2)], 330))
		def cerrado():
			for fn, a, kw in ((self.book, ("",), {}), (self.book_rooms, ("", rooms, 811.11), {})):
				self.assertIn(minimo, self.no_reserva(fn, *a, **kw))
				self.no_reserva(fn, *a, **kw, short_stay=1, kamra_agreed_short_stay=1)
			filas = public_api.search_rooms(PROP, str(self.ci), str(self.co), 2)["types"]
			self.assertEqual([(t["free"], t["minimum_nights"], t["by_guests"]) for t in filas], [(0, 5, {}), (0, 5, {})])
			self.assertFalse(any(f["available"] for f in public_api.search_stay(PROP, str(self.ci), str(self.co))))
			self.assertNotIn(public_api.AGREED_SHORT_STAY, frappe.flags)
		cerrado()
		token = self.corto([(self.doble, 2)], 330)
		cerrado()  # crear uno no abre nada
		self.assertEqual(enlace.precio(token)["state"], "ok")
		self.rechaza(self.book, token, adults=1)
		self.book(token)
		enlace.importe(PROP, str(self.ci), str(self.co), short_stay=1)
		enlace.habitaciones(PROP, str(self.ci), str(self.co), short_stay=1)
		cerrado()  # ni usarlo, ni un intento fallido, ni mirar los precios

	def test_p2_el_codigo_es_solo_para_lo_suyo_y_un_agente_no_lo_crea(self):
		token = self.corto([(self.doble, 2)], 330)
		self.rechaza(self.book, token, check_out_date=str(self.co - timedelta(days=1)))
		self.rechaza(self.book, token, check_in_date=str(self.ci + timedelta(days=1)))
		self.rechaza(self.book, token, adults=1)
		self.rechaza(self.book, token, room_type=self.triple)
		self.rechaza(self.book, token, voucher_code="PRECIO10")
		self.rechaza(self.book_rooms, token, [(self.doble, 1), (self.doble, 1)], 330)
		frappe.flags.kamra_agent_call = "MCP"
		self.addCleanup(frappe.flags.pop, "kamra_agent_call", None)
		antes = frappe.db.count(enlace.OFERTA, {"property": PROP})
		with self.assertRaises(frappe.PermissionError):
			self.corto([(self.doble, 2)], 330)
		self.assertEqual(frappe.db.count(enlace.OFERTA, {"property": PROP}), antes)

	def test_p3_una_y_varias_al_centimo_con_la_sena_y_el_iva(self):
		vistas = enlace.habitaciones(PROP, str(self.ci), str(self.co), 5)
		self.assertEqual((vistas["minimum_nights"], set(vistas["short_types"])), (5, {self.doble, self.triple}))
		self.assertEqual({t["free"] for t in vistas["types"]}, {0})
		self.assertEqual({t["free"] for t in enlace.habitaciones(PROP, str(self.ci), str(self.co), 5, short_stay=1)["types"]}, {4})
		cinco = enlace.habitaciones(PROP, str(self.ci), str(self.ci + timedelta(days=5)), 5)
		self.assertEqual((cinco["minimum_nights"], cinco["short_types"]), (None, []))
		(fila,) = enlace.importe(PROP, str(self.ci), str(self.co), room_type=self.doble, short_stay=1)["rooms"]
		self.assertEqual((fila["foreign"]["total"], fila["foreign"]["due"], fila["resident"]["total"]), (330.0, 99.0, 363.0))
		self.assertEqual(enlace.importe(PROP, str(self.ci), str(self.co))["reason"], {"code": "nights", "n": 5})

		token = self.corto([(self.doble, 2)], 330)
		self.assertNotEqual(token, self.corto([(self.doble, 2)], 330))  # cada uno es nuevo
		visto = enlace.precio(token)
		self.assertEqual((visto["state"], visto["total"], visto["due"], visto["resident_total"]), ("ok", 330.0, 99.0, 363.0))
		hecho = self.book(token, "1")
		self.assertEqual((hecho["status"], hecho["amount_after_tax"], hecho["advance_due"]), ("Pending Payment", 363.0, 108.9))
		self.assertEqual(frappe.db.get_value("Reservation", hecho["reservation"], "short_stay"), 1)

		rooms = [(self.triple, 3), (self.doble, 2)]
		varias = self.corto(rooms, "811.11")  # también con el precio cambiado
		visto = enlace.precio(varias)
		hecho = self.book_rooms(varias, rooms, visto["total"])
		habs = frappe.get_all("Reservation", {"group_booking": hecho["group_booking"]}, ["amount_after_tax", "short_stay"])
		self.assertEqual(sum(Decimal(str(h.amount_after_tax)) for h in habs), Decimal("811.11"))
		self.assertEqual([h.short_stay for h in habs], [1, 1])
		self.assertEqual(hecho["advance_due"], visto["due"])
		self.assertAlmostEqual(visto["due"], 243.33, delta=0.01)

	def test_p4_caduca_a_las_24_horas_o_al_acabar_el_dia_de_llegada(self):
		antes = now_datetime().replace(microsecond=0)
		hecho = enlace.fija_precio(PROP, str(self.ci), str(self.co), 2, json.dumps([{"room_type": self.doble, "guests": 2}]),
		                           330, short_stay=1)
		token, hasta = hecho["token"], get_datetime(hecho["expires_at"])
		self.assertRegex(hecho["expires_at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
		self.assertTrue(timedelta(hours=24) <= hasta - antes <= timedelta(hours=24, minutes=2), hasta - antes)
		self.assertEqual(get_datetime(frappe.db.get_value(enlace.OFERTA, {"token": token}, "expires_at")), hasta)
		self.assertEqual(str(enlace._vence(PROP, nowdate())), f"{nowdate()} 23:59:59")
		# caída sin pagar dentro del plazo: vuelve a servir
		self.cae(self.book(token)["reservation"])
		self.assertEqual(enlace.precio(token)["state"], "ok")
		# vencido con su reserva viva: la repetición del mismo envío es la suya; otro envío, o corregirla, no
		clave = uuid.uuid4().hex
		viva = self.book(token, idempotency_key=clave)
		self.vence(token, -1)
		self.assertEqual(self.book(token, idempotency_key=clave)["reservation"], viva["reservation"])
		self.rechaza(self.book, token, idempotency_key=uuid.uuid4().hex,
		             replaces=public_api.booking_status_token(viva["reservation"]))
		self.assertEqual(frappe.db.get_value("Reservation", viva["reservation"], "status"), "Pending Payment")
		self.assertEqual(enlace.precio(token)["state"], "used")
		self.cae(viva["reservation"])
		self.assertEqual(enlace.precio(token), {"state": "invalid"})
		self.rechaza(self.book, token)
		# en fechas que cumplen el mínimo no caduca, aunque se marque la casilla: es el de siempre
		largo = [PROP, str(self.ci), str(self.ci + timedelta(days=5)), 2, json.dumps([{"room_type": self.doble, "guests": 2}]), 500]
		uno, otro = enlace.fija_precio(*largo), enlace.fija_precio(*largo, short_stay=1)
		self.assertIsNone(uno["expires_at"])
		self.assertEqual(uno, otro)

	def test_p4b_de_madrugada_un_enlace_para_entrar_ahora(self):
		"""90A: con la noche en curso, hasta que el hotel cierra el día (aquí a las 06:00), sin permiso ni mínimo."""
		from frappe.utils import get_system_timezone
		from kamra import settings
		from kamra.scripts import seed_history
		from kamra.tests.audit_fixtures import TODAY, YESTERDAY

		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(TODAY, 4)
		frappe.db.set_value("Property", PROP, {"business_date": YESTERDAY, "minimum_nights": 5, "timezone": get_system_timezone()})
		settings.write_kv(PROP, "night_audit_time", "06:00")
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		frappe.clear_document_cache("Property", PROP)
		frappe.db.set_value("Room", {"property": PROP}, "housekeeping_status", "Clean")
		self.ci, self.co = getdate(YESTERDAY), getdate(TODAY)
		fechas = (PROP, YESTERDAY, TODAY)
		visto = enlace.habitaciones(*fechas, 2)
		self.assertEqual((visto["minimum_nights"], visto["short_types"], {t["free"] for t in visto["types"]}), (None, [], {4}))
		(fila,) = enlace.importe(*fechas, room_type=self.doble)["rooms"]
		self.assertEqual(fila["foreign"]["total"], 110.0)
		self.assertEqual(str(enlace._vence(PROP, YESTERDAY)), f"{TODAY} 06:00:00")
		token, otro = self.fija([(self.doble, 2)], 90), self.fija([(self.triple, 2)], 95)
		self.assertEqual(enlace.precio(token)["state"], "ok")
		hecho = self.book(token)
		self.assertEqual((hecho["status"], hecho["amount_after_tax"]), ("Pending Payment", 90.0))
		self.assertTrue(frappe.db.get_value("Reservation", hecho["reservation"], "room"))
		# la noche que empieza, sola, sigue con su mínimo
		manana = str(getdate(TODAY) + timedelta(days=1))
		self.assertEqual(enlace.importe(PROP, TODAY, manana)["reason"], {"code": "nights", "n": 5})
		seed_history.at(TODAY, 6)
		self.assertEqual(enlace.precio(otro)["state"], "past")
		self.assertEqual(enlace.importe(*fechas)["reason"], {"code": "past"})
		self.assertIn("already passed", self.no_reserva(self.book, otro, room_type=self.triple))

	def test_p5_lo_demas_sigue_frenando_y_la_web_dice_que_no_es_reembolsable(self):
		token = self.corto([(self.doble, 2)], 330)
		cierre = frappe.get_doc({"doctype": "Rate Restriction", "property": PROP, "restriction_name": "UT cierre",
		                         "start_date": str(self.ci), "end_date": str(self.ci), "closed_to_arrival": 1}).insert(
			ignore_permissions=True)
		self.assertEqual(enlace.precio(token)["state"], "full")
		self.assertIn("Arrivals are closed", self.no_reserva(self.book, token))
		self.no_reserva(self.corto, [(self.doble, 2)], 330)
		cierre.delete(ignore_permissions=True)
		# el mínimo, de una «Restricción de tarifa», en una temporada no reembolsable
		self.temporada.db_set({"minimum_nights": 0, "non_refundable": 1})
		frappe.get_doc({"doctype": "Rate Restriction", "property": PROP, "restriction_name": "UT mínimo", "min_nights": 5,
		                "start_date": str(self.ci), "end_date": str(self.ci)}).insert(ignore_permissions=True)
		frappe.clear_cache()
		for t in public_api.search_rooms(PROP, str(self.ci), str(self.co), 2)["types"]:
			self.assertEqual((t["free"], t["stay_rules"]["non_refundable"]), (0, 1))
			self.assertIn("late_cancel_days", t)
		self.assertEqual(enlace.importe(PROP, str(self.ci), str(self.co))["reason"], {"code": "nights", "n": 5})
		self.no_reserva(self.book, "")
		self.assertEqual(enlace.precio(token)["state"], "ok")
		self.assertEqual(self.book(token)["amount_after_tax"], 330.0)

	# --- quién (87A) ---

	def como(self, papel: str) -> None:
		usuario = f"ut-enlace-{papel.lower().replace(' ', '-')}@example.com"
		ensure_user(usuario, [papel])
		frappe.set_user(usuario)  # nosemgrep: frappe-setuser -- el papel que se prueba; vuelve a Administrator
		self.addCleanup(frappe.set_user, "Administrator")

	def test_p6_recepcion_usa_el_generador_entero(self):
		self.como("Front Desk")
		self.assertIn("PRECIO10", [c["code"] for c in enlace.contexto(PROP)["cupones"]])
		fechas = (PROP, str(self.ci), str(self.co))
		self.assertEqual(enlace.habitaciones(*fechas, short_stay=1)["minimum_nights"], 5)
		self.assertIsNone(enlace.importe(*fechas, short_stay=1)["reason"])
		self.assertEqual(enlace.precio(self.corto([(self.doble, 2)], 330))["state"], "ok")  # por menos noches
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- cambia la temporada
		self.temporada.db_set("minimum_nights", 0)
		frappe.clear_cache()
		self.como("Front Desk")
		token = self.fija([(self.doble, 2)], 300)  # con precio a medida
		self.assertEqual(frappe.db.get_value(enlace.OFERTA, {"token": token}, ["total", "owner"]),
		                 (300, "ut-enlace-front-desk@example.com"))
		self.assertEqual(self.book(token)["amount_after_tax"], 300.0)

	def test_p7_un_agente_por_recepcion_no_pone_precios(self):
		self.temporada.db_set("minimum_nights", 0)
		frappe.clear_cache()
		self.como("Front Desk")
		frappe.flags.kamra_agent_call = "MCP"
		self.addCleanup(frappe.flags.pop, "kamra_agent_call", None)
		with self.assertRaises(frappe.PermissionError):
			self.fija([(self.doble, 2)], 300)
		self.assertEqual(frappe.db.count(enlace.OFERTA, {"property": PROP}), 0)

	def test_p8_limpieza_y_kamra_agent_no_entran(self):
		fechas = (PROP, str(self.ci), str(self.co))
		for papel in ("Housekeeping", "Kamra Agent"):
			self.como(papel)
			for fn, a in ((enlace.contexto, (PROP,)), (enlace.importe, fechas), (enlace.habitaciones, fechas),
			              (self.fija, ([(self.doble, 2)], 300))):
				with self.subTest(papel=papel, fn=fn.__name__), self.assertRaises(frappe.PermissionError):
					fn(*a)
		self.assertEqual(frappe.db.count(enlace.OFERTA, {"property": PROP}), 0)


for _n in [n for n in dir(TestPrecioEnlace) if n.startswith("test_")]:
	setattr(TestEnlaceCorto, _n, None)  # las de TestPrecioEnlace, una vez
