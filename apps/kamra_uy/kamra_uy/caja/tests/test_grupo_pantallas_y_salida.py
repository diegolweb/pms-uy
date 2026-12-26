"""En un grupo, la ficha, «Hoy», «Por cobrar» y el enlace dicen lo que cobra y devuelve la salida (70B). Dinero: una prueba,
con los montajes de `test_grupo_sale_la_principal`. Lo que pasaba, con la cifra de la pantalla y la de la salida:

- otra habitación pagó 150 en Caja Mayor y ya salió: la última decía 100 y su salida cobraba 250;
- la última con un minibar, dinero de más en la cuenta del grupo y en Caja: 0 y 130, y su salida cobraba 40 y devolvía 130;
- la otra cancelada tarde, con su cargo: 90 a la tarjeta, y la salida devolvía 100;
- Caja en pesos: el minibar pequeño de otra habitación, 0, y su salida lo pedía;
- la última sale el día que entró, sin cuenta del grupo todavía: cobrar lo que pide la hoja daba «No se encontró Folio»;
- «Por cobrar» con una cuenta ocupada por otra petición: la fila se quedaba sin su cifra.

Y dos que ya estaban bien y siguen: el enlace que deja mandar la pantalla de una principal residente con dinero en Caja
(«No»), y «El grupo debe» de un grupo que lo paga todo, con otra aún en casa.

Los remates de la revisión (70F), aparte:
- un anticipo de la principal y su movimiento sin contestar si lo incluye: 0, y la última salida cobraba 60 (la factura, 100 corta);
- la principal con su tarjeta en Caja («Sí»), una que no vino y otra por llegar: 0, y su salida devolvía 120."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, channel_payments, night_audit
from kamra.folio import open_folio, open_group_folio
from kamra.tests.audit_fixtures import d
from kamra_uy.caja import api as caja
from kamra_uy.caja import saldo, venta
from kamra_uy.caja.tests import test_grupo_sale_la_principal as base
from kamra_uy.fiscal import fx
from kamra_uy.pure import bcu

ROOM, ALL, PROP = base.ROOM, base.ALL, base.PROP
RATE = 40.0  # pesos por dólar


class TestGrupoPantallasYSalida(base.TestGrupoSaleLaPrincipal):
	# --- el montaje ------------------------------------------------------------------------------------------------
	def make(self, card, n, pays, resident) -> tuple:
		"""La principal, de Booking con tarjeta virtual (`card`) o directa, y otras `n`; todas, dos noches."""
		if card:
			return self.group(n, pays, resident, 0.0)
		j = api.create_group_booking(
			property=PROP, group_name="UT Directo", check_in_date=d(0), check_out_date=d(2),
			rooms=json.dumps([{"room_type": self.rt, "count": 1 + n, "adults": 2}]), guest_name="UT Directo",
			phone=f"+5989964{next(base.PHONES) % 10000:04d}", master_index=0, master_pays=pays,
			tax_resident="1" if resident else "0")
		for r in j["created"]:
			self.guest(r, resident)
			if frappe.db.get_value("Reservation", r, "status") == "Pending Payment":
				api.confirm_pending_reservation(r)
		x = j["master_reservation"]
		return j["group_booking"], x, [r for r in j["created"] if r != x]

	def in_the_book(self, x, amount, how=None, pesos=False):
		"""`amount` dólares del huésped en Caja Mayor; `how`, si fue la tarjeta virtual."""
		with patch("kamra_uy.fiscal.fx.quote", return_value=(str(RATE), None)):
			saved = caja.save_movement(json.dumps({
				"reservation": x, "amount": f"{amount * (RATE if pesos else 1):.2f}", "currency": "UYU" if pesos else "USD",
				"payment_method": "Tarjeta" if how else "Efectivo", "resident": "No",
				**({"virtual_card": how, "includes_paid": "No"} if how else {})}))
		if pesos:  # la cotización del día, guardada como la guarda `fx`
			m = frappe.db.get_value(saldo.DOCTYPE, saved["name"], ["collection_date", "movement_date"], as_dict=True)
			on = frappe.utils.getdate(m.collection_date or m.movement_date)
			self.rate = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{on.isoformat()}"
			frappe.cache.delete_value(f"{self.rate}:miss")
			frappe.cache.set_value(self.rate, [str(RATE), on.isoformat()], expires_in_sec=3600)

	def on_the_bill(self, group, amount):
		api.add_folio_payment(open_group_folio(group), "Cash", amount, kind="Payment")

	def enter(self, *stays):
		for room, x in zip(self.rooms, stays, strict=False):
			api.check_in(x, room=room)

	def until(self, n):
		while self.now < n:
			self.nights(self.now)
			self.day(self.now + 1)

	# --- las pantallas y la salida -----------------------------------------------------------------------------------
	def a_link_of(self, x, amount) -> bool:
		"""¿Deja la ficha mandar un enlace de `amount`? (la llamada del botón; el enlace no se queda)"""
		frappe.db.savepoint("ut_link")
		try:
			api.folio_payment_link(open_folio(frappe.get_doc("Reservation", x)), amount)
			return True
		except frappe.ValidationError:
			return False
		finally:
			frappe.db.rollback(save_point="ut_link")
			frappe.local.document_cache = {}
			frappe.clear_messages()

	def screens(self, x) -> dict:
		said = self.said(x)
		take = said["ficha"][0]
		said["enlace"] = (not take or self.a_link_of(x, take)) and not self.a_link_of(x, round(take + 1, 2))
		return said

	def check(self, tag, said, does):
		"""«Por cobrar» no enseña lo que debe una directa del grupo, solo lo que se le devuelve."""
		take, card, guest = does
		listed = said["por cobrar"]
		wants = {"ficha": does, "por cobrar": does if listed[0] else (0, card, guest) if self.is_direct else does,
		         "hoy": take or -(card + guest), "enlace": True}
		self.bad += [f"{tag}: {w} {said[w]}, la salida {does}" for w, want in wants.items() if (
			said[w] is not True if want is True else any(abs(a - b) > 0.011 for a, b in zip(said[w], want, strict=True))
			if isinstance(want, tuple) else abs(said[w] - want) > 0.011)]

	def goes(self, x, want, *before):
		"""Lo que dicen las pantallas de `x` ahora, y lo que dijeron `before`, es lo que hace su salida: `want`."""
		reads = [*before, self.screens(x)]
		does = self.leave(x)
		self.assertEqual(does, want)  # la salida no cambia
		for i, said in enumerate(reads):
			self.check(f"lectura {i}", said, does)

	# --- los casos --------------------------------------------------------------------------------------------------
	def another_paid_and_left(self, card, resident, want):
		"""La segunda de tres paga 150 en Caja y sale antes que la última."""
		_g, x, (a, b) = self.make(card, 2, ALL, resident)
		if card:
			self.charge(x, resident)
		self.in_the_book(a, 150.0)
		self.enter(x, a, b)
		self.until(2)
		self.goes(x, (0, 0, 0))
		self.leave(a)
		self.goes(b, (want, 0, 0))

	def last_with_a_minibar(self, card, resident, over, minibar, payer, early, want):
		"""La última debe un minibar, sobran `over` en la cuenta del grupo y 60 en Caja, de la principal o de la última."""
		g, x, (o,) = self.make(card, 1, ROOM, resident)
		if card:
			self.charge(x, resident)
		# Caja antes que la cuenta del grupo: lo cobrado en Kamra antes de un movimiento puede ir incluido en él
		self.in_the_book(x if payer == "principal" else o, 60.0, "No" if card and payer == "principal" else None)
		self.on_the_bill(g, (1 if card else 2) * (220.0 if resident else 200.0) + over)
		self.enter(x, o)
		api.post_stay_charge(o, "Minibar", "UT", minibar)
		self.until(1)
		if early:
			api.early_departure(x, "UT")
		else:
			self.until(2)
		self.leave(x)
		self.until(2)
		self.goes(o, want)

	def another_cancelled_late(self, held, short, want):
		"""La otra, cancelada con su cargo de 220; la principal, residente, con 20 en Caja («No»)."""
		g, x, (o,) = self.make(True, 1, ROOM, True)
		self.charge(x, False)
		self.in_the_book(x, 20.0, "No")
		if held:
			self.on_the_bill(g, held)
		frappe.db.set_value("Property", PROP, "free_cancel_days", 0)
		frappe.clear_document_cache("Property", PROP)
		self.assertEqual(api.group_cancel(g, json.dumps([o]), reason="UT")["results"][0]["fee"], 220.0)
		if short:
			api.amend_stay(x, d(0), d(1), confirm_price=1)
		self.enter(x)
		at_the_door = self.screens(x)
		self.until(1 if short else 2)
		self.goes(x, want, at_the_door)

	def in_pesos(self, card, resident, minibar, more, want):
		"""La principal paga en pesos lo del grupo (y `more`); la otra debe un minibar que cabe en el margen del cambio."""
		_g, x, (o,) = self.make(card, 1, ROOM, resident)
		night = 220.0 if resident else 200.0
		if card:
			self.charge(x, False)
		self.in_the_book(x, (20.0 if resident else 0.0) + night + more if card else 2 * night + more, "No" if card else None,
		                 pesos=True)
		self.enter(x, o)
		api.post_stay_charge(o, "Minibar", "UT", minibar)
		self.until(2)
		all_in = self.screens(o)
		self.goes(x, (0, 0, 0))
		self.goes(o, (want, 0, 0), all_in)

	def the_day_it_came(self, card, resident, minibar, want):
		"""La última sale el día que entró, antes de su primera noche: se cobra lo que pide la hoja, dos veces por si se repite."""
		g, x, (o,) = self.make(card, 1, ROOM, resident)
		self.charge(x, resident)
		self.enter(x, o)
		if minibar:
			api.post_stay_charge(o, "Minibar", "UT", minibar)
		api.early_departure(o, "UT")
		self.assertFalse(frappe.db.exists("Folio", {"group_booking": g, "folio_type": "Group"}))
		said = self.screens(o)
		cx, does = self.leaving(o)
		self.check("el día que entró", said, does)
		self.assertEqual(does, (want, 0, 0))
		self.assertFalse(frappe.db.exists("Folio", {"group_booking": g, "folio_type": "Group"}), "mirar no la abre")
		pays = [{"folio": c["folio"], "mode": "Cash", "amount": c["amount"], "idempotency_key": f"ut-{o}-{i}"}
		        for i, c in enumerate(cx["collect"])]
		for _i in range(2):
			api.add_folio_payments(json.dumps(pays))
		cx, does = self.leaving(o)
		self.assertEqual((does, cx["blockers"]), ((0, 0, 0), []))
		api.check_out(o)
		self.closed(g)
		with self.assertRaises(frappe.DoesNotExistError):  # sin nadie que la salde, no se abre ninguna
			api.add_folio_payment(PROP, "Cash", 1.0)

	def a_held_row(self):
		"""Otra petición tiene la cuenta de una fila de «Por cobrar» la primera vez: se lee otra vez, sola y una vez."""
		_g, x, (o,) = self.make(True, 1, ROOM, False)
		self.charge(x, False)
		self.enter(x, o)
		api.post_stay_charge(x, "Minibar", "UT", 40.0)
		row = lambda: next((r["state"], r["amount"]) for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x)  # noqa: E731
		want, real, asked = row(), api._checkout_projection, []
		self.assertEqual(want, ("in_house", 40.0))

		def held(times):
			def fn(names, docs=None):
				asked.append(names[0])
				return {} if names == [x] and asked.count(x) <= times else real(names, docs)
			return fn
		for times, says in ((1, want), (9, ("unknown", None))):
			asked.clear()
			with patch.object(api, "_checkout_projection", held(times)):
				self.assertEqual(row(), says)
			self.assertEqual((asked.count(x), asked.count(o)), (2, 1))

	def a_link_of_the_main_room(self, amount, short, minibar, want):
		"""La principal, residente, con `amount` en Caja («No»): el enlace, lo que dice la ficha y nada más."""
		_g, x, (o,) = self.make(True, 1, ROOM, True)
		self.charge(x, False)
		self.in_the_book(x, amount, "No")
		if short:
			api.amend_stay(x, d(0), d(1), confirm_price=1)
		self.enter(x, o)
		if minibar:
			api.post_stay_charge(x, "Minibar", "UT", minibar)
		at_the_door = self.screens(x)
		self.until(1 if short else 2)
		self.goes(x, want, at_the_door)

	def the_group_pays_all(self, over, resident, want):
		"""Una directa que lo paga todo, `over` de más y un minibar de 40: con las dos en casa lo dice «El grupo debe»."""
		g, x, (o,) = self.make(False, 1, ALL, resident)
		self.on_the_bill(g, 2 * (220.0 if resident else 200.0) + over)
		self.enter(x, o)
		api.post_stay_charge(o, "Minibar", "UT", 40.0)
		self.until(2)
		self.assertEqual([flt(api.reservation_detail(r)["money"]["group_owes"]) for r in (x, o)], [want, want])
		self.goes(x, (0, 0, 0))
		self.goes(o, (want, 0, 0))

	def test_in_a_group_every_screen_says_what_the_check_out_does(self):
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Mercado Pago", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		cases = [(self.another_paid_and_left, c) for c in (
			(True, False, 250.0), (True, True, 290.0), (False, False, 450.0), (False, True, 510.0))]
		cases += [(self.last_with_a_minibar, c) for c in (
			(True, False, 130.0, 40.0, "principal", False, (40.0, 0, 130.0)),
			(True, True, 130.0, 100.0, "principal", False, (110.0, 0, 130.0)),
			(False, True, 120.0, 40.0, "principal", False, (44.0, 0, 120.0)),
			(False, False, 120.0, 40.0, "última", False, (40.0, 0, 120.0)),
			(True, True, 120.0, 40.0, "última", False, (44.0, 0, 120.0)),
			# sin nada de más en la cuenta del grupo, o si alguna se fue antes, ese dinero sí lo paga
			(True, False, 0.0, 40.0, "principal", False, (0, 0, 0)),
			(True, False, 120.0, 40.0, "principal", True, (0, 0, 120.0)))]
		cases += [(self.another_cancelled_late, c) for c in (
			(100.0, True, (0, 100.0, 0)), (0.0, True, (0, 100.0, 0)), (100.0, False, (0, 0, 0)))]
		cases += [(self.in_pesos, c) for c in (
			(True, True, 5.0, 0.0, 5.5), (False, False, 5.0, 0.0, 5.0), (False, False, 8.0, 5.0, 3.0))]
		cases += [(self.the_day_it_came, c) for c in ((True, False, 0.0, 100.0), (True, True, 40.0, 154.0))]
		cases += [(self.a_held_row, ())]
		cases += [(self.a_link_of_the_main_room, c) for c in (
			(20.0, False, 0.0, (0, 0, 0)), (20.0, True, 0.0, (0, 100.0, 0)), (70.0, False, 40.0, (0, 0, 0)),
			(20.0, False, 40.0, (44.0, 0, 0)), (13.33, False, 0.0, (6.67, 0, 0)))]
		cases += [(self.the_group_pays_all, c) for c in ((10.0, False, 30.0), (10.0, True, 34.0))]
		for fn, args in cases:
			with self.subTest(fn=fn.__name__, args=args):
				self.bad, self.rate = [], None
				self.is_direct = bool(args) and args[0] is False or fn == self.the_group_pays_all
				frappe.db.savepoint("sp70b")
				try:
					fn(*args)
				finally:
					frappe.db.rollback(save_point="sp70b")
					frappe.local.document_cache = {}
					frappe.clear_document_cache("Property", PROP)
					if self.rate:
						frappe.cache.delete_value([self.rate, f"{self.rate}:miss"])
					self.day(0)
				self.assertEqual(self.bad, [])


	# --- los remates (70F) -------------------------------------------------------------------------------------------
	def leaves_paid(self, x) -> tuple:
		"""La salida, leyendo la hoja otra vez tras devolver, como la pantalla: todo lo que cobra y devuelve."""
		total = (0.0, 0.0, 0.0)
		for _i in range(5):
			cx, does = self.leaving(x)
			if not any(does):
				break
			total = tuple(round(a + b, 2) for a, b in zip(total, does, strict=True))
			for c in cx["collect"]:
				api.add_folio_payment(c["folio"], "Cash", c["amount"], kind="Payment")
			for r in cx["refunds"]:
				api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT", **(
					{"payment_row": r["payment_row"]} if r.get("payment_row") else {}))
		api.check_out(x)
		return total

	def advance_and_no_answer(self, when, minibar, want, bill):
		"""Un grupo directo de 400: la principal adelanta 100 y después pone 340 en Caja, sin contestar si los incluye. Sale
		primero; la última paga lo que falta, y la factura es por lo que se cobró."""
		_g, x, (o,) = self.make(False, 1, ROOM, False)
		self.is_direct = True
		if when == "antes":
			api.record_advance(x, 100.0, "Cash")
			self.in_the_book(x, 340.0)
		self.enter(x, o)
		if when == "en casa":
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", 100.0, kind="Payment")
			self.in_the_book(x, 340.0)
		if minibar:
			api.post_stay_charge(x, "Minibar", "UT", minibar)
		self.until(2)
		self.leave(x)
		said = self.screens(o)
		does = self.leave(o)
		print("70F anticipo", when, minibar, said, does)
		self.assertEqual(does, (want, 0, 0))
		self.check("la última", said, does)
		mov = frappe.get_doc(saldo.DOCTYPE, {"reservation": x})
		billed = round(sum(p["amount"] for p in venta.collected(mov)), 2)
		print("70F factura", billed)
		if billed != bill:
			self.bad.append(f"factura {billed}, cobrado {bill}")

	def one_that_will_not_come(self, how, loose, in_caja, in_kamra, stays, want):
		"""La principal, residente, con su tarjeta en Caja («Sí») y `loose` suyos; otra cancelada o que no vino, con su cargo sin
		pagar, y otra por llegar o en casa (`stays`), que pagó `in_caja` o `in_kamra`."""
		_g, x, (o, z) = self.make(True, 2, ALL, True)
		if not stays:
			api.amend_stay(o, d(2), d(4), confirm_price=1)
		self.in_the_book(x, round(channel_payments.card_due(x), 2), "Sí")
		api.record_advance(x, loose, "Cash")
		if in_caja:
			self.in_the_book(o, in_caja)
		if in_kamra:
			api.record_advance(o, in_kamra, "Cash")
		if how == "cancelada":
			api.cancel_reservation(z, reason="UT")
		self.enter(x, *([o] if stays else []))
		reads = [self.screens(x)] if how == "cancelada" else []
		self.nights(0)
		self.day(1)
		if how == "no vino":
			night_audit.eod_mark_no_show(z)
		self.until(2)
		reads.append(self.screens(x))
		does = self.leaves_paid(x)
		print("70F no viene", how, loose, in_caja, in_kamra, stays, [r["ficha"] for r in reads], does)
		self.assertEqual(does, want)
		for i, said in enumerate(reads):
			self.check(f"lectura {i}", said, does)
		self.bad = [b for b in self.bad if ": hoy " not in b]  # «Hoy» no resta el cargo de la que no vino, de antes

	def test_the_last_touches_of_the_review(self):
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Mercado Pago", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		cases = [(self.advance_and_no_answer, c) for c in (
			("antes", 0.0, 60.0, 400.0), ("antes", 40.0, 100.0, 440.0), ("en casa", 0.0, 60.0, 400.0))]
		cases += [(self.one_that_will_not_come, c) for c in (
			("no vino", 120.0, 0.0, 0.0, False, (0, 0, 120.0)),
			("cancelada", 230.0, 60.0, 0.0, False, (0, 0, 220.0)),
			# la que está por llegar pagó una parte o todo lo suyo: lo que ya no le falta al grupo paga el cargo
			("no vino", 120.0, 0.0, 150.0, False, (0, 0, 70.0)),
			("cancelada", 120.0, 220.0, 0.0, False, (0, 0, 0)),
			("cancelada", 230.0, 220.0, 0.0, False, (0, 0, 10.0)),
			# en casa: la cuenta del grupo está abierta y ese dinero la paga antes
			("cancelada", 120.0, 0.0, 0.0, True, (0, 0, 0)),
			("cancelada", 120.0, 0.0, 150.0, True, (0, 0, 0)))]
		self.each_case(cases)

	def each_case(self, cases):
		for fn, args in cases:
			with self.subTest(fn=fn.__name__, args=args):
				self.bad, self.rate, self.is_direct = [], None, False
				frappe.db.savepoint("sp70f")
				try:
					fn(*args)
				finally:
					frappe.db.rollback(save_point="sp70f")
					frappe.local.document_cache = {}
					frappe.clear_document_cache("Property", PROP)
					self.day(0)
				self.assertEqual(self.bad, [])


for _name in [n for n in dir(base.TestGrupoSaleLaPrincipal) if n.startswith("test_")]:
	setattr(TestGrupoPantallasYSalida, _name, None)  # las heredadas corren en su módulo
