"""69F: «El grupo debe X» cuenta lo que ya hay para el grupo en Caja Mayor. Con varias alojadas, una paga en Caja por el
grupo y las pantallas seguían diciendo que el grupo debía 600 con 250 ya en Caja, y la salida de la última pedía 350. Dinero:
una prueba, contra la base del banco: en cada caso, la cifra del grupo en la ficha, «Hoy», la habitación, el check-in, el
diálogo de Caja y el recibo es la que pide la salida de la última por la cuenta del grupo, y lo que las fichas piden entre
todas es lo que cobran las salidas (el mismo dinero no paga la cuenta del grupo y además el minibar de otra)."""

from __future__ import annotations

import json
import uuid
from itertools import count, product
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, checkin
from kamra.folio import open_folio, open_group_folio
from kamra.payment_receipt import payment_receipt_recipient
from kamra.rooms import room_detail
from kamra.tests.audit_fixtures import d, make_room
from kamra_uy.caja import api as caja, saldo
from kamra_uy.caja.tests import test_tarjeta_acortada as ta

PHONES = count(1)  # uno por huésped, nunca al azar: con el mismo número, dos de un caso eran la misma persona

PAYS = {"paga todo": "Everything except liquor", "Room only": "Room only", "cuenta": None}  # «cuenta»: sin principal
MINIBAR = 40.0


