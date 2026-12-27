"""Medida b del lote 68 en dev (68N-7): lo que dicen la ficha, «Hoy», «Por cobrar» y «Pago» de una reserva de Booking con
tarjeta virtual cobrada en Caja Mayor, frente a lo que hace su salida. Dinero: una prueba por comportamiento, contra la base
del banco, con los ayudantes de `test_tarjeta_acortada` (sus pruebas no se repiten aquí).
(35) L68b-d-3: residente, «Sí» de 200, alargada, anticipo de lo que pide la ficha y «Cambiar fechas» de vuelta a las noches de
la plataforma, ANTES de llegar: la ficha y «Por cobrar» daban pagado 968 y devolver 704 (lo bueno, 462, lo que dicen la
salida y, tras el check-in, todas), y la línea de Caja contaba 462 de un movimiento de 200 cuando el «Sí» salda 220: antes de
llegar el saldo se para en 0, y lo que el huésped pagó de más que el total se perdía en la cuenta de lo que salda el «Sí».
(36) L68b-d-1: la principal de un grupo («Room only»), con lo que el huésped pagó en Kamra antes del «Sí» (el IVA de las
noches de la plataforma), y la otra habitación del grupo que no vino con su cargo sin pagar: la ficha, «Hoy» y «Por cobrar»
decían devolverle 20 al huésped, y la salida se los pasa al cargo de la otra.
(37) L68b-d-4: acortada a 1 noche (66,67 + IVA), la ficha daba `total` 117,337, con tres decimales."""

from __future__ import annotations

import json
import re

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, night_audit
from kamra.folio import open_folio
from kamra_uy.caja.tests import test_tarjeta_acortada as ta
from kamra_uy.caja.tests.test_tarjeta_acortada import PROP, d


