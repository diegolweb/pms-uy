"""73D: lo que se debe después de pagar en Caja Mayor. La salida es la verdad: las pantallas dicen lo que ella cobra. Y lo que se le
debe devolver a quien canceló, se sigue diciendo."""

from __future__ import annotations

import json

import frappe
from frappe.utils import flt, now_datetime
from kamra import api, channel_payments
from kamra.tests.audit_fixtures import d

from kamra_uy.caja import rules
from kamra_uy.caja.tests import test_grupo_pantallas_y_salida as grupo

PROP = grupo.PROP


class TestDinero73D(grupo.TestGrupoPantallasYSalida):
	def rooms_of(self, count: int, **group) -> list[str]:
		"""Una suelta o un grupo sin principal (con ella, en `group`), extranjeros, dos noches de 100."""
		at = {"property": PROP, "check_in_date": d(0), "check_out_date": d(2), "guest_name": "UT 73D", "tax_resident": "0"}
		names = [api.create_booking(room_type=self.rt, **at)["reservation"]] if count == 1 else api.create_group_booking(
			group_name="UT 73D", rooms=json.dumps([{"room_type": self.rt, "count": count, "adults": 2}]), **{**at, **group})["created"]
		for name in names:
			self.guest(name, False)
			if frappe.db.get_value("Reservation", name, "status") == "Pending Payment":
				api.confirm_pending_reservation(name)
		return names

	def priced(self, name: str, price: float) -> dict:
		seen = api.stay_prices_preview(name, [{"date": d(1), "price": price}])
		api.set_stay_prices(name, [{"date": d(1), "price": price}], expected_total=seen["new_amount"])
		frappe.local.document_cache = {}
		return seen

	def dues(self, name: str) -> list[float]:
		"""Lo que falta: la ficha, «Hoy» y el enlace."""
		frappe.local.document_cache = {}
		day = api.front_desk_snapshot(PROP, d(self.now))
		row = next(r for g in ("arrivals", "in_house", "departures") for r in day[g] if r["name"] == name)
		return [round(flt(x), 2) for x in (api.reservation_detail(name)["money"]["due"], row["balance_due"],
		                                  api._left_for_a_link(frappe.get_doc("Reservation", name)))]

	def test_a_room_of_a_group_paid_in_caja_is_asked_what_it_owes_since(self):
		for paid, asked in ((200.0, (50.0, 90.0)), (400.0, (50.0, 90.0))):  # lo suyo; lo suyo y lo de la otra
			with self.subTest(paid):
				frappe.db.savepoint("ut_73d")
				a, b = self.rooms_of(2)
				self.in_the_book(a, paid)
				if paid == 200.0:
					self.in_the_book(b, 200.0)
				seen = self.priced(a, 150)
				self.assertEqual((seen["paid"], seen["new_balance"]), (200.0, 50.0) if paid == 200.0 else (250.0, 0.0))
				self.assertEqual([round(x + y, 2) for x, y in zip(self.dues(a), self.dues(b), strict=True)], [asked[0]] * 3)
				self.enter(a, b)
				api.post_stay_charge(a, "Minibar", "UT", 40.0)
				self.until(2)
				self.assertEqual([round(x + y, 2) for x, y in zip(self.dues(a), self.dues(b), strict=True)], [asked[1]] * 3)
				self.assertEqual(self.leaves_paid(a)[0] + self.leaves_paid(b)[0], asked[1])
				frappe.db.rollback(save_point="ut_73d")
				frappe.local.document_cache = {}
				self.day(0)

	def test_the_groups_bill_is_not_paid_with_money_already_given_back(self):
		_g, x, (o,) = self.make(True, 1, grupo.ROOM, False)
		self.in_the_book(x, 104.0, "No")
		api.add_folio_payment(self.bill_of(x), "Card", 200.0, kind="Payment", idempotency_key="virtual-card:ut73d")
		move = frappe.get_doc(rules.DOCTYPE, {"reservation": x})
		move.update({"given_back": 100.0, "given_back_on": now_datetime()})
		move.save(ignore_permissions=True)
		self.enter(x, o)
		self.until(2)
		does = [self.leaves_paid(o), self.leaves_paid(x)]
		self.assertEqual(round(sum(c - v - w for c, v, w in does), 2), 196.0)  # 400 de las dos, 200 de la tarjeta y 4 que quedan

	def test_a_stay_paid_over_and_then_cancelled_still_says_what_goes_back(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		(name,) = self.rooms_of(1)
		self.in_the_book(name, 200.0)
		self.priced(name, 60)
		api.cancel_reservation(name, reason="UT")
		frappe.local.document_cache = {}
		page = api.reservation_detail(name)["money"]
		rows = [r["amount"] for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == name and r["state"] == "refund"]
		self.assertEqual((page["outside"]["over"]["amount"], rows), (40.0, [40.0]))

	def bill_of(self, name: str) -> str:
		from kamra.folio import open_folio

		return open_folio(frappe.get_doc("Reservation", name))


for _name in [n for n in dir(grupo.TestGrupoPantallasYSalida) if n.startswith("test_")]:
	setattr(TestDinero73D, _name, None)  # las suyas ya corren en su módulo
