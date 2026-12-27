"""Las cifras del dinero que no cuadraban en casos raros (72A), por las llamadas de las pantallas y con el core simulado. La salida
es la verdad: la ficha, «Hoy», «Pago» y el enlace dicen lo que ella cobra o devuelve."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api
from kamra.group_deposit import deposit_state
from kamra.tests.audit_fixtures import d
from kamra_uy.caja import rules, saldo
from kamra_uy.caja.tests import test_antes_de_gsoft as gsoft
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.caja.tests import test_grupo_pantallas_y_salida as grupo
from kamra_uy.caja.tests import test_pago_dice_la_salida as pago

toda = gsoft.toda


class TestLoDevueltoYSuNota(gsoft.TestLaNotaPregunta):
	def given(self, mov: str) -> float:
		return saldo.given_back(frappe.get_doc(rules.DOCTYPE, mov))

	def recorded(self, mov: str) -> None:
		with patch.object(frappe.db, "commit"):
			self.as_user(tf.DESK_USER, toda.caja.given_back, mov)

	def ends(self, x: str, mov: str, given: float, asked: float) -> list[str]:
		"""Lo devuelto al huésped y lo que cobra la salida con un minibar de 44: lo suyo que ya se le devolvió y lo de la tarjeta."""
		got = self.given(mov), self.says(x, True)["con minibar"]
		return [] if got == (given, asked) else [f"devuelto y cobra {got}, y son {(given, asked)}"]

	def twice_by_hand(self, note: float, given: float) -> list[str]:
		x, mov = self.sold(44)
		self.recorded(mov)
		if self.asked_of(mov, note):  # por menos de lo apuntado, pregunta cuánto se devolvió además (73A)
			self.answered(mov, note, given - 44)
		else:
			self.note(mov, note)
		return self.ends(x, mov, given, given)

	def by_hand_after_the_invoice_was_made_again(self) -> list[str]:
		x, mov = self.sold(44)
		self.answered(mov, 220, 44)
		self.generate(mov)
		self.note(mov, 13.37, 13.37)
		return self.ends(x, mov, 57.37, 57.37)

	def note_first(self, note: float, card: float, given: float, asked: float) -> list[str]:
		x, mov = self.sold(44)
		self.note(mov, note, given)
		self.to_the_card(x, card)
		return self.ends(x, mov, given, asked)

	def the_card_still_waits(self) -> list[str]:
		"""Cancelada después de facturar: 133,33 por volver a la tarjeta. La nota hecha antes de devolverlos lo pregunta."""
		x, mov = self.sold(44, "después")
		if not self.asked_of(mov, 133.33):
			return ["no pregunta"]
		self.answered(mov, 44, 44)
		self.to_the_card(x, 133.33)
		return [] if self.given(mov) == 44.0 else [f"devuelto {self.given(mov)}"]

	def test_what_was_given_back_by_hand_is_added_and_a_note_made_first_stays_the_guests(self):
		wrong = []
		for tag, run in (
			("44 apuntados y otros 13,37 con su nota", lambda: self.twice_by_hand(13.37, 57.37)),
			("la nota de los 44 apuntados", lambda: self.twice_by_hand(44, 44.0)),
			("la nota de los 44 y otros 13,37, en una", lambda: self.twice_by_hand(57.37, 57.37)),
			("rehecha sin los 44 y otros 13,37", self.by_hand_after_the_invoice_was_made_again),
			("nota de 44 en mano y después 30 a la tarjeta", lambda: self.note_first(44, 30, 44.0, 74.0)),
			("nota de 30 y después esos 30 a la tarjeta", lambda: self.note_first(30, 30, 0.0, 30.0)),
			("lo de la tarjeta por volver", self.the_card_still_waits)):
			wrong += self.each_alone(tag, run)
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")


class TestLaSalidaAntesDeSuDia(grupo.TestGrupoPantallasYSalida):
	def leaves_early(self, loose: float, others: float, cancelled: bool, short: bool, early: bool) -> tuple:
		"""Booking, residente, la tarjeta cobrada en Caja («Sí»), con `loose` sueltos; la otra llega después y ya pagó `others`;
		una tercera, cancelada con cargo. Lo que dice la ficha antes de abrir la salida y ya abierta, y lo que hace la salida."""
		frappe.db.set_value("Property", grupo.PROP, {"free_cancel_days": 30, "cancellation_fee": "Full Stay"})
		frappe.clear_document_cache("Property", grupo.PROP)
		_g, x, mates = self.make(True, 1 + cancelled, grupo.ROOM, True)
		for o in mates:
			api.amend_stay(o, d(2), d(4), confirm_price=1)
		self.in_the_book(x, 200.0, "Sí")
		api.record_advance(x, loose, "Cash")
		if others:
			api.record_advance(mates[0], others, "Cash")
		if short:
			api.amend_stay(x, d(0), d(1), confirm_price=1)
		if cancelled:
			api.cancel_reservation(mates[-1], reason="UT")
		self.enter(x)
		if not early:
			self.until(1 if short else 2)
		before = self.back_of(x)
		saldo.settle_for_checkout(x)
		opened = self.back_of(x)
		return before, opened, self.leaves_paid(x)

	def back_of(self, x: str) -> float:
		frappe.local.document_cache = {}
		return round(flt((api.reservation_detail(x).get("collection") or {}).get("refund")), 2)

	def test_the_guest_gets_back_once_what_the_page_says_leaving_early_or_not(self):
		wrong = []
		for args, want in (
			((120.0, 150.0, True, False, True), 70.0), ((120.0, 150.0, True, False, False), 70.0),  # la 3050: devolvía 70 y 20
			((230.0, 0.0, False, False, True), 220.0),  # y aquí 220 y 10
			((230.0, 150.0, True, True, True), 70.0)):  # abierta, la ficha decía 10
			frappe.db.savepoint("ut_72a")
			try:
				self.bad, self.rate, self.is_direct = [], None, False
				before, opened, does = self.leaves_early(*args)
				back = round(sum(does[1:]) - does[0], 2)
				if (before, opened, back) != (want, want, want):
					wrong.append(f"{args}: ficha {before}, abierta {opened}, la salida devuelve {back}; son {want}")
			finally:
				frappe.db.rollback(save_point="ut_72a")
				frappe.local.document_cache = {}
				frappe.clear_document_cache("Property", grupo.PROP)
				self.day(0)
		self.assertEqual(wrong, [])


class TestPagoCuentaElExtra(pago.TestPagoDiceLaSalida):
	def test_with_nothing_paid_the_extra_chosen_at_booking_is_still_to_pay(self):
		frappe.db.set_value("Property", pago.sp.PROP, {"advance_percent": 100, "deposit_pct": 100})
		frappe.clear_document_cache("Property", pago.sp.PROP)
		x = self.card_stay(False, "al reservar")
		says = deposit_state(frappe.get_doc("Reservation", x))
		page = api.reservation_detail(x)["money"]["due"]
		self.assertEqual((page, says.get("still_due"), says["expected"], says.get("guest_due"), says["due"]), (250.0, 250.0, 250.0, 50.0, 200.0))


class TestDosFacturasALaVez(tf.TestFactura):
	def test_the_invoice_is_not_named_by_the_series_all_of_them_share(self):
		name = self.movement(self.booking())["name"]
		self.generate(name)
		self.assertEqual([r.name for r in self.rows(name)], [f"UYCFE-{name}-F1"])


for _cls in (TestLoDevueltoYSuNota, TestLaSalidaAntesDeSuDia, TestPagoCuentaElExtra, TestDosFacturasALaVez):
	for _base in _cls.__mro__[1:]:
		for _name in [n for n in vars(_base) if n.startswith("test_")]:
			if _name not in vars(_cls):
				setattr(_cls, _name, None)  # las heredadas corren en su módulo
del _cls, _base, _name
