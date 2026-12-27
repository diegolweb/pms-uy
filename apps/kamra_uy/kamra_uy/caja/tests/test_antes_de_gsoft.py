"""Antes de encender Gsoft (71C, D-HR-191), por las llamadas de las pantallas y con el core simulado:

- la factura de Caja Mayor de un grupo cuenta el dinero que pagó la cuenta del grupo o la de otra habitación: cada dólar de
  Caja sale en una factura y solo en una, salga antes o después la que lo pagó;
- la nota de crédito que no dice de quién es el dinero devuelto pregunta cuánto se le devolvió al huésped en mano, y desde
  entonces la ficha, «Por cobrar» y la salida dicen lo mismo que si recepción lo hubiera apuntado."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api
from kamra.folio import open_folio
from kamra_uy.caja import factura, rules, saldo, venta
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.caja.tests import test_factura_toda_la_venta as toda
from kamra_uy.caja.tests import test_grupo_pantallas_y_salida as grupo
from kamra_uy.caja.tests.test_factura import HOME
from kamra_uy.fiscal import fx

ROOM, ALL = grupo.ROOM, grupo.ALL


class TestLaNotaPregunta(toda.TestFacturaTodaLaVenta):
	# --- el montaje ----------------------------------------------------------------------------------------------------
	def sold(self, over: float, cancelled: str = "", pesos: bool = False) -> tuple[str, str]:
		"""Booking, residente: 200 de la tarjeta en Kamra y 20 + `over` del huésped en Caja; facturada. En casa, o cancelada con
		el cargo de una noche («antes» o «después» de facturar)."""
		frappe.db.set_value("Property", toda.PROP, "cancellation_fee", "First Night")
		frappe.clear_document_cache("Property", toda.PROP)
		x = self.booked("residente", platform=True)
		mov = self.in_caja(x, (20 + over) * (40 if pesos else 1), "Efectivo", "Sí", currency="UYU" if pesos else "USD")
		self.card_in_kamra(x)
		if cancelled == "antes":
			api.cancel_reservation(x)
		self.generate(mov)
		if cancelled == "después":
			api.cancel_reservation(x)
		if not cancelled:
			api.check_in(x, room=self.room)
		return x, mov

	def to_the_card(self, x: str, amount: float) -> None:
		api.refund_folio_payment(frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"}), amount, "Card", "UT")

	def asked_of(self, mov: str, amount: float) -> dict | None:
		"""Lo que pregunta la nota sin contestarla: no sale ninguna."""
		notes = frappe.db.count("UY CFE", {"movement": mov, "kind": "Credit note"})
		frappe.db.savepoint("ut_71c_pregunta")
		frappe.local.response.pop("credit_ask", None)
		try:
			self.as_user(tf.ADMIN_USER, factura.credit_note, mov, f"{amount:.2f}", "UT")
			return None
		except factura.Unprocessable:
			self.assertEqual(frappe.db.count("UY CFE", {"movement": mov, "kind": "Credit note"}), notes)
			ask = frappe.local.response.pop("credit_ask")
			return {k: v for k, v in ask.items() if k not in ("spare", "price", "price_currency")}  # el aviso (74D), en test_dinero_74a
		finally:
			frappe.db.rollback(save_point="ut_71c_pregunta")
			frappe.local.document_cache = {}

	def answered(self, mov: str, amount: float, hand: float) -> dict:
		return self.as_user(tf.ADMIN_USER, factura.credit_note, mov, f"{amount:.2f}", "UT", f"{hand:.2f}")

	def says(self, x: str, minibar: bool) -> dict:
		"""Lo que dicen las pantallas y la salida; con `minibar`, también con uno de 40 (44 con IVA) cargado después."""
		out = self.told(x)
		if minibar:
			api.post_stay_charge(x, "Minibar", "UT", 40)
			asked, back = self.told(x)["salida"]
			out["con minibar"] = round(sum(asked) - sum(back), 2)
		return out

	# --- los casos ----------------------------------------------------------------------------------------------------------
	def one(self, over: float, cancelled: str, back: float, note: float, ask: tuple | None, hand: float, want: dict,
	        pesos: bool = False) -> list[str]:
		"""Se devuelven `back` a la tarjeta y la nota es por `note`, con `hand` en mano: pregunta `ask` (lo que propone, lo más
		que puede ser), y todo dice lo mismo que si no hubiera nota y recepción hubiera apuntado `hand`. `want`: lo que se le
		debe al huésped («huésped») y lo que cobra la salida con el minibar («con minibar»)."""
		per = 40 if pesos else 1
		x, mov = self.sold(over, cancelled, pesos)
		if back:
			self.to_the_card(x, back)
		wrong = []
		frappe.db.savepoint("ut_71c_sin")
		if hand:
			frappe.db.set_value(rules.DOCTYPE, mov, "given_back", hand * per)
		without = self.says(x, not cancelled)
		frappe.db.rollback(save_point="ut_71c_sin")
		frappe.local.document_cache = {}
		got = self.asked_of(mov, note * per)
		said = got and (flt(got["guess"]), flt(got["top"]))
		if said != (ask and tuple(round(a * per, 2) for a in ask)):
			wrong.append(f"pregunta {said} y son {ask}")
		if ask:
			for bad in ("", "x", "-1", f"{ask[1] * per + 0.01:.2f}"):
				try:
					self.as_user(tf.ADMIN_USER, factura.credit_note, mov, f"{note * per:.2f}", "UT", bad)
					wrong.append(f"acepta «{bad}»")
				except factura.Unprocessable:
					pass
			self.answered(mov, note * per, hand * per)
		else:
			self.note(mov, note * per)
		row = frappe.db.get_value("UY CFE", {"movement": mov, "kind": "Credit note"}, ["given_in_hand", "given_in_kamra"])
		if row != ((f"{hand * per:.2f}", f"{(note - hand) * per:.2f}") if ask else (None, None)):
			wrong.append(f"la nota guarda {row}")
		shown = self.says(x, not cancelled)
		if shown != without:
			wrong.append(f"con la nota dice {shown} y sin ella {without}")
		told = {"huésped": shown["ficha"].get("huésped", 0) if cancelled else round(shown["salida"][1][0], 2) if shown["salida"][1] else 0,
		        "con minibar": shown.get("con minibar")}
		if any(told[k] != v for k, v in want.items()):
			wrong.append(f"dice {told} y es {want}")
		return wrong

	def redone(self, hand: float, again: float) -> list[str]:
		"""En casa, con 44 de más en Caja: anulada para rehacerla con `hand` devueltos en mano, la nueva es por lo que sigue
		cobrado, y lo devuelto sigue devuelto con ella."""
		x, mov = self.sold(44)
		before = self.told(x)
		wrong = []
		if (ask := self.asked_of(mov, 220)) != {"amount": "220.00", "guess": "0.00", "top": "64.00"}:
			wrong.append(f"pregunta {ask}")
		self.answered(mov, 220, hand)
		noted = self.told(x)
		if not hand and noted != before:
			wrong.append(f"tras la nota dice {noted} y antes {before}")
		shown = self.preview(mov)
		if flt(shown["amount"]) != again:
			wrong.append(f"la vista previa de la nueva dice {shown['amount']}")
		out = self.generate(mov)
		if flt(out["invoice"]["total"]) != again or self.told(x) != noted:
			wrong.append(f"la nueva es por {out['invoice']['total']}; dice {self.told(x)} y antes {noted}")
		return wrong

	def redone_after_another_note(self, over: float, back: float, hand: float, again: float) -> list[str]:
		"""`hand` en mano con su nota; anulado el resto y rehecha: por lo que sigue cobrado, y lo devuelto
		sigue devuelto."""
		x, mov = self.sold(over)
		if back:
			self.to_the_card(x, back)
			self.note(mov, back, 0)
		self.note(mov, hand, hand)
		noted = self.told(x)
		self.note(mov, 220 - back - hand, 0)
		wrong = [] if self.told(x) == noted else [f"anulada dice {self.told(x)} y antes {noted}"]
		out = self.generate(mov)
		if flt(out["invoice"]["total"]) != again or self.told(x) != noted:
			wrong.append(f"la nueva es por {out['invoice']['total']} y son {again}; dice {self.told(x)} y antes {noted}")
		return wrong

	def two_notes_and_two_invoices(self) -> list[str]:
		"""La estancia cruza el cambio de IVA: dos facturas, y lo contestado se reparte entre sus dos notas."""
		self.core.split, self.core.season = True, {toda.d(0)}
		x, mov = self.sold(44)
		self.to_the_card(x, 30)
		self.answered(mov, 74, 44)
		rows = frappe.get_all("UY CFE", filters={"movement": mov, "kind": "Credit note"}, fields=["given_in_hand", "given_in_kamra"])
		got = (len(rows), round(sum(flt(r.given_in_hand) for r in rows), 2), round(sum(flt(r.given_in_kamra) for r in rows), 2))
		wrong = [] if got == (2, 44.0, 30.0) else [f"las dos notas guardan {got}"]
		if (kept := saldo.given_back(frappe.get_doc(rules.DOCTYPE, mov))) != 44.0:
			wrong.append(f"devuelto {kept}")
		return wrong

	def one_after_the_other(self) -> list[str]:
		"""Dos notas: la contestada (30 a la tarjeta y 20 en mano) y otra, justo por lo que vuelve después a la tarjeta."""
		x, mov = self.sold(44)
		self.to_the_card(x, 30)
		self.answered(mov, 50, 20)
		self.to_the_card(x, 25)
		ask = self.asked_of(mov, 25)
		wrong = [] if ask == {"amount": "25.00", "guess": "0.00", "top": "25.00", "recorded": "20.00"} else [f"por la segunda pregunta {ask}"]
		self.note(mov, 25)
		if (kept := saldo.given_back(frappe.get_doc(rules.DOCTYPE, mov))) != 20.0:
			wrong.append(f"devuelto {kept}")
		return wrong

	def after_it_was_recorded(self) -> list[str]:
		"""«Ya se le devolvió» ya dijo los 44: la nota por eso, o la que suma lo de la tarjeta, pregunta si hubo más y propone nada."""
		x, mov = self.sold(44)
		with patch.object(frappe.db, "commit"):
			self.as_user(tf.DESK_USER, toda.caja.given_back, mov)
		self.to_the_card(x, 30)
		return [f"por {n} pregunta {ask}" for n in (44, 74, 30) if (ask := self.asked_of(mov, n)) != {
			"amount": f"{n:.2f}", "guess": "0.00", "top": "20.00", "recorded": "44.00"}]

	def test_the_credit_note_asks_what_was_given_back_by_hand_and_the_answer_is_what_counts(self):
		cases = [
			# (a) 30 a la tarjeta y 44 al huésped, sin apuntarlo: la salida cobra 74 con el minibar, no 44
			("a", (44, "", 30, 44, (14, 44), 44, {"huésped": 0, "con minibar": 74.0})),
			("a en pesos", (44, "", 30, 44, (14, 44), 44, {"huésped": 0, "con minibar": 74.0}, True)),
			("a, las dos en una", (44, "", 30, 74, (44, 64), 44, {"huésped": 0, "con minibar": 74.0})),
			("a, nada en mano", (44, "", 30, 44, (14, 44), 0, {"con minibar": 30.0})),
			# (b) una nota por 50 devueltos a la tarjeta, justa o un poco corta: al huésped se le siguen debiendo los 44, y no se le
			# proponen (D-HR-199)
			("b", (44, "", 50, 49.98, (0, 49.98), 0, {"con minibar": 50.0})),
			("b, justa", (44, "", 50, 50, (0, 50), 0, {"con minibar": 50.0})),
			("b, cancelada", (0, "después", 133.33, 133, (0, 20), 0, {"huésped": 13.33})),
			# (c) facturada tras cancelar y anulada entera: se le siguen debiendo los 13,33
			("c", (0, "antes", 133.33, 73.34, (0, 20), 0, {"huésped": 13.33})),
			("c, sin devolver aún", (0, "antes", 0, 73.34, (0, 20), 0, {"huésped": 13.33})),
			("c, y devueltos", (0, "antes", 133.33, 73.34, (0, 20), 13.33, {"huésped": 0})),
			# sin nada devuelto en Kamra, se propone lo que sobra
			("solo del huésped", (44, "", 0, 44, (44, 44), 44, {"con minibar": 44.0}))]
		wrong = []
		with patch.object(fx, "fiscal_rate", side_effect=lambda p, c, on=None, within=None: self._fiscal_rate(p, c, on)), \
				patch.object(fx, "stored_rate", side_effect=lambda p, c, on=None: toda.Decimal(1 if c == "UYU" else 40)):
			for tag, args in cases:
				wrong += self.each_alone(tag, lambda args=args: self.one(*args))
			for hand, again in ((0, 220.0), (44, 220.0), (64, 200.0)):
				wrong += self.each_alone(f"rehecha con {hand} en mano", lambda h=hand, a=again: self.redone(h, a))
			for case in ((0, 0, 20, 200.0), (44, 50, 44, 170.0), (44, 0, 44, 220.0)):
				wrong += self.each_alone(f"rehecha tras otra nota {case}", lambda c=case: self.redone_after_another_note(*c))
			for run in (self.two_notes_and_two_invoices, self.one_after_the_other, self.after_it_was_recorded):
				wrong += self.each_alone(run.__name__, run)
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")


class TestLaFacturaDelGrupo(grupo.TestGrupoPantallasYSalida):
	def billed(self, stays: list) -> dict:
		frappe.local.document_cache = {}
		movements = frappe.get_all(rules.DOCTYPE, filters={"reservation": ("in", stays)}, fields=["name", "reservation"])
		return {stays.index(m.reservation): round(sum(p["amount"] for p in venta.collected(frappe.get_doc(rules.DOCTYPE, m.name))), 2)
		        for m in movements}

	def group_leaves(self, card, resident, others, pays, moves, order, minibar, want):
		"""`moves`: lo que puso cada una en Caja (0, la principal); salen por `order`, y la última paga lo que falta en Kamra.
		`want`: la factura de cada una, igual en casa que al irse todas."""
		_g, x, mates = self.make(card, others, pays, resident)
		stays = [x, *mates]
		if card:
			self.charge(x, resident if 0 not in moves else False)
		for i, amount in moves.items():
			self.in_the_book(stays[i], amount, "No" if card and i == 0 else None)
		self.enter(*stays)
		if minibar is not None:
			api.post_stay_charge(stays[minibar], "Minibar", "UT", 40)
		self.until(2)
		reads = [("en casa", self.billed(stays))]
		for i in order:
			self.leave(stays[i])
			reads.append((f"tras salir la {i}", self.billed(stays)))
		self.bad += [f"{when}: facturas {got} y son {want}" for when, got in reads if got != want]

	def test_what_paid_the_groups_bill_or_another_room_is_on_the_invoice(self):
		cases = [
			# la segunda de tres pone 150 y sale antes que la última: la factura de los 150 no salía
			(True, False, 2, ALL, {1: 150.0}, (0, 1, 2), None, {1: 150.0}),
			(False, False, 2, ALL, {1: 150.0}, (1, 0, 2), None, {1: 150.0}),
			(False, True, 2, ROOM, {1: 150.0}, (1, 2, 0), None, {1: 150.0}),
			(True, True, 2, ROOM, {2: 150.0}, (2, 0, 1), None, {2: 150.0}),
			# de dos, una paga la cuenta entera, con y sin dinero de más
			(False, True, 1, ROOM, {1: 440.0}, (0, 1), 0, {1: 440.0}),
			(True, False, 1, ALL, {1: 250.0}, (1, 0), None, {1: 200.0}),
			# la principal con su movimiento: en la suya va también lo cobrado en Kamra (la tarjeta y lo que pagó la última)
			(True, True, 1, ROOM, {0: 60.0, 1: 150.0}, (0, 1), None, None),
			(False, False, 2, ROOM, {1: 100.0, 2: 120.0}, (1, 0, 2), None, {1: 100.0, 2: 120.0})]
		for args in cases:
			with self.subTest(args=args):
				self.bad, self.rate, self.is_direct = [], None, not args[0]
				frappe.db.savepoint("ut_71c")
				try:
					if args[-1] is None:
						self.main_too(*args[:-1])
					else:
						self.group_leaves(*args)
				finally:
					frappe.db.rollback(save_point="ut_71c")
					frappe.local.document_cache = {}
					frappe.clear_document_cache("Property", grupo.PROP)
					self.day(0)
				self.assertEqual(self.bad, [])

	def main_too(self, card, resident, others, pays, moves, order, minibar):
		"""Con el movimiento de la principal, entre todas las facturas suman lo que vale el grupo entero, al irse todas."""
		_g, x, mates = self.make(card, others, pays, resident)
		stays = [x, *mates]
		self.charge(x, False)
		for i, amount in moves.items():
			self.in_the_book(stays[i], amount, "No" if card and i == 0 else None)
		self.enter(*stays)
		self.until(2)
		for i in order:
			self.leave(stays[i])
		got = self.billed(stays)
		if got.get(1) != 150.0 or round(sum(got.values()), 2) != 440.0:
			self.bad.append(f"facturas {got}: la segunda, 150, y entre las dos 440")


for _cls, _of in ((TestLaNotaPregunta, toda.TestFacturaTodaLaVenta), (TestLaFacturaDelGrupo, grupo.TestGrupoPantallasYSalida)):
	for _name in [n for n in dir(_of) if n.startswith("test_")]:
		setattr(_cls, _name, None)  # las heredadas corren en su módulo
del _cls, _of, _name
