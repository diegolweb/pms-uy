"""Caja Mayor, el registro (HR-484; kickoff D-SC-3, 8, 9): contra la base del banco. (1) uno por reserva también con
dos clics a la vez; (2) qué se borra; (3) quién cambia qué con factura viva, y el conserje fuera; (4) el listado: rango,
totales por moneda y búsqueda; (5) la exportación = las filas del listado; (6) Caja Mayor no es de recepción.

La factura la pone aquí la prueba en los campos `invoice_*`, como hará la sincronización de HR-485."""

from __future__ import annotations

import csv
import io
import json

import frappe
from frappe.utils import add_days
from openpyxl import load_workbook

from kamra.tests.audit_fixtures import (
	AuditTestCase, d, ensure_user, make_guest, make_reservation, make_room, make_room_type,
)
from kamra_uy.caja import api, factura, rules
from kamra_uy.caja.texts import TEXTOS
from kamra_uy.payments.tests.fixtures import make_uy_property
from kamra_uy.pure import uy_tax

PROP = "UT UY Caja"
PROP_2 = "UT UY Caja Dos"
ADMIN_USER = "caja-admin-ut@example.com"
DESK_USER = "caja-recepcion-ut@example.com"
AGENT_USER = "caja-conserje-ut@example.com"


class TestMovimientos(AuditTestCase):
	properties = (PROP, PROP_2)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		self.rt = make_room_type(PROP, "UYJ")
		ensure_user(ADMIN_USER, ["Hotel Admin"])
		ensure_user(DESK_USER, ["Front Desk"])
		ensure_user(AGENT_USER, ["Front Desk", "Kamra Agent"])
		self.n = 0

	def booking(self) -> str:
		self.n += 1
		guest = make_guest(f"UT Caja {self.n}")
		return make_reservation(PROP, self.rt, d(3 * self.n), d(3 * self.n + 2), status="Confirmed", guest=guest).name

	def save(self, user: str, confirm: bool = False, **values) -> dict:
		frappe.set_user(user)
		try:
			return api.save_movement(json.dumps(values), confirm_mismatch=confirm)
		finally:
			frappe.set_user("Administrator")

	def of_reservation(self, res: str, user: str = DESK_USER, **values) -> dict:
		return self.save(user, **{"reservation": res, "amount": "350.00", "currency": "USD", "payment_method": "Tarjeta",
		                          "resident": "Sí", **values})

	def manual(self, **values) -> dict:
		body = {"amount": "100.00", "currency": "UYU", "payment_method": "Efectivo", "description": "UT manual",
		        "property": PROP, **values}
		return self.save(ADMIN_USER, **body)

	def invoiced(self, name: str, amount: float = 350, currency: str = "USD", resident: str = "Sí") -> None:
		"""Una factura viva, como la deja HR-485 al sincronizar desde su UY CFE."""
		cfe = frappe.get_doc({"doctype": "UY CFE", "kind": "Original", "status": "Sent", "property": PROP,
		                      "serie": "A", "number": "4711"}).insert(ignore_permissions=True).name
		frappe.db.set_value(rules.DOCTYPE, name, {
			"invoice_cfe": cfe, "invoice_state": "issued", "invoice_serie": "A", "invoice_number": "4711",
			"invoice_amount": amount, "invoice_currency": currency, "invoice_resident": resident, "had_invoice": 1})

	def as_user(self, user: str, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	# --- (1) dos clics a la vez: una fila, el mismo número ------------------------------------------------------

	def test_two_concurrent_saves_of_one_reservation_leave_one_movement_and_the_same_name(self):
		# el segundo clic llega sin `name` (su pantalla no vio el primero): su INSERT choca con el índice único y
		# devuelve el del primero, sin pisarlo. Con dos conexiones de verdad, lo midió una vez el carril (FIN-HR-484).
		res = self.booking()
		first = self.of_reservation(res, description="el primer clic")
		before = list(frappe.local.message_log)
		second = self.of_reservation(res, description="el primer clic")
		self.assertEqual(second["name"], first["name"])
		self.assertEqual(frappe.db.count(rules.DOCTYPE, {"reservation": res}), 1)
		self.assertEqual(frappe.local.message_log, before)  # ni el «must be unique» de Frappe

	def test_another_movement_for_a_reservation_that_has_one_is_refused_saying_which_and_saves_nothing(self):
		"""HR-556: la pantalla abierta antes de que otra guardara el suyo manda otro importe (en dev, 40 tras 900): antes
		respondía 200 con el de 900 y recepción creía apuntados sus 40. Ahora 409, con el que ya tiene la reserva."""
		res = self.booking()
		first = self.of_reservation(res, amount="900.00", description="Reserva")
		with self.assertRaises(rules.CajaConflict) as told:
			self.of_reservation(res, amount="40.00", description="otra cosa")
		self.assertEqual(str(told.exception), rules.RESERVATION_HAS_ONE.format(
			name=res, movement=first["name"], amount="US$900,00"))
		self.assertEqual(frappe.get_all(rules.DOCTYPE, {"reservation": res}, ["name", "amount", "description"]),
		                 [{"name": first["name"], "amount": 900.0, "description": "Reserva"}])

	# --- (2) borrar ---------------------------------------------------------------------------------------------

	def test_delete_reservation_movement_is_409_manual_without_invoice_goes_and_with_one_is_409(self):
		of_res = self.of_reservation(self.booking())
		with self.assertRaises(rules.CajaConflict):
			self.as_user(ADMIN_USER, api.delete_movement, of_res["name"])
		plain = self.manual()
		self.assertTrue(plain["can_delete"])
		self.assertEqual(self.as_user(ADMIN_USER, api.delete_movement, plain["name"]), {"ok": True})
		self.assertFalse(frappe.db.exists(rules.DOCTYPE, plain["name"]))
		billed = self.manual()
		self.invoiced(billed["name"], amount=100, currency="UYU", resident="")
		with self.assertRaises(rules.CajaConflict):
			self.as_user(ADMIN_USER, api.delete_movement, billed["name"])
		with self.assertRaises(rules.CajaConflict):  # on_trash, por cualquier camino
			frappe.delete_doc(rules.DOCTYPE, billed["name"], ignore_permissions=True)

	# --- «Residente uruguayo» de salida: el documento, lo declarado al reservar, «Sí» ------------------------------

	def test_resident_default_is_the_document_then_what_was_declared_then_yes(self):
		# L45F-B1: a quien reservó con documento extranjero y aún no lo trajo se le proponía una factura con IVA
		home, abroad = uy_tax.RESIDENT, uy_tax.NON_RESIDENT
		cases = (  # (país del documento, tipo, lo declarado) → propuesta
			("Uruguay", "National ID", None, "Sí"),
			("Argentina", "DNI", None, "No"),
			("Uruguay", "National ID", abroad, "Sí"),  # el documento manda sobre lo declarado
			("Argentina", "DNI", home, "No"),
			(None, None, home, "Sí"),
			(None, None, abroad, "No"),
			(None, "Passport", abroad, "No"),  # un pasaporte sin su país no dice de dónde es
			(None, "National ID", abroad, "No"),  # «cédula» sin país, de quien declaró documento extranjero
			(None, None, None, "Sí"),
		)
		res = self.booking()
		guest = frappe.db.get_value("Reservation", res, "guest")
		for country, id_type, declared, expected in cases:
			with self.subTest(country=country, id_type=id_type, declared=declared):
				frappe.db.set_value("Guest", guest, {"uy_document_country": country, "id_type": id_type,
				                                     "nationality": None})
				frappe.db.set_value("Reservation", res, "uy_declared_residence", declared)
				out = self.as_user(DESK_USER, api.movement_for_reservation, res)
				self.assertEqual(out["defaults"]["resident"], expected)

	def test_a_deleted_manual_number_is_never_given_again(self):
		# L39-2: Frappe hace retroceder la serie al borrar el último; el recibo impreso del borrado no puede acabar con
		# el número de otro movimiento
		first = self.manual()["name"]
		self.as_user(ADMIN_USER, api.delete_movement, first)
		second = self.manual()["name"]
		self.assertNotEqual(second, first)
		self.assertEqual(int(second.rsplit("-", 1)[1]), int(first.rsplit("-", 1)[1]) + 1)

	# --- (3) con factura viva -----------------------------------------------------------------------------------

	def test_with_a_live_invoice_desk_is_403_admin_gets_the_mismatch_409_and_the_agent_never_enters(self):
		res = self.booking()
		mov = self.of_reservation(res)
		name = mov["name"]
		# sin factura, recepción cambia el de su reserva
		self.assertEqual(self.of_reservation(res, name=name, reference="VOUCHER-1")["reference"], "VOUCHER-1")
		self.invoiced(name)
		with self.assertRaises(frappe.PermissionError):
			self.of_reservation(res, name=name, description="otra cosa")
		# ADMIN: el monto sin confirmar, 409 invoice_mismatch; confirmado, guardado con la bandera
		frappe.local.response.pop("code", None)
		with self.assertRaises(rules.InvoiceMismatch):
			self.save(ADMIN_USER, name=name, amount="300.00")
		self.assertEqual(frappe.local.response.get("code"), "invoice_mismatch")
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, name, "amount"), 350)
		saved = self.save(ADMIN_USER, confirm=True, name=name, amount="300.00")
		self.assertEqual((saved["amount"], saved["invoice_mismatch"]), ("300.00", True))
		# vuelve al monto de la factura: la bandera se apaga sola
		self.assertFalse(self.save(ADMIN_USER, name=name, amount="350.00")["invoice_mismatch"])
		# un campo que la factura no fija: sin aviso
		self.assertEqual(self.save(ADMIN_USER, name=name, description="Reserva corregida")["description"],
		                 "Reserva corregida")
		# el conserje, nunca (también con el papel de recepción)
		with self.assertRaises(frappe.PermissionError):
			self.as_user(AGENT_USER, api.movement_for_reservation, res)

	def test_movement_for_reservation_gives_the_movement_or_null_and_the_defaults(self):
		res = self.booking()
		out = self.as_user(DESK_USER, api.movement_for_reservation, res)
		self.assertIsNone(out["movement"])
		self.assertEqual((out["defaults"]["reservation"], out["defaults"]["property"],
		                  out["defaults"]["description"]), (res, PROP, f"Reserva {res}"))
		mov = self.of_reservation(res)
		again = self.as_user(DESK_USER, api.movement_for_reservation, res)
		self.assertEqual(again["movement"]["name"], mov["name"])
		self.assertIsNone(again["movement"]["invoice"])

	def test_the_last_room_of_a_group_shows_only_its_own_before_and_after_paying_the_group_by_its_link(self):  # HR-501
		from kamra import api as hotel, payments
		from kamra.folio import open_folio

		self.at(d(0), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api")
		frappe.db.set_value("Property", PROP, {"cancellation_fee": "None", "business_date": d(0)})
		group = hotel.create_group_booking(PROP, "UT Caja", d(0), d(2), [{"room_type": self.rt, "count": 2, "adults": 2}],
		                                   guest_name="UT Caja", phone="+59899000501")
		first, last = group["created"]
		bill = hotel.group_master_folio(group["group_booking"])["folio"]
		hotel.add_folio_payment(bill, "Cash", 50, kind="Advance")  # la cuenta del grupo paga las habitaciones
		for x in (first, last):
			frappe.db.set_value("Reservation", x, "status", "Confirmed")
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", last, "guest"), {
			"residence_country": "Uruguay", "uy_document_country": "Uruguay", "id_type": "DNI", "id_number": "30111222"})
		hotel.check_in(last, room=make_room(PROP, self.rt, "C501"))
		hotel.post_stay_charge(last, "Laundry", "UT lavanderia", 100)

		def shown():
			out = self.as_user(DESK_USER, api.movement_for_reservation, last)["defaults"]["reference_amounts"]
			return out["total"], out["paid"]

		own = shown()[0]
		self.assertEqual(float(own), hotel.stay_due(last))  # quedan dos: a ninguna se le pide lo del grupo
		hotel.cancel_reservation(first)
		due = hotel.stay_due(last)
		self.assertGreater(due, float(own) + 1000)  # la última: su página y la salida piden también lo del grupo
		self.assertEqual(shown(), (own, "0.00"))
		payments.settle_payment_link(open_folio(frappe.get_doc("Reservation", last)), "UT501C", due, reference="ut501c")
		self.assertEqual((hotel.stay_due(last), shown()), (0, (own, own)))

	# --- (4) el listado -----------------------------------------------------------------------------------------

	def test_list_totals_by_currency_over_the_range_and_q_finds_by_reference_and_invoice_number(self):
		day = d(0)
		uyu = [self.manual(amount=a, movement_date=day, reference=f"UT-REF-{i}") for i, a in
		       enumerate(("100.50", "200.25", "-50.00"))]
		usd = [self.manual(amount=a, currency="USD", movement_date=day) for a in ("80.00", "19.99")]
		outside = self.manual(amount="999.00", movement_date=add_days(day, -30))
		self.invoiced(usd[1]["name"], amount=19.99, currency="USD", resident="")
		out = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day)
		names = [r["name"] for r in out["rows"]]
		self.assertEqual(sorted(names), sorted(m["name"] for m in uyu + usd))
		self.assertNotIn(outside["name"], names)
		self.assertEqual(out["totals"], {"UYU": "250.75", "USD": "99.99"})
		self.assertEqual((out["count"], out["date_from"], out["date_to"]), (5, day, day))
		self.assertEqual((out["rows"][0]["reference_amounts"], out["rows"][0]["settled"]), (None, []))
		by_ref = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day, q="ut-ref-1")
		self.assertEqual([r["name"] for r in by_ref["rows"]], [uyu[1]["name"]])
		by_invoice = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day, q="A-4711")
		self.assertEqual([r["name"] for r in by_invoice["rows"]], [usd[1]["name"]])
		# L39X-3: el importe escrito a la uruguaya
		for q in ("100,50", "100.50", "-50,00"):
			found = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day, q=q)
			self.assertEqual(len(found["rows"]), 1, q)
		big = self.manual(amount="12000.00", movement_date=day)
		for q in ("12.000", "12.000,00", "12000"):
			found = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day, q=q)
			self.assertEqual([r["name"] for r in found["rows"]], [big["name"]], q)

	# --- (5) la exportación -------------------------------------------------------------------------------------

	def test_export_xlsx_and_csv_give_the_rows_of_the_list_with_the_currency(self):
		day = d(0)
		self.manual(amount="10.00", movement_date=day)
		self.manual(amount="1234.50", currency="USD", movement_date=day)
		self.manual(amount="5.00", movement_date=day, description="=HYPERLINK(\"x\")")
		listed = [r["name"] for r in self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day)["rows"]]
		currency_col = [label for _f, label in api.EXPORT_COLUMNS].index("Moneda")

		self.as_user(ADMIN_USER, api.export_movements, fmt="xlsx", date_from=day, date_to=day)
		sheet = load_workbook(io.BytesIO(frappe.response["filecontent"])).active
		rows = list(sheet.iter_rows(values_only=True))
		self.assertEqual([r[0] for r in rows[1:]], listed)
		self.assertEqual(rows[0][currency_col], "Moneda")
		self.assertEqual({r[currency_col] for r in rows[1:]}, {"UYU", "USD"})

		self.as_user(ADMIN_USER, api.export_movements, fmt="csv", date_from=day, date_to=day)
		content = frappe.response["filecontent"]
		self.assertTrue(content.startswith("﻿".encode()))
		# como lo abre con doble clic un Excel de Uruguay: `;`, coma decimal, sin miles; las columnas del xlsx
		lines = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter=";"))
		self.assertEqual(lines[0], list(rows[0]))
		self.assertEqual([r[0] for r in lines[1:]], listed)
		amount_col = [label for _f, label in api.EXPORT_COLUMNS].index("Monto")
		self.assertEqual(sorted(r[amount_col] for r in lines[1:]), ["10,00", "1234,50", "5,00"])
		self.assertEqual({r[currency_col] for r in lines[1:]}, {"UYU", "USD"})
		self.assertIn("'=HYPERLINK(\"x\")", [r[4] for r in lines[1:]])  # contra la fórmula en la planilla
		self.assertIn(b"\r\n", content)

	# --- (5b) una salida de caja: un manual en negativo (112B) ---------------------------------------------------

	def test_cash_out_subtracts_everywhere_and_touches_no_reservation_nor_invoice(self):
		from kamra_uy.www import recibo_caja

		def untouched() -> tuple:
			return ([frappe.db.sql(f"SELECT * FROM `tab{t}` ORDER BY name") for t in ("Reservation", "Folio", "Folio Payment", "Folio Charge")],
			        frappe.db.count("UY CFE"), frappe.db.count("UY Receipt"))

		day = d(0)
		of_res = self.of_reservation(self.booking(), movement_date=day)
		self.manual(amount="1200.00", movement_date=day)
		before = untouched()
		out = self.manual(amount="-500.00", movement_date=day, description="UT retiro", reference="UT-SALIDA")
		self.assertEqual((out["amount"], out["reservation"], out["resident"], out["can_invoice"], out["settled"]),
		                 ("-500.00", None, None, False, []))
		found = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day)
		self.assertEqual(found["totals"], {"UYU": "700.00", "USD": "350.00"})
		for filters, total in (({"q": "-500"}, "-500.00"), ({"q": "-500,00"}, "-500.00"), ({"q": "ut-salida"}, "-500.00"),
		                       ({"payment_method": "Efectivo"}, "700.00"), ({"currency": "UYU"}, "700.00")):
			got = self.as_user(ADMIN_USER, api.list_movements, date_from=day, date_to=day, **filters)
			self.assertIn(("-500.00", out["name"]), [(r["amount"], r["name"]) for r in got["rows"]])
			self.assertEqual(got["totals"]["UYU"], total, filters)
		column = [label for _f, label in api.EXPORT_COLUMNS].index("Monto")
		self.as_user(ADMIN_USER, api.export_movements, fmt="csv", date_from=day, date_to=day)
		lines = csv.reader(io.StringIO(frappe.response["filecontent"].decode("utf-8-sig"), newline=""), delimiter=";")
		self.assertEqual({r[0]: r[column] for r in lines}[out["name"]], "-500,00")
		self.as_user(ADMIN_USER, api.export_movements, fmt="xlsx", date_from=day, date_to=day)
		sheet = load_workbook(io.BytesIO(frappe.response["filecontent"])).active
		self.assertEqual({r[0]: r[column] for r in sheet.iter_rows(values_only=True)}[out["name"]], -500)
		# «Cambios», con el signo
		for amount in (-650.5, 650.5):  # (bajo pruebas, Frappe guarda los cambios solo si se le pide)
			frappe.get_doc(rules.DOCTYPE, out["name"]).update({"amount": amount}).save(ignore_permissions=True, ignore_version=False)
		said = [c for h in self.as_user(ADMIN_USER, api.history, out["name"]) for c in h["changes"] if c["field"] == "amount"]
		self.assertEqual({(c["from"], c["to"]) for c in said}, {("-500.00", "-650.50"), ("-650.50", "650.50")})
		self.save(ADMIN_USER, name=out["name"], amount="-500.00")
		# ni factura ni un recibo que diga que el hotel cobró
		with self.assertRaises(frappe.ValidationError):
			self.as_user(ADMIN_USER, factura.generate, out["name"])
		def receipt() -> dict:
			frappe.local.form_dict = frappe._dict(n=out["name"])
			return recibo_caja.get_context(frappe._dict())

		page = self.as_user(ADMIN_USER, receipt)
		self.assertEqual((page["found"], page.get("body"), page["message"]), (False, None, TEXTOS["salida"]))
		self.assertEqual(untouched(), before)
		# el de una reserva, solo positivo; y una salida, solo el administrador
		with self.assertRaisesRegex(frappe.ValidationError, rules.AMOUNT_POSITIVE):
			self.save(ADMIN_USER, name=of_res["name"], amount="-350.00")
		with self.assertRaises(frappe.PermissionError):
			self.save(DESK_USER, amount="-10.00", currency="UYU", payment_method="Efectivo", description="UT", property=PROP)

	# --- (6) Caja Mayor no es de recepción ----------------------------------------------------------------------

	def test_desk_cannot_list_movements(self):
		with self.assertRaises(frappe.PermissionError):
			self.as_user(DESK_USER, api.list_movements)

	def test_desk_cannot_read_the_doctype_through_frappe_resource_api(self):
		# D-HR-154 (2): ni /api/resource ni frappe.client: el doctype no da lectura a recepción (su API no la usa)
		from frappe.api.v1 import document_list

		self.manual()
		self.assertFalse(frappe.has_permission(rules.DOCTYPE, "read", user=DESK_USER))
		with self.assertRaises(frappe.PermissionError):
			self.as_user(DESK_USER, document_list, rules.DOCTYPE)

	# --- (7) manual con más de un hotel de Uruguay (L39-1) ------------------------------------------------------

	def test_manual_with_two_uy_properties_saves_with_the_chosen_one_and_without_it_is_417(self):
		make_uy_property(PROP_2)
		offered = [p["name"] for p in self.as_user(ADMIN_USER, api.movement_properties)]
		self.assertTrue({PROP, PROP_2} <= set(offered))
		saved = self.manual(property=PROP_2)
		self.assertEqual(saved["property"], PROP_2)
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, saved["name"], "property"), PROP_2)
		with self.assertRaises(frappe.ValidationError) as caught:  # 417, como hoy
			self.manual(property=None)
		self.assertIn(rules.NEEDS_PROPERTY, str(caught.exception))
