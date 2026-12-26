"""«Pago de la reserva» dice lo mismo que la ficha y la salida (lote 70, 70C; medidas L69-d1-1, p1-2 y p1-3).

- La última habitación de un grupo, con un minibar suyo y dinero de más en la cuenta del grupo: lo suyo (40, y 44 el
  residente), no 30 ni 0.
- Por llegar, con la tarjeta virtual sin cobrar, un extra y dinero del huésped en Caja Mayor («No»): ese dinero paga lo suyo,
  nunca la tarjeta (200 + 15, no 165).
- Lo mismo con la tarjeta ya cobrada y la estancia acortada antes de llegar: el extra que falta (15), no 0.
- La principal que paga a las otras: «Esperado» con la misma base que «Pendiente». Lo que pide la web no cambia.

Los montajes son los de `test_grupo_sale_la_principal` y `test_varias_habitaciones`; sus pruebas, en su módulo.
"""

from __future__ import annotations

import json
import uuid

import frappe
from frappe.utils import flt
from kamra import api, channel_payments
from kamra import channel_manager as cm
from kamra.channels import channex
from kamra.folio import open_folio, open_group_folio
from kamra.tests.audit_fixtures import d

from kamra_uy.booking.tests import test_varias_habitaciones as hr524
from kamra_uy.caja import api as caja
from kamra_uy.caja.tests import test_grupo_sale_la_principal as sp
from kamra_uy.caja.tests.test_pago_dice_la_ficha import ficha, pago
from kamra_uy.payments.tests.fixtures import PROP as WPROP


