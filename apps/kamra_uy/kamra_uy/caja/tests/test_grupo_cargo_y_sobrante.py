"""L68c-d-1 de la medida en dev del lote 68 (68N-10): un grupo con dinero de más en la cuenta del GRUPO y un cargo sin
pagar en la cuenta de la habitación. La salida hace las dos cosas por separado: cobra el cargo en la cuenta de la habitación
y devuelve lo que sobra de la cuenta del grupo. Las pantallas los restaban entre sí: en dev (RES-2026-01627, «Sí», residente,
la limpieza de 44 sin pagar y 100 de más en el grupo) la ficha decía saldo 0, «Hoy» -56, «Por cobrar» solo «devolver 100» y
el enlace «no hay nada pendiente», y la salida cobró 44 y devolvió 100. Quien siguiera la ficha o «Por cobrar» devolvía 100 y
no pedía los 44. Ahora todas dicen lo que hará la salida, con sus dos partes; lo que hace la salida no cambia.
Dinero: una prueba, con los montajes de `test_tarjeta_acortada` y `test_tarjeta_antes_de_llegar` (sus pruebas no se repiten
aquí). Con la otra habitación por llegar, la salida de esta no devuelve lo del grupo, y la principal de un grupo cuya principal
ya no viene no dice lo que devuelve su salida: eso es de 68N-9 (`Position.told_on`), y aquí se mira solo lo que se cobra."""

from __future__ import annotations

import json
import uuid

import frappe
from frappe.utils import flt
from kamra import api, channel_payments, night_audit
from kamra.folio import open_folio, open_group_folio

from kamra_uy.caja import api as caja
from kamra_uy.caja.tests import test_tarjeta_acortada as ta
from kamra_uy.caja.tests import test_tarjeta_antes_de_llegar as tl
from kamra_uy.caja.tests.test_tarjeta_acortada import PROP


