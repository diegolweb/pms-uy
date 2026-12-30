"""El correo de confirmación de la reserva en línea (HR-227).

Al pasar a Confirmed por un pago una reserva Website con correo, kamra_uy encola UN correo al huésped en el idioma con
el que reservó (el `_lang` que manda la web a `book`, guardado en la Reservation al crearla), con fechas, habitación,
huéspedes, total pagado y los datos del hotel, y el aviso del IVA a residentes si alguna noche cae entre el 16 de
noviembre y el domingo de Pascua siguiente (D-HR-40; kamra_uy.pure.turismo, los mismos vectores que
web/src/booking/reglas.ts). Nunca un dato de la tarjeta; y si el correo no puede salir, la reserva se confirma igual.

Las reservas se hacen como las hace la web (`kamra.public_api.book`) y se pagan con el aviso firmado de core
(`kamra_uy.payments.webhook.receive`), con core como doble: ninguna prueba sale a la red.

Lo corre `bench run-tests --app kamra_uy` (o `--module kamra_uy.tests.test_confirmation_mail`).
"""

import email
import json
import re
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from email import policy
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime
from kamra import public_api
from kamra.tests.audit_fixtures import d, make_guest, make_property, make_reservation, make_room

from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.payments import webhook
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase, event, signed
from kamra_uy.pure import turismo

CORE = "http://core.example.com"
GUEST_MAIL = "huesped-confirmacion-ut@example.com"
HOTEL_MAIL = "hotel-confirmacion-ut@example.com"
HOTEL_PHONE = "+000 0000 0227"
HOTEL_ADDRESS = "Calle UT 227"
HOTEL_CITY = "Ciudad UT"
PAY_1 = "7a2b0c11-1111-4222-8333-555555555555"
# El aviso del IVA a quien ya reservó sin él, el `estado.iva` de reservar.md (84E, el fundador, 28-12: lo que falta se cobra
# en el check-in), literal también aquí.
IVA = {
	"es": "Los huéspedes con documento uruguayo deberán abonar el 10% de IVA adicional al momento del check-in, por las "
	      "noches entre el 16 de noviembre y Semana de Turismo. Ese 10% no está incluido en el precio de la reserva.",
	"pt": "Os hóspedes com documento uruguaio deverão pagar 10% de IVA adicional no momento do check-in, pelas noites entre "
	      "16 de novembro e a Semana de Turismo (Semana Santa). Esses 10% não estão incluídos no preço da reserva.",
	"en": "Guests with a Uruguayan ID or passport must pay an additional 10% VAT at check-in for nights between "
	      "November 16 and Tourism Week (Holy Week). This 10% is not included in the booking price.",
}
# Los textos de la web que el correo repite (texts.DE_LA_WEB), literales de web/content/{es,pt,en}/reservar.md: el
# contenedor de Kamra no tiene web/, así que la guarda vive aquí.
APPROVED = {
	"es": {"confirmada": "Reserva confirmada", "referencia": "Referencia", "llegada": "Llegada", "salida": "Salida",
	       "noches": "Noches", "habitacion": "Habitación", "huespedes": "Huéspedes", "total": "Total",
	       "pagado": "Pagado", "direccion": "Dirección", "contacto": "Contacto", "iva": IVA["es"]},
	"pt": {"confirmada": "Reserva confirmada", "referencia": "Referência", "llegada": "Chegada", "salida": "Saída",
	       "noches": "Noites", "habitacion": "Quarto", "huespedes": "Hóspedes", "total": "Total", "pagado": "Pago",
	       "direccion": "Endereço", "contacto": "Contato", "iva": IVA["pt"]},
	"en": {"confirmada": "Booking confirmed", "referencia": "Reference", "llegada": "Arrival", "salida": "Departure",
	       "noches": "Nights", "habitacion": "Room", "huespedes": "Guests", "total": "Total", "pagado": "Paid",
	       "direccion": "Address", "contacto": "Contact", "iva": IVA["en"]},
}


# --- la Semana de Turismo y el aviso del IVA (puro) ----------------------------------------------------------------


class TestTurismo(unittest.TestCase):
	def test_easter_sunday_is_computed(self):
		for anio, dia in [(2026, "2026-04-05"), (2027, "2027-03-28"), (2028, "2028-04-16"), (2029, "2029-04-01"),
		                  (2030, "2030-04-21"), (2031, "2031-04-13"), (2038, "2038-04-25"), (2285, "2285-03-22")]:
			with self.subTest(anio=anio):
				self.assertEqual(turismo.domingo_de_pascua(anio), date.fromisoformat(dia))

	def test_tourism_week_runs_monday_to_easter_sunday(self):
		for anio, (lunes, domingo) in {2026: ("2026-03-30", "2026-04-05"), 2027: ("2027-03-22", "2027-03-28"),
		                               2028: ("2028-04-10", "2028-04-16")}.items():
			with self.subTest(anio=anio):
				self.assertEqual(turismo.semana_de_turismo(anio), (date.fromisoformat(lunes), date.fromisoformat(domingo)))

	def test_high_season_is_16_november_to_easter_sunday_both_included(self):
		for noche, si in [("2026-11-15", False), ("2026-11-16", True), ("2026-12-31", True), ("2027-01-01", True),
		                  ("2027-03-28", True), ("2027-03-29", False), ("2026-04-05", True), ("2026-04-06", False),
		                  ("2028-04-16", True), ("2028-04-17", False), ("2027-07-01", False)]:
			with self.subTest(noche=noche):
				self.assertIs(turismo.en_alta_temporada(date.fromisoformat(noche)), si)

	def test_the_notice_goes_when_any_night_is_in_high_season(self):
		# los vectores de web/tests/unit/reglas.test.ts (avisoIvaResidentes): por noches, la salida no cuenta
		for llegada, salida, si in [
			("2026-11-14", "2026-11-16", False), ("2026-11-15", "2026-11-17", True),
			("2027-03-26", "2027-03-29", True), ("2027-03-29", "2027-04-02", False),
			("2026-04-04", "2026-04-06", True), ("2026-04-06", "2026-04-09", False),
			("2028-04-15", "2028-04-17", True), ("2028-04-17", "2028-04-20", False),
			("2027-01-08", "2027-01-11", True),
			("2027-11-10", "2027-11-16", False), ("2027-11-10", "2027-11-17", True),
		]:
			with self.subTest(llegada=llegada, salida=salida):
				self.assertIs(turismo.aviso_iva_residentes(llegada, salida), si)
				self.assertIs(turismo.aviso_iva_residentes(date.fromisoformat(llegada), date.fromisoformat(salida)), si)

	def test_no_nights_no_notice(self):
		self.assertIs(turismo.aviso_iva_residentes("2027-01-08", "2027-01-08"), False)
		self.assertIs(turismo.aviso_iva_residentes("2027-01-09", "2027-01-08"), False)

	def test_a_bad_date_is_refused(self):
		for mala in ("2027-02-30", "08/01/2027", "", None):
			with self.subTest(mala=mala), self.assertRaises((ValueError, TypeError)):
				turismo.aviso_iva_residentes(mala, "2027-03-01")


