"""La salida de la principal de un grupo no devuelve lo que otra habitación da por pagado, y cada pantalla dice lo que la
salida hace (69A; D-HR-165/170/175). La principal es de una plataforma con tarjeta virtual y las demás las paga el grupo.

Montado con las llamadas de recepción: el grupo tecleado «Reservado por Booking.com», la venta del canal que completa la
principal, el dinero por Caja («Sí»/«No»), la tarjeta y el anticipo; la salida, como el diálogo. En cada combinación:
ficha = «Hoy» = «Por cobrar» = lo que hace la salida (cobra, devuelve a la tarjeta y devuelve al huésped), y lo que debe
cada otra habitación es lo mismo antes y después de la salida de la principal, y lo que cobra la suya. Con «Sí» y la otra en
casa, la salida de la principal paga además la cuenta del grupo con lo que Caja le deja de más: la otra debe después menos."""

from __future__ import annotations

import json
import uuid
from itertools import count, product
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, channel_payments, checkout
from kamra import channel_manager as cm
from kamra.channels import channex
from kamra.folio import open_folio, open_group_folio, post_room_night
from kamra.group_deposit import deposit_state
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_room, make_room_type
from kamra_uy.booking import residence
from kamra_uy.caja import api as caja
from kamra_uy.caja import saldo
from kamra_uy.pure import uy_tax

PHONES = count(1)  # uno por huésped, nunca al azar: con el mismo número, dos de un caso eran la misma persona

PROP = "UT Sale la principal"
DAYS = ("folio", "business_date", "ledger", "checkin", "checkout", "api", "night_audit", "channel_payments")
ROOM, ALL = "Room only", "Everything except liquor"
CLEANING = 44.0