class TestElGrupoDebe(ta.TestTarjetaAcortada):
	"""Los montajes de `TestTarjetaAcortada`; sus pruebas, en su módulo (abajo se quitan de esta clase)."""

	def group_in_house(self, count: int, pays: str, card: bool, resident: bool) -> list[str]:
		"""`count` habitaciones de 3 noches alojadas, la primera la que paga en Caja: de Booking con tarjeta virtual
		(`card`) o directa. Principal que paga todo o «Room only», o la cuenta del grupo sin principal (con 50 cobrados en
		ella, que es lo que la hace pagar las habitaciones). La segunda, con un minibar."""
		stays = []
		for i in range(count):
			if card and not i:
				x = self.booking(resident=resident, extra_guest=False, sold=True)
				self.platform_sold(x)
			else:
				x = api.create_booking(property=ta.PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
				                       guest_name=f"UT 69F {i}", phone=f"+5989968{next(PHONES) % 10000:04d}", adults=2,
				                       tax_resident="1" if resident else "0", assign_room=0)["reservation"]
				frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
					"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport",
					"id_number": f"UT69F{i}", "id_file": "/private/files/ut.png"})
			stays.append(x)
		group = frappe.get_doc({"doctype": "Group Booking", "property": ta.PROP, "group_name": "UT 69F", "status": "Confirmed",
		                        **({"master_pays": PAYS[pays], "master_reservation": stays[0]} if PAYS[pays] else {})}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for x in stays:
			frappe.db.set_value("Reservation", x, "group_booking", group)
		frappe.local.document_cache = {}
		self.bill = open_group_folio(group)
		if not PAYS[pays]:
			api.add_folio_payment(self.bill, "Cash", 50.0, kind="Payment")
		for x, room in zip(stays, self.rooms, strict=False):
			api.check_in(x, room=room)
		api.post_stay_charge(stays[1], "Minibar", "UT minibar", MINIBAR)
		return stays

	def pays_in_caja(self, x: str, for_group: float, card: str | None, resident: bool, currency: str) -> None:
		"""`for_group` por el grupo en el movimiento de `x`; con tarjeta virtual, además, la tarjeta («Sí») o lo de su
		huésped, con la tarjeta cobrada en Kamra («No»)."""
		mine = 0.0
		if card:
			due = round(channel_payments.card_due(x), 2)
			mine = due if card == "Sí" else round(flt(api.reservation_detail(x)["money"]["due"]) - due, 2)
			if card == "No":
				api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", due, kind="Payment",
				                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		if (amount := round(max(0.0, mine) + for_group, 2)) < 0.02:
			return
		with patch("kamra_uy.fiscal.fx.quote", return_value=(str(ta.RATE), None)):
			saved = caja.save_movement(json.dumps({
				"reservation": x, "amount": f"{amount * (ta.RATE if currency == 'UYU' else 1):.2f}", "currency": currency,
				"payment_method": "Tarjeta" if card else "Efectivo", "resident": "Sí" if resident else "No",
				**({"virtual_card": card} if card else {}),
				**({"includes_paid": "No"} if card == "No" else {})}))  # la tarjeta cobrada en Kamra va aparte
		if currency == "UYU":
			self.keep_rate(frappe.db.get_value(saldo.DOCTYPE, saved["name"], ["collection_date", "movement_date"],
			                                   as_dict=True))

	def told(self, stays: list[str], day: int) -> tuple[dict, float]:
		"""({(habitación, pantalla): lo que dice que debe el grupo}, lo que las fichas piden entre todas)."""
		frappe.local.document_cache = {}
		board = api.front_desk_snapshot(ta.PROP, date=str(d(day)))
		hoy = {r["name"]: r for part in ("arrivals", "departures", "in_house") for r in board[part]}
		out, asked, last = {}, 0.0, False
		for x in stays:
			raw = api._stay_balance(x)
			ficha = api.reservation_detail(x)["money"]
			asked += max(0.0, flt(ficha["due"]))
			owes = flt((caja._reference_amounts(x, ta.PROP) or {}).get("group_owes"))
			if flt(raw.get("group_part")) > 0:  # la última de la cuenta del grupo: va en su saldo; lo dice aparte Caja
				out[x, "caja"], last = owes, True
			elif flt(raw.get("group_owes")) > 0:
				out.update({(x, "caja"): owes, (x, "ficha"): flt(ficha.get("group_owes")),
				            (x, "hoy"): flt(hoy[x]["group_owes"]),
				            (x, "habitación"): flt(room_detail(frappe.db.get_value("Reservation", x, "room"))["stay"]["group_owes"]),
				            (x, "check-in"): flt(checkin._billing(frappe.get_doc("Reservation", x))["group_owes"])})
				if flt(raw["paid"]) > 0.01 and flt(raw["due"]) <= 0.01:  # el recibo: solo sin nada del grupo por pagar
					blocked = payment_receipt_recipient(x)["reason"] == "Available once the booking is paid in full."
					self.assertEqual(blocked, out[x, "ficha"] > 0.01, "recibo")
		self.assertTrue(out)
		return out, round(asked + (0.0 if last else max(out.values())), 2)

	def leave_all(self, stays: list[str]) -> tuple[float, float]:
		"""Salen en este orden, pagando cada una lo que su salida pide: (lo de la cuenta del grupo, todo)."""
		of_group = every = 0.0
		for x in stays:
			for y in self.leaving(x, 3)["collect"]:
				every += y["amount"]
				of_group += y["amount"] if y.get("folio") == self.bill else 0.0
			self.pays_and_leaves(x, 3)
		return round(of_group, 2), round(every, 2)

	def test_what_the_group_owes_counts_what_is_in_caja_as_the_last_check_out(self):
		self.rooms = [make_room(ta.PROP, self.rt, f"GD{i}") for i in range(3)]
		seen = set()
		for i, (pays, paid, card) in enumerate(product(PAYS, ("nada", "parte", "todo", "de más"), (None, "Sí", "No"))):
			for half in (0, 1):  # las otras cuatro, repartidas: cada una, con sus dos valores en cada caso
				k = i + i // 3 + i // 12
				count, resident, currency = 2 + (k + half) % 2, (k // 2 + half) % 2 == 0, ("USD", "UYU")[(i + half) % 2]
				payer_last, day = (k // 2) % 2 == half, (1, 3)[(k + half) % 2]
				if card and pays == "cuenta" and count == 2:
					count = 3
				with self.subTest(pays=pays, paid=paid, card=card, count=count, resident=resident, currency=currency,
				                  payer_last=payer_last, day=day):
					frappe.db.savepoint("ut_69f")
					try:
						stays = self.group_in_house(count, pays, bool(card), resident)
						lacks = max(flt(m.get("group_owes") or m.get("group_part")) for m in map(api._stay_balance, stays))
						self.assertGreater(lacks, 200)
						more = {"nada": 0.0, "parte": round(lacks * 0.4, 2), "todo": lacks, "de más": lacks + 70}[paid]
						self.pays_in_caja(stays[0], more, card, resident, currency)
						self.day(day)
						said, asked = self.told(stays, day)
						of_group, every = self.leave_all([*stays[1:], stays[0]] if payer_last else stays)
						print("69F", pays, paid, card, count, resident, currency, payer_last, day, "falta", lacks,
						      "pantallas", sorted(set(said.values())), asked, "salida", of_group, every)
						seen.add((paid, card, of_group > 0))
						self.assertEqual({k: v for k, v in said.items() if abs(v - of_group) > 0.02}, {}, f"la salida: {of_group}")
						if currency == "USD" or of_group:  # en pesos, un minibar que cabe en el margen del cambio lo pide la
							# salida y la ficha no lo dice, ya antes y también sin cuenta de grupo: no es de aquí
							self.assertAlmostEqual(asked, every, delta=0.03)
					finally:
						frappe.db.rollback(save_point="ut_69f")
						frappe.local.document_cache = {}
						self.forget_rates()
						self.day(0)
		self.assertIn(("todo", None, False), seen)
		self.assertIn(("parte", "Sí", True), seen)


for _name in [n for n in dir(ta.TestTarjetaAcortada) if n.startswith("test_")]:
	setattr(TestElGrupoDebe, _name, None)  # las heredadas corren en su módulo
