"""«Generar factura» y la nota de crédito de un movimiento de Caja Mayor (HR-485) contra Kamra de verdad y el core
simulado de las pruebas del conector (el de la seña, con su regla `forfeit`). Lo que se aserta del lado de Kamra es la
PETICIÓN a core (líneas, fechas, clase room/forfeit, documento y copia, IVA dentro, pagos) y el estado que queda; las
tasas las pone el core simulado, como haría core. Una prueba por comportamiento (§4 del kickoff de Caja Mayor)."""

from __future__ import annotations

import base64
import email
import io
import json
import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from email import policy
from decimal import Decimal
from itertools import product
from unittest.mock import patch

import frappe
import requests
from frappe.email.queue import get_queue
from frappe.utils import add_days, add_to_date, now_datetime
from PIL import Image
from kamra import guest_documents, guest_email
from kamra.privacy import erase_guest
from kamra.tests.audit_fixtures import d, ensure_user, make_guest, make_reservation, make_room

from kamra_uy.booking import residence
from kamra_uy.caja import api, factura, rules
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import agency, connector, envio, fx, model, sync
from kamra_uy.fiscal.tests.test_connector import FiscalCase, _Resp
from kamra_uy.fiscal.tests.test_forfeit_flow import ForfeitCore
from kamra_uy.fiscal.tests.test_hoja import printed
from kamra_uy.notifications import cola
from kamra_uy.payments.tests.fixtures import OTHER, PROP, make_uy_property
from kamra_uy.pure import bcu, uy_tax

ASKS_BCU = fx.fiscal_rate  # la de verdad: FiscalCase la sustituye
ADMIN_USER = "caja-factura-admin-ut@example.com"
DESK_USER = "caja-factura-recepcion-ut@example.com"
BUYER = {"name": "UT Cliente", "doc_type": "ci", "doc": "12345672", "country": "UY"}
HOME = {"address": "Av. Corrientes 1234", "city": "Rosario", "state": "Santa Fe", "address_country": "AR"}
GOOD_RUT = "219999990016"


class KeyedCore(ForfeitCore):
	"""Como core (services/core/src/idempotency.ts): guarda bajo la `Idempotency-Key` también lo que rechaza con 4xx (solo
	libera los 5xx); la misma clave con otro cuerpo, 409 `idempotency_conflict` (no reintentable)."""

	def __init__(self):
		super().__init__()
		self.refused: dict[str, tuple[str, _Resp]] = {}

	def request(self, method, url, data=None, headers=None, timeout=None):
		key = (headers or {}).get("Idempotency-Key")
		if key in self.refused:
			first, resp = self.refused[key]
			if first != data:
				self.calls.append((method, url[len("http://core.test"):], json.loads(data), headers or {}))
				resp = _Resp(409, {"code": "idempotency_conflict", "status": 409, "title": "x", "type": "about:blank",
				                   "request_id": "r"})
			return resp
		resp = super().request(method, url, data=data, headers=headers, timeout=timeout)
		if key and 400 <= resp.status_code < 500:
			self.refused[key] = (data, resp)
		return resp