class TestGrupoSaleLaPrincipal(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		residence.ensure_fields()
		self._stack.enter_context(patch.object(uy_tax.turismo, "en_alta_temporada", return_value=True))
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              advance_percent=0, registration_fee=0, cleaning_fee=0, free_cancel_days=30,
		              cancellation_fee="Full Stay", no_show_charge="Full Stay", waive_no_show_fee_for_ota=0,
		              business_date=d(0))
		self.rt = make_room_type(PROP, "SP1", base_price=100, adults_capacity=2, max_extra_beds=1)
		self.rooms = [make_room(PROP, self.rt, f"S{i}") for i in range(1, 5)]
		self.now = 0
		for m in DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "Channex",
		                            "active": 1, "external_property_id": "sp69"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name, "room_type": self.rt,
		                "external_room_id": "sp69rt"}).insert(ignore_permissions=True)
		self.day(0)

	def day(self, n):
		self.now = n
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	# --- lo que dicen las pantallas y lo que hace la salida: (cobra, a la tarjeta, al huésped) --------------------------
	def said(self, x) -> dict:
		frappe.local.document_cache = {}
		detail = api.reservation_detail(x)
		c = detail.get("collection") or {}
		parts, back = c.get("refund_parts"), flt(c.get("refund"))
		card = parts["card"] if parts else back if c.get("collector") == "Virtual card" else 0.0
		page = (flt(detail["money"]["due"]), card, back - card)
		rows = [r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x]
		# lo que sobra al grupo en Caja no lo devuelve la salida: lo dice (74A)
		left = sum(flt(r["amount"]) for r in rows if (r["outside"] or {}).get("left"))
		rows = [r for r in rows if not (r["outside"] or {}).get("left")]
		take = sum(flt(r["amount"]) for r in rows if r["state"] != "refund")
		to_card = to_guest = 0.0
		for r in rows:
			if r["state"] == "refund":
				p = r["parts"] or {"card": 0.0 if r["collector"] != "Virtual card" else r["amount"],
				                   "guest": r["amount"] if r["collector"] != "Virtual card" else 0.0}
				to_card, to_guest = to_card + p["card"], to_guest + p["guest"]
		snap = api.front_desk_snapshot(property=PROP)
		today = next((flt(r.get("balance_due")) for g in ("arrivals", "in_house", "departures") for r in snap.get(g) or ()
		              if isinstance(r, dict) and r.get("name") == x), None)
		if left and flt(today) < 0:
			today = round(today + left, 2)
		cents = lambda t: tuple(round(v, 2) for v in t)  # noqa: E731
		return {"ficha": cents(page), "por cobrar": cents((take, to_card, to_guest)), "hoy": today}

	def leaving(self, x) -> tuple[dict, tuple]:
		saldo.settle_for_checkout(x)
		cx = checkout.checkout_context(x)
		back = cx["refunds"]
		return cx, tuple(round(v, 2) for v in (
			sum(flt(c["amount"]) for c in cx["collect"]),
			sum(flt(r["amount"]) for r in back if r["kind"] == "virtual_card"),
			sum(flt(r["amount"]) for r in back if r["kind"] != "virtual_card")))

	def leave(self, x) -> tuple:
		"""La salida como la cierra recepción: cobra lo que pide, devuelve lo que propone y sale."""
		cx, does = self.leaving(x)
		for c in cx["collect"]:
			api.add_folio_payment(c["folio"], "Cash", c["amount"], kind="Payment")
		for r in cx["refunds"]:
			api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT", **(
				{"payment_row": r["payment_row"]} if r.get("payment_row") else {}))
		api.check_out(x)
		return does

	def tells(self, x, tag) -> tuple:
		"""Las tres pantallas y la salida, iguales; lo que hace la salida."""
		said = self.said(x)
		does = self.leave(x)
		take, card, guest = does
		self.bad += [f"{tag}: {w} {said[w]}, la salida {does}" for w in ("ficha", "por cobrar")
		             if any(abs(a - b) > 0.011 for a, b in zip(said[w], does, strict=True))]
		if said["hoy"] is not None and abs(said["hoy"] - (take or -(card + guest))) > 0.011:
			self.bad.append(f"{tag}: hoy {said['hoy']}, la salida {does}")
		return does

	# --- el montaje ------------------------------------------------------------------------------------------------
	def group(self, n, pays, resident, clean) -> tuple:
		frappe.db.set_value("Property", PROP, "cleaning_fee", clean)
		self.day(0)
		ref = f"SP69-{uuid.uuid4().hex[:8]}"
		j = api.create_group_booking(
			property=PROP, group_name="UT Principal", check_in_date=d(0), check_out_date=d(2),
			rooms=json.dumps([{"room_type": self.rt, "count": 1 + n, "adults": 2}]), guest_name="UT Principal",
			phone=f"+5989963{next(PHONES) % 10000:04d}", booked_via="Booking.com", ota_ref=ref,
			ota_total=200.0 * (1 + n), master_index=0, master_pays=pays, tax_resident="1" if resident else "0")
		for r in j["created"]:
			self.guest(r, resident)
			if frappe.db.get_value("Reservation", r, "status") == "Pending Payment":
				api.confirm_pending_reservation(r)
		sale = {"id": "rev-" + ref, "ota_reservation_code": ref, "ota_name": "Booking.com", "status": "new", "amount": "200.00",
		        "currency": "USD", "payment_collect": "ota", "payment_type": "credit_card", "ota_commission": None,
		        "customer": {"name": "UT", "surname": "Principal"},
		        "rooms": [{"checkin_date": d(0), "checkout_date": d(2), "room_type_id": "sp69rt", "rate_plan_id": "x",
		                   "amount": "200.00", "days": {d(0): "100.00", d(1): "100.00"},
		                   "occupancy": {"adults": 2, "children": 0}, "meta": {"cancel_penalties": []}}]}
		for e in channex.revision_events(sale):
			cm._apply_event(self.conn, e)
		frappe.local.document_cache = {}
		x = next(r for r in j["created"] if frappe.db.get_value("Reservation", r, "ota_collect") == "Virtual card")
		if x != j["master_reservation"]:
			api.set_group_master(j["group_booking"], x)
		self.guest(x, resident)
		return j["group_booking"], x, [r for r in j["created"] if r != x]

	def guest(self, x, resident):
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport",
			"id_number": "SP" + x[-5:], "id_file": "/private/files/ut.png"})

	def asked(self, x) -> float:
		frappe.local.document_cache = {}
		c = api.reservation_detail(x).get("collection") or {}
		return round(flt(c.get("due")), 2) if c.get("state") == "to_collect" else 0.0

	def pays(self, x, how, unpaid):
		"""La tarjeta, en Caja («Sí») o en Kamra con lo del huésped en Caja («No»); `unpaid`: lo suyo que queda a deber."""
		move = lambda amount, card: caja.save_movement(json.dumps({  # noqa: E731
			"reservation": x, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta", "resident": "No",
			"virtual_card": card}))
		card = round(channel_payments.card_due(x), 2)
		if how == "Sí":
			move(card, "Sí")
			return
		own = round(flt(api.reservation_detail(x)["money"]["due"]) - card - unpaid, 2)
		if own > 0.02:
			move(own, "No")
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", card, kind="Payment",
		                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")

	def nights(self, n):
		for r in frappe.get_all("Reservation", filters={"property": PROP, "status": "Checked In"}, pluck="name"):
			post_room_night(frappe.get_doc("Reservation", r), d(n))

	def case(self, how, others, pays, resident, cover, clean, short, paid=False):
		n, in_house = (1, True) if others == "en casa" else (others, False)
		unpaid = CLEANING * (1.1 if resident else 1.0) if clean and not paid else 0.0
		nights, extra = (1, 2) if cover == "todo" else (2, 1)
		group, x, mates = self.group(n, pays, resident, clean)
		for o in mates:
			api.amend_stay(o, d(0 if in_house else 2), d(2 + nights), confirm_price=1)
		self.pays(x, how, unpaid)
		# lo de más: noches añadidas en el hotel, pagadas, y quitadas otra vez (y una de las vendidas, `short`)
		api.amend_stay(x, d(0), d(2 + extra), confirm_price=1)
		if (more := round(self.asked(x) - unpaid, 2)) > 0.02:
			api.record_advance(x, more, "Cash")
		out = 1 if short else 2
		api.amend_stay(x, d(0), d(out), confirm_price=1)
		api.check_in(x, room=self.rooms[0])
		for i, o in enumerate(mates if in_house else ()):
			api.check_in(o, room=self.rooms[i + 1])
		for k in range(out):
			self.nights(k)
			self.day(k + 1)
		owe = {o: self.said(o) for o in mates}
		does = self.tells(x, "la principal")
		for o in mates:
			after = self.said(o)
			more = 1000.0 if (how, others) == ("Sí", "en casa") else 0.011
			if any(a - b > more or b - a > 0.011 for a, b in ((owe[o]["ficha"][0], after["ficha"][0]),
			                                       (owe[o]["por cobrar"][0], after["por cobrar"][0]))):
				self.bad.append(f"la otra: antes {owe[o]}, tras la salida de la principal {after}")
		for k in range(self.now, 2):
			self.nights(k)
			self.day(k + 1)
		if not in_house:
			for i, o in enumerate(mates):
				api.check_in(o, room=self.rooms[i + 1])
		for k in range(2, 2 + nights):
			self.nights(k)
			self.day(k + 1)
		for o in mates:
			self.tells(o, "la otra")
		self.closed(group)
		return does, [owe[o]["ficha"][0] for o in mates]

	def closed(self, group):
		left = [flt(b) for b in frappe.get_all("Folio", filters={"group_booking": group, "folio_type": "Group"}, pluck="balance")]
		if any(abs(b) > 0.011 for b in left):
			self.bad.append(f"la cuenta del grupo queda en {left}")

	def alone(self, how, resident, clean, short):
		"""La otra, cancelada, y 100 de más en la cuenta del grupo: los devuelve la salida de la principal."""
		group, x, (other,) = self.group(1, ROOM, resident, clean)
		self.pays(x, how, CLEANING * (1.1 if resident else 1.0) if clean else 0.0)
		bill = open_group_folio(group)
		api.add_folio_payment(bill, "Cash", 450.0, kind="Payment")
		api.cancel_reservation(other, reason="UT")
		if (over := round(-flt(frappe.db.get_value("Folio", bill, "balance")) - 100, 2)) > 0:
			api.refund_folio_payment(bill, over, "Cash", "UT")
		out = 1 if short else 2
		api.amend_stay(x, d(0), d(out), confirm_price=1)
		api.check_in(x, room=self.rooms[0])
		for k in range(out):
			self.nights(k)
			self.day(k + 1)
		does = self.tells(x, "la principal sola")
		self.closed(group)
		return does, []

	def test_the_main_room_leaves_what_the_others_count_on(self):
		cases = [(self.case, c) for c in product(("No", "Sí"), (1, 2, "en casa"), (ROOM, ALL), (True, False),
		                                         ("todo", "parte"), (CLEANING, 0.0), (False, True))]
		cases += [(self.alone, c) for c in product(("No", "Sí"), (True, False), (CLEANING, 0.0), (False, True))]
		# lo de C10/B3: la limpieza, pagada en Caja con lo suyo; lo de Caja y lo de más pagan la noche de la otra (110) y a la
		# otra le queda su limpieza, que va siempre en la cuenta de su huésped, también con «Everything except liquor»
		told = {("No", 1, pays, True, "todo", CLEANING, False, True): ((0.0, 0.0, 110.0), [48.4]) for pays in (ROOM, ALL)}
		cases += [(self.case, c) for c in told]
		for fn, args in cases:
			with self.subTest(fn=fn.__name__, args=args):
				self.bad = []
				frappe.db.savepoint("sp69")
				try:
					got = fn(*args)
				finally:
					frappe.db.rollback(save_point="sp69")
					frappe.local.document_cache = {}
					self.day(0)
				self.assertEqual(self.bad, [], got)
				if args in told:
					self.assertEqual(got, told[args])

	# --- 69I: lo mismo, con dinero en la cuenta del grupo ------------------------------------------------------------
	def reads(self, x, tag, pago=True) -> list:
		"""Lo que dicen de `x` la ficha, «Por cobrar», «Hoy», el tope del enlace y «Pago», para medirlo con su salida. «Pago» de
		una habitación directa dice lo que falta de su anticipo, no de la estancia: solo se mira el de la de la tarjeta."""
		said = self.said(x)
		res = frappe.get_doc("Reservation", x)
		state = deposit_state(res)
		return [(tag, res.status, said, flt(api._left_for_a_link(res)),
		         flt(state.get("still_due", state["due"])) if pago else None)]

	def same(self, reads, does):
		take, card, guest = does
		for tag, status, said, link, pago in reads:
			self.bad += [f"{tag}: {w} {said[w]}, la salida {does}" for w in ("ficha", "por cobrar")
			             if any(abs(a - b) > 0.011 for a, b in zip(said[w], does, strict=True))]
			# antes de llegar «Hoy» se para en 0; si hay dinero del huésped a devolver, dice lo mismo que la ficha (D-HR-172)
			today = take or (0.0 if status == "Confirmed" and not said["hoy"] else -(card + guest))
			self.bad += [f"{tag}: {w} {v}, la salida {does}" for w, v, want in (
				("hoy", said["hoy"], today), ("enlace", link, take), ("pago", pago, take))
				if v is not None and abs(v - want) > 0.011]

	def charge(self, x, resident):
		"""La tarjeta, en Kamra, y el IVA del residente, en efectivo."""
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", round(channel_payments.card_due(x), 2),
		                      kind="Payment", idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		if resident:
			api.record_advance(x, 20.0, "Cash")

	def in_caja(self, x, resident, how):
		"""La tarjeta, en Caja Mayor («Sí»); o en Kamra, con el IVA del residente en Caja («No»)."""
		amount = round(channel_payments.card_due(x), 2) if how == "Sí" else 20.0 if resident else 0.0
		if how == "No":
			self.charge(x, False)
		if amount:
			caja.save_movement(json.dumps({
				"reservation": x, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta",
				"resident": "Sí" if resident else "No", "virtual_card": how, **({"includes_paid": "No"} if how == "No" else {})}))

	def just_in(self, n, held, more, resident, short, how=None, loose=0.0):
		"""Las otras `n`, por llegar; `held` en la cuenta del grupo; `more` noches de más, pagadas y quitadas; `how`, lo de Caja
		Mayor (`in_caja`; None, todo en Kamra); `loose`, dinero suelto del huésped en Kamra."""
		group, x, mates = self.group(n, ROOM, resident, 0.0)
		for o in mates:
			api.amend_stay(o, d(2), d(4), confirm_price=1)
		if how:
			self.in_caja(x, resident, how)
		else:
			self.charge(x, resident)
		if loose:
			api.record_advance(x, loose, "Cash")
		if held:
			api.add_folio_payment(open_group_folio(group), "Cash", held, kind="Payment")
		if more:
			api.amend_stay(x, d(0), d(2 + more), confirm_price=1)
			api.record_advance(x, more * (110.0 if resident else 100.0), "Cash")
		out = 1 if short else 2
		if more or short:
			api.amend_stay(x, d(0), d(out), confirm_price=1)
		reads = self.reads(x, "por llegar")
		api.check_in(x, room=self.rooms[0])
		reads += self.reads(x, "recién entrada")
		self.nights(0)
		reads += self.reads(x, "con la primera noche puesta")
		self.day(1)
		if not short:
			self.nights(1)
			self.day(2)
		reads += self.reads(x, "el día de salida")
		self.same(reads, self.leave(x))

	def last_with_its_own(self, n, over, extra, resident, short):
		"""Todas en casa; sobran `over` en la cuenta del grupo y la última en salir debe un consumo suyo de `extra`."""
		group, x, mates = self.group(n, ROOM, resident, 0.0)
		self.charge(x, resident)
		api.add_folio_payment(open_group_folio(group), "Cash", n * (220.0 if resident else 200.0) + over, kind="Payment")
		if short:
			api.amend_stay(x, d(0), d(1), confirm_price=1)
		for room, o in zip(self.rooms, (x, *mates), strict=False):
			api.check_in(o, room=room)
		last = mates[-1]
		if extra:
			api.post_stay_charge(last, "Minibar", "UT", extra)
		self.nights(0)
		self.day(1)
		if not short:
			self.nights(1)
			self.day(2)
		reads = self.reads(x, "la principal")
		early = self.reads(last, "la última, con todas en casa", pago=False) if n == 1 else []
		self.same(reads, self.leave(x))
		if short:
			self.nights(1)
			self.day(2)
		for o in mates[:-1]:
			self.same(self.reads(o, "la otra", pago=False), self.leave(o))
		reads = early + self.reads(last, "la última", pago=False)
		does = self.leave(last)
		self.same(reads, does)
		want = (round(extra * (1.1 if resident else 1.0), 2), 0.0, over)
		if does != want:
			self.bad.append(f"la salida de la última {does}, no {want}")
		self.closed(group)

	def test_with_money_on_the_groups_bill_every_screen_says_what_the_check_out_does(self):
		"""Recién entrada, la principal no pide lo que su dinero ya pagó de las otras; y la última habitación, con un consumo
		suyo y dinero de más en la cuenta del grupo, dice las dos cosas: cobra lo suyo y devuelve lo que sobra (69I)."""
		cases = [(self.just_in, c) for c in (
			(1, 100.0, 1, False, True), (1, 100.0, 1, True, True), (1, 150.0, 1, True, True), (1, 150.0, 1, False, False),
			(1, 100.0, 2, True, False), (1, 0.0, 1, False, True), (1, 10.0, 1, True, False), (2, 100.0, 1, False, True),
			(2, 150.0, 2, True, True), (2, 10.0, 2, False, False),
			# con dinero en Caja Mayor: recién entrada decía devolver 210 donde la salida devuelve 180 (los dos primeros)
			(1, 150.0, 2, False, False, "Sí", 30.0), (1, 150.0, 2, True, False, "Sí", 30.0), (1, 150.0, 1, False, False, "Sí"),
			(1, 150.0, 0, True, False, "Sí", 30.0), (2, 100.0, 2, True, False, "Sí", 30.0), (2, 100.0, 1, True, False, "Sí"),
			(2, 100.0, 0, False, False, "Sí", 30.0), (1, 150.0, 2, True, False, "No", 30.0), (1, 150.0, 1, False, False, "No"),
			(1, 150.0, 0, True, False, "No", 30.0), (2, 100.0, 2, False, False, "No", 30.0), (2, 100.0, 1, True, False, "No"),
			(2, 100.0, 0, False, False, "No", 30.0))]
		cases += [(self.last_with_its_own, c) for c in (
			(1, 0.0, 40.0, False, False), (1, 10.0, 40.0, False, False), (1, 10.0, 40.0, True, True),
			(1, 100.0, 40.0, False, True), (1, 100.0, 40.0, True, False), (1, 150.0, 40.0, False, False),
			(1, 100.0, 0.0, True, False), (2, 10.0, 40.0, True, False), (2, 100.0, 40.0, False, True),
			(2, 150.0, 0.0, False, False))]
		for fn, args in cases:
			with self.subTest(fn=fn.__name__, args=args):
				self.bad = []
				frappe.db.savepoint("sp69i")
				try:
					fn(*args)
				finally:
					frappe.db.rollback(save_point="sp69i")
					frappe.local.document_cache = {}
					self.day(0)
				self.assertEqual(self.bad, [])
