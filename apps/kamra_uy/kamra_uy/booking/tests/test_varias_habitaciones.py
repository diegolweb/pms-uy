"""HR-524B: la reserva web de varias habitaciones en el hotel (kamra_uy/booking/grupo.py), en bench, con el Mercado Pago de
las pruebas (core como doble, los avisos firmados como los firma core):
- el IVA del residente, UNA declaración para todas: cada habitación con el de sus noches y el desglose del pago, la suma
  de los suyos, que es lo que cobra el enlace (residence.book_rooms);
- el cupón de importe fijo, una vez por reserva: resta su importe una vez, gasta UN uso y, si vence sin pagar, devuelve
  UNO (voucher.on_reservation_update);
- un correo, una copia al hotel y un recibo, de la principal, con la lista, el total y lo pagado de todas
  (notifications/confirmation.py);
- con UNA habitación, el IVA, el cupón y el correo de siempre.
"""

from __future__ import annotations

import email
import json
import uuid
from datetime import date, timedelta
from email import policy
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, getdate, now_datetime, nowdate
from kamra import public_api
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import make_room, make_room_type

from kamra_uy.booking import residence
from kamra_uy.notifications import confirmation, formato, grupo_cambio
from kamra_uy.payments import webhook
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase, event, signed
from kamra_uy.pure import uy_tax

MAIL = "huesped-varias-ut@example.com"
HOTEL_MAIL = "hotel-varias-ut@example.com"


def _enero() -> date:
	"""El próximo 20 de enero que quede por delante: sus 3 noches, de temporada (IVA del 10 % al residente)."""
	today = getdate(nowdate())
	return next(date(y, 1, 20) for y in (today.year, today.year + 1) if date(y, 1, 20) > today + timedelta(days=1))


class Core:
	"""El doble de CoreClient: el enlace de pago del folio y, al soltar una retenida, que no hay pago en curso."""

	def __call__(self, base_url, api_key, *a, **k):
		return self

	def get(self, path):
		return {"status": "pending", "expires_at": None, "pending_payment": None}

	def post(self, path, body, idempotency_key):
		if path.endswith("/cancel"):
			return {"status": "cancelled"}
		return {"link_id": f"link-ut-{uuid.uuid4().hex[:8]}", "url": "http://mp-mock:8080/checkout/v1/redirect?pref_id=1"}


