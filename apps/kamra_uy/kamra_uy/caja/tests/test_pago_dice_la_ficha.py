"""68N-12: «Pago de la reserva» (`deposit_state`, lo que pinta DepositPanel: `still_due` y, sin él, `due`) dice lo mismo
que la ficha y «Hoy». Dinero: una prueba por comportamiento, contra la base del banco, por las llamadas de las pantallas.
(L68c-d4-1) Booking con tarjeta virtual sin cobrar, en casa, con dinero del huésped en Caja Mayor («No»): «Pago» decía
solo lo del huésped (Esperado 264 · Recibido 20 · Pendiente 44) con la ficha y «Hoy» en 244. Ahora dice 244, la tarjeta
(`card_due`) y el huésped (`guest_due`, 44) por separado, como sin dinero en Caja; `due` (lo del enlace) sigue en 44.
(68N-11 §5) La 2.ª habitación de un grupo antes de que el grupo pague: «Todavía debe» pintaba `due`, con las noches que
paga la principal (`covered`), y la principal y ella sumaban más que la reserva. Ahora dice lo de la ficha (`own_due`), y
lo que paga la principal, aparte (`covered`, `covered_by`); `due` (lo que la asegura y su enlace) no cambia.
(69B) Con anticipo, la principal pide todo lo que pidió la web (su limpieza, ya cargada y sin pagar, contaba como dinero
suyo: 451,70 de 495,70); y en casa con tarjeta virtual «Pago» dice lo que falta de la estancia con cualquier anticipo
(decía 0 con el del 0 %) y sin contar como pagado lo que la tarjeta trajo de más (decía 0 donde la salida cobra 40).
(89A) Lo que se pinta es `guest_pays` (kamra.guest_pays): lo que paga el huésped, igual en todos los canales y nunca sin la
comisión de la plataforma (Despegar decía 1.168 de 1.460); lo que se cobra a la tarjeta, aparte. `deposit_state` no cambia."""

from __future__ import annotations

import json

