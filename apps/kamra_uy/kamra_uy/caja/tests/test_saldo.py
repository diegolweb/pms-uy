"""Caja Mayor salda lo pendiente del folio (HR-490; kickoff D-SC-2 B), contra la base del banco. Dinero: una prueba por
comportamiento. (1) alojada con 120 pendientes y 80 ya cobrados por Mercado Pago → una línea Other de 120 y el libro Guest
con su crédito, y la forma de las dos funciones privadas de Kamra que usa; (2) dos llamadas → una línea; (3) un cargo
nuevo tras saldar → otra línea con `:2`; (4) con `refund_due` → nada; (5) lo del city ledger de una empresa → no se salda;
(6) antes de la llegada → nada, y una No Show salda su penalidad al guardar el movimiento; (7) ni recibo ni correo;
(8) sin movimiento → nada; (9) el día de la salida, la última noche sin publicar se publica y se salda, y el freno pasa;
(10) R2-4, con `auto_check_out = 1`: con movimiento, el check-out automático salda y la saca; sin él, como siempre (se
queda alojada, para recepción). `TestSaldoGroup` (HR-508): lo que una habitación paga por las demás de su grupo."""

from __future__ import annotations

import inspect
import json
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
		body = {"reservation": res.name, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta",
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
	          link_b: float = 0, airbnb: int | None = None, main: bool = True) -> tuple[str, str]:
		"""(A, B), alojadas dos noches y en el día de la salida; `link` y `link_b`, la seña que A o B pagó por un enlace;
		`airbnb`, la que cobra entera una plataforma (0 = A, 1 = B); sin `main`, cada una paga
		lo suyo."""
		from kamra import api as hotel, payments
		from kamra.folio import open_folio

		self.at(d(0), *self.CLOCK)
		stays = [make_reservation(PROP, self.rt, d(0), d(2), status="Confirmed", guest=make_guest(
			f"UT Grupo {i}", residence_country="Uruguay", uy_document_country="Uruguay", id_type="DNI",
			id_number=f"3011133{i}")).name for i in range(2)]
		self.group = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP, "group_name": "UT Familia", "status": "Confirmed",
			"company": company, "check_in_date": d(0), "check_out_date": d(2), "master_reservation": stays[0] if main else None,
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
		for i, stay in enumerate(stays):
			hotel.check_in(stay, room=make_room(PROP, self.rt, f"G{i}"))
		if extra:
			hotel.post_stay_charge(stays[1], "Laundry", "UT lavandería", extra)  # con su IVA, 33
		self.at(d(2), *self.CLOCK)
		return stays[0], stays[1]

	def pays(self, stay: str, amount: float, method: str = "Tarjeta", currency: str = "USD") -> dict:
		frappe.set_user(DESK_USER)
		try:
			return api.save_movement(json.dumps({"reservation": stay, "amount": f"{amount:.2f}", "currency": currency,
			                                     "payment_method": method, "resident": "Sí"}))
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
		self.assertEqual((sheet["total"], sheet["group_owes"]), ("0.00", "440.00"))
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
		self.pays(res.name, 275)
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
		self.pays(res.name, 275)  # solo para facturar
		self.leaves(res.name)
		self.leaves(a)
		self.assertEqual(self.asked(b), 440)

	# --- (10) guardar el de quien ya salió, si choca con otra petición (HR-508b) ---------------------------------------------

	def test_saving_the_movement_of_a_gone_room_survives_a_clash(self):
		clash, real = frappe.QueryDeadlockError("UT 1020"), saldo.pay_late
		for tries, after in (([clash, clash, real], [(True, 440)]), ([clash] * 3, [])):
			with self.subTest(clashes=tries.count(clash)):
				frappe.db.savepoint("ut_choque")
				a, b = self.rooms()
				self.leaves(a)
				# sin deshacer de verdad: aquí se llevaría también el grupo, que no está confirmado
				with patch.object(frappe.db, "rollback") as undone, patch.object(
						saldo, "pay_late", side_effect=lambda res, left=iter(tries): self.next_try(next(left), res)):
					saved = self.pays(a, 440)
				self.assertEqual(saved["amount"], "440.00")
				self.assertEqual(undone.call_count, tries.count(clash))
				self.assertEqual(self.lines(), after)
				self.assertEqual(self.asked(b), 33)  # y si no se pudo, lo recoge la salida siguiente
				frappe.db.rollback(save_point="ut_choque")

	@staticmethod
	def next_try(one, res):
		if isinstance(one, Exception):
			raise one
		return one(res)