class TestPagoDiceLaSalida(sp.TestGrupoSaleLaPrincipal):
	def each(self, fn, cases, advances=(100, 0)):
		for advance in advances:
			for args in cases:
				with self.subTest(fn=fn.__name__, advance=advance, args=args):
					self.bad = []
					frappe.db.savepoint("ut_70c")
					try:
						frappe.db.set_value("Property", sp.PROP, "deposit_pct", advance)
						frappe.clear_document_cache("Property", sp.PROP)
						fn(*args)
					finally:
						frappe.db.rollback(save_point="ut_70c")
						frappe.local.document_cache = {}
						self.day(0)
					self.assertEqual(self.bad, [])

	def direct(self, n, resident) -> tuple:
		"""Un grupo directo de 1 + `n`, la primera paga las noches de todas."""
		self.day(0)
		j = api.create_group_booking(
			property=sp.PROP, group_name="UT 70C", check_in_date=d(0), check_out_date=d(2),
			rooms=json.dumps([{"room_type": self.rt, "count": 1 + n, "adults": 2}]), guest_name="UT 70C",
			phone=f"+5989964{next(sp.PHONES) % 10000:04d}", master_index=0, master_pays=sp.ROOM,
			tax_resident="1" if resident else "0")
		for r in j["created"]:
			self.guest(r, resident)
			if frappe.db.get_value("Reservation", r, "status") == "Pending Payment":
				api.confirm_pending_reservation(r)
		main = j["master_reservation"]
		return j["group_booking"], main, [r for r in j["created"] if r != main]

	# --- L69-d1-1 ---------------------------------------------------------------------------------------------------
	def last(self, kind, over, resident, extra=40.0):
		"""Todas en casa; sobran `over` en la cuenta del grupo y la última debe un minibar de `extra`."""
		if kind == "Booking":
			group, x, mates = self.group(1, sp.ROOM, resident, 0.0)
			self.charge(x, resident)
		else:
			group, x, mates = self.direct(1, resident)
		rooms = len(mates) if kind == "Booking" else 1 + len(mates)
		api.add_folio_payment(open_group_folio(group), "Cash", rooms * (220.0 if resident else 200.0) + over, kind="Payment")
		for room, o in zip(self.rooms, (x, *mates), strict=False):
			api.check_in(o, room=room)
		last = mates[-1]
		if extra:
			api.post_stay_charge(last, "Minibar", "UT", extra)
		for k in (0, 1):
			self.nights(k)
			self.day(k + 1)
		early = self.reads(last, "con todas en casa")
		self.same(self.reads(x, "la principal"), self.leave(x))
		reads = self.reads(last, "la última")
		does = self.leave(last)
		if kind == "Booking":  # la única que paga el grupo: ya es la última
			reads = early + reads
		else:  # lo que sobra lo dirá cuando sea la última; lo que hay que cobrarle, ya
			(_t, _s, said, link, dice), = early
			if (told := (said["ficha"][0], said["hoy"], link, dice)) != (does[0],) * 4:
				self.bad.append(f"con todas en casa: ficha, hoy, enlace y «Pago» {told}, la salida {does}")
			for _t, _s, said, _l, _p in reads:  # «Por cobrar» solo lleva lo que se cobra de las de plataforma
				said["por cobrar"] = (does[0], *said["por cobrar"][1:])
		print("70C-8", kind, over, resident, "pago", [r[-1] for r in reads], "salida", does)
		self.same(reads, does)
		if does != (want := (round(extra * (1.1 if resident else 1.0), 2), 0.0, over)):
			self.bad.append(f"la salida {does}, no {want}")
		self.closed(group)

	# --- L69-p1-2 ---------------------------------------------------------------------------------------------------
	def card_stay(self, resident, how) -> str:
		"""Una de Booking, 200 por dos noches con tarjeta virtual sin cobrar, y un extra de 50: `how`, elegido al reservar en
		recepción o cargado después en su cuenta."""
		ref, addons = f"UT70C-{uuid.uuid4().hex[:8]}", []
		if how == "al reservar":
			exp = frappe.get_doc({"doctype": "Experience", "property": sp.PROP, "experience_name": f"UT {ref}", "price": 50,
			                      "gst_rate": 0}).insert(ignore_permissions=True).name
			addons = [{"experience": exp, "description": "UT", "qty": 1, "rate": 50, "amount": 50, "gst_rate": 0}]
		x = api.create_booking(
			property=sp.PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(2), guest_name="UT 70C", adults=2,
			phone=f"+5989965{next(sp.PHONES) % 10000:04d}", booked_via="Booking.com", ota_ref=ref, ota_total=200.0,
			tax_resident="1" if resident else "0", assign_room=0, addons=json.dumps(addons))["reservation"]
		self.guest(x, resident)
		if frappe.db.get_value("Reservation", x, "status") == "Pending Payment":
			api.confirm_pending_reservation(x)
		for e in channex.revision_events({
			"id": "rev-" + ref, "ota_reservation_code": ref, "ota_name": "Booking.com", "status": "new", "amount": "200.00",
			"currency": "USD", "payment_collect": "ota", "payment_type": "credit_card", "ota_commission": None,
			"customer": {"name": "UT", "surname": "70C"},
			"rooms": [{"checkin_date": d(0), "checkout_date": d(2), "room_type_id": "sp69rt", "rate_plan_id": "x",
			           "amount": "200.00", "days": {d(0): "100.00", d(1): "100.00"},
			           "occupancy": {"adults": 2, "children": 0}, "meta": {"cancel_penalties": []}}]}):
			cm._apply_event(self.conn, e)
		frappe.local.document_cache = {}
		self.guest(x, resident)
		if how == "en su cuenta":
			api.post_stay_charge(x, "Minibar", "UT", 50.0 / (1.1 if resident else 1.0))
		return x

	def to_come(self, resident, how, in_caja):
		x = self.card_stay(resident, how)
		card, page = round(channel_payments.card_due(x), 2), round(flt(ficha(x)["due"]), 2)
		before = pago(x)["dice"]
		caja.save_movement(json.dumps({
			"reservation": x, "amount": f"{in_caja:.2f}", "currency": "USD", "payment_method": "Efectivo",
			"resident": "Sí" if resident else "No", "virtual_card": "No"}))
		left = round(page - card - in_caja, 2)  # lo del huésped que falta
		said, p = round(flt(ficha(x)["due"]), 2), pago(x)
		print("70C-9", resident, how, in_caja, "antes", before, page, "ficha", said, "pago", p["dice"], p.get("card_due"), p.get("guest_due"))
		if (said, p["dice"], round(flt(p["guest_due"]), 2)) != (card + left, card + left, left):
			self.bad.append(f"por llegar: ficha {said}, «Pago» {p['dice']} (del huésped, {p['guest_due']}); faltan {card} de la "
			                f"tarjeta y {left} del huésped")
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", card, kind="Payment",
		                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		told = [("cobrada la tarjeta", round(flt(ficha(x)["due"]), 2), pago(x)["dice"])]
		api.check_in(x, room=self.rooms[0])
		told.append(("en casa", round(flt(ficha(x)["due"]), 2), pago(x)["dice"]))
		for k in (0, 1):
			self.nights(k)
			self.day(k + 1)
		does = self.leave(x)
		self.bad += [f"{t}: ficha {f}, «Pago» {q}, la salida {does}" for t, f, q in told
		             if abs(f - does[0]) > 0.011 or abs(q - does[0]) > 0.011]
		if abs(does[0] - left) > 0.011:
			self.bad.append(f"la salida {does}, y faltaban {left}")

	def card_charged(self, resident, how, in_caja, cut, room):
		"""La misma, suelta o principal de un grupo con otra por llegar, con la tarjeta ya cobrada antes de llegar; `cut`, acortada
		después a una noche: lo que sobra de la tarjeta es de ella y no paga el extra (`how`; None, sin él)."""
		if room == "suelta":
			x = self.card_stay(resident, how)
		else:
			_group, x, (other,) = self.group(1, sp.ROOM, resident, 0.0)
			api.amend_stay(other, d(2), d(4), confirm_price=1)
			if how:
				api.post_stay_charge(x, "Minibar", "UT", 50.0 / (1.1 if resident else 1.0))
		if in_caja:
			caja.save_movement(json.dumps({
				"reservation": x, "amount": f"{in_caja:.2f}", "currency": "USD", "payment_method": "Efectivo",
				"resident": "Sí" if resident else "No", "virtual_card": "No"}))
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", round(channel_payments.card_due(x), 2),
		                      kind="Payment", idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		if cut:
			api.amend_stay(x, d(0), d(1), confirm_price=1)
		p = pago(x)
		told = [("por llegar", round(flt(ficha(x)["due"]), 2), p["dice"]), ("por llegar, del huésped", p["dice"], p["guest_due"])]
		api.check_in(x, room=self.rooms[0])
		told.append(("en casa", round(flt(ficha(x)["due"]), 2), pago(x)["dice"]))
		for k in range(1 if cut else 2):
			self.nights(k)
			self.day(k + 1)
		does = self.leave(x)
		print("70C-corta", resident, how, in_caja, cut, room, told, "salida", does)
		self.bad += [f"{t}: ficha {f}, «Pago» {q}, la salida {does}" for t, f, q in told
		             if abs(f - does[0]) > 0.011 or abs(q - does[0]) > 0.011]
		extra = 0.0 if not how else 55.0 if resident and how == "al reservar" else 50.0
		want = max(0.0, extra + (0.0 if not resident else 10.0 if cut else 20.0) - in_caja)
		if abs(does[0] - want) > 0.011:
			self.bad.append(f"la salida {does}, y faltaban {want}")

	# --- L69-p1-3 ---------------------------------------------------------------------------------------------------
	def main_expects(self, n, resident, how):
		"""La principal de un grupo directo de 1 + `n`: esperado menos recibido es lo pendiente, sin pagar, a medias (`how`: en su
		reserva o en la cuenta del grupo) y pagado."""
		group, x, mates = self.direct(n, resident)
		each = 220.0 if resident else 200.0
		total = each * (1 + n)
		pays = (lambda amount: api.record_advance(x, amount, "Cash")) if how == "reserva" else (
			lambda amount: api.add_folio_payment(open_group_folio(group), "Cash", amount, kind="Payment"))
		paid = 0.0
		for part in (0.0, 100.0, each, total - each - 100.0):
			if part:
				pays(part)
				paid += part
			p, page = pago(x), round(flt(ficha(x)["due"]), 2)
			says = (p["expected"], p["paid"], p["dice"])
			print("70C-10", n, resident, how, paid, says, "ficha", page, p["pct"])
			if abs(says[0] - says[1] - says[2]) > 0.011 or abs(says[2] - page) > 0.011 or abs(page - (total - paid)) > 0.011 \
					or (not paid and says[0] != total) or says[0] < each:
				self.bad.append(f"pagados {paid} de {total}: esperado, recibido y pendiente {says}; ficha {page}")
			if [pago(o)["dice"] for o in mates] != [0.0] * n:
				self.bad.append(f"pagados {paid}: las otras piden {[pago(o)['dice'] for o in mates]}")

	def test_what_pago_says_is_what_the_page_says_and_the_check_out_does(self):
		self.each(self.last, [(kind, over, resident) for kind in ("Booking", "directo") for over in (0.0, 10.0, 100.0, 200.0)
		                      for resident in (False, True)])
		self.each(self.to_come, [(resident, how, part) for how in ("al reservar", "en su cuenta")
		                         for resident, part in ((False, 35.0), (False, 50.0), (True, 35.0), (True, 60.0), (True, 70.0))],
		          advances=(100,))
		self.each(self.card_charged, [
			(resident, how, in_caja, cut, room) for resident in (False, True) for cut in (True, False)
			for room, hows in (("suelta", ("en su cuenta", "al reservar", None)), ("principal", ("en su cuenta", None)))
			for how in hows for in_caja in (0.0, 35.0)], advances=(100,))
		self.each(self.main_expects, [(n, resident, how) for n in (1, 2) for resident in (False, True)
		                              for how in ("reserva", "grupo")], advances=(100,))


