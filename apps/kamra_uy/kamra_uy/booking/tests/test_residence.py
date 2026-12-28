"""El 10 % de IVA del residente se cobra AL RESERVAR (HR-266, D-HR-47): la reserva en línea pregunta la residencia, el
servidor pone el IVA de cada noche (el que facturará core en el check-in) y, en el check-in, solo se apunta la diferencia
si el documento contradice lo declarado.

Las reservas se hacen por el book de kamra_uy (`residence.book`, la ruta de kamra.public_api.book) y, la del despacho,
por /api/method sin sesión, como la web.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate
from kamra.tests.audit_fixtures import (TODAY, AuditTestCase, d, ensure_user, make_guest, make_property, make_reservation,
                                        make_room, make_room_type)

from kamra_uy.booking import residence
from kamra_uy.fiscal import connector
from kamra_uy.fiscal.texts import desk_text
from kamra_uy.pure import turismo, uy_tax

PROP = "UT Residencia UY"
RUT = "21-999999-0016"


def _future(month: int, day: int) -> date:
	"""El próximo día/mes que quede al menos 2 días por delante (el book no admite llegadas pasadas)."""
	today = getdate(nowdate())
	for year in (today.year, today.year + 1):
		when = date(year, month, day)
		if when > today + timedelta(days=1):
			return when
	raise AssertionError("sin fecha")


def _easter() -> date:
	today = getdate(nowdate())
	return next(e for e in (turismo.domingo_de_pascua(y) for y in range(today.year, today.year + 3))
	            if e > today + timedelta(days=1))


class TestResidence(AuditTestCase):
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
		self.rt = make_room_type(PROP, "RES", base_price=100, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "R101")
		make_room(PROP, self.rt, "R102")
		form, lang = frappe.local.form_dict, getattr(frappe.local, "lang", None)
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		self.addCleanup(setattr, frappe.local, "lang", lang)
		frappe.local.form_dict = frappe._dict()
		self.ip = f"198.51.100.{uuid.uuid4().int % 254 + 1}"  # TEST-NET-2: la IP del huésped de las peticiones

	# --- ayudas ---

	def book(self, check_in: date, nights: int, resident) -> dict:
		return residence.book(property=PROP, room_type=self.rt, check_in_date=str(check_in),
		                      check_out_date=str(check_in + timedelta(days=nights)), guest_name="UT Persona Residencia",
		                      phone=f"+5989964{uuid.uuid4().int % 10000:04d}", adults=2, uy_resident=resident)

	def res(self, out: dict):
		return frappe.get_doc("Reservation", out["reservation"])

	def rates(self, res) -> list[float]:
		return [float(r.gst_rate) for r in sorted(res.night_rates, key=lambda r: str(r.stay_date))]

	def reservations(self) -> int:
		return frappe.db.count("Reservation", {"property": PROP})

	def limit_key(self, counter: str) -> bytes:
		"""La clave de redis del rate_limit de Frappe para `counter` (módulo.función) y la IP de las peticiones del test;
		se borra al acabar."""
		key = frappe.cache.make_key(f"rl:{counter}:{self.ip}") + b":3600"
		self.addCleanup(frappe.cache.delete, key)
		return key

	def dispatch(self, cmd: str, **form):
		"""Una petición POST de la web a /api/method/<cmd>, sin sesión y desde self.ip: una petición de werkzeug de
		verdad (con su host, que Kamra usa para la vuelta de la pasarela) y la IP que le pone Frappe a cada una
		(frappe.auth.HTTPRequest.set_request_ip: X-Forwarded-For, REMOTE_ADDR o, si no, 127.0.0.1). Con esa IP cuenta
		el rate_limit de Frappe; sin ella, el limitador rechaza toda petición («Either key, IP flag, or User flag is
		required»)."""
		from frappe.handler import execute_cmd
		from frappe.utils import get_url
		from werkzeug.test import EnvironBuilder

		request = EnvironBuilder(method="POST", base_url=get_url(), path=f"/api/method/{cmd}",
		                         environ_base={"REMOTE_ADDR": self.ip}).get_request()
		frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- la web llama sin sesión; tearDown vuelve a Administrator
		frappe.local.form_dict = frappe._dict({"cmd": cmd, **form})
		self.limit_key(cmd)  # el contador de esta IP no sobrevive al test
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "request_ip", request.remote_addr, create=True)):
			return execute_cmd(cmd)

	# --- el campo ---

	def test_el_campo_es_de_kamra_uy_y_nace_vacio(self):
		field = frappe.get_meta("Reservation").get_field(residence.FIELD)
		self.assertEqual(field.fieldtype, "Select")
		self.assertEqual(field.options.split("\n"), ["", uy_tax.RESIDENT, uy_tax.NON_RESIDENT])
		self.assertEqual(frappe.db.get_value("Custom Field", {"dt": "Reservation", "fieldname": residence.FIELD},
		                                     "module"), "Kamra UY")
		res = make_reservation(PROP, self.rt, d(3), d(5), source="Website")
		self.assertFalse(res.get(residence.FIELD))

	# --- book: la residencia es obligatoria ---

	def test_book_sin_residencia_se_rechaza_y_no_crea_nada(self):
		before = self.reservations()
		for value in (None, "", "2", "sí", "yes"):
			with self.assertRaises(residence.ResidenceRequiredError, msg=repr(value)):
				self.book(_future(11, 20), 2, value)
		self.assertEqual(self.reservations(), before)

	def test_el_motivo_sale_en_el_idioma_de_la_pagina(self):
		for lang in ("es", "pt", "en"):
			frappe.local.form_dict = frappe._dict({"_lang": lang})
			with self.assertRaises(residence.ResidenceRequiredError) as cm:
				self.book(_future(11, 20), 2, None)
			self.assertEqual(str(cm.exception), residence.MISSING[lang], lang)

	# --- el IVA de cada noche, al reservar ---

	def test_el_residente_paga_el_10_desde_el_16_de_noviembre_al_reservar(self):
		out = self.book(_future(11, 13), 6, "1")
		res = self.res(out)
		self.assertEqual(res.get(residence.FIELD), uy_tax.RESIDENT)
		self.assertEqual(self.rates(res), [0.0, 0.0, 0.0, 10.0, 10.0, 10.0])
		self.assertAlmostEqual(float(res.tax_amount), 30.0, places=2)
		self.assertAlmostEqual(float(res.amount_after_tax), 630.0, places=2)
		# lo que se cobra al reservar (Full online) es el total con su IVA, y lo dice book
		self.assertAlmostEqual(float(out["amount_after_tax"]), 630.0, places=2)
		self.assertAlmostEqual(float(out["advance_due"]), 630.0, places=2)
		self.assertAlmostEqual(float(res.advance_due), 630.0, places=2)
		self.assertEqual(out["uy_iva"], {"residence": "resident", "amount_before_tax": 600.0, "tax_amount": 30.0,
		                                 "amount_after_tax": 630.0, "iva_pct": 10.0, "iva_nights": 3,
		                                 "discount_amount": 0.0, "voucher_code": None})

	def test_el_extranjero_no_paga_iva(self):
		out = self.book(_future(11, 13), 6, "0")
		res = self.res(out)
		self.assertEqual(res.get(residence.FIELD), uy_tax.NON_RESIDENT)
		self.assertEqual(set(self.rates(res)), {0.0})
		self.assertAlmostEqual(float(out["advance_due"]), 600.0, places=2)
		self.assertEqual(out["uy_iva"], {"residence": "non_resident", "amount_before_tax": 600.0, "tax_amount": 0.0,
		                                 "amount_after_tax": 600.0, "iva_pct": 0.0, "iva_nights": 0,
		                                 "discount_amount": 0.0, "voucher_code": None})

	def test_el_domingo_de_pascua_lleva_iva_y_el_lunes_no(self):
		res = self.res(self.book(_easter(), 2, "1"))
		self.assertEqual(self.rates(res), [10.0, 0.0])
		self.assertAlmostEqual(float(res.amount_after_tax), 210.0, places=2)

	def test_el_estado_de_la_reserva_lleva_el_desglose(self):
		out = self.book(_future(11, 13), 6, "1")
		status = residence.booking_status(out["status_token"])
		self.assertEqual(status["uy_iva"], out["uy_iva"])
		self.assertAlmostEqual(float(status["amount_after_tax"]), 630.0, places=2)
		# HR-273: y su Room Type, por el que la web casa la ficha del resumen (no por el nombre)
		self.assertEqual(status["room_type"], self.rt)

	def test_cambiar_las_fechas_vuelve_a_poner_el_iva_de_las_noches(self):
		res = self.res(self.book(_future(11, 13), 2, "1"))
		self.assertEqual(self.rates(res), [0.0, 0.0])
		res.check_out_date = str(getdate(res.check_out_date) + timedelta(days=2))
		res.save(ignore_permissions=True)
		res.reload()
		self.assertEqual(self.rates(res), [0.0, 0.0, 0.0, 10.0])
		self.assertAlmostEqual(float(res.tax_amount), 10.0, places=2)

	def test_un_residente_con_rut_paga_todas_las_noches(self):
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Residencia SA",
		                          "gstin": RUT}).insert(ignore_permissions=True).name
		start = _future(7, 10)
		res = make_reservation(PROP, self.rt, str(start), str(start + timedelta(days=2)), source="Website",
		                       company=company, **{residence.FIELD: uy_tax.RESIDENT})
		self.assertEqual(self.rates(res), [10.0, 10.0])
		# sin RUT, en julio, nada
		res2 = make_reservation(PROP, self.rt, str(start), str(start + timedelta(days=2)), source="Website",
		                        **{residence.FIELD: uy_tax.RESIDENT})
		self.assertEqual(self.rates(res2), [0.0, 0.0])

	def test_una_reserva_sin_declaracion_sigue_sin_iva_hasta_el_check_in(self):
		res = make_reservation(PROP, self.rt, str(_future(11, 20)), str(_future(11, 20) + timedelta(days=2)),
		                       source="Website")
		self.assertEqual(set(self.rates(res)), {0.0})

	def test_una_propiedad_de_otro_pais_no_pregunta_nada(self):
		self.assertFalse(residence.applies("UT Propiedad Inexistente"))
		self.assertTrue(residence.applies(PROP))

	# --- el despacho de Frappe: /api/method, sin sesión ---

	def test_por_api_method_sin_sesion(self):
		start = _future(11, 13)
		form = {"property": PROP, "room_type": self.rt, "check_in_date": str(start),
		        "check_out_date": str(start + timedelta(days=6)), "guest_name": "UT Persona Residencia",
		        "phone": "+59899640001", "adults": "2", "_lang": "pt"}
		before = self.reservations()
		with self.assertRaises(residence.ResidenceRequiredError) as cm:
			self.dispatch("kamra.public_api.book", **form)
		self.assertEqual(str(cm.exception), residence.MISSING["pt"])
		self.assertEqual(self.reservations(), before)
		out = self.dispatch("kamra.public_api.book", uy_resident="1", **form)
		self.assertEqual(frappe.db.get_value("Reservation", out["reservation"], residence.FIELD), uy_tax.RESIDENT)
		self.assertAlmostEqual(float(out["advance_due"]), 630.0, places=2)
		status = self.dispatch("kamra.public_api.booking_status", token=out["status_token"])
		self.assertEqual(status["uy_iva"]["tax_amount"], 30.0)
		self.assertFalse(frappe.flags.get(residence.FLAG))  # la declaración no se queda para la siguiente petición

	def test_el_limite_de_book_cuenta_la_reserva_de_la_residencia(self):
		"""El rate_limit de kamra.public_api.book (20 por hora y por IP) sigue contando por la ruta de kamra_uy, con su
		mismo contador: la reserva lo sube en uno y, con el cupo lleno, no se crea ninguna."""
		start = _future(11, 13)
		form = {"property": PROP, "room_type": self.rt, "check_in_date": str(start),
		        "check_out_date": str(start + timedelta(days=2)), "guest_name": "UT Persona Residencia",
		        "phone": "+59899640002", "adults": "2", "uy_resident": "1"}
		key = self.limit_key("kamra.public_api.book")
		self.assertEqual(int(frappe.cache.get(key) or 0), 0)
		self.dispatch("kamra.public_api.book", **form)
		self.assertEqual(int(frappe.cache.get(key)), 1)
		frappe.cache.setex(key, 3600, 20)
		before = self.reservations()
		with self.assertRaises(frappe.RateLimitExceededError):
			self.dispatch("kamra.public_api.book", **form)
		self.assertEqual(self.reservations(), before)

	def test_los_hooks_llevan_a_la_residencia(self):
		self.assertEqual(frappe.override_whitelisted_method("kamra.public_api.booking_status"),
		                 "kamra_uy.booking.residence.booking_status")
		self.assertEqual(frappe.override_whitelisted_method("kamra.public_api.book"), "kamra_uy.booking.residence.book")
		self.assertIn(residence.booking_status, frappe.guest_methods)
		self.assertIn(residence.book, frappe.guest_methods)
		# HR-275: la vitrina es la de Kamra tal cual; la búsqueda, la de Kamra con el presupuesto por coste de HR-337
		self.assertEqual(frappe.override_whitelisted_method("kamra.public_api.showcase"), "kamra.public_api.showcase")
		self.assertEqual(frappe.override_whitelisted_method("kamra.public_api.search_stay"),
		                 "kamra_uy.booking.stay_search.search_stay")

	# --- el check-in: solo la diferencia, si el documento contradice lo declarado ---

	def check_in(self, declared: str, core_rate: float):
		"""Una reserva web de hoy a pasado mañana con lo declarado; en el check-in, core contesta `core_rate` por noche.
		El huésped trae el documento del país que decide la tasa (HR-346: sin el país del documento no hay check-in)."""
		guest = make_guest("UT Huésped Residencia", id_type="Passport", id_number="X1",
		                   uy_document_country="Uruguay" if core_rate else "Argentina")
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, source="Website", guest=guest,
		                       **{residence.FIELD: declared})

		def fake_core(doc, timeout=None):
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(str(core_rate))
			                                 for r in doc.night_rates})
			return {}

		with patch.object(connector, "adjust_iva", side_effect=fake_core):
			res.status = "Checked In"
			res.save(ignore_permissions=True)
		return res

	def notes(self, res) -> list[str]:
		folios = frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
		return frappe.get_all("Comment", filters={"reference_doctype": ["in", ["Folio", "Reservation"]],
		                                          "reference_name": ["in", [*folios, res.name]],
		                                          "comment_type": "Comment"}, pluck="content")

	def test_si_el_documento_confirma_lo_declarado_no_hay_nada_que_cobrar(self):
		res = self.check_in(uy_tax.NON_RESIDENT, 0)
		self.assertAlmostEqual(float(res.tax_amount), 0.0, places=2)
		self.assertEqual([n for n in self.notes(res) if "IVA" in n], [])

	def test_si_el_documento_dice_residente_el_folio_apunta_lo_que_falta_cobrar(self):
		res = self.check_in(uy_tax.NON_RESIDENT, 10)
		self.assertAlmostEqual(float(res.tax_amount), 20.0, places=2)
		notes = [n for n in self.notes(res) if "IVA" in n]
		self.assertEqual(len(notes), 1, notes)
		self.assertIn(residence.COLLECT_WORD, notes[0])
		self.assertIn("20", notes[0])
		# recepción lee lo que declaró con las palabras de hoy, no el valor guardado (D-HR-74, HR-346)
		self.assertIn("«documento extranjero»", notes[0])
		folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest"})
		if folio:
			self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Folio", "reference_name": folio}))

	def test_hr514_un_choque_al_apuntar_la_diferencia_repite_el_check_in_entero(self):
		"""La base deshace la transacción entera, con sus puntos de vuelta: aquí, hasta el de antes de la petición."""
		from frappe.utils import get_url
		from kamra import api
		from werkzeug.test import EnvironBuilder

		frappe.db.set_value("Property", PROP, "business_date", d(0))
		frappe.clear_document_cache("Property", PROP)
		self.at(d(0), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api")
		guest = make_guest("UT Huésped Choque", id_type="Passport", id_number="X2", uy_document_country="Uruguay")
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, source="Website", guest=guest,
		                       **{residence.FIELD: uy_tax.NON_RESIDENT})
		deshace, cuenta, choques = frappe.db.rollback, residence._tax_with_extras, []

		def choca_una_vez(doc):
			if not choques:
				choques.append(1)
				deshace(save_point="ut_hr514")
				raise frappe.QueryDeadlockError("1020")
			return cuenta(doc)

		def core(doc, timeout=None):
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal("10") for r in doc.night_rates})
			return {}

		request = EnvironBuilder(method="POST", base_url=get_url(), path="/api/method/kamra.api.check_in").get_request()
		frappe.local.form_dict = frappe._dict({"cmd": "kamra.api.check_in"})
		frappe.db.savepoint("ut_hr514")
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(connector, "adjust_iva", side_effect=core),
		      patch.object(residence, "_tax_with_extras", choca_una_vez),
		      patch.object(frappe.db, "rollback", lambda *, save_point=None: deshace(save_point=save_point or "ut_hr514"))):
			api.check_in(res.name)
		self.assertEqual(choques, [1])
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In")
		self.assertEqual(len([n for n in self.notes(res) if "IVA" in n]), 1)

	def test_sin_la_foto_la_nota_dice_que_falta_la_foto(self):
		# HR-447: documento extranjero, como declaró, pero sin la copia core cobra el 10
		with patch.object(residence, "document_country", return_value="AR"):
			res = self.check_in(uy_tax.NON_RESIDENT, 10)
			[note] = [n for n in self.notes(res) if "IVA" in n]
			self.assertIn("falta la foto", note)
			self.assertIn("20", note)
			# sigue mientras falte y se quita sola al llegar
			residence.drop_photo_note(res.name)
			self.assertIn(note, self.notes(res))
			frappe.db.set_value("Guest", res.guest, "id_file", "/private/files/ut-foto.png")
			residence.drop_photo_note(res.name)
			self.assertNotIn(note, self.notes(res))

	def test_el_aviso_de_la_foto_dice_lo_que_se_suma_con_los_extras_y_el_huesped_de_mas(self):
		# 45j: 2 noches de 100, 30 de huésped de más por noche y un extra de 50: decía 26 y se sumaban 31
		from kamra import api
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Bici", "price": 50,
		                        "gst_rate": 22}).insert(ignore_permissions=True).name
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		frappe.db.set_value("Property", PROP, "business_date", d(0))
		frappe.clear_document_cache("Property", PROP)
		self.at(d(0), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api")
		said = lambda: residence.desk_residence(res.name)["photo_missing_tax"]
		total = lambda: float(api._stay_balance(res.name)["total"])

		def rules(doc, timeout=None):
			connector.apply_room_rates(doc, residence.iva_rates_in_house(doc))
			return {}

		with (patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True),
		      patch.object(connector, "adjust_iva", side_effect=rules),
		      patch.object(connector, "account_rates", side_effect=connector.booked_rates)):
			guest = make_guest("UT Huésped Sin Foto", id_type="Passport", id_number="X1", uy_document_country="Argentina")
			res = make_reservation(PROP, self.rt, d(0), d(2), source="Website", guest=guest, over_capacity_guests=1,
			                       over_capacity_charge=30, over_capacity_reason="UT", addons=[{
				                       "experience": extra, "description": "UT Bici", "qty": 1, "rate": 50, "amount": 50}],
			                       **{residence.FIELD: uy_tax.NON_RESIDENT})
			before = total()
			self.assertEqual((before, said()), (310.0, 31.0))
			api.check_in(res.name, room=self.room)
			self.assertEqual((round(total() - before, 2), said()), (31.0, 31.0))  # lo dicho, y en casa lo ya sumado
			[note] = [n for n in self.notes(res) if "IVA" in n]
			self.assertIn("31", note)  # la nota de la cuenta, lo mismo
			api.post_stay_charge(res.name, "Misc", "UT Minibar", 20)  # lo que se consume también lo lleva
			self.assertEqual((round(total() - before - 20, 2), said()), (33.0, 33.0))

	def test_el_aviso_de_la_foto_cuenta_el_iva_de_la_limpieza_y_la_mascota(self):
		# HR-504: 2 noches de 100 y una limpieza de 40 (o una mascota de 12): decía 20 y se sumaban 24 (o 21,20)
		from kamra import api
		frappe.db.set_value("Property", PROP, "business_date", d(0))
		self.at(d(0), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api")
		said = lambda: residence.desk_residence(res.name)["photo_missing_tax"]
		total = lambda: float(api._stay_balance(res.name)["total"])

		def rules(doc, timeout=None):
			connector.apply_room_rates(doc, residence.iva_rates_in_house(doc))
			return {}

		for n, (prop, pets, want) in enumerate((({"cleaning_fee": 40}, 0, 24.0), ({
				"cleaning_fee": 0, "pets_allowed": 1, "pet_charge": 12, "pet_charge_basis": "Per stay"}, 1, 21.2))):
			with (self.subTest(pets=pets), patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True),
			      patch.object(connector, "adjust_iva", side_effect=rules),
			      patch.object(connector, "account_rates", side_effect=connector.booked_rates)):
				frappe.db.set_value("Property", PROP, prop)
				frappe.clear_document_cache("Property", PROP)
				guest = make_guest(f"UT Sin Foto Limpieza {n}", id_type="Passport", id_number=f"X5{n}",
				                   uy_document_country="Argentina")
				res = make_reservation(PROP, self.rt, d(0), d(2), source="Website", guest=guest, pets=pets,
				                       **{residence.FIELD: uy_tax.NON_RESIDENT})
				before = total()
				self.assertEqual(said(), want)
				api.check_in(res.name, room=make_room(PROP, self.rt, f"L5{n}"))
				self.assertEqual((round(total() - before, 2), said()), (want, want))  # lo dicho es lo que se suma

	def test_la_nota_de_la_foto_se_va_tambien_con_el_check_in_deshecho(self):
		# HR-458: deshecho el check-in, la foto llega antes de volver a entrar
		from kamra.localization import guest_document_changed
		with patch.object(residence, "document_country", return_value="AR"):
			res = self.check_in(uy_tax.NON_RESIDENT, 10)
			[note] = [n for n in self.notes(res) if "IVA" in n]
			frappe.db.set_value("Reservation", res.name, "status", "Confirmed")
			guest_document_changed(reservation=res.name)
			self.assertIn(note, self.notes(res))  # sigue faltando
			frappe.db.set_value("Guest", res.guest, "id_file", "/private/files/ut-foto.png")
			guest_document_changed(reservation=res.name)
			self.assertNotIn(note, self.notes(res))

	def test_si_el_documento_dice_extranjero_el_folio_apunta_lo_que_hay_que_devolver(self):
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True):
			res = self.check_in(uy_tax.RESIDENT, 0)
		notes = [n for n in self.notes(res) if "IVA" in n]
		self.assertEqual(len(notes), 1, notes)
		self.assertIn(residence.REFUND_WORD, notes[0])
		self.assertIn("20", notes[0])



class TestResidenceAtTheDesk(AuditTestCase):
	"""HR-304: recepción ve y marca la residencia (al reservar por teléfono, en una reserva de plataforma y en el
	check-in), su cotización lleva el 10 % del residente como la web, y el check-in no se hace sin ella."""

	properties = (PROP,)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              advance_percent=0, registration_fee=0, cleaning_fee=0)
		self.rt = make_room_type(PROP, "RES", base_price=100, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "R101")
		for number in ("R102", "R103"):  # la reserva por teléfono hace tres en las mismas fechas
			make_room(PROP, self.rt, number)
		self.high = _future(11, 13)  # 3 noches sin IVA y 3 con él desde el 16 de noviembre

	def quote(self, resident):
		from kamra import api

		return api.get_quote(property=PROP, room_type=self.rt, check_in_date=str(self.high),
		                     check_out_date=str(self.high + timedelta(days=6)), adults=2, tax_resident=resident)

	def booking(self, resident, **kw):
		from kamra import api

		out = api.create_booking(property=PROP, room_type=self.rt, check_in_date=str(self.high),
		                         check_out_date=str(self.high + timedelta(days=6)), guest_name="UT Teléfono Residencia",
		                         phone=f"+5989963{uuid.uuid4().int % 10000:04d}", adults=2, tax_resident=resident,
		                         **kw)
		return frappe.get_doc("Reservation", out["reservation"])

	def rates(self, res) -> list[float]:
		return [float(r.gst_rate) for r in sorted(res.night_rates, key=lambda r: str(r.stay_date))]

	# --- la reserva por teléfono ---

	def test_la_cotizacion_de_recepcion_lleva_el_10_del_residente_como_la_web(self):
		plain, resident, foreign = self.quote(None), self.quote("1"), self.quote("0")
		self.assertNotIn("residence", plain)
		self.assertAlmostEqual(float(resident["tax_amount"]) - float(plain["tax_amount"]), 30.0, places=2)
		self.assertEqual([n["gst_rate"] for n in resident["nightly"]], [0.0, 0.0, 0.0, 10.0, 10.0, 10.0])
		self.assertEqual(resident["residence"], "resident")
		self.assertAlmostEqual(float(foreign["amount_after_tax"]), float(plain["amount_after_tax"]), places=2)
		self.assertEqual(foreign["residence"], "non_resident")

	def test_la_reserva_por_telefono_nace_con_lo_declarado_y_cobra_lo_cotizado(self):
		res = self.booking("1")
		self.assertEqual(res.get(residence.FIELD), uy_tax.RESIDENT)
		self.assertEqual(self.rates(res), [0.0, 0.0, 0.0, 10.0, 10.0, 10.0])
		self.assertAlmostEqual(float(res.amount_after_tax), float(self.quote("1")["amount_after_tax"]), places=2)
		self.assertEqual(self.booking("0").get(residence.FIELD), uy_tax.NON_RESIDENT)
		self.assertFalse(self.booking(None).get(residence.FIELD))

	def group(self, resident, **kw) -> list:
		"""Un grupo de dos habitaciones hecho por recepción en las mismas fechas que `quote`, con sus dos reservas."""
		from kamra import api

		out = api.create_group_booking(
			property=PROP, group_name="UT Grupo Residencia", check_in_date=str(self.high),
			check_out_date=str(self.high + timedelta(days=6)),
			rooms=[{"room_type": self.rt, "count": 2, "adults": 2, "children": 0}], guest_name="UT Grupo Residencia",
			phone=f"+5989963{uuid.uuid4().int % 10000:04d}", tax_resident=resident, **kw)
		self.assertEqual((len(out["created"]), out["skipped"]), (2, []))
		return [frappe.get_doc("Reservation", name) for name in out["created"]]

	def test_el_grupo_de_recepcion_nace_con_lo_declarado_y_cobra_lo_cotizado(self):
		make_room(PROP, self.rt, "R104")  # los dos grupos, en las mismas fechas
		for resident, declared, total in (("1", uy_tax.RESIDENT, 630.0), ("0", uy_tax.NON_RESIDENT, 600.0)):
			with self.subTest(resident=resident):
				self.assertAlmostEqual(float(self.quote(resident)["amount_after_tax"]), total, places=2)
				for res in self.group(resident):
					self.assertEqual((res.get(residence.FIELD), float(res.amount_after_tax)), (declared, total))

	def test_un_extra_elegido_al_reservar_se_pide_con_el_iva_con_que_se_cobra(self):
		"""L45-23: con el 22 % de la experiencia guardado, se pedían 61 por el de 50 y la cuenta cobraba 55 o 50."""
		from kamra import api
		from kamra.channel_payments import left_to_take_here

		self.high = _future(12, 10)  # seis noches al 10 %
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Bici", "price": 50,
		                        "gst_rate": 22}).insert(ignore_permissions=True).name
		said = lambda: float(api._stay_balance(res.name)["total"]) - float(res.reload().amount_after_tax)
		for resident, want in (("1", 55.0), ("0", 50.0)):
			with self.subTest(resident=resident):
				res = self.booking(resident, addons=[{"experience": extra, "qty": 1}], booked_via="Airbnb",
				                   ota_ref=f"UT-{uuid.uuid4().hex[:8]}", ota_total=600)
				self.assertEqual(said(), want)
				self.assertEqual(left_to_take_here(res), want + float(res.tax_amount))
				# la seña abre la cuenta y lo carga con esa misma tasa
				api.record_advance(res.name, want, "Cash", reference="UT")
				self.assertEqual(said(), want)
				# dice luego que su documento es del otro país: lo ya cargado lo sigue
				residence.declare(res.name, resident == "0")
				self.assertEqual(said(), 105.0 - want)

	def test_la_de_plataforma_tecleada_por_recepcion_suma_el_iva_a_lo_que_vendio(self):
		# como la que entra por el canal (HR-438): 900 vendidos y el 10 % de 3 de las 6 noches
		res = self.booking("1", booked_via="Booking.com", ota_ref=f"UT440-{uuid.uuid4().hex[:8]}", ota_total=900)
		self.assertEqual((float(res.amount_before_tax), float(res.tax_amount), float(res.amount_after_tax)),
		                 (900.0, 45.0, 945.0))
		# con varias habitaciones, cada una su parte de lo vendido y su IVA
		rooms = self.group("1", booked_via="Booking.com", ota_ref=f"UT440-{uuid.uuid4().hex[:8]}", ota_total=1800)
		self.assertEqual([float(r.amount_after_tax) for r in rooms], [945.0, 945.0])

	# --- lo que el hotel cobra aparte, desde que se reserva (HR-504) ---

	DEMAS = {"over_capacity_guests": 1, "over_capacity_charge": 30, "over_capacity_reason": "UT"}

	def stay(self, resident, foreign=False, **kw):
		"""Tres noches desde hoy (con IVA para el residente), con su documento delante."""
		from kamra import api

		out = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                         guest_name="UT Aparte", phone=f"+5989963{uuid.uuid4().int % 10000:04d}", adults=2,
		                         tax_resident=resident, **kw)
		res = frappe.get_doc("Reservation", out["reservation"])
		frappe.db.set_value("Guest", res.guest, {
			"uy_document_country": "Uruguay" if resident == "1" else "Argentina", "id_type": "Passport",
			"id_number": "UT504", "id_file": "/private/files/ut.png"})
		return res

	def sold(self, resident, **kw):
		return self.stay(resident, booked_via="Airbnb", ota_ref=f"UT504-{uuid.uuid4().hex[:8]}", ota_total=200,
		                 ota_commission_pct=15, **kw)

	def extra_bed(self):
		self.today()
		self.enterContext(patch.object(uy_tax.turismo, "en_alta_temporada", return_value=True))
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		frappe.clear_document_cache("Room Type", self.rt)

	def total(self, res) -> float:
		"""El de la ficha, que es también el del check-in y el del correo."""
		from kamra import api, checkin

		from kamra_uy.notifications import confirmation

		total = float(api._stay_balance(res.name)["total"])
		self.assertEqual(float(checkin.checkin_flow(res.name)["billing"]["stay_total"]), total)
		doc = frappe.get_doc("Reservation", res.name)
		self.assertEqual(confirmation._datos(doc, confirmation._property(doc), "es")["total"], total)
		return total

	def enters(self, res) -> float:
		from kamra import api

		with patch.object(connector, "adjust_iva", side_effect=RuntimeError("core caído")):
			api.check_in(res.name, room=self.room)
		total = float(api._stay_balance(res.name)["total"])
		frappe.db.set_value("Reservation", res.name, "status", "Cancelled")
		frappe.db.set_value("Room", self.room, "occupancy_status", "Vacant")
		return total

	def test_el_huesped_de_mas_de_una_plataforma_se_dice_desde_que_se_reserva(self):
		from kamra import channel_payments

		self.extra_bed()
		for resident, want in (("1", 319.0), ("0", 290.0)):
			for after in (False, True):
				with self.subTest(resident=resident, despues=after):
					res = self.sold(resident, **({} if after else self.DEMAS))
					if after:
						res.reload().update(self.DEMAS)
						res.save(ignore_permissions=True)
					res.reload()
					self.assertEqual(self.total(res), want)
					self.assertEqual((channel_payments._platform_took(res), float(res.commission_amount)), (200.0, 30.0))
					self.assertEqual(self.enters(res), want)

	def test_caja_mayor_cuenta_lo_que_la_cuenta_cobra_aparte(self):
		# Booking de un uruguayo con huésped de más: cuesta 319 y pagó 50. Lo que se puso en Caja Mayor, 269, es lo que
		# faltaba: no lleva los 50 dentro, también si después se acorta la estancia. Caja decía que costaba 229.
		from frappe.utils import now_datetime

		from kamra import api

		from kamra_uy.caja import saldo

		self.extra_bed()
		res = self.sold("1", **self.DEMAS).reload()
		api.record_advance(res.name, 50, "Cash", reference="UT504 caja")
		at = now_datetime()
		for shortened in (False, True):
			with self.subTest(acortada=shortened):
				if shortened:
					api.amend_stay(res.name, d(0), d(2), confirm_price=1)
					self.assertLess(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), 229)
				self.assertEqual(saldo._booked_then(res.name, at)[0], 319.0)
				self.assertEqual([saldo.seems_included(res.name, x, 1.0, None, None, at) for x in (269, 319)],
				                 [False, True])

	def test_quitado_antes_de_llegar_no_deja_su_iva(self):
		self.extra_bed()
		for resident, want in (("1", 220.0), ("0", 200.0)):
			with self.subTest(resident=resident):
				res = self.sold(resident, **self.DEMAS).reload()
				res.update({"over_capacity_guests": 0, "over_capacity_charge": 0})
				res.save(ignore_permissions=True)
				self.assertEqual((float(res.reload().amount_after_tax), self.total(res), self.enters(res)), (want,) * 3)

	def test_la_limpieza_y_la_mascota_del_residente_llevan_su_iva_al_cotizar(self):
		from kamra import api

		self.extra_bed()
		frappe.db.set_value("Room Type", self.rt, "base_price", 110)
		for prop, pets, want in (({"cleaning_fee": 40}, 0, 407.0), ({"cleaning_fee": 0, "pets_allowed": 1, "pet_charge": 12,
		                                                           "pet_charge_basis": "Per stay"}, 1, 376.2)):
			with self.subTest(pets=pets):
				frappe.db.set_value("Property", PROP, prop)
				frappe.clear_document_cache("Property", PROP)
				quote = api.get_quote(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3), adults=2,
				                      pets=pets, tax_resident="1")
				self.assertEqual((quote["amount_after_tax"], quote["totals"]["total"]), (want, want))
				self.assertAlmostEqual(sum(i["amount"] + i["tax_amount"] for i in quote["line_items"]), want, places=2)
				res = self.stay("1", pets=pets)
				self.assertEqual((self.total(res), self.enters(res)), (want, want))

	# --- una reserva ya hecha (la de una plataforma) ---

	def test_recepcion_declara_la_residencia_de_una_reserva_de_plataforma(self):
		from kamra import api

		res = make_reservation(PROP, self.rt, str(self.high), str(self.high + timedelta(days=6)), room=self.room,
		                       source="OTA")
		seen = api.reservation_detail(res.name)["residence"]
		# «basis»: lo que recepción pregunta es el país del documento (HR-361)
		self.assertEqual(seen, {"home_country": "Uruguay", "declared": None, "country": None, "can_declare": True,
		                        "missing": True, "photo_missing_tax": None, "basis": "document"})
		out = api.declare_residence(res.name, "1")
		self.assertEqual(out["declared"], "resident")
		# lo declarado pone el IVA de cada noche, pero para facturar falta el país del documento (HR-346)
		self.assertTrue(out["missing"])
		self.assertEqual(self.rates(frappe.get_doc("Reservation", res.name)), [0.0, 0.0, 0.0, 10.0, 10.0, 10.0])
		api.declare_residence(res.name, "0")
		self.assertEqual(set(self.rates(frappe.get_doc("Reservation", res.name))), {0.0})
		with self.assertRaises(frappe.ValidationError):
			api.declare_residence(res.name, "sí")
		frappe.db.set_value("Guest", res.guest, "uy_document_country", "Argentina")
		seen = api.reservation_detail(res.name)["residence"]
		self.assertEqual((seen["country"], seen["missing"]), ("Argentina", False))

	def test_con_el_huesped_en_casa_ya_no_se_declara_en_la_reserva(self):
		from kamra import api

		guest = make_guest("UT En Casa", uy_document_country="Argentina")
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, status="Checked In", guest=guest)
		self.assertFalse(api.reservation_detail(res.name)["residence"]["can_declare"])
		with self.assertRaises(frappe.ValidationError):
			api.declare_residence(res.name, "1")

	# --- el check-in ---

	def check_in(self, guest=None, **fields):
		# una habitación propia en cada llamada: un check-in rechazado deja su reserva en esas fechas
		room = make_room(PROP, self.rt, f"C{uuid.uuid4().hex[:5]}")
		res = make_reservation(PROP, self.rt, d(0), d(2), room=room, guest=guest, **fields)
		res.status = "Checked In"
		with patch.object(connector, "adjust_iva", return_value={}):
			res.save(ignore_permissions=True)
		return res

	def test_sin_el_pais_del_documento_no_hay_check_in(self):
		# HR-346: ni lo declarado al reservar ni el país de residencia dicen de dónde es un pasaporte
		for fields in ({}, {residence.FIELD: uy_tax.NON_RESIDENT}, {residence.FIELD: uy_tax.RESIDENT}):
			with self.assertRaises(residence.ResidenceRequiredError) as cm:
				self.check_in(make_guest("UT Sin País", id_type="Passport", residence_country="Uruguay"), **fields)
			self.assertEqual(str(cm.exception), desk_text(residence.CHECK_IN_NEEDS))

	def test_el_aviso_sale_en_el_idioma_del_panel(self):  # HR-519
		for lang, said in (("pt", "Antes do check-in"), ("es", "Antes del check-in"), ("es-UY", "Antes del check-in")):
			with self.subTest(lang), patch.object(frappe.local, "lang", lang), \
					self.assertRaisesRegex(residence.ResidenceRequiredError, said):
				self.check_in(make_guest("UT Sin País", id_type="Passport"))

	def test_con_el_pais_del_documento_o_una_cedula_si(self):
		self.assertEqual(self.check_in(make_guest("UT Con País", id_type="Passport",
		                                          uy_document_country="Brazil")).status, "Checked In")
		# la cédula es uruguaya: no se pregunta
		self.assertEqual(self.check_in(make_guest("UT Cédula", id_type="National ID")).status, "Checked In")

	def test_una_cedula_de_quien_puede_no_ser_uruguayo_se_pregunta(self):
		# HR-447: con otra nacionalidad, o declarado documento extranjero, la cédula puede ser la de su país
		for guest, fields in (({"nationality": "Paraguayan"}, {}),
		                      ({"nationality": "Uruguayan"}, {residence.FIELD: uy_tax.NON_RESIDENT})):
			with self.assertRaises(residence.ResidenceRequiredError):
				self.check_in(make_guest("UT Cédula Dudosa", id_type="National ID", **guest), **fields)

	# --- «Quién paga» lleva ya el IVA del documento, y a la salida no se debe nada (HR-458) ---

	def today(self):
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		frappe.db.set_value("Property", PROP, "business_date", TODAY)
		frappe.clear_document_cache("Property", PROP)

	def who_pays(self, flow) -> tuple:
		b = flow["billing"]
		return tuple(round(float(b[k]), 2) for k in ("stay_total", "advance_paid", "balance_due"))

	def in_and_out(self, res):
		"""Entra con lo que core decide con su documento (10 % por noche) y sale en su día
		sin deber ni que le deban nada."""
		from kamra import api

		def fake_core(doc, timeout=None):
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(10) for r in doc.night_rates})
			return {}

		with patch.object(connector, "adjust_iva", side_effect=fake_core):
			api.check_in(res.name)
			# irse antes es otra cosa: no paga las noches que no usa (HR-448, D-HR-65)
			frappe.db.set_value("Property", PROP, "business_date", res.check_out_date)
			frappe.clear_document_cache("Property", PROP)
			api.check_out(res.name)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")

	def test_dijo_extranjero_y_trae_documento_uruguayo(self):
		from kamra import api, checkin

		self.today()
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, source="Website",
		                       guest=make_guest("UT Dijo Extranjero", id_type="Passport", id_number="X1"),
		                       payment_policy="Full", advance_due=200, **{residence.FIELD: uy_tax.NON_RESIDENT})
		api.record_advance(res.name, 200, "Cash")
		self.assertEqual(self.who_pays(checkin.checkin_flow(res.name)), (200, 200, 0))
		notes = lambda: [n for n in frappe.get_all("Comment", pluck="content", filters={  # noqa: E731
			"comment_type": "Comment", "reference_name": ["in", [res.name, connector._guest_folio(res.name)]]})
		                 if n.startswith("IVA")]
		flow = checkin.save_guest_details(res.name, residence_country="Uruguay")
		self.assertEqual(self.who_pays(flow), (220, 200, 20))
		# el paso del pago lo pide, y la nota dice qué cambió
		self.assertEqual((flow["deposit"]["advance_due"], flow["deposit"]["satisfied"]), (20, False))
		self.assertIn("«documento extranjero»", "".join(notes()))
		# recepción se había equivocado: vuelve a lo de antes, sin nota
		self.assertEqual(self.who_pays(checkin.save_guest_details(res.name, residence_country="Argentina")), (200, 200, 0))
		self.assertEqual(notes(), [])
		checkin.save_guest_details(res.name, residence_country="Uruguay")
		api.record_advance(res.name, 20, "Cash")
		self.assertEqual(self.who_pays(checkin.checkin_flow(res.name)), (220, 220, 0))
		self.in_and_out(res)

	def test_el_uruguayo_de_una_plataforma_que_ya_cobro_debe_solo_su_iva(self):
		from kamra import api, checkin

		self.today()
		out = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(2),
		                         guest_name="UT Plataforma Cobrada", phone=f"+5989963{uuid.uuid4().int % 10000:04d}",
		                         adults=2, room=self.room, booked_via="Airbnb", ota_total=200,
		                         ota_ref=f"UT458-{uuid.uuid4().hex[:8]}")
		res = frappe.get_doc("Reservation", out["reservation"])
		res.db_set({"ota_collect": "OTA", "is_pay_at_hotel": 0})
		self.assertEqual(self.who_pays(checkin.checkin_flow(res.name)), (200, 200, 0))
		flow = checkin.save_guest_details(res.name, id_type="National ID", id_number="12345672")
		self.assertEqual(self.who_pays(flow), (220, 200, 20))
		# lo paga antes de entrar: es suyo, no de lo que cobró la plataforma
		api.record_advance(res.name, 20, "Cash")
		self.assertEqual(self.who_pays(checkin.checkin_flow(res.name)), (220, 220, 0))
		self.in_and_out(res)

	def test_sin_reserva_previa_se_cobra_con_el_iva_de_su_documento(self):
		from kamra import api, checkin

		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True):
			out = api.walk_in(property=PROP, room_type=self.rt, room=self.room, guest_name="UT Sin Reserva",
			                  check_out_date=str(getdate(nowdate()) + timedelta(days=1)), tax_resident="1",
			                  id_type="National ID", id_number="12345672", payment_mode="Cash", payment_amount=110,
			                  defer_check_in=1)
			self.assertEqual(float(out["amount_after_tax"]), 110)
			self.assertEqual(self.who_pays(checkin.checkin_flow(out["reservation"])), (110, 110, 0))

	def test_sin_reserva_previa_se_avisa_de_la_foto_antes_de_confirmar(self):
		"""81A: el total que ve recepción es el que se guarda, y si falta la foto del documento extranjero, lo que sumará el
		check-in se dice antes de confirmar. El número del documento no lo quita: la foto, sí."""
		from kamra import api

		def ficha(**kw):
			nombre = f"UT Foto {uuid.uuid4().hex[:8]}"
			g = frappe.get_doc({"doctype": "Guest", "first_name": nombre}).insert(ignore_permissions=True).name
			frappe.db.set_value("Guest", g, {"uy_document_country": "Argentina", **kw})
			return g

		foto = {"id_file": "/private/files/ut-81a.png"}
		numero = {"id_type": "Passport", "id_number": "AR81A001"}
		casos = (  # la ficha, lo declarado, lo que se teclea, la plataforma y lo que falta por la foto
			("nuevo", None, "0", {}, {}, 20),
			("nuevo, con número", None, "0", numero, {}, 20),
			("con ficha y número, sin foto", numero, "0", {}, {}, 20),
			("con foto", foto, "0", {}, {}, None),
			("con foto y número", {**foto, **numero}, "0", {}, {}, None),
			("documento uruguayo", None, "1", {}, {}, None),
			("vendida por una plataforma", None, "0", {}, {"booked_via": "Booking.com", "ota_total": 150}, 20),
		)
		ensure_user("ut-foto-81a@example.com", ["Front Desk"])
		hoy, sale = str(getdate(nowdate())), str(getdate(nowdate()) + timedelta(days=2))
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True):
			for i, (caso, datos, declarado, tecleado, via, falta) in enumerate(casos):
				with self.subTest(caso=caso):
					room, guest = make_room(PROP, self.rt, f"F{i}"), ficha(**datos) if datos else None
					pide = {"property": PROP, "room_type": self.rt, "check_out_date": sale, "guest": guest,
					        "tax_resident": declarado, "short_stay": 1}
					frappe.set_user("ut-foto-81a@example.com")  # nosemgrep: frappe-setuser -- el papel de recepción
					try:
						q = frappe.call(api.get_quote, check_in_date=hoy, arriving=1, booked_via=via.get("booked_via"), **pide)
						sin_llegar = frappe.call(api.get_quote, check_in_date=hoy, booked_via=via.get("booked_via"), **pide)
						out = api.walk_in(room=room, guest_name=f"UT Foto {i}", defer_check_in=1,
						                  **(via and {**via, "ota_ref": f"UT81A{i}"}), **tecleado, **pide)
					finally:
						frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
					self.assertEqual(q.get("photo_missing_tax"), falta)
					self.assertEqual(q.get("photo_missing_rates"), [10, 10] if falta else None)
					self.assertNotIn("photo_missing_tax", sin_llegar)  # la pestaña «Reserva» no cambia
					guardado = float(frappe.db.get_value("Reservation", out["reservation"], "amount_after_tax"))
					self.assertEqual(guardado, via.get("ota_total") or q["amount_after_tax"])
					# lo que dirá el check-in: en la de plataforma, sobre lo que vendió (lo reparte la ventana)
					dice = residence.desk_residence(out["reservation"])["photo_missing_tax"]
					self.assertEqual(dice, 15 if via else falta)

	def test_nadie_nace_uruguayo_sin_decirlo(self):
		# HR-458: con documento extranjero o sin decir nada, sin nacionalidad; la del documento, en cuanto se sabe
		from kamra import checkin
		from kamra.api import _find_or_create_guest

		def nationality(name):
			return frappe.db.get_value("Guest", name, "nationality")

		for declared, at_booking, country, at_desk in (
				(uy_tax.NON_RESIDENT, None, "Argentina", "Argentine"), (None, None, "Brazil", "Brazilian"),
				(uy_tax.RESIDENT, "Uruguayan", "Uruguay", "Uruguayan")):
			guest = _find_or_create_guest(f"UT Nace {country}", None, PROP)
			self.assertIsNone(nationality(guest))
			res = make_reservation(PROP, self.rt, d(0), d(2), guest=guest, room=make_room(
				PROP, self.rt, f"N{uuid.uuid4().hex[:5]}"), **({residence.FIELD: declared} if declared else {}))
			self.assertEqual(nationality(guest), at_booking)
			checkin.save_guest_details(res.name, nationality=at_booking or "", residence_country=country)
			self.assertEqual(nationality(guest), at_desk)

	def test_el_flujo_del_check_in_la_pide_y_la_guarda_en_el_huesped(self):
		from kamra import checkin

		guest = make_guest("UT Flujo Residencia")
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, guest=guest)
		flow = checkin.checkin_flow(res.name)
		self.assertIn("residence", flow["missing_required"])
		self.assertTrue(flow["vocabulary"]["asks_residence"])
		flow = checkin.save_guest_details(res.name, residence_country="ar")
		# el paso «residence» de Kamra guarda, en Uruguay, el país del DOCUMENTO (HR-346); la residencia no se toca
		self.assertEqual(frappe.db.get_value("Guest", guest, ["uy_document_country", "residence_country"]),
		                 ("Argentina", None))
		self.assertNotIn("residence", flow["missing_required"])
		self.assertEqual(flow["residence"]["country"], "Argentina")
		with self.assertRaises(frappe.ValidationError):
			checkin.save_guest_details(res.name, residence_country="Narnia")
