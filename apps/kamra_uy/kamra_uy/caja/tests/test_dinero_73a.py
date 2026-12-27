"""Lo que quedó del dinero en casos raros (73A), por las llamadas de las pantallas y con el core simulado. La salida es la verdad."""

from __future__ import annotations

import frappe
from kamra import api
from kamra_uy.caja.tests import test_dinero_72a as base
from kamra_uy.caja.tests import test_grupo_pantallas_y_salida as grupo


class TestLaLimpiezaQuitada(grupo.TestGrupoPantallasYSalida):
	def test_a_fee_charged_before_the_hotel_took_it_off_is_not_given_back_on_the_page(self):
		"""Booking, extranjero, su tarjeta en Kamra y 40 de limpieza en Caja; pagó 100 de más y la otra se canceló. Quitada
		la limpieza de los ajustes, la que ya está en su cuenta sigue: la ficha y «Por cobrar» decían devolver 140."""
		def fee(amount: float) -> None:
			frappe.db.set_value("Property", grupo.PROP, "cleaning_fee", amount)
			frappe.clear_document_cache("Property", grupo.PROP)

		self.bad, self.rate, self.is_direct = [], None, False
		_g, x, (other,) = self.make(True, 1, grupo.ROOM, False)
		fee(40)  # la venta de la plataforma no la trae en su precio: se cobra aparte
		self.in_the_book(x, 40.0, "No")
		self.charge(x, False)
		api.record_advance(x, 100.0, "Cash")
		self.enter(x)
		api.cancel_reservation(other, reason="UT", waive_fee=1)
		before = self.screens(x)
		fee(0)
		self.until(2)
		self.goes(x, (0, 0, 60.0), before)
		self.assertEqual(self.bad, [])


class TestLaNotaPorUnaParte(base.TestLoDevueltoYSuNota):
	def part(self, card: float, *notes: tuple[float, float]) -> list[str]:
		"""44 apuntados con «Ya se le devolvió», `card` a la tarjeta y una nota tras otra, (importe, lo devuelto además de los 44)."""
		x, mov = self.sold(44)
		self.recorded(mov)
		if card:
			self.to_the_card(x, card)
		wrong, left = [], 44.0
		for amount, besides in notes:
			ask = self.asked_of(mov, amount)
			if ask != (None if amount >= left else {"amount": f"{amount:.2f}", "guess": "0.00", "top": f"{min(amount, 20):.2f}",
			                                       "recorded": f"{left:.2f}"}):
				wrong.append(f"pregunta {ask}")
			if ask:
				self.answered(mov, amount, besides)
			else:  # justo lo que queda sin su nota, u otra devolución entera
				self.note(mov, amount)
			left -= amount - besides
		given = 44.0 + sum(besides for _amount, besides in notes)
		return wrong + self.ends(x, mov, given, given + card)

	def test_a_note_for_part_of_what_was_recorded_is_not_another_refund(self):
		wrong = []
		for tag, notes in (("la mitad", (0, (22, 0))), ("en dos veces", (0, (30, 0), (14, 0))), ("5 de ellos, además", (0, (20, 5))),
		                   ("en dos veces, y otros 13,37", (0, (30, 0), (14, 0), (13.37, 13.37))),
		                   ("la mitad, y 30 a la tarjeta", (30, (22, 0)))):
			wrong += self.each_alone(tag, lambda notes=notes: self.part(*notes))
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")


for _cls in (TestLaLimpiezaQuitada, TestLaNotaPorUnaParte):
	for _base in _cls.__mro__[1:]:
		for _name in [n for n in vars(_base) if n.startswith("test_")]:
			if _name not in vars(_cls):
				setattr(_cls, _name, None)  # las heredadas corren en su módulo
del _cls, _base, _name
