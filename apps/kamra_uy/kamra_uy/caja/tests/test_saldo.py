"""Caja Mayor salda lo pendiente del folio (HR-490; kickoff D-SC-2 B), contra la base del banco. Dinero: una prueba por
comportamiento. (1) alojada con 120 pendientes y 80 ya cobrados por Mercado Pago → una línea Other de 120 y el libro Guest
con su crédito, y la forma de las dos funciones privadas de Kamra que usa; (2) dos llamadas → una línea; (3) un cargo
nuevo tras saldar → otra línea con `:2`; (4) con `refund_due` → nada; (5) lo del city ledger de una empresa → no se salda;
(6) antes de la llegada → nada, y una No Show salda su penalidad al guardar el movimiento; (7) ni recibo ni correo;
(8) sin movimiento → nada; (9) el día de la salida, la última noche sin publicar se publica y se salda, y el freno pasa;
(10) R2-4, con `auto_check_out = 1`: con movimiento, el check-out automático salda y la saca; sin él, como siempre (se
queda alojada, para recepción)."""

from __future__ import annotations

import inspect
import json
from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import getdate, now_datetime, nowdate

from kamra.tests.audit_fixtures import (
	AuditTestCase, d, ensure_user, guest_folio, make_guest, make_reservation, make_room, make_room_type,
)
from kamra_uy.caja import api, saldo
from kamra_uy.payments.tests.fixtures import make_uy_property
from kamra_uy.receipts import issue, model

PROP = "UT UY Saldo"
DESK_USER = "caja-saldo-recepcion-ut@example.com"


