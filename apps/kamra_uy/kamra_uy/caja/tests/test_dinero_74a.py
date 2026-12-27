"""74A: lo pagado en Caja Mayor. Ninguna devolución ni ninguna deuda se queda sin decir: cancelada, lo que entró menos lo que el
hotel se queda y lo ya devuelto; en un grupo, lo que dirá la última salida; y al cambiar las fechas, lo que falta."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from kamra import api, channel_payments, night_audit
from kamra.tests.audit_fixtures import d

from kamra_uy.caja import api as caja
from kamra_uy.caja import factura, rules, saldo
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