class TestFactura(FiscalCase):
	def setUp(self):
		super().setUp()
		# la factura automática, apagada como en producción (D-HR-153); FiscalCase la enciende para el camino viejo
		self._stack.enter_context(patch.object(model, "AUTO_CFE", False))
		self.core = KeyedCore()
		self._stack.enter_context(patch.object(connector, "_session", return_value=self.core))
		self.forget_threshold()
		self.addCleanup(self.forget_threshold)
		ensure_user(ADMIN_USER, ["Hotel Admin"])
		ensure_user(DESK_USER, ["Front Desk"])

	# --- ayudas -----------------------------------------------------------------------------------------------------

	@staticmethod
	def forget_threshold() -> None:
		for key in ("", ":last"):
			frappe.cache.delete_value(f"kamra_uy:eticket_threshold:{PROP}{key}")

	def as_user(self, user: str, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def booking(self, nights: int = 2, start: int = 0, **guest) -> str:
		guest = make_guest("UT Caja Factura", **guest)
		return make_reservation(PROP, self.rt, d(start), d(start + nights), status="Confirmed", guest=guest).name

	def movement(self, res: str, amount: str = "350.00", resident: str = "Sí", user: str = DESK_USER) -> dict:
		data = {"reservation": res, "amount": amount, "currency": "USD", "payment_method": "Tarjeta",
		        "resident": resident}
		return self.as_user(user, api.save_movement, json.dumps(data))

	def manual(self, amount: str, currency: str = "UYU", resident: str = "Sí") -> dict:
		data = {"amount": amount, "currency": currency, "payment_method": "Efectivo", "description": "UT venta",
		        "property": PROP, "resident": resident}
		return self.as_user(ADMIN_USER, api.save_movement, json.dumps(data))

	def generate(self, name: str, user: str = DESK_USER, buyer: dict | None = None) -> dict:
		return self.as_user(user, factura.generate, name, json.dumps(buyer) if buyer else None)

	def sent(self) -> list[tuple[dict, dict]]:
		"""(cuerpo, cabeceras) de cada CFE pedido a core."""
		return [(b, h) for m, p, b, h in self.core.calls if m == "POST" and p == "/v1/fiscal/cfe"]

	def asked_since(self, mark: int) -> list[dict]:
		return [b for m, p, b, _h in self.core.calls[mark:] if p == "/v1/fiscal/iva/determine"]

	def rows(self, name: str) -> list:
		return frappe.get_all("UY CFE", filters={"movement": name}, fields=["*"], order_by="creation asc, name asc")

	# --- (0) «Residente uruguayo» de salida: aquello con lo que se cobró (lote 45, 45n) ---------------------------------

	PHOTO = "/private/files/ut-pasaporte.png"

	def proposed(self, res: str) -> str:
		return self.as_user(DESK_USER, api.movement_for_reservation, res)["defaults"]["resident"]

	def stay_of(self, status: str, declared: str | None, country: str | None, photo: bool) -> str:
		"""Una reserva en `status`: la que se aloja pasa por el check-in de verdad, que le pone el IVA de su documento."""
		guest = make_guest("UT Propuesta", uy_document_country=country, id_type="Passport" if country else None,
		                   id_file=self.PHOTO if photo else None)
		at_home = status in residence.AT_HOME
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In" if at_home else "Confirmed", guest=guest,
		                       room=self.room if at_home else None, uy_declared_residence=declared).name
		if status not in ("Confirmed", "Checked In"):
			frappe.db.set_value("Reservation", res, "status", status)
		return res

	def test_the_invoice_proposes_what_was_charged_in_every_state_of_the_booking(self):
		home, abroad = uy_tax.RESIDENT, uy_tax.NON_RESIDENT
		wrong = []
		for status in ("Confirmed", "Checked In", "Checked Out", "Cancelled", "No Show"):
			at_home = status in residence.AT_HOME
			for declared in (home, abroad, None):
				for country in (None, "Uruguay", "Argentina"):
					for photo in (False, True):
						if at_home and country is None:
							continue  # sin el país del documento no hay check-in (HR-346)
						if country == "Argentina":
							expected = "No" if photo or not at_home else "Sí"
						else:
							expected = "No" if country is None and declared == abroad and status == "Confirmed" else "Sí"
						frappe.db.savepoint("ut_propuesta")
						res = self.stay_of(status, declared, country, photo)
						if at_home:  # en temporada: lo propuesto es con lo que se le cobró
							rates = {float(r.gst_rate) for r in frappe.get_doc("Reservation", res).night_rates}
							self.assertEqual(rates, {0.0} if expected == "No" else {10.0})
						got = self.proposed(res)
						if got != expected:
							wrong.append((status, declared, country, photo, got))
						frappe.db.rollback(save_point="ut_propuesta")
		self.assertEqual(wrong, [])

	def test_a_photo_that_comes_or_goes_after_the_departure_does_not_change_what_was_charged(self):
		def photo(res, url):
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"), "id_file", url)

		for had, then in ((False, self.PHOTO), (True, None)):
			with self.subTest(had=had):
				frappe.db.savepoint("ut_foto")
				res = self.stay_of("Checked Out", uy_tax.NON_RESIDENT, "Argentina", had)
				photo(res, then)
				self.assertEqual(self.proposed(res), "No" if had else "Sí")
				frappe.db.rollback(save_point="ut_foto")
		# en el hotel sí: la foto que llega quita el IVA de las noches, y la factura va detrás
		res = self.stay_of("Checked In", uy_tax.NON_RESIDENT, "Argentina", False)
		self.assertEqual(self.proposed(res), "Sí")
		guest = frappe.get_doc("Guest", frappe.db.get_value("Reservation", res, "guest"))
		guest.id_file = self.PHOTO
		guest.save(ignore_permissions=True)
		self.assertEqual({float(r.gst_rate) for r in frappe.get_doc("Reservation", res).night_rates}, {0.0})
		self.assertEqual(self.proposed(res), "No")

	def test_a_movement_saved_before_arrival_keeps_its_answer_and_says_what_was_charged(self):
		for photo, saved, charged in ((False, "No", "Sí"), (True, "Sí", "No")):
			with self.subTest(photo=photo):
				res = self.stay_of("Confirmed", uy_tax.NON_RESIDENT, "Argentina", photo)
				mov = self.movement(res, "200.00", saved)
				self.assertIsNone(mov["resident_charged"])
				doc = frappe.get_doc("Reservation", res)
				doc.update({"status": "Checked In", "room": make_room(PROP, self.rt, f"UYF-46{int(photo)}")})
				doc.save(ignore_permissions=True)
				now = self.as_user(DESK_USER, api.movement_for_reservation, res)["movement"]
				self.assertEqual((now["resident"], now["resident_charged"]), (saved, charged))
				shown = self.as_user(DESK_USER, factura.preview, mov["name"])
				self.assertEqual(shown["resident_charged"], charged)
				self.assertEqual(shown["reference_amounts"], now["reference_amounts"])  # el total que dice el aviso
				frappe.db.set_value("Reservation", res, "status", "Cancelled")
				self.assertIsNone(api._movement(frappe.get_doc(rules.DOCTYPE, mov["name"]))["resident_charged"])

	def test_what_is_proposed_at_the_desk_is_the_invoice_of_what_was_charged(self):
		for photo, charged, resident, cfe_type, rate in ((False, "220.00", "Sí", "e-ticket", "10"),
		                                                 (True, "200.00", "No", factura.EXPORT_CONSUMER_TYPE, "0")):
			with self.subTest(photo=photo):
				self.room = make_room(PROP, self.rt, f"UYF-45{rate}")
				res = self.stay_of("Checked In", uy_tax.NON_RESIDENT, "Argentina", photo)
				frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"), "id_number", "AB123456")
				defaults = self.as_user(DESK_USER, api.movement_for_reservation, res)["defaults"]
				self.assertEqual((defaults["reference_amounts"]["total"], defaults["resident"]), (charged, resident))
				mov = self.movement(res, charged, defaults["resident"])
				inv = self.generate(mov["name"], buyer=HOME if photo else None)["invoice"]
				self.assertEqual((inv["state"], inv["cfe_type"], inv["total"]), ("issued", cfe_type, charged))
				body = self.sent()[-1][0]
				self.assertEqual([(ln["rate"], ln["unit_amount"]) for ln in body["lines"]], [(rate, charged)])

	def test_in_a_group_each_room_proposes_what_its_own_guest_was_charged(self):
		"""HR-533 (L56-B2, dev): en un grupo, cada habitación propone lo de su huésped. El extranjero que declaró no residente
		y se aloja sin la foto de su documento pagó el IVA del residente (D-HR-74: sin la copia no hay exportación): «Sí»;
		con la foto, «No»; antes del check-in y sin documento, lo declarado; sin nada, «Sí»."""
		home, abroad = uy_tax.RESIDENT, uy_tax.NON_RESIDENT
		cases = (("Checked In", home, "Uruguay", False, "Sí"), ("Checked In", abroad, "Brazil", True, "No"),
		         ("Checked In", abroad, "Brazil", False, "Sí"), ("Confirmed", abroad, None, False, "No"),
		         ("Confirmed", home, None, False, "Sí"), ("Confirmed", None, None, False, "Sí"))
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Propuesta",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}
		                       ).insert(ignore_permissions=True).name
		got, rates = [], []
		for i, (status, declared, country, photo, _) in enumerate(cases):
			self.room = make_room(PROP, self.rt, f"UYF-47{i}")
			res = self.stay_of(status, declared, country, photo)
			frappe.db.set_value("Reservation", res, "group_booking", group)
			got.append(self.proposed(res))
			if status == "Checked In":  # en temporada: lo propuesto es con lo que se le cobró
				rates.append({float(r.gst_rate) for r in frappe.get_doc("Reservation", res).night_rates})
		self.assertEqual(got, [c[-1] for c in cases])
		self.assertEqual(rates, [{10.0}, {0.0}, {10.0}])

	def test_off_season_a_photo_discarded_after_the_departure_still_counts(self):
		# fuera de temporada las noches de los dos van sin IVA: lo dice la marca de la foto descartada
		self.core.season = set()
		self._stack.enter_context(patch.object(uy_tax.turismo, "en_alta_temporada", return_value=False))
		res = self.stay_of("Checked Out", None, "Argentina", False)
		self.assertEqual(self.proposed(res), "Sí")
		frappe.db.set_value("Reservation", res, "id_document_discarded", 1)
		self.assertEqual(self.proposed(res), "No")

	def test_the_morning_after_a_bank_holiday_the_invoice_goes_out_with_the_last_quote(self):
		"""77A: el sábado 2-1-2027 a las 10:00 el BCU no tiene la del 31-12 ni la del 1-1. La factura en dólares quedaba
		«Pending» hasta las 12 y el huésped se iba sin ella; sale en el acto con la del 30-12."""
		self._stack.enter_context(patch.object(fx, "fiscal_rate", side_effect=ASKS_BCU))
		self._stack.enter_context(patch.object(fx, "_now", return_value=datetime(2027, 1, 2, 10, 0)))
		self._stack.enter_context(patch("kamra_uy.localization.uruguay.bcu_quotes", return_value=[
			bcu.BcuQuote(date(2026, 12, day), 2225, Decimal(rate), Decimal(rate))
			for day, rate in ((28, "41.1"), (29, "41.2"), (30, "41.3"))]))
		frappe.cache.delete_keys(fx._KEY)
		self.addCleanup(frappe.cache.delete_keys, fx._KEY)
		mov = self.as_user(DESK_USER, api.save_movement, json.dumps({
			"reservation": self.booking(), "amount": "350.00", "currency": "USD", "payment_method": "Tarjeta",
			"resident": "Sí", "movement_date": "2027-01-02"}))
		out = self.generate(mov["name"], buyer=BUYER)
		self.assertEqual([(r.status, r.error) for r in self.rows(mov["name"])], [("Sent", "")])  # no «Pending»
		self.assertEqual(out["invoice"]["state"], "issued")
		self.assertEqual([(b["currency"], b["fx_rate"]) for b, _h in self.sent()], [("USD", "41.3")])

	# --- (1) residente en temporada -----------------------------------------------------------------------------------

	def test_a_resident_in_season_gets_one_line_at_10_with_the_iva_inside_and_an_e_ticket(self):
		mov = self.movement(self.booking())
		mark = len(self.core.calls)
		out = self.generate(mov["name"])
		[asked] = self.asked_since(mark)
		self.assertEqual({ln["kind"] for ln in asked["lines"]}, {"room"})
		self.assertEqual(asked["guest"], {"document": {"country": "UY", "copy_on_file": False}})
		[(body, headers)] = self.sent()
		self.assertTrue(body["prices_include_iva"])
		self.assertEqual([(ln["rate"], ln["unit_amount"]) for ln in body["lines"]], [("10", "350.00")])
		self.assertEqual(body["lines"][0]["description"], f"Alojamiento · Reserva {mov['reservation']}")
		self.assertEqual(body["payments"], [{"mode": "Tarjeta", "amount": "350.00"}])
		self.assertEqual((body["currency"], body["folio"], body["invoice_number"]),
		                 ("USD", mov["name"], f"{mov['name']}-F1"))
		# la cotización fiscal del BCU, como todo CFE de Kamra (core: fx_from_provider false)
		self.assertEqual(body["fx_rate"], connector.fx_rate(PROP, "USD"))
		self.assertEqual(headers["Idempotency-Key"], f"caja:{mov['name']}:F1")
		inv = out["invoice"]
		self.assertEqual((inv["state"], inv["cfe_type"], inv["total"], inv["currency"], inv["credited"]),
		                 ("issued", "e-ticket", "350.00", "USD", "0.00"))
		self.assertFalse(out["can_invoice"])
		# la fila no lleva reserva: el conector de la reserva no la cuenta
		[row] = self.rows(mov["name"])
		self.assertEqual((row.reservation, row.purpose), (None, "Movement"))
		self.assertEqual(connector.covered(mov["reservation"]), [])

	# --- (2) no residente con documento extranjero ----------------------------------------------------------------

	def test_a_non_resident_with_a_foreign_document_gets_an_export_invoice_at_0(self):
		res = self.booking(uy_document_country="Argentina", residence_country="Argentina", id_type="Passport",
		                   id_number="AB123456", id_file="/private/files/ut-pasaporte.png")
		mov = self.movement(res, resident="No")
		mark = len(self.core.calls)
		out = self.generate(mov["name"], buyer=HOME)
		[asked] = self.asked_since(mark)
		self.assertEqual(asked["guest"], {"document": {"country": "AR", "copy_on_file": True}})
		[(body, _h)] = self.sent()
		self.assertEqual([(ln["rate"], ln["reason_code"]) for ln in body["lines"]], [("0", "no_residente")])
		self.assertEqual((body["buyer"]["doc_number"], body["buyer"]["country"], body["buyer"]["doc_type"]),
		                 ("AB123456", "AR", "passport"))
		self.assertEqual(out["invoice"]["cfe_type"], "e-factura-exportacion")

	def foreign_stay(self, gstin: str | None = None) -> str:
		"""Una reserva de un huésped con pasaporte argentino y su copia; con `gstin`, a la empresa con ese RUT («», la
		empresa sin RUT: la ficha no guarda otra identificación, HR-460)."""
		res = self.booking(uy_document_country="Argentina", residence_country="Argentina", id_type="Passport",
		                   id_number="AB123456", id_file="/private/files/ut-pasaporte.png")
		if gstin is not None:
			agency.ensure_fields()
			company = frappe.get_doc({"doctype": "Corporate Account", "gstin": gstin,
			                          "company_name": f"UT Empresa {uuid.uuid4().hex[:6]}"}).insert(ignore_permissions=True)
			frappe.db.set_value("Reservation", res, "company", company.name)
		return res

	def test_a_foreign_guest_billed_to_a_uruguayan_rut_gets_an_e_factura_at_10_with_the_iva_inside(self):
		# HR-269 (D-HR-179): con RUT uruguayo es una empresa uruguaya; su IVA aunque el huésped sea extranjero
		res = self.foreign_stay(GOOD_RUT)
		self.assertTrue(residence.buyer_has_rut(frappe.get_doc("Reservation", res)))
		mov = self.movement(res, resident="No")
		seen = self.as_user(DESK_USER, factura.preview, mov["name"])
		self.assertEqual((seen["cfe_type"], seen["export"]), ("e-factura", False))
		self.assertEqual([(ln["rate"], ln["reason_code"], ln["amount"]) for ln in seen["lines"]],
		                 [("10", "residente_hospedaje", "350.00")])
		mark = len(self.core.calls)
		out = self.generate(mov["name"], buyer={**seen["buyer"], "address": "Rambla 1", "city": "Maldonado"})
		[asked] = self.asked_since(mark)
		self.assertEqual(asked["buyer"], {"type": "rut"})
		self.assertTrue(asked["guest"]["document"]["copy_on_file"])
		[(body, _h)] = self.sent()
		self.assertEqual((body["buyer"]["type"], body["buyer"]["rut"]), ("rut", GOOD_RUT))
		self.assertTrue(body["prices_include_iva"])  # el IVA, dentro de lo cobrado
		# a core va la tasa y su motivo (la categoría es de Kamra y no viaja)
		self.assertEqual([(ln["rate"], ln["reason_code"], ln["unit_amount"]) for ln in body["lines"]],
		                 [("10", "residente_hospedaje", "350.00")])
		self.assertEqual((out["invoice"]["cfe_type"], out["invoice"]["total"]), ("e-factura", "350.00"))

	def test_the_preview_warns_when_the_invoice_does_not_carry_the_vat_the_nights_were_charged(self):
		"""L68c-d4-2 (68N-13): la vista previa avisa (`vat_differs`) si la factura que se prepara no lleva el IVA con que se
		cobraron las noches, antes de llegar y en casa, residente o no, con «Sí» o «No», con el RUT de la empresa puesto o
		quitado en el modal. Solo avisa: el comprobante y sus tasas siguen siendo los de su comprador (D-HR-179/180)."""
		agency.ensure_fields()
		company = frappe.get_doc({"doctype": "Corporate Account", "gstin": GOOD_RUT,
		                          "company_name": f"UT Empresa {uuid.uuid4().hex[:6]}"}).insert(ignore_permissions=True)
		currency = frappe.get_cached_value("Property", PROP, "currency")
		wrong, seen = [], 0
		for status in ("Confirmed", "Checked In"):
			for country in ("Uruguay", "Argentina"):
				for answer in ("Sí", "No"):
					for nights_vat in (True, False):
						frappe.db.savepoint("ut_iva_aviso")
						res = self.stay_of(status, None, country, True)
						frappe.db.set_value("Reservation", res, "company", company.name)
						for row in frappe.get_doc("Reservation", res).night_rates:  # con lo que se cobraron
							frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10 if nights_vat else 0)
						frappe.db.set_value("Reservation", res, "tax_amount", 20 if nights_vat else 0)
						mov = self.movement(res, "220.00" if nights_vat else "200.00", answer)
						for rut in (True, False):
							shown = self.as_user(DESK_USER, factura.preview, mov["name"],
							                     None if rut else json.dumps({"rut": None}))
							seen += 1
							# el comprobante de su comprador, sin cambios: con RUT, e-Factura con IVA; sin él, el de «Sí»/«No»
							cfe = "e-factura" if rut else "e-ticket" if answer == "Sí" else factura.EXPORT_CONSUMER_TYPE
							goes_with_vat = rut or answer == "Sí"
							self.assertEqual((shown["cfe_type"], any(Decimal(ln["rate"]) > 0 for ln in shown["lines"])),
							                 (cfe, goes_with_vat))
							expected = None if nights_vat == goes_with_vat else (
								{"charged": True, "vat": "20.00", "currency": currency} if nights_vat else {"charged": False})
							got = shown.get("vat_differs")
							if got != expected:
								old = bool(shown["resident_charged"]) and shown["resident_charged"] != answer  # HR-503
								wrong.append((status, country, answer, nights_vat, rut, got, expected, old))
						frappe.db.rollback(save_point="ut_iva_aviso")
		self.assertEqual(seen, 32)
		self.assertEqual(wrong, [])
		# la seña de una cancelada no factura las noches: nada que avisar
		res = self.stay_of("Confirmed", None, "Argentina", True)
		frappe.db.set_value("Reservation", res, "company", company.name)
		for row in frappe.get_doc("Reservation", res).night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		mov = self.movement(res, "220.00", "No")
		frappe.db.set_value("Reservation", res, "status", "Cancelled")
		self.assertIsNone(self.as_user(DESK_USER, factura.preview, mov["name"], json.dumps({"rut": None})).get("vat_differs"))

	def test_a_foreign_company_with_its_foreign_tax_id_gets_the_export_invoice_at_0(self):
		# D-HR-180: la empresa extranjera no tiene RUT uruguayo; su identificación fiscal del exterior (NIFE), al 0 %
		# en la ficha de la empresa, el RUT vacío (un CUIT no se guarda: HR-460); su identificación va en la factura
		res = self.foreign_stay("")
		self.assertFalse(residence.buyer_has_rut(frappe.get_doc("Reservation", res)))
		mov = self.movement(res, resident="No")
		self.assertEqual(self.as_user(DESK_USER, factura.preview, mov["name"])["cfe_type"], "e-factura-exportacion")
		mark = len(self.core.calls)
		company = {"name": "UT Empresa Extranjera SA", "doc_type": "nife", "doc": "30712345678", "country": "AR"}
		out = self.generate(mov["name"], buyer={**company, **HOME})
		[asked] = self.asked_since(mark)
		self.assertEqual(asked["buyer"], {"type": "consumer"})
		self.assertEqual(asked["guest"], {"document": {"country": "AR", "copy_on_file": True}})
		[(body, _h)] = self.sent()
		self.assertEqual([(ln["rate"], ln["reason_code"]) for ln in body["lines"]], [("0", "no_residente")])
		self.assertEqual({k: body["buyer"].get(k) for k in ("type", "name", "doc_type", "doc_number", "country")},
		                 {"type": "consumer", "name": company["name"], "doc_type": "nife", "doc_number": "30712345678",
		                  "country": "AR"})
		self.assertEqual((out["invoice"]["cfe_type"], out["invoice"]["total"]), ("e-factura-exportacion", "350.00"))

	# --- (3) no-show: la seña ---------------------------------------------------------------------------------------

	def test_a_no_show_is_invoiced_as_a_forfeit(self):
		res = self.booking()
		frappe.db.set_value("Reservation", res, "status", "No Show")
		mov = self.movement(res, amount="200.00", user=ADMIN_USER)
		mark = len(self.core.calls)
		self.generate(mov["name"], user=ADMIN_USER)
		[asked] = self.asked_since(mark)
		self.assertEqual([(ln["kind"], ln["amount"]) for ln in asked["lines"]], [("forfeit", "200.00")])
		[(body, _h)] = self.sent()
		self.assertEqual([(ln["rate"], ln["reason_code"], ln["unit_amount"]) for ln in body["lines"]],
		                 [("22", "sena_retenida", "200.00")])
		self.assertTrue(body["prices_include_iva"])

	# --- (4) la estancia que cruza el comienzo de la temporada --------------------------------------------------------

	def test_a_stay_across_the_start_of_the_season_splits_the_amount_into_exempt_and_10(self):
		# como del 14 al 17 de noviembre: dos noches fuera de la alta temporada y la tercera dentro
		self.core.season = {d(2)}
		mov = self.movement(self.booking(nights=3), amount="310.00")
		mark = len(self.core.calls)
		self.generate(mov["name"])
		[asked] = self.asked_since(mark)
		self.assertEqual([ln["date"] for ln in asked["lines"]], [d(0), d(1), d(2)])
		[(body, _h)] = self.sent()
		self.assertEqual(sorted((ln["rate"], ln["unit_amount"]) for ln in body["lines"]),
		                 [("0", "200.00"), ("10", "110.00")])
		self.assertEqual(sum(float(ln["unit_amount"]) for ln in body["lines"]), 310)

	def stay(self, check_in: str, rates: tuple, **fields) -> "frappe.model.document.Document":
		"""Una estancia de residente con esas noches, y el IVA de cada una como lo lleva la reserva al guardarse."""
		residence.ensure_fields()
		rows = [{"stay_date": add_days(check_in, i), "rate": rate, "gst_rate": 0} for i, rate in enumerate(rates)]
		extra = fields.get("over_capacity_charge", 0) * len(rates)
		return make_reservation(
			PROP, self.rt, check_in, str(add_days(check_in, len(rates))), guest=make_guest("UT Caja Reparto"),
			auto_price=0, night_rates=rows, uy_declared_residence="Reside en Uruguay",
			amount_after_tax=round(sum(rates) + extra - fields.get("discount_amount", 0), 2), **fields)

	def by_rate(self, name: str) -> dict[str, str]:
		self.generate(name, buyer=BUYER)
		return {ln["rate"]: ln["unit_amount"] for ln in self.sent()[-1][0]["lines"]}

	def test_the_iva_of_the_invoice_is_the_one_of_the_account_to_the_cent(self):
		"""L45-2: partía lo cobrado según lo que vale cada noche SIN su IVA (231 = 115,50 y 115,50)."""
		self.core.seasons = True  # el calendario de verdad: del 16-nov al domingo de Pascua
		for n in range(2, 6):
			make_room(PROP, self.rt, f"UYF-10{n}")
		for case, check_in, rates, fields, want in (
				("empieza la temporada", "2027-11-15", (110, 110), {}, {"0": "110.00", "10": "121.00"}),
				("acaba en Pascua", "2027-03-28", (110, 110), {}, {"10": "121.00", "0": "110.00"}),
				("noches con céntimos", "2027-03-26", (33.33, 66.67, 41.11, 58.89), {}, {"10": "155.22", "0": "58.89"}),
				("con descuento", "2027-11-14", (100, 100, 200), {"discount_amount": 60}, {"0": "170.00", "10": "187.00"}),
				("con huéspedes adicionales", "2027-11-15", (110, 110),
				 {"over_capacity_charge": 20, "over_capacity_reason": "UT"}, {"0": "130.00", "10": "143.00"})):
			with self.subTest(case):
				res = self.stay(check_in, rates, **fields)
				got = self.by_rate(self.movement(res.name, amount=f"{res.amount_after_tax:.2f}")["name"])
				self.assertEqual(got, want)
				taxed = Decimal(got["10"])
				self.assertEqual(taxed - (taxed / Decimal("1.1")).quantize(Decimal("0.01")), Decimal(str(res.tax_amount)))

	def test_an_extra_is_of_the_first_night_not_of_every_one(self):
		"""L45-21: 260 con un extra de 50 cobrado con la tasa de la primera noche salían 123,81 exentos y 136,19 gravados."""
		self.core.seasons = True
		extra = {"description": "UT Bici", "qty": 1, "rate": 50, "amount": 50, "gst_rate": 22}
		extra["experience"] = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Bici",
		                                      "price": 50, "gst_rate": 22}).insert(ignore_permissions=True).name
		for n in range(2, 5):
			make_room(PROP, self.rt, f"UYF-10{n}")
		for case, check_in, amount, want in (
				("empieza la temporada", "2027-11-15", "260.00", {"0": "150.00", "10": "110.00"}),
				("acaba en Pascua", "2027-03-28", "265.00", {"10": "165.00", "0": "100.00"})):
			with self.subTest(case):
				res = self.stay(check_in, (100, 100), addons=[dict(extra)])
				self.assertEqual(self.by_rate(self.movement(res.name, amount=amount)["name"]), want)
		# ya en la cuenta y anulado: no cuenta
		from kamra.folio import open_folio, void_charge
		folio = frappe.get_doc("Folio", open_folio(res))
		void_charge(folio.name, next(c.name for c in folio.charges if c.description == "UT Bici"), "UT")
		self.assertEqual([ln["amount"] for ln in factura._night_lines({"movement_date": check_in}, res, "room")],
		                 ["100.00", "100.00"])

	def test_a_part_payment_and_its_credit_note_split_like_the_whole(self):
		self.core.seasons = True
		res = self.stay("2027-11-15", (110, 110))
		name = self.movement(res.name, amount="115.50")["name"]
		self.assertEqual(self.by_rate(name), {"0": "55.00", "10": "60.50"})
		self.as_user(ADMIN_USER, factura.credit_note, name, amount="23.10", reason="UT", guest_in_hand="0")
		[note] = [r for r in self.rows(name) if r.kind == "Credit note"]
		self.assertEqual(sorted(ln["amount"] for ln in json.loads(note.lines_json)), ["11.00", "12.10"])

	def test_meals_count_with_the_iva_the_account_charges_for_them(self):
		self.core.seasons = True
		residence.ensure_fields()
		plan = frappe.get_doc({"doctype": "Meal Plan", "property": PROP, "plan_name": "UT Media", "meal_plan_name": "UT Media",
		                       "code": "MAP", "price_per_adult": 20, "price_per_child": 10}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, "2027-11-15", "2027-11-17", guest=make_guest("UT Caja Pensión"), auto_price=1,
		                       meal_plan=plan.name, uy_declared_residence="Reside en Uruguay")
		self.assertEqual(float(res.amount_after_tax), 307.6)  # 100 + 48,80 y 110 + 48,80
		name = self.movement(res.name, amount="307.60")["name"]
		self.assertEqual(self.by_rate(name), {"0": "148.80", "10": "158.80"})

	# --- (5) el comprador que pide la ley --------------------------------------------------------------------------

	def test_a_manual_resident_over_the_threshold_without_a_buyer_asks_for_the_document(self):
		mov = self.manual("40000.00")
		with self.assertRaises(factura.NeedsBuyer) as caught:
			self.generate(mov["name"], user=ADMIN_USER)
		self.assertIn("doc", caught.exception.needs)
		self.assertEqual(self.sent(), [])
		self.assertEqual(self.rows(mov["name"]), [])
		self.assertIn("doc", self.as_user(ADMIN_USER, factura.preview, mov["name"])["needs"])
		# con el documento que pide el modal, sale
		buyer = {"name": "UT Cliente", "doc_type": "ci", "doc": "12345672", "country": "UY"}
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=buyer)
		[(body, _h)] = self.sent()
		self.assertEqual((body["buyer"]["doc_number"], body["buyer"]["name"]), ("12345672", "UT Cliente"))
		self.assertEqual(out["invoice"]["state"], "issued")

	def test_the_e_ticket_threshold_is_the_one_core_gives(self):
		"""HR-545: el tope sale de core (la UI se pone al día en su cfe.uy.yaml y solo allí); sin él, se identifica."""
		key = f"kamra_uy:eticket_threshold:{PROP}"
		frappe.cache.delete_value(key)
		self.addCleanup(frappe.cache.delete_value, key)
		mov = self.manual("20000.00")  # neto 16.393,44 pesos: por debajo de 5.000 UI con la UI de 2025
		self.assertNotIn("doc", self.as_user(ADMIN_USER, factura.preview, mov["name"])["needs"])
		self.assertEqual(sum(p == connector.ETICKET_THRESHOLD_PATH for _m, p, _b, _h in self.core.calls), 1)
		# con un tope más bajo que el neto (otra UI en core), lo pide; pasada la hora de la caché
		frappe.cache.delete_value(key)
		self.core.eticket_threshold_uyu = "16000.00"
		self.assertIn("doc", self.as_user(ADMIN_USER, factura.preview, mov["name"])["needs"])
		# core no contesta: el último que dio; sin ninguno, no se sabe el tope, se identifica
		frappe.cache.delete_value(key)
		self.core.down = True
		self.assertEqual(connector.eticket_threshold(PROP), Decimal("16000.00"))
		self.forget_threshold()
		self.assertIsNone(connector.eticket_threshold(PROP))
		self.core.down = False

	# --- (5 bis) el domicilio del comprador (HR-495) ------------------------------------------------------------------

	def test_a_company_is_asked_for_its_tax_address_once_and_it_goes_in_every_invoice(self):
		agency.ensure_fields()
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": f"UT Empresa {uuid.uuid4().hex[:6]}",
		                          "gstin": GOOD_RUT}).insert(ignore_permissions=True)
		stays = [self.booking(), self.booking(start=5)]
		frappe.db.set_value("Reservation", {"name": ["in", stays]}, "company", company.name)
		movs = [self.movement(res)["name"] for res in stays]
		seen = self.as_user(DESK_USER, factura.preview, movs[0])
		self.assertEqual((seen["cfe_type"], seen["needs"], seen["export"]), ("e-factura", ["address", "city"], False))
		with self.assertRaises(factura.NeedsBuyer):
			self.generate(movs[0])
		self.assertEqual(self.sent(), [])
		# lo que manda el modal: el comprador entero, con lo que se acaba de escribir
		self.generate(movs[0], buyer={**seen["buyer"], "address": " Av. Roosevelt  123 ", "city": "Punta del Este"})
		address = {"street": "Av. Roosevelt 123", "city": "Punta del Este"}
		self.assertEqual(self.sent()[-1][0]["buyer"]["address"], address)
		self.assertEqual(agency.fiscal_address(company.name), {"address": address["street"], "city": address["city"]})
		# la segunda factura ya no lo pide
		self.assertEqual(self.as_user(DESK_USER, factura.preview, movs[1])["needs"], [])
		self.generate(movs[1])
		self.assertEqual(self.sent()[-1][0]["buyer"]["address"], address)

	def foreigner(self) -> str:
		return self.movement(self.booking(uy_document_country="Argentina", id_type="Passport", id_number="AB123456"),
		                     resident="No")["name"]

	def test_a_foreign_guest_on_an_e_ticket_is_asked_for_nothing_new_and_the_copy_is_still_kept(self):
		with patch.object(factura, "EXPORT_CONSUMER_TYPE", "e-ticket"):
			mov = self.foreigner()
			seen = self.as_user(DESK_USER, factura.preview, mov)
			self.assertEqual((seen["cfe_type"], seen["needs"], seen["export"]), ("e-ticket", [], True))
			self.generate(mov)
		self.assertNotIn("address", self.sent()[-1][0]["buyer"])

	def test_a_foreign_guest_on_an_export_invoice_is_asked_where_they_live(self):
		with patch.object(factura, "EXPORT_CONSUMER_TYPE", factura.EXPORT_INVOICE):
			mov = self.foreigner()
			seen = self.as_user(DESK_USER, factura.preview, mov)
			self.assertEqual((seen["cfe_type"], seen["needs"], seen["export"]),
			                 (factura.EXPORT_INVOICE, ["address", "city", "state", "address_country"], True))
			self.assertEqual(seen["buyer"]["address_country"], "AR")  # el del documento, propuesto: se confirma
			self.generate(mov, buyer={**seen["buyer"], **HOME})
		self.assertEqual(self.sent()[-1][0]["buyer"]["address"],
		                 {"street": HOME["address"], "city": HOME["city"], "state": HOME["state"], "country": "AR"})

	def test_a_company_invoice_never_carries_where_a_person_lives(self):
		# el modal de un manual: se eligió el país de la persona y después se marcó «Empresa con RUT»
		mov = self.manual("1000.00", resident="No")
		person = {"doc_type": "passport", "doc": "AB123456", "country": "BR", "state": "Brasil", "address_country": "BR"}
		self.generate(mov["name"], user=ADMIN_USER, buyer={
			**person, "name": "UT Empresa", "rut": GOOD_RUT, "address": "Rambla 1", "city": "Maldonado"})
		self.assertEqual(self.sent()[-1][0]["buyer"], {
			"type": "rut", "name": "UT Empresa", "rut": GOOD_RUT, "address": {"street": "Rambla 1", "city": "Maldonado"}})

	def test_what_core_refuses_of_the_address_comes_back_as_what_is_missing(self):
		paths = ("/body/buyer/address", "/body/buyer/address/state", "/body/buyer/address/country")
		error = CoreError(422, "validation_failed", errors=[{"path": p, "message": "x"} for p in paths])
		self.assertEqual(factura._core_needs(error), ["address", "city", "state", "address_country"])

	# --- (6) el doble clic ------------------------------------------------------------------------------------------

	def test_generating_twice_leaves_one_cfe_in_core_and_the_second_click_gets_409(self):
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		with self.assertRaises(rules.CajaConflict):
			self.generate(mov["name"])
		self.assertEqual(len(self.sent()), 1)
		# la respuesta de core que se perdió (Kamra no guardó nada): el reintento lleva la misma clave → el mismo CFE
		frappe.db.delete("UY CFE", {"movement": mov["name"]})
		frappe.db.set_value(rules.DOCTYPE, mov["name"], {"invoice_cfe": None, "had_invoice": 0})
		self.generate(mov["name"])
		keys = [h["Idempotency-Key"] for _b, h in self.sent()]
		self.assertEqual(keys, [f"caja:{mov['name']}:F1"] * 2)
		self.assertEqual(len(self.core.cfes), 1)

	# --- (7) la nota de crédito -------------------------------------------------------------------------------------

	def test_a_partial_credit_note_is_counted_and_a_total_one_lets_invoice_again_as_f2(self):
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "100.00", "UT ajuste del precio", "0")
		self.assertEqual(out["invoice"]["credited"], "100.00")
		self.assertEqual([n["amount"] for n in out["credit_notes"]], ["100.00"])
		self.assertFalse(out["can_invoice"])
		[note] = self.core.bodies(f"/v1/fiscal/cfe/{self.rows(mov['name'])[0].core_cfe_id}/credit-note")
		self.assertEqual((note["reason"], sum(float(ln["amount"]) for ln in note["lines"])),
		                 ("UT ajuste del precio", 100))
		# lo que queda vivo, entero: vuelve «Generar factura» y la corregida es la -F2
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "250.00", "UT anulada", "0")
		self.assertTrue(out["can_invoice"])
		self.generate(mov["name"])
		(body, headers) = self.sent()[-1]
		self.assertEqual((body["invoice_number"], headers["Idempotency-Key"]),
		                 (f"{mov['name']}-F2", f"caja:{mov['name']}:F2"))

	def test_a_partial_credit_note_asked_for_again_without_having_seen_the_first_is_not_made_twice(self):
		# 104D: se perdió la respuesta de la primera y la ventana la pide otra vez con lo que tenía delante
		mov = self.movement(self.booking())
		self.generate(mov["name"])

		def ask(seen):
			return self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "20.00", "UT ajuste", "0", json.dumps(seen))

		[first] = ask([])["credit_notes"]
		with self.assertRaises(rules.CajaConflict) as caught:
			ask([])
		self.assertEqual(str(caught.exception), factura.NOTE_SINCE)
		self.assertEqual([n["uy_cfe"] for n in self.seen(mov["name"])["credit_notes"]], [first["uy_cfe"]])
		# con la primera a la vista, otra igual es a propósito; y una retirada no cuenta como nueva
		second = ask([first["uy_cfe"]])["credit_notes"][1]
		self.assertEqual(self.seen(mov["name"])["invoice"]["credited"], "40.00")
		frappe.db.set_value("UY CFE", second["uy_cfe"], "status", "Not needed")
		self.assertEqual(len(ask([first["uy_cfe"]])["credit_notes"]), 2)

	def test_a_partial_credit_note_for_the_difference_clears_the_mismatch_and_another_amount_does_not(self):
		# L39X-4: la marca compara el monto con lo vivo de la factura (total − acreditado), no con su total
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		self.as_user(ADMIN_USER, api.save_movement, json.dumps({"name": mov["name"], "amount": "300.00"}), True)
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_mismatch"), 1)
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "20.00", "UT otra cantidad", "0")
		self.assertTrue(out["invoice_mismatch"])
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "30.00", "UT la diferencia", "0")
		self.assertEqual(out["invoice"]["credited"], "50.00")
		self.assertFalse(out["invoice_mismatch"])
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_mismatch"), 0)

	# --- (8) core caído -----------------------------------------------------------------------------------------------

	def test_with_core_down_the_invoice_waits_and_the_sweep_sends_it_when_core_is_back(self):
		mov = self.movement(self.booking())
		self.core.down = True
		out = self.generate(mov["name"])
		self.assertEqual(out["invoice"]["state"], "pending")
		[row] = self.rows(mov["name"])
		self.assertEqual(row.status, "Pending")
		self.core.down = False
		sync.sweep()
		[row] = self.rows(mov["name"])
		self.assertEqual((row.status, row.core_status), ("Sent", "issued"))
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_state"), "issued")
		[(body, _h)] = self.sent()[-1:]
		self.assertEqual([ln["unit_amount"] for ln in body["lines"]], ["350.00"])

	def test_an_invoice_that_waits_keeps_its_own_copy_of_the_document(self):
		"""89D: es la prueba del 0 %. Pedida con core caído o sin la cotización, la foto se cambia por otra mientras espera."""
		frappe.db.set_value("Property", PROP, "id_retention", "Store")
		frappe.clear_document_cache("Property", PROP)
		cases = product(("core", "cotización"), ("otra foto", "ninguna", "otro documento"))
		for n, (why, later) in enumerate(cases):
			with self.subTest(why=why, later=later):
				self.waits_with_its_copy(why, later, start=2 * n)

	def waits_with_its_copy(self, why: str, later: str, start: int) -> None:
		def picture(shade: int) -> str:
			out = io.BytesIO()
			Image.new("RGB", (60, 40), (shade, 90, 40)).save(out, "PNG")
			return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()

		def bytes_of(doctype: str, name: str, url: str) -> bytes:
			file = frappe.db.get_value("File", {"attached_to_doctype": doctype, "attached_to_name": name, "file_url": url})
			return frappe.get_doc("File", file).get_content(encodings=[])

		res = self.booking(start=start, uy_document_country="Argentina", residence_country="Argentina", id_type="Passport",
		                   id_number="AB123456")
		guest = frappe.db.get_value("Reservation", res, "guest")
		guest_documents.save_guest_file(guest, "id", picture(200))
		first = bytes_of("Guest", guest, frappe.db.get_value("Guest", guest, "id_file"))
		mov = self.movement(res, resident="No")["name"]
		late = patch.object(fx, "quote", side_effect=fx.FxPendingError("UT")) if why == "cotización" else nullcontext()
		self.core.down = why == "core"
		with late:
			self.assertEqual(self.generate(mov, buyer=HOME)["invoice"]["state"], "pending")
		[row] = self.rows(mov)
		if later == "otra foto":
			guest_documents.save_guest_file(guest, "id", picture(20))
		elif later == "ninguna":
			guest_documents.remove_guest_file(guest, "id")
		else:
			frappe.db.set_value("Guest", guest, "id_number", "ZZ999999")
			guest_documents.save_guest_file(guest, "id", picture(20))
		self.core.down = False
		self.assertEqual(factura.process_movement(mov)["sent"], 1)
		[row] = self.rows(mov)
		copy = frappe.db.get_value("UY CFE", row.name, "document_copy")
		number = self.sent()[-1][0]["buyer"]["doc_number"]
		self.assertEqual((number, bytes_of("UY CFE", row.name, copy) == first),
		                 ("ZZ999999", False) if later == "otro documento" else ("AB123456", True))

	# --- (9) sin proveedor: el número del portal ----------------------------------------------------------------------

	def test_without_the_provider_the_number_from_the_portal_is_recorded_by_hand(self):
		self.core.contingency = True
		mov = self.movement(self.booking())
		out = self.generate(mov["name"])
		self.assertEqual(out["invoice"]["state"], "pending")
		out = self.as_user(ADMIN_USER, factura.record_manual, out["invoice"]["uy_cfe"], "A", "123", "2026-12-13")
		inv = out["invoice"]
		self.assertEqual((inv["state"], inv["by_hand"], inv["serie"], inv["number"], inv["invoice_date"]),
		                 ("issued", True, "A", "123", "2026-12-13"))
		[manual] = [b for m, p, b, _h in self.core.calls if p.endswith("/manual-issue")]
		self.assertEqual((manual["via"], manual["type_code"]), ("portal", 101))

	# --- (9b) con Gsoft: lo que se reintenta solo no se hace en el portal (71G), y la hoja para imprimir (72C) ---------

	def test_with_the_provider_what_retries_alone_is_not_recorded_by_the_desk_and_what_it_issued_prints(self):
		self.core.contingency, self.core.contingency_code = True, "provider_unavailable"
		mov = self.movement(self.booking())
		inv = self.generate(mov["name"])["invoice"]
		self.assertEqual((inv["state"], inv["way"], inv["recordable"]), ("pending", "retry", True))
		by_hand = (factura.record_manual, inv["uy_cfe"], "A", "123", "2026-12-13")
		with self.assertRaisesRegex(frappe.PermissionError, "solo quien administra"):
			self.as_user(DESK_USER, *by_hand)
		self.assertFalse([p for _m, p, _b, _h in self.core.calls if p.endswith("/manual-issue")])
		# Gsoft no confirmó si salió: core ya no la emite, y se busca en el portal
		frappe.db.set_value("UY CFE", inv["uy_cfe"], "error", "provider_ambiguous: UT")
		self.assertEqual(self.seen(mov["name"])["invoice"]["way"], "search")
		# sale, con su hoja (/factura); la de su nota de crédito, en la nota
		[row] = self.rows(mov["name"])
		cfe = self.core.cfes[row.core_cfe_id]
		cfe.update(status="issued", serie="A", number="7", issued_via="provider", error=None,
		           issued_at="2026-12-20T15:01:00Z", updated_at="2026-12-20T15:01:00Z")
		connector.refresh(row.name)
		inv = self.seen(mov["name"])["invoice"]
		self.assertEqual((inv["state"], inv["way"], inv["recordable"], inv["pdf_url"]),
		                 ("issued", None, False, f"/factura?n={row.name}"))
		self.core.contingency = False
		[note] = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "350.00", "UT anulada", "0")["credit_notes"]
		frappe.db.set_value("UY CFE", note["uy_cfe"], "issued_via", "provider")
		[note] = self.seen(mov["name"])["credit_notes"]
		self.assertEqual((note["state"], note["pdf_url"]), ("issued", f"/factura?n={note['uy_cfe']}"))

	def test_with_core_down_what_the_law_asks_is_asked_at_once_and_what_stopped_says_what_it_lacks(self):
		name = self.foreigner()
		self.core.down = True
		with self.assertRaises(factura.CoreDown):
			self.as_user(DESK_USER, factura.preview, name)
		self.assertTrue({"address", "city", "state"} <= set(frappe.local.response["needs"]))
		with self.assertRaises(factura.NeedsBuyer):
			self.generate(name)
		self.assertFalse(self.rows(name))
		out = self.generate(name, buyer=HOME)
		self.assertEqual((out["invoice"]["state"], out["invoice"]["way"]), ("pending", "retry"))
		# lo que se pidió sin ellos (de antes de esto) se para al volver, y dice cuáles faltan
		[row] = self.rows(name)
		asked = json.loads(row.request_json)
		frappe.db.set_value("UY CFE", row.name, "request_json", json.dumps({"caja": {**asked["caja"], "buyer": {}}}))
		self.core.down = False
		sync.sweep()
		inv = self.seen(name, DESK_USER)["invoice"]
		self.assertEqual((inv["state"], inv["reason"]), ("needs_attention", None))
		self.assertTrue({"address", "city", "state"} <= set(inv["lacks"]))
		out = self.generate(name, buyer=HOME)
		self.assertEqual((out["invoice"]["state"], out["invoice"]["lacks"]), ("issued", []))

	def test_what_does_not_sort_itself_out_says_so_at_once_and_what_takes_long_after_half_an_hour(self):
		self.core.contingency, self.core.contingency_code = True, "provider_error"
		inv = self.generate((mov := self.movement(self.booking()))["name"])["invoice"]
		self.assertEqual((inv["way"], inv["reason"]), ("call", None))  # a recepción, sin el motivo
		self.assertEqual(self.seen(mov["name"])["invoice"]["reason"], "provider_error: UT")
		frappe.db.set_value("UY CFE", inv["uy_cfe"], "error", "provider_unavailable: UT")
		self.assertEqual(self.seen(mov["name"])["invoice"]["way"], "retry")
		frappe.db.set_value("UY CFE", inv["uy_cfe"], "creation", frappe.utils.add_to_date(None, minutes=-31))
		self.assertEqual(self.seen(mov["name"])["invoice"]["way"], "call")

	def test_a_number_by_hand_asks_the_provider_first_and_what_it_had_issued_is_shown(self):
		self.core.contingency, self.core.contingency_code = True, "provider_ambiguous"
		inv = self.generate((mov := self.movement(self.booking()))["name"])["invoice"]
		by_hand = (ADMIN_USER, factura.record_manual, inv["uy_cfe"], "A", "900", "2026-12-13")
		self.core.manual = "unverified"
		with self.assertRaisesRegex(frappe.ValidationError, "dos veces"):
			self.as_user(*by_hand)
		self.assertTrue(frappe.local.response.pop("unverified"))
		self.assertEqual(self.seen(mov["name"])["invoice"]["state"], "pending")
		self.core.manual = "issued"
		out = self.as_user(*by_hand)
		self.assertTrue(out["already_issued"])
		self.assertEqual((out["invoice"]["number"], out["invoice"]["by_hand"]), ("7", False))
		self.assertNotIn("manual", json.loads(self.rows(mov["name"])[0].request_json))

	# --- (10) sin proveedor: la nota de crédito, también a mano --------------------------------------------------------

	def test_without_the_provider_the_credit_note_waits_and_is_recorded_by_hand_as_102(self):
		self.core.contingency = True
		mov = self.movement(self.booking())
		invoice = self.generate(mov["name"])["invoice"]
		self.as_user(ADMIN_USER, factura.record_manual, invoice["uy_cfe"], "A", "123", "2026-12-13")
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "350.00", "UT anulada", "0")
		[note] = out["credit_notes"]
		self.assertEqual(note["state"], "pending")
		out = self.as_user(ADMIN_USER, factura.record_manual, note["uy_cfe"], "A", "124", "2026-12-13T10:30")
		self.assertEqual([(n["state"], n["number"]) for n in out["credit_notes"]], [("issued", "124")])
		self.assertEqual([b["type_code"] for m, p, b, _h in self.core.calls if p.endswith("/manual-issue")],
		                 [101, 102])
		self.assertTrue(out["can_invoice"])

	# --- (11) quién --------------------------------------------------------------------------------------------------

	def test_the_desk_invoices_the_movement_of_a_reservation_but_not_a_manual_one(self):
		mov = self.movement(self.booking())
		self.assertEqual(self.generate(mov["name"])["invoice"]["state"], "issued")
		manual = self.manual("100.00")
		with self.assertRaises(frappe.PermissionError):
			self.generate(manual["name"])
		self.assertEqual(len(self.sent()), 1)

	# --- 2.ª vuelta (REVISION-caja §HR-485) ---------------------------------------------------------------------------

	def test_after_core_refuses_the_buyer_the_next_click_uses_f2_and_the_movement_is_invoiced(self):
		# Kamra no pide el documento (por debajo de su tope), core sí (su `checkBuyer`): 422 guardado bajo la clave F1
		self.core.cap = 5000
		mov = self.manual("10000.00")
		with self.assertRaises(factura.NeedsBuyer) as caught:
			self.generate(mov["name"], user=ADMIN_USER)
		self.assertIn("doc", caught.exception.needs)
		self.assertEqual([(r.reference_number, r.status) for r in self.rows(mov["name"])],
		                 [(f"{mov['name']}-F1", "Not needed")])
		# con el comprador completo: la clave siguiente, no la F1 (core respondería idempotency_conflict)
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=BUYER)
		self.assertEqual([h["Idempotency-Key"] for _b, h in self.sent()],
		                 [f"caja:{mov['name']}:F1", f"caja:{mov['name']}:F2"])
		self.assertEqual(self.sent()[-1][0]["invoice_number"], f"{mov['name']}-F2")
		self.assertEqual(len(self.core.cfes), 1)
		self.assertEqual(out["invoice"]["state"], "issued")
		self.assertFalse(out["can_invoice"])

	def test_an_invoice_core_never_issued_and_stopped_by_the_sweep_lets_invoice_again_as_f2(self):
		mov = self.manual("40000.00")  # por encima del tope: pide el documento
		self.core.down = True
		self.generate(mov["name"], user=ADMIN_USER)
		self.core.down = False
		sync.sweep()  # sin nadie delante que dé el documento: «Needs attention»
		out = self.as_user(ADMIN_USER, api._movement, frappe.get_doc(rules.DOCTYPE, mov["name"]))
		self.assertEqual(out["invoice"]["state"], "needs_attention")
		self.assertTrue(out["can_invoice"])
		with self.assertRaises(factura.Unprocessable):  # no se emitió: no lleva nota de crédito
			self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "100.00", "UT anulada", "0")
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=BUYER)
		self.assertEqual((out["invoice"]["state"], out["can_invoice"]), ("issued", False))
		self.assertEqual([(r.reference_number, r.status) for r in self.rows(mov["name"])],
		                 [(f"{mov['name']}-F1", "Not needed"), (f"{mov['name']}-F2", "Sent")])
		[(body, headers)] = self.sent()
		self.assertEqual((body["invoice_number"], headers["Idempotency-Key"]),
		                 (f"{mov['name']}-F2", f"caja:{mov['name']}:F2"))

	def test_a_second_click_that_meets_the_first_ones_commit_at_the_lock_gets_a_clean_409(self):
		# con dos conexiones, el clic que espera al cerrojo choca con la instantánea (1020, QueryDeadlockError): aquí se
		# simula el choque; la transacción nueva que pide (rollback) es la misma conexión de la prueba
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		real, seen = factura._movement_for, []

		def racing(name, *, lock=False):
			seen.append(lock)
			if len(seen) == 1:
				raise frappe.QueryDeadlockError("(1020, 'Record has changed since last read')")
			return real(name, lock=lock)

		with patch.object(factura, "_movement_for", racing), patch.object(frappe.db, "rollback") as rollback:
			with self.assertRaises(rules.CajaConflict):
				self.generate(mov["name"])
		self.assertEqual((seen, rollback.call_count), ([True, True], 1))
		self.assertEqual(len(self.sent()), 1)

	@contextmanager
	def cut_after_core_accepts(self, path: str):
		"""Core acepta lo siguiente que se le pida en `path` y el proceso se corta antes de que Kamra guarde la respuesta:
		queda lo que ya estaba guardado (aquí, un savepoint puesto en cada `commit`)."""
		real, saved = self.core.request, []

		def commit():
			saved.append(f"ut_{uuid.uuid4().hex[:8]}")
			frappe.db.savepoint(saved[-1])

		def request(method, url, data=None, headers=None, timeout=None):
			resp = real(method, url, data=data, headers=headers, timeout=timeout)
			if url.endswith(path):
				raise KeyboardInterrupt
			return resp

		commit()
		with patch.object(self.core, "request", request), patch.object(connector, "commit", commit):
			with self.assertRaises(KeyboardInterrupt):
				yield
		frappe.db.rollback(save_point=saved[-1])
		frappe.clear_document_cache(rules.DOCTYPE)

	def test_a_cut_after_core_accepts_never_bills_twice_even_if_the_buyer_changes(self):
		"""L45-19: 484 en core y 242 en Kamra. La petición no estaba guardada: con otro comprador, otro cuerpo con la misma
		clave (409) y, al volver a pulsar, otra factura."""
		name = self.movement(self.booking(), amount="242.00")["name"]
		with self.cut_after_core_accepts("/v1/fiscal/cfe"):
			self.generate(name, buyer=BUYER)
		seen = self.seen(name, DESK_USER)
		self.assertEqual((seen["invoice"]["state"], seen["can_invoice"]), ("pending", False))
		with self.assertRaises(rules.CajaConflict):  # otro comprador: no sale otra
			self.generate(name, buyer={**BUYER, "name": "UT Otro"})
		self.assertEqual(factura.process_movement(name)["sent"], 1)
		(first, key), (again, same_key) = self.sent()
		self.assertEqual((again, same_key["Idempotency-Key"]), (first, key["Idempotency-Key"]))
		self.assertEqual((len(self.core.cfes), self.seen(name)["invoice"]["state"]), (1, "issued"))
		# la nota de crédito, igual: pedir otra cantidad tras el corte no acredita de más
		with self.cut_after_core_accepts("/credit-note"):
			self.as_user(ADMIN_USER, factura.credit_note, name, "242.00", "UT", "0")
		self.assertEqual(self.seen(name)["invoice"]["credited"], "242.00")
		with self.assertRaises(rules.CajaConflict):
			self.as_user(ADMIN_USER, factura.credit_note, name, "24.20", "UT otra", "0")
		self.assertEqual(factura.process_movement(name)["sent"], 1)
		self.assertEqual((len(self.core.cfes), self.seen(name)["can_invoice"]), (2, True))

	def test_an_invoice_the_sweep_sends_is_kept_before_core_gets_it(self):
		"""L45-19: pedida con core caído, el cuerpo lo hace el barrido. Si se corta al mandarlo y cambia la reserva, el
		siguiente manda el mismo."""
		res = self.booking()
		name = self.movement(res, amount="242.00")["name"]
		self.core.down = True
		self.generate(name)
		self.core.down = False
		with self.cut_after_core_accepts("/v1/fiscal/cfe"):
			factura.process_movement(name)
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"),
		                    {"full_name": "UT Otro", "guest_name": "UT Otro"}
		                    if frappe.get_meta("Guest").has_field("guest_name") else {"full_name": "UT Otro"})
		mark = len(self.sent())
		self.assertEqual(factura.process_movement(name)["sent"], 1)
		self.assertEqual(self.sent()[mark:][0][0], self.sent()[mark - 1][0])
		self.assertEqual((self.originals(name), len(self.core.cfes)), ([("F1", "Sent")], 1))

	def test_a_manual_with_an_invoice_attempt_core_refused_cannot_be_deleted_and_says_so(self):
		self.core.cap = 5000
		mov = self.manual("10000.00")
		with self.assertRaises(factura.NeedsBuyer):
			self.generate(mov["name"], user=ADMIN_USER)
		out = self.as_user(ADMIN_USER, api._movement, frappe.get_doc(rules.DOCTYPE, mov["name"]))
		self.assertEqual((out["had_invoice"], out["can_delete"]), (False, False))
		with self.assertRaises(rules.CajaConflict) as caught:
			self.as_user(ADMIN_USER, api.delete_movement, mov["name"])
		self.assertEqual(str(caught.exception), api.NO_DELETE_FISCAL)
		self.assertTrue(frappe.db.exists(rules.DOCTYPE, mov["name"]))

	# --- la estancia que cruza el cambio de IVA: dos facturas (D-HR-57, HR-500) -----------------------------------------

	def crossing(self, amount: str = "231.00") -> str:
		"""El movimiento de un residente del 15 al 17-nov-2027 (110 exentas y 110 al 10 %), con el core que no las junta."""
		self.core.seasons = self.core.split = True
		return self.movement(self.stay("2027-11-15", (110, 110)).name, amount=amount)["name"]

	def refusing(self, key: str, status: int = 422):
		"""Core rechaza esa `Idempotency-Key` (o, con 503, no contesta) y acepta lo demás."""
		real = self.core.request

		def request(method, url, data=None, headers=None, timeout=None):
			if (headers or {}).get("Idempotency-Key") != key:
				return real(method, url, data=data, headers=headers, timeout=timeout)
			self.core.calls.append((method, url[len("http://core.test"):], json.loads(data), headers))
			return _Resp(status, {"code": "validation_failed" if status == 422 else "upstream_unavailable",
			                      "status": status, "title": "UT no", "type": "about:blank", "request_id": "r",
			                      "errors": [{"path": "/body/lines", "message": "UT no"}]})
		return patch.object(self.core, "request", request)

	def originals(self, name: str) -> list[tuple]:
		return [(r.reference_number.rsplit("-", 1)[1], r.status) for r in self.rows(name) if r.kind == "Original"]

	@contextmanager
	def slow_core(self, hold: float, deaf_from: float | None = None):
		"""Core tarda `hold` s en contestar al CFE (lo intenta en línea y el proveedor no contesta): lo crea al recibirlo
		y, mientras sigue, la misma clave contesta 409 `idempotency_in_progress` (services/core/src/app.ts); después,
		el mismo CFE. El reloj es de mentira: lo adelantan el corte por tiempo del cliente y la espera de Kamra. Da la
		lista de cada petición del CFE: (segundo, lo que contestó). `deaf_from`: desde ese segundo core ya no contesta
		nada (cada petición se corta al agotar su tiempo)."""
		real, clock, flying, posts = self.core.request, [0.0], {}, []

		class Clock:
			@staticmethod
			def monotonic():
				return clock[0]

			@staticmethod
			def sleep(seconds):
				clock[0] += seconds

		def request(method, url, data=None, headers=None, timeout=None):
			key = (headers or {}).get("Idempotency-Key")
			if method != "POST" or not url.endswith("/v1/fiscal/cfe") or not key:
				return real(method, url, data=data, headers=headers, timeout=timeout)
			if deaf_from is not None and clock[0] >= deaf_from:
				posts.append((clock[0], "timeout"))
				clock[0] += timeout
				raise requests.exceptions.ReadTimeout("Read timed out")
			if key in flying and clock[0] < flying[key]:
				posts.append((clock[0], 409))
				return _Resp(409, {"code": "idempotency_in_progress", "status": 409, "title": "x",
				                   "type": "about:blank", "request_id": "r"})
			resp = real(method, url, data=data, headers=headers, timeout=timeout)
			if key in flying:
				posts.append((clock[0], resp.status_code))
				return resp
			flying[key] = clock[0] + hold
			if timeout < hold:
				posts.append((clock[0], "timeout"))
				clock[0] += timeout
				raise requests.exceptions.ReadTimeout("Read timed out")
			clock[0] += hold
			posts.append((clock[0], resp.status_code))
			return resp

		self.slow_clock = clock
		with patch.object(self.core, "request", request), patch.object(connector, "time", Clock, create=True):
			yield posts

	def test_with_core_slow_the_invoice_waits_and_keeps_the_id_of_the_cfe_core_made(self):
		"""HR-554: Gsoft sin contestar, core retiene la respuesta 16 s (8 s por cada una de sus dos llamadas). Kamra
		cortaba a los 4 s y su reintento llevaba la misma clave con la primera en curso: 409 y la fila «Pending» sin el
		id del CFE que core sí creó. Ahora espera a core: una sola petición, y la fila con su id."""
		name = self.movement(self.booking(), amount="242.00")["name"]
		with self.slow_core(16) as posts:
			self.generate(name, buyer=BUYER)
		self.assertEqual([outcome for _at, outcome in posts], [202])
		(row,) = self.rows(name)
		self.assertEqual((len(self.core.cfes), row.status), (1, "Sent"))
		self.assertIn(row.core_cfe_id, self.core.cfes)

	def test_a_key_still_in_progress_is_waited_for_and_the_row_keeps_the_id(self):
		"""HR-554: core todavía más lento (25 s): el cliente corta y su reintento recibe 409 `idempotency_in_progress`.
		Kamra pregunta otra vez con la misma clave hasta que core contesta el CFE, y apunta su id y su estado; sin
		repetir nada que core no haya terminado. La nota de crédito, igual."""
		name = self.movement(self.booking(), amount="242.00")["name"]
		with self.slow_core(25) as posts:
			self.generate(name, buyer=BUYER)
		self.assertEqual(posts[0][1], "timeout")
		self.assertEqual({outcome for _at, outcome in posts[1:-1]}, {409})
		self.assertGreaterEqual(posts[-1][0], 25)
		(row,) = self.rows(name)
		self.assertEqual((len(self.core.cfes), row.status), (1, "Sent"))
		self.assertIn(row.core_cfe_id, self.core.cfes)
		self.assertEqual(self.seen(name)["invoice"]["state"], "issued")

	def test_waiting_for_core_never_takes_longer_than_its_30_seconds_in_all(self):
		"""HR-554 (revisión del 64): el plazo de la espera es el TOTAL. Core sigue con el CFE y, desde el segundo 28, ya
		no contesta nada: antes, la última pregunta llevaba sus 20 s y el reintento del cliente otros 20 (unos 70 s con el
		movimiento cerrado); ahora la última pregunta lleva lo que queda y a los 30 s la fila queda «Pending» para el
		barrido, con la misma clave."""
		name = self.movement(self.booking(), amount="242.00")["name"]
		with self.slow_core(100, deaf_from=28) as posts:
			self.generate(name, buyer=BUYER)
		self.assertEqual(posts[-1][1], "timeout")
		self.assertLessEqual(self.slow_clock[0], connector.CFE_WAIT)
		(row,) = self.rows(name)
		self.assertEqual((row.status, row.core_cfe_id or None), ("Pending", None))

	def seen(self, name: str, user: str = ADMIN_USER) -> dict:
		return self.as_user(user, api._movement, frappe.get_doc(rules.DOCTYPE, name))

	def test_a_stay_across_the_change_of_iva_goes_out_in_two_invoices_that_add_up_to_what_was_paid(self):
		name = self.crossing()
		shown = self.as_user(DESK_USER, factura.preview, name)
		self.assertEqual([(p["cfe_type"], p["amount"]) for p in shown["parts"]],
		                 [("e-ticket", "110.00"), ("e-ticket", "121.00")])
		self.assertEqual(self.sent(), [])  # enseñarlo no pide nada
		out = self.generate(name)
		self.assertEqual(self.originals(name), [("F1", "Not needed"), ("F2", "Sent"), ("F3", "Sent")])
		bodies = [b for b, _h in self.sent()[1:]]
		self.assertEqual([[(ln["rate"], ln["unit_amount"]) for ln in b["lines"]] for b in bodies],
		                 [[("0", "110.00")], [("10", "121.00")]])
		self.assertEqual([b["payments"][0]["amount"] for b in bodies], ["110.00", "121.00"])
		inv = out["invoice"]
		self.assertEqual((inv["state"], inv["total"], inv["credited"]), ("issued", "231.00", "0.00"))
		self.assertEqual([(p["state"], p["total"], p["rates"]) for p in inv["parts"]],
		                 [("issued", "110.00", ["0"]), ("issued", "121.00", ["10"])])
		self.assertEqual((out["can_invoice"], out["invoice_mismatch"]), (False, False))
		with self.assertRaises(rules.CajaConflict):
			self.generate(name)
		self.assertEqual(len(self.core.cfes), 2)

	def test_the_two_invoices_count_as_one_sale_in_the_list_the_export_and_the_receipt(self):
		from kamra_uy.www import recibo_caja

		name = self.crossing()
		parts = self.generate(name)["invoice"]["parts"]
		numbers = [f"{p['serie']}-{p['number']}" for p in parts]
		for number in numbers:  # se encuentra por cualquiera de los dos números
			found = self.as_user(ADMIN_USER, api.list_movements, date_from="2020-01-01", date_to="2030-12-31", q=number)
			self.assertEqual([(r["name"], r["amount"]) for r in found["rows"] if r["name"] == name], [(name, "231.00")])
		self.assertEqual(recibo_caja._factura(name), " y ".join(numbers))
		self.as_user(ADMIN_USER, api.export_movements, fmt="csv", date_from="2020-01-01", date_to="2030-12-31", q=name)
		[row] = [ln.split(";") for ln in bytes(frappe.local.response["filecontent"]).decode("utf-8-sig").splitlines()
		         if ln.startswith(name)]
		self.assertIn("231,00", row)
		self.assertIn(" y ".join(p["number"] for p in parts), row)

	def test_if_one_invoice_goes_out_and_the_other_does_not_only_the_missing_one_is_asked_again(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F3"):
			out = self.generate(name)
		self.assertEqual([(p["state"], p["missing"]) for p in out["invoice"]["parts"]],
		                 [("issued", False), ("needs_attention", True)])
		self.assertEqual((out["invoice"]["state"], out["can_invoice"]), ("needs_attention", True))
		with self.assertRaises(frappe.PermissionError):  # una ya salió: recepción no cambia el movimiento
			self.as_user(DESK_USER, api.save_movement, json.dumps({"name": name, "amount": "300.00"}))
		shown = self.as_user(DESK_USER, factura.preview, name)
		self.assertEqual((shown["missing"], [p["amount"] for p in shown["parts"]]), (True, ["121.00"]))
		mark = len(self.sent())
		out = self.generate(name)
		[(body, headers)] = self.sent()[mark:]
		self.assertEqual((headers["Idempotency-Key"], [ln["unit_amount"] for ln in body["lines"]]),
		                 (f"caja:{name}:F4", ["121.00"]))
		self.assertEqual(body["fx_rate"], connector.fx_rate(PROP, "USD"))
		self.assertEqual(self.originals(name),
		                 [("F1", "Not needed"), ("F2", "Sent"), ("F3", "Not needed"), ("F4", "Sent")])
		self.assertEqual([p["total"] for p in out["invoice"]["parts"]], ["110.00", "121.00"])
		self.assertEqual((out["invoice"]["state"], out["can_invoice"], len(self.core.cfes)), ("issued", False, 2))

	def test_if_core_does_not_answer_for_the_second_the_sweep_sends_it_with_its_own_key(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F3", status=503):
			out = self.generate(name)
		self.assertEqual((out["invoice"]["state"], out["can_invoice"]), ("pending", False))
		sync.sweep()
		self.assertEqual(self.originals(name), [("F1", "Not needed"), ("F2", "Sent"), ("F3", "Sent")])
		keys = [h["Idempotency-Key"].rsplit(":", 1)[1] for _b, h in self.sent()]
		self.assertEqual((keys[:2], set(keys[2:]), len(self.core.cfes)), (["F1", "F2"], {"F3"}, 2))
		self.assertEqual(self.seen(name)["invoice"]["state"], "issued")

	def test_asked_with_core_down_the_sweep_splits_it_too(self):
		name = self.crossing()
		self.core.down = True
		self.generate(name)
		self.core.down = False
		sync.sweep()
		self.assertEqual(self.originals(name), [("F1", "Not needed"), ("F2", "Sent"), ("F3", "Sent")])
		self.assertEqual(self.seen(name)["invoice"]["total"], "231.00")

	def test_a_note_asked_before_core_splits_the_invoice_waits_until_both_are_out(self):
		"""L45, H1: «Generar factura» se corta con la fila guardada y se pide la nota antes del barrido. Quedaba apuntando a la
		fila que core parte en dos, delante en la cola: las dos facturas no salían nunca."""
		for amount in ("100.00", "231.00"):
			with self.subTest(amount):
				name = self.crossing()
				before = len(self.core.cfes)
				with self.cut_after_core_accepts("/v1/fiscal/cfe"):  # aquí core dice que van dos: no emite ninguna
					self.generate(name)
				self.assertEqual((self.originals(name), len(self.core.cfes)), ([("F1", "Pending")], before))
				said = None
				try:
					self.as_user(ADMIN_USER, factura.credit_note, name, amount, "UT devolución", "0")
				except rules.CajaConflict as e:
					said = str(e)
				factura.process_movement(name)
				self.assertEqual(self.originals(name), [("F1", "Not needed"), ("F2", "Sent"), ("F3", "Sent")])
				self.assertEqual((said, len(self.core.cfes)), (factura.NOTE_NOT_YET, before + 2))
				# ya salieron: la misma nota se acepta, y sale
				out = self.as_user(ADMIN_USER, factura.credit_note, name, amount, "UT devolución", "0")
				self.assertEqual(({n["state"] for n in out["credit_notes"]}, self.seen(name)["invoice"]["credited"]),
				                 ({"issued"}, amount))
				frappe.db.set_value("Reservation", frappe.db.get_value(rules.DOCTYPE, name, "reservation"), "status",
				                    "Cancelled")  # deja libre la habitación para la otra vuelta

	def test_if_core_refuses_the_first_neither_goes_out_and_the_sale_is_asked_whole_again(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F2"), self.assertRaises(factura.Unprocessable):
			self.generate(name)
		self.assertEqual({status for _n, status in self.originals(name)}, {"Not needed"})
		sync.sweep()
		self.assertEqual(len(self.core.cfes), 0)
		out = self.generate(name)
		self.assertEqual((out["invoice"]["state"], out["invoice"]["total"], len(self.core.cfes)), ("issued", "231.00", 2))

	def test_without_the_provider_each_invoice_and_each_note_gets_its_own_number_by_hand(self):
		self.core.contingency = True
		name = self.crossing()
		first, second = self.generate(name)["invoice"]["parts"]
		out = self.as_user(ADMIN_USER, factura.record_manual, first["uy_cfe"], "A", "501", "2027-11-17")
		self.assertEqual((out["invoice"]["state"], [p["state"] for p in out["invoice"]["parts"]], out["can_invoice"]),
		                 ("pending", ["issued", "pending"], False))
		out = self.as_user(ADMIN_USER, factura.record_manual, second["uy_cfe"], "A", "502", "2027-11-17")
		self.assertEqual((out["invoice"]["state"], [p["number"] for p in out["invoice"]["parts"]]),
		                 ("issued", ["501", "502"]))
		out = self.as_user(ADMIN_USER, factura.credit_note, name, "231.00", "UT anulada", "0")
		self.assertEqual([n["state"] for n in out["credit_notes"]], ["pending", "pending"])
		for i, note in enumerate(out["credit_notes"]):
			out = self.as_user(ADMIN_USER, factura.record_manual, note["uy_cfe"], "A", str(601 + i), "2027-11-18")
		self.assertEqual([n["state"] for n in out["credit_notes"]], ["issued", "issued"])
		self.assertTrue(out["can_invoice"])

	def test_a_refund_is_shared_by_what_each_night_paid_and_the_rest_cancels_both(self):
		name = self.crossing()
		self.generate(name)
		out = self.as_user(ADMIN_USER, factura.credit_note, name, "23.10", "UT parcial", "0")
		self.assertEqual([p["credited"] for p in out["invoice"]["parts"]], ["11.00", "12.10"])
		self.assertEqual((out["invoice"]["credited"], out["can_invoice"]), ("23.10", False))
		with self.assertRaises(factura.Unprocessable):
			self.as_user(ADMIN_USER, factura.credit_note, name, "208.00", "UT de más", "0")
		out = self.as_user(ADMIN_USER, factura.credit_note, name, "207.90", "UT el resto", "0")
		self.assertEqual([p["credited"] for p in out["invoice"]["parts"]], ["110.00", "121.00"])
		self.assertTrue(out["can_invoice"])
		out = self.generate(name)  # y se puede facturar de nuevo: otras dos
		self.assertEqual(([p["credited"] for p in out["invoice"]["parts"]], out["invoice"]["total"]),
		                 (["0.00", "0.00"], "231.00"))

	def test_a_refund_whose_second_note_core_refuses_is_completed_by_asking_for_the_rest(self):
		name = self.crossing()
		self.generate(name)
		with self.refusing(f"caja:{name}:NC2"):
			out = self.as_user(ADMIN_USER, factura.credit_note, name, "23.10", "UT parcial", "0")
		self.assertEqual([p["credited"] for p in out["invoice"]["parts"]], ["11.00", "0.00"])
		self.assertEqual([n["state"] for n in out["credit_notes"]], ["issued", "needs_attention"])
		out = self.as_user(ADMIN_USER, factura.credit_note, name, "12.10", "UT lo que faltó", "0")
		self.assertEqual([p["credited"] for p in out["invoice"]["parts"]], ["11.00", "12.10"])
		self.assertEqual([n["state"] for n in out["credit_notes"]], ["issued", "issued"])

	def test_with_one_invoice_missing_the_one_that_went_out_can_be_cancelled_and_the_sale_starts_again(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F3"):
			self.generate(name)
		with self.assertRaises(factura.Unprocessable):  # solo se acredita lo que salió
			self.as_user(ADMIN_USER, factura.credit_note, name, "231.00", "UT", "0")
		self.as_user(ADMIN_USER, factura.credit_note, name, "110.00", "UT", "0")
		out = self.generate(name)
		self.assertEqual(([p["total"] for p in out["invoice"]["parts"]], out["invoice"]["credited"]),
		                 (["110.00", "121.00"], "0.00"))

	def test_a_missing_invoice_does_not_go_out_if_the_movement_no_longer_says_that_amount(self):
		"""L45-20: salió la de 110, falta la de 121 y el administrador baja el monto a 110: se facturaban 231."""
		from kamra_uy.fiscal import api as fiscal_api

		name = self.crossing()
		with self.refusing(f"caja:{name}:F3"):
			self.generate(name)
		missing = self.seen(name)["invoice"]["parts"][1]["uy_cfe"]
		self.as_user(ADMIN_USER, api.save_movement, json.dumps({"name": name, "amount": "110.00"}), confirm_mismatch=True)
		for again in (lambda: self.as_user(DESK_USER, factura.preview, name), lambda: self.generate(name),
		              lambda: fiscal_api.retry(missing)):
			with self.assertRaises(rules.CajaConflict) as caught:
				again()
			self.assertEqual(str(caught.exception), f"{rules.INVOICE_MISMATCH}. {factura.ALREADY_INVOICED}")
		self.assertEqual(len(self.core.cfes), 1)
		# lo que dice el aviso: la nota de crédito de la que salió, y la venta entera con el monto de ahora
		self.as_user(ADMIN_USER, factura.credit_note, name, "110.00", "UT", "0")
		self.assertEqual(self.generate(name)["invoice"]["total"], "110.00")

	def test_a_sale_with_a_partial_note_a_cent_short_is_cancelled_whole(self):
		"""L45-24: de 121, una nota de 60,55 que core emite por 60,54 (ningún neto al 10 % llega a 60,55). Kamra pedía los
		60,46 que veía y a la factura le quedaban 60,45: core la rechazaba y la venta no se podía volver a facturar."""
		name = self.movement(self.booking(), amount="121.00")["name"]
		self.generate(name)
		real, left = self.core.request, [Decimal("121.00")]

		def request(method, url, data=None, headers=None, timeout=None):
			if not url.endswith("/credit-note"):
				return real(method, url, data=data, headers=headers, timeout=timeout)
			asked = sum(Decimal(ln["amount"]) for ln in json.loads(data)["lines"])
			if asked > left[0]:
				return _Resp(422, {"code": "validation_failed", "status": 422, "title": "x", "type": "about:blank",
				                   "request_id": "r", "errors": [{"path": "/body/lines/0", "message": "UT de más"}]})
			left[0] -= asked
			resp = real(method, url, data=data, headers=headers, timeout=timeout)
			short = 0 if factura._payable(str(asked), "10") else model.CENT
			return _Resp(resp.status_code, {**json.loads(resp.content), "total": str(asked - short)})

		with patch.object(self.core, "request", request):
			out = self.as_user(ADMIN_USER, factura.credit_note, name, "60.55", "UT", "0")
			self.assertEqual((out["credit_notes"][0]["amount"], out["invoice"]["credited"]), ("60.54", "60.55"))
			out = self.as_user(ADMIN_USER, factura.credit_note, name, "60.45", "UT", "0")
		self.assertEqual((left[0], out["can_invoice"]), (Decimal("0.00"), True))

	def test_a_cent_no_invoice_with_the_iva_inside_can_carry_goes_to_the_exempt_one(self):
		# 115,60 = 55,05 y 60,55: ningún neto al 10 % llega a 60,55 (55,05 + 5,51 = 60,56; 55,04 + 5,50 = 60,54)
		name = self.crossing(amount="115.60")
		self.assertEqual([p["amount"] for p in self.as_user(DESK_USER, factura.preview, name)["parts"]], ["55.06", "60.54"])
		self.assertEqual([p["total"] for p in self.generate(name)["invoice"]["parts"]], ["55.06", "60.54"])

	# --- por correo, sola (101B): una vez y solo a quien toca; la factura no se entera --------------------------------------

	TO = "ut-factura@example.com"

	def outbox(self) -> None:
		"""Una cuenta saliente para que Frappe encole, y un core que da la hoja (getCfePrint) mientras `self.printing`."""
		frappe.local.outgoing_email_account = {}
		self.addCleanup(setattr, frappe.local, "outgoing_email_account", {})
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Factura", "email_id": "hotel-ut@example.com",
		                "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		self.printing = True  # core contesta getCfePrint
		real = self.core.request

		def request(method, url, data=None, headers=None, timeout=None):
			if not url.endswith("/print"):
				return real(method, url, data=data, headers=headers, timeout=timeout)
			if not self.printing:
				raise OSError("core is down")
			cfe = self.core.cfes[url.split("/")[-2]]
			return _Resp(200, {**printed(101), "serie": cfe["serie"], "number": cfe["number"]})
		self._stack.enter_context(patch.object(self.core, "request", request))

	def issue(self, name: str, to: str | None = TO, user: str = DESK_USER) -> dict:
		return self.as_user(user, factura.generate, name, None, to)

	def told(self, row: str, minutes: int = 0, **over) -> None:
		"""Lo que core cuenta de la factura: emitida por Gsoft hace `minutes`."""
		at = (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
		frappe.db.set_value("UY CFE", row, {"issued_via": "provider", "dgi_status": "pending", "issued_at": at, **over})

	def mails(self, *rows: str) -> list[tuple]:
		"""(a quién, asunto, adjuntos) de cada correo de esas facturas."""
		out = []
		for name in frappe.get_all("Email Queue", {"reference_doctype": "UY CFE", "reference_name": ["in", rows]},
		                           pluck="name", order_by="creation asc, name asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			files = [(p.get_filename(), p.get_payload(decode=True)[:4]) for p in msg.walk() if p.get_filename()]
			out.append(([x.recipient for x in doc.recipients], str(msg["Subject"]), files))
		return out

	def test_it_goes_out_once_and_only_when_it_is_time(self):
		self.outbox()
		row = self.issue(self.movement(self.booking())["name"])["invoice"]["uy_cfe"]
		self.assertEqual(frappe.db.get_value("UY CFE", row, "mail_to"), self.TO)
		for why, minutes, over in (("pendiente", 60, {"status": "Pending"}), ("contingencia", 60, {"core_status": "contingency"}),
		                           ("a mano", 60, {"issued_via": "portal"}), ("recién emitida", 5, {}),
		                           ("rechazada", 60, {"core_status": "rejected", "dgi_status": "rejected"})):
			with self.subTest(why):
				self.told(row, minutes, **over)
				envio.sweep()
				self.assertEqual(self.mails(row), [])
				frappe.db.set_value("UY CFE", row, {"status": "Sent", "core_status": "issued"})
		for start, why, minutes, over in ((10, "aceptada", 0, {"dgi_status": "accepted"}),
		                                  (20, "sin respuesta en 15 minutos", 16, {})):
			with self.subTest(why):
				row = self.issue(self.movement(self.booking(start=start))["name"])["invoice"]["uy_cfe"]
				self.told(row, minutes, **over)
				envio.sweep()
				serie, number, core_id = frappe.db.get_value("UY CFE", row, ["serie", "number", "core_cfe_id"])
				[(to, subject, files)] = self.mails(row)
				self.assertEqual((to, files), ([self.TO], [(f"Factura {serie}-{number}.pdf", b"%PDF")]))
				self.assertTrue(subject.endswith(f": {serie}-{number}"), subject)
				# el aviso repetido de core, el sondeo y otra pasada no mandan otra
				self.core.cfes[core_id].update(updated_at="2099-01-01T00:00:00Z", dgi_status="accepted", issued_via="provider")
				connector.refresh(row)
				sync.sweep()
				envio.sweep()
				self.assertEqual(len(self.mails(row)), 1)

	def test_a_platform_address_never_gets_it_and_no_other_mail_changes(self):
		self.outbox()
		relay = f"ut.123@{guest_email.RELAY_DOMAINS[0]}"
		own = make_guest("UT Plataforma", email="ut-ota@example.com")
		cases = {"relevo": (make_guest("UT Relevo", email=relay), {}),
		         "la que mandó la plataforma": (own, {guest_email.GUEST_EMAIL_FIELD: "ut-ota@example.com"})}
		for start, (why, (guest, extra)) in enumerate(cases.items(), 1):
			with self.subTest(why):
				res = make_reservation(PROP, self.rt, d(10 * start), d(10 * start + 2), guest=guest, source="OTA",
				                       channel="Booking.com", **extra)
				before = guest_email.of_booking(res)
				name = self.movement(res.name)["name"]
				self.assertEqual(self.as_user(DESK_USER, factura.preview, name)["mail"], {"to": "", "platform": "Booking.com"})
				mark = len(self.sent())
				with self.assertRaisesRegex(factura.Unprocessable, "el de la plataforma"):
					self.issue(name, relay)
				self.assertEqual((self.sent()[mark:], self.rows(name)), ([], []))
				self.issue(name)
				self.assertEqual(guest_email.of_booking(frappe.get_doc("Reservation", res.name)), before)
		direct = self.movement(self.booking(start=40, email="ut-directa@example.com"))["name"]
		self.assertEqual(self.as_user(DESK_USER, factura.preview, direct)["mail"],
		                 {"to": "ut-directa@example.com", "platform": None})

	def test_a_mail_that_fails_leaves_the_invoice_alone_and_the_next_round_sends_it(self):
		self.outbox()
		name = self.movement(self.booking())["name"]
		row = self.issue(name)["invoice"]["uy_cfe"]
		self.told(row, 16)
		frappe.cache.delete_value(f"kamra_uy:factura_por_correo:{row}")  # el nombre se repite de una prueba a otra
		before = (self.rows(name), self.seen(name))
		mine = {"method": envio.LOG_TITLE, "reference_name": row}
		old = frappe.get_all("Error Log", mine, pluck="name")  # los de otra corrida: el registro no se deshace

		def broken(*_a, **_k):
			raise RuntimeError(self.TO)
		with patch.object(frappe, "sendmail", broken):
			envio.sweep()
		self.assertEqual(((self.rows(name), self.seen(name)), self.mails(row)), (before, []))
		self.printing = False
		envio.sweep()
		self.assertEqual(((self.rows(name), self.seen(name)), self.mails(row)), (before, []))
		logs = [e.error for e in frappe.get_all("Error Log", mine, ["name", "error"]) if e.name not in old]
		self.assertEqual((len(logs), self.TO in logs[0]), (1, False))
		self.printing = True
		envio.sweep()
		self.assertEqual(len(self.mails(row)), 1)
		# un día entero sin poder: se deja, y se dice
		late = self.issue(self.movement(self.booking(start=10))["name"])["invoice"]["uy_cfe"]
		self.told(late, 25 * 60)
		with patch.object(frappe, "sendmail", broken):
			envio.sweep()
		self.assertEqual(frappe.db.get_value("UY CFE", late, "mail_failed"), 1)
		envio.sweep()
		self.assertEqual(self.mails(late), [])

	def test_two_invoices_are_two_mails_each_with_its_number(self):
		self.outbox()
		parts = self.issue(self.crossing())["invoice"]["parts"]
		for part in parts:
			self.assertEqual((part["mail"]["to"], part["mail"]["state"]), (self.TO, "waiting"))
			self.told(part["uy_cfe"], 16)
		envio.sweep()
		sent = self.mails(*(p["uy_cfe"] for p in parts))
		self.assertEqual(sorted(files[0][0] for _to, _subject, files in sent),
		                 sorted(f"Factura {p['serie']}-{p['number']}.pdf" for p in parts))

	def test_sending_it_again_goes_to_the_new_address_and_only_who_may_can(self):
		self.outbox()
		name = self.movement(self.booking())["name"]
		row = self.issue(name)["invoice"]["uy_cfe"]
		self.told(row, 1)
		out = self.as_user(DESK_USER, factura.send_mail, row, "ut-antes@example.com")  # aún no le toca: solo cambia a quién
		self.assertEqual((out["invoice"]["mail"], self.mails(row)),
		                 ({"to": "ut-antes@example.com", "state": "waiting", "at": None}, []))
		self.told(row, 16)
		envio.sweep()
		first = frappe.db.get_value("UY CFE", row, "mail_queue")
		frappe.db.set_value("Email Queue", first, "status", "Error")
		self.assertEqual(self.seen(name)["invoice"]["mail"]["state"], "failed")
		for _ in range(2):  # el doble clic
			out = self.as_user(DESK_USER, factura.send_mail, row, "ut-nueva@example.com")
		self.assertEqual([to for to, *_ in self.mails(row)], [["ut-antes@example.com"], ["ut-nueva@example.com"]])
		self.assertEqual((out["invoice"]["mail"]["to"], out["invoice"]["mail"]["state"]), ("ut-nueva@example.com", "sending"))
		self.assertEqual(frappe.db.get_value("Email Queue", first, "retry"), cola.CALLADO)  # la que cayó ya no se reintenta

		make_uy_property(OTHER)
		cleaner = ensure_user("caja-factura-limpieza-ut@example.com", ["Housekeeping"])
		elsewhere = ensure_user("caja-factura-otra-ut@example.com", ["Front Desk"])
		frappe.get_doc({"doctype": "User Permission", "user": elsewhere, "allow": "Property",
		                "for_value": OTHER}).insert(ignore_permissions=True)
		for user in (cleaner, elsewhere):
			with self.subTest(user), self.assertRaises(frappe.PermissionError):
				self.as_user(user, factura.send_mail, row, self.TO)
		frappe.db.set_value("UY CFE", row, "issued_via", "portal")
		with self.assertRaisesRegex(factura.Unprocessable, "no se puede enviar por correo"):
			self.as_user(DESK_USER, factura.send_mail, row, self.TO)
		self.assertEqual(len(self.mails(row)), 2)

	def test_correcting_the_address_with_the_mail_still_queued_sends_one_and_to_the_right_place(self):
		self.outbox()
		name = self.movement(self.booking())["name"]
		row = self.issue(name)["invoice"]["uy_cfe"]
		self.told(row, 16)
		envio.sweep()
		right, other = (f"ut-{frappe.generate_hash(length=8)}@example.com" for _ in range(2))

		def leaving() -> list[str]:
			"""A quién le escribe la próxima vuelta de la cola de Frappe."""
			mine = {"reference_doctype": "UY CFE", "reference_name": row}
			frappe.db.set_value("Email Queue", mine, "creation", add_to_date(now_datetime(), minutes=-1), update_modified=False)
			mine = frappe.get_all("Email Queue", mine, pluck="name")
			return [frappe.db.get_value("Email Queue Recipient", {"parent": q.name}, "recipient") for q in get_queue() if q.name in mine]

		self.assertEqual(leaving(), [self.TO])
		out = self.as_user(DESK_USER, factura.send_mail, row, right)["invoice"]["mail"]
		self.assertEqual((leaving(), out["to"], out["state"], out.get("earlier")), ([right], right, "sending", None))
		# el que está saliendo en ese instante ya no se para: se dice, y si ese intento falla no se repite
		queued = frappe.db.get_value("UY CFE", row, "mail_queue")
		frappe.db.set_value("Email Queue", queued, "status", "Sending")
		out = self.as_user(DESK_USER, factura.send_mail, row, other)["invoice"]["mail"]
		self.assertEqual((out["to"], out["state"], out.get("earlier")), (other, "sending", right))
		self.assertEqual(frappe.db.get_value("Email Queue", queued, "status"), "Sending")
		frappe.db.set_value("Email Queue", queued, {"status": "Not Sent", "retry": 1})
		self.assertEqual(leaving(), [other])

	def test_erasing_a_guest_forgets_where_their_invoices_went_and_nobody_elses(self):
		self.outbox()
		mine, waiting, other = (self.booking(start=start) for start in (0, 10, 20))
		guest = frappe.db.get_value("Reservation", mine, "guest")
		frappe.db.set_value("Reservation", waiting, "guest", guest)
		names = [self.movement(res)["name"] for res in (mine, waiting, other)]
		rows = [self.issue(name)["invoice"]["uy_cfe"] for name in names]
		self.told(rows[0], 16)
		envio.sweep()
		self.assertEqual(len(self.mails(rows[0])), 1)
		queued = frappe.db.get_value("UY CFE", rows[0], "mail_queue")
		frappe.db.set_value("Email Queue", queued, "status", "Sent")
		at = self.seen(names[0])["invoice"]["mail"]["at"]
		erase_guest(guest)
		# la que salió, salió: con su fecha y sin la dirección; la que no llegó a salir, no
		self.assertEqual(self.seen(names[0])["invoice"]["mail"], {"to": None, "state": "sent", "at": at})
		self.assertEqual(self.seen(names[1])["invoice"]["mail"]["state"], "none")
		frappe.db.set_value("Email Queue", queued, "status", "Error")
		self.assertEqual(self.seen(names[0])["invoice"]["mail"]["state"], "none")
		self.assertEqual([frappe.db.get_value("UY CFE", row, "mail_to") for row in rows], [None, None, self.TO])
		self.told(rows[1], 16)
		envio.sweep()
		self.assertEqual(self.mails(rows[1]), [])  # la que esperaba ya no sale