import frappe
from frappe.utils import flt
from kamra import api, channel_payments
from kamra.folio import open_folio, open_group_folio
from kamra.tests.audit_fixtures import d, make_room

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


	def test_in_house_pago_says_what_the_check_out_asks_whatever_the_advance_and_cut_short_or_not(self):
		"""(69B) Booking, 200 por 3 noches con tarjeta virtual: anticipo del 0, 30, 99 y 100 %; residente o no; con limpieza
		(40) o sin ella; la tarjeta por cobrar o cobrada en Kamra; del huésped en Caja («No») nada, una parte o todo lo suyo;
		acortada a una noche antes de llegar o no; suelta, principal de un grupo con la otra cancelada y 100 de más en su
		cuenta, o principal con otras dos por llegar (repartidas: cada par de valores sale). En casa, «Pago» = ficha = «Hoy»
		= lo que cobra la salida al huésped y a la tarjeta; antes de llegar, lo mismo con el anticipo entero."""
		rooms = ("suelta", "de más", "tres")
		for a, resident in enumerate((True, False)):
			for b, apart in enumerate((True, False)):
				for c, card in enumerate(("por cobrar", "cobrada")):
					for e, part in enumerate(("nada", "parte", "todo")):
						if part != "nada" and not resident and not apart:
							continue  # nada suyo que pagar: es el caso «nada»
						for f, cut in enumerate((False, True)):
							for g, pct in enumerate((0, 30, 99, 100)):
								self.check_stay(resident, apart, card, part, cut, pct, rooms[(a + b + c + e + f + g + 1) % 3])

	def in_group(self, x: str, room: str) -> None:
		"""`x`, principal: con la otra cancelada y 100 de más en la cuenta del grupo, o con otras dos por llegar."""
		if room == "suelta":
			return
		other = self.waiting_room(x, main=x)
		group = frappe.db.get_value("Reservation", x, "group_booking")
		if room == "tres":
			make_room(ta.PROP, self.rt, "TA4")
			third = api.create_booking(property=ta.PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
			                           guest_name="UT 69B C", phone="+59899640069", adults=2, tax_resident="0",
			                           assign_room=0)["reservation"]
			frappe.db.set_value("Reservation", third, "group_booking", group)
			frappe.local.document_cache = {}
			return
		bill = open_group_folio(group)
		api.add_folio_payment(bill, "Cash", 450.0, kind="Payment")
		api.cancel_reservation(other, reason="UT")
		over = round(-flt(frappe.db.get_value("Folio", bill, "balance")) - 100, 2)
		if over > 0.005:
			api.refund_folio_payment(bill, over, "Cash", "UT")
		frappe.local.document_cache = {}

	def check_stay(self, resident, apart, card, part, cut, pct, room) -> None:
		with self.subTest(resident=resident, apart=apart, card=card, caja=part, cut=cut, pct=pct, room=room):
			frappe.db.savepoint("ut_69b")
			try:
				self.full_advance(pct)
				x = self.booking(resident=resident, extra_guest=False, sold=True)
				self.platform_sold(x)
				if apart:
					self.apart(x, "limpieza")
				left = round(channel_payments.card_due(x), 2)
				own = round(flt(ficha(x)["due"]) - left, 2)
				if amount := {"nada": 0.0, "parte": round(own / 2, 2), "todo": own}[part]:
					caja.save_movement(json.dumps({"reservation": x, "amount": f"{amount:.2f}", "currency": "USD",
					                               "payment_method": "Efectivo", "resident": "Sí" if resident else "No",
					                               "virtual_card": "No"}))
				if card == "cobrada":
					api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", left, kind="Payment",
					                      idempotency_key=f"virtual-card:69b{frappe.generate_hash(length=8)}")
				self.in_group(x, room)
				if cut:
					api.amend_stay(x, d(0), d(1), confirm_price=1)
				page, before = round(flt(ficha(x)["due"]), 2), pago(x)
				if pct == 100:
					self.assertEqual(before["dice"], page, "antes de llegar")
				self.assertLessEqual(before["dice"], page + 0.005, "antes de llegar")
				api.check_in(x, room=self.room)
				said = (pago(x)["dice"], round(flt(ficha(x)["due"]), 2), max(0.0, hoy(ta.PROP, d(0), x)))
				ctx = self.leaving(x, 1 if cut else 3)
				out = round(sum(flt(y["amount"]) for y in ctx["collect"]), 2)  # la tarjeta por cobrar, en su línea
				print("69B", x, resident, apart, card, part, cut, pct, room, "antes", before["dice"], page, "en casa", said, "salida", out)
				self.assertEqual(said, (out,) * 3)
			finally:
				frappe.db.rollback(save_point="ut_69b")
				frappe.local.document_cache = {}
				self.day(0)
				self.full_advance(0)
				frappe.db.set_value("Property", ta.PROP, "cleaning_fee", 0)
				frappe.clear_document_cache("Property", ta.PROP)