class TestGrupoCargoYSobrante(tl.TestTarjetaAntesDeLlegar):
	"""Los montajes de las dos clases de arriba; sus pruebas, en sus módulos (abajo se quitan de esta clase)."""

	def each(self, tag: str, run) -> None:
		"""Un caso, con su vuelta atrás: los casos no se ven entre sí."""
		with self.subTest(tag):
			frappe.db.savepoint("ut_68n10")
			try:
				run()
			finally:
				frappe.db.rollback(save_point="ut_68n10")
				frappe.local.document_cache = {}
				self.full_advance(0)
				frappe.clear_document_cache("Room Type", self.rt)
				frappe.clear_document_cache("Property", PROP)
				self.forget_rates()
				self.day(0)

	def told(self, x: str) -> dict:
		"""Lo que dicen la ficha (su saldo y lo que devuelve), «Hoy», «Por cobrar» (lo que cobra y lo que devuelve), «Pago»
		y el enlace que ofrece la ficha (el que no lleva importe: el saldo que puede pedir)."""
		from kamra.group_deposit import deposit_state
		from kamra.payments import most_a_link_may_charge

		frappe.local.document_cache = {}
		detail = api.reservation_detail(x)
		c = detail.get("collection") or {}
		snap = api.front_desk_snapshot(property=PROP)
		hoy = next((flt(r.get("balance_due")) for g in ("arrivals", "in_house", "departures") for r in snap.get(g) or ()
		            if isinstance(r, dict) and r.get("name") == x), None)
		rows = [r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x]
		# lo que sobra al grupo en Caja no lo devuelve la salida: lo dice (`settled_left`, 74A)
		if (sobra := sum(flt(r["amount"]) for r in rows if (r["outside"] or {}).get("left"))) and flt(hoy) < 0:
			hoy = flt(hoy) + sobra
		rows = [r for r in rows if not (r["outside"] or {}).get("left")]
		folio = frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest", "status": "Open"}, "name")
		link = None
		if folio:
			left = most_a_link_may_charge(frappe.get_doc("Folio", folio))
			try:
				link = round(flt(api._guest_link_amount(x, left, 0.0) or left), 2)
			except frappe.ValidationError:  # nada que pedir: el enlace se niega («solo queda US$0,00»)
				link = 0.0
		return {"saldo": round(flt(detail["money"]["due"]), 2), "devolver": round(flt(c.get("guest_refund")), 2),
		        "hoy": round(flt(hoy), 2),
		        "cobrar": round(sum(flt(r["amount"]) for r in rows if r["state"] != "refund"), 2),
		        "devuelve": round(sum(flt(r["amount"]) for r in rows if r["state"] == "refund"), 2),
		        "pago": round(flt(deposit_state(frappe.get_doc("Reservation", x)).get("due")), 2), "enlace": link}

	def pays(self, x: str, how: str, resident: bool, what: str) -> None:
		"""La tarjeta: «Sí», cobrada sola en Caja; «No», en Kamra, con lo del huésped que no es el cargo en Caja; «sin»,
		sin cobrar. El cargo queda sin pagar."""
		if how == "Sí":
			return self.card_alone_in_caja(x, resident)
		if how == "No":
			card = round(channel_payments.card_due(x), 2)
			guest = round(flt(api.reservation_detail(x)["money"]["due"]) - card - self.APART[resident].get(what, 0.0), 2)
			if guest > 0.02:
				caja.save_movement(json.dumps({"reservation": x, "amount": f"{guest:.2f}", "currency": "USD",
				                               "payment_method": "Tarjeta", "resident": "No", "virtual_card": "No"}))
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", card, kind="Payment",
			                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")

	def charge_and_over(self, what: str, how: str, resident: bool, main: bool, other_then: str, over: float) -> dict:
		"""Booking, 200 por 3 noches con tarjeta virtual, en un grupo «Room only» con otra directa de 300 por llegar; esta
		es la principal o la otra lo es (`main`); el cargo de `what` sin pagar; la cuenta del grupo, con lo de la otra y
		`over` de más una vez cancelada o no presentada la otra (o sigue por llegar). Lo que dicen las pantallas antes de
		llegar y en casa, y lo que hace la salida: lo que cobra y lo que devuelve, de qué cuenta."""
		self.full_advance(100)
		x = self.booking(resident=resident, extra_guest=what == "huesped", sold=True)
		self.platform_sold(x)
		if what in ("limpieza", "mascota"):
			self.apart(x, what)
		self.pays(x, how, resident, what)
		other = self.waiting_room(x, main=x if main else None)
		group = frappe.db.get_value("Reservation", x, "group_booking")
		if not main:
			frappe.db.set_value("Group Booking", group, {"master_pays": "Room only", "master_reservation": other})
			frappe.local.document_cache = {}
		bill = open_group_folio(group)
		api.add_folio_payment(bill, "Cash", 450.0 if other_then != "por llegar" else 300.0 + over, kind="Payment")
		if other_then == "cancela":
			api.cancel_reservation(other, reason="UT")
		elif other_then == "no viene":
			night_audit.eod_mark_no_show(other)
		has = round(flt(frappe.db.get_value("Folio", bill, "balance")), 2)
		if other_then != "por llegar" and has < -over - 0.005:  # justo `over` de más, pagado lo que cuesta la otra
			api.refund_folio_payment(bill, round(-has - over, 2), "Cash", "UT")
		frappe.local.document_cache = {}
		first = self.told(x)
		api.check_in(x, room=self.room)
		if what == "restaurante":
			api.add_folio_charge(open_folio(frappe.get_doc("Reservation", x)), "Food & Beverage", "UT Restaurante", 44.0,
			                     gst_rate=0)
		now = self.told(x)
		card = round(channel_payments.card_due(x), 2) if how == "sin" else 0.0
		ctx = self.leaving(x, 3)
		kind = {y["folio"]: frappe.db.get_value("Folio", y["folio"], "folio_type") for y in ctx["refunds"]}
		return {"antes": first, "en_casa": now, "tarjeta": card,
		        "cobra": round(sum(y["amount"] for y in ctx["collect"]), 2),
		        "devuelve": round(sum(y["amount"] for y in ctx["refunds"] if kind[y["folio"]] == "Group"), 2),
		        "devuelve_suya": round(sum(y["amount"] for y in ctx["refunds"] if kind[y["folio"]] != "Group"), 2)}

	def test_the_screens_say_both_what_the_check_out_collects_and_what_it_gives_back_of_the_group_s_bill(self):
		cases = [(what, how, res, main, then, over)
		         for what in ("limpieza", "restaurante") for how in ("Sí", "No", "sin") for res in (True, False)
		         for main in (True, False) for then in ("cancela", "no viene", "por llegar") for over in (100.0, 30.0)]
		cases += [(what, how, res, main, "cancela", over)
		          for what in ("mascota", "huesped") for how in ("Sí", "No") for res in (True, False)
		          for main in (True, False) for over in (100.0, 30.0)]
		for what, how, resident, main, other_then, over in cases:
			tag = f"{what} {how} res={int(resident)} {'principal' if main else 'no principal'} {other_then} sobra={int(over)}"

			def run(what=what, how=how, resident=resident, main=main, other_then=other_then, over=over, tag=tag):
				got = self.charge_and_over(what, how, resident, main, other_then, over)
				a, b, collects = got["antes"], got["en_casa"], got["cobra"]
				# la salida: el cargo en la cuenta de la habitación, y lo del grupo de su cuenta, sin restarlos entre sí
				self.assertGreater(collects, 0.0, tag)
				self.assertEqual(got["devuelve_suya"], 0.0, tag)
				self.assertEqual(got["devuelve"], 0.0 if other_then == "por llegar" else over, tag)
				# en casa, la ficha, «Hoy», «Pago» y el enlace dicen lo que cobra: el enlace, lo del huésped (sin la tarjeta)
				self.assertEqual((b["saldo"], b["hoy"], b["pago"]), (collects, collects, collects), tag)
				self.assertEqual(b["enlace"], round(collects - got["tarjeta"], 2), tag)
				# «Por cobrar», lo que cobra (con la tarjeta sin cobrar, la tarjeta primero: lo del huésped, en la ficha)
				self.assertEqual(b["cobrar"], got["tarjeta"] or collects, tag)
				if main and other_then != "por llegar":
					# y lo que devuelve, en la ficha y en «Por cobrar», además de lo que cobra
					self.assertEqual((b["devolver"], b["devuelve"]), (over, over), tag)
				if what != "restaurante":
					# antes de llegar, lo mismo (el restaurante, apuntado ya en casa)
					self.assertEqual({k: a[k] for k in ("saldo", "hoy", "cobrar", "devuelve", "devolver", "pago")},
					                 {k: b[k] for k in ("saldo", "hoy", "cobrar", "devuelve", "devolver", "pago")}, tag)

			self.each(tag, run)

	# --- (68N-10b) sin nada suyo que cobrar: «Hoy» dice también lo que devuelve la salida de la cuenta del grupo --------

	def leaves_net(self, x: str, day: int) -> dict:
		"""Lo que hace la salida: lo que cobra, lo que devuelve (de la cuenta de la habitación y de la del grupo) y su neto."""
		ctx = self.leaving(x, day)
		kind = {y["folio"]: frappe.db.get_value("Folio", y["folio"], "folio_type") for y in ctx["refunds"]}
		cobra = round(sum(y["amount"] for y in ctx["collect"]), 2)
		devuelve = round(sum(y["amount"] for y in ctx["refunds"]), 2)
		return {"cobra": cobra, "devuelve": devuelve, "neto": round(cobra - devuelve, 2),
		        "grupo": round(sum(y["amount"] for y in ctx["refunds"] if kind[y["folio"]] == "Group"), 2)}

	def cut_short_with_group_over(self, how: str, resident: bool, paid: str) -> dict:
		"""La de la revisión de 68N-10 (r9/sonda9, B): Booking, la principal «Room only» de un grupo con otra directa por
		llegar, la limpieza aparte; la tarjeta con «Sí» (en Caja) o «No» (en Kamra, lo del huésped en Caja); a 5 noches y
		pagado todo o 50 («parte»), luego acortada a 2 antes de llegar por debajo de lo vendido; 400 en la cuenta del grupo y
		la otra cancelada. En casa, y la salida (solo devuelve: lo de la habitación y lo del grupo)."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		self.apart(x, "limpieza")
		other = self.waiting_room(x, main=x)
		if how == "Sí":
			self.yes_in_caja(x, resident, False)
		else:
			self.card_no_in_caja(x)
		self.full_advance()
		frappe.db.set_value("Room Type", self.rt, "base_price", 210)
		frappe.clear_document_cache("Room Type", self.rt)
		api.amend_stay(x, ta.d(0), ta.d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		self.pay(x, {"todo": asked, "parte": 50.0}[paid])
		api.amend_stay(x, ta.d(0), ta.d(2), confirm_price=1)
		api.add_folio_payment(open_group_folio(frappe.db.get_value("Reservation", x, "group_booking")), "Cash", 400.0,
		                      kind="Payment")
		api.cancel_reservation(other, reason="UT")
		api.check_in(x, room=self.room)
		return {"en_casa": self.told(x), **self.leaves_net(x, 2)}

	def own_paid_with_group_over(self, how: str, resident: bool, before: bool, extra: bool, other_then: str) -> dict:
		"""La de 68N-8 (test_grupo_dinero_del_huesped, la principal con lo suyo pagado): Booking, la principal «Room only» de
		un grupo con otra de 300 por llegar; la tarjeta con «Sí» (en Caja) o en Kamra; 400 en la cuenta del grupo (la otra y
		100 de más) y, con `extra`, 50 de más del huésped en la suya; la otra cancelada o no presentada, antes o después de
		que entre esta. En casa, y la salida."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if how == "Sí":
			self.yes_in_caja(x, resident, kamra_first=False)
		else:
			self.card_in_kamra(x)
		other = self.waiting_room(x, main=x)
		api.add_folio_payment(open_group_folio(frappe.db.get_value("Reservation", x, "group_booking")), "Cash", 400.0,
		                      kind="Payment")
		if extra:
			self.pay(x, 50.0)
		if not before:
			api.check_in(x, room=self.room)
		if other_then == "cancela":
			api.cancel_reservation(other, reason="UT")
		else:
			night_audit.eod_mark_no_show(other)
		if before:
			api.check_in(x, room=self.room)
		return {"en_casa": self.told(x), **self.leaves_net(x, 3)}

	def test_with_nothing_of_its_own_to_collect_hoy_says_what_goes_back_of_the_group_s_bill_too(self):
		"""Revisión de 68N-10, 🟠 1: quitar lo del grupo de la fila solo vale si a la habitación le queda algo suyo que cobrar.
		Sin nada, «Hoy» perdía lo que la salida devuelve de la cuenta del grupo (531,33 → 471,33; con «parte», −66 → −6; con
		lo suyo pagado, −100 → 0). «Hoy» dice lo que hace la salida; «Por cobrar» no cambia."""
		cases = [("acortada", how, res, paid) for how in ("Sí", "No") for res in (True, False) for paid in ("todo", "parte")]
		cases += [("pagada", how, res, before, extra, then) for how in ("Sí", "No") for res in (True, False)
		          for before in (False, True) for extra in (False, True) for then in ("cancela", "no viene")]
		for case in cases:
			tag = " ".join(str(c) for c in case)

			def run(case=case, tag=tag):
				if case[0] == "acortada":
					got = self.cut_short_with_group_over(*case[1:])
				else:
					got = self.own_paid_with_group_over(*case[1:])
				b = got["en_casa"]
				# la salida no cobra nada: solo devuelve, también lo de más de la cuenta del grupo
				self.assertEqual(got["cobra"], 0.0, tag)
				self.assertGreater(got["grupo"], 0.0, tag)
				# «Hoy», lo mismo que la salida, con lo del grupo dentro
				self.assertEqual(b["hoy"], got["neto"], tag)
				self.assertEqual(b["cobrar"], 0.0, tag)

			self.each(tag, run)

	# --- (68N-10c) «Por cobrar» devuelve lo que devuelve la salida, también lo del huésped que paga en Caja Mayor ---------

	def collect_list(self, x: str) -> tuple[float, float]:
		"""«Por cobrar», con signo (lo que cobra menos lo que devuelve): lo de la cuenta de la habitación y lo de la del
		grupo. Sin lo que le sobra al grupo en Caja, que la salida dice y no devuelve (74A)."""
		rows = [r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x and not (r["outside"] or {}).get("left")]
		kind = {r.get("folio"): frappe.db.get_value("Folio", r.get("folio"), "folio_type") if r.get("folio") else None
		        for r in rows}
		signed = [((-1 if r["state"] == "refund" else 1) * flt(r["amount"]), kind[r.get("folio")] == "Group") for r in rows]
		return round(sum(v for v, g in signed if not g), 2), round(sum(v for v, g in signed if g), 2)

	def card_with_group_over(self, how: str, resident: bool, paid: str, cut: bool, cargo: bool, main: bool) -> dict:
		"""Booking con tarjeta virtual en un grupo «Room only» con otra directa por llegar, esta la principal o la otra
		(`main`); con o sin la limpieza aparte; la tarjeta con «Sí» (en Caja) o «No» (en Kamra, lo del huésped en Caja);
		pagado todo o 50 («parte»); acortada antes de llegar por debajo de lo vendido (de 5 a 2 noches) o no; 400 en la
		cuenta del grupo y la otra cancelada. «Por cobrar» antes de llegar y en casa, y la salida."""
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if cargo:
			self.apart(x, "limpieza")
		other = self.waiting_room(x, main=x if main else None)
		group = frappe.db.get_value("Reservation", x, "group_booking")
		if not main:
			frappe.db.set_value("Group Booking", group, {"master_pays": "Room only", "master_reservation": other})
			frappe.local.document_cache = {}
		if how == "Sí":
			self.yes_in_caja(x, resident, False)
		else:
			self.card_no_in_caja(x)
		self.full_advance()
		if cut:
			frappe.db.set_value("Room Type", self.rt, "base_price", 210)
			frappe.clear_document_cache("Room Type", self.rt)
			api.amend_stay(x, ta.d(0), ta.d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		if paid == "parte" or asked > 0.02:
			self.pay(x, {"todo": asked, "parte": 50.0}[paid])
		if cut:
			api.amend_stay(x, ta.d(0), ta.d(2), confirm_price=1)
		api.add_folio_payment(open_group_folio(group), "Cash", 400.0, kind="Payment")
		api.cancel_reservation(other, reason="UT")
		frappe.local.document_cache = {}
		first = self.collect_list(x)
		api.check_in(x, room=self.room)
		frappe.local.document_cache = {}
		now = self.collect_list(x)
		return {"antes": first, "en_casa": now, "pantallas": self.told(x), **self.leaves_net(x, 2 if cut else 3)}

	def test_por_cobrar_gives_back_what_the_check_out_gives_back_with_the_guest_s_money_in_caja(self):
		"""68N-10c: con «No», residente y «parte», acortada, «Por cobrar» decía devolver 60 + 59,33 donde la salida devuelve
		60 + 66,66: los 7,33 que el dinero del huésped en Caja paga de lo suyo en la salida, y que vuelven luego con lo de la
		tarjeta. «Por cobrar» = la salida, antes de llegar y en casa."""
		cases = [(how, res, paid, cut, cargo, main) for how in ("Sí", "No") for res in (True, False)
		         for paid in ("parte", "todo") for cut in (True, False) for cargo in (True, False) for main in (True, False)]
		for case in cases:
			how, res, paid, cut, cargo, main = case
			tag = (f"{how} res={int(res)} {paid} {'acortada' if cut else 'entera'} {'limpieza' if cargo else 'sin cargo'} "
			       f"{'principal' if main else 'no principal'}")

			def run(case=case, tag=tag, main=main):
				got = self.card_with_group_over(*case)
				(own, group), grupo = got["en_casa"], got["grupo"]
				# lo de la habitación: lo que la salida cobra y devuelve de su cuenta
				self.assertEqual(own, round(got["neto"] + grupo, 2), tag)
				# lo del grupo: en la principal, lo que devuelve la salida. Cuando esta no es la principal, lo dice la
				# principal (cancelada) hasta 68N-9 (Position.told_on), que lo dice aquí: una u otra cifra, nunca otra
				self.assertIn(group, (-grupo,) if main else (-grupo, 0.0), tag)
				self.assertEqual(got["antes"], got["en_casa"], tag)
				if main:  # «Pago» y el enlace, lo que cobra la salida (pedían 7,33 que el dinero en Caja paga: revisión 68u2)
					b = got["pantallas"]
					self.assertEqual((b["pago"], b["enlace"]), (got["cobra"], got["cobra"]), tag)

			self.each(tag, run)

	# --- (revisión 68u2, 🟠 1) «No», acortada antes de llegar, la limpieza sin pagar y lo de más en la cuenta del grupo ----

	def cut_before_with_cleaning_and_group_over(self, resident: bool, main: bool, over: float) -> dict:
		"""(r11/sonda11, E) Booking con la tarjeta en Kamra («No», lo del huésped que no es la limpieza en Caja), en un grupo
		«Room only» con otra de 300, esta la principal o la otra; la limpieza sin pagar; la otra cancelada y `over` de más en
		la cuenta del grupo; acortada a una noche antes de llegar: la tarjeta trajo de más. En casa, y la salida."""
		self.full_advance(100)
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		self.apart(x, "limpieza")
		self.pays(x, "No", resident, "limpieza")
		other = self.waiting_room(x, main=x if main else None)
		group = frappe.db.get_value("Reservation", x, "group_booking")
		if not main:
			frappe.db.set_value("Group Booking", group, {"master_pays": "Room only", "master_reservation": other})
			frappe.local.document_cache = {}
		bill = open_group_folio(group)
		api.add_folio_payment(bill, "Cash", 450.0, kind="Payment")
		api.cancel_reservation(other, reason="UT")
		has = round(flt(frappe.db.get_value("Folio", bill, "balance")), 2)
		if has < -over - 0.005:
			api.refund_folio_payment(bill, round(-has - over, 2), "Cash", "UT")
		api.amend_stay(x, ta.d(0), ta.d(1), confirm_price=1)
		frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		return {"en_casa": self.told(x), **self.leaves_net(x, 1)}

	def test_cut_before_arrival_the_card_s_over_out_the_screens_say_the_cleaning_the_check_out_collects(self):
		"""Revisión 68u2, 🟠 1: «le queda algo suyo que cobrar» se mide con lo de más de la tarjeta fuera, como la salida. Con
		el saldo crudo (−82,66, con los 133,33 que la tarjeta trajo de más), «Hoy» decía −202,66 y la ficha 0 donde la salida
		cobra 30,67 (40 sin ser residente)."""
		for resident in (True, False):
			for main in (True, False):
				for over in (100.0, 30.0):
					tag = f"No res={int(resident)} {'principal' if main else 'no principal'} acortada antes limpieza +{int(over)}"

					def run(resident=resident, main=main, over=over, tag=tag):
						got = self.cut_before_with_cleaning_and_group_over(resident, main, over)
						b, collects = got["en_casa"], got["cobra"]
						self.assertGreater(collects, 0.0, tag)
						# la ficha, «Hoy», el enlace y «Por cobrar»: lo que cobra la salida
						self.assertEqual((b["saldo"], b["hoy"], b["enlace"], b["cobrar"]), (collects,) * 4, tag)
						if resident:  # «Pago» también. Sin ser residente dice 0, igual en 8b22b1504, bec8bbde0 y 427829ea3:
							# de antes, en FIN-68N10c.md
							self.assertEqual(b["pago"], collects, tag)

					self.each(tag, run)


# las pruebas de las clases de arriba corren en sus módulos: aquí, solo la de esta
for _name in [n for n in (*vars(ta.TestTarjetaAcortada), *vars(tl.TestTarjetaAntesDeLlegar)) if n.startswith("test_")]:
	setattr(TestGrupoCargoYSobrante, _name, None)
