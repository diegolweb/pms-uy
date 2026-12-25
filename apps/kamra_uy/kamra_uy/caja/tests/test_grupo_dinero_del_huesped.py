"""Revisión 68u de la unión del lote 68 (68N-8): dos errores de dinero de antes, en un grupo con la tarjeta virtual de
Booking. Dinero: una prueba por comportamiento, contra la base del banco, con los montajes de `test_tarjeta_acortada` y
`test_tarjeta_antes_de_llegar` (sus pruebas no se repiten aquí).
(🟠 1) La principal «Room only» con 100 de más en la cuenta del GRUPO (la otra habitación pagada ahí y cancelada, no
presentada o por llegar): el residente pagaba su IVA dos veces. Con «No», los 20 del IVA pagados en Caja no pagaban nada y la
salida se los pedía otra vez (devolvía 100 y cobraba 20: 80 de neto, con la ficha y «Hoy» en 100), y «Pago» los dejaba de
contar al llegar (220 antes, 200 en casa). Con «Sí», la tarjeta pagaba solo su parte y no el IVA (D-HR-181, pregunta 4: el
cobro de la tarjeta ya lleva el IVA dentro). Lo de más del grupo es del grupo, no lo que el huésped pagó de más que lo suyo.
(🟠 2) «No», en grupo, con «parte» del anticipo y acortada antes de llegar por debajo de lo que vendió la plataforma (5 → 2):
antes de llegar la ficha y «Hoy» daban al huésped lo de más de su dinero en Caja, y en casa y la salida, a la cuenta del grupo
(D-HR-165/175)."""

from __future__ import annotations

import frappe
from frappe.utils import flt

from kamra import api, night_audit
from kamra.folio import open_group_folio
from kamra_uy.caja.tests import test_tarjeta_acortada as ta
from kamra_uy.caja.tests import test_tarjeta_antes_de_llegar as tl
from kamra_uy.caja.tests.test_tarjeta_acortada import d


