"""68N-12: «Pago de la reserva» (`deposit_state`, lo que pinta DepositPanel: `still_due` y, sin él, `due`) dice lo mismo
que la ficha y «Hoy». Dinero: una prueba por comportamiento, contra la base del banco, por las llamadas de las pantallas.
(L68c-d4-1) Booking con tarjeta virtual sin cobrar, en casa, con dinero del huésped en Caja Mayor («No»): «Pago» decía
solo lo del huésped (Esperado 264 · Recibido 20 · Pendiente 44) con la ficha y «Hoy» en 244. Ahora dice 244, la tarjeta
(`card_due`) y el huésped (`guest_due`, 44) por separado, como sin dinero en Caja; `due` (lo del enlace) sigue en 44.
(68N-11 §5) La 2.ª habitación de un grupo antes de que el grupo pague: «Todavía debe» pintaba `due`, con las noches que
paga la principal (`covered`), y la principal y ella sumaban más que la reserva. Ahora dice lo de la ficha (`own_due`), y
lo que paga la principal, aparte (`covered`, `covered_by`); `due` (lo que la asegura y su enlace) no cambia."""

from __future__ import annotations

import json

import frappe
from frappe.utils import flt
from kamra import api, channel_payments
from kamra.folio import open_folio

from kamra_uy.booking.tests import test_varias_habitaciones as hr524
from kamra_uy.caja import api as caja
from kamra_uy.caja.tests import test_tarjeta_acortada as ta
from kamra_uy.payments.tests.fixtures import PROP as WPROP


def pago(x: str) -> dict:
	"""Lo que dice «Pago de la reserva» de `x`: su cifra («Todavía debe», `still_due` o `due`), `due` y lo demás."""
	from kamra.group_deposit import deposit_state

	frappe.local.document_cache = {}
	dep = deposit_state(frappe.get_doc("Reservation", x))
	return {**dep, "dice": round(flt(dep.get("still_due", dep["due"])), 2)}


def ficha(x: str) -> dict:
	frappe.local.document_cache = {}
	return api.reservation_detail(x)["money"]


def hoy(prop: str, day, x: str) -> float | None:
	snap = api.front_desk_snapshot(prop, date=str(day))
	row = next((r for g in ("arrivals", "in_house") for r in snap.get(g) or [] if isinstance(r, dict) and r["name"] == x),
	           None)
	return round(flt(row["balance_due"]), 2) if row else None


class TestPagoDiceLaFichaConTarjeta(ta.TestTarjetaAcortada):
	"""(L68c-d4-1) Los montajes de `TestTarjetaAcortada`; sus pruebas, en su módulo (abajo se quitan de esta clase)."""

	def test_with_the_card_still_to_charge_and_the_guests_money_in_caja_pago_says_what_the_page_says(self):
		"""Booking, 200 por 3 noches con tarjeta virtual, con el anticipo entero que pide el hotel (como dev): residente y
		extranjero; con la limpieza (40) y sin ella; suelta y principal de un grupo con otra por llegar; antes de llegar y en
		casa; la tarjeta por cobrar o cobrada en Kamra con su marca; del huésped en Caja Mayor con «No» nada, una parte o todo
		lo suyo. «Pago» dice lo que la ficha y «Hoy»; con la tarjeta por cobrar, su parte (`card_due`) y la del huésped
		(`guest_due`) suman esa cifra, y `due` (lo del enlace y del aviso) sigue siendo lo del huésped en casa."""
		for resident in (True, False):
			for apart in (True, False):
				for room in ("suelta", "principal"):
					for x_in in (False, True):
						for card in ("por cobrar", "cobrada"):
							for caja_part in ("nada", "parte", "todo"):
								self.check_card(resident, apart, room, x_in, card, caja_part)

	def check_card(self, resident, apart, room, x_in, card, caja_part) -> None:
		with self.subTest(resident=resident, apart=apart, room=room, x_in=x_in, card=card, caja=caja_part):
			frappe.db.savepoint("ut_68n12a")
			try:
				self.full_advance()
				x = self.booking(resident=resident, extra_guest=False, sold=True)
				self.platform_sold(x)
				if apart:
					self.apart(x, "limpieza")
				self.place(x, room)
				if x_in:
					api.check_in(x, room=self.room)
				left = round(channel_payments.card_due(x), 2)
				own = round(flt(ficha(x)["due"]) - left, 2)
				amount = {"nada": 0.0, "parte": round(own / 2, 2), "todo": own}[caja_part]
				if amount <= 0 and caja_part != "nada":
					return  # nada suyo que pagar (extranjero sin limpieza): es el caso «nada»
				if amount:
					caja.save_movement(json.dumps({"reservation": x, "amount": f"{amount:.2f}", "currency": "USD",
					                               "payment_method": "Efectivo", "resident": "Sí" if resident else "No",
					                               "virtual_card": "No"}))
				if card == "cobrada":
					api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", left, kind="Payment",
					                      idempotency_key=f"virtual-card:n12{frappe.generate_hash(length=8)}")
				m, p = ficha(x), pago(x)
				card_left = round(channel_payments.card_due(x), 2)
				shown = (round(flt(m["due"]), 2), hoy(ta.PROP, ta.d(0), x), p["dice"])
				print("68N-12a", x, json.dumps({"ficha": m.get("due"), "hoy": shown[1], "pago": p}, default=str)[:700])
				self.assertEqual(shown, (round(own - amount + card_left, 2),) * 3)
				if card_left > 0.005 and x_in:
					# en casa, la tarjeta y el huésped por separado, como sin dinero en Caja; el enlace, lo del huésped
					self.assertEqual((round(flt(p.get("card_due")), 2), round(flt(p.get("guest_due")), 2), round(flt(p["due"]), 2)),
					                 (card_left, round(own - amount, 2), round(own - amount, 2) if amount else p["dice"]))
			finally:
				frappe.db.rollback(save_point="ut_68n12a")
				frappe.local.document_cache = {}
				self.full_advance(0)