class TestFormato(unittest.TestCase):
	def test_amounts_like_the_web(self):
		# los vectores de web/tests/unit/reglas.test.ts (importe, D-S53-3)
		for valor, moneda, idioma, texto in [
			(1150, "USD", "es", "US$ 1.150"), (1265.5, "USD", "es", "US$ 1.265,50"), (1150, "USD", "pt", "US$ 1.150"),
			(1150, "USD", "en", "US$ 1,150"), (1265.5, "USD", "en", "US$ 1,265.50"), (390, "USD", "es", "US$ 390"),
			(1150, "UYU", "es", "$ 1.150"), (1234567.8, "EUR", "pt", "EUR 1.234.567,80"), (0, "USD", "en", "US$ 0"),
		]:
			with self.subTest(valor=valor, moneda=moneda, idioma=idioma):
				self.assertEqual(formato.importe(valor, moneda, idioma), texto)

	def test_dates_like_the_web(self):
		# fechaCorta de web/src/booking/reglas.ts: «Vie 8 ene 2027», con las tablas de fechas.dias y fechas.meses
		self.assertEqual(formato.fecha_corta("2027-01-08", "es"), "Vie 8 ene 2027")
		self.assertEqual(formato.fecha_corta(date(2027, 1, 8), "pt"), "Sex 8 jan 2027")
		self.assertEqual(formato.fecha_corta("2027-01-10", "en"), "Sun 10 Jan 2027")
		self.assertEqual(formato.fecha_corta("2031-04-01", "pt"), "Ter 1 abr 2031")

	def test_times_without_seconds(self):
		self.assertEqual(formato.hora("14:00:00"), "14:00")
		self.assertEqual(formato.hora(timedelta(hours=11)), "11:00")
		self.assertEqual(formato.hora(None), "")

	def test_every_language_has_every_text(self):
		claves = set(texts.TEXTOS["es"])
		for idioma in ("es", "pt", "en"):
			with self.subTest(idioma=idioma):
				self.assertEqual(set(texts.TEXTOS[idioma]), claves)
				self.assertTrue(all(isinstance(v, str) and v.strip() for v in texts.TEXTOS[idioma].values()))

	def test_the_approved_texts_are_those_of_hr_175(self):
		for idioma, aprobados in APPROVED.items():
			for clave, literal in aprobados.items():
				with self.subTest(idioma=idioma, clave=clave):
					self.assertEqual(texts.TEXTOS[idioma][clave], literal)
		self.assertEqual(set(texts.DE_LA_WEB), set(APPROVED["es"]))

	def test_the_vat_notice_of_a_booking_already_made_sends_to_the_check_in(self):
		# 84E (el fundador, 28-12): el correo sale con la reserva ya hecha y sin el IVA cobrado: se cobra en el check-in
		for idioma, literal in IVA.items():
			with self.subTest(idioma=idioma):
				self.assertEqual(texts.TEXTOS[idioma]["iva"], literal)
				self.assertIn("check-in", literal)
		self.assertIn("iva", texts.DE_LA_WEB)
		self.assertEqual(texts.FUENTES["iva"], "D-HR-48")
		# HR-282 (D-HR-48): ninguno queda a la espera del fundador
		self.assertEqual(set(texts.APROBADOS), set(texts.TEXTOS["es"]))


# --- el correo (Frappe) --------------------------------------------------------------------------------------------


def cuerpo(mail: dict) -> str:
	"""El <body> del HTML de un correo encolado (sin el <head>, que repite el asunto en su <title>)."""
	return mail["html"].split("</head>", 1)[-1]


class Core:
	"""El doble de CoreClient para `book`: solo el enlace de pago del folio."""

	def __init__(self):
		self.links = 0

	def __call__(self, base_url, api_key, *a, **k):
		return self

	def get(self, path):  # HR-444: antes de soltar una retenida, Kamra pregunta por su enlace
		return {"status": "pending", "expires_at": None, "pending_payment": None}

	def post(self, path, body, idempotency_key):
		if path.endswith("/cancel"):
			return {"status": "cancelled"}
		assert path == "/v1/payments/links", path
		self.links += 1
		return {"link_id": f"link-ut-{self.links}", "url": f"http://mp-mock:8080/checkout/v1/redirect?pref_id={self.links}"}


