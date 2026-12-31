"""Caja Mayor salda lo pendiente del folio (HR-490; kickoff D-SC-2 B), contra la base del banco. Dinero: una prueba por
comportamiento. (1) alojada con 120 pendientes y 80 ya cobrados por Mercado Pago → una línea Other de 120 y el libro Guest
con su crédito, y la forma de las dos funciones privadas de Kamra que usa; (2) dos llamadas → una línea; (3) un cargo
nuevo tras saldar → otra línea con `:2`; (4) con `refund_due` → nada; (5) lo del city ledger de una empresa → no se salda;
(6) antes de la llegada → nada, y una No Show salda su penalidad al guardar el movimiento; (7) ni recibo ni correo;
(8) sin movimiento → nada; (9) el día de la salida, la última noche sin publicar se publica y se salda, y el freno pasa;
(10) R2-4, con `auto_check_out = 1`: con movimiento, el check-out automático salda y la saca; sin él, como siempre (se
queda alojada, para recepción); HR-548, lo pagado antes de llegar cuando la reserva cambia después: (11) una cancelación
tardía y un No Show de la auditoría saldan su penalidad, una vez; (12) una reserva que espera su pago no se cancela al
vencer el plazo ni la reemplaza otra reserva web del huésped; (13) una llegada cuenta como garantizada y no se libera;
(14) 91B, varias a la vez en «Hoy», el fin de día y un grupo entero saldan antes de salir, como la ventana: quien debe se
queda con la misma cifra y sin una línea, y la cuenta del conserje no salda. `TestSaldoGroup` (HR-508 y HR-510): lo que una habitación paga por las demás de su
grupo, y lo que se le pide a la última."""

from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, now_datetime, nowdate

from kamra.tests.audit_fixtures import (
	AuditTestCase, d, ensure_user, guest_folio, make_guest, make_reservation, make_room, make_room_type,
)
from kamra_uy.caja import api, saldo
from kamra_uy.payments.tests.fixtures import make_uy_property
from kamra_uy.receipts import issue, model

PROP = "UT UY Saldo"
DESK_USER = "caja-saldo-recepcion-ut@example.com"
AGENT_USER = "caja-saldo-conserje-ut@example.com"