class TestPagoDiceLaFichaEnGrupo(hr524.TestVariasHabitaciones):
	"""(68N-11 §5) Las ayudas de HR-524B (reservar por la web, pagar por el aviso); sus pruebas, en su módulo."""

	def policy(self, advance: int | None, cleaning: float) -> None:
		values = {"cleaning_fee": cleaning, "pets_allowed": 0, "pet_charge": 0}
		values.update({"booking_payment_mode": "Advance percent", "advance_percent": advance} if advance else
		              {"booking_payment_mode": "Full online", "advance_percent": 0})
		frappe.db.set_value("Property", WPROP, values)
		frappe.clear_document_cache("Property", WPROP)
		self.addCleanup(frappe.clear_document_cache, "Property", WPROP)

	def test_the_other_rooms_of_a_group_say_their_own_and_apart_what_the_main_room_pays(self):
		"""La web de Uruguay (`book`, `book_rooms`): 1, 2 y 3 habitaciones; residente y extranjero; con limpieza (40) y sin
		ella; pago entero, anticipo del 30 % y del 99 %. Antes de que el grupo pague, «Pago» de cada habitación que no es la
		principal dice lo de su ficha y «Hoy» (lo suyo, `own_due`), y aparte lo que paga la principal (`covered`,
		`covered_by` = los de la ficha); su `due` (lo que la asegura, su enlace) no cambia. Con el pago entero, la principal
		también dice lo de su ficha y entre todas suman la reserva; pagada, todas dicen 0. Con una habitación, como antes."""
		for rooms in ([(self.trp, 2)], [(self.trp, 2), (self.dbl, 2)], [(self.dbl, 2), (self.trp, 3), (self.apt, 4)]):
			for resident in ("1", "0"):
				for cleaning in (40.0, 0.0):
					for advance in (None, 30, 99):
						self.check_group(rooms, resident, cleaning, advance)

	def check_group(self, rooms, resident, cleaning, advance) -> None:
		with self.subTest(rooms=len(rooms), resident=resident, cleaning=cleaning, advance=advance):
			frappe.db.savepoint("ut_68n12b")
			try:
				self.policy(advance, cleaning)
				if len(rooms) == 1:
					(rt, guests), = rooms
					out = self.book_one(rt, guests, resident=resident)
					names = [out["reservation"]]
				else:
					out = self.book_rooms(rooms, resident=resident)
					names = [r.name for r in self.rooms_of(out)]
				main = out["reservation"]
				total = round(sum(flt(frappe.db.get_value("Reservation", n, "amount_after_tax")) for n in names), 2)
				said = {}
				for n in names:
					m, p = ficha(n), pago(n)
					said[n] = p["dice"]
					print("68N-12b", n[-5:], n == main, json.dumps({"ficha": {k: m.get(k) for k in (
						"due", "covered", "covered_by")}, "hoy": hoy(WPROP, self.ci, n), "pago": p}, default=str)[:600])
					if n == main:
						if len(names) > 1:  # de dónde sale lo que «Pago» de la principal da por tenido (lo del FIN, §3)
							from kamra.group_deposit import _billed_of_its_total, main_room_has
							print("68N-12b-main", n[-5:], main_room_has(out["group_booking"]), _billed_of_its_total(n))
						if not advance:
							self.assertEqual(p["dice"], round(flt(m["due"]), 2), n)
						self.assertNotIn("covered_by", p)
						continue
					self.assertEqual((p["dice"], hoy(WPROP, self.ci, n)), (round(flt(m["due"]), 2),) * 2, n)
					self.assertEqual((round(flt(p.get("covered")), 2), p.get("covered_by")),
					                 (round(flt(m["covered"]), 2), m["covered_by"]), n)
					self.assertEqual(m["covered_by"], {"reservation": main}, n)
					# `due` sigue contando lo que paga la principal: lo que la asegura y lo de su enlace
					self.assertEqual(round(flt(p["due"]), 2), round(min(flt(p["expected"]), flt(m["due"]) + flt(m["covered"])), 2), n)
				if len(names) == 1:
					self.assertNotIn("still_due", pago(main))
				if not advance:
					self.assertEqual(round(sum(said.values()), 2), total)
					self.assertEqual(self.pay(main, out["advance_due"])["status"], "Applied")
					self.assertEqual({n: pago(n)["dice"] for n in names}, dict.fromkeys(names, 0.0))
			finally:
				frappe.db.rollback(save_point="ut_68n12b")
				frappe.local.document_cache = {}


for _cls, _base in ((TestPagoDiceLaFichaConTarjeta, ta.TestTarjetaAcortada),
                    (TestPagoDiceLaFichaEnGrupo, hr524.TestVariasHabitaciones)):
	for _name in [n for n in vars(_base) if n.startswith("test")]:
		setattr(_cls, _name, None)  # las de su clase, en su módulo y no otra vez aquí