class TestTarjetaAntesDeLlegar(ta.TestTarjetaAcortada):
	"""Los montajes de `TestTarjetaAcortada`; sus pruebas, en su módulo (abajo se quitan de esta clase)."""

	def screens(self, x: str) -> dict:
		"""Lo que dicen la ficha, «Hoy» («Por cobrar») y «Pago de la reserva», con signo (más, a cobrar al huésped; menos, a
		devolverle), y lo pagado de la ficha y la línea de Caja (lo que salda el movimiento), antes de llegar o en casa."""
		from kamra.group_deposit import deposit_state

		frappe.local.document_cache = {}
		detail = api.reservation_detail(x)
		c = detail.get("collection") or {}
		ficha = round(flt(c.get("due")), 2) if c.get("state") == "to_collect" else -round(flt(c.get("guest_refund")), 2)
		# «Hoy» puede dar dos líneas de la reserva: lo de su cuenta y lo del huésped que vuelve de Caja Mayor (`outside_back`)
		hoy = round(sum((-1 if r["state"] == "refund" else 1) * flt(r["amount"])
		                for r in channel_payments.to_collect(PROP)["rows"]
		                # lo que sobra al grupo en Caja no lo devuelve la salida: lo dice (`settled_left`, 74A)
		                if r["name"] == x and not (r["outside"] or {}).get("left")), 2)
		dep = deposit_state(frappe.get_doc("Reservation", x))
		money = detail["money"]
		return {"ficha": ficha, "hoy": hoy, "pago": (round(flt(dep.get("due")), 2), round(flt(dep.get("paid")), 2)),
		        "pagado": round(flt(money.get("paid")), 2), "caja": round(flt((money.get("outside") or {}).get("amount")), 2)}

	@staticmethod
	def said(ctx: dict) -> float:
		"""Lo que pide la salida menos lo que devuelve: de la cuenta y, con «No», lo del huésped en Caja Mayor que la salida
		dice que vuelve a él (su aviso `settled_after_card`; no lo devuelve sola)."""
		back = sum(flt(m.group(1).replace(".", "").replace(",", ".")) for n in ctx.get("notices") or ()
		           if n["code"].startswith("settled_after_card_") and (m := re.search(r"US\$([\d.]+,\d{2})", n["message"])))
		return round(sum(y["amount"] for y in ctx["collect"]) - sum(y["amount"] for y in ctx["refunds"]) - back, 2)

	def out(self, x: str) -> float:
		"""Hace lo que dice la salida y saca la reserva: el saldo que queda en su cuenta."""
		ctx = self.leaving(x, self.now)
		for y in ctx["collect"]:
			api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
			                      kind="Payment")
		return self.leave(x, self.leaving(x, self.now))

	# --- (35) «Cambiar fechas» antes de llegar ----------------------------------------------------------------------------

	def card_no_in_caja(self, x: str) -> None:
		"""«No»: la tarjeta virtual cobrada en Kamra con su marca, y lo demás que pide la ficha (el IVA del residente, la
		limpieza), del huésped, en Caja Mayor."""
		self.card_in_kamra(x)

	def back_before(self, resident: bool, room: str, apart: bool, yes: bool, kamra_first: bool, paid: str) -> tuple:
		"""Booking, 200 por 3 noches con tarjeta virtual; las noches del hotel valen 210 (más que las de la plataforma, como en
		dev); la tarjeta cobrada en Caja con «Sí» (con `kamra_first`, lo demás de la ficha antes en Kamra) o en Kamra con «No»;
		alargada a 5 noches antes de llegar, el huésped paga lo que pide la ficha («todo»), 50 («parte») o nada, y vuelve a 3
		con «Cambiar fechas». Devuelve la reserva, lo que pagó el huésped en Kamra (sin la tarjeta) y lo que es suyo."""
		tax = 1.1 if resident else 1.0
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if apart:
			self.apart(x, "limpieza")
		self.place(x, room, x_in=False)
		if yes:
			self.yes_in_caja(x, resident, kamra_first)
		else:
			self.card_no_in_caja(x)
		self.full_advance()
		first = round(ta.saldo.guest_paid_of([x])[x], 2) if yes else 0.0
		frappe.db.set_value("Room Type", self.rt, "base_price", 210)
		frappe.clear_document_cache("Room Type", self.rt)
		api.amend_stay(x, d(0), d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		pay = {"todo": asked, "parte": 50.0, "nada": 0.0}[paid]
		if pay:
			self.pay(x, pay)
		api.amend_stay(x, d(0), d(3), confirm_price=1)
		frappe.local.document_cache = {}
		return x, round(first + pay, 2), round((40.0 if apart else 0.0) * tax, 2)

	def test_new_dates_before_arrival_say_what_the_check_out_gives_back_before_and_after_arriving(self):
		"""(35) L68b-d-3: la tarjeta cobrada en Caja con «Sí», alargada a 5 noches de 210 antes de llegar, el anticipo de lo
		que pide la ficha y de vuelta a 3 con «Cambiar fechas»: ANTES de llegar, la ficha, «Hoy», «Por cobrar» y «Pago» dicen
		devolver lo que pagó de más que lo suyo (462 al residente con la limpieza), como dicen tras el check-in y como hace la
		salida; pagado = lo del huésped + lo de la plataforma (220 o 200) y la línea de Caja, lo que salda el «Sí» (220), no
		462. Con «No» (la tarjeta en Kamra y lo del huésped en Caja), antes y después de llegar dicen lo mismo, y la salida.
		Residente y extranjero, suelta, principal y no principal, con y sin la limpieza, lo de la ficha en Kamra antes del «Sí»
		o no, el huésped con todo, parte o nada pagado; sale a 0. La principal con la otra por llegar recibe eso menos lo que
		su dinero paga de la otra, que va a la cuenta del grupo: la otra lo da por pagado, antes y después de esa salida (69A)."""
		for yes in (True, False):
			for resident in (True, False):
				for room in ("suelta", "principal", "no principal"):
					for apart in (True, False) if yes else (True,):
						for kamra_first in (False, True) if yes and (resident or apart) else (False,):
							for paid in ("todo", "parte", "nada") if yes else ("todo", "nada"):
								self.check_back_before(resident, room, apart, yes, kamra_first, paid)

	def other_owes(self, x: str) -> float:
		"""Lo que dice deber la ficha de la otra habitación del grupo de `x`."""
		frappe.local.document_cache = {}
		group = frappe.db.get_value("Reservation", x, "group_booking")
		other = frappe.db.get_value("Reservation", {"group_booking": group, "name": ("!=", x)})
		return round(flt(api.reservation_detail(other)["money"]["due"]), 2)

	def check_back_before(self, resident, room, apart, yes, kamra_first, paid) -> None:
		with self.subTest(yes=yes, resident=resident, room=room, apart=apart, kamra_first=kamra_first, paid=paid):
			frappe.db.savepoint("ut_68n7a")
			try:
				x, pay, own = self.back_before(resident, room, apart, yes, kamra_first, paid)
				platform = 220.0 if resident else 200.0
				main = room == "principal"
				before = self.screens(x)
				owes = [self.other_owes(x)] if main else []
				api.check_in(x, room=self.room)
				after = self.screens(x)
				owes += [self.other_owes(x)] if main else []
				ctx = self.leaving(x, 3)
				salida = self.said(ctx)
				print("68N-7a", x, json.dumps({"antes": before, "en_casa": after, "salida": salida, "otra": owes}, default=str))
				said = (before["ficha"], before["hoy"], before["pago"], before["pagado"])
				self.assertEqual(said, (after["ficha"], after["hoy"], after["pago"], after["pagado"]))
				self.assertEqual((before["ficha"], after["ficha"]), (salida, salida))
				if yes:
					# de lo que pagó de más, la principal no recibe lo que paga de la otra, por llegar: lo que cuesta (de un
					# residente, `place`: 300 y la limpieza, con su IVA) menos lo que su ficha dice deber (69A)
					kept = round((300.0 + (40.0 if apart else 0.0)) * 1.1 - owes[0], 2) if main else 0.0
					left = round(own - pay + kept, 2)  # más, a cobrar al huésped; menos, a devolverle
					self.assertEqual(said, (left, left, (max(0.0, left), round(pay + platform, 2)), round(pay + platform, 2)))
					self.assertEqual(before["caja"], platform)
				self.assertEqual(self.out(x), 0.0)
				self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
				if main:  # la otra dice deber lo mismo antes de llegar la principal, con ella en casa y cuando ya salió
					self.assertEqual([*owes, self.other_owes(x)], [owes[0]] * 3)
				if main and yes:  # y lo que la principal no recibió está en la cuenta del grupo
					bills = frappe.get_all("Folio", filters={"folio_type": "Group", "group_booking": frappe.db.get_value(
						"Reservation", x, "group_booking")}, pluck="balance")
					self.assertEqual(round(-sum(flt(b) for b in bills), 2), kept)
			finally:
				frappe.db.rollback(save_point="ut_68n7a")
				frappe.local.document_cache = {}
				self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
				frappe.clear_document_cache("Room Type", self.rt)
				self.day(0)

	# --- (36) la principal de un grupo y el cargo de la que no vino --------------------------------------------------------

	def main_with_fee(self, resident: bool, how: str, before: bool) -> tuple[str, str]:
		"""La principal («Room only») de un grupo, Booking con tarjeta virtual, y otra directa de 3 noches (300) sin pagar
		que no viene («No Show», con el cargo de toda la estancia) o se cancela con su cargo. Lo que el huésped de la
		principal pagó en Kamra de más: «iva», el IVA del residente antes del «Sí»; «fechas», alargada a 5 y el anticipo de lo
		que pide, y de vuelta a 3. Con `before`, la principal sigue por llegar mientras la otra se cancela."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		self.yes_in_caja(x, resident, kamra_first=how == "iva")
		other = self.waiting_room(x, main=x)
		if how == "fechas":
			self.full_advance()
			api.amend_stay(x, d(0), d(5), confirm_price=1)
			frappe.local.document_cache = {}
			self.pay(x, round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2))
			api.amend_stay(x, d(0), d(3), confirm_price=1)
			frappe.local.document_cache = {}
		if not before:
			api.check_in(x, room=self.room)
		if before or how == "fechas":
			api.cancel_reservation(other, reason="UT")
		else:
			self.day(1)
			night_audit.eod_mark_no_show(other)
		frappe.local.document_cache = {}
		return x, other

	def test_the_main_room_does_not_say_to_give_back_what_its_check_out_pays_the_fee_of_the_room_that_did_not_come(self):
		"""(36) L68b-d-1: la principal de un grupo («Room only»), con la tarjeta cobrada en Caja con «Sí» y dinero de su
		huésped de más (el IVA pagado en Kamra antes del «Sí», o las noches de «Cambiar fechas»), y la otra habitación, que no
		vino o se canceló, con su cargo sin pagar: la ficha, «Hoy» y «Por cobrar» dicen lo que hace la salida (si ese dinero
		paga el cargo de la otra, no se lo devuelven al huésped), antes y después de llegar; la salida sale a 0. Residente y
		extranjero, «No Show» y cancelada."""
		for resident in (True, False):
			for how in ("iva", "fechas") if resident else ("fechas",):
				for before in (False, True):
					with self.subTest(resident=resident, how=how, before=before):
						frappe.db.savepoint("ut_68n7b")
						try:
							x, other = self.main_with_fee(resident, how, before)
							first = self.screens(x)
							if before:
								api.check_in(x, room=self.room)
							now = self.screens(x)
							ctx = self.leaving(x, 3)
							salida = self.said(ctx)
							fee = round(flt(frappe.db.get_value("Folio", {"reservation": other, "folio_type": "Guest"},
							                                    "balance")), 2)
							print("68N-7b", x, json.dumps({"antes": first, "en_casa": now, "salida": salida, "cargo": fee,
							                               "ctx": self.money(ctx)}, default=str))
							self.assertEqual((first["ficha"], first["hoy"]), (now["ficha"], now["hoy"]))
							self.assertEqual((now["ficha"], now["hoy"]), (salida, salida))
							self.assertEqual(self.out(x), 0.0)
						finally:
							frappe.db.rollback(save_point="ut_68n7b")
							frappe.local.document_cache = {}
							self.full_advance(0)
							self.day(0)

	# --- (37) acortada a 1 noche ------------------------------------------------------------------------------------------

	def test_shortened_to_one_night_the_page_gives_its_total_to_the_cent(self):
		"""(37) L68b-d-4: acortada a 1 noche (66,67 + su IVA de residente, 73,34), con la limpieza, antes de llegar y en casa
		con la salida abierta, suelta y principal, «Sí» y en Kamra: la ficha da el total, lo pagado y lo que falta en
		céntimos (daba 117,337): 73,34 + 44."""
		for room in ("suelta", "principal"):
			for yes in (True, False):
				with self.subTest(room=room, yes=yes):
					frappe.db.savepoint("ut_68n7c")
					try:
						x = self.booking(resident=True, extra_guest=False, sold=True)
						self.platform_sold(x)
						self.apart(x, "limpieza")
						self.place(x, room, x_in=False)
						if yes:
							self.card_alone_in_caja(x, resident=True)
						else:
							self.card_no_in_caja(x)
						api.amend_stay(x, d(0), d(1), confirm_price=1)
						seen = [api.reservation_detail(x)["money"]]
						api.check_in(x, room=self.room)
						ctx = self.leaving(x, 0)
						seen.append(api.reservation_detail(x)["money"])
						print("68N-7c", x, json.dumps([{k: m.get(k) for k in ("total", "paid", "due")} for m in seen]))
						for m in seen:
							for k in ("total", "paid", "due"):
								self.assertEqual(flt(m.get(k)), round(flt(m.get(k)), 2), k)
						self.assertEqual([flt(m.get("total")) for m in seen], [117.34, 117.34])
						self.assertTrue(ctx is not None)
					finally:
						frappe.db.rollback(save_point="ut_68n7c")
						frappe.local.document_cache = {}
						self.day(0)


# las pruebas de `TestTarjetaAcortada` corren en su módulo: aquí, solo las de arriba
for _name in [n for n in vars(ta.TestTarjetaAcortada) if n.startswith("test_")]:
	setattr(TestTarjetaAntesDeLlegar, _name, None)