class TestPagoDiceLoQuePagaElHuesped(ta.TestTarjetaAcortada):
	"""(89A) RES-2026-00091, 00061, 00052 y las de Airbnb, con sus cifras: total, pagado y pendiente del huésped."""

	def make(self, channel: str | None = None, total: float = 0, who: str = "", fee: float = 0, net: float = 0,
	         resident: bool = False, **more) -> str:
		if channel:
			more.update(booked_via=channel, ota_ref=f"UT89A-{frappe.generate_hash(length=8)}", ota_total=total,
			            ota_commission_pct=0)
		x = api.create_booking(**{"property": ta.PROP, "room_type": self.rt, "check_in_date": d(0), "check_out_date": d(2),
		                          "guest_name": "UT 89A", "phone": "+59899640089", "adults": 2, "assign_room": 0,
		                          "tax_resident": "1" if resident else "0", **more})["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport", "id_number": "UT89A",
			"id_file": "/private/files/ut.png"})
		if channel:
			sent = {"total": total, "currency": "USD", "who": who, "check_in": str(d(0)), "check_out": str(d(2)),
			        **({"net": net, "taken_first": who == "Hotel", "fee_pct": fee * 100 / total} if net else {})}
			frappe.db.set_value("Reservation", x, {"ota_collect": who, "is_pay_at_hotel": int(who == "Hotel"),
			                                       "commission_amount": fee, "ota_sent": json.dumps(sent)})
		return x

	def says(self, x: str, total: float, paid: float, left: float, card: float | None = None,
	         platform: float | None = None) -> dict:
		frappe.local.document_cache = {}
		page = api.reservation_detail(x)["deposit"]["guest_pays"]
		self.assertEqual((page["total"], page["paid"], page["left"]), (total, paid, left))
		self.assertEqual((page["card"] or {}).get("amount"), card)
		self.assertEqual((page["platform"] or {}).get("amount"), platform)
		# lo mismo que recibe la tarjeta tras cobrar o anular algo en ella; en casa, la ficha se vuelve a leer
		res = frappe.get_doc("Reservation", x)
		if res.status != "Checked In":
			self.assertEqual(api._desk_deposit_state(res)["guest_pays"], page)
		return page

	def test_the_card_says_what_the_guest_pays_whoever_collects_it(self):
		self.full_advance()
		for n in range(2, 7):
			make_room(ta.PROP, self.rt, f"TA{n}")
		x = self.make()  # a mano
		api.set_stay_total(x, 630, 200)
		self.says(x, 630, 0, 630)
		x = self.make("Despegar", 1460, "Virtual card", 292, 1168)  # 00061
		self.says(x, 1460, 1460, 0, card=1168, platform=1460)
		x = self.make("Despegar", 1460, "Virtual card", 292, 1168, resident=True)
		self.says(x, 1606, 1460, 146, card=1168, platform=1460)
		api.check_in(x, room=self.room)
		self.says(x, 1606, 1460, 146, card=1168, platform=1460)
		with self.assertRaises(frappe.ValidationError):  # nunca 1.460 a la tarjeta, que trae 1.168
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", 1460, kind="Payment",
			                      idempotency_key=f"virtual-card:{frappe.generate_hash(length=8)}")
		x = self.make("Despegar", 1250, "Hotel", 200, 1050)  # 00052
		self.says(x, 1250, 200, 1050, platform=200)
		x = self.make("Airbnb", 630, "OTA", 119, resident=True)
		self.says(x, 693, 630, 63, platform=630)

	def test_a_web_booking_made_longer_says_all_the_stay_and_its_voucher(self):
		"""00091: una noche con cupón, y otra que se añade en el hotel; `advance_due` se queda en la primera."""
		self.full_advance()
		frappe.get_doc({"doctype": "Discount Voucher", "property": ta.PROP, "voucher_code": "UT89A", "discount_type": "Percent",
		                "value": 10}).insert(ignore_permissions=True)
		x = self.make(check_out_date=d(1), voucher_code="UT89A")
		frappe.db.set_value("Reservation", x, {"source": "Website", "payment_policy": "First night", "advance_due": 90})
		api.record_advance(x, 90, "Cash")
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		self.says(x, 180, 90, 90)
		api.record_advance(x, 90, "Cash")
		self.says(x, 180, 180, 0)
		voucher = api.reservation_detail(x)["voucher"]
		self.assertEqual((voucher["code"], voucher["percent"], round(voucher["share"], 4)), ("UT89A", 10, 0.1))

	def test_what_the_hotel_changed_by_hand_is_not_said_as_paid_to_the_platform(self):
		"""Acortada en el hotel: lo que se le pagó a la plataforma es lo que ella mandó; sin guardarlo, no se dice cuánto."""
		self.full_advance()
		x = self.make("Despegar", 1460, "Virtual card", 292, 1168)
		api.amend_stay(x, d(0), d(1), confirm_price=1)
		self.says(x, 730, 730, 0, card=584, platform=1460)
		frappe.db.set_value("Reservation", x, "ota_sent", json.dumps({"check_in": str(d(0)), "check_out": str(d(2))}))
		page = api.reservation_detail(x)["deposit"]["guest_pays"]
		self.assertEqual((page["total"], page["paid"], page["platform"]), (730, 730, {"channel": "Despegar", "amount": None}))

	def test_what_the_groups_company_takes_on_credit_is_not_said_twice_nor_as_paid(self):
		"""En casa: la habitación de 200 decía 400, y 200 pagados que nadie pagó."""
		co = frappe.get_doc({"doctype": "Corporate Account", "company_name": f"UT 89A {frappe.generate_hash(length=6)}",
		                     "credit_allowed": 1}).insert(ignore_permissions=True).name
		make_room(ta.PROP, self.rt, "TA8")
		rooms = api.create_group_booking(ta.PROP, "UT 89A", d(0), d(2), [{"room_type": self.rt, "count": 2}], "UT 89A",
		                                 phone="+59899640089", tax_resident="0", company=co)["created"]
		api.record_advance(rooms[0], 50, "Cash")
		for x, room in zip(rooms, (self.room, frappe.db.get_value("Room", {"property": ta.PROP, "room_number": "TA8"})), strict=True):
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
				"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UT89A", "id_file": "/private/files/ut.png"})
			api.check_in(x, room=room)
		price = flt(frappe.db.get_value("Reservation", rooms[0], "amount_after_tax"))
		for x, paid in zip(rooms, (50, 0), strict=True):
			page = self.says(x, price, paid, 0)
			self.assertEqual((page["covered"], page["covered_by"]), (price - paid, {"company": co}))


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

	def test_the_main_room_asks_all_the_web_asked_and_paying_what_each_says_secures_them_all(self):
		"""(69B) La web de Uruguay: 1, 2 y 3 habitaciones; residente o no; con limpieza (40) o sin ella; sin anticipo, 30 %,
		99 % y entero. «Pago» de la principal pide lo que pidió la web (nunca más de lo que falta en su ficha, que con lo de
		las otras suma lo que pidió); el enlace de cada habitación admite lo suyo; con 44 menos, faltan 44 y ninguna otra
		queda asegurada; pagado lo que dice cada una, de una vez, todas dicen 0 y están confirmadas."""
		for rooms in ([(self.trp, 2)], [(self.trp, 2), (self.dbl, 2)], [(self.dbl, 2), (self.trp, 3), (self.apt, 4)]):
			for resident in ("1", "0"):
				for cleaning in (40.0, 0.0):
					for advance in (0, 30, 99, None):
						self.check_asked(rooms, resident, cleaning, advance)

	def check_asked(self, rooms, resident, cleaning, advance) -> None:
		with self.subTest(rooms=len(rooms), resident=resident, cleaning=cleaning, advance=advance):
			frappe.db.savepoint("ut_69b2")
			try:
				self.policy(advance, cleaning)
				if advance == 0:
					frappe.db.set_value("Property", WPROP, "booking_payment_mode", "Pay at hotel")
					frappe.clear_document_cache("Property", WPROP)
				if len(rooms) == 1:
					out = self.book_one(*rooms[0], resident=resident)
					names = [out["reservation"]]
				else:
					out = self.book_rooms(rooms, resident=resident)
					names = [r.name for r in self.rooms_of(out)]
				main, asked = out["reservation"], round(flt(out.get("advance_due")), 2)
				others = [n for n in names if n != main]
				pages = {n: round(flt(ficha(n)["due"]), 2) for n in names}
				first = pago(main)["dice"]
				print("69B-web", len(names), resident, cleaning, advance, "web", asked, "principal", first, pages)
				self.assertEqual(first, min(asked, pages[main]))
				for n in names if asked else ():
					own = round(flt(pago(n).get("own_due", pago(n)["due"])), 2)  # lo que propone el formulario
					api._check_link_amount(WPROP, api._left_for_a_link(frappe.get_doc("Reservation", n)), own)
					if n != main:
						self.assertEqual(own, pages[n], n)
				if advance is None:
					self.assertEqual(round(first + sum(pages[n] for n in others), 2), asked)
				if not asked:
					return
				api.record_advance(main, round(first - 44, 2), "Cash")
				self.assertEqual(pago(main)["dice"], 44.0)
				self.assertNotIn("Confirmed", [frappe.db.get_value("Reservation", n, "status") for n in others])
				api.record_advance(main, 44, "Cash")
				paid = first
				for n in others:
					if (left := pago(n)["dice"]) > 0:
						api.record_advance(n, left, "Cash")
						paid = round(paid + left, 2)
				self.assertEqual({n: pago(n)["dice"] for n in names}, dict.fromkeys(names, 0.0))
				self.assertEqual({frappe.db.get_value("Reservation", n, "status") for n in names}, {"Confirmed"})
				if first == asked:
					self.assertEqual(paid, asked)
			finally:
				frappe.db.rollback(save_point="ut_69b2")
				frappe.local.document_cache = {}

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
                    (TestPagoDiceLoQuePagaElHuesped, ta.TestTarjetaAcortada),
                    (TestPagoDiceLaFichaEnGrupo, hr524.TestVariasHabitaciones)):
	for _name in [n for n in vars(_base) if n.startswith("test")]:
		setattr(_cls, _name, None)  # las de su clase, en su módulo y no otra vez aquí
