"""74A: lo pagado en Caja Mayor. Ninguna devolución ni ninguna deuda se queda sin decir: cancelada, lo que entró menos lo que el
hotel se queda y lo ya devuelto; en un grupo, lo que dirá la última salida; y al cambiar las fechas, lo que falta."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, channel_payments, checkout, night_audit, party_change, payments
from kamra.folio import post_allowance
from kamra.tests.audit_fixtures import d

from kamra_uy.caja import api as caja
from kamra_uy.caja import factura, rules, saldo, venta
from kamra_uy.caja.tests import test_dinero_73a as notas
from kamra_uy.caja.tests import test_dinero_73d as base
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.fiscal import fx
from kamra_uy.payments.tests.fixtures import gateway_settings

PROP = base.PROP


class TestDinero74A(base.TestDinero73D):
	def over(self, name: str) -> tuple[dict, float]:
		"""Lo que sobra en Caja: la ficha y «Por cobrar»."""
		frappe.local.document_cache = {}
		said = (api.reservation_detail(name)["money"].get("outside") or {}).get("over") or {}
		return said, sum(r["amount"] for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == name and r["state"] == "refund")

	def test_paid_in_caja_and_cancelled_for_free_says_all_of_it_until_it_is_given_back(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 0})
		frappe.clear_document_cache("Property", PROP)
		for count in (1, 2):
			with self.subTest(count):
				names = self.rooms_of(count)
				self.in_the_book(names[0], 200.0 * count)
				for name in names[::-1]:  # la que no tiene el dinero, antes: mientras quede otra, lo que sobra es del grupo (D-HR-184)
					api.cancel_reservation(name, reason="UT")
					said, listed = self.over(names[0])
					self.assertEqual((said["amount"], listed), (200.0 * count, 200.0 * count) if name == names[0] else (200.0, 200.0))
				caja.given_back(said["movement"])
				self.assertEqual(self.over(names[0]), ({}, 0))

	def test_what_one_room_lacked_and_another_brought_over_pays_no_night_added_later(self):
		a, b = self.rooms_of(2)
		self.in_the_book(a, 100.0)
		self.in_the_book(b, 300.0)
		self.assertEqual(self.dues(a) + self.dues(b), [0.0] * 6)
		api.amend_stay(a, d(0), d(3), confirm_price=1)
		self.assertEqual(self.dues(a), [100.0] * 3)
		self.enter(a, b)
		self.until(2)
		asked = self.leaves_paid(b)[0]
		self.until(3)
		self.assertEqual(asked + self.leaves_paid(a)[0], 100.0)

	def test_a_group_paid_in_caja_and_lowered_says_what_its_last_check_out_will(self):
		names = self.rooms_of(2)
		for name in names:
			self.in_the_book(name, 200.0)
		seen = self.priced(names[0], 60)
		self.assertEqual(seen["new_balance"], -40.0)
		said = [self.over(name)[1] for name in names]
		self.assertEqual((sorted(said), sorted(self.dues(names[0])[1:2] + self.dues(names[1])[1:2])), ([0, 40.0], [-40.0, 0.0]))
		self.enter(*names)
		self.until(2)
		first, last = sorted(names, key=lambda n: said[names.index(n)])
		left = lambda name: [x["left"] for x in saldo.before_check_out(name) if x.get("left")]  # noqa: E731
		self.assertEqual(left(first), [])
		self.leaves_paid(first)
		self.assertEqual(left(last), ["US$40,00"])

	def test_what_was_given_back_of_a_room_that_did_not_come_pays_nothing_of_the_others(self):
		"""Dos de 300; la primera, pagada en Caja y facturada, se cancela o no viene y se le devuelve con su nota (74B). La otra paga
		lo que falta al grupo: lo que cuesta menos lo que entró y no se devolvió. Y si sobra, se dice eso y no más."""
		self.can_invoice()
		for tag, fee, ends, other, note, asks, left in (
			("cancelada, todo", "None", "cancela", 0, 300, 300.0, 0),
			("cancelada, 100", "None", "cancela", 0, 100, 100.0, 0),
			("cancelada, todo, y la otra pagada", "None", "cancela", 300, 300, 0.0, 0),
			("no vino, y la nota esa misma noche", "None", "no vino", 0, 300, 300.0, 0),
			# la nota anula la factura y el hotel se queda 100: en Caja hay 100 + 350, y cuestan 100 + 300
			("con cargo, y la otra pagó 50 de más", "First Night", "cancela", 350, 300, 0.0, 50.0)):
			with self.subTest(tag):
				frappe.db.savepoint("ut_74b")
				tf.connector._session.return_value = tf.KeyedCore()  # el número del movimiento vuelve con cada caso
				frappe.db.set_value("Property", PROP, {"free_cancel_days": 30 if fee != "None" else 0, "cancellation_fee": fee, "no_show_charge": fee})
				frappe.clear_document_cache("Property", PROP)
				gone, stays = self.rooms_of(2)
				for name in (gone, stays):
					api.amend_stay(name, d(0), d(3), confirm_price=1)
				self.in_the_book(gone, 300.0)
				if other:
					self.in_the_book(stays, float(other))
				move = frappe.db.get_value(rules.DOCTYPE, {"reservation": gone})
				factura.generate(move, self.buyer)
				if ends == "cancela":
					api.cancel_reservation(gone, reason="UT")
				else:
					night_audit.eod_mark_no_show(gone)
				hand = 200 if left else note  # con cargo, el hotel se queda 100
				factura.credit_note(move, f"{note}.00", "UT", f"{hand}.00")
				self.assertEqual((self.over(stays)[1], self.over(gone)[1]), (left, 0))
				self.assertEqual(self.dues(stays)[:2], [asks, asks or -left])
				self.enter(stays)
				self.until(3)
				self.assertEqual([x["left"] for x in saldo.before_check_out(stays) if x.get("left")], ["US$50,00"] if left else [])
				self.assertEqual(self.leaves_paid(stays), (asks, 0.0, 0.0))
				frappe.db.rollback(save_point="ut_74b")
				frappe.local.document_cache = {}
				self.day(0)

	# --- la nota de crédito dice cuánto se devolvió, y eso es lo único que cuenta (74C, D-HR-199) ---------------------------

	def paid_and_billed(self, count: int, first: float = 300.0, **group) -> tuple[list[str], str]:
		"""`count` de 300 (en grupo, `group`, quién paga), pagadas en Caja (la primera, `first`) y ella facturada: (ellas, su
		movimiento)."""
		self.can_invoice()
		tf.connector._session.return_value = tf.KeyedCore()
		names = self.rooms_of(count, **group)
		for name in names:
			api.amend_stay(name, d(0), d(3), confirm_price=1)
			self.in_the_book(name, first if name == names[0] else 300.0)
		move = frappe.db.get_value(rules.DOCTYPE, {"reservation": names[0]})
		factura.generate(move, self.buyer)
		return names, move

	def asks(self, move: str, amount: str) -> dict:
		"""Lo que pregunta una nota por `amount`, sin hacerla."""
		frappe.db.savepoint("ut_74c_pregunta")
		with self.assertRaises(factura.Unprocessable):
			factura.credit_note(move, amount, "UT")
		frappe.db.rollback(save_point="ut_74c_pregunta")
		frappe.local.document_cache = {}
		return frappe.local.response.pop("credit_ask")

	def noted(self, move: str, amount: str, hand: str, guess: str) -> None:
		"""Una nota por `amount`: propone `guess` y se contesta `hand`."""
		self.assertEqual(self.asks(move, amount)["guess"], guess)
		factura.credit_note(move, amount, "UT", hand)

	def lowered(self, name: str) -> None:
		seen = api.stay_total_preview(name, 242.2)
		api.set_stay_total(name, 242.2, seen_total=seen["current_amount"], reason="UT")

	def all_quiet(self, names: list[str]) -> None:
		"""Ni las pantallas ni las salidas piden ni devuelven nada."""
		self.assertEqual([(self.over(n)[1], self.dues(n)) for n in names], [(0, [0.0] * 3)] * len(names))
		self.enter(*names)
		self.until(3)
		for name in names:
			self.assertEqual([x for x in saldo.before_check_out(name) if x.get("left")], [])
			self.assertEqual(self.leaves_paid(name), (0.0, 0.0, 0.0))

	def test_the_price_lowered_and_given_back_with_its_note_is_over_no_more_in_any_order(self):
		for count in (1, 2):
			for first in ("precio", "nota"):
				with self.subTest(count=count, first=first):
					frappe.db.savepoint("ut_74c")
					names, move = self.paid_and_billed(count)
					if first == "precio":
						self.lowered(names[0])
						self.noted(move, "57.80", "57.80", "57.80")
					else:
						self.noted(move, "57.80", "57.80", "0.00")
						self.assertEqual(self.dues(names[0]), [57.8] * 3)  # devueltos sin bajar el precio, faltan
						self.lowered(names[0])
					self.assertFalse(frappe.db.get_value(rules.DOCTYPE, move, "invoice_mismatch"))
					self.all_quiet(names)
					frappe.db.rollback(save_point="ut_74c")
					frappe.local.document_cache = {}
					self.day(0)

	def test_a_note_that_only_corrects_the_invoice_is_not_money_given_back(self):
		names, move = self.paid_and_billed(1)
		self.noted(move, "50.00", "0", "0.00")
		self.noted(move, "250.00", "0", "0.00")
		self.assertEqual(factura.generate(move, self.buyer)["invoice"]["total"], "300.00")  # antes, 250, y la salida pedía 50
		self.all_quiet(names)

	def test_the_note_made_after_the_last_check_out_leaves_the_groups_bill_at_zero(self):
		names, move = self.paid_and_billed(2, master_index=0, master_pays=base.grupo.ROOM)
		group = frappe.db.get_value("Reservation", names[0], "group_booking")
		self.lowered(names[0])
		self.enter(*names)
		self.until(3)
		self.leaves_paid(names[0])
		self.assertEqual([x["left"] for x in saldo.before_check_out(names[1]) if x.get("left")], ["US$57,80"])
		self.leaves_paid(names[1])
		self.noted(move, "57.80", "57.80", "57.80")
		self.assertEqual({f.balance for f in frappe.get_all("Folio", or_filters={"group_booking": group, "reservation": ("in", names)}, fields=["balance"])}, {0.0})
		self.assertEqual([self.over(n)[1] for n in names], [0, 0])

	def test_what_a_loose_one_brought_over_is_given_back_and_its_check_out_asks_nothing(self):
		names, move = self.paid_and_billed(1, 350.0)
		self.assertEqual(self.asks(move, "80.00")["spare"], "50.00")
		self.noted(move, "50.00", "50.00", "0.00")
		self.all_quiet(names)  # la salida pedía 50

	def test_the_note_says_from_how_much_the_check_out_asks_for_it_again(self):
		def told(amount: str = "50.00"):
			ask = self.asks(move, amount)
			return ask.get("spare"), ask.get("price"), ask.get("price_currency")

		names, move = self.paid_and_billed(1)
		self.assertEqual([told(), told("300.00")], [("0.00", "300.00", "USD")] * 2)
		self.lowered(names[0])
		self.assertEqual(told("300.00"), ("57.80", "242.20", "USD"))
		self.enter(*names)
		self.assertEqual(told(), ("57.80", "242.20", "USD"))
		self.until(3)
		self.leaves_paid(names[0])
		self.assertEqual(told(), (None, None, None))  # hecha la salida ya nadie lo pide

	def test_money_given_back_after_the_last_check_out_leaves_no_group_owing(self):
		for first in (300.0, 350.0):  # con 350, los 50 de la otra se los queda la cuenta en lugar de los devueltos
			with self.subTest(first=first):
				frappe.db.savepoint("ut_74d")
				names, move = self.paid_and_billed(2, first, master_index=0, master_pays=base.grupo.ROOM)
				if first > 300:
					move = frappe.db.get_value(rules.DOCTYPE, {"reservation": names[1]})
					factura.generate(move, self.buyer)
				group = frappe.db.get_value("Reservation", names[0], "group_booking")
				self.enter(*names)
				self.until(3)
				for name in names:
					self.leaves_paid(name)
				factura.credit_note(move, "50.00", "UT", "50.00")
				self.assertEqual({f.balance for f in frappe.get_all("Folio", or_filters={
					"group_booking": group, "reservation": ("in", names)}, fields=["balance"])}, {0.0})
				self.assertEqual([self.over(n)[1] for n in names], [0, 0])
				frappe.db.rollback(save_point="ut_74d")
				frappe.local.document_cache = {}
				self.day(0)

	def test_the_fee_of_one_that_will_not_come_is_part_of_what_the_group_costs(self):
		"""Sin principal, una paga las dos (600) y la otra se cancela o no viene con 100 de cargo: sobran 200, no 300, en las
		pantallas y en la última salida, y el cargo queda pagado."""
		for ends in ("cancela", "no vino"):
			with self.subTest(ends):
				frappe.db.savepoint("ut_74d")
				frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night", "no_show_charge": "First Night"})
				frappe.clear_document_cache("Property", PROP)
				gone, stays = self.rooms_of(2)
				for name in (gone, stays):
					api.amend_stay(name, d(0), d(3), confirm_price=1)
				self.in_the_book(stays, 600.0)
				if ends == "cancela":
					api.cancel_reservation(gone, reason="UT")
				else:
					night_audit.eod_mark_no_show(gone)
				self.assertEqual((self.over(stays)[1], self.over(gone)[1]), (200.0, 0))
				self.assertEqual(api.reservation_detail(gone)["money"]["due"], 0.0)  # antes, su ficha pedía 100
				self.enter(stays)
				self.until(3)
				self.assertEqual([x["left"] for x in saldo.before_check_out(stays) if x.get("left")], ["US$200,00"])
				self.assertEqual(self.leaves_paid(stays), (0.0, 0.0, 0.0))
				frappe.db.rollback(save_point="ut_74d")
				frappe.local.document_cache = {}
				self.day(0)

	def one_with_a_fee(self, paid: float, billed: bool = False) -> tuple[str, str, str]:
		"""Dos de 300, sin principal, `paid` en Caja por la primera (y `billed`, facturados): (la que viene, la otra, el movimiento).
		La otra, al cancelarse, deja 100 de cargo."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		if billed:
			self.can_invoice()
			tf.connector._session.return_value = tf.KeyedCore()
		stays, gone = self.rooms_of(2)
		for name in (stays, gone):
			api.amend_stay(name, d(0), d(3), confirm_price=1)
		self.in_the_book(stays, paid)
		move = frappe.db.get_value(rules.DOCTYPE, {"reservation": stays})
		if billed:
			factura.generate(move, self.buyer)
		return stays, gone, move

	def says(self, stays: str, gone: str) -> tuple[float, float]:
		"""(lo que sobra según la que viene, en la ficha y en «Por cobrar»; lo que se pide de la otra)."""
		said, listed = self.over(stays)
		self.assertEqual(said.get("amount", 0), listed)
		self.assertEqual(self.over(gone), ({}, 0))
		return listed, api.reservation_detail(gone)["money"]["due"]

	def test_the_note_made_after_the_other_was_cancelled_leaves_its_fee_owed(self):
		"""57,80 dados en mano y su nota hecha después: el cargo se pedía por 42,20, pagado con dinero que ya no estaba."""
		for inside in (False, True):
			with self.subTest(inside=inside):
				frappe.db.savepoint("ut_76b")
				stays, gone, move = self.one_with_a_fee(300.0, billed=True)
				api.set_stay_total(stays, 242.2, seen_total=api.stay_total_preview(stays, 242.2)["current_amount"], reason="UT")
				api.cancel_reservation(gone, reason="UT")
				self.assertEqual(self.says(stays, gone), (0, 42.2))
				if inside:
					self.enter(stays)
					self.until(1)
				factura.credit_note(move, "57.80", "UT", "57.80")
				self.assertEqual(self.says(stays, gone), (0, 100.0))
				if not inside:
					self.enter(stays)
				self.until(3)
				self.assertEqual(self.leaves_paid(stays), (0.0, 0.0, 0.0))
				self.assertEqual(self.says(stays, gone), (0, 100.0))
				frappe.db.rollback(save_point="ut_76b")
				frappe.local.document_cache = {}
				self.day(0)

	def test_the_amount_put_right_after_the_other_was_cancelled_leaves_its_fee_owed(self):
		stays, gone, move = self.one_with_a_fee(600.0)
		api.cancel_reservation(gone, reason="UT")

		def put(amount: str) -> tuple[float, float]:
			caja.save_movement(json.dumps({"name": move, "amount": amount}), confirm_mismatch=1)
			return self.says(stays, gone)

		self.assertEqual(self.says(stays, gone), (200.0, 0.0))
		self.assertEqual(put("300.00"), (0, 100.0))
		self.assertEqual(put("400.00"), (0, 0.0))
		self.enter(stays)
		self.until(3)
		self.assertEqual(self.leaves_paid(stays), (0.0, 0.0, 0.0))
		self.assertEqual([put(x)[1] for x in ("300.00", "350.00", "400.00", "500.00")], [100.0, 50.0, 0.0, 0.0])  # y ya fuera, igual

	def test_the_rest_of_the_fee_paid_in_caja_settles_only_that_and_the_other_part_is_asked_again(self):
		"""A la que viene le sobran 60 y la cancelada paga en Caja los 40 que pide su ficha: daban por pagados los 100, y lo que
		después costaba de más la otra, o se le devolvía, no lo pedía nadie."""
		for later in ("precio", "nota"):
			with self.subTest(later):
				frappe.db.savepoint("ut_76b")
				stays, gone, move = self.one_with_a_fee(360.0, billed=later == "nota")
				api.cancel_reservation(gone, reason="UT")
				self.assertEqual(self.says(stays, gone), (0, 40.0))
				self.in_the_book(gone, 40.0)
				self.assertEqual(self.says(stays, gone), (0, 0.0))
				if later == "precio":
					api.set_stay_total(stays, 360.0, seen_total=api.stay_total_preview(stays, 360.0)["current_amount"], reason="UT")
				else:
					factura.credit_note(move, "60.00", "UT", "60.00")
				self.assertEqual(self.says(stays, gone), (0, 60.0))
				self.enter(stays)
				self.until(3)
				self.assertEqual(self.leaves_paid(stays), (0.0, 0.0, 0.0))
				self.assertEqual(self.says(stays, gone), (0, 60.0))  # tras la última salida, igual: en la ficha de la cancelada
				frappe.db.rollback(save_point="ut_76b")
				frappe.local.document_cache = {}
				self.day(0)

	def test_a_fee_let_go_is_over_in_one_place_and_given_back_nobody_pays_it(self):
		stays, gone, move = self.one_with_a_fee(600.0, billed=True)
		api.cancel_reservation(gone, reason="UT")
		bill = frappe.get_doc("Folio", {"reservation": gone})
		self.assertEqual((bill.balance, bill.payments), (100.0, []))  # hasta la última salida, solo se calcula
		frappe.set_user("Administrator")
		api.void_folio_charge(bill.name, bill.charges[0].name, "UT")
		self.assertEqual(self.says(stays, gone), (300.0, 0.0))
		factura.credit_note(move, "300.00", "UT", "300.00")
		self.assertEqual(self.says(stays, gone), (0, 0.0))
		self.enter(stays)
		self.until(3)
		self.assertEqual(self.leaves_paid(stays), (0.0, 0.0, 0.0))

	def test_the_last_check_out_pays_the_fee_and_a_note_or_undoing_it_owes_it_again(self):
		stays, gone, move = self.one_with_a_fee(600.0, billed=True)
		api.cancel_reservation(gone, reason="UT")
		self.assertIsNone(api._left_for_a_link(frappe.get_doc("Reservation", gone)) or None)  # un enlace no lo pide otra vez
		self.enter(stays)
		self.until(3)
		self.leaves_paid(stays)
		bill = frappe.get_doc("Folio", {"reservation": gone})
		self.assertEqual((bill.balance, [p.amount for p in bill.payments]), (0.0, [100.0]))
		frappe.set_user("Administrator")
		frappe.db.savepoint("ut_76b_fuera")
		factura.credit_note(move, "250.00", "UT", "250.00")  # 50 más de lo que sobraba
		self.assertEqual(frappe.db.get_value("Folio", bill.name, "balance"), 50.0)
		frappe.db.rollback(save_point="ut_76b_fuera")
		frappe.local.document_cache = {}
		api.reinstate_checkout(stays, "UT")
		self.assertEqual(frappe.db.get_value("Folio", bill.name, "balance"), 100.0)
		cost = api.reservation_detail(stays)["money"]["total"]  # al deshacerla, Kamra le vuelve a mirar el IVA de sus noches
		self.assertEqual(self.says(stays, gone), (600.0 - cost - 100.0, 0.0))

	def test_one_that_left_a_group_with_another_still_in_says_it_too_and_its_method_changes_nothing(self):
		names, move = self.paid_and_billed(2, master_index=0, master_pays=base.grupo.ROOM)
		self.enter(*names)
		self.until(3)
		self.leaves_paid(names[0])
		self.assertEqual(self.asks(move, "50.00")["spare"], "0.00")  # los pediría la salida de la otra
		self.leaves_paid(names[1])
		self.assertNotIn("spare", self.asks(move, "50.00"))
		factura.credit_note(move, "50.00", "UT", "50.00")
		caja.save_movement(json.dumps({"name": move, "payment_method": "Efectivo"}), confirm_mismatch=1)
		bill = frappe.db.get_value("Folio", {"group_booking": frappe.db.get_value("Reservation", names[0], "group_booking"), "folio_type": "Group"}, "balance")
		self.assertEqual(bill, 0.0)

	def test_110e_a_charge_voided_after_it_left_is_given_back_when_it_was_paid_in_caja(self):
		"""110E: una suelta pagó en Caja la estancia y un cargo de 40, salió y el cargo se anuló: la ficha y «Por cobrar» callaban.
		Dicen 40 hasta devolverlos, también en pesos. Si lo que entró en Caja no llega ni a lo que cuesta, no hay nada que devolver;
		ni unos céntimos de lo pagado en pesos."""
		from kamra.channel_payments import to_collect
		from kamra.folio import post_allowance, void_charge

		def told() -> tuple:
			frappe.local.document_cache = {}
			c = api.reservation_detail(name).get("collection") or {}
			return c.get("refund") or 0.0, [(x["state"], x["amount"]) for x in to_collect(PROP)["rows"] if x["name"] == name]

		for paid, pesos, off, back in ((140, False, 40, 40), (140, True, 40, 40), (60, False, 40, 0), (140, True, 0.5, 0), (140, False, 0.5, 0.5)):
			with self.subTest(paid=paid, pesos=pesos, off=off):
				frappe.db.savepoint("ut_110e")
				name = self.rooms_of(1)[0]
				api.amend_stay(name, d(0), d(1), confirm_price=1)  # una noche: sale en su día
				api.check_in(name, room=frappe.db.get_value("Reservation", name, "room"))
				folio = frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"})
				api.add_folio_charge(folio, "Misc", "UT 110E", 40)
				self.in_the_book(name, paid, pesos=pesos)
				saldo.settle_for_checkout(name)
				api.check_out(name)
				self.assertEqual(told(), (0.0, []))
				if off == 40:
					void_charge(folio, frappe.db.get_value("Folio Charge", {"parent": folio, "description": "UT 110E"}), "UT")
				else:
					post_allowance(folio, off, "UT")
				self.assertEqual(frappe.db.get_value("Folio", folio, "balance"), -off)
				self.assertEqual(told(), (back, [("refund", back)] if back else []))
				if back:
					api.refund_folio_payment(folio, back, "Cash", "UT 110E")
					self.assertEqual(told(), (0.0, []))
				frappe.db.rollback(save_point="ut_110e")

	def paid_by_the_first(self, count: int, billed: bool = False, pesos: bool = False, resident: bool = False) -> tuple[list[str], str]:
		"""Un grupo del canal sin principal, a 200 cada una (220 con el IVA del residente), pagado entero en Caja por la primera."""
		if billed:
			self.can_invoice()
			tf.connector._session.return_value = tf.KeyedCore()
		frappe.db.set_value("Property", PROP, "id_retention", "Store")  # como en Uruguay: sin la foto, deshacer una salida mira otra vez su IVA
		frappe.clear_document_cache("Property", PROP)
		names = self.rooms_of(count, **({"tax_resident": "1"} if resident else {}))
		for name in names:
			frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
			if resident:
				self.guest(name, True)
		self.each = api.reservation_detail(names[0])["money"]["due"]
		self.in_the_book(names[0], count * self.each, pesos=pesos)
		move = frappe.db.get_value(rules.DOCTYPE, {"reservation": names[0]})
		if billed:
			factura.generate(move, self.buyer)
		self.rate_of = 40 if pesos else 1
		return names, move

	def put(self, move: str, amount: float, **more) -> None:
		"""El monto corregido (en dólares) por quien administra, con la respuesta que guarda siempre la hoja."""
		caja.save_movement(json.dumps({"name": move, "amount": f"{amount * self.rate_of:.2f}", "includes_paid": "No", **more}), confirm_mismatch=1)

	def asked(self, *names) -> list[float]:
		"""Lo que se pide de cada una, la misma cifra en la ficha, «Hoy», «Por cobrar» y la hoja de salida (que se prueba y se deshace)."""
		out = []
		for name in names:
			frappe.local.document_cache = {}
			due = max(0.0, api.reservation_detail(name)["money"]["due"])
			status = frappe.db.get_value("Reservation", name, "status")
			if status != "Checked Out":
				self.assertEqual(sum(r["amount"] for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == name and r["state"] != "refund"), due)
			if status == "Checked In":
				self.assertEqual(max(0.0, self.dues(name)[1]), due)
				frappe.db.savepoint("ut_77b_hoja")
				self.assertEqual(self.leaving(name)[1][0], due)
				frappe.db.rollback(save_point="ut_77b_hoja")
				frappe.local.document_cache = {}
			out.append(due)
		return out

	def undone(self, save: str = "ut_77b") -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=save)
		frappe.local.document_cache = {}
		self.day(0)

	def test_the_amount_put_right_after_another_left_paid_with_it_is_asked_of_the_one_that_paid(self):
		"""La primera paga las dos (400) y la otra sale; el monto era 300: faltan 100 y no los pedía nadie. Baja, sube y baja."""
		for case in ({}, {"pesos": True}, {"resident": True}, {"billed": True}):
			with self.subTest(**case):
				frappe.db.savepoint("ut_77b")
				(pays, other), move = self.paid_by_the_first(2, **case)
				self.enter(pays, other)
				self.until(2)
				self.leaves_paid(other)
				total = 2 * self.each
				for less in (100.0, 60.0, 0.0, 150.0):
					self.put(move, total - less)
					self.assertEqual(self.asked(pays, other), [less, 0.0])
				self.assertEqual(self.leaves_paid(pays), (150.0, 0.0, 0.0))
				self.assertEqual(self.asked(pays, other), [0.0, 0.0])
				self.undone()

	def test_the_amount_put_right_after_the_one_that_paid_left_is_asked_of_the_last(self):
		"""Tres pagadas por la primera (600); salen ella y otra, y el monto era 300: la última pide los 200 suyos y los 100 que ese
		dinero pagó de más por las otras. Se apunta al abrir su salida, y si el monto vuelve a subir, no pide nada."""
		for case in ({}, {"pesos": True}, {"resident": True}):
			with self.subTest(**case):
				frappe.db.savepoint("ut_77b")
				(pays, other, last), move = self.paid_by_the_first(3, **case)
				self.enter(pays, other, last)
				self.until(2)
				self.leaves_paid(pays)
				self.leaves_paid(other)
				lines = lambda: frappe.get_all("Folio Payment", {"parent": ("in", frappe.get_all("Folio", {"reservation": last}, pluck="name"))}, pluck="amount")  # noqa: E731, B023
				for amount, asks in ((2 * self.each - 100, self.each + 100), (3 * self.each, 0.0), (2 * self.each - 100, self.each + 100)):
					self.put(move, amount)
					self.assertEqual(self.asked(pays, other, last), [0.0, 0.0, asks])
					self.assertEqual(lines(), [])  # hasta su salida, solo se calcula
				if not case:  # y al ir a cambiarle las fechas: una noche más, 100 más
					self.assertEqual(api.amend_stay_preview(last, d(0), d(3))["new_balance"], self.each + 200)
				frappe.db.savepoint("ut_77b_sube")
				self.leaving(last)  # la hoja abierta: ya apuntado
				self.assertEqual(lines(), [-100.0])
				self.assertEqual(self.asked(last), [self.each + 100])
				self.put(move, 3 * self.each)
				self.assertEqual(self.asked(last), [0.0])
				self.assertEqual(self.leaves_paid(last), (0.0, 0.0, 0.0))
				frappe.db.rollback(save_point="ut_77b_sube")
				frappe.local.document_cache = {}
				self.assertEqual(self.leaves_paid(last), (self.each + 100, 0.0, 0.0))
				self.assertEqual(self.asked(pays, other, last), [0.0] * 3)
				self.undone()

	def test_a_note_and_the_amount_put_right_are_not_taken_off_twice(self):
		for first in ("nota", "monto"):
			with self.subTest(first):
				frappe.db.savepoint("ut_77b")
				(pays, other), move = self.paid_by_the_first(2, billed=True)
				self.enter(pays, other)
				self.until(2)
				self.leaves_paid(other)
				frappe.set_user("Administrator")
				if first == "nota":
					factura.credit_note(move, "100.00", "UT", "100.00")
					self.assertEqual(self.asked(pays), [100.0])
					self.put(move, 300.0)
				else:
					self.put(move, 300.0)
					self.assertEqual(self.asked(pays), [100.0])
					factura.credit_note(move, "100.00", "UT", "0.00")
				self.assertEqual(self.asked(pays), [100.0])
				self.assertEqual(self.leaves_paid(pays), (100.0, 0.0, 0.0))
				self.undone()

	def test_with_a_fee_in_between_each_is_asked_its_own_part(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		(pays, other, gone), move = self.paid_by_the_first(3)
		api.cancel_reservation(gone, reason="UT")
		self.enter(pays, other)
		self.until(2)
		self.leaves_paid(other)
		for amount, asks in ((450.0, [0.0, 50.0]), (300.0, [100.0, 100.0]), (500.0, [0.0, 0.0]), (300.0, [100.0, 100.0])):
			self.put(move, amount)
			self.assertEqual(self.asked(pays, gone), asks)
		self.assertEqual(self.leaves_paid(pays), (100.0, 0.0, 0.0))
		self.assertEqual(self.asked(pays, gone), [0.0, 100.0])

	def test_the_movement_given_to_another_room_or_currency_is_asked_the_same(self):
		(pays, other, last), move = self.paid_by_the_first(3)
		self.enter(pays, other, last)
		self.until(2)
		self.leaves_paid(pays)
		self.leaves_paid(other)
		frappe.set_user("Administrator")
		self.put(move, 500.0)
		self.assertEqual(self.asked(last), [100.0])
		caja.save_movement(json.dumps({"name": move, "reservation": last}), confirm_mismatch=1)  # pasa a la que queda
		self.assertEqual(self.asked(pays, last), [0.0, 100.0])  # antes, 0: el monto pagaba otra vez lo suyo
		self.rate_of = 40
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)), patch("kamra_uy.fiscal.fx.stored_rate", return_value=Decimal(40)):
			self.put(move, 500.0, currency="UYU")
			self.assertEqual(self.asked(last), [100.0])
			self.assertEqual(self.leaves_paid(last), (100.0, 0.0, 0.0))

	def test_with_nobody_left_the_page_of_the_one_that_paid_says_it_and_an_undone_check_out_asks_it(self):
		(pays, other), move = self.paid_by_the_first(2)
		self.enter(pays, other)
		self.until(2)
		self.leaves_paid(other)
		self.leaves_paid(pays)
		frappe.set_user("Administrator")
		self.put(move, 300.0)
		self.assertEqual(self.asked(pays, other), [100.0, 0.0])
		api.reinstate_checkout(other, "UT")
		self.assertEqual(self.asked(pays, other), [0.0, 100.0])
		self.assertEqual(self.leaves_paid(other), (100.0, 0.0, 0.0))
		self.assertEqual(self.asked(pays, other), [0.0, 0.0])

	def test_what_another_movement_left_over_pays_it_first_and_what_kamra_took_since_is_new_money(self):
		(pays, other, more), move = self.paid_by_the_first(3)
		self.put(move, 400.0)
		self.in_the_book(more, 250.0)
		self.enter(pays, other, more)
		self.until(2)
		self.leaves_paid(other)
		self.put(move, 300.0)
		self.assertEqual(self.asked(pays, more), [50.0, 0.0])
		self.assertEqual(self.leaves_paid(pays), (50.0, 0.0, 0.0))
		self.assertEqual(self.asked(pays, more), [0.0, 0.0])
		said = caja.paid_before(pays, "280.00", "USD")  # la hoja propone lo que es: esos 50 no van en el monto
		self.assertEqual((said["paid"], said["includes"]), ("50.00", "No"))
		self.assertEqual(self.leaves_paid(more), (0.0, 0.0, 0.0))

	def test_a_main_room_set_after_the_cancellation_says_what_the_last_check_out_will(self):
		"""La cancelada pedía 100 mientras la principal decía que sobraban 200; con una sola dentro, decía 100."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		(pays, other, gone), move = self.paid_by_the_first(3)
		api.cancel_reservation(gone, reason="UT")
		frappe.set_user("Administrator")
		over = lambda: (sum(self.over(n)[1] for n in (pays, other, gone)), self.asked(gone)[0])  # noqa: E731
		self.assertEqual(over(), (100.0, 0.0))
		api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
		self.assertEqual(over(), (100.0, 0.0))
		self.assertEqual(sum(x["amount"] for x in venta.collected(frappe.get_doc(rules.DOCTYPE, move))), 500.0)
		self.enter(pays, other)
		self.assertEqual(over(), (100.0, 0.0))
		self.until(2)
		self.leaves_paid(other)
		self.assertEqual(over(), (100.0, 0.0))
		self.assertEqual([x["left"] for x in saldo.before_check_out(pays) if x.get("left")], ["US$100,00"])

	def test_with_the_sheet_open_what_another_takes_off_is_asked_before_it_leaves(self):
		"""La hoja de la última, abierta y sin nada que pedir; otra persona baja el monto o devuelve 100 con una nota: salía y nadie los
		cobraba. Con quien pagó fuera, con la que pagó dentro, cada una con lo suyo y con principal."""
		def lowers(move):
			self.put(move, 300.0)

		def notes(move):
			factura.credit_note(move, "100.00", "UT", "100.00")

		for who, main, change in (("fuera", False, lowers), ("fuera", False, notes), ("dentro", False, lowers), ("dentro", False, notes),
		                          ("dentro", True, notes), ("suyo", False, notes)):
			with self.subTest(who=who, main=main, change=change.__name__):
				frappe.db.savepoint("ut_77b")
				# «suyo»: cada una con su movimiento, tres noches
				(pays, other), move = self.paid_and_billed(2) if who == "suyo" else self.paid_by_the_first(2, billed=True)
				last = other if who == "fuera" else pays
				if main:
					frappe.set_user("Administrator")
					api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
				self.enter(pays, other)
				self.until(3 if who == "suyo" else 2)
				self.leaves_paid(pays if last == other else other)
				self.assertEqual(self.leaving(last)[1][0], 0.0)  # la hoja, abierta: nada que cobrar
				frappe.set_user("Administrator")
				frappe.db.savepoint("ut_78c_igual")
				api.check_out(last)  # si nadie toca nada, sale como siempre
				frappe.db.rollback(save_point="ut_78c_igual")
				frappe.local.document_cache = {}
				change(move)
				frappe.local.document_cache = {}
				with self.assertRaises(frappe.ValidationError):
					api.check_out(last)
				frappe.local.document_cache = {}
				self.assertEqual(self.leaves_paid(last)[0], 100.0)
				self.undone()

	def test_with_the_sheet_of_a_loose_one_open_what_a_note_gives_back_is_asked_before_it_leaves(self):
		"""Suelta, con su hoja abierta y saldada: una nota con 100 devueltos en mano, y salía sin que nadie los cobrara. Pagados, sale."""
		for case in ({}, {"pesos": True}):
			with self.subTest(**case):
				frappe.db.savepoint("ut_77b")
				(name,), move = self.paid_by_the_first(1, billed=True, **case)
				per = 40 if case.get("pesos") else 1
				self.enter(name)
				self.until(2)
				self.assertEqual(self.leaving(name)[1][0], 0.0)
				frappe.set_user("Administrator")
				factura.credit_note(move, f"{100 * per:.2f}", "UT", f"{100 * per:.2f}")
				self.assertEqual(self.asked(name), [100.0])
				with self.assertRaisesRegex(frappe.ValidationError, "100.00 is still owed"):
					api.check_out(name)
				frappe.local.document_cache = {}
				self.assertEqual(self.leaves_paid(name)[0], 100.0)
				self.undone()

	def test_with_the_sheet_of_a_loose_one_open_and_nothing_owed_it_leaves_as_ever(self):
		"""Nada cambió, el monto bajó (D-HR-153), la nota solo corrige la factura (D-HR-199), o lo devuelto se deshizo: sale a la primera."""
		def undoes(move):
			factura.credit_note(move, "100.00", "UT", "100.00")
			caja.given_back(move, undo=1)

		for change in (lambda _m: None, lambda m: self.put(m, 150.0), lambda m: factura.credit_note(m, "100.00", "UT", "0"), undoes):
			with self.subTest():
				frappe.db.savepoint("ut_77b")
				(name,), move = self.paid_by_the_first(1, billed=True)
				self.enter(name)
				self.until(2)
				self.assertEqual(self.leaving(name)[1][0], 0.0)
				frappe.set_user("Administrator")
				change(move)
				frappe.local.document_cache = {}
				api.check_out(name)
				self.assertEqual(frappe.db.get_value("Reservation", name, "status"), "Checked Out")
				self.undone()

	def test_a_note_waits_its_turn_and_a_check_out_never_waits_for_its_answer(self):
		"""Una nota toma el turno del hotel, como la salida, antes de leer; y la hoja y la salida no esperan al movimiento, que la
		factura en curso tiene bloqueado hasta que contesta la DGI: con ellas esperaba el hotel entero, hasta 8 segundos (78)."""
		(name,), move = self.paid_by_the_first(1, billed=True)
		self.enter(name)
		self.until(2)
		frappe.set_user("Administrator")
		order = []
		lock, sql = factura._movement_for, frappe.db.sql
		self.patched(frappe.local, "form_dict", frappe._dict(cmd="kamra_uy.caja.factura.credit_note"))
		with patch.object(frappe.local, "request", SimpleNamespace(path="/api/method/x", method="POST", headers={}), create=True), \
				patch("kamra.lost_race.wait_turn", side_effect=lambda p: order.append(p)), \
				patch.object(factura, "_movement_for", side_effect=lambda n, **k: order.append("lee") or lock(n, **k)):
			factura.credit_note(move, "50.00", "UT", "0")
		self.assertEqual(order[:2], [PROP, "lee"])
		asked = []
		with patch.object(frappe.db, "sql", side_effect=lambda q, *a, **k: asked.append(str(q)) or sql(q, *a, **k)):
			saldo.settle_for_checkout(name)
			frappe.local.document_cache = {}
			api.check_out(name)
		self.assertEqual([q for q in asked if rules.DOCTYPE in q and "FOR UPDATE" in q.upper()], [])

	def test_with_the_sheet_open_what_a_note_gives_back_of_the_guest_s_own_with_a_virtual_card_is_asked(self):
		"""Suelta con tarjeta virtual: los 20 de su minibar, en Caja («No») y facturados. Con la hoja abierta, una nota los devuelve."""
		self.can_invoice()
		tf.connector._session.return_value = tf.KeyedCore()
		(name,) = self.rooms_of(1)
		frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card", "channel": "Expedia"})
		self.enter(name)
		self.until(2)
		api.add_folio_payment(self.bill_of(name), "Card", 200, kind="Payment", idempotency_key="virtual-card:ut78")
		api.post_stay_charge(name, "Minibar", "UT", 20.0)
		move = caja.save_movement(json.dumps({"reservation": name, "amount": "20.00", "currency": "USD", "payment_method": "Tarjeta",
		                                      "resident": "No", "virtual_card": "No"}))["name"]
		factura.generate(move, self.buyer)
		self.assertEqual(self.leaving(name)[1][0], 0.0)
		frappe.set_user("Administrator")
		factura.credit_note(move, "20.00", "UT", "20.00")
		self.assertEqual(self.asked(name), [20.0])
		with self.assertRaisesRegex(frappe.ValidationError, "20.00 is still owed"):
			api.check_out(name)
		caja.given_back(move, undo=1)
		frappe.local.document_cache = {}
		api.check_out(name)

	def test_with_no_money_in_caja_the_fee_of_the_cancelled_one_is_asked_once(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		pays, other, gone = self.rooms_of(3)
		for name in (pays, other, gone):
			frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
		api.cancel_reservation(gone, reason="UT")
		frappe.set_user("Administrator")
		api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
		self.assertEqual(self.asked(gone), [100.0])  # por llegar, lo pide ella
		self.enter(pays, other)
		self.until(2)
		self.leaves_paid(other)
		self.assertEqual(self.asked(pays, gone), [500.0, 0.0])
		self.assertEqual(api.reservation_detail(gone)["money"]["group_owes"], 100.0)
		self.assertEqual(self.leaves_paid(pays)[0], 500.0)
		self.assertEqual(self.asked(pays, gone), [0.0, 0.0])

	def test_with_a_virtual_card_beside_them_the_fee_of_the_cancelled_one_is_asked_once(self):
		"""97A: con una de tarjeta virtual al lado, el cargo lo decían la que queda y la cancelada; con ello en Caja, solo la cancelada."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		pays, gone, card = self.rooms_of(3)
		for name in (pays, gone, card):
			frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
		api.cancel_reservation(gone, reason="UT")
		frappe.set_user("Administrator")
		api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
		self.assertEqual(self.asked(gone), [100.0])  # por llegar, lo pide ella
		self.enter(pays, card)
		self.assertEqual(self.asked(pays, gone), [300.0, 0.0])
		self.assertEqual(api.reservation_detail(gone)["money"]["group_owes"], 100.0)
		caja.save_movement(json.dumps({"reservation": pays, "amount": "300.00", "currency": "USD", "payment_method": "Efectivo",
		                               "includes_paid": "No"}))
		self.assertEqual(self.asked(pays, gone), [0.0, 0.0])

	def test_the_answer_put_right_after_it_left_is_asked_of_the_one_still_in(self):
		"""97C: 100 de seña en Kamra y 180 en Caja, y la otra pagada. Con la primera fuera, «No» pasa a «Sí»: faltan 20, y no se pedían."""
		self.rate_of = 1.0
		gone, stays = self.rooms_of(2)
		for name in (gone, stays):
			frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
		self.enter(gone, stays)
		mine = frappe.db.get_value("Folio", {"reservation": gone, "folio_type": "Guest"})
		api.add_folio_payment(mine, "Cash", 100.0, kind="Payment")
		move, _other = (caja.save_movement(json.dumps({"reservation": name, "amount": amount, "currency": "USD", "payment_method": "Efectivo",
		                                               "includes_paid": "No"}))["name"] for name, amount in ((gone, "180.00"), (stays, "200.00")))
		self.until(2)
		self.leaves_paid(gone)
		was = frappe.get_all("Folio Payment", filters={"parent": mine}, fields=["mode", "amount"], order_by="idx")
		self.put(move, 180.0, includes_paid="Sí", paid_before="100.00")
		self.assertEqual(self.asked(stays), [20.0])
		self.put(move, 180.0, includes_paid="No", paid_before="100.00")
		self.assertEqual(self.asked(stays), [0.0])
		self.put(move, 180.0, includes_paid="Sí", paid_before="100.00")
		self.assertEqual(self.leaves_paid(stays)[0], 20.0)
		self.assertEqual(self.asked(gone, stays), [0.0, 0.0])
		self.assertEqual(frappe.get_all("Folio Payment", filters={"parent": mine}, fields=["mode", "amount"], order_by="idx"), was)

	def test_what_lacks_the_first_to_leave_is_paid_by_the_one_still_to_come(self):
		"""97B: 150 y 250 en Caja por dos de 200. La primera se iba antes de llegar la otra y pedía 50; con principal, a la otra le
		sobraban 50 que hacían falta. Faltando 50 de verdad, se piden una vez."""
		self.rate_of = 1.0
		for main, second, lacks in ((False, 250, 0.0), (True, 250, 0.0), (True, 200, 50.0)):
			with self.subTest(main=main, second=second):
				frappe.db.savepoint("ut_97b")
				first, later = self.rooms_of(2)
				if main:
					api.set_group_master(frappe.db.get_value("Reservation", first, "group_booking"), first)
				for name, amount in ((first, 150), (later, second)):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
					caja.save_movement(json.dumps({"reservation": name, "amount": f"{amount}.00", "currency": "USD",
					                               "payment_method": "Efectivo", "includes_paid": "No"}))
				self.enter(first)
				self.until(2)
				self.assertEqual(self.leaves_paid(first)[0], 0.0)
				self.assertEqual((self.asked(later), self.over(later)), ([lacks], ({}, 0)))
				api.cancel_reservation(later, reason="UT", waive_fee=1)
				self.assertEqual(self.over(later)[1], 150.0 + second - 200.0)  # lo que pagó de la primera no vuelve
				frappe.db.rollback(save_point="ut_97b")
				self.day(0)

	def test_the_guest_s_money_beside_virtual_cards_is_told_until_it_is_given_back(self):
		"""97D: dos de tarjeta virtual ya cobradas y 40 del huésped en Caja. «Ya se le devolvió» decía que no quedaba nada y, con las
		dos fuera, nadie decía los 40."""
		self.rate_of = 1.0
		one, two = self.rooms_of(2)
		frappe.db.set_value("Reservation", {"name": ("in", (one, two))}, {"ota_collect": "Virtual card", "channel": "Booking.com"})
		self.enter(one, two)
		for name in (one, two):
			api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}), "Card", 200.0, reference="VC",
			                      idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}{name}", kind="Payment")
		move = caja.save_movement(json.dumps({"reservation": one, "amount": "40.00", "currency": "USD", "payment_method": "Efectivo",
		                                      "includes_paid": "No"}))["name"]

		def told():
			return [(said.get("amount"), said.get("movement"), listed) for said, listed in (self.over(one), self.over(two))]

		def marked():
			frappe.db.savepoint("ut_97d")
			caja.given_back(move)
			self.assertEqual(frappe.db.get_value(rules.DOCTYPE, move, "given_back"), 40.0)
			self.assertEqual(told(), [(None, None, 0)] * 2)
			self.assertRaises(rules.CajaConflict, caja.given_back, move)
			frappe.db.rollback(save_point="ut_97d")

		self.assertEqual(told(), [(None, None, 0), (40.0, move, 40.0)])
		marked()
		self.until(2)
		for name in (one, two):
			self.leaves_paid(name)
		self.assertEqual(told(), [(40.0, move, 40.0), (None, None, 0)])
		marked()

	def paid_in_caja(self, name: str, amount: float, says: str = "No") -> str:
		return caja.save_movement(json.dumps({"reservation": name, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Efectivo",
		                                      "includes_paid": says}))["name"]

	def by_card(self, name: str, extras: float = 0.0) -> str:
		"""Su tarjeta virtual, ya cobrada, y lo que consume su huésped. Su cuenta."""
		folio = frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"})
		api.add_folio_payment(folio, "Card", 200.0, reference="VC", kind="Payment", idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}{name}")
		if extras:
			api.add_folio_charge(folio, "Misc", "UT", extras)
		return folio

	def test_what_the_main_room_left_unpaid_is_told_once_beside_a_virtual_card(self):
		"""97F: con una de tarjeta virtual en casa y la principal ya fuera con 10 sin pagar, los 10 de más de la que llega se devolvían,
		y el cargo de una cancelada lo decían ella y la que llega."""
		self.rate_of = 1.0
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		frappe.copy_doc(frappe.get_doc("Room", self.rooms[0])).update({"room_number": "S9"}).insert(ignore_permissions=True)  # la cuarta
		for cancels, lacks in ((False, 0.0), (True, 100.0)):
			with self.subTest(cancels=cancels):
				frappe.db.savepoint("ut_97f")
				main, later, card, *gone = self.rooms_of(3 + cancels)
				for name in (main, later, card, *gone):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
				api.set_group_master(frappe.db.get_value("Reservation", main, "group_booking"), main)
				for name in (main, card):
					api.check_in(name, room=frappe.db.get_value("Reservation", name, "room"))
				self.by_card(card)
				for name in gone:
					api.cancel_reservation(name, reason="UT")
				self.paid_in_caja(later, 210.0)
				self.paid_in_caja(main, 190.0)
				self.until(2)
				self.leaves_paid(main)
				self.assertEqual(sum(r["amount"] for r in channel_payments.to_collect(PROP)["rows"] if r["name"] in (main, later, card, *gone)), lacks)
				self.assertEqual([self.over(n) for n in (later, card)], [({}, 0)] * 2)
				self.assertEqual(self.asked(later), [lacks])
				frappe.db.rollback(save_point="ut_97f")
				self.day(0)

	def test_a_sale_of_the_platform_recorded_net_pays_and_owes_what_it_should(self):
		"""97F: una del hotel y otra de Airbnb, de 200, que llega neta de sus 40. Con 190 y 170, se pedían otra vez los 10 que la de Airbnb
		trae de más; con todo en uno y una persona más, 350 decía que sobraba, y faltan 50."""
		self.rate_of = 1.0
		frappe.db.set_value("Room Type", self.rt, {"adults_capacity": 3, "max_total_occupants": 3})
		for extra, paid, asks in ((0, (190.0, 170.0), [0.0, 0.0]), (40, (350.0, 0), [10.0, 40.0])):
			with self.subTest(paid):
				frappe.db.savepoint("ut_97f")
				names = self.rooms_of(2)
				frappe.db.set_value("Reservation", names[0], {"ota_collect": "Hotel", "channel": "Booking.com"})
				frappe.db.set_value("Reservation", names[1], {"ota_collect": "OTA", "channel": "Airbnb", "source": "OTA",
				                                                 "commission_amount": 40})
				if extra:
					now = party_change.party_preview(names[1], 3)["current_amount"]
					party_change.change_party(names[1], 3, expected_total=now, extra_amount=extra, expected_extra=0)
				for name, amount in zip(names, paid, strict=True):
					if amount:
						self.paid_in_caja(name, amount)
				self.enter(*names)
				self.assertEqual([self.dues(n)[:2] for n in names], [[x, x] for x in asks])
				self.assertEqual([self.over(n) for n in names], [({}, 0)] * 2)
				self.until(2)
				self.assertEqual([self.leaves_paid(n)[0] for n in names], asks)
				frappe.db.rollback(save_point="ut_97f")
				self.day(0)

	def with_airbnb(self, *collect: str) -> list[str]:
		"""Un grupo de habitaciones de 200: «H», la cobra el hotel; «O», Airbnb, que se queda 40 de comisión (D-HR-231)."""
		self.rate_of = 1.0
		names = self.rooms_of(len(collect))
		for name, who in zip(names, collect, strict=True):
			frappe.db.set_value("Reservation", name, {"ota_collect": "OTA", "channel": "Airbnb", "source": "OTA", "commission_amount": 40}
			                    if who == "O" else {"ota_collect": "Hotel", "channel": "Booking.com"})
		return names

	def paid_with(self, name: str, amount: float, part: float | None, says: str = "No", **more) -> str:
		return caja.save_movement(json.dumps({"reservation": name, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Efectivo",
		                                      "includes_paid": says, "platform_part": None if part is None else f"{part:.2f}", **more}))["name"]

	def told(self, *names) -> tuple[list[float], float]:
		"""(lo que se pide a cada una, igual en la ficha, «Hoy», «Por cobrar» —que nunca dice lo que debe aquí el huésped de una de
		Airbnb— y la salida; lo que sobra, igual en la ficha y en la lista)."""
		over, asks = [self.over(n) for n in names], []
		self.assertEqual(sum(flt(said.get("amount")) for said, _x in over), sum(x for _said, x in over))
		for name in names:
			if frappe.db.get_value("Reservation", name, "ota_collect") != "OTA" or frappe.db.get_value("Reservation", name, "status") != "Checked In":
				asks += self.asked(name)
				continue
			with patch.object(channel_payments, "to_collect", return_value={"rows": [
					{"name": name, "state": "in_house", "amount": max(0.0, api.reservation_detail(name)["money"]["due"])}]}):
				asks += self.asked(name)
		return asks, sum(x for _said, x in over)

	def test_what_the_desk_says_airbnb_paid_is_never_the_guests_whole_or_net_of_its_fee(self):
		"""D-HR-231, reglas 1 a 3: una del hotel y otra de Airbnb, de 200. (lo del hotel; lo de Airbnb y cuánto pagó ella) → lo que se pide y
		lo que sobra. 190 con 160 suyos son 30 del huésped; con 180, 10: calculado, los dos importes se leían igual."""
		for hotel, amount, part, extra, asks, over in (
				(200, 160, 160, 0, 0, 0), (200, 200, 200, 0, 0, 0), (200, 190, 160, 0, 0, 30), (200, 190, 180, 0, 0, 10), (170, 190, 160, 0, 0, 0),
				(200, 230, 230, 0, 0, 0), (200, 200, 200, 50, 50, 0), (200, 200, 160, 50, 10, 0), (0, 400, 200, 0, 0, 0), (0, 360, 200, 0, 40, 0)):
			with self.subTest((hotel, amount, part, extra)):
				frappe.db.savepoint("ut_231")
				pays, theirs = self.with_airbnb("H", "O")
				self.enter(pays, theirs)
				if extra:
					api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": theirs, "folio_type": "Guest"}), "Misc", "UT", extra)
				if hotel:
					self.paid_with(pays, hotel, 0)
				self.paid_with(theirs, amount, part)
				self.assertEqual((lambda x: (sum(x[0]), x[1]))(self.told(pays, theirs)), (asks, over))
				self.until(2)
				self.assertEqual(sum(self.leaves_paid(n)[0] for n in (pays, theirs)), asks)
				frappe.db.rollback(save_point="ut_231")
				self.day(0)

	def test_the_exchange_of_what_airbnb_paid_never_hides_what_the_guest_owes(self):
		"""D-HR-231, en pesos: el margen del cambio es el de la parte del huésped. Corregido de 200 a 190 lo de Airbnb, sus 9,50 de margen
		tapaban los 9 de extras; lo que le falta al huésped y cabe en el margen de lo SUYO (2 de 52) sigue sin pedirse."""
		for extra, first, then, part, pesos, dollars in ((9, 200, 190, None, 9, 9), (52, 252, 250, 200, 0, 2), (52, 252, 245, 200, 7, 7)):
			for currency, rate, asks in (("UYU", 40, pesos), ("USD", 1, dollars)):
				with self.subTest((extra, then, currency)), patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)), \
						patch("kamra_uy.fiscal.fx.stored_rate", return_value=Decimal(40)):
					frappe.db.savepoint("ut_110a")
					pays, theirs = self.with_airbnb("H", "O")
					self.enter(pays, theirs)
					api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": theirs, "folio_type": "Guest"}), "Misc", "UT", extra)
					self.paid_with(pays, 200, 0)
					move = self.paid_with(theirs, first * rate, (part or first) * rate, currency=currency)
					self.assertEqual(self.told(pays, theirs), ([0.0, flt(0 if part else extra)], 0))
					self.rate_of = rate
					self.put(move, then, platform_part=str((part or then) * rate))
					self.assertEqual(self.told(pays, theirs), ([0.0, flt(asks)], 0))
					self.until(2)
					self.assertEqual([self.leaves_paid(n)[0] for n in (pays, theirs)], [0.0, flt(asks)])
					frappe.db.rollback(save_point="ut_110a")
					self.day(0)

	def test_the_invoice_of_airbnbs_net_payment_takes_the_guests_part_too(self):
		"""D-HR-231, regla 7: Airbnb manda 160 de 200 (sin su comisión) y en el mismo importe va dinero del huésped. La factura es la venta
		entera y lo que se queda del huésped: ni sus 50 de extras se pierden, ni los 30 que se le devuelven se quitan de la venta."""
		for amount, extra, invoice in ((160, 0, 200), (210, 50, 250), (190, 0, 200), (180, 50, 220)):
			with self.subTest((amount, extra)):
				frappe.db.savepoint("ut_231h")
				pays, theirs = self.with_airbnb("H", "O")
				self.enter(pays, theirs)
				if extra:
					api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": theirs, "folio_type": "Guest"}), "Misc", "UT", extra)
				self.paid_with(pays, 200, 0)
				doc = frappe.get_doc("UY Cash Movement", self.paid_with(theirs, amount, 160))
				self.assertEqual(sum(p["amount"] for p in venta.collected(doc)), invoice)
				frappe.db.rollback(save_point="ut_231h")
				self.day(0)

	def test_what_airbnb_paid_stays_hers_when_her_room_is_cancelled(self):
		"""D-HR-231, regla 4: 400 en la del hotel, 200 de ellos de Airbnb. Cancelada la suya, no sobra nada."""
		pays, theirs = self.with_airbnb("H", "O")
		self.paid_with(pays, 400, 200)
		self.assertEqual(self.told(pays, theirs), ([0.0, 0.0], 0))
		api.cancel_reservation(theirs, "Guest request", waive_fee=1)
		self.assertEqual(self.told(pays, theirs), ([0.0, 0.0], 0))
		self.enter(pays)
		self.assertEqual(self.told(pays), ([0.0], 0))

	def test_the_fee_of_airbnbs_room_that_does_not_come_is_hers_once_all_is_answered(self):
		"""D-HR-231: 250 en la del hotel, que cuesta 200, y 160 de Airbnb. La suya, cancelada con cargo o no presentada: el cargo lo paga
		Airbnb, no se le pide a nadie y al huésped le vuelven sus 50 enteros. Si luego no se sabe cuánto pagó, como siempre."""
		def balance(name: str) -> float:
			return flt(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}, "balance"))

		for how in ("cancelada", "no presentada", "contestada después"):
			with self.subTest(how):
				frappe.db.savepoint("ut_231f")
				pays, theirs = self.with_airbnb("H", "O")
				self.enter(pays)
				self.paid_with(pays, 250, 0)
				move = self.paid_with(theirs, 160, None if how == "contestada después" else 160, "")
				if how == "no presentada":
					night_audit.eod_mark_no_show(theirs, "UT")
				else:
					api.cancel_reservation(theirs, "Guest request")
				fee = channel_payments._billed(frappe.get_doc("Reservation", theirs))[0]
				self.assertGreater(fee, 0)
				if how == "contestada después":
					self.put(move, 160, platform_part="160")
				self.assertEqual((balance(theirs), api.reservation_detail(theirs)["money"]["due"]), (0, 0))
				self.assertEqual(self.told(pays), ([0.0], 50.0))
				# quitado, corregido o descontado el cargo, la línea de Airbnb va con él: no son 210 «por devolver» al huésped
				folio = frappe.db.get_value("Folio", {"reservation": theirs, "folio_type": "Guest"})
				line = frappe.db.get_value("Folio Charge", {"parent": folio, "auto_posted": 1, "total": (">", 0)})
				for off in (lambda: api.void_folio_charge(folio, line, "UT"), lambda: api.correct_folio_charge(folio, line, "UT", amount=30),
				            lambda: post_allowance(folio, 25, "UT")):
					frappe.db.savepoint("ut_231g")
					off()
					self.assertEqual((balance(theirs), self.told(pays)), (0, ([0.0], 50.0)))
					self.assertFalse(flt((api.reservation_detail(theirs)["collection"] or {}).get("refund")))
					frappe.db.rollback(save_point="ut_231g")
				self.put(move, 160, platform_part="")
				self.assertEqual(sum(flt(p.amount) for p in channel_payments.platform_payment_lines(theirs)), 0)
				self.assertGreater(balance(theirs), 0)
				frappe.db.rollback(save_point="ut_231f")
				self.day(0)

	def test_the_amount_of_airbnbs_room_put_right_after_it_left_is_asked_beside_a_main_room(self):
		"""D-HR-231, regla 8 con principal: la de Airbnb salió con sus 50 de extras pagados (250, 200 de ella) y su monto baja a 210. Los
		40 que ya no están se le piden a la principal, que sigue dentro; no los pedía nadie."""
		main, gone = self.with_airbnb("H", "O")
		api.set_group_master(frappe.db.get_value("Reservation", main, "group_booking"), main)
		self.enter(main, gone)
		api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": gone, "folio_type": "Guest"}), "Misc", "UT", 50.0)
		self.paid_with(main, 200, 0)
		move = self.paid_with(gone, 250, 200)
		self.until(2)
		self.assertEqual(self.leaves_paid(gone), (0.0, 0.0, 0.0))
		self.put(move, 210, platform_part="200")
		self.assertEqual(api.reservation_detail(main)["money"]["due"], 40)
		self.assertEqual(self.leaves_paid(main)[0], 40)

	def beside_airbnb(self, main: str, other: str, pays: str = "Room only") -> list[str]:
		names = self.with_airbnb(main, other)
		group = frappe.db.get_value("Reservation", names[0], "group_booking")
		api.set_group_master(group, names[0])
		frappe.db.set_value("Group Booking", group, "master_pays", pays)
		self.enter(*names)
		return names

	def in_hand(self, name: str, amount: float) -> None:
		api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}), "Cash", amount, kind="Payment")

	def test_what_airbnbs_main_room_pays_for_the_one_that_left_is_not_asked_again_and_given_back(self):
		"""110F: la del hotel, de una noche, pagó 100 en Caja y salió; su monto baja a 50 y los otros 50 se piden a la principal, de Airbnb.
		Pagados, se volvían a pedir y a la vez se ofrecía devolverlos: se le descontaba su noche por venir, que paga Airbnb."""
		main, gone = self.beside_airbnb("O", "H")
		api.amend_stay(gone, d(0), d(1), confirm_price=1)
		move = self.paid_with(gone, 100, 0)
		self.until(1)
		self.assertEqual(self.leaves_paid(gone), (0.0, 0.0, 0.0))
		self.put(move, 50, platform_part="0")
		self.assertEqual(self.told(main), ([50.0], 0))
		self.in_hand(main, 50.0)
		self.assertEqual(self.told(main), ([0.0], 0))
		self.until(2)
		self.assertEqual(self.leaves_paid(main), (0.0, 0.0, 0.0))

	def test_what_the_main_room_that_pays_nothing_lacks_once_gone_is_asked_of_the_one_still_in(self):
		"""110F: con una principal que no paga lo de las demás, corregido a 50 menos lo de una que ya salió, no los pedía nadie."""
		for first in (0, 1):
			with self.subTest(first):
				frappe.db.savepoint("ut_110f")
				names = self.beside_airbnb("H", "H", "Nothing (guest pays unless rules say so)")
				moves = [self.paid_with(name, 200, None) for name in names]
				self.until(2)
				self.assertEqual(self.leaves_paid(names[first]), (0.0, 0.0, 0.0))
				self.put(moves[first], 150)
				self.assertEqual(self.told(names[1 - first]), ([50.0], 0))
				self.assertEqual(self.leaves_paid(names[1 - first])[0], 50.0)
				frappe.db.rollback(save_point="ut_110f")
				self.day(0)

	def test_a_sale_said_in_one_movement_is_not_looked_for_in_the_one_not_answered(self):
		"""D-HR-231, regla 5: 360 en la del hotel, 160 de Airbnb; los 50 sin contestar de la suya son del huésped, y sobran. Los dos sin
		contestar, nada se dice: como siempre."""
		pays, theirs = self.with_airbnb("H", "O")
		self.enter(pays, theirs)
		move = self.paid_with(pays, 360, 160)
		self.paid_with(theirs, 50, None)
		self.assertEqual(self.told(pays, theirs), ([0.0, 0.0], 50.0))
		self.put(move, 360, platform_part="")
		self.assertIsNone(caja.movement_for_reservation(pays)["movement"]["platform_part"])
		self.assertEqual(saldo._sale_said(frappe.db.get_value("Reservation", pays, "group_booking")), {})

	def test_the_other_question_speaks_only_of_the_guests_money(self):
		"""D-HR-231, regla 6: 30 pagados en Kamra de los 50 de extras de la de Airbnb, con sus 200 ya en la cuenta. De 250 con 200 de
		ella, los 30 van dentro («Sí»); de 220, no («No»); y si todo es de ella, no hay nada que preguntar."""
		pays, theirs = self.with_airbnb("H", "O")
		self.enter(pays, theirs)
		folio = frappe.db.get_value("Folio", {"reservation": theirs, "folio_type": "Guest"})
		api.add_folio_charge(folio, "Misc", "UT", 50.0)
		api.add_folio_payment(folio, "Cash", 30.0, reference="UT")
		self.paid_with(pays, 200, 0)
		for amount, part, paid, says, over in ((250, 200, "30.00", "Sí", 0), (220, 200, "30.00", "No", 0), (200, 200, "0.00", "No", 0), (260, 200, "30.00", "Sí", 10)):
			with self.subTest(amount):
				got = caja.paid_before(theirs, amount=str(amount), currency="USD", platform_part=str(part))
				self.assertEqual((got["platform"], got["paid"]), ({"name": "Airbnb", "part": f"{part}.00"}, paid))
				self.assertIn(got["includes"], (says, None) if amount == 260 else (says,))
				frappe.db.savepoint("ut_231c")
				self.paid_with(theirs, amount, part, says, paid_before=paid)
				self.assertEqual(self.told(pays, theirs), ([0.0, 20.0 if amount == 200 else 0.0], over))
				frappe.db.rollback(save_point="ut_231c")
		self.assertIsNone(caja.paid_before(theirs, amount="250", currency="USD")["platform"]["part"])
		with self.assertRaisesRegex(frappe.ValidationError, "Lo que pagó Airbnb no puede ser más"):
			self.paid_with(theirs, 100, 100.5)

	def test_the_amount_put_right_after_it_left_is_asked_once_it_is_known_what_airbnb_paid(self):
		"""104A con D-HR-231, regla 8: una ya fuera y su monto corregido de 200 a 150. Entre dos del hotel, o con una de Airbnb y todo
		contestado, los 50 se piden a la que queda; con algo sin contestar en el grupo de Airbnb, como siempre."""
		for who, part, lacks in (("H", None, 50.0), ("O", 160.0, 50.0), ("O", None, 0.0)):
			with self.subTest((who, part)):
				frappe.db.savepoint("ut_231d")
				gone, stays = self.with_airbnb("H", who)
				self.enter(gone, stays)
				answer = {} if who == "H" or part is None else {"platform_part": "0"}
				move = self.paid_with(gone, 200, 0 if answer else None)
				self.paid_with(stays, 200 if who == "H" else 160, part, "Sí" if who == "O" and part is None else "No")
				self.until(2)
				self.assertEqual(self.leaves_paid(gone), (0.0, 0.0, 0.0))
				self.put(move, 150.0, **answer)
				self.assertEqual(self.told(gone, stays), ([0.0, lacks], 0))
				self.assertEqual(self.leaves_paid(stays)[0], lacks)
				frappe.db.rollback(save_point="ut_231d")
				self.day(0)

	def test_with_a_group_gone_what_is_over_in_the_one_that_paid_at_the_hotel_is_listed(self):
		"""97F: una de tarjeta virtual con 20 de extras pagados y otra del hotel con 10 de más, las dos fuera: la ficha los decía y la
		lista no."""
		self.rate_of = 1.0
		card, pays = self.rooms_of(2)
		for name in (card, pays):
			frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
		self.enter(card, pays)
		self.by_card(card, 20.0)
		self.paid_in_caja(card, 20.0)
		self.paid_in_caja(pays, 210.0)
		self.until(2)
		for name in (card, pays):
			self.leaves_paid(name)
		said, listed = self.over(pays)
		self.assertEqual((said.get("amount"), listed, self.over(card)), (10.0, 10.0, ({}, 0)))

	def test_what_another_room_paid_of_the_extras_is_not_asked_again(self):
		"""97G: 100 de extras de una con la tarjeta virtual ya cobrada, pagados en Caja en la otra habitación. La ficha, «Hoy», «Por
		cobrar» y el enlace los pedían, y la salida no. Con 60, se piden 40."""
		self.rate_of = 1.0
		for amount, lacks in ((300.0, 0.0), (260.0, 40.0)):
			with self.subTest(amount):
				frappe.db.savepoint("ut_97g")
				card, pays = self.rooms_of(2)
				for name in (card, pays):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
				self.enter(card, pays)
				folio = self.by_card(card, 100.0)
				self.paid_in_caja(pays, amount)
				self.assertEqual((self.asked(card, pays), self.dues(card)), ([lacks, 0.0], [lacks] * 3))
				self.assertEqual(api.folio_invoice(folio)["stay"]["guest_due"], lacks)
				self.assertRaisesRegex(frappe.ValidationError, "left to pay", api.folio_payment_link, folio, lacks + 1)
				self.until(2)
				self.assertEqual([self.leaves_paid(n)[0] for n in (card, pays)], [lacks, 0.0])
				frappe.db.rollback(save_point="ut_97g")
				self.day(0)

	def test_what_another_room_paid_of_the_extras_is_not_asked_before_the_card_is_charged(self):
		"""97H: la misma historia con la tarjeta virtual aún sin cobrar. El enlace pedía otra vez los 100 de extras ya pagados en Caja
		en la otra habitación, y el que ya estaba enviado seguía abierto: el huésped los pagaba dos veces."""
		self.rate_of = 1.0
		card, pays = self.rooms_of(2)
		for name in (card, pays):
			frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
		self.enter(card, pays)
		folio = frappe.db.get_value("Folio", {"reservation": card, "folio_type": "Guest"})
		api.add_folio_charge(folio, "Misc", "UT", 100.0)
		payments._record_open(frappe.get_doc("Folio", folio), "ut-97h", "https://pago.example/ut", 100.0, "USD", "Booking deposit")
		frappe.db.set_value("Folio", folio, {"payment_link_id": "ut-97h", "payment_link_amount": 100.0})

		def annul(link, **kw):
			frappe.db.set_value(payments.RECORD, {"link_id": link}, "state", "Annulled")
			return {}

		with patch.object(payments, "annul_link", side_effect=annul):
			self.assertEqual(payments.close_links_over(folio), [])  # nadie los pagó aún: el enlace vale
			self.paid_in_caja(pays, 300.0)
			self.assertRaisesRegex(frappe.ValidationError, "to the virtual card, not to the guest", api.folio_payment_link, folio, 100)
			self.assertEqual(payments.close_links_over(folio), ["ut-97h"])
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "ut-97h"}, "state"), "Annulled")
		self.by_card(card)
		self.assertEqual((self.asked(card, pays), self.dues(card)), ([0.0, 0.0], [0.0] * 3))  # y, cobrada la tarjeta, tampoco

	def test_the_amount_and_the_answer_put_right_at_once_after_it_left_are_asked_of_the_one_still_in(self):
		"""97G: como en el 97C, pero de 200 y «No» a 150 y «Sí» en el mismo guardado, o con «Sí» de antes: faltan 50, y no se pedían."""
		self.rate_of = 1.0
		for says in ("No", "Sí"):
			with self.subTest(says):
				frappe.db.savepoint("ut_97g")
				gone, stays = self.rooms_of(2)
				for name in (gone, stays):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
				self.enter(gone, stays)
				api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": gone, "folio_type": "Guest"}), "Cash", 100.0, kind="Payment")
				move = self.paid_in_caja(gone, 200.0, says)
				self.paid_in_caja(stays, 200.0)
				self.until(2)
				self.leaves_paid(gone)
				self.put(move, 150.0, includes_paid="Sí", paid_before="100.00")
				self.assertEqual(self.asked(stays), [50.0])
				self.put(move, 200.0, includes_paid="Sí", paid_before="100.00")
				self.assertEqual(self.asked(stays), [0.0])
				self.put(move, 150.0, includes_paid="Sí", paid_before="100.00")
				self.assertEqual(self.leaves_paid(stays)[0], 50.0)
				frappe.db.rollback(save_point="ut_97g")
				self.day(0)

	def test_what_is_over_pays_a_charge_put_after_it_left(self):
		"""110B: una ya salió, le cargan 44 y al grupo le sobran 40 en Caja. Su ficha y su enlace pedían 44 y a la otra se le devolvían 40;
		y al salir la última, sin decir nada de los 40, la ficha seguía pidiendo 44. Como puesto antes de salir: faltan 4. Si lo pagó la
		que salió, su dinero paga antes lo suyo y los 4 se le piden a la que queda. Con 100 de más, sobran 56. Sin nada de más, como estaba."""
		self.rate_of = 1.0
		for own, more, left, asked, over in ((False, 40.0, 4.0, 0.0, 0.0), (True, 40.0, 0.0, 4.0, 0.0), (False, 100.0, 0.0, 0.0, 56.0),
		                                     (False, 0.0, 44.0, 0.0, 0.0)):
			with self.subTest(own=own, more=more):
				frappe.db.savepoint("ut_110b")
				gone, stays = self.rooms_of(2)
				for name in (gone, stays):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Hotel", "channel": "Booking.com"})
				self.enter(gone, stays)
				self.paid_in_caja(gone if own else stays, 400.0 + more)
				self.until(2)
				self.leaves_paid(gone)
				folio = frappe.db.get_value("Folio", {"reservation": gone, "folio_type": "Guest"})
				api.add_folio_charge(folio, "Misc", "UT", 40.0)
				self.assertEqual(frappe.db.get_value("Folio", folio, "grand_total"), 244.0)  # ya salió: con su 10 %
				self.assertEqual((api.reservation_detail(gone)["money"]["due"], self.asked(stays)), (left, [asked]))
				self.assertEqual(sum(self.over(n)[1] for n in (gone, stays)), over)
				if left:
					self.assertRaisesRegex(frappe.ValidationError, "left to pay", api.folio_payment_link, folio, left + 1)
				self.assertEqual(self.leaves_paid(stays)[0], asked)
				frappe.local.document_cache = {}
				self.assertEqual(api.reservation_detail(gone)["money"]["due"], left)
				self.assertEqual(flt(frappe.db.get_value("Folio", folio, "balance")), left)  # y apuntado en su cuenta
				frappe.db.rollback(save_point="ut_110b")
				self.day(0)

	def test_what_pays_the_extras_is_not_told_as_over_before_the_card_is_charged(self):
		"""104A: 100 de extras de una con la tarjeta virtual (200) sin cobrar y, en Caja, 300 en la otra habitación. «Hoy» y «Por cobrar»
		decían «devolver 100», y la salida los pedía en mano y luego decía que sobraban. Con 260 faltan 40; con 330 sobran 30."""
		self.rate_of = 1.0
		for amount, lacks, over in ((300.0, 0.0, 0), (260.0, 40.0, 0), (330.0, 0.0, 30.0)):
			with self.subTest(amount):
				frappe.db.savepoint("ut_104a")
				card, pays = self.rooms_of(2)
				for name in (card, pays):
					frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
				self.enter(card, pays)
				api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": card, "folio_type": "Guest"}), "Misc", "UT", 100.0)
				self.paid_in_caja(pays, amount)
				self.assertEqual(sum(self.over(n)[1] for n in (card, pays)), over)
				self.assertEqual((api.reservation_detail(card)["money"]["due"], self.dues(card)[1]), (200.0 + lacks,) * 2)
				self.until(2)
				saldo.settle_for_checkout(card)
				frappe.local.document_cache = {}
				asks = checkout.checkout_context(card)
				self.assertEqual((sum(c["amount"] for c in asks["collect"]), asks["virtual_card"]["amount"]), (200.0 + lacks, 200.0))
				self.by_card(card)
				self.assertEqual(self.asked(card, pays), [lacks, 0.0])
				self.assertEqual([self.leaves_paid(n)[0] for n in (card, pays)], [lacks, 0.0])
				frappe.db.rollback(save_point="ut_104a")
				self.day(0)

	def test_what_the_main_room_to_come_paid_of_the_others_is_not_asked_in_hand(self):
		"""106C: 100 de extras de una con la tarjeta virtual cobrada, pagados en Caja en las que faltan por llegar: la principal, que paga
		las noches del grupo, o ella y otra, cada una lo suyo. Las pantallas decían 0 y la salida los pedía en mano, porque restaba dos
		veces las noches de la principal, y todas de cada movimiento; luego había que devolverlos. Con 60, se piden 40."""
		self.rate_of = 1.0
		for paid, lacks in (((300.0,), 0.0), ((260.0,), 40.0), ((500.0, 0.0), 0.0), ((200.0, 300.0), 0.0), ((300.0, 200.0), 0.0), ((200.0, 260.0), 40.0)):
			with self.subTest(paid):
				frappe.db.savepoint("ut_106c")
				try:
					main, card, *more = self.rooms_of(len(paid) + 1)
					for name in (main, card, *more):
						frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card" if name == card else "Hotel", "channel": "Booking.com"})
					group = frappe.db.get_value("Reservation", main, "group_booking")
					api.set_group_master(group, main)
					self.assertEqual(frappe.db.get_value("Group Booking", group, "master_pays"), "Room only")
					api.check_in(card, room=frappe.db.get_value("Reservation", card, "room"))
					self.by_card(card, 100.0)
					for name, amount in zip((main, *more), paid, strict=True):
						if amount:
							self.paid_in_caja(name, amount)
					self.assertEqual(self.asked(card), [lacks])
					self.assertEqual([self.over(n)[1] for n in (main, card, *more)], [0] * (len(paid) + 1))
					self.until(2)
					self.assertEqual(self.leaves_paid(card)[0], lacks)
				finally:
					frappe.db.rollback(save_point="ut_106c")
					self.day(0)

	def test_what_the_guest_lacks_is_told_with_their_card_declined(self):
		"""106C: suelta, 100 de extras, la tarjeta virtual que no pasó y 60 del huésped en Caja: el aviso de la ficha decía que no debía nada
		y «Por cobrar» no lo ponía; la salida pide 40."""
		self.rate_of = 1.0
		for amount, lacks in ((None, 100.0), (60.0, 40.0), (100.0, 0.0), (130.0, 0.0)):
			with self.subTest(amount):
				frappe.db.savepoint("ut_106c")
				try:
					name = self.rooms_of(1)[0]
					frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card", "channel": "Booking.com"})
					self.enter(name)
					api.add_folio_charge(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}), "Misc", "UT", 100.0)
					if amount:
						self.paid_in_caja(name, amount)
					channel_payments.mark_card_declined(name)
					frappe.local.document_cache = {}
					said = api.reservation_detail(name)["collection"]
					self.assertEqual((said["due"], said["guest_owes"]), (200.0, lacks))  # la tarjeta, a reclamar; lo suyo, aparte
					rows = [(r["collector"], r["state"], r["amount"]) for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == name]
					self.assertEqual(rows, [("Hotel", "in_house", lacks)] if lacks else [])  # la tarjeta sigue fuera (D-HR-171)
					self.assertEqual(self.dues(name)[1], 200.0 + lacks)
					self.until(2)
					saldo.settle_for_checkout(name)
					frappe.local.document_cache = {}
					self.assertEqual(sum(c["amount"] for c in checkout.checkout_context(name)["collect"]), lacks)
				finally:
					frappe.db.rollback(save_point="ut_106c")
					self.day(0)

	def test_what_is_over_is_marked_where_it_is_and_nobody_is_asked_for_it(self):
		"""97E: dos de tarjeta virtual ya cobradas, en casa, con 100 de extras cada una. «Ya se le devolvió» apuntaba lo que sobraba en
		el movimiento de la primera, que tenía lo suyo justo: pasaba a deberlo, y a la segunda se le seguía devolviendo."""
		self.rate_of = 1.0
		for amounts in ((100.0, 140.0), (140.0, 100.0), (130.0, 140.0)):
			with self.subTest(amounts):
				frappe.db.savepoint("ut_97e")
				names = self.rooms_of(2)
				frappe.db.set_value("Reservation", {"name": ("in", names)}, {"ota_collect": "Virtual card", "channel": "Booking.com"})
				self.enter(*names)
				moves = []
				for name, amount in zip(names, amounts, strict=True):
					folio = frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"})
					api.add_folio_payment(folio, "Card", 200.0, reference="VC", kind="Payment",
					                      idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}{name}")
					api.add_folio_charge(folio, "Misc", "UT", 100.0)
					moves.append(caja.save_movement(json.dumps({"reservation": name, "amount": f"{amount:.2f}", "currency": "USD",
					                                            "payment_method": "Efectivo", "includes_paid": "No"}))["name"])
				said, listed = self.over(names[1])
				self.assertEqual((said["amount"], listed), (sum(amounts) - 200.0,) * 2)
				caja.given_back(said["movement"])
				self.assertEqual([frappe.db.get_value(rules.DOCTYPE, m, "given_back") for m in moves], [x - 100.0 for x in amounts])
				self.assertEqual([self.over(n) for n in names], [({}, 0)] * 2)
				self.assertEqual([self.dues(n)[:2] for n in names], [[0.0] * 2] * 2)
				for move in moves:
					self.assertRaises(rules.CajaConflict, caja.given_back, move)
				self.until(2)
				self.assertEqual([self.leaves_paid(n) for n in names], [(0.0, 0.0, 0.0)] * 2)
				frappe.db.rollback(save_point="ut_97e")
				self.day(0)

	def test_what_was_missing_and_kamra_took_is_not_part_of_the_amount_it_goes_back_to(self):
		(pays, other), move = self.paid_by_the_first(2)
		self.enter(pays, other)
		self.until(2)
		self.leaves_paid(other)
		with patch.object(frappe, "in_test", False):  # en las pruebas, Frappe no guarda el registro de cambios
			self.put(move, 300.0)
		api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": pays, "folio_type": "Guest"}), "Cash", 100.0, kind="Payment")
		said = caja.paid_before(pays, "400.00", "USD")
		self.assertEqual((said["paid"], said["includes"]), ("100.00", "No"))
		self.put(move, 400.0)
		self.assertEqual(self.over(pays)[1], 100.0)

	def test_the_fee_the_last_one_is_asked_is_not_asked_of_the_cancelled_one_too(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 30, "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		(pays, other, gone), move = self.paid_by_the_first(3)
		api.cancel_reservation(gone, reason="UT")
		frappe.set_user("Administrator")
		api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
		self.put(move, 400.0)
		self.enter(pays, other)
		self.assertEqual(self.asked(pays, gone), [0.0, 100.0])
		self.until(2)
		self.leaves_paid(other)
		self.assertEqual(self.asked(pays, gone), [100.0, 0.0])
		self.assertEqual(api.reservation_detail(gone)["money"]["group_owes"], 100.0)
		self.assertEqual(self.leaves_paid(pays), (100.0, 0.0, 0.0))
		self.assertEqual(self.asked(pays, gone), [0.0, 0.0])

	def test_with_a_main_room_new_dates_say_what_its_page_asks(self):
		(pays, other), move = self.paid_by_the_first(2)
		frappe.set_user("Administrator")
		api.set_group_master(frappe.db.get_value("Reservation", pays, "group_booking"), pays)
		self.enter(pays, other)
		self.until(2)
		self.leaves_paid(other)
		self.put(move, 300.0)
		self.assertEqual(self.asked(pays), [100.0])
		self.assertEqual(api.amend_stay_preview(pays, d(0), d(2))["new_balance"], 100.0)
		self.assertEqual(api.amend_stay_preview(pays, d(0), d(3))["new_balance"], 200.0)  # una noche más, 100 más

	def test_what_is_asked_for_the_others_is_not_money_paid_below_zero(self):
		"""Total 200, pagado −100, pendiente 300: nadie lo entendía. Ahora 200, 0 y 300, y «Incluye 100 del resto del grupo»; igual en
		«Hoy», en la hoja de salida y en su enlace de pago, con la hoja abierta o sin abrir."""
		(pays, other, last), move = self.paid_by_the_first(3)
		self.enter(pays, other, last)
		self.until(2)
		self.leaves_paid(pays)
		self.leaves_paid(other)
		self.put(move, 300.0)
		bill = lambda: frappe.get_doc("Folio", {"reservation": last, "folio_type": "Guest"})  # noqa: E731
		for _opened in (False, True):
			frappe.local.document_cache = {}
			money = api.reservation_detail(last)["money"]
			self.assertEqual([money[k] for k in ("total", "paid", "due", "for_others")], [200.0, 0.0, 300.0, 100.0])
			row = next(r for r in api.front_desk_snapshot(PROP)["departures"] if r["name"] == last)
			self.assertEqual((row["paid_total"], row["balance_due"]), (0.0, 300.0))
			totals = checkout.checkout_context(last)["totals"]
			self.assertEqual([totals[k] for k in ("charges", "paid", "owed", "for_others")], [200.0, 0.0, 300.0, 100.0])
			self.assertEqual(payments.most_a_link_may_charge(bill()), 300.0)
			self.leaving(last)  # la segunda vez, ya apuntado en su cuenta
		api.add_folio_payment(bill().name, "Cash", 300.0, kind="Payment")
		self.assertEqual(self.asked(last), [0.0])
		self.assertEqual(self.leaves_paid(last), (0.0, 0.0, 0.0))

	def can_invoice(self) -> None:
		self.buyer = json.dumps({"name": "UT Cliente", "doc_type": "passport", "doc": "AB123456", "country": "AR", "address": "Calle 1",
		                         "city": "Rosario", "state": "Santa Fe", "address_country": "AR"})
		self.patched(tf.model, "AUTO_CFE", False)
		self.patched(tf.model, "proposed_currency", return_value="USD")
		self.patched(tf.connector, "_session")
		self.patched(tf.connector, "core_base_url", return_value="http://core.test")
		self.patched(tf.connector.frappe, "enqueue")
		self.patched(fx, "fiscal_rate", side_effect=lambda _p, c, on=None, within=None: SimpleNamespace(
			rate=Decimal(1 if c == "UYU" else 40), day=frappe.utils.getdate(d(0)), source="UT"))
		gateway_settings(PROP)

	def patched(self, *args, **more) -> None:
		self._stack.enter_context(patch.object(*args, **more))

	def test_new_dates_say_what_is_left_to_pay(self):
		(name,) = self.rooms_of(1)
		self.in_the_book(name, 200.0)
		seen = api.amend_stay_preview(name, d(0), d(3))
		self.assertEqual((seen["paid"], seen["new_balance"]), (200.0, 100.0))
		api.amend_stay(name, d(0), d(3), confirm_price=1)
		self.assertEqual(self.dues(name), [100.0] * 3)


class TestLaNotaPorMas(notas.TestLaNotaPorUnaParte):
	def test_a_note_for_more_than_what_was_recorded_asks_what_was_given_besides(self):
		x, mov = self.sold(44)
		self.recorded(mov)  # 44, con «Ya se le devolvió»
		self.assertEqual(self.asked_of(mov, 50), {"amount": "50.00", "guess": "0.00", "top": "20.00", "recorded": "44.00"})
		self.answered(mov, 50, 10)
		self.assertEqual(self.ends(x, mov, 54.0, 54.0), [])


for _base, _cls in ((base.TestDinero73D, TestDinero74A), (notas.TestLaNotaPorUnaParte, TestLaNotaPorMas)):
	for _name in [n for n in dir(_base) if n.startswith("test_")]:
		setattr(_cls, _name, None)  # las suyas ya corren en su módulo
del _base, _cls, _name