def without_a_sheet(door: str, *stays: str, group: str | None = None, user: str = DESK_USER) -> dict:
	"""La salida por una puerta sin diálogo (91B) o, para comparar, por la ventana. Lo que dice de cada estancia."""
	from kamra import api as hotel, ledger

	def alone(fn, stay) -> dict:
		frappe.db.savepoint("ut_puerta")
		try:
			return {"reservation": stay, **fn(stay)}
		except frappe.ValidationError as e:
			frappe.db.rollback(save_point="ut_puerta")
			return {"reservation": stay, "error": str(e)}

	def window(stay) -> dict:
		saldo.settle_for_checkout(stay)
		return hotel.check_out(stay)

	frappe.set_user(user)
	try:
		if door == "Hoy":
			rows = hotel.bulk_stays("check_out", list(stays))["results"]
		elif door == "el grupo":
			rows = ledger.group_checkout(group)["results"]
		else:
			rows = [alone(window if door == "la ventana" else ledger.quick_checkout, stay) for stay in stays]
	finally:
		frappe.set_user("Administrator")
	return {row["reservation"]: row for row in rows}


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

	def movement(self, res, amount=200) -> dict:
		# la tarjeta cobrada en el POS: con la tarjeta virtual por cobrar, recepción dice que fue ella (HR-559)
		body = {"reservation": res.name, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta",
		        "resident": "No", "virtual_card": "Sí"}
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
		# un movimiento de antes, sin lo que debía la reserva al ponerle el monto (68J): salda todo lo pendiente, también
		# un cargo de después, con la clave siguiente
		res, folio = self.stay()
		mov = self.movement(res)["name"]
		frappe.db.set_value("UY Cash Movement", mov, {"stay_due": 0, "stay_due_set": 0})
		self.settle(res)
		self.post(folio, charge=30)
		self.settle(res)
		rows = self.caja_lines(folio)
		self.assertEqual([(round(r.amount, 2), r.idempotency_key) for r in rows],
		                 [(120.0, f"caja:{mov}:{folio}:1"), (30.0, f"caja:{mov}:{folio}:2")])
		self.assertEqual(self.balance(folio), 0)

	def test_a_charge_after_the_movement_is_asked_and_not_settled(self):  # 68J (INV-67a, 5)
		# con la cifra de cuando se le puso el monto, el movimiento salda eso y no más: el cargo de después se pide. La
		# cifra, la de su cuenta (120): la de su ficha (`note_stay_due`) es la de la reserva de la plantilla, no la del folio
		res, folio = self.stay()
		mov = self.movement(res)["name"]
		self.assertEqual(frappe.db.get_value("UY Cash Movement", mov, "stay_due_set"), 1)
		frappe.db.set_value("UY Cash Movement", mov, "stay_due", 120)
		self.settle(res)
		self.post(folio, charge=30)
		self.settle(res)
		rows = self.caja_lines(folio)
		self.assertEqual([(round(r.amount, 2), r.idempotency_key) for r in rows], [(120.0, f"caja:{mov}:{folio}:1")])
		self.assertEqual(self.balance(folio), 30)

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

	# --- (11) la tarjeta virtual de una plataforma (HR-507b) -----------------------------------------------------------

	def sold_by(self, channel: str, resident: str, name: str, collect: str = "ota"):
		"""Dos noches de 125 que vende `channel`, con el huésped alojado. Las cobra con su tarjeta virtual o, con `collect`
		«property», las paga el huésped en el hotel. Despegar manda lo que cobra el hotel: sin su 20 % o su 16 % (HR-507d)."""
		from kamra import api as kamra_api
		from kamra import channel_manager, checkin
		from kamra.channels import channex
		from kamra_uy.tests.test_recepcion_de_punta_a_punta import photo

		conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
		                       "active": 1, "external_property_id": f"uys-{name}"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": conn.name, "room_type": self.rt,
		                "external_room_id": "uys"}).insert(ignore_permissions=True)
		if not frappe.db.exists("Travel Agent", "Despegar"):
			frappe.get_doc({"doctype": "Travel Agent", "agent_name": "Despegar"}).insert(ignore_permissions=True)
		frappe.db.set_value("Travel Agent", "Despegar", {
			"agent_type": "OTA", "disabled": 0, "commission_pct": 20, "commission_pct_at_hotel": 16,
			"commission_taken_first": 1})
		night = 125 if channel != "Despegar" else 105 if collect == "property" else 100
		room, ref = make_room(PROP, self.rt, f"V{name}"), f"UT-507-{name}"
		first, second, out = (str(add_days(getdate(nowdate()), i)) for i in range(3))  # el check-in, hoy de verdad
		for e in channex.revision_events({
				"id": f"rev-{ref}", "ota_reservation_code": ref, "ota_name": channel, "status": "new",
				"amount": f"{2 * night:.2f}", "currency": "USD", "payment_collect": collect, "payment_type": "credit_card",
				"customer": {"name": "UT", "surname": name},
				"rooms": [{"checkin_date": first, "checkout_date": out, "room_type_id": "uys", "rate_plan_id": "rp",
				           "amount": f"{2 * night:.2f}", "days": {first: f"{night:.2f}", second: f"{night:.2f}"},
				           "occupancy": {"adults": 2, "children": 0}}]}):
			channel_manager._apply_event(conn, e)
		conn.db_set("active", 0)
		res = frappe.get_doc("Reservation", {"property": PROP, "ota_ref": ref})
		country = "Uruguay" if resident == "1" else "Argentina"
		frappe.db.set_value("Guest", res.guest, "uy_document_country", country)
		kamra_api.declare_residence(res.name, resident)
		kamra_api.upload_id_document(reservation=res.name, data=photo())
		checkin.save_guest_details(reservation=res.name, id_type="DNI", id_number=f"UT{name}", residence_country=country)
		kamra_api.check_in(res.name, room=room)
		res.reload()
		return res, guest_folio(res.name)

	def paid(self, folio: str) -> list:
		"""[(quién, importe)] de los cobros de la cuenta: la plataforma, su tarjeta virtual o el huésped."""
		return [("tarjeta" if (p.idempotency_key or "").startswith("virtual-card:caja:") else
		         "plataforma" if p.mode == "OTA Prepaid" else "huésped", round(float(p.amount), 2))
		        for p in frappe.get_all("Folio Payment", filters={"parent": folio}, fields=["mode", "amount", "idempotency_key"],
		                                order_by="idx asc")]

	def test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing(self):
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		cases = (("Despegar", "0", "DN", [("plataforma", 50.0), ("tarjeta", 200.0)]),
		         ("Despegar", "1", "DR", [("plataforma", 50.0), ("tarjeta", 200.0), ("huésped", 25.0)]),
		         ("Booking.com", "0", "BN", [("tarjeta", 250.0)]),
		         ("Booking.com", "1", "BR", [("tarjeta", 250.0), ("huésped", 25.0)]))
		for channel, resident, name, paid in cases:
			with self.subTest(name):
				res, folio = self.sold_by(channel, resident, name)
				self.movement(res)
				post_remaining_nights(res)
				receipts = frappe.db.count(issue.DOCTYPE)
				self.settle(res)
				self.assertEqual((self.paid(folio), self.balance(folio)), (paid, 0))
				ctx = checkout_context(res.name)
				self.assertEqual((ctx["collect"], ctx["refunds"], ctx["virtual_card"]), ([], [], None))
				self.assertEqual(self.settle(res), [])
				# la ficha del movimiento enseña las dos, y ninguna pide recibo
				settled = api.movement_for_reservation(res.name)["movement"]["settled"]
				self.assertEqual([float(x["amount"]) for x in settled], [x for who, x in paid if who != "plataforma"])
				self.assertEqual(frappe.db.count(issue.DOCTYPE), receipts)
				rows = frappe.get_doc("Folio", folio).payments
				self.assertTrue(all(issue.is_caja_line(p.idempotency_key) for p in rows if p.mode == "Other"))

	def test_the_movement_pays_what_despegar_left_to_collect_at_the_hotel(self):  # HR-507d
		from kamra import api as kamra_api
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		for resident, name, amount, owed in (("0", "HN", 250, 210.0), ("1", "HR", 210, 235.0)):
			with self.subTest(name):
				res, folio = self.sold_by("Despegar", resident, name, collect="property")
				self.assertEqual(float(res.commission_amount), 40.0)
				# la hoja del movimiento: el total es el de la venta, y lo que el huésped ya pagó en Despegar, cobrado
				hoja = api._reference_amounts(res.name, PROP)
				self.assertEqual((hoja["total"], hoja["paid"]), (f"{owed + 40:.2f}", "40.00"))
				self.assertEqual(kamra_api.stay_account(res.name)["due"], owed)
				self.movement(res, amount=amount)
				post_remaining_nights(res)
				self.settle(res)
				self.assertEqual((self.paid(folio), self.balance(folio)), ([("plataforma", 40.0), ("huésped", owed)], 0))
				ctx = checkout_context(res.name)
				self.assertEqual((ctx["collect"], ctx["refunds"]), ([], []))

	def test_a_platform_s_guest_who_leaves_on_the_day_it_came_is_not_asked_again(self):  # HR-511
		from kamra import api as kamra_api
		from kamra.checkout import checkout_context

		# la estancia que cobra la plataforma sale entera y va a su tarjeta; la que se paga en el hotel, se acorta
		cases = (("ota", "0", "EN", [("plataforma", 50.0), ("tarjeta", 200.0)]),
		         ("ota", "1", "ER", [("plataforma", 50.0), ("tarjeta", 200.0), ("huésped", 25.0)]),
		         ("property", "0", "XN", None), ("property", "1", "XR", None))
		for collect, resident, name, paid in cases:
			with self.subTest(name):
				res, folio = self.sold_by("Despegar", resident, name, collect=collect)
				self.movement(res, amount=250)
				self.settle(res)
				if collect == "property":
					kamra_api.early_departure(res.name, "UT se va antes", "None")
					self.settle(res)
				before = self.paid(folio)
				ctx = checkout_context(res.name)
				self.assertEqual((ctx["collect"], ctx["refunds"], ctx["virtual_card"]), ([], [], None))
				self.assertEqual(self.paid(folio), before)
				frappe.set_user(DESK_USER)
				try:
					kamra_api.check_out(res.name)
				finally:
					frappe.set_user("Administrator")
				self.assertEqual(self.balance(folio), 0)
				if collect == "property":  # la tarjeta («Sí») va ENTERA en cuanto se salda (68J), y con ella su IVA (72A): nada más aquí
					self.assertGreater(len(self.paid(folio)), len(before))
				if paid:
					self.assertEqual(self.paid(folio), paid)

	def test_what_is_left_of_a_despegar_stay_paid_at_the_hotel(self):
		from kamra import api as kamra_api
		from kamra.checkout import checkout_context

		res, _folio = self.sold_by("Despegar", "1", "SR", collect="property")
		kamra_api.post_stay_charge(res.name, "Laundry", "UT lavandería", 30)
		self.movement(res, amount=268)  # 275 + 33 - los 40 que se quedó Despegar
		kamra_api.early_departure(res.name, "UT se va antes", "None")
		self.settle(res)
		said = [n["message"] for n in checkout_context(res.name)["notices"] if n["code"].startswith("settled_left")]
		self.assertEqual([m.split(" more than")[0] for m in said], ["US$137,50"])

	def test_the_movement_of_one_that_did_not_come_charges_the_card_and_leaves_the_commission(self):
		from kamra.folio import open_folio

		res = make_reservation(PROP, self.rt, d(-2), d(0), status="Confirmed", guest=make_guest("UT Saldo NSV"))
		frappe.db.set_value("Reservation", res.name, {
			"status": "No Show", "source": "OTA", "channel": "Despegar", "ota_ref": "UT-507-NS", "ota_collect": "Virtual card",
			"amount_before_tax": 250, "tax_amount": 0, "amount_after_tax": 250, "commission_amount": 50})
		fee = open_folio(frappe.get_doc("Reservation", res.name))
		self.post(fee, charge=250)
		self.movement(res)
		self.assertEqual((self.paid(fee), self.balance(fee)), ([("tarjeta", 200.0), ("plataforma", 50.0)], 0))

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
		with patch("kamra.business_date.hotel_today", return_value=d(0)), patch.object(saldo, "nowdate", return_value=d(0)):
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

	# --- (9b) 90A: de madrugada, antes del cierre, la salida del día previsto no es anticipada ------------------------

	def test_leaving_on_the_planned_day_before_the_night_closes_pays_the_last_night_once(self):
		from frappe.utils import get_system_timezone

		from kamra import api as kamra_api
		from kamra import settings
		from kamra.scripts import seed_history

		settings.write_kv(PROP, "night_audit_time", "06:00")
		settings.write_kv(PROP, "use_cashier_tills", 0)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(d(0), 5)
		make_uy_property(PROP)
		frappe.db.set_value("Property", PROP, {"business_date": d(-1), "timezone": get_system_timezone()})
		frappe.clear_document_cache("Property", PROP)

		def nights(folio) -> int:
			return frappe.db.count("Folio Charge", {"parent": folio, "charge_type": "Room"})

		res, folio = self.stay(arrive=-1, leave=0)  # a las 05:00 la auditoría aún no publicó la noche
		self.assertEqual(nights(folio), 0)
		self.movement(res)
		self.assertEqual(len(self.settle(res)), 1)
		self.assertEqual((nights(folio), self.balance(folio)), (1, 0))
		self.assertGreater(self.caja_lines(folio)[0].amount, 120)
		frappe.set_user(DESK_USER)
		try:
			kamra_api.check_out(res.name)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, ["status", "booked_check_out_date"]), ("Checked Out", None))
		self.assertEqual((nights(folio), self.balance(folio)), (1, 0))
		# quien se va un día antes, a la misma hora, sí se va antes: ni una noche más hasta la propia salida
		early, folio = self.stay(arrive=-1, leave=1)
		self.movement(early)
		self.settle(early)
		self.assertEqual(nights(folio), 0)

	# --- (10) R2-4: el check-out automático salda con el movimiento como el diálogo; sin movimiento, como siempre --

	def test_the_automatic_check_out_settles_with_the_movement_and_without_one_leaves_the_stay_for_staff(self):
		from kamra import auto_stay

		frappe.db.set_value("Property", PROP, "auto_check_out", 1)
		frappe.clear_document_cache("Property", PROP)
		paid, paid_folio = self.stay(arrive=-1, leave=0)  # la noche de ayer, sin publicar, como en (9)
		self.movement(paid)
		unpaid, unpaid_folio = self.stay(arrive=-1, leave=0)
		late = datetime.combine(getdate(d(0)), time(23, 0))  # pasada la hora de salida
		with patch("kamra.business_date.hotel_today", return_value=d(0)), patch.object(saldo, "nowdate", return_value=d(0)):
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

	# --- (14) 91B: varias a la vez y el fin de día saldan antes, como la ventana -----------------------------------------

	def test_several_at_once_and_the_end_of_day_settle_first_as_the_window_does(self):
		from kamra import settings

		settings.write_kv(PROP, "use_cashier_tills", 0)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		ensure_user(AGENT_USER, ["Front Desk", "Kamra Agent"])
		cases = {"pagada en Caja": (True, 0, DESK_USER), "con un extra de después": (True, 33, DESK_USER),
		         "sin movimiento": (False, 0, DESK_USER), "la cuenta del conserje": (True, 0, AGENT_USER)}
		for case, (paid, extra, user) in cases.items():
			res, folio = self.stay(arrive=-1, leave=0)  # la noche de ayer, sin publicar, como en (9)
			if paid:
				self.movement(res)
			if extra:
				self.post(folio, charge=extra)
			said = {}
			for door in ("la ventana", "Hoy", "fin de día"):
				with self.subTest(case, door=door), patch("kamra.business_date.hotel_today", return_value=d(0)), \
						patch.object(saldo, "nowdate", return_value=d(0)):
					frappe.db.savepoint("ut_caso")
					# la ventana no deja entrar al conserje: a él se le pide lo mismo que a quien no tiene movimiento
					said[door] = without_a_sheet(door, res.name, user=user if door != "la ventana" else DESK_USER)[res.name]
					status = frappe.db.get_value("Reservation", res.name, "status")
					lines, left = len(self.caja_lines(folio)), self.balance(folio)
					frappe.db.rollback(save_point="ut_caso")
					if case == "pagada en Caja" or door == "la ventana" and user == AGENT_USER:
						self.assertEqual((said[door].get("error"), status, lines, left), (None, "Checked Out", 1, 0))
						continue
					self.assertEqual((status, lines, left), ("Checked In", 0, 120 + extra))  # ni una línea de lo que se saldó
					if user == AGENT_USER:
						self.assertIn("still owed", said[door]["error"])
					else:
						self.assertEqual(said[door]["error"], said["la ventana"]["error"])
			if extra:
				self.assertIn("33", said["Hoy"]["error"])  # solo lo que Caja no cubre

	# --- (11)-(13) HR-548: lo pagado en Caja antes de llegar, cuando la reserva cambia después --------------------------

	def fee_folio(self, res) -> str:
		return frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest"}, "name")

	def test_a_late_cancellation_paid_in_caja_before_arriving_settles_its_fee_once(self):  # HR-548 C-1
		from kamra.api import _do_cancel

		res = make_reservation(PROP, self.rt, d(1), d(3), status="Confirmed", guest=make_guest("UT Saldo CXL"))
		self.movement(res)  # pagado antes de llegar: Caja no apunta nada
		self.assertEqual(saldo.settle(res.name), [])
		_do_cancel(frappe.get_doc("Reservation", res.name), reason="Other", channel_fee=200)
		folio = self.fee_folio(res)
		status, fee = frappe.db.get_value("Reservation", res.name, ["status", "cancellation_fee"])
		self.assertEqual(status, "Cancelled")
		self.assertGreater(fee, 0)
		lines = self.caja_lines(folio)
		self.assertEqual([r.mode for r in lines], ["Other"])
		self.assertAlmostEqual(lines[0].amount, fee, 2)
		self.assertEqual(self.balance(folio), 0)
		self.assertEqual(saldo.settle(res.name), [])  # guardarlo otra vez no lo cuenta dos veces
		self.assertEqual(len(self.caja_lines(folio)), 1)

	def test_a_no_show_of_the_audit_paid_in_caja_before_arriving_settles_its_fee(self):  # HR-548 C-1
		from kamra.folio import apply_no_show

		res = make_reservation(PROP, self.rt, d(-1), d(1), status="Confirmed", guest=make_guest("UT Saldo NSA"))
		self.movement(res)
		apply_no_show(frappe.get_doc("Reservation", res.name), frappe._dict(charge="Full Stay"),
		              frappe._dict(fee="charge"), d(0))  # como la auditoría: el estado sin los ganchos de la reserva
		folio = self.fee_folio(res)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "No Show")
		lines = self.caja_lines(folio)
		self.assertEqual(len(lines), 1)
		self.assertGreater(lines[0].amount, 0)
		self.assertEqual(self.balance(folio), 0)

	def test_a_hold_paid_in_caja_is_not_cancelled_when_its_time_to_pay_ends(self):  # HR-548 C-2
		from frappe.utils import add_to_date
		from kamra.reservation_state import expire_holds

		lapsed = add_to_date(now_datetime(), minutes=-5)
		paid, unpaid = (make_reservation(PROP, self.rt, d(3), d(5), status="Pending Payment", hold_expires_on=lapsed,
		                                 guest=make_guest(f"UT Saldo PP{n}")) for n in (1, 2))
		self.movement(paid, amount=300)
		expire_holds()
		self.assertEqual(frappe.db.get_value("Reservation", unpaid.name, "status"), "Cancelled")  # sin movimiento, como hoy
		self.assertEqual(frappe.db.get_value("Reservation", paid.name, "status"), "Pending Payment")
		self.assertGreater(frappe.db.get_value("Reservation", paid.name, "hold_expires_on"), now_datetime())
		bell = frappe.get_all("Kamra Notification", filters={"reference_name": paid.name,
		                                                     "subject": ("like", f"{paid.name}:%")}, pluck="subject")
		self.assertEqual(len(bell), 1, bell)
		self.assertIn("US$300", bell[0])
		self.assertEqual(saldo.paid_outside(unpaid.name), "")

	def test_a_new_web_booking_of_the_guest_does_not_replace_a_hold_paid_in_caja(self):  # HR-548
		from kamra.reservation_state import may_replace_hold

		paid, unpaid = (make_reservation(PROP, self.rt, d(3), d(5), status="Pending Payment", guest=make_guest(
			f"UT Saldo WR{n}")) for n in (1, 2))
		self.movement(paid, amount=300)
		self.assertFalse(may_replace_hold(frappe.get_doc("Reservation", paid.name)))
		self.assertTrue(may_replace_hold(frappe.get_doc("Reservation", unpaid.name)))  # sin movimiento, como hoy

	def test_an_arrival_paid_in_caja_is_guaranteed_and_not_released(self):  # HR-548 C-3
		from kamra.no_show import release_for_property

		frappe.db.set_value("Property", PROP, "non_guaranteed_release_time", "18:00")
		paid, unpaid = (make_reservation(PROP, self.rt, d(0), d(2), status="Confirmed", guest=make_guest(f"UT Saldo G{n}"))
		                for n in (1, 2))
		for res in (paid, unpaid):  # hechas antes de la hora de liberación
			frappe.db.set_value("Reservation", res.name, "creation", add_days(now_datetime(), -2), update_modified=False)
		self.movement(paid, amount=300)
		self.assertEqual(release_for_property(PROP, now=datetime.combine(getdate(d(0)), time(23, 0))), [unpaid.name])
		self.assertEqual(frappe.db.get_value("Reservation", paid.name, "status"), "Confirmed")