class TestSaldo(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)  # en USD
		self.rt = make_room_type(PROP, "UYS")
		ensure_user(DESK_USER, ["Front Desk"])
		self.n = 0

	# --- montaje ------------------------------------------------------------------------------------------------

	def stay(self, owed: float = 120, paid_mp: float = 80, arrive: int = 0, leave: int = 2):
		"""Una reserva alojada cuyo folio debe `owed` con `paid_mp` ya cobrados por un enlace de Mercado Pago."""
		self.n += 1
		room = make_room(PROP, self.rt, f"S{self.n:02d}")
		# el país del documento (HR-346): sin él, el check-in de Uruguay no pasa
		guest = make_guest(f"UT Saldo {self.n}", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number=f"3011122{self.n}")
		res = make_reservation(PROP, self.rt, d(arrive), d(leave), status="Checked In", room=room, guest=guest)
		folio = guest_folio(res.name)
		start = float(frappe.db.get_value("Folio", folio, "balance") or 0)
		self.post(folio, charge=owed + paid_mp - start, paid=paid_mp, mode="Payment Link")
		self.assertAlmostEqual(self.balance(folio), owed, 2)
		return res, folio

	def post(self, folio: str, charge: float = 0, paid: float = 0, mode: str = "Cash") -> None:
		from kamra.folio import _recalculate

		doc = frappe.get_doc("Folio", folio)
		if charge:
			doc.append("charges", {"charge_type": "Misc", "description": "UT cargo", "amount": charge, "gst_rate": 0,
			                       "posting_date": nowdate()})
		if paid:
			doc.append("payments", {"payment_kind": "Payment", "mode": mode, "amount": paid, "reference": "UT cobro",
			                        "posting_date": nowdate(), "currency": "USD"})
		_recalculate(doc)
		doc.save(ignore_permissions=True)

	def folio(self, res, folio_type: str) -> str:
		doc = frappe.get_doc({"doctype": "Folio", "property": PROP, "reservation": res.name, "guest": res.guest,
		                      "folio_type": folio_type, "status": "Open", "opened_on": now_datetime()})
		return doc.insert(ignore_permissions=True).name

	def movement(self, res) -> dict:
		body = {"reservation": res.name, "amount": "200.00", "currency": "USD", "payment_method": "Tarjeta",
		        "resident": "No"}
		frappe.set_user(DESK_USER)
		try:
			return api.save_movement(json.dumps(body))
		finally:
			frappe.set_user("Administrator")

	def settle(self, res) -> list[str]:
		frappe.set_user(DESK_USER)
		try:
			return saldo.settle_for_checkout(res.name)
		finally:
			frappe.set_user("Administrator")

	def balance(self, folio: str) -> float:
		return round(float(frappe.db.get_value("Folio", folio, "balance") or 0), 2)

	def caja_lines(self, folio: str) -> list:
		return frappe.get_all("Folio Payment", filters={"parent": folio, "idempotency_key": ("like", "caja:%")},
		                      fields=["name", "mode", "amount", "currency", "idempotency_key", "reference",
		                              "payment_kind"], order_by="idx asc")

	# --- (1) una línea Other por el saldo, con su crédito en el libro Guest ----------------------------------------

	def test_settles_the_pending_balance_once_with_an_other_line_and_its_guest_ledger_credit(self):
		# las dos privadas de Kamra que usa el saldado: si una subida les cambia la forma, esto se pone rojo
		from kamra.api import _paid_with_key
		from kamra.folio import _recalculate

		self.assertEqual(str(inspect.signature(_paid_with_key)),
		                 "(key: str, *, reservation: str | None = None, folio: str | None = None) -> str | None")
		self.assertEqual(list(inspect.signature(_recalculate).parameters), ["folio"])

		res, folio = self.stay(owed=120, paid_mp=80)
		mov = self.movement(res)["name"]
		lines = self.settle(res)

		rows = self.caja_lines(folio)
		self.assertEqual([r.name for r in rows], lines)
		self.assertEqual([(r.mode, r.payment_kind, round(r.amount, 2), r.currency, r.idempotency_key) for r in rows],
		                 [("Other", "Payment", 120.0, "USD", f"caja:{mov}:{folio}:1")])
		self.assertEqual(rows[0].reference, f"Caja Mayor {mov} · Tarjeta")
		self.assertEqual(self.balance(folio), 0)
		credit = frappe.db.sql("""SELECT COALESCE(SUM(credit - debit), 0) FROM `tabFolio Ledger Entry`
		                          WHERE folio = %s AND ledger = 'Guest' AND source_name = %s""", (folio, lines[0]))
		self.assertAlmostEqual(float(credit[0][0]), 120, 2)
		# y la ficha del movimiento lo enseña
		settled = api.movement_for_reservation(res.name)["movement"]["settled"]
		self.assertEqual([(s["folio"], s["amount"], s["currency"]) for s in settled], [(folio, "120.00", "USD")])

	# --- (1b) la cuenta de un grupo: no salda la parte de la empresa a crédito --------------------------------------

	def test_leaves_the_company_s_part_of_the_group_s_bill(self):
		from kamra.checkout import settlement_position
		from kamra.tests.test_bill_settlement import _corp

		res, _folio = self.stay(owed=0, paid_mp=0)
		corp = _corp("UT Saldo Lavandería", 1, rules=("Laundry",))  # a crédito, y sus reglas no pagan la habitación
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Saldo", "company": corp,
		                        "check_in_date": d(0), "check_out_date": d(2), "master_reservation": res.name,
		                        "master_pays": "Room only"}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", res.name, "group_booking", group)
		bill = self.folio(res, "Group")
		doc = frappe.get_doc("Folio", bill)
		doc.group_booking = group
		for kind, amount in (("Room", 120), ("Laundry", 30)):
			doc.append("charges", {"charge_type": kind, "description": "UT", "amount": amount, "gst_rate": 0,
			                       "posting_date": nowdate(), "reservation": res.name})
		doc.save(ignore_permissions=True)
		self.post(bill)
		self.assertEqual(self.balance(bill), 150)
		self.movement(res)
		saldo.settle(res.name)
		self.assertEqual([r.amount for r in self.caja_lines(bill)], [120])
		self.assertEqual(settlement_position(res.name)["to_city_ledger"], [(bill, corp, 30.0)])

	# --- (2) dos llamadas: una sola línea --------------------------------------------------------------------------

	def test_settling_twice_leaves_one_line(self):
		res, folio = self.stay()
		self.movement(res)
		self.assertEqual(len(self.settle(res)), 1)
		self.assertEqual(self.settle(res), [])
		self.assertEqual(len(self.caja_lines(folio)), 1)

	# --- (3) un cargo nuevo tras saldar: otra línea, `:2` -------------------------------------------------------

	def test_a_charge_after_settling_is_settled_by_the_next_call_with_key_two(self):
		res, folio = self.stay()
		mov = self.movement(res)["name"]
		self.settle(res)
		self.post(folio, charge=30)
		self.settle(res)
		rows = self.caja_lines(folio)
		self.assertEqual([(round(r.amount, 2), r.idempotency_key) for r in rows],
		                 [(120.0, f"caja:{mov}:{folio}:1"), (30.0, f"caja:{mov}:{folio}:2")])
		self.assertEqual(self.balance(folio), 0)

	# --- (4) si se le debe algo al huésped, no se toca nada ---------------------------------------------------------

	def test_nothing_is_posted_while_the_guest_is_owed_a_refund(self):
		res, folio = self.stay(owed=50, paid_mp=0)
		extra = self.folio(res, "Extra")
		self.post(extra, paid=20)  # 20 de más en otra cuenta del huésped: refund_due
		self.movement(res)
		self.assertEqual(self.settle(res), [])
		self.assertEqual(self.caja_lines(folio) + self.caja_lines(extra), [])
		self.assertEqual(self.balance(folio), 50)

	# --- (5) lo que paga una empresa a crédito va al city ledger: no se salda ------------------------------------

	def test_the_company_folio_bound_for_the_city_ledger_is_not_settled(self):
		res, folio = self.stay()
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": f"UT Saldo SA {self.n}",
		                          "credit_allowed": 1}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", res.name, "company", company)
		company_folio = self.folio(res, "Company")
		self.post(company_folio, charge=300)
		self.movement(res)
		self.assertEqual(len(self.settle(res)), 1)
		self.assertEqual(self.caja_lines(company_folio), [])
		self.assertEqual(self.balance(company_folio), 300)
		self.assertEqual(self.balance(folio), 0)

	# --- (6) antes de la llegada, nada; una No Show salda su penalidad al guardar el movimiento --------------------

	def test_before_arrival_nothing_and_a_no_show_settles_its_fee_when_the_movement_is_saved(self):
		from kamra.folio import open_folio

		confirmed = make_reservation(PROP, self.rt, d(5), d(7), status="Confirmed", guest=make_guest("UT Saldo C"))
		pre = open_folio(confirmed)
		self.post(pre, charge=150)
		self.movement(confirmed)
		self.assertEqual(saldo.settle(confirmed.name), [])
		self.assertEqual(self.caja_lines(pre), [])

		no_show = make_reservation(PROP, self.rt, d(-2), d(-1), status="Confirmed", guest=make_guest("UT Saldo NS"))
		frappe.db.set_value("Reservation", no_show.name, "status", "No Show")
		no_show.reload()
		fee = open_folio(no_show)
		self.post(fee, charge=200)  # la penalidad, pendiente
		mov = self.movement(no_show)
		rows = self.caja_lines(fee)
		self.assertEqual([(r.mode, round(r.amount, 2)) for r in rows], [("Other", 200.0)])
		self.assertEqual(self.balance(fee), 0)
		self.assertEqual([s["amount"] for s in mov["settled"]], ["200.00"])

	# --- (7) ni recibo ni correo -------------------------------------------------------------------------------

	def test_no_receipt_and_no_mail_for_a_settled_line(self):
		res, folio = self.stay()
		self.movement(res)
		receipts = frappe.db.count(issue.DOCTYPE)
		mails = frappe.db.count("Email Queue")
		self.settle(res)
		self.assertEqual((frappe.db.count(issue.DOCTYPE), frappe.db.count("Email Queue")), (receipts, mails))
		# cinturón y tirantes: aunque la regla del recibo diera recibo, la línea `caja:` no lo pide
		self.post(folio, charge=10)
		with patch.object(issue.model, "kind_for", return_value=model.RECEIPT), \
				patch.object(issue, "_issue_safely") as issued:
			self.assertEqual(len(self.settle(res)), 1)
		issued.assert_not_called()

	# --- (8) sin movimiento, nada -------------------------------------------------------------------------------

	def test_without_a_movement_nothing_is_posted(self):
		res, folio = self.stay()
		self.assertEqual(self.settle(res), [])
		self.assertEqual(self.caja_lines(folio), [])
		self.assertEqual(self.balance(folio), 120)

	# --- (9) el día de la salida, la noche que la auditoría no publicó se publica, se salda y el freno pasa --------

	def test_on_the_departure_day_the_unposted_last_night_is_settled_and_check_out_passes(self):
		from kamra import api as kamra_api

		res, folio = self.stay(arrive=-1, leave=0)  # la noche de ayer, sin publicar: la auditoría no corrió
		charges = len(frappe.get_all("Folio Charge", filters={"parent": folio}))
		self.movement(res)
		with patch("kamra.business_date.hotel_today", return_value=d(0)):
			self.assertEqual(len(self.settle(res)), 1)
		self.assertGreater(len(frappe.get_all("Folio Charge", filters={"parent": folio})), charges)
		self.assertGreater(self.caja_lines(folio)[0].amount, 120)
		self.assertEqual(self.balance(folio), 0)
		frappe.set_user(DESK_USER)
		try:
			kamra_api.check_out(res.name)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")

	# --- (10) R2-4: el check-out automático salda con el movimiento como el diálogo; sin movimiento, como siempre --

	def test_the_automatic_check_out_settles_with_the_movement_and_without_one_leaves_the_stay_for_staff(self):
		from kamra import auto_stay

		frappe.db.set_value("Property", PROP, "auto_check_out", 1)
		frappe.clear_document_cache("Property", PROP)
		paid, paid_folio = self.stay(arrive=-1, leave=0)  # la noche de ayer, sin publicar, como en (9)
		self.movement(paid)
		unpaid, unpaid_folio = self.stay(arrive=-1, leave=0)
		late = datetime.combine(getdate(d(0)), time(23, 0))  # pasada la hora de salida
		with patch("kamra.business_date.hotel_today", return_value=d(0)):
			done = auto_stay.auto_check_out_for_property(PROP, late)
		self.assertEqual(done, [paid.name])
		self.assertEqual(frappe.db.get_value("Reservation", paid.name, "status"), "Checked Out")
		lines = self.caja_lines(paid_folio)
		self.assertEqual(len(lines), 1)
		self.assertEqual(lines[0].mode, "Other")
		self.assertTrue(lines[0].reference.startswith("Caja Mayor CM-"))
		self.assertGreater(lines[0].amount, 120)  # con la última noche, publicada antes de saldar
		self.assertEqual(self.balance(paid_folio), 0)
		# sin movimiento: ni una línea, sigue alojada y queda el aviso para recepción
		self.assertEqual(frappe.db.get_value("Reservation", unpaid.name, "status"), "Checked In")
		self.assertEqual(self.caja_lines(unpaid_folio), [])
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "auto_check_out_skipped",
		                                                      "reference_name": unpaid.name}))
		self.assertFalse(frappe.db.exists("Agent Action Log", {"action_type": "auto_check_out_skipped",
		                                                       "reference_name": paid.name}))