class TestVariasHabitaciones(CobrosCase):
	def setUp(self):
		super().setUp()
		residence.ensure_fields()
		confirmation.ensure_fields()
		frappe.db.set_value("Property", PROP, {
			"booking_engine_enabled": 1, "booking_mode": "Instant", "booking_payment_mode": "Full online",
			"hold_minutes": 30, "advance_percent": 0, "registration_fee": 0, "cleaning_fee": 0, "booking_language": "",
			"minimum_nights": 1, "maximum_nights": 0, "email": HOTEL_MAIL, "rates_include_tax": 0})
		frappe.clear_document_cache("Property", PROP)
		# precios con céntimos: una suma hecha en otro sitio que no sea lo guardado se nota
		self.dbl = make_room_type(PROP, "DBLV", base_price=90.37, base_occupancy=2, adults_capacity=2,
		                          max_total_occupants=2)
		self.trp = make_room_type(PROP, "TRPV", base_price=100.11, base_occupancy=2, adults_capacity=3,
		                          max_total_occupants=3, extra_adult_price=30.07)
		self.apt = make_room_type(PROP, "APTV", base_price=200.13, base_occupancy=2, adults_capacity=5,
		                          max_total_occupants=5, extra_adult_price=20.01)
		for rt, n in ((self.dbl, "VD1"), (self.dbl, "VD2"), (self.trp, "VT1"), (self.apt, "VA1")):
			make_room(PROP, rt, n)
		for rt in (self.dbl, self.trp, self.apt):
			frappe.clear_document_cache("Room Type", rt)
		double = patch("kamra_uy.payments.mercadopago.CoreClient", Core())
		double.start()
		self.addCleanup(double.stop)
		conf = patch.dict(frappe.conf, {"hr_core_base_url": "http://core.example.com"})
		conf.start()
		self.addCleanup(conf.stop)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()
		self.outbox()
		self.ci = _enero()
		self.co = self.ci + timedelta(days=3)

	# --- ayudas ---

	def voucher(self, code: str, kind: str = "Amount", value: float = 50, used: int = 5) -> str:
		return frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": code, "discount_type": kind,
		                       "value": value, "min_nights": 1, "max_uses": 0, "times_used": used}).insert(
			ignore_permissions=True).name

	def used(self, voucher: str) -> int:
		return int(frappe.db.get_value("Discount Voucher", voucher, "times_used") or 0)

	def seen(self, rooms: list[tuple[str, int]]) -> float:
		types = {t["room_type"]: t for t in public_api.search_rooms(
			PROP, str(self.ci), str(self.co), sum(g for _rt, g in rooms))["types"]}
		return round(sum(types[rt]["by_guests"][str(g)]["amount"] for rt, g in rooms), 2)

	def book_rooms(self, rooms: list[tuple[str, int]], resident: str | None = "1", lang: str = "pt", **kw) -> dict:
		frappe.local.form_dict = frappe._dict({"_lang": lang})
		frappe.local.lang = frappe.translate.get_language()  # Frappe la fija al empezar la petición
		try:
			with patch.object(confirmation, "_in_request", return_value=True):
				return residence.book_rooms(
					property=PROP, uy_resident=resident,
					rooms=json.dumps([{"room_type": rt, "guests": g} for rt, g in rooms]),
					check_in_date=str(self.ci), check_out_date=str(self.co), guest_name="UT Familia Varias",
					phone=f"+5989911{uuid.uuid4().int % 10000:04d}", email=MAIL,
					seen_total=kw.pop("seen_total", None) or self.seen(rooms), **kw)
		finally:
			frappe.local.form_dict = frappe._dict()
			frappe.local.lang = "en"

	def book_one(self, room_type: str, guests: int, resident: str = "1", **kw) -> dict:
		frappe.local.form_dict = frappe._dict({"_lang": "pt"})
		frappe.local.lang = frappe.translate.get_language()
		try:
			with patch.object(confirmation, "_in_request", return_value=True):
				return residence.book(property=PROP, uy_resident=resident, room_type=room_type,
				                      check_in_date=str(self.ci), check_out_date=str(self.co), guest_name="UT Una Sola",
				                      phone=f"+5989912{uuid.uuid4().int % 10000:04d}", email=MAIL, adults=guests, **kw)
		finally:
			frappe.local.form_dict = frappe._dict()
			frappe.local.lang = "en"

	def rooms_of(self, out: dict) -> list:
		return [frappe.get_doc("Reservation", n) for n in frappe.get_all(
			"Reservation", filters={"group_booking": out["group_booking"]}, pluck="name", order_by="name asc")]

	def folio(self, reservation: str) -> str:
		return frappe.db.get_value("Folio", {"reservation": reservation, "folio_type": "Guest"}, "name")

	def pay(self, reservation: str, amount: float) -> dict:
		folio = self.folio(reservation)
		body = event("payment.approved", folio, amount=f"{amount:.2f}",
		             link_id=frappe.db.get_value("Folio", folio, "payment_link_id"))
		return webhook.receive(*signed(body))

	def expire(self, names: list[str]) -> None:
		for name in names:
			frappe.db.set_value("Reservation", name, "hold_expires_on", add_to_date(now_datetime(), minutes=-5))
		expire_holds()

	def mails(self, reservation: str) -> list[dict]:
		out = []
		for name in frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": reservation},
		                           pluck="name", order_by="creation asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			html = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/html")
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]),
			            "html": html.split("</head>", 1)[-1]})
		return out

	def hotel_mails(self) -> list:
		return [m for m in frappe.get_all("Email Queue Recipient", filters={"recipient": HOTEL_MAIL}, pluck="parent")]

	# --- 6: el IVA de residente con 3 habitaciones ---

	def test_6_el_iva_de_residente_de_tres_habitaciones_es_la_suma_de_sus_desgloses(self):
		out = self.book_rooms([(self.apt, 2), (self.dbl, 2), (self.trp, 3)])
		rooms = self.rooms_of(out)
		self.assertEqual(len(rooms), 3)
		self.assertEqual({r.uy_declared_residence for r in rooms}, {uy_tax.RESIDENT})
		parts = [residence._room_breakdown(r) for r in rooms]
		self.assertTrue(all(p and p["residence"] == "resident" and p["tax_amount"] > 0 for p in parts), parts)
		for r in rooms:  # el 10 % de cada noche, en cada habitación
			self.assertAlmostEqual(float(r.tax_amount), round(float(r.amount_before_tax) * 0.10, 2), delta=0.02)
		iva = out["uy_iva"]
		for key in ("amount_before_tax", "tax_amount", "amount_after_tax"):
			self.assertEqual(iva[key], round(sum(p[key] for p in parts), 2), key)
		self.assertEqual((iva["iva_pct"], iva["iva_nights"]), (10.0, 3))
		# el desglose es lo que cobra el enlace: el de la principal, por todas
		self.assertEqual(out["amount_after_tax"], iva["amount_after_tax"])
		self.assertEqual(out["advance_due"], iva["amount_after_tax"])
		folio = frappe.get_doc("Folio", self.folio(out["reservation"]))
		self.assertAlmostEqual(float(folio.payment_link_amount), iva["amount_after_tax"], places=2)
		self.assertEqual(residence.booking_status(out["status_token"])["uy_iva"], iva)

	def test_sin_la_residencia_no_reserva_ninguna(self):
		before = frappe.db.count("Reservation", {"property": PROP})
		with self.assertRaises(residence.ResidenceRequiredError):
			self.book_rooms([(self.apt, 2), (self.dbl, 2)], resident=None)
		self.assertEqual(frappe.db.count("Reservation", {"property": PROP}), before)

	# --- 4: el cupón de importe fijo con 3 habitaciones ---

	def test_4_cupon_fijo_de_50_con_tres_habitaciones_resta_50_gasta_un_uso_y_devuelve_uno(self):
		v = self.voucher("FIJO50V")
		rooms_wanted = [(self.apt, 2), (self.dbl, 2), (self.trp, 3)]
		listed = self.seen(rooms_wanted)
		out = self.book_rooms(rooms_wanted, resident="0", voucher_code="FIJO50V", seen_total=listed)
		rooms = self.rooms_of(out)
		self.assertEqual(round(sum(float(r.discount_amount) for r in rooms), 2), 50.0)
		self.assertEqual(out["uy_iva"]["discount_amount"], 50.0)
		self.assertEqual(out["amount_after_tax"], round(listed - 50, 2))  # extranjero: sin IVA
		self.assertEqual(self.used(v), 6)  # un uso, no tres
		self.expire([r.name for r in rooms])
		self.assertEqual({frappe.db.get_value("Reservation", r.name, "status") for r in rooms}, {"Cancelled"})
		self.assertEqual(self.used(v), 5)  # devuelve uno, no tres

	# --- HR-549 (D-3): lo que se paga ahora, habitación por habitación ---

	def test_lo_que_se_paga_ahora_de_cada_habitacion_es_el_de_search_rooms(self):
		"""Con «Full online», el 100 % de cada una (lo de hoy); con una temporada que pide su 50 %, el 50 % de cada una:
		lo que search_rooms dice de cada habitación es lo que book_rooms le pide, y la suma es lo que se cobra."""
		rooms_wanted = [(self.apt, 2), (self.dbl, 2)]
		for pct in (0, 50):
			if pct:
				frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Seña " + frappe.generate_hash(length=6),
				                "start_date": str(self.ci), "end_date": str(self.co), "adjustment_type": "Percent",
				                "adjustment_value": 0, "minimum_nights": 0, "priority": 10,
				                "advance_percent": pct}).insert(ignore_permissions=True)
			types = {t["room_type"]: t for t in public_api.search_rooms(PROP, str(self.ci), str(self.co), 4)["types"]}
			shown = {rt: types[rt]["by_guests"][str(g)] for rt, g in rooms_wanted}
			out = self.book_rooms(rooms_wanted, resident="0")  # extranjero: sin IVA, lo de search_rooms tal cual
			saved = {r.room_type: float(r.advance_due) for r in self.rooms_of(out)}
			self.assertEqual({rt: x["advance_due"] for rt, x in shown.items()}, saved, pct)
			self.assertEqual(out["advance_due"], round(sum(saved.values()), 2))
			total = round(sum(x["amount"] for x in shown.values()), 2)
			if pct:
				self.assertAlmostEqual(out["advance_due"], total / 2, delta=0.011)
			else:
				self.assertEqual(out["advance_due"], total)
			self.expire([r.name for r in self.rooms_of(out)])

	# --- con UNA habitación, lo de hoy ---

	def test_con_una_habitacion_el_iva_el_cupon_y_el_correo_son_los_de_hoy(self):
		v = self.voucher("FIJO50U")
		out = self.book_one(self.trp, 3, voucher_code="FIJO50U")
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertIsNone(res.group_booking)
		self.assertEqual(out["uy_iva"], residence._room_breakdown(res))
		self.assertEqual(out["uy_iva"]["discount_amount"], 50.0)
		self.assertAlmostEqual(float(res.tax_amount), round(float(res.amount_before_tax) * 0.10, 2), delta=0.02)
		self.assertEqual(self.used(v), 6)
		self.pay(res.name, float(res.advance_due))
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")
		mails = [m for m in self.mails(res.name) if MAIL in m["to"]]
		self.assertEqual(len(mails), 1)
		body = mails[0]["html"]
		self.assertIn(">Quarto<", body)
		self.assertNotIn("Quartos", body)
		self.assertIn(formato.importe(float(res.amount_after_tax), "USD", "pt"), body)
		self.assertEqual(confirmation._del_grupo(res, "pt"), {})
		# y la que vence sin pagar devuelve su uso, como siempre
		other = self.book_one(self.dbl, 2, voucher_code="FIJO50U")
		self.assertEqual(self.used(v), 7)
		self.expire([other["reservation"]])
		self.assertEqual(self.used(v), 6)

	# --- el correo, la copia y el recibo: uno, de la principal ---

	def test_un_correo_una_copia_y_un_recibo_de_la_principal_con_la_lista_el_total_y_lo_pagado(self):
		out = self.book_rooms([(self.apt, 5), (self.dbl, 2)])
		rooms = self.rooms_of(out)
		main = out["reservation"]
		others = [r.name for r in rooms if r.name != main]
		self.assertEqual(self.pay(main, out["advance_due"])["status"], "Applied")
		self.assertEqual({frappe.db.get_value("Reservation", r.name, "status") for r in rooms}, {"Confirmed"})
		guest = [m for m in self.mails(main) if MAIL in m["to"]]
		self.assertEqual(len(guest), 1)
		self.assertEqual(sum(len(self.mails(n)) for n in others), 0)  # las demás, ni correo ni copia
		self.assertEqual(len(self.hotel_mails()), 1)
		body = guest[0]["html"]
		total = formato.importe(out["amount_after_tax"], "USD", "pt")
		self.assertIn(">Quartos<", body)
		self.assertIn("1 × ", body)  # noqa: RUF001 (el del texto)
		self.assertIn(", 5 pessoas", body)
		self.assertIn(", 2 pessoas", body)
		self.assertIn(">7<", body)  # todos los huéspedes
		self.assertIn(total.replace("$ ", "$"), body.replace("$&nbsp;", "$").replace("$ ", "$"))
		self.assertIn("Pago", body)
		self.assertEqual(frappe.db.count("UY Receipt", {"reservation": main}), 1)
		self.assertEqual(sum(frappe.db.count("UY Receipt", {"reservation": n}) for n in others), 0)
		from kamra import whatsapp

		self.assertFalse(whatsapp._another_room_of_a_web_booking(frappe.get_doc("Reservation", main)))
		self.assertTrue(all(whatsapp._another_room_of_a_web_booking(frappe.get_doc("Reservation", n)) for n in others))

	# --- HR-524D: recepción cancela o cambia una habitación ---

	def paid_three(self, days: int | None = None) -> tuple[dict, str, dict]:
		"""Apartamento 4 + Doble 2 + Triple 3, pagadas; con la política del hotel (10 días, el 100 %). `days`: cuántos
		faltan para la llegada (por defecto, enero: fuera de la penalidad)."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 10, "cancellation_fee": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		frappe.flags.pop(grupo_cambio._FLAG, None)
		frappe.db.before_commit.reset()
		if days is not None:
			self.ci = getdate(nowdate()) + timedelta(days=days)
			self.co = self.ci + timedelta(days=3)
		out = self.book_rooms([(self.apt, 4), (self.dbl, 2), (self.trp, 3)])
		self.pay(out["reservation"], out["advance_due"])
		by_type = {r.room_type: r for r in self.rooms_of(out)}
		self.assertEqual({r.status for r in by_type.values()}, {"Confirmed"})
		return out, out["reservation"], by_type

	def over(self, out: dict) -> dict:
		from kamra.group_money import in_the_end

		position = in_the_end(out["group_booking"])
		return {(n, f): x for n, f, x in position.over()} if position else {}

	def due(self, names: list[str]) -> dict:
		from kamra.api import _stay_balances

		return {n: (round(m["paid"], 2), round(m["due"], 2)) for n, m in _stay_balances(names).items()}

	def changes_mail(self, reservation: str) -> list[dict]:
		return [m for m in self.mails(reservation) if MAIL in m["to"] and "Alterações" in m["subject"]]

	def commit(self, fn, *args, **kw):
		"""Lo que recepción hace en una petición: la acción y, al confirmarla, lo de `before_commit`."""
		out = fn(*args, **kw)
		frappe.db.before_commit.run()
		return out

	def money(self, value: float) -> str:
		return formato.importe(value, "USD", "pt").replace("$ ", "$")

	def body(self, mail: dict) -> str:
		return mail["html"].replace("$&nbsp;", "$").replace("$ ", "$")

	def test_8_cancelar_una_de_tres_dentro_de_plazo_devuelve_solo_su_parte_un_correo_de_la_principal(self):
		from kamra import api

		out, main, rooms = self.paid_three()
		dbl, trp = rooms[self.dbl], rooms[self.trp]
		paid = float(out["advance_due"])
		self.commit(api.group_cancel, out["group_booking"], reservations=json.dumps([trp.name]))
		# su parte, y nada más, queda por devolver, en la cuenta donde se pagó (la de la principal)
		self.assertEqual(self.over(out), {(main, self.folio(main)): float(trp.amount_after_tax)})
		self.assertEqual(frappe.db.get_value("Reservation", trp.name, "cancellation_fee"), 0)
		self.assertEqual(self.due([main, dbl.name]), {main: (float(rooms[self.apt].amount_after_tax), 0.0),
		                                              dbl.name: (float(dbl.amount_after_tax), 0.0)})
		self.assertEqual(frappe.db.get_value("Group Booking", out["group_booking"], "master_reservation"), main)
		# UN correo al huésped, de la principal: qué se canceló, lo que se le devuelve y lo que queda
		self.assertEqual([m for m in self.mails(trp.name) if MAIL in m["to"]], [])
		mails = self.changes_mail(main)
		self.assertEqual(len(mails), 1)
		body = self.body(mails[0])
		self.assertIn(">Cancelado<", body)
		self.assertIn(", 3 pessoas", body)
		self.assertIn(f">{self.money(float(trp.amount_after_tax))}<", body)  # Vamos devolver
		self.assertIn(f">{self.money(round(paid - float(trp.amount_after_tax), 2))}<", body)  # Novo total
		self.assertIn("Sem custo", body)
		# recepción devuelve su parte desde la cuenta de la principal: la constancia de devolución, por su parte
		folio = self.folio(main)
		row = frappe.get_all("Folio Payment", {"parent": folio, "amount": (">", 0)}, pluck="name")[0]
		api.refund_folio_payment(folio, amount=float(trp.amount_after_tax), payment_row=row, reason="Una habitación")
		self.assertEqual(self.over(out), {})
		self.assertEqual(self.due([main, dbl.name])[dbl.name], (float(dbl.amount_after_tax), 0.0))
		back = frappe.get_all("UY Receipt", {"reservation": main, "kind": "Refund"}, pluck="amount")
		self.assertEqual([float(x) for x in back], [-float(trp.amount_after_tax)])

	def test_8_cancelar_una_de_tres_fuera_de_plazo_cobra_su_penalidad_con_el_pago_del_grupo(self):
		from kamra import api

		out, main, rooms = self.paid_three(days=3)
		dbl, trp = rooms[self.dbl], rooms[self.trp]
		self.commit(api.group_cancel, out["group_booking"], reservations=json.dumps([trp.name]))
		fee = float(frappe.db.get_value("Reservation", trp.name, "cancellation_fee"))
		self.assertEqual(fee, float(trp.amount_after_tax))  # el 100 % de la suya, y solo de la suya
		self.assertEqual(self.over(out), {})  # nada por devolver: su penalidad se pagó con lo del grupo
		self.assertAlmostEqual(float(frappe.db.get_value("Folio", self.folio(trp.name), "balance")), 0, places=2)
		self.assertEqual(self.due([main, dbl.name]), {main: (float(rooms[self.apt].amount_after_tax), 0.0),
		                                              dbl.name: (float(dbl.amount_after_tax), 0.0)})
		mails = self.changes_mail(main)
		self.assertEqual(len(mails), 1)
		body = self.body(mails[0])
		self.assertIn(f">{self.money(fee)}<", body)  # Valor cobrado pelo cancelamento
		self.assertNotIn("Vamos devolver", body)
		self.assertEqual([m for m in self.mails(trp.name) if MAIL in m["to"]], [])

	def test_cancelar_la_principal_dentro_de_plazo_pasa_a_otra_con_el_dinero_de_las_demas(self):
		self.principal_cancelled(days=None)

	def test_cancelar_la_principal_fuera_de_plazo_pasa_a_otra_con_el_dinero_de_las_demas(self):
		self.principal_cancelled(days=3)

	def principal_cancelled(self, days: int | None) -> None:
		from kamra import api

		out, main, rooms = self.paid_three(days=days)
		apt, others = rooms[self.apt], [rooms[self.dbl], rooms[self.trp]]
		self.commit(api.group_cancel, out["group_booking"], reservations=json.dumps([main]))
		new = frappe.db.get_value("Group Booking", out["group_booking"], "master_reservation")
		self.assertIn(new, [r.name for r in others])
		# lo de las demás, en la cuenta del grupo; la cancelada, solo con lo suyo
		bill = frappe.db.get_value("Folio", {"group_booking": out["group_booking"], "folio_type": "Group"},
		                           ["reservation", "payments_total"], as_dict=True)
		self.assertEqual(bill.reservation, new)
		self.assertAlmostEqual(float(bill.payments_total), sum(float(r.amount_after_tax) for r in others), 2)
		self.assertEqual({n: d for n, (_p, d) in self.due([r.name for r in others]).items()},
		                 {r.name: 0.0 for r in others})
		fee = float(frappe.db.get_value("Reservation", main, "cancellation_fee"))
		self.assertEqual(fee, 0 if days is None else float(apt.amount_after_tax))
		back = sum(self.over(out).values())
		self.assertAlmostEqual(back, float(apt.amount_after_tax) - fee, places=2)  # nada dos veces
		# HR-534: lo pagado va con la principal; el enlace del huésped, con su referencia y pagado
		standing = round(sum(float(r.amount_after_tax) for r in others), 2)
		paid = {n: float(frappe.db.get_value("Reservation", n, "advance_paid")) for n in (main, new)}
		self.assertEqual(paid, {main: float(apt.amount_after_tax), new: standing})
		from kamra_uy.booking import residence

		status = residence.booking_status(out["status_token"])
		self.assertEqual((status["reservation"], status["status"]), (main, "Confirmed"))
		self.assertEqual((status["amount_after_tax"], status["advance_paid"], status["balance_at_hotel"]),
		                 (standing, standing, 0.0))
		# un correo, de la nueva principal, con la referencia que el huésped conoce
		mails = self.changes_mail(new)
		self.assertEqual(len(mails), 1)
		self.assertIn(f">{main}<", mails[0]["html"])
		self.assertEqual([m for m in self.mails(main) if "Alterações" in m["subject"] or "cancelada" in
		                  m["subject"]], [])
		# la copia al hotel de la cancelada es de ella sola, no de la reserva entera
		from kamra_uy.notifications import cancelada

		subject = cancelada.compose_for_the_hotel(frappe.get_doc("Reservation", main))["subject"]
		self.assertNotIn(" · ", subject)

	def test_intercambiar_la_habitacion_con_otro_huesped_no_escribe_al_grupo(self):
		"""82A: la Doble de una reserva web de varias pasa a la Triple de otro huésped, venga de donde venga, y vuelve.
		Ni un correo a ninguno de los dos, ni un precio."""
		from kamra import api, room_swap

		make_room(PROP, self.trp, "VT2")
		_out, main, rooms = self.paid_three()
		dbl = rooms[self.dbl]
		if not dbl.room:
			dbl.room = frappe.db.get_value("Room", {"property": PROP, "room_type": self.dbl})
			dbl.save(ignore_permissions=True)
		other = api.create_booking(PROP, self.trp, str(self.ci), str(self.co), "UT Otro Huésped")["reservation"]
		trp = frappe.db.get_value("Reservation", other, "room")
		totals = [frappe.db.get_value("Reservation", n, "amount_after_tax") for n in (dbl.name, other)]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", other, "guest"), "email", "ut-otro@example.com")
		before = frappe.db.count("Email Queue")
		for source, channel in (("Manual", None), ("Website", None), ("OTA", "Booking.com"), ("OTA", "Airbnb")):
			with self.subTest(source=source, channel=channel):
				frappe.db.set_value("Reservation", other, {"source": source, "channel": channel})
				self.assertEqual(room_swap.swap_preview(dbl.name, other)["problems"], [])
				frappe.flags.pop(grupo_cambio._FLAG, None)  # la previa y el intercambio son dos peticiones
				self.commit(room_swap.swap_rooms, dbl.name, other, dbl.room, trp)
				self.assertEqual(frappe.db.get_value("Reservation", dbl.name, ["room", "room_type"]), (trp, self.trp))
				self.commit(room_swap.swap_rooms, dbl.name, other, trp, dbl.room)
				self.assertEqual(frappe.db.get_value("Reservation", dbl.name, ["room", "room_type"]), (dbl.room, self.dbl))
				self.assertEqual([frappe.db.get_value("Reservation", n, "amount_after_tax") for n in (dbl.name, other)], totals)
				self.assertEqual(self.changes_mail(main), [])
				self.assertEqual(frappe.db.count("Email Queue"), before)

	def test_cambiar_una_a_mas_noches_pide_la_diferencia_contra_el_pago_del_grupo(self):
		self.dates_changed(1)

	def test_cambiar_una_a_menos_noches_devuelve_la_diferencia_del_pago_del_grupo(self):
		self.dates_changed(-1)

	def dates_changed(self, nights: int) -> None:
		from kamra import api

		sign = nights
		out, main, rooms = self.paid_three()
		trp = rooms[self.trp]
		before = float(trp.amount_after_tax)
		self.commit(api.amend_stay, trp.name, str(trp.check_in_date),
		            str(getdate(trp.check_out_date) + timedelta(days=nights)), confirm_price=1)
		after = float(frappe.db.get_value("Reservation", trp.name, "amount_after_tax"))
		diff = round(after - before, 2)
		self.assertEqual(diff > 0, sign > 0)
		due = self.due([r.name for r in rooms.values()])
		if sign > 0:  # se pide la diferencia, una vez, a la principal
			self.assertEqual(sum(d for _p, d in due.values()), diff)
			self.assertEqual(self.over(out), {})
		else:  # se devuelve la diferencia, desde la cuenta donde se pagó
			self.assertEqual(self.over(out), {(main, self.folio(main)): -diff})
			self.assertEqual(sum(d for _p, d in due.values()), 0)
		mails = self.changes_mail(main)
		self.assertEqual(len(mails), 1)
		body = self.body(mails[0])
		self.assertIn(f">{self.money(abs(diff))}<", body)
		self.assertIn("A pagar no hotel" if sign > 0 else "Vamos devolver", body)
		self.assertIn(">Antes<", body)

	def test_los_correos_dicen_el_total_de_las_fichas_con_lo_que_la_cuenta_cobra_aparte(self):
		# HR-504: con limpieza, reservadas como residentes y declaradas extranjeras en recepción, el total guardado de cada
		# una sigue con el IVA de su limpieza, que la cuenta ya no cobra: los correos decían 8 más que las fichas
		from kamra import api

		frappe.db.set_value("Property", PROP, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", PROP)
		with patch("kamra_uy.pure.turismo.en_alta_temporada", return_value=True):
			frappe.flags.pop(grupo_cambio._FLAG, None)
			frappe.db.before_commit.reset()
			out = self.book_rooms([(self.apt, 4), (self.dbl, 2)], resident="1")
			main, rooms = out["reservation"], [r.name for r in self.rooms_of(out)]
			self.assertEqual(self.pay(main, out["advance_due"])["status"], "Applied")
			self.assertEqual({frappe.db.get_value("Reservation", n, "status") for n in rooms}, {"Confirmed"})
			for name in rooms:
				self.commit(api.declare_residence, name, "0")
			fichas = lambda: round(sum(api._stay_balance(n)["total"] for n in rooms), 2)  # noqa: E731
			stored = round(sum(float(frappe.db.get_value("Reservation", n, "amount_after_tax")) for n in rooms), 2)
			self.assertEqual(round(stored - fichas(), 2), 8.0)
			self.assertEqual(confirmation._del_grupo(frappe.get_doc("Reservation", main), "pt")["total"], fichas())
			other = next(n for n in rooms if n != main)
			self.commit(api.amend_stay, other, str(self.ci), str(self.co + timedelta(days=1)), confirm_price=1)
			[mail] = self.changes_mail(main)
			self.assertIn(f">{self.money(fichas())}<", self.body(mail))

	def test_cancelar_todas_un_solo_aviso_de_cancelacion_con_las_habitaciones(self):
		from kamra import api

		out, main, rooms = self.paid_three()
		self.commit(api.group_cancel, out["group_booking"])
		names = [r.name for r in rooms.values()]
		guest = [m for n in names for m in self.mails(n) if MAIL in m["to"] and "cancelada" in m["subject"]]
		self.assertEqual(len(guest), 1)
		self.assertIn(">Quartos<", guest[0]["html"])
		self.assertIn(f">{main}<", guest[0]["html"])