class TestSaldoGroup(AuditTestCase):
	"""HR-508: dos habitaciones de 220 que paga la cuenta del grupo (440) y un extra de 33 en la segunda. A es la principal.
	Con el check-in, el movimiento y la salida de verdad."""

	properties = (PROP,)
	CLOCK = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.checkout", "kamra.api")

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		self.rt = make_room_type(PROP, "UYG", base_price=100)
		ensure_user(DESK_USER, ["Front Desk"])

	def rooms(self, extra: float = 30, link: float = 0, company: str | None = None,
	          link_b: float = 0, airbnb: int | None = None, main: bool = True, count: int = 2,
	          cancelled: int | None = None, day: int = 2, nights: int = 2) -> tuple[str, ...]:
		"""(A, B), alojadas dos noches (`nights`) y en el día de la salida; `link` y `link_b`, la seña que A o B pagó por un enlace;
		`airbnb`, la que cobra entera una plataforma (0 = A, 1 = B); sin `main`, cada una paga
		lo suyo; `count`, cuántas habitaciones; `cancelled`, la que se canceló con cargo antes de llegar; `day`, en qué
		día de la estancia están."""
		from kamra import api as hotel, payments
		from kamra.folio import open_folio

		self.at(d(0), *self.CLOCK)
		stays = [make_reservation(PROP, self.rt, d(0), d(nights), status="Confirmed", guest=make_guest(
			f"UT Grupo {i}", residence_country="Uruguay", uy_document_country="Uruguay", id_type="DNI",
			id_number=f"3011133{i}")).name for i in range(count)]
		self.group = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP, "group_name": "UT Familia", "status": "Confirmed",
			"company": company, "check_in_date": d(0), "check_out_date": d(nights), "master_reservation": stays[0] if main else None,
			"master_pays": "Room only" if main else None}).insert(ignore_permissions=True).name
		for stay in stays:
			frappe.db.set_value("Reservation", stay, "group_booking", self.group)
		if airbnb is not None:
			frappe.db.set_value("Reservation", stays[airbnb], "ota_collect", "OTA")
		frappe.local.document_cache = {}
		self.bill = hotel.group_master_folio(self.group)["folio"]
		for stay, paid, ref in ((stays[0], link, "ut508"), (stays[1], link_b, "ut508b")):
			if paid:
				payments.settle_payment_link(open_folio(frappe.get_doc("Reservation", stay)), ref.upper(), paid,
				                             mode="Payment Link", reference=ref)
		if cancelled is not None:
			frappe.db.set_value("Property", PROP, {"cancellation_fee": "First Night", "free_cancel_days": 30})
			frappe.clear_document_cache("Property", PROP)
			hotel.cancel_reservation(stays[cancelled])
		for i, stay in enumerate(stays):
			if i != cancelled:
				hotel.check_in(stay, room=make_room(PROP, self.rt, f"G{i}"))
		if extra:
			hotel.post_stay_charge(stays[1], "Laundry", "UT lavandería", extra)  # con su IVA, 33
		self.at(d(day), *self.CLOCK)
		return tuple(stays)

	def pays(self, stay: str, amount: float, method: str = "Tarjeta", currency: str = "USD", says: str | None = None,
	         card: str | None = None) -> dict:
		"""`says`, si el monto incluye lo que ya se había cobrado en Kamra; sin decirlo, se deduce. `card`, si fue la tarjeta
		virtual de la plataforma (HR-559)."""
		frappe.set_user(DESK_USER)
		try:
			return api.save_movement(json.dumps({"reservation": stay, "amount": f"{amount:.2f}", "currency": currency,
			                                     "payment_method": method, "resident": "Sí", "includes_paid": says,
			                                     **({"virtual_card": card} if card else {})}))
		finally:
			frappe.set_user("Administrator")

	def asked(self, stay: str) -> float:
		"""Lo que pide el diálogo de salida de esta habitación, después de saldar con Caja."""
		from kamra.checkout import checkout_context

		frappe.set_user(DESK_USER)
		try:
			saldo.settle_for_checkout(stay)
		finally:
			frappe.set_user("Administrator")
		return round(sum(row["amount"] for row in checkout_context(stay)["collect"]), 2)

	def leaves(self, stay: str) -> None:
		from kamra import api as hotel

		self.assertEqual(self.asked(stay), 0)
		hotel.check_out(stay)

	def lines(self) -> list:
		rows = frappe.get_all("Folio Payment", filters={"idempotency_key": ("like", "caja:%")}, fields=["parent", "amount"],
		                      order_by="creation asc")
		return [(row.parent == self.bill, row.amount) for row in rows]

	# --- (1) la principal paga las dos -----------------------------------------------------------------------------

	def test_what_the_main_room_paid_for_both_is_not_asked_of_the_other(self):
		a, b = self.rooms()
		mov = self.pays(a, 440)
		self.leaves(a)
		self.assertEqual(self.asked(b), 33)
		self.assertEqual(self.lines(), [(True, 440)])
		saldo.pay_late(frappe.get_doc("Reservation", a))  # otra pasada no apunta nada
		self.assertEqual(self.asked(b), 33)
		self.assertEqual(self.lines(), [(True, 440)])
		shown = api._movement(frappe.get_doc("UY Cash Movement", mov["name"]))  # la hoja lo enseña, aunque sea otra cuenta
		self.assertEqual([x["amount"] for x in shown["settled"]], ["440.00"])

	# --- (1b) 91B: el grupo entero, varias a la vez y el fin de día saldan antes, como la ventana ---------------------------

	def tills_off(self) -> None:
		from kamra import settings

		settings.write_kv(PROP, "use_cashier_tills", 0)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)

	def out(self, *stays: str) -> list[bool]:
		return [frappe.db.get_value("Reservation", stay, "status") == "Checked Out" for stay in stays]

	def test_a_whole_group_leaves_with_what_was_paid_in_caja(self):
		self.tills_off()
		for main, amounts, want in ((True, (440, 0), 0), (True, (220, 0), 220), (False, (220, 220), 0), (False, (220, 0), 220)):
			for door in ("Hoy", "fin de día", "el grupo"):
				with self.subTest(main=main, amounts=amounts, door=door):
					frappe.db.savepoint("ut_grupo")
					stays = self.rooms(extra=0, main=main)
					for stay, amount in zip(stays, amounts, strict=True):
						if amount:
							self.pays(stay, amount)
					said = without_a_sheet(door, *stays, group=self.group)
					errors = [row["error"] for row in said.values() if row.get("error")]
					# quien debe se queda, y las demás salen
					self.assertEqual((len(errors), sum(self.out(*stays))), (1, 1) if want else (0, 2), errors)
					self.assertEqual([f"US${want}" in e.replace(",", ".") for e in errors], [True] * len(errors), errors)
					frappe.db.rollback(save_point="ut_grupo")

	def test_a_room_of_a_group_that_cannot_close_keeps_nothing_and_the_rest_leave(self):
		from kamra import api as hotel

		self.tills_off()
		a, b = self.rooms(extra=0, main=False)
		self.pays(a, 220)
		self.pays(b, 220)
		close, bad = hotel.close_folio, guest_folio(a)

		def closes(folio, pin=None):
			if folio == bad:
				frappe.throw("UT sin cerrar")
			return close(folio, pin=pin)

		with patch.object(hotel, "close_folio", side_effect=closes):
			said = without_a_sheet("el grupo", group=self.group)
		self.assertEqual((said[a].get("error"), said[b].get("error")), ("UT sin cerrar", None))
		self.assertEqual(self.out(a, b), [False, True])
		self.assertEqual([frappe.db.count("Folio Payment", {"parent": guest_folio(x), "idempotency_key": ("like", "caja:%")})
		                  for x in (a, b)], [0, 1])

	def test_what_is_left_in_caja_is_said_of_each_as_the_window_says_it(self):
		from kamra.checkout import checkout_context

		self.tills_off()
		for door in ("Hoy", "fin de día", "el grupo"):
			for over in (40, 0):
				with self.subTest(door=door, over=over):
					frappe.db.savepoint("ut_sobra")
					a, b = self.rooms(link=100, nights=1, day=1)
					self.pays(a, 120 + over, says="No")
					self.pays(b, 33)
					first, last = (b, a) if door == "el grupo" else (a, b)  # el grupo empieza por la última que se creó
					frappe.db.savepoint("ut_ventana")
					self.leaves(first)
					self.asked(last)
					window = [n["message"] for n in checkout_context(last)["notices"] if n["code"].startswith("settled_left")]
					frappe.db.rollback(save_point="ut_ventana")
					said = without_a_sheet(door, a, b, group=self.group)
					self.assertEqual([said[x].get("error") for x in (a, b)], [None, None])
					self.assertEqual((said[first].get("give_back"), said[last].get("give_back")), (None, window or None))
					self.assertEqual(["US$40" in m for m in window], [True] if over else [])
					frappe.db.rollback(save_point="ut_sobra")

	# --- (2) cada una lo suyo: a la otra, solo lo que falta ---------------------------------------------------------

	def test_the_first_to_leave_paid_only_its_own_and_the_other_is_asked_for_the_rest(self):
		a, b = self.rooms()
		self.pays(a, 220)
		self.leaves(a)
		self.assertEqual(self.asked(b), 253)

	def test_the_same_when_the_other_room_leaves_first(self):
		a, b = self.rooms()
		self.pays(b, 253)
		self.leaves(b)
		self.assertEqual(self.asked(a), 220)

	def test_in_a_group_where_each_pays_its_own_the_other_s_movement_changes_nothing(self):
		a, b = self.rooms(main=False)
		self.pays(b, 253)
		self.assertEqual(self.asked(a), 220)
		self.leaves(b)
		self.assertEqual(self.asked(a), 220)

	# --- (3) de menos, y en pesos -----------------------------------------------------------------------------------

	def test_what_the_movement_falls_short_is_asked_of_the_other(self):
		a, b = self.rooms()
		self.pays(a, 400)
		sheet = api._reference_amounts(a, PROP)
		self.assertEqual((sheet["total"], sheet["group_owes"]), ("0.00", "40.00"))  # los 400 ya están en Caja (69F)
		self.leaves(a)
		self.assertEqual(api._reference_amounts(a, PROP)["group_owes"], "40.00")
		self.assertEqual(self.asked(b), 73)

	def test_pesos_count_at_the_central_bank_s_rate(self):
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			a, b = self.rooms()
			self.pays(a, 17600, currency="UYU")
			self.leaves(a)
			self.assertEqual(self.asked(b), 33)

	def test_half_the_bill_in_pesos_leaves_the_other_half(self):
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			a, b = self.rooms()
			self.pays(a, 8800, currency="UYU")
			self.leaves(a)
			self.assertEqual(self.asked(b), 253)

	def test_without_a_rate_the_room_leaves_and_the_next_one_settles(self):
		from kamra_uy.fiscal import fx

		a, b = self.rooms()
		self.pays(a, 17600, currency="UYU")
		with patch("kamra_uy.fiscal.fx.quote", side_effect=fx.FxPendingError("UT")):
			self.leaves(a)
		self.assertEqual(self.lines(), [])
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			self.assertEqual(self.asked(b), 33)

	# --- (4) el movimiento se guarda después de la salida -------------------------------------------------------------

	def test_a_movement_saved_after_the_room_left_pays_the_group(self):
		a, b = self.rooms()
		self.leaves(a)
		self.pays(a, 440)
		self.assertEqual(self.asked(b), 33)

	# --- (5) todo incluido: el extra de la otra, solo si alcanza --------------------------------------------------------

	def test_a_movement_that_covers_everything_lets_the_other_leave_first(self):
		a, b = self.rooms()
		self.pays(a, 473)
		self.leaves(b)
		self.leaves(a)
		self.assertEqual(sorted(self.lines()), [(False, 33), (True, 440)])

	def test_a_movement_that_covers_everything_lets_the_other_leave_last(self):
		a, b = self.rooms()
		self.pays(a, 473)
		self.leaves(a)
		self.leaves(b)
		self.assertEqual(sorted(self.lines()), [(False, 33), (True, 440)])

	def test_the_other_s_extra_is_asked_when_the_movement_does_not_reach(self):
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			a, b = self.rooms(extra=18)
			self.pays(a, 17600, currency="UYU")  # 440 justos: los 19,80 no caben en el margen del cambio
			self.assertEqual(self.asked(b), 19.8)
			self.assertEqual(self.lines(), [])

	# --- (6) lo cobrado ya en Kamra no cuenta dos veces -----------------------------------------------------------------

	def test_a_movement_that_documents_the_deposit_is_not_new_money(self):
		a, b = self.rooms(link=220)
		self.pays(a, 220, method="Saldo MP")
		self.leaves(a)
		self.assertEqual(self.asked(b), 253)

	def test_a_movement_for_the_whole_does_not_count_the_deposit_twice(self):
		a, b = self.rooms(link=220)
		self.pays(a, 440)
		self.leaves(a)
		self.assertEqual(self.asked(b), 33)
		self.assertEqual(self.lines(), [(True, 220)])

	# --- (7) la parte de una empresa a crédito sigue siendo suya --------------------------------------------------------

	def test_the_company_s_laundry_stays_for_the_company(self):
		from kamra.checkout import settlement_position
		from kamra.tests.test_bill_settlement import _corp

		corp = _corp("UT Saldo Grupo", 1, rules=("Laundry",))
		a, b = self.rooms(company=corp)
		self.pays(a, 440)
		self.leaves(a)
		self.assertEqual(self.asked(b), 0)
		self.assertEqual(self.lines(), [(True, 440)])
		self.assertEqual(settlement_position(b)["to_city_ledger"], [(self.bill, corp, 33.0)])

	# --- (8) lo que ese dinero ya pagó, o se devolvió, no se gasta otra vez (HR-508b) --------------------------------------

	def one_more_night(self, stay: str, nights: int = 1) -> None:
		from kamra import api as hotel

		hotel.amend_stay(stay, str(d(0)), str(d(2 + nights)), confirm_price=1)
		self.at(d(2 + nights), *self.CLOCK)

	def test_money_given_back_is_not_spent_again(self):
		from kamra import api as hotel

		a, b = self.rooms()
		self.pays(a, 440)
		self.leaves(a)
		hotel.refund_folio_payment(self.bill, 110, "Cash", "UT")  # recepción devuelve de más: se le vuelve a pedir al grupo
		self.assertEqual(self.asked(b), 143)
		self.assertEqual(self.lines(), [(True, 440)])

	def test_the_deposit_inside_the_movement_does_not_pay_a_later_night(self):
		a, b = self.rooms(link=220)
		self.pays(a, 440)
		self.leaves(a)
		self.one_more_night(b)
		self.assertEqual(self.asked(b), 143)
		self.assertEqual(self.lines(), [(True, 220)])

	# --- (9) lo pagado aparte: dinero nuevo si el importe cabe en lo que faltaba (HR-508b) ----------------------------------

	def test_a_movement_for_what_was_left_after_the_deposit_is_new_money(self):
		for amount in (153, 253):  # solo el resto, o el total con la seña de 100
			with self.subTest(amount=amount):
				frappe.db.savepoint("ut_resto")
				a, b = self.rooms(link_b=100)
				self.pays(b, amount)
				self.leaves(b)
				self.assertEqual(self.asked(a), 220)
				frappe.db.rollback(save_point="ut_resto")

	def test_a_dollar_of_rounding_does_not_ask_for_the_deposit_again(self):
		"""Seña de 100 en A o en B, y el movimiento de quien la dejó se aparta del resto en `off`: hasta 1 dólar es el
		mismo dinero nuevo; con más, se supone que la seña va dentro y lo que falta se pide, salga quien salga la última."""
		for who in (0, 1):
			for last in (0, 1):
				for off in (-3, -1, -0.5, 0, 0.5, 1, 3):
					with self.subTest(deposit="AB"[who], last="AB"[last], off=off):
						frappe.db.savepoint("ut_redondeo")
						try:
							stays = self.rooms(**{("link", "link_b")[who]: 100})
							amounts = [220, 253]
							amounts[who] += off - 100
							for stay, amount in zip(stays, amounts):
								self.pays(stay, amount)
							self.leaves(stays[1 - last])
							asked = self.asked(stays[last])
							if abs(off) <= 1:
								self.assertEqual(asked, 0)
							else:
								self.assertGreater(asked, 1)
						finally:
							frappe.db.rollback(save_point="ut_redondeo")

	def test_what_a_platform_collected_does_not_pay_the_group(self):
		for airbnb, left in ((1, 220), (0, 253)):  # la otra, o la principal
			with self.subTest(airbnb=airbnb):
				frappe.db.savepoint("ut_airbnb")
				stays = self.rooms(airbnb=airbnb)
				self.pays(stays[airbnb], 220)  # el total de su estancia, solo para facturar
				self.leaves(stays[airbnb])
				self.assertEqual(self.asked(stays[1 - airbnb]), left)
				frappe.db.rollback(save_point="ut_airbnb")

	def test_the_commission_of_a_virtual_card_does_not_pay_the_group(self):
		a, b = self.rooms(extra=0)
		res, _folio = TestSaldo.sold_by(self, "Despegar", "1", "D")  # 275 con IVA; al hotel entran 225
		frappe.db.set_value("Reservation", res.name, "group_booking", self.group)
		frappe.local.document_cache = {}
		self.pays(res.name, 275, card="Sí")  # la tarjeta cobrada en el POS
		self.leaves(res.name)
		self.leaves(a)
		self.assertEqual(self.asked(b), 440)

	def test_the_amount_is_new_money_only_when_it_is_just_what_was_left(self):
		"""(quién paga: 0 = A, la principal; su seña; lo apuntado; las noches de más de la otra, ya salida la primera; lo que
		se le pide a la otra)."""
		for who, link, amount, later, left in (
				(0, 100, 220, 0, 253),  # lo de su habitación entero: la seña va dentro
				(0, 100, 120, 0, 253),  # lo que faltaba de su habitación
				(0, 100, 340, 0, 33),  # lo que faltaba de la cuenta del grupo
				(0, 100, 373, 0, 0),  # lo que faltaba de todo el grupo
				(0, 220, 220, 0, 253),  # coincide con las dos cosas: es su factura
				(0, 220, 440, 2, 253),  # la cuenta creció y vuelve a coincidir: ya se sabía que iba dentro
				(1, 100, 253, 1, 330),
				(1, 100, 373, 0, 0)):
			with self.subTest(who=who, link=link, amount=amount, later=later):
				frappe.db.savepoint("ut_tabla")
				stays = self.rooms(**{("link", "link_b")[who]: link})
				self.pays(stays[who], amount)
				self.leaves(stays[who])
				if later:
					self.one_more_night(stays[1 - who], later)
				self.assertEqual(self.asked(stays[1 - who]), left)
				frappe.db.rollback(save_point="ut_tabla")

	def test_a_virtual_card_charged_in_kamra_does_not_pay_the_group(self):
		from kamra import api as hotel

		a, b = self.rooms(extra=0)
		res, folio = TestSaldo.sold_by(self, "Booking.com", "1", "B")  # 275 con IVA, cobrados en Kamra
		frappe.db.set_value("Reservation", res.name, "group_booking", self.group)
		frappe.db.set_value("Group Booking", self.group, "master_reservation", res.name)
		frappe.local.document_cache = {}
		hotel.add_folio_payment(folio, "Card", 250, idempotency_key="virtual-card:ut508")
		hotel.add_folio_payment(folio, "Cash", 25)
		self.pays(res.name, 275, card="No")  # solo para facturar; contestado: sin respuesta, la salida espera (HR-559b)
		self.leaves(res.name)
		self.leaves(a)
		self.assertEqual(self.asked(b), 440)

	# --- (9b) el movimiento dice si incluye lo cobrado antes en Kamra (HR-512) ------------------------------------------------

	def test_what_is_collected_after_the_movement_is_never_inside_it(self):
		"""Una noche, se van el día que llegaron, B primero: con 160 en Caja y la seña de 100 dentro, faltan 60. Se cobran en el
		hotel y sale; antes los volvía a pedir."""
		from kamra import api as hotel
		from kamra.checkout import checkout_context

		for says, currency in (("Sí", "USD"), (None, "USD"), ("Sí", "UYU")):
			with self.subTest(says=says, currency=currency), patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
				frappe.db.savepoint("ut_despues")
				a, b = self.rooms(link=100, nights=1, day=0)
				self.pays(b, 33)
				self.pays(a, 160 * (40 if currency == "UYU" else 1), currency=currency, says=says)
				self.leaves(b)
				self.assertEqual(self.asked(a), 60)
				for row in checkout_context(a)["collect"]:
					hotel.add_folio_payment(row["folio"], "Cash", row["amount"])
				self.leaves(a)
				frappe.db.rollback(save_point="ut_despues")

	def test_the_answer_of_the_front_desk_rules_over_the_amount(self):
		"""(señas de A y B; lo apuntado por cada una y lo que dice; quién sale primero; noches; lo que se pide al final)."""
		for link, link_b, paid_a, paid_b, first, nights, left in (
				(100, 0, (70, "No"), (33, None), 1, 1, 50),  # un pago a cuenta: faltan 50, no 150
				(100, 0, (170, "Sí"), (33, None), 1, 1, 50),
				(100, 0, (70, "Sí"), (33, None), 1, 1, 120),  # la seña dentro: de los 70 no hay nada nuevo
				(100, 0, (160, "No"), (33, None), 1, 1, 0),
				(100, 60, (60, "No"), (33, "No"), 0, 1, 0),  # seña en las dos, y la principal sale antes
				(100, 60, (60, "No"), (33, "No"), 1, 1, 0),
				(100, 60, (160, "Sí"), (93, "Sí"), 0, 1, 0),
				(100, 60, (500, "No"), (33, "No"), 0, 3, 0),
				(0, 100, (220, None), (33, "No"), 0, 2, 120)):
			with self.subTest(a=paid_a, b=paid_b, link=link, link_b=link_b, first="AB"[first], nights=nights):
				frappe.db.savepoint("ut_dice")
				stays = self.rooms(link=link, link_b=link_b, nights=nights, day=nights)
				self.pays(stays[1], paid_b[0], says=paid_b[1])
				self.pays(stays[0], paid_a[0], says=paid_a[1])
				asked = self.asked(stays[first])
				if not asked:
					self.leaves(stays[first])
					asked = self.asked(stays[1 - first])
				self.assertEqual(asked, left)
				frappe.db.rollback(save_point="ut_dice")

	def test_the_administrator_changes_the_answer_and_the_amount(self):
		a, b = self.rooms(link=100)
		mov = self.pays(a, 220, says="Sí")
		self.leaves(a)
		self.assertEqual(self.asked(b), 253)  # la seña y 120
		changed = api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "No"}))
		self.assertEqual(changed["includes_paid"], "No")
		self.assertEqual(self.asked(b), 153)
		self.assertEqual(sum(amount for _bill, amount in self.lines()), 220)

	def test_the_sheet_asks_only_a_room_of_a_group_with_something_collected(self):
		from kamra import api as hotel

		def asks(stay: str, amount: str = "", currency: str = "USD") -> tuple | None:
			out = api.paid_before(stay, amount, currency)
			return out and (out["paid"], out["includes"])

		frappe.db.savepoint("ut_suelta")
		self.assertIsNone(asks(self.single(nights=1, link=50), "60"))  # la suelta la salda entera
		frappe.db.rollback(save_point="ut_suelta")
		a, b = self.rooms(link=100, nights=1, day=1)
		self.assertEqual(asks(b, "33"), ("0.00", "No"))  # nada cobrado: no pregunta, y eso se guarda
		self.assertEqual([asks(a, x) for x in ("", "153", "120", "253", "110", "70")],
		                 [("100.00", x) for x in (None, "No", "No", "Sí", "Sí", None)])  # 70 no cuadra con nada: lo dice recepción (96C)
		self.assertEqual(api.save_movement(json.dumps({  # documenta lo de Kamra: no se pregunta
			"reservation": a, "amount": "100", "currency": "USD", "payment_method": "Saldo MP"}))["includes_paid"], "Sí")
		hotel.add_folio_payment(self.bill, "Cash", 25)  # después: cuenta si se cambia el monto, y no si sigue igual
		self.assertEqual((asks(a, "100"), asks(a, "153")), (("100.00", "Sí"), ("125.00", "Sí")))

	def answers(self, stay: str, amount: float, says: str | None = None, while_open=None) -> dict:
		"""Lo que guarda la hoja: la cifra que enseñó, con la respuesta que propuso o la que eligió la persona."""
		sheet = api.paid_before(stay, f"{amount:.2f}", "USD")
		if while_open:
			while_open()
		says = says or sheet["includes"]
		return api.save_movement(json.dumps({
			"name": frappe.db.get_value("UY Cash Movement", {"reservation": stay}, "name"), "reservation": stay,
			"amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta", "resident": "Sí",
			"includes_paid": "Sí" if says == "earlier" else says,
			"paid_before": sheet["earlier"] if says == "earlier" else sheet["paid"]}))

	def test_what_a_group_paid_over_is_said_without_leaving_early_too(self):  # HR-515
		"""Cuesta 253 y pagaron 40 de más, con la seña dentro o aparte; con lo justo, o 1 dólar de más, no dice nada."""
		for amount, says, left in ((193, "No", ["US$40,00"]), (293, "Sí", ["US$40,00"]), (153, "No", []), (154, "No", [])):
			with self.subTest(amount=amount, says=says):
				frappe.db.savepoint("ut_de_mas")
				a, b = self.rooms(link=100, nights=1, day=1)
				self.pays(a, amount - 33, says=says)
				self.pays(b, 33)
				self.leaves(a)
				self.assertEqual((self.asked(b), self.left(b), self.refund(b)), (0, left, 0))
				self.leaves(b)
				frappe.db.rollback(save_point="ut_de_mas")

	def test_what_one_who_stays_or_did_not_come_paid_for_the_group_is_not_asked_of_the_last(self):  # HR-515
		"""La principal de Airbnb (debe sus 20) pagó por las dos y sigue alojada; o pagó y se canceló con un cargo de 110. La B, con
		33, sale: el grupo debe 220. Al salir después la principal, nada."""
		from kamra import api as hotel

		for airbnb, amount, says, missing in (
				(0, 440, None, 0), (0, 190, "No", 50), (0, 220, None, 220), (None, 440, None, 0), (None, 120, None, 210)):
			with self.subTest(airbnb=airbnb, amount=amount):
				frappe.db.savepoint("ut_por_las_dos")
				a, b = self.rooms(airbnb=airbnb, day=2 if airbnb == 0 else 0)
				self.pays(a, amount, says=says)
				self.pays(b, 33)
				if airbnb is None:
					frappe.db.set_value("Reservation", a, "status", "Confirmed")
					hotel.cancel_reservation(a)
					self.pays(a, amount)
					self.at(d(2), *self.CLOCK)
				self.assertEqual(self.asked(b), missing)
				if not missing:
					self.leaves(b)
					if airbnb == 0:
						self.leaves(a)
				frappe.db.rollback(save_point="ut_por_las_dos")

	def test_what_is_over_in_the_last_rooms_own_bill_does_not_stop_its_movement(self):  # HR-517
		"""La seña de la B (100) y 50 del mostrador pasan de lo que ella cuesta: 110 de noche y 33 suyos. Pagó 163,20 por Caja,
		con esos 150 dentro: 13,20 nuevos. Faltan 80: pide 87 y devuelve 7, no 100,20."""
		from kamra import api as hotel
		from kamra.checkout import checkout_context

		a, b, c = self.rooms(link=100, link_b=100, count=3, nights=1, day=1)
		own = frappe.db.get_value("Folio", {"reservation": b, "folio_type": "Guest"}, "name")
		hotel.add_folio_payment(own, "Cash", 50)
		self.pays(c, 19.8)
		self.pays(b, 163.2, says="Sí")
		self.leaves(a)
		self.leaves(c)
		self.assertEqual(self.asked(b), 87)
		self.assertEqual([row["amount"] for row in checkout_context(b)["refunds"]], [7])

	def test_what_one_who_stays_paid_for_the_group_is_taken_back_when_corrected(self):  # HR-515
		"""La principal de Airbnb debe sus 20. Con 240 «No» pagó los 220 del grupo; eran «Sí»: le alcanza para 20, y faltan 200."""
		a, b = self.rooms(airbnb=0)
		mov = self.pays(a, 240, says="No")
		self.pays(b, 33)
		self.leaves(b)
		api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))
		self.assertEqual(self.balance(self.bill), 200)
		self.assertEqual(self.asked(a), 200)

	def test_what_a_corrected_movement_no_longer_reaches_is_asked_of_those_who_stay(self):  # HR-515
		"""Seña de 100 y 220 en Caja: con «No» pagaron los 320 de la cuenta del grupo (440) y faltan 120; eran «Sí»: faltan 220."""
		from kamra import api as hotel

		a, b = self.rooms(link=100)
		mov = self.pays(a, 220, says="No")
		self.leaves(a)
		self.pays(b, 33)
		self.assertEqual(self.asked(b), 120)
		for change, missing in (({"includes_paid": "Sí"}, 220), ({"amount": "200"}, 240), ({"reference": "x"}, 240),
		                        ({"includes_paid": "No"}, 140)):
			api.save_movement(json.dumps({"name": mov["name"], **change}))
			self.assertEqual(self.asked(b), missing)
		hotel.add_folio_payment(self.bill, "Cash", 140)
		self.leaves(b)
		self.assertEqual(self.balance(self.bill), 0)
		said = api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))["reference_amounts"]
		self.assertEqual((said["group_owes"], self.balance(self.bill)), ("100.00", 100))  # ya nadie: lo dice la hoja
		api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "No"}))
		frappe.db.set_value("Folio", self.bill, "status", "Closed")  # cerrada: no se toca
		api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))
		self.assertEqual(self.balance(self.bill), 0)

	def test_what_a_correction_takes_back_is_paid_by_another_that_has_it(self):  # HR-515b
		"""Cuesta 473, seña de 100. A puso 340 «No» y pagó los 440 del grupo; eran «Sí». Los 100 los tiene B, que ya salió: no se debe
		nada; con 80, faltan 20."""
		a, b = self.rooms(link=100)
		for of_b, missing in ((133, 0), (113, 20)):
			with self.subTest(of_b=of_b):
				frappe.db.savepoint("ut_otra")
				mov = self.pays(a, 340, says="No")
				self.pays(b, of_b)
				self.leaves(a)
				self.leaves(b)
				api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))
				self.assertEqual(self.balance(self.bill), missing)
				frappe.db.rollback(save_point="ut_otra")

	def test_what_a_correction_takes_back_counts_the_extras_paid_for_another_room(self):  # HR-521
		"""Cuesta 153 (la noche de A, y 43 de la B, de Airbnb), seña de 100. A puso 110 «No» y pagó los 10 del grupo y los 43 de
		B; eran «Sí»: son 10 nuevos y faltan 43, con las dos fuera o con la B todavía alojada."""
		a, b = self.rooms(link=100, airbnb=1, nights=1, day=1)
		for gone in (True, False):
			with self.subTest(gone=gone):
				frappe.db.savepoint("ut_extras")
				mov = self.pays(a, 110, says="No")
				self.leaves(a)
				self.assertEqual(self.asked(b), 0)
				if gone:
					self.leaves(b)
				api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))
				self.assertEqual(self.balance(self.bill), 43)
				if not gone:
					self.assertEqual(self.asked(b), 43)
				api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "No"}))
				self.assertEqual(self.balance(self.bill), 0)
				frappe.db.rollback(save_point="ut_extras")

	def test_what_the_sheet_showed_is_what_the_answer_takes_off(self):  # HR-515
		"""Cuesta 253. Seña de 100: entra un enlace de 20 con la hoja abierta; y 160, se cobran 20 y el monto sube a 200 o a 220."""
		from kamra import api as hotel

		def collects(stay: str) -> None:
			hotel.add_folio_payment(self.bill, "Cash", 20)

		a, b = self.rooms(link=100, nights=1, day=1)
		self.pays(b, 33)
		frappe.db.savepoint("ut_hoja")
		saved = self.answers(a, 200, "Sí", while_open=lambda: collects(a))
		self.assertEqual((saved["includes_paid"], saved["paid_before"]), ("Sí", "100.00"))
		self.assertEqual(api.paid_before(a, "200", "USD")["paid"], "100.00")  # y al reabrirla dice lo mismo
		self.leaves(b)
		self.leaves(a)
		frappe.db.rollback(save_point="ut_hoja")
		self.answers(a, 160, "Sí")
		collects(a)
		for amount, proposed in ((200, "earlier"), (220, "Sí")):  # 100 más los 100 de antes; los 220 enteros
			with self.subTest(amount=amount):
				frappe.db.savepoint("ut_hoja")
				sheet = api.paid_before(a, str(amount), "USD")
				self.assertEqual((sheet["paid"], sheet["earlier"], sheet["includes"]), ("120.00", "100.00", proposed))
				self.answers(a, amount)
				self.leaves(b)
				self.leaves(a)
				frappe.db.rollback(save_point="ut_hoja")

	def test_what_the_platform_puts_with_the_sheet_open_is_inside_as_if_it_came_after(self):  # HR-521
		"""Airbnb cobró las dos noches de la A, la principal (200), y los apunta al llegar el huésped, con la hoja de la A abierta.
		Los 240 que se ponen son la venta entera: no pagan además lo de la B, y se le piden los 200 que faltan; con 50 de seña que sobran
		a la A en sus extras, 190. Lo mismo que si llega antes de abrirla o después de guardarla."""
		from kamra import api as hotel
		from kamra.folio import open_folio

		real, come = hotel.check_in, []
		with patch.object(hotel, "check_in", lambda stay, room=None: come.append((stay, room))):
			a, b = self.rooms(airbnb=0, extra=0, day=0)
		arrives = lambda: [real(stay, room=room) for stay, room in come]  # noqa: E731
		for before, missing in ((0, 200), (50, 190)):
			with self.subTest(before=before):
				frappe.db.savepoint("ut_llega")
				if before:
					hotel.add_folio_payment(open_folio(frappe.get_doc("Reservation", a)), "Cash", before)
				saved = self.answers(a, 240, "Sí" if before else None, while_open=arrives)  # con la seña no cuadra: contesta recepción
				self.assertEqual((saved["includes_paid"], float(saved["paid_before"]) > before), ("Sí", True))
				sheet = api.paid_before(a, "240", "USD")
				self.assertEqual(sheet["paid"], saved["paid_before"])
				self.at(d(2), *self.CLOCK)
				self.leaves(a)
				self.assertEqual(self.asked(b), missing)
				frappe.db.rollback(save_point="ut_llega")

	def test_only_what_was_there_before_stays_even_if_the_counter_took_what_the_platform_did(self):  # HR-521b
		"""La A, de Airbnb, con una seña de 100 dentro de sus 320. Entran 199, 200 o 201 en el mostrador y después Airbnb apunta sus
		200. Al subir a 340 con «Solo los US$ 300 de antes» quedan 300 las tres veces, y a la B no se le pide nada."""
		from kamra import api as hotel
		from kamra.checkout import checkout_context
		from kamra.folio import open_folio

		real = hotel.check_in
		for later in (199, 200, 201):
			with self.subTest(later=later):
				frappe.db.savepoint("ut_casual")
				come = []
				with patch.object(hotel, "check_in", lambda stay, room=None, come=come: come.append((stay, room))):
					a, b = self.rooms(airbnb=0, extra=30, day=0)
				folio = open_folio(frappe.get_doc("Reservation", a))
				hotel.add_folio_payment(folio, "Cash", 100)
				self.answers(a, 320, "Sí")
				self.at(d(1), *self.CLOCK)
				hotel.add_folio_payment(folio, "Cash", later)
				self.at(d(0), *self.CLOCK)
				for stay, room in come:
					real(stay, room=room)
				sheet = api.paid_before(a, "340", "USD")
				self.assertEqual((sheet["paid"], sheet["earlier"]), (f"{300 + later}.00", "300.00"))
				with patch.object(frappe, "in_test", False):  # en las pruebas, Frappe no guarda el registro de cambios
					self.assertEqual(self.answers(a, 340, "earlier")["paid_before"], "300.00")
				self.at(d(2), *self.CLOCK)
				self.asked(a)
				for row in checkout_context(a)["refunds"]:  # lo que pagó de más en el mostrador
					hotel.refund_folio_payment(row["folio"], row["amount"], row["mode"], "UT")
				self.leaves(a)
				self.assertEqual(self.asked(b), 0)
				frappe.db.rollback(save_point="ut_casual")

	def test_after_a_wrong_answer_the_sheet_still_offers_only_what_was_there_before(self):  # HR-521
		"""Cuesta 253, seña de 100. 160 con los 100 dentro, contestado «No»; se cobran 20 y sube a 200, también mal («Sí», 120). La
		hoja ofrece los 100 de antes las dos veces, sin proponerlos, y con ellos no se debe ni sobra nada."""
		from kamra import api as hotel

		a, b = self.rooms(link=100, nights=1, day=1)
		self.pays(b, 33)
		self.answers(a, 160, "No")
		hotel.add_folio_payment(self.bill, "Cash", 20)
		sheet = api.paid_before(a, "200", "USD")
		self.assertEqual((sheet["paid"], sheet["earlier"]), ("120.00", "100.00"))
		self.assertNotEqual(sheet["includes"], "earlier")
		with patch.object(frappe, "in_test", False):  # en las pruebas, Frappe no guarda el registro de cambios
			self.answers(a, 200, "Sí")
		sheet = api.paid_before(a, "200", "USD")
		self.assertEqual((sheet["paid"], sheet["earlier"], sheet["includes"]), ("120.00", "100.00", "Sí"))
		self.answers(a, 200, "earlier")
		self.assertIsNone(api.paid_before(a, "200", "USD")["earlier"])
		self.leaves(b)
		self.assertEqual((self.asked(a), self.left(a)), (0, []))
		self.leaves(a)

	def test_what_is_collected_with_a_sheet_that_showed_nothing_is_not_inside(self):  # HR-515b
		"""Cuesta 253. Con la hoja de B abierta sin nada cobrado, entran 20 por ella en el mostrador: sus 233 son aparte."""
		from kamra import api as hotel
		from kamra.folio import open_folio

		a, b = self.rooms(nights=1, day=1)
		self.answers(b, 233, while_open=lambda: hotel.add_folio_payment(
			open_folio(frappe.get_doc("Reservation", b)), "Cash", 20))
		self.assertEqual(api.paid_before(b, "233", "USD")["includes"], "No")  # y al reabrirla dice lo mismo
		self.leaves(b)
		self.leaves(a)

	def test_a_room_without_a_movement_is_asked_only_for_what_the_group_lacks(self):  # HR-515b
		"""Cuesta 253 y A pagó 243 por las dos: B, sin movimiento y con 33 de extras, sale con los 10 que faltan."""
		from kamra import api as hotel
		from kamra.folio import open_folio

		a, b = self.rooms(nights=1, day=1)
		self.pays(a, 243)
		self.assertEqual(self.asked(b), 10)
		hotel.add_folio_payment(open_folio(frappe.get_doc("Reservation", b)), "Cash", 10)
		self.leaves(b)
		self.leaves(a)

	def test_what_is_left_counts_the_answer(self):
		"""Tres noches y se quedan una, que con el extra cuesta 253: la seña de 100 dentro de los 330 o aparte."""
		from kamra import api as hotel

		for says, left in (("Sí", "US$110,00"), ("No", "US$210,00")):
			with self.subTest(says=says):
				frappe.db.savepoint("ut_sobra")
				a, b = self.rooms(link=100, nights=3, day=1)
				self.pays(b, 33)
				self.pays(a, 330, says=says)
				self.shortens(b)
				hotel.check_out(b)
				self.shortens(a)
				self.assertEqual((self.left(a), self.refund(a)), ([left], 0))
				frappe.db.rollback(save_point="ut_sobra")

	# --- el descuento de la hoja, hasta lo que la hoja pide (HR-517) -----------------------------------------------------

	def test_the_discount_before_collecting_reaches_what_the_sheet_asks_for_and_no_more(self):
		from kamra import api as hotel
		from kamra.tests.test_credit_control import set_setting

		set_setting(PROP, "early_departure_fee", "All Nights")
		a, b = self.rooms(link=400, extra=0, day=0)  # la segunda noche de las dos, sin cargar: 220 cargados y 400 pagados
		self.leaves(a)
		self.assertEqual(self.asked(b), 40)
		give = lambda amount, **more: hotel.post_discount(self.bill, amount, kind="Amount", reason="UT", **more)
		self.assertEqual(give(100, preview=1)["total"], 36.36)  # y su IVA: 40
		with patch("kamra.authz.verify_supervisor", return_value="Administrator"):  # la aprobación de siempre, con su PIN
			give(10)
			self.assertEqual(self.asked(b), 29)
			give(100)
		self.assertEqual(self.asked(b), 0)
		with self.assertRaisesRegex(frappe.ValidationError, "no open balance"):
			give(1)
		hotel.check_out(b)
		self.assertEqual(self.balance(self.bill), 0)

	# --- (10) guardar el de quien ya salió, si choca con otra petición (HR-508b) ---------------------------------------------

	def test_a_movement_whose_settling_clashes_is_saved_whole_or_not_at_all(self):  # HR-508b, HR-518b y HR-521
		"""Las dos ya salieron. Seña de 100 y 220 «No», que pagaron los 320 del grupo; eran «Sí». Con dos choques, se repite y quedan
		quitados los 100; con tres, o si agota la espera (1205), no se guarda nada, se dice y queda una línea en el registro de
		errores, sin el huésped (HR-521b). Igual al subir el monto."""
		from kamra import api as hotel

		a, b = self.rooms(link=100)
		mov = self.pays(a, 220, says="No")
		self.leaves(a)
		self.pays(b, 33)
		hotel.add_folio_payment(self.bill, "Cash", self.asked(b))
		self.leaves(b)
		clash, late = frappe.QueryDeadlockError("UT 1020"), frappe.QueryTimeoutError("UT 1205")
		undo, real = frappe.db.rollback, saldo.pay_late
		lines = {"method": "kamra_uy: movimiento de Caja Mayor sin guardar", "error": ("like", f"%{a}%")}
		self.addCleanup(frappe.db.delete, "Error Log", lines)  # su tabla no se deshace
		for tries, saved in (([clash, clash, real], True), ([clash] * 3, False), ([late], False)):
			with self.subTest(tries=len(tries), saved=saved):
				frappe.db.savepoint("ut_choque")
				# deshace hasta aquí: entero se llevaría también el grupo, que no está confirmado
				with patch.object(frappe.db, "rollback", lambda *, save_point=None, **_k: undo(save_point=save_point or "ut_choque")), \
						patch("kamra.lost_race._is_the_request", return_value=True), patch.object(
						saldo, "pay_late", side_effect=lambda res, left=iter(tries): self.next_try(next(left), res)) as settles:
					corrects = lambda: api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))  # noqa: E731
					if saved:
						corrects()
					else:
						self.assertRaisesRegex(frappe.ValidationError, "Nothing was saved", corrects)
				self.assertEqual(settles.call_count, len(tries))
				self.assertEqual(frappe.db.get_value("UY Cash Movement", mov["name"], ["includes_paid", "recheck_group"]),
				                 ("Sí" if saved else "No", 0))
				self.assertEqual(self.balance(self.bill), 100 if saved else 0)
				undo(save_point="ut_choque")
				logged = frappe.get_all("Error Log", filters=lines, fields=["error", "metadata"])
				self.assertEqual([(x.error, x.metadata) for x in logged], [] if saved else [
					(f"Reserva {a} · USD 220.0 · {mov['name']} · lo guardaba {frappe.session.user}", None)])
				frappe.db.delete("Error Log", lines)

	def test_a_correction_without_the_day_s_rate_is_done_by_the_next_check_out_sheet(self):  # HR-517
		"""Seña de 100 y 8800 pesos (220) «No», que pagaron los 320 de la cuenta del grupo; eran «Sí», y al corregirlo no hay
		cotización. Los 100 de más los quita la hoja de salida de la B, una vez."""
		from kamra_uy.fiscal import fx

		a, b = self.rooms(link=100)
		with patch.object(fx, "quote", return_value=("40", None)):
			mov = self.pays(a, 8800, currency="UYU", says="No")
			self.leaves(a)
			self.pays(b, 33)
		with patch.object(fx, "quote", side_effect=fx.FxPendingError("UT")):
			api.save_movement(json.dumps({"name": mov["name"], "includes_paid": "Sí"}))
		self.assertEqual(sum(amount for _bill, amount in self.lines()), 220)
		with patch.object(fx, "quote", return_value=("40", None)):
			self.assertEqual([self.asked(b), self.asked(b)], [220, 220])
		self.assertEqual(sum(amount for _bill, amount in self.lines()), 153)

	@staticmethod
	def next_try(one, res):
		if isinstance(one, Exception):
			raise one
		return one(res)

	# --- (11) la última, con su propio movimiento: lo suyo, y del grupo solo lo que alcance (HR-510) ----------------------------

	def raises(self, stay: str, amount: float) -> None:
		"""Recepción sube el monto del movimiento de esta habitación."""
		name = frappe.db.get_value("UY Cash Movement", {"reservation": stay}, "name")
		frappe.set_user(DESK_USER)
		try:
			api.save_movement(json.dumps({"name": name, "amount": f"{amount:.2f}"}))
		finally:
			frappe.set_user("Administrator")

	def test_the_last_one_is_asked_for_what_the_group_lacks(self):
		"""(lo de A, lo de B, lo que se le pide a B): hasta 1 dólar no se pide."""
		for paid_a, paid_b, left in ((220, 33, 220), (400, 33, 40), (440, 33, 0), (220, 253, 0), (220, 252.5, 0),
		                             (220, 251.9, 1.1)):
			with self.subTest(a=paid_a, b=paid_b):
				frappe.db.savepoint("ut_ultima")
				a, b = self.rooms()
				self.pays(a, paid_a)
				self.pays(b, paid_b)
				self.leaves(a)
				self.assertEqual(self.asked(b), left)
				self.assertEqual(self.asked(b), left)  # abrir otra vez la salida no gasta nada dos veces
				self.assertEqual(api._reference_amounts(b, PROP).get("group_owes"), f"{left:.2f}" if left else None)
				frappe.db.rollback(save_point="ut_ultima")

	def test_the_last_one_leaves_once_its_movement_is_raised(self):
		a, b = self.rooms()
		self.pays(a, 400)
		self.pays(b, 33)
		self.leaves(a)
		self.assertEqual(self.asked(b), 40)
		self.raises(b, 73)
		self.leaves(b)
		self.assertEqual(sorted(self.lines()), [(False, 33), (True, 40), (True, 400)])

	def test_of_four_rooms_the_last_one_is_asked_for_the_two_nobody_paid(self):
		a, b, c, last = self.rooms(count=4)
		self.pays(a, 220)
		self.pays(b, 253)
		for stay in (a, c, last):
			self.leaves(stay)
		self.assertEqual(self.asked(b), 440)

	def test_the_last_one_in_pesos(self):
		"""(el cambio del BCU, lo de A, lo de B, lo que se le pide a B): cobrado a 40 en el mostrador."""
		for rate, paid_a, paid_b, left in ((40, 8800, 10120, 0), (41, 8800, 10120, 0), (40, 8800, 1320, 220)):
			with self.subTest(rate=rate, b=paid_b), patch("kamra_uy.fiscal.fx.quote", return_value=(str(rate), None)):
				frappe.db.savepoint("ut_pesos")
				a, b = self.rooms()
				self.pays(a, paid_a, currency="UYU")
				self.pays(b, paid_b, currency="UYU")
				self.leaves(a)
				self.assertEqual(self.asked(b), left)
				frappe.db.rollback(save_point="ut_pesos")

	def test_the_fee_of_one_that_did_not_come_is_asked_of_the_last_one(self):
		_a, b = self.rooms(cancelled=0)
		self.pays(b, 253)
		self.assertEqual(self.asked(b), 100)  # la primera noche, sin IVA
		self.raises(b, 353)
		self.leaves(b)

	def test_the_company_s_part_is_not_asked_of_the_last_one(self):
		from kamra.checkout import settlement_position
		from kamra.tests.test_bill_settlement import _corp

		corp = _corp("UT Saldo Ultima", 1, rules=("Laundry",))
		a, b = self.rooms(company=corp)
		self.pays(a, 220)
		self.pays(b, 10)
		self.leaves(a)
		self.assertEqual(self.asked(b), 210)
		self.raises(b, 220)
		self.assertEqual(self.asked(b), 0)
		self.assertEqual(settlement_position(b)["to_city_ledger"], [(self.bill, corp, 33.0)])

	def test_the_last_one_s_invoice_for_a_platform_s_stay_does_not_pay_the_group(self):
		a, b = self.rooms(airbnb=0)
		self.pays(a, 220)  # lo que cobró la plataforma, solo para facturar
		self.pays(b, 33)
		self.leaves(a)
		self.assertEqual(self.asked(b), 220)

	def test_the_last_one_does_not_leave_by_itself_while_the_group_owes(self):
		from kamra.auto_stay import auto_check_out_for_property

		frappe.db.set_value("Property", PROP, "auto_check_out", 1)
		a, b = self.rooms()
		self.pays(a, 220)
		self.pays(b, 33)
		self.leaves(a)
		late = datetime.combine(getdate(d(2)), time(23, 0))
		self.assertEqual(auto_check_out_for_property(PROP, late), [])
		self.assertTrue(frappe.db.exists("Agent Action Log", {
			"action_type": "auto_check_out_skipped", "reference_name": b}))  # recepción lo ve
		self.raises(b, 253)
		self.assertEqual(auto_check_out_for_property(PROP, late), [b])

	# --- quien se va antes de lo previsto (HR-511): noches de 110 ----------------------------------------------------

	def single(self, nights: int, day: int = 0, link: float = 0) -> str:
		"""Una suelta de `nights` noches, alojada y en su día `day`; `link`, lo que pagó por un enlace al reservar."""
		from kamra import api as hotel, payments
		from kamra.folio import open_folio

		self.bill, self.n = None, getattr(self, "n", 0) + 1
		self.at(d(0), *self.CLOCK)
		stay = make_reservation(PROP, self.rt, d(0), d(nights), status="Confirmed", guest=make_guest(
			f"UT Suelta {self.n}", residence_country="Uruguay", uy_document_country="Uruguay", id_type="DNI",
			id_number=f"3011144{self.n}")).name
		if link:
			payments.settle_payment_link(open_folio(frappe.get_doc("Reservation", stay)), f"UT511{self.n}", link,
			                             mode="Payment Link", reference=f"ut511{self.n}")
		hotel.check_in(stay, room=make_room(PROP, self.rt, f"E{self.n}"))
		self.at(d(day), *self.CLOCK)
		return stay

	def shortens(self, stay: str, fee: str = "None") -> None:
		"""Recepción abre el diálogo y acorta la estancia en él."""
		from kamra import api as hotel

		self.asked(stay)
		hotel.early_departure(stay, "UT se va antes", fee)
		self.asked(stay)

	def says(self, stay: str) -> list[str]:
		"""Lo que el diálogo de salida dice de Caja."""
		from kamra.checkout import checkout_context

		return [n["message"] for n in checkout_context(stay)["notices"] if n["code"].startswith("settled_")]

	def goes(self, stay: str) -> list[float]:
		"""El diálogo no pide nada y no apunta las noches; sale, con la cuenta a cero. Lo que Caja apuntó en ella."""
		from kamra import api as hotel

		self.assertEqual(self.asked(stay), 0)
		before = self.lines()
		self.assertEqual(self.asked(stay), 0)  # abrir otra vez y cerrar
		self.assertEqual(self.lines(), before)
		frappe.set_user(DESK_USER)
		try:
			hotel.check_out(stay)
		finally:
			frappe.set_user("Administrator")
		folios = frappe.get_all("Folio", filters={"reservation": stay, "folio_type": "Guest"}, fields=["name", "balance"])
		self.assertEqual([round(float(f.balance), 2) for f in folios], [0] * len(folios))
		return [x.amount for x in frappe.get_all("Folio Payment", filters={
			"parent": ("in", [f.name for f in folios]), "idempotency_key": ("like", "caja:%")}, fields=["amount"])]

	def test_a_paid_night_is_not_asked_again_when_it_leaves_on_the_day_it_came(self):
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			for amount, currency in ((110, "USD"), (4400, "UYU")):
				with self.subTest(currency):
					stay = self.single(1)
					self.pays(stay, amount, currency=currency)
					self.assertEqual(self.asked(stay), 0)
					self.assertEqual(self.balance(guest_folio(stay)), 0)  # la noche, sin publicar y sin saldar
					self.assertEqual([m.split(". ")[0] for m in self.says(stay)],
					                 ["Of what was paid in Caja Mayor, check-out records US$110,00 on the bill."])
					self.assertEqual(self.goes(stay), [110])

	def balance(self, folio: str) -> float:
		return round(float(frappe.db.get_value("Folio", folio, "balance") or 0), 2)

	def test_of_three_paid_nights_the_one_stayed_is_settled_and_the_sheet_says_what_is_left(self):
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			for amount, currency, day, link, left in (
					(330, "USD", 0, 0, "US$220,00"), (330, "USD", 1, 0, "US$220,00"), (110, "USD", 1, 0, None),
					(330, "USD", 2, 0, "US$110,00"), (13200, "UYU", 1, 0, "$8.800,00"), (4500, "UYU", 1, 0, None),
					(330, "USD", 1, 110, "US$220,00"), (220, "USD", 1, 110, "US$220,00")):
				with self.subTest(amount=amount, currency=currency, day=day, link=link):
					stay = self.single(3, day=day, link=link)
					self.pays(stay, amount, currency=currency)
					self.shortens(stay)
					said = [m.split(" more than")[0] for m in self.says(stay) if "more than" in m]
					self.assertEqual(said, [left] if left else [])
					due = 110 * max(day, 1) - link
					self.assertEqual(sum(self.goes(stay)), due)
					self.assertEqual(frappe.db.get_value("UY Cash Movement", {"reservation": stay}, "amount"), amount)

	@contextmanager
	def undone(self):
		"""Deshace lo de un caso, para el siguiente: sus habitaciones quedan libres aunque no salga nadie."""
		frappe.db.savepoint("ut_caso")
		try:
			yield
		finally:
			frappe.db.rollback(save_point="ut_caso")
			frappe.clear_cache()

	def left(self, stay: str) -> list[str]:
		return [m.split(" more than")[0] for m in self.says(stay) if "more than" in m]

	def test_what_is_left_counts_the_deposit_and_the_extras_of_when_it_was_paid(self):
		from kamra import api as hotel

		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			# noches, las que se queda, seña, importe en Caja, moneda; lo que el diálogo pide devolver y lo que dice
			for nights, day, link, amount, currency, back, left in (
					(3, 1, 110, 253, "USD", 0, "US$220,00"), (3, 1, 110, 10120, "UYU", 0, "$8.800,00"),
					(7, 3, 110, 693, "USD", 0, "US$440,00"), (3, 1, 220, 143, "USD", 77, "US$143,00"),
					(3, 1, 110, 363, "USD", 0, "US$220,00"), (3, 1, 110, 220, "USD", 0, "US$187,00")):
				with self.subTest(nights=nights, link=link, amount=amount), self.undone():
					stay = self.single(nights, link=link)
					hotel.post_stay_charge(stay, "Laundry", "UT lavandería", 30)
					self.pays(stay, amount, currency=currency)
					self.at(d(day), *self.CLOCK)
					self.shortens(stay)
					self.assertEqual((self.refund(stay), self.left(stay)), (back, [left]))
					if back:  # devuelta por su cuenta, en Caja sigue sobrando lo mismo
						hotel.refund_folio_payment(guest_folio(stay), back, "Cash", "UT")
						self.asked(stay)
						self.assertEqual((self.refund(stay), self.left(stay)), (0, [left]))

	def test_a_deposit_given_back_before_paying_everything_in_caja_is_not_inside_its_amount(self):
		from kamra import api as hotel

		stay = self.single(3, day=1, link=110)
		hotel.refund_folio_payment(guest_folio(stay), 110, "Cash", "UT")
		self.pays(stay, 330)
		self.shortens(stay)
		self.assertEqual(self.left(stay), ["US$220,00"])

	def test_what_is_left_of_a_group_with_a_deposit_and_an_extra(self):
		for first, back, left in ((1, 0, "US$220,00"), (0, 10, "US$210,00")):
			with self.subTest(first=first), self.undone():
				stays = self.rooms(day=1, link=100)
				self.pays(stays[0], 373)
				self.shortens(stays[first])
				self.goes(stays[first])
				self.shortens(stays[1 - first])
				self.assertEqual((self.asked(stays[1 - first]), self.refund(stays[1 - first]), self.left(stays[1 - first])),
				                 (0, back, [left]))

	def test_the_deposit_a_gone_room_s_bill_still_shows_is_given_back_only_once(self):
		from kamra import api as hotel

		def once() -> list[str]:
			return [m.split("automatically.")[1].strip() for m in self.says(b) if "more than" in m]

		a, b = self.rooms(day=1, link=100)
		self.pays(a, 373)
		self.shortens(a)
		self.goes(a)
		self.shortens(b)
		self.assertEqual((self.refund(b), self.left(b)), (10, ["US$210,00"]))
		self.assertEqual(once(), ["This includes US$100,00 still in credit on the bill of UT Grupo 0: give it back only once."])
		hotel.refund_folio_payment(guest_folio(a), 100, "Cash", "UT")  # devuelta desde allí: ni se cuenta ni se dice
		self.assertEqual((self.refund(b), self.left(b), once()), (10, ["US$110,00"], [""]))

	def test_without_credit_in_a_gone_room_the_sheet_says_the_same(self):
		a, b = self.rooms(day=1)
		self.pays(a, 473)
		self.shortens(b)
		self.goes(b)
		self.shortens(a)
		movement = frappe.db.get_value("UY Cash Movement", {"reservation": a}, "name")
		self.assertEqual([m for m in self.says(a) if "more than" in m], [
			f"US$220,00 more than this stay costs was paid in Caja Mayor {movement}. "
			"It is not given back automatically."])

	def test_the_nights_the_hotel_charges_anyway_are_settled_too(self):
		for fee in ("One Night", "All Nights"):
			with self.subTest(fee):
				stay = self.single(3)
				self.pays(stay, 330)
				self.shortens(stay, fee)
				self.assertEqual(sum(self.goes(stay)), 220 if fee == "One Night" else 330)

	def test_what_is_added_with_the_sheet_open_is_still_asked(self):
		from kamra import api as hotel
		from kamra.checkout import checkout_context

		stay = self.single(1)
		self.pays(stay, 110)
		self.assertEqual(self.asked(stay), 0)
		hotel.post_stay_charge(stay, "Laundry", "UT lavandería", 30)
		self.assertEqual(sum(row["amount"] for row in checkout_context(stay)["collect"]), 33)
		with self.assertRaises(frappe.ValidationError):
			hotel.check_out(stay)

	def test_without_a_movement_the_night_is_asked_as_always(self):
		stay = self.single(1)
		self.assertEqual(self.asked(stay), 110)
		self.assertEqual(self.says(stay), [])

	def refund(self, stay: str) -> float:
		"""Lo que el diálogo pide devolver."""
		from kamra.checkout import checkout_context

		return round(sum(row["amount"] for row in checkout_context(stay)["refunds"]), 2)

	def test_a_group_that_paid_for_both_leaves_early_in_either_order(self):
		a, b = self.rooms(day=1)
		self.pays(a, 473)
		self.shortens(b)
		self.goes(b)
		self.shortens(a)
		self.assertEqual([m.split(" more than")[0] for m in self.says(a) if "more than" in m], ["US$220,00"])
		self.goes(a)
		self.assertEqual(self.balance(self.bill), 0)

	def test_when_the_main_room_leaves_first_what_is_over_is_in_the_group_s_bill(self):
		a, b = self.rooms(day=1)
		self.pays(a, 473)
		self.shortens(a)
		self.goes(a)  # con su noche de menos: paga la suya y las dos de B
		self.assertEqual(self.lines(), [(True, 330)])
		self.shortens(b)
		self.assertEqual((self.asked(b), self.refund(b)), (0, 110))  # su extra no se vuelve a pedir

	def test_one_night_group_paid_by_the_main_room_leaves_the_same_day(self):
		a, b = self.rooms(day=0, nights=1)
		self.pays(a, 253)
		self.goes(b)
		self.goes(a)
		self.assertEqual(self.balance(self.bill), 0)

	def test_one_night_group_where_the_main_room_leaves_first(self):
		a, b = self.rooms(day=0, nights=1)
		self.pays(a, 220)
		self.goes(a)
		self.assertEqual(self.asked(b), 33)

	def test_a_paid_group_that_leaves_on_the_day_it_came_is_not_asked_twice(self):
		"""(lo que se pagó, las habitaciones y en qué orden salen; lo que se le pide a la última): lo mismo que con la salida
		prevista para hoy. HR-511c: el dinero que espera la noche de la última no es dinero a devolver."""
		for paid, currency, kw, order, left in (
				((220, 33), "USD", {}, (0, 1), 0), ((220, 33), "USD", {}, (1, 0), 0),
				((8800, 1320), "UYU", {}, (0, 1), 0), ((220, 0), "USD", {}, (0, 1), 33),
				((120, 33), "USD", {"link": 100}, (0, 1), 0), ((120, 33), "USD", {"link": 100}, (1, 0), 0),
				((220, 33), "USD", {"link": 100}, (0, 1), 0), ((330, 33), "USD", {"count": 3}, (0, 2, 1), 0),
				((220, 133), "USD", {"count": 3, "cancelled": 2}, (0, 1), 0)):
			for day in (0, 1):  # el día que llegó; el previsto
				with self.subTest(paid=paid, order=order, day=day, **kw), self.undone(), \
						patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
					stays = self.rooms(day=day, nights=1, **kw)
					for stay, amount in zip(stays, paid, strict=False):
						if amount:
							self.pays(stay, amount, currency=currency)
					*first, last = (stays[i] for i in order)
					for stay in first:
						self.leaves(stay)
					self.assertEqual((self.asked(last), self.refund(last)), (left, 0))
					self.assertEqual(self.asked(last), left)  # abrir otra vez no cambia nada
					if not left:
						self.leaves(last)
						self.assertEqual(self.balance(self.bill), 0)

	def test_the_extras_paid_by_a_room_whose_deposit_paid_the_group_are_new_money(self):
		"""HR-511d: B pagó una seña y, en Caja, solo su extra, y sale primero. A la principal se le pide lo que falte de
		verdad; si se cobra en la hoja, sale sin abrirla otra vez."""
		from kamra import api as hotel

		for paid, nights, day, left in ((340, 2, 2, 0), (440, 2, 2, 0), (220, 2, 2, 120), (120, 1, 0, 0), (220, 1, 0, 0),
		                                (100, 1, 0, 20), (60, 1, 0, 60), (120, 1, 1, 0), (100, 1, 1, 20)):
			with self.subTest(paid=paid, nights=nights, day=day), self.undone():
				a, b = self.rooms(day=day, nights=nights, link_b=100)
				self.pays(a, paid)
				self.pays(b, 33)
				self.leaves(b)
				self.assertEqual((self.asked(a), self.refund(a)), (left, 0))
				if left:
					hotel.add_folio_payment(self.bill, "Cash", left)
				hotel.check_out(a)
				self.assertEqual(self.balance(self.bill), 0)

	def test_what_the_group_really_has_over_is_still_given_back_when_it_leaves_early(self):
		from kamra import api as hotel

		for day in (0, 1):
			with self.subTest(day=day), self.undone():
				a, b = self.rooms(day=day, nights=1)
				hotel.add_folio_payment(self.bill, "Cash", 270)  # 50 de más
				self.pays(b, 33)
				self.leaves(a)
				self.assertEqual((self.asked(b), self.refund(b)), (33, 50))

	def test_the_last_one_s_own_movement_pays_the_group_s_bill_only_as_far_as_it_reaches(self):
		a, b = self.rooms(day=0, nights=1)
		self.pays(a, 110)
		self.pays(b, 33)
		self.goes(a)
		self.assertEqual(self.asked(b), 110)