class TestGrupoDineroDelHuesped(tl.TestTarjetaAntesDeLlegar):
	"""Los montajes de las dos clases de arriba; sus pruebas, en sus módulos (abajo se quitan de esta clase)."""

	def each(self, tag: str, run) -> None:
		"""Un caso, con su vuelta atrás: los casos no se ven entre sí."""
		with self.subTest(tag):
			frappe.db.savepoint("ut_68n8")
			try:
				run()
			finally:
				frappe.db.rollback(save_point="ut_68n8")
				frappe.local.document_cache = {}
				self.full_advance(0)
				frappe.clear_document_cache("Room Type", self.rt)
				self.forget_rates()
				self.day(0)

	def leaves(self, x: str, day: int) -> tuple[float, float]:
		"""Lo que dice la salida (pide menos devuelve) y, hecho eso, lo que queda en la cuenta del huésped."""
		said = self.said(self.leaving(x, day))
		return said, self.out(x)

	# --- (🟠 1) el IVA del residente, una vez -------------------------------------------------------------------------

	def group_over(self, yes: bool, resident: bool, before: bool, extra: bool, other_then: str) -> dict:
		"""Booking, 200 por 3 noches (220 con el IVA del residente), la principal «Room only» de un grupo con otra de 300 por
		llegar; la tarjeta cobrada en Caja con «Sí», o en Kamra con lo del huésped en Caja con «No»; 400 en la cuenta del
		grupo (la otra y 100 de más) y, con `extra`, 50 de más del huésped en la suya. La otra se cancela, no se presenta o
		sigue por llegar; la principal entra antes (`before` False) o después. Lo que dicen las pantallas antes y en casa, y
		la salida."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if yes:
			self.yes_in_caja(x, resident, kamra_first=False)
		else:
			self.card_in_kamra(x)
		other = self.waiting_room(x, main=x)
		group = open_group_folio(frappe.db.get_value("Reservation", x, "group_booking"))
		api.add_folio_payment(group, "Cash", 400.0, kind="Payment")
		if extra:
			self.pay(x, 50.0)
		if not before:
			api.check_in(x, room=self.room)
		if other_then == "cancela":
			api.cancel_reservation(other, reason="UT")
		elif other_then == "no viene":
			night_audit.eod_mark_no_show(other)
		frappe.local.document_cache = {}
		first = self.screens(x)
		if before:
			api.check_in(x, room=self.room)
		now = self.screens(x)
		said, left = self.leaves(x, 3)
		return {"antes": first, "en_casa": now, "salida": said, "queda": left}

	def test_the_main_room_s_guest_pays_their_tax_once_with_the_group_s_bill_having_money_over(self):
		for other_then in ("cancela", "no viene", "por llegar"):
			for yes in (False, True):
				for resident in (True, False):
					for before in (False, True):
						for extra in (False, True):
							tag = f"{other_then} {'Sí' if yes else 'No'} res={int(resident)} antes={int(before)} mas50={int(extra)}"

							def run(yes=yes, resident=resident, before=before, extra=extra, other_then=other_then, tag=tag):
								got = self.group_over(yes, resident, before, extra, other_then)
								a, b = got["antes"], got["en_casa"]
								# la ficha, «Hoy» y «Por cobrar», y la salida: la misma cifra, antes y después de llegar
								self.assertEqual((a["ficha"], a["hoy"]), (b["ficha"], b["hoy"]), tag)
								self.assertEqual(b["ficha"], b["hoy"], tag)
								# con la otra por llegar, la principal no es la última: lo de más del grupo (100) se queda en la
								# cuenta del grupo hasta la salida de la última, y la ficha lo dice ya en la principal (de antes:
								# en el FIN de 68N-8). Lo del huésped, lo mismo
								grupo = 100.0 if other_then == "por llegar" else 0.0
								self.assertEqual(got["salida"], round(b["ficha"] + grupo, 2), tag)
								self.assertEqual(got["queda"], 0.0, tag)
								# «Pago» cuenta lo pagado igual antes y en casa: con «No», también lo del huésped en Caja
								self.assertEqual(a["pago"], b["pago"], tag)
								if other_then != "por llegar" and not extra:
									# 100 de más del grupo, y el IVA del residente pagado una vez: con lo suyo en Caja («No»)
									# o con la tarjeta («Sí», que lo lleva dentro: D-HR-181)
									self.assertEqual(got["salida"], -100.0, tag)
									self.assertEqual(b["pago"], (0.0, 220.0 if resident else 200.0), tag)

							self.each(tag, run)

	# --- (🟠 2) «No», en grupo, acortada antes de llegar por debajo de lo que vendió la plataforma ---------------------

	def cut_below_the_sale(self, yes: bool, resident: bool, room: str, paid: str) -> dict:
		"""Booking, 200 por 3 noches, con la limpieza que el hotel cobra aparte, en un grupo («principal», o la otra es la
		principal); la tarjeta cobrada en Caja con «Sí», o en Kamra con lo del huésped en Caja con «No»; alargada a 5 noches
		antes de llegar, el huésped paga lo que pide la ficha («todo») o 50 («parte»), y «Cambiar fechas» la deja en 2."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		self.apart(x, "limpieza")
		self.place(x, room, x_in=False)
		if yes:
			self.yes_in_caja(x, resident, False)
		else:
			self.card_no_in_caja(x)
		self.full_advance()
		frappe.db.set_value("Room Type", self.rt, "base_price", 210)
		frappe.clear_document_cache("Room Type", self.rt)
		api.amend_stay(x, d(0), d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		self.pay(x, {"todo": asked, "parte": 50.0}[paid])
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		frappe.local.document_cache = {}
		first = self.screens(x)
		api.check_in(x, room=self.room)
		now = self.screens(x)
		said, left = self.leaves(x, 2)
		return {"antes": first, "en_casa": now, "salida": said, "queda": left}

	def test_cut_below_the_platform_s_sale_before_arrival_the_page_says_where_the_guest_s_money_over_goes(self):
		for yes in (False, True):
			for resident in (True, False):
				for room in ("principal", "no principal"):
					for paid in ("parte", "todo"):
						tag = f"{'Sí' if yes else 'No'} res={int(resident)} {room} {paid}"

						def run(yes=yes, resident=resident, room=room, paid=paid, tag=tag):
							got = self.cut_below_the_sale(yes, resident, room, paid)
							a, b = got["antes"], got["en_casa"]
							# antes de llegar, lo que dicen en casa; y «Hoy» (con lo que vuelve a la tarjeta), lo que hace la salida
							self.assertEqual((a["ficha"], a["hoy"], a["pago"]), (b["ficha"], b["hoy"], b["pago"]), tag)
							self.assertEqual(got["salida"], b["hoy"], tag)
							self.assertEqual(got["queda"], 0.0, tag)
							if not yes and resident and paid == "parte":
								# lo de más de su dinero en Caja paga la otra habitación (D-HR-165/175): nada al huésped, y a
								# la tarjeta lo que trajo de más que las 2 noches
								self.assertEqual((a["ficha"], a["hoy"]), (0.0, -66.66), tag)

						self.each(tag, run)


# las pruebas de las clases de arriba corren en sus módulos: aquí, solo las de esta
for _name in [n for n in (*vars(ta.TestTarjetaAcortada), *vars(tl.TestTarjetaAntesDeLlegar)) if n.startswith("test_")]:
	setattr(TestGrupoDineroDelHuesped, _name, None)