class TestConfirmationMail(CobrosCase):
	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              booking_engine_enabled=1, booking_mode="Instant", booking_payment_mode="Full online",
		              hold_minutes=30, advance_percent=0, registration_fee=0, cleaning_fee=0, booking_language="",
		              address_line=HOTEL_ADDRESS, city=HOTEL_CITY, phone=HOTEL_PHONE, email=HOTEL_MAIL,
		              checkin_time="14:00:00", checkout_time="11:00:00")
		frappe.db.set_value("Room Type", self.rt, {"base_price": 130, "adults_capacity": 2})
		make_room(PROP, self.rt, "M101")
		make_room(PROP, self.rt, "M102")
		conf = patch.dict(frappe.conf, {"hr_core_base_url": CORE})
		conf.start()
		self.addCleanup(conf.stop)
		double = patch("kamra_uy.payments.mercadopago.CoreClient", Core())
		double.start()
		self.addCleanup(double.stop)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		self.started = now_datetime() - timedelta(seconds=1)
		# el Error Log no se deshace con el rollback: los del test anterior (en ese segundo) no son de este
		self.earlier_logs = set(frappe.get_all("Error Log", filters={"creation": [">=", self.started]}, pluck="name"))
		self.outbox()

	# --- ayudas ---

	def book(self, lang: str | None = "pt", check_in: int = 20, nights: int = 3, mail: str = GUEST_MAIL) -> dict:
		"""Una reserva web retenida, como la hace la web: `book` con el `_lang` de la página, en una petición (Frappe
		fija frappe.local.lang al empezarla, frappe.auth.HTTPRequest.set_lang). Sin `lang`, fuera de una petición."""
		frappe.local.form_dict = frappe._dict({"_lang": lang} if lang else {})
		if lang:
			frappe.local.lang = frappe.translate.get_language()
		try:
			with patch.object(confirmation, "_in_request", return_value=bool(lang)):
				out = public_api.book(property=PROP, room_type=self.rt, check_in_date=d(check_in),
				                      check_out_date=d(check_in + nights), guest_name="UT Ana Confirmación",
				                      phone=f"+5989900{uuid.uuid4().int % 10000:04d}", email=mail, adults=2)
		finally:
			frappe.local.form_dict = frappe._dict()
			frappe.local.lang = "en"
		self.assertEqual(out["status"], "Pending Payment", out)
		return out

	def folio(self, reservation: str) -> str:
		return frappe.db.get_value("Folio", {"reservation": reservation, "folio_type": "Guest"}, "name")

	def pay(self, reservation: str, amount: float | None = None, **over) -> dict:
		folio = self.folio(reservation)
		amount = frappe.db.get_value("Reservation", reservation, "advance_due") if amount is None else amount
		body = event("payment.approved", folio, amount=f"{amount:.2f}",
		             link_id=frappe.db.get_value("Folio", folio, "payment_link_id"), **over)
		return webhook.receive(*signed(body))

	def mails(self, reservation: str) -> list[dict]:
		rows = frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": reservation},
		                      pluck="name", order_by="creation asc")
		out = []
		for name in rows:
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			html = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/html")
			text = next((p.get_content() for p in msg.walk() if p.get_content_type() == "text/plain"), "")
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]), "html": html,
			            "text": text, "reply_to": str(msg["Reply-To"] or "")})
		return out

	def error_logs(self) -> list:
		rows = frappe.get_all("Error Log", filters={"creation": [">=", self.started]},
		                      fields=["name", "method", "error", "reference_doctype", "reference_name"])
		return [r for r in rows if r.name not in self.earlier_logs]

	def status(self, reservation: str) -> str:
		return frappe.db.get_value("Reservation", reservation, "status")

	# --- el cableado ---

	def test_the_fields_are_installed_and_ensuring_them_again_changes_nothing(self):
		confirmation.ensure_fields()
		confirmation.ensure_fields()
		meta = frappe.get_meta("Reservation")
		lang = meta.get_field(confirmation.LANGUAGE_FIELD)
		sent = meta.get_field(confirmation.SENT_FIELD)
		self.assertEqual((lang.fieldtype, lang.read_only), ("Data", 1))
		self.assertEqual((sent.fieldtype, sent.read_only), ("Datetime", 1))
		self.assertEqual(frappe.db.count("Custom Field", {"dt": "Reservation", "fieldname": ["in", [
			confirmation.LANGUAGE_FIELD, confirmation.SENT_FIELD]], "module": "Kamra UY"}), 2)

	def test_the_hooks_call_it(self):
		events = frappe.get_hooks("doc_events")["Reservation"]
		self.assertIn("kamra_uy.notifications.confirmation.remember_language", events["before_insert"])
		self.assertIn("kamra_uy.notifications.confirmation.on_reservation_update", events["on_update"])
		for hook in ("after_install", "after_migrate"):
			with self.subTest(hook=hook):
				self.assertIn("kamra_uy.notifications.confirmation.ensure_fields", frappe.get_hooks(hook))

	def test_the_page_language_survives_act_as(self):
		"""Por qué se lee frappe.local.lang: `book` crea la reserva dentro de kamra.authz.act_as, que llama a
		frappe.set_user y vacía form_dict; el idioma que Frappe sacó de `_lang` al empezar la petición sigue en
		frappe.local.lang. Si Frappe o Kamra cambian esto, el correo saldría en el idioma de la propiedad."""
		from kamra.authz import act_as

		frappe.local.form_dict = frappe._dict({"_lang": "pt"})
		self.assertEqual(frappe.translate.get_language(), "pt")
		frappe.local.lang = "pt"
		try:
			with act_as(public_api.GUEST_AGENT):
				self.assertNotIn("_lang", frappe.local.form_dict)
				self.assertEqual(frappe.local.lang, "pt")
				with patch.object(confirmation, "_in_request", return_value=True):
					self.assertEqual(confirmation._page_language(), "pt")
				self.assertIsNone(confirmation._page_language(), "fuera de una petición, nada")
		finally:
			frappe.local.lang = "en"

	# --- el correo ---

	def test_paying_a_web_booking_queues_one_mail_to_the_guest_in_its_language(self):
		out = self.book("pt")
		res = out["reservation"]
		self.assertEqual(frappe.db.get_value("Reservation", res, confirmation.LANGUAGE_FIELD), "pt")
		self.assertEqual(self.mails(res), [], "retenida: aún no hay correo")
		self.assertEqual(self.pay(res)["status"], "Applied")
		self.assertEqual(self.status(res), "Confirmed")

		(mail,) = self.mails(res)
		t, a = texts.TEXTOS["pt"], APPROVED["pt"]
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(mail["subject"], t["asunto"].format(hotel=PROP))
		self.assertEqual(mail["reply_to"], HOTEL_MAIL)
		html = mail["html"]
		total = float(out["amount_after_tax"])
		for literal in (a["confirmada"], t["saludo"].format(nombre="UT Ana Confirmación"), t["intro"],
		                a["referencia"], res, a["llegada"], "Ter 1 abr 2031", a["salida"], "Sex 4 abr 2031",
		                a["noches"], a["habitacion"], frappe.db.get_value("Room Type", self.rt, "room_type_name"),
		                a["huespedes"], f"{formato.importe(total, 'USD', 'pt')} · {a['pagado']}",
		                a["direccion"], HOTEL_ADDRESS, HOTEL_CITY, a["contacto"], HOTEL_PHONE, HOTEL_MAIL,
		                t["horario"].format(entrada="14:00", salida="11:00"), t["ayuda"], t["despedida"].format(hotel=PROP)):
			with self.subTest(literal=literal):
				self.assertIn(literal, html)
		# 2031-04-01 a 04-04: la Semana de Turismo de 2031 acaba el domingo 13 de abril
		self.assertIn(IVA["pt"], html)
		self.assertIn(a["confirmada"], mail["text"])
		self.assertTrue(frappe.db.get_value("Reservation", res, confirmation.SENT_FIELD))
		# HR-398b: a qué correo salió queda para siempre, como huella (el enlace de una gestión de la IA va solo ahí)
		self.assertTrue(confirmation.went_to(res, GUEST_MAIL.upper()))
		self.assertFalse(confirmation.went_to(res, "otro-ut@example.com"))

	def test_hr522_si_se_agota_la_espera_al_guardar_el_correo_nadie_lee_que_todo_quedo_hecho(self):
		"""Quien llega sin reserva la tenía, y pagada, pero su correo no salía y nadie lo sabía: ahora la petición entera se
		deshace y recepción lee que no se guardó nada (kamra.lost_race)."""
		res = frappe.get_doc("Reservation", self.book("es")["reservation"])
		with (patch.object(confirmation, "encolar", side_effect=frappe.QueryTimeoutError("1205")),
		      self.assertRaises(frappe.QueryTimeoutError)):
			confirmation.send(res)
		self.assertTrue(confirmation.send(res))  # al volver a pulsar, sale
		self.assertEqual(len(self.mails(res.name)), 1)

	def test_spanish_and_english_bookings_get_their_own_language(self):
		for lang, check_in in (("es", 20), ("en", 30)):
			with self.subTest(lang=lang):
				res = self.book(lang, check_in=check_in)["reservation"]
				self.pay(res, payment_id=str(uuid.uuid4()))
				(mail,) = self.mails(res)
				t, a = texts.TEXTOS[lang], APPROVED[lang]
				self.assertEqual(mail["subject"], t["asunto"].format(hotel=PROP))
				for literal in (a["confirmada"], a["llegada"], a["salida"], a["habitacion"], a["huespedes"],
				                a["referencia"], a["direccion"], a["contacto"], t["intro"]):
					self.assertIn(literal, mail["html"])
				other = "pt" if lang == "es" else "es"
				self.assertNotIn(texts.TEXTOS[other]["intro"], mail["html"])

	def test_the_page_language_comes_in_any_case_and_an_unknown_one_falls_back(self):
		res = self.book("PT-br")["reservation"]
		self.assertEqual(frappe.db.get_value("Reservation", res, confirmation.LANGUAGE_FIELD), "pt")
		res = self.book("fr", check_in=30)["reservation"]
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.LANGUAGE_FIELD))
		self.pay(res, payment_id=str(uuid.uuid4()))
		(mail,) = self.mails(res)
		self.assertEqual(mail["subject"], texts.TEXTOS["es"]["asunto"].format(hotel=PROP))

	def test_without_the_page_language_the_property_language_is_used(self):
		frappe.db.set_value("Property", PROP, "booking_language", "en")
		res = self.book(None)["reservation"]
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.LANGUAGE_FIELD))
		self.pay(res)
		(mail,) = self.mails(res)
		self.assertEqual(mail["subject"], texts.TEXTOS["en"]["asunto"].format(hotel=PROP))

	def test_another_notice_never_sends_a_second_mail(self):
		res = self.book("es")["reservation"]
		body = event("payment.approved", self.folio(res), amount=f"{frappe.db.get_value('Reservation', res, 'advance_due'):.2f}")
		self.assertEqual(webhook.receive(*signed(body))["status"], "Applied")
		self.assertEqual(webhook.receive(*signed(body)), {"duplicate": True})  # el mismo aviso, otra vez
		self.assertEqual(len(self.mails(res)), 1)
		# HR-413 (C-2, el fundador, 03-12: «Pagos que no son a mano: Si»): OTRO pago sobre la ya confirmada manda SU
		# correo de pago, uno; nunca otra confirmación
		self.assertEqual(self.pay(res, amount=1, payment_id=str(uuid.uuid4()))["status"], "Applied")  # otro pago
		frappe.get_doc("Reservation", res).save(ignore_permissions=True)  # la reserva se guarda otra vez
		confirmada = texts.TEXTOS["es"]["asunto"].format(hotel=PROP)
		self.assertEqual([m["subject"] for m in self.mails(res)],
		                 [confirmada, texts.PAGO["es"]["asunto_pago"].format(hotel=PROP)])
		# ni aunque vuelva a retenida y se confirme otra vez
		from kamra.api import _confirm_status

		frappe.db.set_value("Reservation", res, "status", "Pending Payment")
		_confirm_status(frappe.get_doc("Reservation", res))
		self.assertEqual(self.status(res), "Confirmed")
		self.assertEqual(len(self.mails(res)), 2)
		self.assertEqual([m["subject"] for m in self.mails(res)].count(confirmada), 1)

	def test_the_vat_notice_only_when_a_night_is_in_high_season(self):
		# TODAY de los fixtures es 2031-03-12: la Semana de Turismo de 2031 acaba el 13-abr y la alta vuelve el 16-nov
		cases = [(40, 3, False),    # 21 a 24-abr-2031: fuera
		         (32, 3, True),     # 13 a 16-abr-2031: el check-in es el domingo de Pascua
		         (247, 3, True)]    # 14 a 17-nov-2031: el check-in, fuera; la noche del 16, dentro (D-HR-40)
		for check_in, nights, si in cases:
			with self.subTest(check_in=d(check_in)):
				self.assertIs(turismo.aviso_iva_residentes(d(check_in), d(check_in + nights)), si)
				res = self.book("es", check_in=check_in, nights=nights)["reservation"]
				self.pay(res, payment_id=str(uuid.uuid4()))
				(mail,) = self.mails(res)
				self.assertIs(IVA["es"] in mail["html"], si)

	def test_a_booking_made_past_midnight_to_arrive_now_says_so_to_the_guest_and_the_hotel(self):  # 90A
		"""Reservada a las 04:00 del 2-abr para la noche del 1: la fecha del calendario, nunca «hoy», lo que cuesta cancelarla y,
		al hotel, el aviso con la habitación en el asunto."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 7, "cancellation_fee": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		cases = (("es", 20, "Al llegar, en la madrugada del mié 2 abr 2031", "Mié 2 abr 2031, a las 11:00", "Check-out hasta las 11:00"),
		         ("pt", 30, "Ao chegar, na madrugada de sáb 12 abr 2031", "Sáb 12 abr 2031, às 11:00", "Check-out até as 11:00"),
		         ("en", 40, "On arrival, in the early hours of Tue 22 Apr 2031", "Tue 22 Apr 2031, by 11:00", "Check-out by 11:00"))
		for idioma, check_in, entrada, salida, horario in cases:
			with self.subTest(idioma=idioma):
				res = self.book(idioma, check_in=check_in, nights=1)["reservation"]
				room = frappe.db.get_value("Reservation", res, "room")
				frappe.db.set_value("Reservation", res, "creation", f"{d(check_in + 1)} 04:00:00", update_modified=False)
				self.pay(res, payment_id=str(uuid.uuid4()))
				(mail,) = self.mails(res)
				for texto in (entrada, salida, f">{horario}<", texts.CANCELACION[idioma]["fuera_de_plazo"].format(
						dias=texts.CANCELACION[idioma]["dias"].format(n=7))):
					self.assertIn(texto, mail["html"])
				self.assertNotIn("14:00", mail["html"])
				hotel = self.hotel_mails()[-1]["subject"]
				self.assertTrue(hotel.startswith(
					f"LLEGA AHORA, habitación {frappe.db.get_value('Room', room, 'room_number')} - Nueva Reserva: UT Ana"), hotel)

	def test_a_partial_payment_shows_the_total_and_what_was_paid(self):
		res = self.book("es")["reservation"]
		total = float(frappe.db.get_value("Reservation", res, "amount_after_tax"))
		self.pay(res, amount=100)
		self.assertEqual(self.status(res), "Confirmed")
		(mail,) = self.mails(res)
		a = APPROVED["es"]
		self.assertNotIn(f"{formato.importe(total, 'USD', 'es')} · {a['pagado']}", mail["html"])
		self.assertIn(formato.importe(total, "USD", "es"), mail["html"])
		self.assertIn(formato.importe(100, "USD", "es"), mail["html"])
		# sin pagar todo, no dice que se pagó el total; lo de la factura, siempre (23-11, el fundador)
		t = texts.TEXTOS["es"]
		self.assertNotIn(t["pagado_total"], mail["html"])
		self.assertIn(f'>{t["factura"]}<', mail["html"])

	def test_a_full_payment_says_so_and_that_the_invoice_comes_at_check_in(self):
		# el correo es el aviso del pago, no un comprobante fiscal: la factura se hace siempre en el check-in
		for idioma, check_in in (("es", 20), ("pt", 30), ("en", 40)):
			with self.subTest(idioma=idioma):
				res = self.book(idioma, check_in=check_in)["reservation"]
				self.pay(res, payment_id=str(uuid.uuid4()))
				(mail,) = self.mails(res)
				t = texts.TEXTOS[idioma]
				self.assertIn(f'>{t["pagado_total"]} {t["factura"]}<', mail["html"])
				# el texto plano puede partir la línea: se compara con los espacios normalizados
				self.assertIn(f'{t["pagado_total"]} {t["factura"]}', " ".join(mail["text"].split()))

	def test_no_card_data_anywhere(self):
		res = self.book("en")["reservation"]
		self.pay(res, mode="Tarjeta extranjera", card_country="AR")
		(mail,) = self.mails(res)
		folio = frappe.get_doc("Folio", self.folio(res))
		secrets = {PAY_1, folio.payment_link_id, "Tarjeta", "Mercado Pago"}
		secrets |= {p.reference for p in folio.payments} | {p.mode for p in folio.payments}
		for secret in secrets:
			with self.subTest(secret=secret):
				self.assertNotIn(secret, mail["html"])
				self.assertNotIn(secret, mail["text"])
				self.assertNotIn(secret, mail["subject"])

	def test_what_the_guest_typed_is_escaped(self):
		frappe.db.set_value("Room Type", self.rt, "room_type_name", "UT <b>Doble</b> & Co")
		res = self.book("es")["reservation"]
		self.pay(res)
		(mail,) = self.mails(res)
		self.assertNotIn("<b>Doble</b>", mail["html"])
		self.assertIn("&lt;b&gt;Doble&lt;/b&gt; &amp; Co", mail["html"])

	def test_no_mail_without_an_email_or_for_another_source(self):
		res = self.book("es", mail="")["reservation"]
		self.pay(res)
		self.assertEqual(self.status(res), "Confirmed")
		self.assertEqual(self.mails(res), [])

		from kamra.folio import open_folio

		guest = make_guest("UT Recepción", email="recepcion-ut@example.com")
		desk = make_reservation(PROP, self.rt, d(60), d(62), status="Held", guest=guest, source="AI Agent")  # web14: Walk-in es de recepción y, con BORRADORES_OK, sí recibe la suya (HR-374)
		folio = open_folio(desk)
		webhook.receive(*signed(event("payment.approved", folio, payment_id=str(uuid.uuid4()))))
		self.assertEqual(self.status(desk.name), "Confirmed")
		self.assertEqual(self.mails(desk.name), [])

	def test_the_desk_confirms_a_web_booking_without_money_and_both_mails_go_once(self):
		# HR-454 (G-2): a quien no pudo pagar en la web le llega su confirmación, que no dice que pagó
		from kamra.api import confirm_pending_reservation

		res = self.book("es")["reservation"]
		self.assertEqual(confirm_pending_reservation(res)["status"], "Confirmed")
		(mail,) = self.mails(res)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertIn(texts.BORRADORES["es"]["intro_recepcion"], mail["html"])
		for pago in (texts.TEXTOS["es"]["intro"], APPROVED["es"]["pagado"], texts.TEXTOS["es"]["pagado_total"]):
			self.assertNotIn(pago, mail["html"])
		self.assertEqual([m["subject"].split(":")[0] for m in self.hotel_mails()], ["Nueva Reserva"])
		frappe.get_doc("Reservation", res).save(ignore_permissions=True)
		self.assertEqual((len(self.mails(res)), len(self.hotel_mails())), (1, 1))

	def test_a_web_booking_born_confirmed_mails_the_guest_and_the_hotel_once(self):
		# HR-454 (G-2): un cupón del 100 %; Kamra guarda el correo del huésped después de crear la reserva
		from kamra_uy.booking import residence

		guest = make_guest("UT Cupón", email=GUEST_MAIL)
		res = make_reservation(PROP, self.rt, d(50), d(52), status="Confirmed", source="Website", guest=guest).name
		self.assertEqual((self.mails(res), self.hotel_mails()), ([], []))
		with patch.object(public_api, "book", lambda property, **k: {"reservation": res, "idempotent_replay": 0}):
			residence.book(property=PROP, uy_resident="0")
			residence.book(property=PROP, uy_resident="0")
		self.assertEqual([m["to"] for m in self.mails(res)], [[GUEST_MAIL]])
		self.assertEqual(len(self.hotel_mails()), 1)

	def test_a_mail_that_cannot_go_never_stops_the_confirmation(self):
		for name in frappe.get_all("Email Account", {"enable_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, {"enable_outgoing": 0, "default_outgoing": 0})
		frappe.local.outgoing_email_account = {}
		res = self.book("es")["reservation"]
		self.assertEqual(self.pay(res)["status"], "Applied")
		self.assertEqual(self.status(res), "Confirmed")
		self.assertEqual(self.mails(res), [])
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.SENT_FIELD))
		logs = [r for r in self.error_logs() if r.method == confirmation.LOG_TITLE]
		self.assertEqual(len(logs), 1, self.error_logs())
		self.assertEqual((logs[0].reference_doctype, logs[0].reference_name), ("Reservation", res))
		for secret in (GUEST_MAIL, PAY_1, "UT Ana"):
			self.assertNotIn(secret, logs[0].error or "")

	def test_a_desk_booking_made_with_the_guest_email_is_confirmed_to_that_email(self):
		"""HR-435: el correo escrito en la reserva nueva del panel (kamra.api.create_booking) está en el huésped antes de
		guardarla. Sin retención, la confirmación sale al crearla; con `hold_unpaid_desk_bookings` (lo del hotel), nace sin
		correo y sale al confirmarla."""
		from kamra import api, settings

		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		frappe.clear_document_cache("Property", PROP)
		self.addCleanup(settings.clear_cache, PROP)

		def desk(hold: int, check_in: int, mail: str) -> dict:
			settings.write_kv(PROP, "hold_unpaid_desk_bookings", hold)
			settings.clear_cache(PROP)
			return api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(check_in),
			                          check_out_date=d(check_in + 2), guest_name=f"UT Recepción {check_in}", adults=2,
			                          tax_resident="0", email=mail)

		out = desk(0, 20, "panel-ut@example.com")
		self.assertEqual(out["status"], "Confirmed")
		(mail,) = self.mails(out["reservation"])
		self.assertEqual(mail["to"], ["panel-ut@example.com"])

		out = desk(1, 30, "panel-retenida-ut@example.com")
		self.assertEqual(out["status"], "Pending Payment")
		self.assertEqual(self.mails(out["reservation"]), [])
		api._confirm_status(frappe.get_doc("Reservation", out["reservation"]))
		(mail,) = self.mails(out["reservation"])
		self.assertEqual(mail["to"], ["panel-retenida-ut@example.com"])

	# --- la copia del hotel (HR-408) ---

	def hotel_mails(self) -> list[dict]:
		"""Lo encolado en este test al correo de la Property: la copia del hotel, que no va atada a la reserva."""
		parents = frappe.get_all("Email Queue Recipient", {"recipient": HOTEL_MAIL}, pluck="parent")
		rows = frappe.get_all("Email Queue", {"name": ["in", parents or [""]], "creation": [">=", self.started]},
		                      pluck="name", order_by="creation asc")
		out = []
		for name in rows:
			msg = email.message_from_string(frappe.get_doc("Email Queue", name).message, policy=policy.default)
			html = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/html")
			out.append({"subject": str(msg["Subject"]), "html": html})
		return out

	def test_a_new_booking_also_mails_the_hotel_and_the_copy_never_stops_anything(self):
		"""HR-408: la web pagada, la que no puede salir y la nueva de una plataforma, con su modificación y la retenida."""
		# el rótulo de las solicitudes es el del campo de la web, `datos.solicitudes` de web/content/es/reservar.md
		self.assertEqual(confirmation.SOLICITUDES, "Solicitudes especiales")
		res = self.book("pt")["reservation"]  # el huésped, en portugués; la copia del hotel, siempre en español
		guest = frappe.db.get_value("Reservation", res, "guest")
		frappe.db.set_value("Guest", guest, "full_name", "UT  Ana\r\nConfirmación")  # nada de CR/LF en el asunto
		frappe.db.set_value("Reservation", res, {"guest_name": "UT  Ana\r\nConfirmación",
		                                         "special_requests": "Cuna & silla\nLlegamos tarde"})  # Frappe ya quita las etiquetas al guardar
		self.assertEqual(self.pay(res)["status"], "Applied")
		self.assertEqual(self.status(res), "Confirmed")
		(mail,) = self.mails(res)
		self.assertEqual((mail["to"], mail["subject"]), ([GUEST_MAIL], texts.TEXTOS["pt"]["asunto"].format(hotel=PROP)))
		self.assertNotIn(confirmation.SOLICITUDES, mail["html"], "el correo del huésped no cambia")
		(hotel,) = self.hotel_mails()
		# HR-416: el origen, al final del asunto; arriba del cuerpo, las solicitudes (una sola vez), no el origen
		self.assertEqual(hotel["subject"],
		                 "Nueva Reserva: UT Ana Confirmación - UT UYC - 01/04/2031-04/04/2031 - Origen: Web")
		self.assertNotIn("Origen:", cuerpo(hotel))  # el asunto también va en el <title> del HTML: se mira el cuerpo
		self.assertEqual(hotel["html"].count(confirmation.SOLICITUDES), 1)
		self.assertEqual(hotel["html"].count("Cuna &amp; silla"), 1)
		self.assertLess(hotel["html"].index("Cuna &amp; silla"), hotel["html"].index(APPROVED["es"]["confirmada"]))
		for literal in (APPROVED["es"]["confirmada"], texts.TEXTOS["es"]["intro"], res, HOTEL_ADDRESS,
		                confirmation.SOLICITUDES, "Cuna &amp; silla<br>Llegamos tarde"):
			with self.subTest(literal=literal):
				self.assertIn(literal, hotel["html"])
		self.assertTrue(frappe.db.get_value("Reservation", res, confirmation.HOTEL_FIELD))

		# la copia que no puede salir no frena nada: la reserva se confirma y el huésped recibe la suya
		res = self.book("es", check_in=30)["reservation"]
		with patch.object(confirmation, "compose_for_the_hotel", side_effect=RuntimeError):
			self.assertEqual(self.pay(res, payment_id=str(uuid.uuid4()))["status"], "Applied")
		self.assertEqual(self.status(res), "Confirmed")
		(mail,) = self.mails(res)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(len(self.hotel_mails()), 1)
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.HOTEL_FIELD))
		(log,) = [r for r in self.error_logs() if r.method == confirmation.HOTEL_LOG_TITLE]
		self.assertEqual((log.reference_doctype, log.reference_name), ("Reservation", res))
		self.assertIn("RuntimeError", log.error or "")

		# HR-408c: la Property sin correo es un ajuste, no un error: sin copia, sin Error Log y un aviso en el log del
		# proceso con solo el nombre de la reserva; la reserva se confirma y el huésped recibe la suya
		frappe.db.set_value("Property", PROP, "email", "")
		frappe.clear_document_cache("Property", PROP)
		res = self.book("es", check_in=40)["reservation"]
		with patch.object(frappe, "logger") as logger:
			self.assertEqual(self.pay(res, payment_id=str(uuid.uuid4()))["status"], "Applied")
		frappe.db.set_value("Property", PROP, "email", HOTEL_MAIL)
		frappe.clear_document_cache("Property", PROP)
		self.assertEqual(self.status(res), "Confirmed")
		(mail,) = self.mails(res)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(len(self.hotel_mails()), 1)
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.HOTEL_FIELD))
		self.assertEqual([r for r in self.error_logs() if r.reference_name == res], [])
		logger.assert_any_call("kamra_uy")
		logger.return_value.warning.assert_any_call(
			f"copia al hotel sin enviar: la Property no tiene correo ({res})")

		# una reserva nueva de una plataforma (como la crea kamra.channel_manager._apply_event): la copia del hotel, con
		# la entrada de las de recepción y nada del pago; al huésped, nada (les escribe la plataforma)
		ota = make_reservation(PROP, self.rt, d(60), d(62), status="Confirmed", source="OTA", channel="Expedia",
		                       ota_ref="UT-408-OTA", special_requests="Llegamos a las 23 h",
		                       guest=make_guest("UT Plataforma", email="plataforma-ut@example.com"))
		self.assertEqual(self.mails(ota.name), [])
		hotel = self.hotel_mails()[1]
		self.assertEqual(hotel["subject"],
		                 "Nueva Reserva: UT Plataforma - UT UYC - 11/05/2031-13/05/2031 - Origen: Expedia")
		self.assertNotIn("Origen:", cuerpo(hotel))
		self.assertLess(hotel["html"].index("Llegamos a las 23 h"),
		                hotel["html"].index(APPROVED["es"]["confirmada"]))
		self.assertIn(texts.BORRADORES["es"]["intro_recepcion"], hotel["html"])
		self.assertIn("Llegamos a las 23 h", hotel["html"])
		for pago in (texts.TEXTOS["es"]["intro"], APPROVED["es"]["pagado"], texts.TEXTOS["es"]["pagado_total"]):
			self.assertNotIn(pago, hotel["html"])
		# una modificación suya (la plataforma cambia las fechas) no encola otra
		doc = frappe.get_doc("Reservation", ota.name)
		doc.check_out_date = d(63)
		doc.save(ignore_permissions=True)
		self.assertEqual(len(self.hotel_mails()), 2)
		# la que entra retenida («Requested», sin sitio u otra moneda) avisa al entrar (HR-454), una vez: no al confirmarla
		held = make_reservation(PROP, self.rt, d(70), d(72), status="Requested", source="OTA", channel="Booking.com",
		                        ota_ref="UT-408-REQ", guest=make_guest("UT Retenida", email="retenida-ut@example.com"))
		self.assertEqual(len(self.hotel_mails()), 3)
		self.assertTrue(self.hotel_mails()[2]["subject"].startswith("Nueva Reserva sin confirmar: UT Retenida - "))
		self.assertIn(texts.RETENIDA["por_revisar"], self.hotel_mails()[2]["html"])
		self.assertNotIn(APPROVED["es"]["confirmada"], self.hotel_mails()[2]["html"])
		from kamra.api import confirm_pending_reservation

		self.assertEqual(confirm_pending_reservation(held.name)["status"], "Confirmed")
		frappe.get_doc("Reservation", held.name).save(ignore_permissions=True)
		self.assertEqual(len(self.hotel_mails()), 3)
		self.assertTrue(self.hotel_mails()[2]["subject"].endswith(" - Origen: Booking.com"))
		# sin solicitudes, la copia empieza como la del huésped
		self.assertNotIn(confirmation.SOLICITUDES, self.hotel_mails()[2]["html"])
		self.assertEqual(self.mails(held.name), [])
		# la de recepción sin correo del huésped se lleva la suya; y una reserva vieja (sin las marcas) que vuelve de
		# Checked In a Confirmed (kamra.api.reverse_check_in, el mismo guardado) no es una reserva nueva (HR-408b)
		desk = make_reservation(PROP, self.rt, d(80), d(82), source="Manual", guest=make_guest("UT Recepción 408"))
		self.assertEqual(len(self.hotel_mails()), 4)
		self.assertTrue(self.hotel_mails()[3]["subject"].endswith(" - Origen: Recepción"))
		frappe.db.set_value("Reservation", desk.name, {"status": "Checked In", confirmation.HOTEL_FIELD: None})
		doc = frappe.get_doc("Reservation", desk.name)
		doc.status = "Confirmed"
		with patch.dict(frappe.flags, {"kamra_status_transition": True}):
			doc.save(ignore_permissions=True)
		self.assertEqual(len(self.hotel_mails()), 4)

	# --- la copia al hotel de la cancelación (HR-417) ---

	def cancelled_copies(self) -> list[dict]:
		return [m for m in self.hotel_mails() if m["subject"].startswith("Reserva Cancelada: ")]

	def test_every_cancelled_booking_also_mails_the_hotel_once_from_the_web_or_a_platform(self):
		"""HR-417: la confirmada que se cancela, de la web o de una plataforma, manda UNA «Reserva Cancelada» al correo
		de la Property; lo que nunca se confirmó, ninguna; y el aviso al huésped (HR-374) sigue igual."""
		from kamra.api import _do_cancel
		from kamra.channel_manager import _release
		from kamra.reservation_state import expire_holds
		from frappe.utils import getdate

		from kamra_uy.notifications import cancelada

		with patch.object(cancelada, "get_system_timezone", return_value="UTC"):  # Uruguay, UTC-3 todo el año
			self.assertEqual(cancelada.cancelada_el("2031-04-01 02:30:00"),
			                 "Cancelada el 31/03/2031 a las 23:30 (hora de Uruguay).")

		# la de la web, pagada: su «Nueva Reserva»; al cancelarla, UNA «Reserva Cancelada» con arriba cuándo
		res = self.book("pt")["reservation"]
		frappe.db.set_value("Reservation", res, "special_requests", "Cuna")
		self.assertEqual(self.pay(res)["status"], "Applied")
		self.assertEqual(len(self.hotel_mails()), 1)
		_do_cancel(frappe.get_doc("Reservation", res), no_fee=True)
		self.assertEqual(self.status(res), "Cancelled")
		(copia,) = self.cancelled_copies()
		self.assertEqual(copia["subject"],
		                 "Reserva Cancelada: UT Ana Confirmación - UT UYC - 01/04/2031-04/04/2031 - Origen: Web")
		html = cuerpo(copia)
		cuando = cancelada.cancelada_el(frappe.db.get_value("Reservation", res, "cancelled_on"))
		self.assertIn(cuando, html)
		self.assertLess(html.index(texts.BORRADORES["es"]["cancelada"]), html.index(cuando))
		self.assertLess(html.index(cuando), html.index(confirmation.SOLICITUDES))
		self.assertLess(html.index(confirmation.SOLICITUDES), html.index(res))
		for fuera in (APPROVED["es"]["confirmada"], texts.TEXTOS["es"]["intro"], texts.TEXTOS["es"]["factura"],
		              "Origen:"):
			self.assertNotIn(fuera, html)
		self.assertTrue(frappe.db.get_value("Reservation", res, cancelada.HOTEL_FIELD))
		# el huésped: su confirmación y su aviso de cancelación (HR-374), los dos en su idioma, y nada más
		self.assertEqual([m["subject"] for m in self.mails(res)],
		                 [texts.TEXTOS["pt"]["asunto"].format(hotel=PROP),
		                  texts.BORRADORES["pt"]["asunto_cancelada"].format(hotel=PROP)])
		# la misma reserva guardada otra vez: ninguna más
		doc = frappe.get_doc("Reservation", res)
		doc.cancellation_note = "otro guardado"
		doc.save(ignore_permissions=True)
		self.assertEqual(len(self.cancelled_copies()), 1)

		# la de una plataforma, cancelada por la plataforma (kamra.channel_manager, por _do_cancel): UNA, sin nada del
		# pago; al huésped, nada
		ota = make_reservation(PROP, self.rt, d(90), d(92), status="Confirmed", source="OTA", channel="Booking.com",
		                       ota_ref="UT-417-OTA", guest=make_guest("UT Plataforma 417", email="ota-417-ut@example.com"))
		_do_cancel(frappe.get_doc("Reservation", ota.name), reason="Booked elsewhere", no_fee=True,
		           issue_credit_note=0)
		self.assertEqual(self.status(ota.name), "Cancelled")
		fechas = "-".join(getdate(x).strftime("%d/%m/%Y") for x in (d(90), d(92)))
		self.assertEqual([m["subject"] for m in self.cancelled_copies()][1:],
		                 [f"Reserva Cancelada: UT Plataforma 417 - UT UYC - {fechas} - Origen: Booking.com"])
		self.assertNotIn(APPROVED["es"]["pagado"], self.cancelled_copies()[1]["html"])
		self.assertEqual(self.mails(ota.name), [])

		# una de la web retenida que caduca no llegó al hotel: ninguna; una venta de plataforma sin confirmar sí llegó
		# (HR-454), y su cancelación también
		held = self.book("es", check_in=100)["reservation"]
		frappe.db.set_value("Reservation", held, "hold_expires_on", now_datetime() - timedelta(minutes=1))
		expire_holds()
		self.assertEqual(self.status(held), "Cancelled")
		req = make_reservation(PROP, self.rt, d(110), d(112), status="Requested", source="OTA", channel="Expedia",
		                       ota_ref="UT-417-REQ", guest=make_guest("UT Solicitud 417"))
		_release(frappe.get_doc("Reservation", req.name), "Booked elsewhere", "UT")
		self.assertEqual(self.status(req.name), "Cancelled")
		self.assertEqual(len(self.cancelled_copies()), 3)

		# la copia que no puede salir no frena la cancelación: su porqué, sin datos personales, al Error Log
		desk = make_reservation(PROP, self.rt, d(120), d(122), source="Manual", guest=make_guest("UT Recepción 417"))
		with patch.object(cancelada, "compose_for_the_hotel", side_effect=RuntimeError):
			_do_cancel(frappe.get_doc("Reservation", desk.name), no_fee=True)
		self.assertEqual(self.status(desk.name), "Cancelled")
		self.assertEqual(len(self.cancelled_copies()), 3)
		self.assertFalse(frappe.db.get_value("Reservation", desk.name, cancelada.HOTEL_FIELD))
		(log,) = [r for r in self.error_logs() if r.method == cancelada.HOTEL_LOG_TITLE]
		self.assertEqual((log.reference_doctype, log.reference_name), ("Reservation", desk.name))
		self.assertIn("RuntimeError", log.error or "")

	# --- la cancelación de la plataforma en la copia al hotel (HR-423) ---

	def channex_booking(self, surname: str, check_in: int, penalties: list | None) -> str:
		"""Una reserva de Booking.com de 2 noches que entra por Channex (revision_events y _apply_event, como un webhook),
		con `penalties` en rooms[].meta.cancel_penalties (None: la plataforma no manda ninguna). Su nombre."""
		from kamra import channel_manager as cm
		from kamra.channels import channex

		if not getattr(self, "conn", None):
			self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
			                            "active": 1, "external_property_id": "ut-hr423"}).insert(ignore_permissions=True)
			frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name, "room_type": self.rt,
			                "external_room_id": "ut-hr423"}).insert(ignore_permissions=True)
		ref = "UT423-" + frappe.generate_hash(length=8)
		room = {"checkin_date": d(check_in), "checkout_date": d(check_in + 2), "room_type_id": "ut-hr423",
		        "rate_plan_id": "rp", "amount": "260.00", "days": {d(check_in): "130.00", d(check_in + 1): "130.00"},
		        "occupancy": {"adults": 2, "children": 0}}
		if penalties is not None:
			room["meta"] = {"cancel_penalties": penalties}
		for e in channex.revision_events({"id": "rev-" + ref, "ota_reservation_code": ref, "ota_name": "Booking.com",
		                                  "status": "new", "amount": "260.00", "currency": "USD",
		                                  "payment_collect": "property", "payment_type": "credit_card",
		                                  "customer": {"name": "UT", "surname": surname}, "rooms": [room]}):
			out = cm._apply_event(self.conn, e)
			self.assertEqual(out["result"], "booked", out)
		self.ota_ref = ref
		return frappe.db.get_value("Reservation", {"property": PROP, "ota_ref": ref})

	def copies_of(self, surname: str) -> list[str]:
		return [cuerpo(m) for m in self.hotel_mails() if f"UT {surname} - " in m["subject"]]

	def test_the_hotel_copy_of_a_platform_booking_tells_the_cancellation_the_platform_sent(self):
		"""HR-423: la copia al hotel («Nueva Reserva» y «Reserva Cancelada») de una de Booking dice la cancelación de ESA
		reserva como la manda la plataforma (fechas dd/mm/aaaa, hora de Uruguay), no la del hotel; y la no reembolsable,
		como tal."""
		from kamra import channel_manager as cm
		from kamra.channel_payments import PENALTIES_FIELD
		from kamra.channels import channex
		from frappe.utils import getdate

		confirmation.ensure_fields()
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 5, "cancellation_fee": "Full Stay",
		                                       "no_show_charge": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		# Channex: gratis desde que se reservó y el total desde 5 días antes, a las 00:00 de Uruguay (03:00 UTC)
		res = self.channex_booking("Booking 423", 60, [
			{"amount": "0.00", "currency": "USD", "from": f"{d(0)}T00:00:00"},
			{"amount": "260.00", "currency": "USD", "from": f"{d(55)}T03:00:00"}])
		self.assertEqual(len(json.loads(frappe.db.get_value("Reservation", res, PENALTIES_FIELD))), 2)
		dia = lambda n: getdate(d(n)).strftime("%d/%m/%Y")  # noqa: E731
		esperado = (">Cancelación<",
		            f"Cancelación gratuita hasta el {dia(54)} a las 23:59 (hora de Uruguay).",
		            f"Desde el {dia(55)} a las 00:00 (hora de Uruguay), la penalidad es de US$ 260.",
		            "Es la política de Booking.com para esta reserva.")
		(nueva,) = self.copies_of("Booking 423")
		for literal in esperado:
			with self.subTest(literal=literal):
				self.assertIn(literal, nueva)
		self.assertNotIn("Puedes cancelar sin costo", nueva)  # la del hotel (5 días), no
		# la plataforma la cancela: su «Reserva Cancelada», con la misma
		(e,) = channex.revision_events({"id": "cxl-" + self.ota_ref, "status": "cancelled",
		                                "ota_reservation_code": self.ota_ref, "ota_name": "Booking.com"})
		cm._apply_event(self.conn, e)
		self.assertEqual(self.status(res), "Cancelled")
		(_, cancelada) = self.copies_of("Booking 423")
		self.assertIn(texts.BORRADORES["es"]["cancelada"], cancelada)
		for literal in esperado:
			with self.subTest(literal=literal):
				self.assertIn(literal, cancelada)

		# una no reembolsable: el total desde el momento en que se reservó
		desde = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
		self.channex_booking("Sin devolucion 423", 70, [{"amount": "260.00", "currency": "USD", "from": desde}])
		(copia,) = self.copies_of("Sin devolucion 423")
		self.assertIn("No reembolsable: si se cancela, la penalidad es de US$ 260.", copia)
		self.assertNotIn("Cancelación gratuita", copia)

	def channex_change(self, check_in: int, nights: int, total: int, **rev) -> None:
		"""Otra revisión de la última `channex_booking`, por el camino de un webhook."""
		from kamra import channel_manager as cm
		from kamra.channels import channex

		room = {"checkin_date": d(check_in), "checkout_date": d(check_in + nights), "room_type_id": "ut-hr423",
		        "rate_plan_id": "rp", "amount": f"{total:.2f}", "occupancy": {"adults": 2, "children": 0},
		        "days": {d(check_in + i): f"{total / nights:.2f}" for i in range(nights)}}
		for e in channex.revision_events({"id": "mod-" + frappe.generate_hash(length=6), "status": "modified",
		                                  "ota_reservation_code": self.ota_ref, "ota_name": "Booking.com",
		                                  "amount": f"{total:.2f}", "currency": "USD", "payment_collect": "property",
		                                  "payment_type": "credit_card", "customer": {"name": "UT", "surname": "Cambia 466"},
		                                  "rooms": [room], **rev}):
			cm._apply_event(self.conn, e)

	def test_the_hotel_hears_what_a_platform_changes_once_with_the_before_and_the_after(self):
		"""HR-466 (G-4, D-HR-129): «Reserva Modificada» a reservas@ por las fechas, la habitación o el importe; nunca por una
		nota, una hora de llegada o una revisión repetida. Al huésped, nada."""
		from frappe.utils import getdate

		from kamra_uy.notifications import modificada

		res = self.channex_booking("Cambia 466", 60, None)
		self.assertEqual(len(self.hotel_mails()), 1)  # su «Nueva Reserva»
		self.channex_change(60, 2, 260, notes="Llegamos tarde", arrival_hour="22:00")
		self.assertEqual(len(self.hotel_mails()), 1)

		self.channex_change(61, 4, 800)
		self.channex_change(61, 4, 800)  # la misma otra vez
		(_, cambio) = self.hotel_mails()
		fechas = "-".join(getdate(d(x)).strftime("%d/%m/%Y") for x in (61, 65))
		self.assertEqual(cambio["subject"],
		                 f"Reserva Modificada: UT Cambia 466 - UT UYC - {fechas} - Origen: Booking.com")
		html = cuerpo(cambio)
		for antes, ahora in ((formato.fecha_corta(d(60), "es"), formato.fecha_corta(d(61), "es")),
		                     (formato.fecha_corta(d(62), "es"), formato.fecha_corta(d(65), "es")),
		                     ("US$ 260", "US$ 800")):
			with self.subTest(ahora=ahora):
				self.assertIn(f"{antes} {ahora}", " ".join(re.sub(r"<[^>]+>|&nbsp;", " ", html).split()))
		self.assertEqual(html.count("data-cambio"), 3)  # la habitación es la misma: no sale
		self.assertIn("Booking.com la cambió el ", html)
		for del_huesped in (APPROVED["es"]["confirmada"], texts.TEXTOS["es"]["ayuda"], "data-factura"):
			self.assertNotIn(del_huesped, html)
		self.assertEqual(self.mails(res), [])

		# solo el importe, y lo que cambia recepción no lo lleva
		self.channex_change(61, 4, 700)
		self.assertEqual(len(self.hotel_mails()), 3)
		doc = frappe.get_doc("Reservation", res)
		doc.check_out_date = d(66)
		doc.save(ignore_permissions=True)
		self.assertEqual(len(self.hotel_mails()), 3)

		# si no puede salir, el cambio queda hecho y su porqué va al Error Log
		with patch.object(confirmation, "compose_for_the_hotel", side_effect=RuntimeError):
			self.channex_change(61, 3, 600)
		self.assertEqual(float(frappe.db.get_value("Reservation", res, "amount_after_tax")), 600)
		self.assertEqual([r.reference_name for r in self.error_logs() if r.method == modificada.LOG_TITLE], [res])

	def test_without_a_penalty_from_the_platform_the_hotel_copy_has_no_cancellation(self):
		"""HR-423: si la plataforma no manda su penalidad, la copia no dice ninguna: tampoco la regla del hotel, que es la
		que Kamra guarda entonces en ota_free_cancel_until."""
		confirmation.ensure_fields()
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 5, "cancellation_fee": "Full Stay",
		                                       "no_show_charge": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		res = self.channex_booking("Sin penalidad 423", 60, None)
		self.assertTrue(frappe.db.get_value("Reservation", res, "ota_free_cancel_until"))
		(copia,) = self.copies_of("Sin penalidad 423")
		self.assertIn(texts.BORRADORES["es"]["intro_recepcion"], copia)
		for fuera in (">Cancelación<", "data-cancelacion", "Puedes cancelar sin costo"):
			with self.subTest(fuera=fuera):
				self.assertNotIn(fuera, copia)

	def test_the_hotel_copy_of_a_web_booking_tells_the_cancellation_of_the_hotel(self):
		"""HR-423: la de la web, como hoy: la política del hotel."""
		self.cancellation_mail("es", free_cancel_days=5, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		(copia,) = [cuerpo(m) for m in self.hotel_mails()]
		for literal in (">Cancelación<",
		                "Puedes cancelar sin costo hasta 5 días antes de la llegada: te devolvemos el total."):
			with self.subTest(literal=literal):
				self.assertIn(literal, copia)
		self.assertNotIn("Es la política de", copia)

	# --- la cancelación (HR-291) y sus tramos (HR-301) ---

	def cancellation_mail(self, lang: str, check_in: int = 20, **policy) -> str:
		"""El HTML del correo de una reserva web pagada, con la política de cancelación `policy` en la Property."""
		frappe.db.set_value("Property", PROP, policy)
		frappe.clear_document_cache("Property", PROP)
		res = self.book(lang, check_in=check_in)["reservation"]
		self.pay(res)
		(mail,) = self.mails(res)
		self.mailed = res
		return mail["html"]

	def test_the_mail_tells_the_cancellation_of_the_hotel_like_its_conditions_page(self):
		# la política del hotel (HR-439): 7 días, y el 100 % al cancelar tarde o al no llegar. Literales de la Sección 1
		# de web/content/es/condiciones.md (la guarda contra el fichero vive en tests/unit/test_correo_cancelacion.py:
		# el contenedor de Kamra no tiene web/)
		html = self.cancellation_mail("es", free_cancel_days=7, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		for literal in (">Cancelación<",
		                "Puedes cancelar sin costo hasta 7 días antes de la llegada: te devolvemos el total. Si cancelas "
		                "después, se cobra el 100% de la estadía y no hay devolución.",
		                "Si no llegas y no nos avisas, se cobra el 100% de la estadía y no hay devolución."):
			with self.subTest(literal=literal):
				self.assertIn(literal, html)

	def test_the_cancellation_follows_the_property_fields(self):
		html = self.cancellation_mail("en", free_cancel_days=2, cancellation_fee="First Night", no_show_charge="None")
		for literal in (">Cancellation<",
		                "You can cancel free of charge up to 2 days before arrival: we refund the full amount. If you "
		                "cancel later, the first night is charged.",
		                "If you do not arrive and do not let us know, nothing is charged."):
			with self.subTest(literal=literal):
				self.assertIn(literal, html)
		self.assertNotIn("100% of the stay", html)  # «Full Stay» no está (el HTML lleva width="100%")

	def test_a_non_refundable_stay_says_so_instead_of_the_free_window(self):
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Sin devolución", "start_date": d(20),
		                "end_date": d(22), "adjustment_type": "Percent", "adjustment_value": 0,
		                "non_refundable": 1}).insert(ignore_permissions=True)
		html = self.cancellation_mail("pt", free_cancel_days=5, cancellation_fee="First Night",
		                              no_show_charge="First Night")
		self.assertIn("Esta reserva não é reembolsável: se cancelar, é cobrado 100% da estadia e não há devolução.", html)
		self.assertIn("Se você não chegar e não nos avisar, é cobrada a primeira noite.", html)
		self.assertNotIn("Você pode cancelar sem custo", html)

	def test_the_mail_sent_again_says_what_the_booking_was_sold_on(self):
		"""HR-464: cambiar los días o marcar «No reembolsable» no cambia lo que dice el correo de una reserva ya vendida."""
		self.cancellation_mail("es", free_cancel_days=7, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "no_show_charge": "None"})
		frappe.clear_document_cache("Property", PROP)
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Sin devolución", "start_date": d(0),
		                "end_date": d(90), "adjustment_type": "Percent", "adjustment_value": 0,
		                "non_refundable": 1}).insert(ignore_permissions=True)
		html = confirmation.compose(frappe.get_doc("Reservation", self.mailed))["message"]
		self.assertIn("Puedes cancelar sin costo hasta 7 días antes de la llegada: te devolvemos el total.", html)
		self.assertIn("Si no llegas y no nos avisas, se cobra el 100% de la estadía y no hay devolución.", html)
		self.assertNotIn("no es reembolsable", html)

	def test_a_booking_made_past_the_free_days_says_so_and_one_made_in_time_does_not_change(self):
		"""HR-468: decide el día de la venta contra la llegada, también en el correo reenviado."""
		politica = dict(free_cancel_days=7, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		tarde = "Faltan menos de 7 días para tu llegada: si cancelas, se cobra el 100% de la estadía y no hay devolución."
		gratis = "Puedes cancelar sin costo hasta 7 días antes de la llegada: te devolvemos el total."
		no_llega = "Si no llegas y no nos avisas, se cobra el 100% de la estadía y no hay devolución."

		def dice(html: str, si: str, no: str):
			self.assertIn(si, html)
			self.assertIn(no_llega, html)
			self.assertNotIn(no, html)

		def hoy(n: int):
			return patch("kamra.sold_terms.nowdate", return_value=d(n))

		with hoy(0):
			html = self.cancellation_mail("es", check_in=6, **politica)
		dice(html, tarde, gratis)
		self.assertNotIn("Si cancelas después", html)
		with hoy(7):  # reenviado con la llegada ya pasada: lo mismo que el primero
			dice(confirmation.compose(frappe.get_doc("Reservation", self.mailed))["message"], tarde, gratis)

		# vendida con 7 días justos: como siempre, también reenviada cuando ya no es gratis
		with hoy(0):
			dice(self.cancellation_mail("es", check_in=7, **politica), gratis, tarde)
		with hoy(2):
			dice(confirmation.compose(frappe.get_doc("Reservation", self.mailed))["message"], gratis, tarde)

	def tiers(self, *bands):
		prop = frappe.get_doc("Property", PROP)
		for days, pct in bands:
			prop.append("cancellation_tiers", {"days_before": days, "charge_pct": pct, "label": f"UT {days}/{pct}"})
		prop.save(ignore_permissions=True)

	def test_with_cancellation_tiers_the_mail_tells_each_band_instead_of_the_free_window(self):
		# Kamra cobra por los tramos y no por free_cancel_days (kamra.api._cancellation_terms, HR-301)
		self.tiers((7, 0), (3, 50), (0, 100))
		html = self.cancellation_mail("es", free_cancel_days=5, cancellation_fee="Full Stay", no_show_charge="First Night")
		for literal in (">Cancelación<",
		                "Lo que se cobra si cancelas depende de cuántos días antes de la llegada lo hagas:",
		                "7 días o más antes: no se cobra nada y te devolvemos el total.",
		                "De 3 a 6 días antes: se cobra el 50% de la estadía.",
		                "Menos de 3 días antes: se cobra el 100% de la estadía y no hay devolución.",
		                "Si no llegas y no nos avisas, se cobra la primera noche."):
			with self.subTest(literal=literal):
				self.assertIn(literal, html)
		self.assertNotIn("Puedes cancelar sin costo", html)

	def test_the_bands_of_the_mail_are_what_kamra_charges_each_day(self):
		from kamra.api import cancellation_tier_for

		from kamra_uy.notifications import cancelacion

		# en desorden, con la más baja por encima de cero y dos seguidas que cobran lo mismo
		self.tiers((2, 50), (21, 0), (10, 25), (5, 50))
		html = self.cancellation_mail("en", free_cancel_days=5, cancellation_fee="First Night", no_show_charge="None")
		for literal in ("21 days or more before: nothing is charged and we refund the full amount.",
		                "10 to 20 days before: 25% of the stay is charged.",
		                "Less than 10 days before: 50% of the stay is charged.",
		                "If you do not arrive and do not let us know, nothing is charged."):
			with self.subTest(literal=literal):
				self.assertIn(literal, html)
		# las filas que lleva el correo (confirmation._cancelacion, lo que pinta render)
		datos = confirmation._cancelacion(frappe.get_doc("Reservation", self.mailed))
		rangos = cancelacion.rangos(datos["tramos"])
		for days in range(0, 30):
			(pct,) = [p for desde, hasta, p in rangos if desde <= days and (hasta is None or days <= hasta)]
			with self.subTest(days=days):
				self.assertEqual(pct, cancellation_tier_for(PROP, days)["charge_pct"])

	def test_a_single_band_charges_the_same_at_any_time(self):
		self.tiers((3, 50))
		html = self.cancellation_mail("pt", free_cancel_days=5, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		self.assertIn("Se você cancelar, a qualquer momento, é cobrado 50% da estadia.", html)
		self.assertNotIn("depende de quantos dias", html)

	def test_a_non_refundable_stay_wins_over_the_tiers(self):
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Sin devolución 2", "start_date": d(20),
		                "end_date": d(22), "adjustment_type": "Percent", "adjustment_value": 0,
		                "non_refundable": 1}).insert(ignore_permissions=True)
		self.tiers((7, 0), (0, 50))
		html = self.cancellation_mail("es", free_cancel_days=5, cancellation_fee="Full Stay", no_show_charge="Full Stay")
		self.assertIn("Esta reserva no es reembolsable: si cancelas, se cobra el 100% de la estadía", html)
		self.assertNotIn("depende de cuántos días", html)