class TestPagoDiceLoQuePideLaWeb(hr524.TestVariasHabitaciones):
	def test_what_the_web_asks_for_three_rooms_is_what_pago_expects_of_the_main_one(self):
		frappe.db.set_value("Property", WPROP, {"booking_payment_mode": "Advance percent", "advance_percent": 30})
		frappe.clear_document_cache("Property", WPROP)
		self.addCleanup(frappe.clear_document_cache, "Property", WPROP)
		for resident in ("1", "0"):
			with self.subTest(resident=resident):
				frappe.db.savepoint("ut_70c_web")
				try:
					out = self.book_rooms([(self.dbl, 2), (self.trp, 3), (self.apt, 4)], resident=resident)
					main, asked = out["reservation"], round(flt(out["advance_due"]), 2)
					total = sum(flt(r.amount_after_tax) for r in self.rooms_of(out))
					p = pago(main)
					print("70C-web", resident, asked, round(total, 2), p)
					self.assertAlmostEqual(asked, total * 0.3, delta=0.03)
					self.assertEqual((p["dice"], p["due"], p["expected"], p["pct"]), (asked, asked, asked, 30.0))
					api.record_advance(main, round(asked - 44, 2), "Cash")
					p = pago(main)
					self.assertEqual((p["dice"], round(p["expected"] - p["paid"], 2)), (44.0, 44.0))
					self.assertNotIn("Confirmed", [r.status for r in self.rooms_of(out) if r.name != main])
					api.record_advance(main, 44, "Cash")
					p = pago(main)
					self.assertEqual((p["dice"], p["expected"]), (0.0, p["paid"]))
					self.assertEqual({frappe.db.get_value("Reservation", r.name, "status") for r in self.rooms_of(out)}, {"Confirmed"})
				finally:
					frappe.db.rollback(save_point="ut_70c_web")
					frappe.local.document_cache = {}


for _cls, _base in ((TestPagoDiceLaSalida, sp.TestGrupoSaleLaPrincipal), (TestPagoDiceLoQuePideLaWeb, hr524.TestVariasHabitaciones)):
	for _name in [n for n in vars(_base) if n.startswith("test")]:
		setattr(_cls, _name, None)  # las de su clase, en su módulo y no otra vez aquí
del _cls, _base, _name  # con `_base` suelta, el módulo corría otra vez las de la web
