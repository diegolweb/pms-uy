"""82C: una habitación de un grupo paga en Caja Mayor justo lo que le faltaba y después pasa a ser para una persona más. Debe
la diferencia, y nada de lo que ya pagó se le vuelve a pedir (`saldo._priced_then`).

89B: una de plataforma vendida como Doble para dos y que ahora es una Triple para tres paga la persona en el hotel, con el
IVA de su habitación: la misma cifra en la ficha, en «Hoy», en el enlace, en el check-in y en la salida, y una sola factura
por todo."""

from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from itertools import product
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, checkin, checkout, ledger, party_change
from kamra import channel_manager as cm
from kamra import channel_payments as cp
from kamra.channel_manager import lock_channel_rates
from kamra.folio import open_folio, open_group_folio, party_difference, party_lines, post_remaining_nights
from kamra.localization import guest_document_changed
from kamra.patches.v48 import money_for_the_platforms_nights
from kamra.tests.audit_fixtures import d, make_guest, make_reservation, make_room, make_room_type

from kamra_uy.booking import residence
from kamra_uy.caja import api as caja
from kamra_uy.caja import saldo
from kamra_uy.caja.tests import test_dinero_73d as d73
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.caja.tests.test_factura_toda_la_venta import DAYS
from kamra_uy.fiscal import agency
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import uy_tax


class TestCambioPersonas(d73.TestDinero73D):
	def test_one_more_guest_after_paying_what_was_missing_owes_only_the_difference(self):
		frappe.db.set_value("Room Type", self.rt, {"adults_capacity": 3, "max_total_occupants": 3, "base_occupancy": 2,
		                                           "extra_adult_price": 50})
		frappe.clear_document_cache("Room Type", self.rt)
		a, b = self.rooms_of(2)
		api.record_advance(a, 50, "Cash", reference="UT 82C")
		self.in_the_book(a, 150.0)  # lo que le faltaba de sus 200, sin decir si los 50 van dentro
		self.in_the_book(b, 200.0)
		self.assertEqual([self.dues(a), self.dues(b)], [[0.0] * 3] * 2)
		seen = party_change.party_preview(a, 3)
		self.assertEqual((seen["current_amount"], seen["new_amount"]), (200.0, 300.0))
		with patch.object(frappe, "in_test", False):  # en las pruebas, Frappe no guarda el registro de cambios
			party_change.change_party(a, 3, expected_total=seen["new_amount"])
		self.assertEqual(caja.paid_before(a, "150", "USD")["includes"], "No")  # reabierta la hoja, los 50 siguen aparte
		self.assertEqual([round(x + y, 2) for x, y in zip(self.dues(a), self.dues(b), strict=True)], [100.0] * 3)
		self.enter(a, b)
		self.until(2)
		self.assertEqual(self.leaves_paid(a)[0] + self.leaves_paid(b)[0], 100.0)


class TestDiferenciaDePlataforma(tf.TestFactura):
	"""Cinco noches: la Doble a 210, 1.050 vendidas; la Triple para tres a 250, 1.250. La diferencia, 200; con el IVA de un
	residente en temporada, 220, y 105 de sus noches."""

	def setUp(self):
		super().setUp()
		residence.ensure_fields()
		agency.ensure_fields()
		self.high = lambda night: True
		self._stack.enter_context(patch.object(uy_tax.turismo, "en_alta_temporada", side_effect=lambda night: self.high(night)))
		self.now = 0
		for m in DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		frappe.db.set_value("Property", PROP, {"advance_percent": 0, "registration_fee": 0, "cleaning_fee": 0,
		                                       "business_date": d(0)})
		frappe.clear_document_cache("Property", PROP)
		self.dbl = make_room_type(PROP, "D89", base_price=210, adults_capacity=2, max_total_occupants=2, base_occupancy=2)
		self.trp = make_room_type(PROP, "T89", base_price=210, adults_capacity=3, max_total_occupants=3, base_occupancy=2,
		                          extra_adult_price=40)
		self.rooms = [make_room(PROP, self.trp, f"UY89-{n}") for n in (1, 2)]

	def sold(self, collect: str, resident: bool | None, room: int = 0, start: int = 0, guest: str | None = None,
	         total: float = 1050) -> str:
		"""Vendida Doble para dos por la plataforma, en una Triple. `resident`: lo que dice el documento, ya declarado; None,
		aún no se sabe."""
		uy = {} if resident is None else {
			"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport", "id_number": "UT89B",
			"id_file": "/private/files/ut.png"}
		guest = guest or make_guest("UT 89B", **uy)
		doc = make_reservation(
			PROP, self.trp, d(start), d(start + 5), room=self.rooms[room], guest=guest, source="OTA", auto_price=0,
			channel="Airbnb" if collect == "OTA" else "Booking.com", ota_ref=f"UT89-{uuid.uuid4().hex[:8]}", ota_collect=collect,
			amount_after_tax=total, ota_room_type=self.dbl, ota_sent=json.dumps({
				"check_in": str(d(start)), "check_out": str(d(start + 5)), "adults": 2, "children": 0, "total": total, "currency": "USD"}))
		lock_channel_rates(doc, total)
		doc.save(ignore_permissions=True)
		if resident is not None:
			residence.declare(doc.name, resident)
		return doc.name

	def charge(self, name: str, adults: int = 3) -> dict:
		"""Lo que hace la ventana «Cambiar personas» con la cifra que propone."""
		seen = self.as_user(tf.DESK_USER, party_change.party_preview, name, adults)
		x = seen["extra"]
		self.assertEqual(x["suggested"], 200)
		return {**x, **self.as_user(tf.DESK_USER, party_change.change_party, name, adults, expected_total=seen["current_amount"],
		                            extra_amount=x["suggested"], expected_extra=x["amount"])}

	def enters(self, name: str, room: int = 0) -> None:
		frappe.local.document_cache = {}
		api.check_in(name, room=self.rooms[room])

	def left(self, name: str) -> dict[str, float]:
		"""Lo que falta de cobrar al huésped en cada sitio, sin lo de la tarjeta virtual."""
		frappe.local.document_cache = {}
		res = frappe.get_doc("Reservation", name)
		page = api.reservation_detail(name)
		card = cp.card_due(name) if res.ota_collect == cp.VIRTUAL_CARD else 0.0
		out = {"ficha": page["money"]["due"] - card, "hoy": api._stay_balances([name])[name]["due"] - card,
		       "enlace": cp.guest_part(res, api.stay_account(name)["due"])}
		if res.status == "Confirmed":
			flow = checkin.checkin_flow(name)["billing"]
			out["check-in"] = flow["balance_due"] - flt(flow["card_due"])
		else:
			out["salida"] = api._checkout_projection([name])[name].due - card
		return {k: round(flt(v), 2) for k, v in out.items()}

	def test_cada_pantalla_dice_la_misma_cifra_y_se_paga_una_vez(self):
		wrong = []
		for collect, resident, paid in product(("OTA", "Virtual card", "Hotel"), (False, True), (False, True)):
			tag = f"{collect} {'residente' if resident else 'extranjero'} {'pagado' if paid else 'sin pagar'}"
			frappe.db.savepoint("ut_89b")
			name = self.sold(collect, resident)
			x = self.charge(name)
			# lo que falta: la persona con su IVA, el de las noches y, si cobra el hotel, la estancia
			owes = (325.0 if resident else 200.0) + (1050 if collect == "Hotel" else 0)
			if x["with_tax"] != (220 if resident else 200) or round(x["balance"] + x["with_tax"], 2) != owes:
				wrong.append(f"{tag}: la ventana dice {x['with_tax']} y {x['balance']}")
			for when in ("antes", "alojado"):
				said = self.left(name)
				if set(said.values()) != {owes}:
					wrong.append(f"{tag} {when}: {said}, debe {owes}")
				if when == "antes" and paid:
					api.record_advance(name, owes, "Cash", reference="UT 89B")
					owes = 0.0
					if set(self.left(name).values()) != {0.0}:
						wrong.append(f"{tag} pagado: {self.left(name)}")
				if when == "antes":
					self.enters(name)
			frappe.db.rollback(save_point="ut_89b")
			frappe.local.document_cache = {}
		self.assertEqual(wrong, [])

	def test_el_iva_es_el_de_su_primera_noche_se_apunte_cuando_se_apunte(self):
		for season, pct in ((lambda night: str(night) >= d(10), 10), (lambda night: str(night) < d(10), 0)):
			with self.subTest(pct=pct):
				frappe.db.savepoint("ut_89b")
				self.high = season
				self.core.season = {d(n) for n in range(40) if season(d(n))}
				name = self.sold("OTA", True, start=20)
				self.assertEqual(self.charge(name)["with_tax"], 200 + 2 * pct)
				self.assertEqual([x.gst_rate for x in party_lines(name)], [pct])
				# recepción lo corrige: la misma noche, el mismo IVA
				mine = party_difference(name)
				api.correct_folio_charge(mine.folio, mine.row, reason="UT", amount=100)
				self.assertEqual([(x.amount, x.gst_rate) for x in party_lines(name)], [(100, pct)])
				row = party_difference(name).row
				self.now = 20
				frappe.db.set_value("Property", PROP, "business_date", d(20))
				frappe.clear_document_cache("Property", PROP)
				with patch("kamra.checkin.nowdate", return_value=d(20)):
					self.enters(name)
				# al entrar, nada que corregir: ni se anula ni se vuelve a apuntar
				self.assertEqual([(x.row, x.amount, x.gst_rate) for x in party_lines(name)], [(row, 100, pct)])
				frappe.db.rollback(save_point="ut_89b")
				frappe.local.document_cache, self.now = {}, 0

	def test_el_documento_dicho_antes_de_llegar_le_pone_su_iva_y_lo_pagado_cuenta(self):
		name = self.sold("OTA", None)
		self.charge(name)
		api.record_advance(name, 200, "Cash", reference="UT 89B")
		self.assertEqual(set(self.left(name).values()), {0.0})
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", name, "guest"), {
			"uy_document_country": "Uruguay", "id_type": "Passport", "id_number": "UT89B"})
		residence.by_document(name)
		self.assertEqual([(x.amount, x.gst_rate) for x in party_lines(name)], [(200, 10)])  # uno, y con su marca
		self.assertEqual(set(self.left(name).values()), {125.0})  # 20 suyos y 105 de las noches
		self.enters(name)
		self.assertEqual(set(self.left(name).values()), {125.0})
		self.assertEqual([(x.amount, x.gst_rate) for x in party_lines(name)], [(200, 10)])

	def test_en_caja_mayor_antes_de_llegar_y_una_sola_factura_por_todo_despues(self):
		for resident, asks in ((False, 200.0), (True, 325.0)):
			with self.subTest(resident=resident):
				frappe.db.savepoint("ut_89b")
				name = self.sold("OTA", resident)
				self.charge(name)
				mov = self.as_user(tf.DESK_USER, caja.save_movement, json.dumps({
					"reservation": name, "amount": f"{asks:.2f}", "currency": "USD", "payment_method": "Efectivo",
					"resident": "Sí" if resident else "No"}))["name"]
				self.assertEqual(self.left(name)["ficha"], 0)
				before = self.as_user(tf.DESK_USER, tf.factura.preview, mov)
				self.assertEqual((flt(before["amount"]), before["platform_later"]), (asks, "Airbnb"))
				self.enters(name)
				frappe.local.document_cache = {}
				after = self.as_user(tf.DESK_USER, tf.factura.preview, mov)
				self.assertEqual((flt(after["amount"]), after["platform_later"], after["vat_differs"]), (1050 + asks, None, None))
				self.assertEqual(sum(flt(ln["amount"]) for ln in after["lines"]), 1050 + asks)
				self.assertEqual({flt(ln["rate"]) for ln in after["lines"]}, {10.0 if resident else 0.0})
				# y sale sin deber nada
				self.now = 5
				frappe.db.set_value("Property", PROP, "business_date", d(5))
				frappe.clear_document_cache("Property", PROP)
				saldo.settle_for_checkout(name)
				self.assertEqual(checkout.checkout_context(name)["collect"], [])
				frappe.db.rollback(save_point="ut_89b")
				frappe.local.document_cache, self.now = {}, 0

	def test_lo_que_ya_pago_se_dice_que_hay_que_devolverlo_este_donde_este(self):
		"""Pagada en la cuenta o en Caja Mayor, antes de llegar o alojado, y quitada a mano o sola, porque la plataforma ya cobra a
		esa persona. Con el dinero en Caja Mayor la ventana decía 0, y al quitarse sola nadie lo decía."""
		def said(name):
			return [c for c in frappe.get_all("Comment", filters={"reference_name": name}, pluck="content") if "200,00" in c and "devu" in c]

		for collect, where, how in product(("OTA", "Virtual card"), ("cuenta", "Caja Mayor"), ("a mano", "sola", "sola, alojado")):
			with self.subTest(collect=collect, where=where, how=how):
				frappe.db.savepoint("ut_89b")
				name = self.sold(collect, False)
				self.charge(name)
				if where == "cuenta":
					api.record_advance(name, 200, "Cash", reference="UT 89B")
				else:
					self.as_user(tf.DESK_USER, caja.save_movement, json.dumps({
						"reservation": name, "amount": "200.00", "currency": "USD", "payment_method": "Efectivo", "resident": "No"}))
				if how == "a mano":
					out = self.as_user(tf.DESK_USER, party_change.change_party, name, 2, expected_total=1050, extra_amount=0, expected_extra=200)
					self.assertEqual(out["credit"], 200)
				else:
					if how != "sola":
						self.enters(name)
					doc = frappe.get_doc("Reservation", name)
					sent = {**json.loads(doc.ota_sent), "adults": 3, "total": 1250}
					cm._change_stay(frappe._dict(property=PROP), name, {
						**{k: sent[k] for k in ("check_in", "check_out", "adults", "children", "total")}, "sold_in": sent["check_in"],
						"sold_out": sent["check_out"], "sent": sent, "changed": {"adults", "total"}, "over": [], "left": [], "currency": "USD",
						"ota_ref": doc.ota_ref, "guest_name": doc.guest_name, "channel": doc.channel, "payment_collect": "ota",
						"payment_type": "credit_card" if collect == "Virtual card" else "bank_transfer"}, self.dbl)
					self.assertEqual((party_lines(name), len(said(name))), ([], 1))
				frappe.db.rollback(save_point="ut_89b")
				frappe.local.document_cache = {}

	def test_lo_pagado_por_quien_no_viene_se_dice_igual_en_todas_partes_hasta_devolverlo(self):
		"""91C: quitada sin devolver, la entrada apuntaba 850 de Airbnb en vez de 1.050, nadie decía los 200 y, devueltos ya
		dentro, se le volvían a pedir. Con la tarjeta virtual se cobra ella entera, y después se devuelve."""
		def says(name):
			frappe.local.document_cache = {}
			page, day = api.reservation_detail(name), api.front_desk_snapshot(PROP, d(self.now))
			row = next(r for g in ("arrivals", "in_house") for r in day[g] if r["name"] == name)
			return [round(flt(x), 2) for x in (page["money"]["due"], page["collection"]["guest_refund"], row["to_give_back"])]

		wrong = []
		for collect, resident, group in product(("OTA", "Virtual card"), (False, True), (None, "sin principal", "con principal")):
			tag = f"{collect} {'residente' if resident else 'extranjero'} {group or 'suelta'}"
			frappe.db.savepoint("ut_91c")
			name = self.sold(collect, resident)
			if group:
				other = self.sold(collect, resident, room=1, guest=frappe.db.get_value("Reservation", name, "guest"))
				booking = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 91C", "check_in_date": d(0),
				                          "check_out_date": d(5), "master_reservation": name if group == "con principal" else None})
				booking.insert(ignore_permissions=True)
				frappe.db.set_value("Reservation", {"name": ("in", [name, other])}, "group_booking", booking.name)
				frappe.local.document_cache = {}
			paid = self.charge(name)["with_tax"]
			api.record_advance(name, paid, "Cash", reference="UT 91C")
			back = self.as_user(tf.DESK_USER, party_change.change_party, name, 2, expected_total=1155 if resident else 1050,
			                    extra_amount=0, expected_extra=200)["credit"]
			card = 1050 if collect == "Virtual card" else 0
			seen = {"antes": says(name)}
			self.enters(name)
			seen["dentro"] = says(name)
			if card:  # la tarjeta, entera; y entonces ya se puede devolver
				api.add_folio_payment(open_folio(frappe.get_doc("Reservation", name)), "Card", cp.card_due(name),
				                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{name}")
				seen["cobrada"] = says(name)
			owed = {k: [0.0, back, back] if k == "cobrada" or not card else [card, back, 0.0] for k in seen}
			lines = sum(flt(x.amount) for x in cp.platform_payment_lines(name))
			leaves = -round(api._checkout_projection([name])[name].due, 2)
			folio, row = frappe.db.get_value("Folio Payment", {"amount": paid, "parenttype": "Folio", "reference": "UT 91C"}, ["parent", "name"])
			api.refund_folio_payment(folio, back, "Cash", "UT 91C", payment_row=row)
			seen["devuelto"], owed["devuelto"] = says(name), [0.0, 0.0, 0.0]
			if (seen, lines, leaves) != (owed, 0 if card else 1050, back) or back != (115 if resident else 200):
				wrong.append(f"{tag}: {seen}, debe {owed}; plataforma {lines}, salida {leaves}")
			frappe.db.rollback(save_point="ut_91c")
			frappe.local.document_cache = {}
		self.assertEqual(wrong, [])

	def test_el_iva_pagado_aqui_y_quitado_es_del_huesped_hasta_devolverlo(self):
		"""92A: pagados los 105 del IVA y quitado, la entrada apuntaba 945 de Airbnb en vez de 1.050, nadie decía los 105 y,
		devueltos ya dentro, se volvían a pedir. Una seña de antes de que cobrara la plataforma sí sigue bajando el apunte."""
		def says(name):
			frappe.local.document_cache = {}
			page = api.reservation_detail(name)["collection"]
			row = next(r for g in ("arrivals", "in_house") for r in api.front_desk_snapshot(PROP, d(0))[g] if r["name"] == name)
			return flt(page["refund"] or page["guest_refund"]), flt(row["to_give_back"]), max(self.left(name).values())

		def document(name, uruguayan):
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", name, "guest"), "uy_document_country",
			                    "Uruguay" if uruguayan else "Argentina")
			if frappe.db.get_value("Reservation", name, "status") == "Confirmed":
				residence.declare(name, uruguayan)
			else:
				guest_document_changed(reservation=name)

		wrong = []
		for collect, when, advance in (("OTA", "antes", 0), ("OTA", "dentro", 0), ("Virtual card", "antes", 0),
		                               ("Virtual card", "dentro", 0), ("OTA", "antes", 50)):
			tag = f"{collect}, quitado {when}, seña {advance}"
			frappe.db.savepoint("ut_92a")
			name = self.sold(collect, not advance)
			if advance:
				frappe.db.set_value("Reservation", name, "ota_collect", "Hotel")
				api.record_advance(name, advance, "Cash", reference="UT seña")
				was = frappe.get_doc("Reservation", name)
				frappe.db.set_value("Reservation", name, "ota_collect", collect)
				cp.collector_changed(frappe.get_doc("Reservation", name), was)  # como al guardarla
				document(name, True)
			back = 105 - advance
			api.record_advance(name, back, "Cash", reference="UT 92A")
			if when == "dentro":
				self.enters(name)
			document(name, False)
			seen = [says(name)]
			document(name, True)  # vuelve el IVA: ya está pagado
			seen.append(says(name))
			document(name, False)
			if when == "antes":
				self.enters(name)
			if collect == "Virtual card":
				api.add_folio_payment(open_folio(frappe.get_doc("Reservation", name)), "Card", cp.card_due(name),
				                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{name}")
			seen.append(says(name))
			lines = sum(flt(x.amount) for x in cp.platform_payment_lines(name))
			folio, row = frappe.db.get_value("Folio Payment", {"parenttype": "Folio", "reference": "UT 92A"}, ["parent", "name"])
			api.refund_folio_payment(folio, back, "Cash", "UT 92A", payment_row=row)
			seen.append(says(name))
			# con la tarjeta por cobrar, «Hoy» pide la tarjeta: lo que se devuelve después lo dice la ficha
			first = (back, 0.0 if collect == "Virtual card" else back, 0.0)
			want = [first, (0.0, 0.0, 0.0), (back, back, 0.0), (0.0, 0.0, 0.0)]
			if seen != want or lines != (1050 - advance if collect == "OTA" else 0):
				wrong.append(f"{tag}: {seen}, debe {want}; plataforma {lines}")
			frappe.db.rollback(save_point="ut_92a")
			frappe.local.document_cache = {}
		self.assertEqual(wrong, [])

	def gone(self, collect: str, resident: bool = False, paid_in: str = "cuenta", room: int = 0, **kw) -> tuple[str, float]:
		"""Pagada la persona de más y quitada después: (reserva, lo que pagó)."""
		name = self.sold(collect, resident, room=room, **kw)
		paid = self.charge(name)["with_tax"]
		if paid_in == "cuenta":
			api.record_advance(name, paid, "Bank Transfer", reference="UT 92B")
		else:
			self.in_caja(name, paid, resident)
		self.as_user(tf.DESK_USER, party_change.change_party, name, 2, expected_total=1155 if resident else 1050,
		             extra_amount=0, expected_extra=200)
		return name, paid

	def in_caja(self, name: str, amount: float, resident: bool = False, **card) -> None:
		self.as_user(tf.DESK_USER, caja.save_movement, json.dumps({
			"reservation": name, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": "Tarjeta" if card else "Efectivo",
			"resident": "Sí" if resident else "No", "includes_paid": "Sí" if card else "No", **card}))

	def told(self, name: str) -> dict[str, float]:
		"""Lo que cada sitio dice que hay que devolverle al huésped, ya alojado."""
		frappe.local.document_cache = {}
		row = next(r for r in api.front_desk_snapshot(PROP, d(self.now))["in_house"] if r["name"] == name)
		return {k: round(flt(v), 2) for k, v in {
			"ficha": api.reservation_detail(name)["collection"]["guest_refund"], "hoy": row["to_give_back"],
			"lista": sum(x["amount"] for x in cp.to_collect(PROP)["rows"] if x["name"] == name and x["state"] == "refund")}.items()}

	def test_la_tarjeta_que_no_paso_no_tapa_lo_que_se_le_debe_al_huesped(self):
		"""92B: la cuenta debe lo de la tarjeta y tapaba lo que el huésped pagó por quien no viene: salía sin que nadie se lo
		dijera. Se dice y la salida lo para hasta devolverlo; lo que se reclama a la plataforma, igual antes y después."""
		for resident, back in ((False, 200), (True, 115)):
			with self.subTest(resident=resident):
				frappe.db.savepoint("ut_92b")
				name, paid = self.gone("Virtual card", resident)
				self.enters(name)
				cp.mark_card_declined(name)
				self.assertEqual(self.told(name), {"ficha": back, "hoy": back, "lista": back})
				self.now = 5
				frappe.db.set_value("Property", PROP, "business_date", d(5))
				frappe.clear_document_cache("Property", PROP)
				post_remaining_nights(frappe.get_doc("Reservation", name))
				sheet = checkout.checkout_context(name)
				row = frappe.db.get_value("Folio Payment", {"amount": paid, "parenttype": "Folio", "reference": "UT 92B"}, ["parent", "name"], as_dict=True)
				self.assertEqual([(x["amount"], x["payment_row"]) for x in sheet["refunds"]], [(back, row.name)])
				for leave in (api.check_out, checkout.settle_and_check_out, ledger.quick_checkout):
					with self.assertRaisesRegex(frappe.ValidationError, f"is owed US.{back}"):
						leave(name)
				bill = api.folio_invoice(row.parent)
				self.assertEqual((bill["stay"]["refund_now"], [x["row"] for x in bill["refundable"] if not x.get("card")]), (back, [row.name]))
				with self.assertRaises(frappe.ValidationError):
					api.refund_folio_payment(row.parent, back + 1, "Cash", "UT 92B")
				api.refund_folio_payment(row.parent, back, "Cash", "UT 92B", payment_row=row.name)
				self.assertEqual(self.told(name), {"ficha": 0, "hoy": 0, "lista": 0})
				self.assertEqual((cp.card_due(name), api.reservation_detail(name)["collection"]["due"]), (1050, 1050))
				api.check_out(name)
				frappe.db.rollback(save_point="ut_92b")
				frappe.local.document_cache = {}
				self.now = 0

	def test_devolver_desde_la_cuenta_no_propone_la_tarjeta_virtual(self):
		"""92B: proponía el último pago, el de la tarjeta; Kamra entendía que volvía a ella y se lo pedía otra vez al huésped."""
		name, paid = self.gone("Virtual card", True)
		self.enters(name)
		folio = open_folio(frappe.get_doc("Reservation", name))
		api.add_folio_payment(folio, "Card", 1050, idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{name}")
		pays = api.folio_invoice(folio)["refundable"]
		self.assertEqual([(x["left"], bool(x.get("card"))) for x in pays], [(paid, False), (1050, True)])
		self.assertEqual([x["payment_row"] for x in checkout.checkout_context(name)["refunds"]], [pays[0]["row"]])
		for said in ({"payment_row": pays[0]["row"]}, {}):  # el que propone la cuenta, y sin decir ninguno
			frappe.db.savepoint("ut_92b")
			api.refund_folio_payment(folio, 115, "Cash", "UT 92B", **said)
			self.assertEqual((self.told(name), self.left(name)["ficha"], cp.card_due(name)), ({"ficha": 0, "hoy": 0, "lista": 0}, 0, 0))
			frappe.db.rollback(save_point="ut_92b")
			frappe.local.document_cache = {}
		api.refund_folio_payment(folio, 115, "Card", "UT 92B", payment_row=pays[1]["row"])  # a propósito, a la tarjeta
		self.assertEqual(cp.card_due(name), 115)

	def test_con_la_tarjeta_en_caja_hoy_devuelve_lo_que_la_ficha(self):
		"""Revisión 90-E, 1: con la tarjeta cobrada en Caja («Sí»), «Hoy» decía 115 de los 220."""
		name, paid = self.gone("Virtual card", True)
		self.enters(name)
		self.in_caja(name, 1050, True, virtual_card="Sí")
		self.assertEqual(self.told(name), {"ficha": paid, "hoy": paid, "lista": paid})

	def test_con_la_tarjeta_sin_contestar_nadie_dice_que_se_deba_nada(self):
		"""Revisión 90-E, 3: cobrada en el mostrador sin decir de quién era, la ficha anunciaba 1.250 a devolver con los 200 en
		la cuenta y, con ellos en Caja, la ficha y «Hoy» los pedían."""
		for n, paid_in in enumerate(("cuenta", "caja")):
			with self.subTest(paid_in=paid_in):
				frappe.db.savepoint("ut_90e")
				name, _paid = self.gone("Virtual card", False, paid_in, start=10 + n)
				self.now = 10 + n
				frappe.db.set_value("Property", PROP, "business_date", d(self.now))
				frappe.clear_document_cache("Property", PROP)
				self.enters(name, 1)
				api.add_folio_payment(open_folio(frappe.get_doc("Reservation", name)), "Card", 1050, reference="mostrador")
				self.assertTrue(cp.card_asks(frappe.get_doc("Reservation", name)))
				self.assertEqual(self.told(name), {"ficha": 0, "hoy": 0, "lista": 0})
				row = next(r for r in api.front_desk_snapshot(PROP, d(self.now))["in_house"] if r["name"] == name)
				asked = [max(0, x) for x in (api.reservation_detail(name)["money"]["due"], row["balance_due"])]
				self.assertEqual(asked, [0, 0])
				frappe.db.rollback(save_point="ut_90e")
				frappe.local.document_cache = {}

	def given_back(self, name: str, amount: float, reference: str) -> None:
		folio, row = frappe.db.get_value("Folio Payment", {"parenttype": "Folio", "reference": reference}, ["parent", "name"])
		api.refund_folio_payment(folio, amount, "Cash", "UT 92C", payment_row=row)

	def test_un_traslado_pagado_y_anulado_es_del_huesped_y_lo_de_la_plataforma_va_entero(self):
		"""Airbnb se apuntaba en 990 y nadie decía los 60 (92C, b)."""
		for collect in ("OTA", "Virtual card"):
			with self.subTest(collect):
				frappe.db.savepoint("ut_92c")
				name = self.sold(collect, False)
				folio = open_folio(frappe.get_doc("Reservation", name))
				api.add_folio_charge(folio, "Misc", "Traslado", 60)
				api.record_advance(name, 60, "Cash", reference="UT 92C")
				api.void_folio_charge(folio, frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Traslado"}), "UT 92C")
				frappe.local.document_cache = {}
				self.assertEqual(api.reservation_detail(name)["collection"]["guest_refund"], 60)
				self.enters(name)
				if collect == "Virtual card":
					self.assertEqual(self.told(name)["ficha"], 60)
					api.add_folio_payment(folio, "Card", cp.card_due(name), idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{name}")
				else:
					self.assertEqual(sum(flt(x.amount) for x in cp.platform_payment_lines(name)), 1050)
				self.assertEqual(self.told(name), {"ficha": 60, "hoy": 60, "lista": 60})
				self.given_back(name, 60, "UT 92C")
				self.assertEqual((self.told(name), max(self.left(name).values())), ({"ficha": 0, "hoy": 0, "lista": 0}, 0))
				frappe.db.rollback(save_point="ut_92c")

	def test_de_lo_que_sobra_la_sena_de_antes_es_de_la_plataforma_y_el_resto_del_huesped(self):
		"""Seña de 50 cuando cobraba el hotel y 150 por la persona que se quita: decía 200 y apuntaba 1.050 (92C, c)."""
		name = self.sold("Hotel", False)
		api.record_advance(name, 50, "Cash", reference="UT seña")
		doc = frappe.get_doc("Reservation", name)
		doc.ota_collect = "OTA"
		doc.save(ignore_permissions=True)
		self.charge(name)
		api.record_advance(name, 150, "Cash", reference="UT 92C")
		self.as_user(tf.DESK_USER, party_change.change_party, name, 2, expected_total=1050, extra_amount=0, expected_extra=200)
		frappe.local.document_cache = {}
		self.assertEqual(api.reservation_detail(name)["collection"]["refund"], 150)
		self.enters(name)
		self.assertEqual(self.told(name), {"ficha": 150, "hoy": 150, "lista": 150})
		self.assertEqual(sum(flt(x.amount) for x in cp.platform_payment_lines(name)), 1000)
		self.given_back(name, 150, "UT 92C")
		self.assertEqual((self.told(name), max(self.left(name).values())), ({"ficha": 0, "hoy": 0, "lista": 0}, 0))

	def test_lo_pagado_por_la_habitacion_con_lo_suyo_no_es_lo_de_quien_no_viene(self):
		"""200 en Caja por quien no viene y la tarjeta del mostrador, que era la del huésped («No») o la de la plataforma
		(«Sí»): con «No», la ficha y «Hoy» le pedían 200 que no debe; con «Sí», «Hoy» callaba los 200 (92C, d)."""
		for its_card in (0, 1):
			with self.subTest(its_card=its_card):
				frappe.db.savepoint("ut_92c")
				name, _paid = self.gone("Virtual card", False, "caja")
				self.enters(name)
				folio = open_folio(frappe.get_doc("Reservation", name))
				api.add_folio_payment(folio, "Card", 1050, reference="mostrador")
				cp.answer_card_payment(frappe.db.get_value("Folio Payment", {"parent": folio, "reference": "mostrador"}), its_card)
				told = self.told(name)
				row = next(r for r in api.front_desk_snapshot(PROP, d(0))["in_house"] if r["name"] == name)
				self.assertEqual((api.reservation_detail(name)["money"]["due"], row["balance_due"]), (0, 0))
				if its_card:
					self.assertEqual(told, {"ficha": 200, "hoy": 200, "lista": 200})
				else:
					self.assertEqual((told["ficha"], cp.card_due(name)), (1250, 1050))
				frappe.db.rollback(save_point="ut_92c")

	def test_en_un_grupo_de_plataforma_lo_cobrado_en_caja_lo_dicen_hoy_y_la_ultima_en_salir(self):
		"""Revisión 90-E, 2: ya dentro, lo de Airbnb se tomaba por parte de los 200 de Caja y las dos salían callando."""
		name, _paid = self.gone("OTA", False, "caja")
		other = self.sold("OTA", False, room=1, guest=frappe.db.get_value("Reservation", name, "guest"))
		booking = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 90E", "check_in_date": d(0),
		                          "check_out_date": d(5)}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", {"name": ("in", [name, other])}, "group_booking", booking)
		frappe.local.document_cache = {}
		self.enters(name)
		self.enters(other, 1)
		self.assertEqual(sum(self.told(x)["hoy"] for x in (name, other)), 200)
		self.assertEqual(sum(self.told(x)["lista"] for x in (name, other)), 200)
		self.now = 5
		frappe.db.set_value("Property", PROP, "business_date", d(5))
		frappe.clear_document_cache("Property", PROP)
		said = [checkout.settle_and_check_out(x).get("give_back") for x in (name, other)]
		self.assertIsNone(said[0])
		self.assertIn("200", " ".join(said[1]))

	def pair(self, resident: bool, main: bool, first: str = "OTA", second: float = 1050) -> tuple[str, str]:
		"""Dos de Airbnb del mismo titular, 1.050 cada una, en un grupo; `main`, la primera paga por las dos; `first`, quién cobra
		la primera; `second`, lo que vale la otra."""
		a = self.sold(first, resident)
		b = self.sold("OTA", resident, room=1, guest=frappe.db.get_value("Reservation", a, "guest"), total=second)
		booking = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 92D", "check_in_date": d(0),
		                          "check_out_date": d(5), **({"master_reservation": a, "payment_mode": "Master"} if main else {})})
		frappe.db.set_value("Reservation", {"name": ("in", [a, b])}, "group_booking", booking.insert(ignore_permissions=True).name)
		frappe.local.document_cache = {}
		return a, b

	def of_the_two(self, names: tuple) -> tuple[float, float, float, float]:
		"""(lo que se devuelve según la ficha, según «Hoy» y según la lista; lo que se pide) entre las dos."""
		frappe.local.document_cache = {}
		board = api.front_desk_snapshot(PROP, d(self.now))
		rows = {r["name"]: r for g in ("arrivals", "in_house") for r in board[g] if r["name"] in names}
		pages = [api.reservation_detail(n)["money"] for n in names]
		return (sum(flt(((m.get("outside") or {}).get("over") or {}).get("amount")) for m in pages),
		        sum(flt(r["to_give_back"]) for r in rows.values()),
		        sum(x["amount"] for x in cp.to_collect(PROP)["rows"] if x["name"] in names and x["state"] == "refund"),
		        sum(flt(m["due"]) for m in pages))

	def leave_both(self, names: tuple) -> list:
		self.now = 5
		frappe.db.set_value("Property", PROP, "business_date", d(5))
		frappe.clear_document_cache("Property", PROP)
		return [checkout.settle_and_check_out(n).get("give_back") for n in names]

	def test_en_un_grupo_lo_que_pago_la_plataforma_apuntado_en_caja_no_se_devuelve(self):
		"""92D: con los 2.100 de las dos en un solo movimiento se pedía devolver 1.050 ya dentro, y antes de llegar los 2.100,
		también con 1.050 en cada una. Lo que trae de más sí se dice."""
		for main in (False, True):
			for amounts, over in (((2100, 0), 0), ((1050, 1050), 0), ((1700, 0), 0), ((2160, 0), 60)):
				with self.subTest(main=main, amounts=amounts):
					frappe.db.savepoint("ut_92d")
					names = self.pair(False, main)
					for name, amount in zip(names, amounts):
						if amount:
							self.in_caja(name, amount)
					self.assertEqual(self.of_the_two(names), (over, over, over, 0))
					self.enters(names[0])
					self.assertEqual(self.of_the_two(names), (over, over, over, 0))
					self.enters(names[1], 1)
					self.assertEqual(self.of_the_two(names), (over, over, over, 0))
					first, last = self.leave_both(names)
					self.assertIsNone(first)
					self.assertIn("60", " ".join(last)) if over else self.assertIsNone(last)
					frappe.db.rollback(save_point="ut_92d")
					frappe.local.document_cache = {}
					self.now = 0

	def test_en_un_grupo_de_plataforma_el_iva_pagado_en_caja_paga_a_las_dos_y_quitado_se_devuelve(self):
		"""92D: ya dentro, los 1.050 de Airbnb se tomaban por parte de los 210 de Caja: a la segunda se le pedían otra vez sus
		105 y, quitado el IVA, nadie decía que había que devolverlos."""
		for main in (False, True):
			for amounts, gone, back in (((210, 0), False, 0), ((210, 0), True, 210), ((105, 105), True, 210)):
				with self.subTest(main=main, amounts=amounts, gone=gone):
					frappe.db.savepoint("ut_92d")
					names = self.pair(True, main)
					for name, amount in zip(names, amounts):
						if amount:
							self.in_caja(name, amount, True)
					if gone:
						frappe.db.set_value("Guest", frappe.db.get_value("Reservation", names[0], "guest"), "uy_document_country", "Argentina")
						for name in names:
							residence.declare(name, False)
					self.assertEqual(self.of_the_two(names), (back, back, back, 0))
					self.enters(names[0])
					self.enters(names[1], 1)
					self.assertEqual(self.of_the_two(names), (back, back, back, 0))
					first, last = self.leave_both(names)
					self.assertIsNone(first)
					self.assertIn("210", " ".join(last)) if back else self.assertIsNone(last)
					frappe.db.rollback(save_point="ut_92d")
					frappe.local.document_cache = {}
					self.now = 0

	def test_en_un_grupo_con_una_del_hotel_se_pide_lo_que_falta_y_se_devuelve_solo_lo_del_huesped(self):
		"""92E: la del hotel, con 500 de 1.050 en Caja al lado de los 1.050 de Airbnb, salía sin pedir los 550 (D-HR-165). Y con
		2.100 en la del hotel (las dos ventas), 105 en la de Airbnb y el IVA quitado después, se pedía devolver 1.155 en vez de 105 (90F-2)."""
		for main in (False, True):
			for amounts, resident, back, asks in (((500, 1050), False, 0, 550), ((1050, 1050), False, 0, 0), ((2100, 105), True, 105, 0)):
				with self.subTest(main=main, amounts=amounts):
					frappe.db.savepoint("ut_92e")
					try:
						names = self.pair(resident, main, "Hotel")
						for name, amount in zip(names, amounts):
							if amount:
								self.in_caja(name, amount, resident)
						if resident:
							frappe.db.set_value("Guest", frappe.db.get_value("Reservation", names[0], "guest"), "uy_document_country", "Argentina")
							for name in names:
								residence.declare(name, False)
						self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						self.enters(names[0])
						self.enters(names[1], 1)
						self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						if asks:
							with self.assertRaisesRegex(frappe.ValidationError, "550"):
								self.leave_both(names)
						else:
							first, last = self.leave_both(names)
							self.assertIsNone(first)
							self.assertIn("105", " ".join(last)) if back else self.assertIsNone(last)
					finally:
						frappe.db.rollback(save_point="ut_92e")
						frappe.local.document_cache = {}
						self.now = 0

	def test_en_un_grupo_de_tres_las_ventas_netas_de_comision_se_miran_juntas(self):
		"""94B: con 2.555 en un movimiento por las tres de Airbnb (3.150 menos su comisión) se pedía devolver 455: la comisión de las
		tres caía sobre la última. Lo que trae de más sobre dos o sobre las tres sí se dice."""
		self.rooms.append(make_room(PROP, self.trp, "UY89-3"))
		for main in (False, True):
			for amount, over in ((2555, 0), (3210, 60), (2160, 60)):
				with self.subTest(main=main, amount=amount):
					frappe.db.savepoint("ut_94b")
					try:
						names = self.pair(False, main)
						names += (self.sold("OTA", False, room=2, guest=frappe.db.get_value("Reservation", names[0], "guest")),)
						frappe.db.set_value("Reservation", names[2], "group_booking", frappe.db.get_value("Reservation", names[0], "group_booking"))
						self.in_caja(names[0], amount)
						self.assertEqual(self.of_the_two(names), (over, over, over, 0))
						for room, name in enumerate(names):
							self.enters(name, room)
						self.assertEqual(self.of_the_two(names), (over, over, over, 0))
						*_first, last = self.leave_both(names)
						self.assertIn("60", " ".join(last)) if over else self.assertIsNone(last)
					finally:
						frappe.db.rollback(save_point="ut_94b")
						frappe.local.document_cache = {}
						self.now = 0

	def test_en_un_grupo_con_una_del_hotel_el_iva_que_no_se_apunto_se_pide(self):
		"""94B: de residentes, 2.100 en la del hotel (las dos ventas, sin los 105 de su IVA) y 105 en la de Airbnb: Kamra decía que
		sobraban 945 y faltan 105. Neta de comisión (1.155 + 850), ni falta ni sobra; 550 por los 1.050 de Airbnb, siguen siendo del huésped."""
		for main in (False, True):
			for amounts, resident, back, asks in (((2100, 105), True, 0, 105), ((2005, 105), True, 0, 0), ((2205, 105), True, 0, 0),
			                                      ((1600, 0), False, 550, 0)):
				with self.subTest(main=main, amounts=amounts):
					frappe.db.savepoint("ut_94b")
					try:
						names = self.pair(resident, main, "Hotel")
						for name, amount in zip(names, amounts):
							if amount:
								self.in_caja(name, amount, resident)
						self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						self.enters(names[0])
						self.enters(names[1], 1)
						self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						if asks:
							with self.assertRaisesRegex(frappe.ValidationError, "105"):
								self.leave_both(names)
						else:
							first, last = self.leave_both(names)
							self.assertIsNone(first)
							self.assertIn("550", " ".join(last)) if back else self.assertIsNone(last)
					finally:
						frappe.db.rollback(save_point="ut_94b")
						frappe.local.document_cache = {}
						self.now = 0

	def test_en_un_grupo_mixto_se_pide_lo_que_falta_y_se_devuelve_lo_que_sobra(self):
		"""95A: una del hotel y otra de Airbnb. (a) Residentes, 1.900 y 105 (neta y sin un IVA): devolver 745, y faltan 105. (b) 1.900 por
		las dos en la de Airbnb: pedía al huésped los 200 de comisión. (c) 500 en la del hotel, con las dos ya alojadas o sin apuntar
		lo de Airbnb: nadie pedía los 550. (d) 1.900 y 850: las pantallas devolvían 650 y la salida, 850."""
		for main in (False, True):
			for amounts, resident, housed, back, asks in (
					((1900, 105), True, False, 0, 105), ((0, 1900), False, False, 0, 0), ((500, 1050), False, True, 0, 550),
					((500, 0), False, False, 0, 550), ((500, 0), False, True, 0, 550), ((1900, 850), False, False, 850, 0),
					((1050, 850), False, True, 0, 0)):
				with self.subTest(main=main, amounts=amounts, housed=housed):
					frappe.db.savepoint("ut_95a")
					try:
						names = self.pair(resident, main, "Hotel")
						if housed:
							self.enters(names[0])
							self.enters(names[1], 1)
						for name, amount in zip(names, amounts):
							if amount:
								said = saldo.asks_includes(frappe.get_doc("Reservation", name), {
									"amount": amount, "currency": "USD", "payment_method": "Efectivo"})
								self.in_caja(name, amount, resident, payment_method="Efectivo", includes_paid=said["includes"])
						self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						if not housed:
							self.enters(names[0])
							self.enters(names[1], 1)
							self.assertEqual(self.of_the_two(names), (back, back, back, asks))
						for order in (names, names[::-1]):
							frappe.db.savepoint("ut_95a_out")
							if asks:
								with self.assertRaisesRegex(frappe.ValidationError, str(asks)):
									self.leave_both(order)
							else:
								first, last = self.leave_both(order)
								self.assertIsNone(first)
								self.assertIn(str(back), " ".join(last)) if back else self.assertIsNone(last)
							frappe.db.rollback(save_point="ut_95a_out")
							frappe.local.document_cache = {}
					finally:
						frappe.db.rollback(save_point="ut_95a")
						frappe.local.document_cache = {}
						self.now = 0

	def test_una_de_antes_de_subir_con_su_iva_pagado_justo_lo_dice_al_quitarlo(self):
		"""90F-1: el parche tomaba los 105 del IVA que pagó el huésped por dinero de Airbnb: quitados después, Airbnb se apuntaba 945
		y nadie los decía. Lo que ya sobraba (una seña de 50) sigue siendo de la plataforma."""
		for paid, same in ((105, 0), (155, 155)):
			with self.subTest(paid=paid):
				frappe.db.savepoint("ut_92e")
				try:
					name = self.sold("Hotel", True)  # la seña, de cuando cobraba el hotel
					api.record_advance(name, paid, "Bank Transfer", reference="UT 92E")
					frappe.db.set_value("Reservation", name, {"ota_collect": "OTA", cp.SAME_MONEY: 0})
					frappe.local.document_cache = {}
					money_for_the_platforms_nights.execute()
					self.assertEqual(frappe.db.get_value("Reservation", name, cp.SAME_MONEY), same)
					if not same:
						frappe.db.set_value("Guest", frappe.db.get_value("Reservation", name, "guest"), "uy_document_country", "Argentina")
						residence.declare(name, False)
						self.enters(name)
						self.assertEqual(self.told(name), {"ficha": 105, "hoy": 105, "lista": 105})
						self.assertEqual(sum(flt(x.amount) for x in cp.platform_payment_lines(name)), 1050)
				finally:
					frappe.db.rollback(save_point="ut_92e")
					frappe.local.document_cache = {}

	def test_en_un_grupo_con_tarjeta_virtual_lo_que_falta_en_caja_no_incluye_lo_ya_pagado(self):
		"""94A: la mitad del IVA (52,50) en la cuenta y la otra en Caja: la hoja proponía «Sí, lo incluye» y se le volvía a pedir."""
		a = self.sold("Virtual card", True)
		b = self.sold("Virtual card", True, room=1, guest=frappe.db.get_value("Reservation", a, "guest"))
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 94A", "check_in_date": d(0),
		                        "check_out_date": d(5)}).insert(ignore_permissions=True).name
		for name in (a, b):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		api.record_advance(a, 52.5, "Cash", reference="UT 94A")
		money = {"amount": 52.5, "currency": "USD", "payment_method": "Efectivo"}
		asked = saldo.asks_includes(frappe.get_doc("Reservation", a), money)
		self.assertEqual((asked["paid"], asked["includes"]), (52.5, "No"))
		# con el IVA entero no cuadra con lo que falta: lo dice recepción (96C)
		self.assertIsNone(saldo.asks_includes(frappe.get_doc("Reservation", a), {**money, "amount": 105})["includes"])
		self.in_caja(a, 52.5, True, virtual_card="No", includes_paid=asked["includes"])
		self.assertEqual([(x["ficha"], x["enlace"]) for x in map(self.left, (a, b))], [(0.0, 0.0), (105.0, 105.0)])

	def test_la_tarjeta_cobrada_en_caja_despues_de_salir_se_apunta_y_lo_del_huesped_se_devuelve(self):
		"""94A: sale habiendo pagado él en efectivo lo de la tarjeta virtual, y la tarjeta se cobra luego en Caja («Sí»): Kamra la
		seguía pidiendo y se podía cobrar dos veces."""
		name = self.sold("Virtual card", False)
		self.enters(name)
		folio = frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"})
		api.add_folio_payment(folio, "Cash", 1050, reference="UT 94A")
		self.now = 5
		frappe.db.set_value("Property", PROP, "business_date", d(5))
		frappe.clear_document_cache("Property", PROP)
		api.check_out(name)

		def listed():
			frappe.local.document_cache = {}
			return [(r["state"], r["amount"]) for r in cp.to_collect(PROP)["rows"] if r["name"] == name]
		self.assertEqual(listed(), [("left", 1050)])
		self.in_caja(name, 1050, False, virtual_card="Sí")
		self.assertEqual(listed(), [("refund", 1050)])
		api.refund_folio_payment(folio, 1050, "Cash", "UT 94A")
		self.assertEqual(listed(), [])

	def out_with_the_card_to_charge(self, resident: bool, rooms: int = 1, paid: float = 1050) -> list[str]:
		"""Salieron con su tarjeta virtual sin cobrar: la pagó el huésped en efectivo."""
		names = list(self.pair(resident, False, "Virtual card")) if rooms == 2 else [self.sold("Virtual card", resident)]
		for i, name in enumerate(names):
			if i:
				frappe.db.set_value("Reservation", name, {"ota_collect": "Virtual card", "channel": frappe.db.get_value("Reservation", names[0], "channel")})
				frappe.local.document_cache = {}
			self.enters(name, i)
			api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}), "Cash", paid, reference="UT 95A")
		self.now = 5
		frappe.db.set_value("Property", PROP, "business_date", d(5))
		frappe.clear_document_cache("Property", PROP)
		for name in names:
			api.check_out(name)
		return names

	def cards(self, names: list) -> list:
		frappe.local.document_cache = {}
		rows = cp.to_collect(PROP)["rows"]
		return [[(r["state"], r["amount"]) for r in rows if r["name"] == name] for name in names]

	def corrected(self, name: str, amount: float, **values) -> None:
		self.as_user(tf.DESK_USER, caja.save_movement, json.dumps({
			"name": frappe.db.get_value(saldo.DOCTYPE, {"reservation": name}), "reservation": name, "amount": f"{amount:.2f}", "currency": "USD",
			**values}))

	def test_un_si_puesto_por_error_despues_de_salir_se_corrige_y_la_tarjeta_vuelve_a_por_cobrar(self):
		"""95A: el «Sí, es la tarjeta» de una que salió sin cobrarla, corregido a «No» o a efectivo, la dejaba cobrada y pedía
		devolver al huésped lo suyo. Vuelto a decir que sí, se cobra una vez."""
		for resident, paid in ((False, 1050), (True, 1155)):
			for right in ({"payment_method": "Tarjeta", "virtual_card": "No"}, {"payment_method": "Efectivo", "virtual_card": ""}):
				with self.subTest(resident=resident, right=right):
					frappe.db.savepoint("ut_95a")
					try:
						names = self.out_with_the_card_to_charge(resident, paid=paid)
						self.assertEqual(self.cards(names), [[("left", 1050)]])
						self.in_caja(names[0], paid, resident, virtual_card="Sí")
						self.assertEqual(self.cards(names), [[("refund", paid)]])
						for _again in range(2):
							self.corrected(names[0], paid, **right)
							self.assertEqual(self.cards(names), [[("left", 1050)]])
							self.assertEqual(cp.card_due(names[0]), 1050)
							self.assertEqual(frappe.db.get_value("Folio", {"reservation": names[0]}, "balance"), 0)
							self.corrected(names[0], paid, payment_method="Tarjeta", virtual_card="Sí")
							self.assertEqual(self.cards(names), [[("refund", paid)]])
					finally:
						frappe.db.rollback(save_point="ut_95a")
						frappe.local.document_cache = {}
						self.now = 0

	def test_un_si_por_las_tarjetas_de_dos_habitaciones_cobra_las_dos(self):
		"""95A: 2.100 en Caja, en una, por las dos tarjetas virtuales del grupo: la otra se seguía pidiendo y se cobraba dos veces. Si no
		llega entera (1.500), se pide como antes."""
		names = self.out_with_the_card_to_charge(False, rooms=2)
		self.assertEqual(self.cards(names), [[("left", 1050)]] * 2)
		self.in_caja(names[0], 2100, False, virtual_card="Sí")
		self.assertEqual(self.cards(names), [[("refund", 1050)]] * 2)
		self.corrected(names[0], 1500, payment_method="Tarjeta", virtual_card="Sí")
		self.assertEqual(self.cards(names), [[("refund", 1050)], [("left", 1050)]])

	def test_alojadas_un_si_por_las_tarjetas_de_dos_habitaciones_paga_las_dos(self):
		for amount, asks in ((2100, 0), (1500, 1050)):
			with self.subTest(amount=amount):
				frappe.db.savepoint("ut_95a")
				try:
					names = self.pair(False, False, "Virtual card")
					frappe.db.set_value("Reservation", names[1], {
						"ota_collect": "Virtual card", "channel": frappe.db.get_value("Reservation", names[0], "channel")})
					frappe.local.document_cache = {}
					self.in_caja(names[0], amount, False, virtual_card="Sí")
					self.assertEqual(self.of_the_two(names), (0, 0, 0, asks))
					self.enters(names[0])
					self.enters(names[1], 1)
					self.assertEqual(self.of_the_two(names), (0, 0, 0, asks))
					if asks:
						with self.assertRaisesRegex(frappe.ValidationError, "1,050"):
							self.leave_both(names)
					else:
						self.assertEqual(self.leave_both(names), [None, None])
						self.assertEqual([cp.card_due(n) for n in names], [0, 0])
				finally:
					frappe.db.rollback(save_point="ut_95a")
					frappe.local.document_cache = {}
					self.now = 0

	def test_el_iva_de_un_si_no_da_por_cobrada_la_tarjeta_pequena_de_otra(self):
		"""95D: de residentes, 1.155 por la tarjeta de una (1.050 y su IVA) daba también por cobrada la de la otra, de 105, y nadie la
		pedía. Con las dos y su IVA (1.270,50), las paga las dos."""
		for amount, asks in ((1155, 115.5), (1270.5, 0)):
			with self.subTest(amount=amount):
				frappe.db.savepoint("ut_95d")
				try:
					names = self.pair(True, False, "Virtual card", second=105)
					frappe.db.set_value("Reservation", names[1], {
						"ota_collect": "Virtual card", "channel": frappe.db.get_value("Reservation", names[0], "channel")})
					frappe.local.document_cache = {}
					self.assertEqual([cp.card_due(n) for n in names], [1050, 105])
					self.in_caja(names[0], amount, True, virtual_card="Sí")
					self.assertEqual(self.of_the_two(names), (0, 0, 0, asks))
					for i, name in enumerate(names):
						self.enters(name, i)
					self.assertEqual(self.of_the_two(names), (0, 0, 0, asks))
					if asks:
						with self.assertRaisesRegex(frappe.ValidationError, "115.50"):
							self.leave_both(names)
					else:
						self.leave_both(names)
						self.assertEqual([cp.card_due(n) for n in names], [0, 0])
				finally:
					frappe.db.rollback(save_point="ut_95d")
					frappe.local.document_cache = {}
					self.now = 0

	def test_el_si_con_el_que_salio_corregido_a_no_deja_la_tarjeta_por_cobrar(self):
		"""95D: el huésped pagó una vez, se apuntó como la tarjeta virtual y salió. Corregido a «No», la tarjeta seguía cobrada y nadie
		la pedía. Cobrada de verdad, al huésped se le devuelve lo suyo."""
		for resident, paid in ((False, 1050), (True, 1155)):
			with self.subTest(resident=resident):
				frappe.db.savepoint("ut_95d")
				try:
					name = self.sold("Virtual card", resident)
					self.enters(name)
					self.in_caja(name, paid, resident, virtual_card="Sí")
					self.leave_both((name,))
					self.assertEqual(self.cards([name]), [[]])
					self.corrected(name, paid, payment_method="Tarjeta", virtual_card="No")
					self.assertEqual(self.cards([name]), [[("left", 1050)]])
					self.assertEqual(cp.card_due(name), 1050)
					api.add_folio_payment(frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"}), "Card", 1050,
					                      reference="UT 95D", idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut95d:{name}", kind="Payment")
					self.assertEqual(self.cards([name]), [[("refund", 1050)]])
				finally:
					frappe.db.rollback(save_point="ut_95d")
					frappe.local.document_cache = {}
					self.now = 0

	def test_en_un_grupo_la_tarjeta_que_no_paso_deja_dicho_todo_lo_que_se_devuelve(self):
		"""95B, 1: 105 del IVA quitado y 100 en la cuenta del grupo. La ficha decía 100, «Hoy» 105 y la lista 205; la salida
		proponía 105 y, devueltos, otros 100."""
		name, other = self.pair(True, True, "Virtual card")
		api.record_advance(name, 105, "Bank Transfer", reference="UT 95B")
		bill = open_group_folio(frappe.db.get_value("Reservation", name, "group_booking"))
		api.add_folio_payment(bill, "Cash", 100, kind="Payment")
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", name, "guest"), "uy_document_country", "Argentina")
		residence.declare(name, False)
		self.enters(name)
		self.enters(other, 1)
		cp.mark_card_declined(name)
		self.assertEqual(self.told(name), {"ficha": 205, "hoy": 205, "lista": 205})
		with self.assertRaisesRegex(frappe.ValidationError, "is owed US.205"):
			api.check_out(name)
		refunds = checkout.checkout_context(name)["refunds"]
		self.assertEqual(sorted((r["folio"] == bill, r["amount"]) for r in refunds), [(False, 105), (True, 100)])
		for r in refunds:
			api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT 95B", payment_row=r.get("payment_row"))
		self.assertEqual(self.told(name), {"ficha": 0, "hoy": 0, "lista": 0})
		self.assertEqual(checkout.checkout_context(name)["refunds"], [])

	def test_en_un_grupo_hoy_dice_lo_que_sobra_en_su_cuenta(self):
		"""95B, 2: con 100 de más en la cuenta del grupo, 40 en Caja y la tarjeta virtual sin cobrar, «Hoy» lo callaba. 96B: dice
		también los 40, como la ficha y la lista; y los 105 de Caja de dos cuyas tarjetas no pasaron, que callaba."""
		for in_caja, in_group, declined in ((40, 100, False), (105, 0, True)):
			with self.subTest(in_caja=in_caja, in_group=in_group, declined=declined):
				frappe.db.savepoint("ut_96b")
				try:
					name, other = self.pair(False, True, "Virtual card")
					frappe.db.set_value("Reservation", other, "ota_collect", "Virtual card")
					self.in_caja(name, in_caja, virtual_card="No")
					if in_group:
						api.add_folio_payment(open_group_folio(frappe.db.get_value("Reservation", name, "group_booking")), "Cash", in_group, kind="Payment")
					self.enters(name)
					self.enters(other, 1)
					if declined:
						cp.mark_card_declined(name)
						cp.mark_card_declined(other)
					told, over = self.told(name), (api.reservation_detail(name)["money"].get("outside") or {})["over"]["amount"]
					self.assertEqual((told["ficha"] + over, told["hoy"], told["lista"]), (in_caja + in_group,) * 3)
					self.assertEqual([r["amount"] for r in checkout.checkout_context(name)["refunds"]], [in_group] if in_group else [])
				finally:
					frappe.db.rollback(save_point="ut_96b")
					frappe.local.document_cache = {}

	def test_con_la_tarjeta_en_caja_hoy_devuelve_lo_que_sobra_en_la_cuenta(self):
		"""95B, 3: la tarjeta cobrada en Caja («Sí») y un traslado pagado y anulado: «Hoy» ponía «Pagado»."""
		name = self.sold("Virtual card", True)
		other = self.sold("Hotel", True, room=1, guest=frappe.db.get_value("Reservation", name, "guest"))
		booking = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 95B", "check_in_date": d(0),
		                          "check_out_date": d(5), "master_reservation": name, "payment_mode": "Master"}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", {"name": ("in", [name, other])}, "group_booking", booking)
		frappe.local.document_cache = {}
		self.in_caja(name, 1050, True, virtual_card="Sí")
		folio = open_folio(frappe.get_doc("Reservation", name))
		api.add_folio_charge(folio, "Misc", "Traslado", 60)
		api.record_advance(name, 66, "Cash", reference="UT 95B")
		api.void_folio_charge(folio, frappe.get_doc("Folio", folio).charges[-1].name, "UT 95B")
		self.enters(name)
		self.enters(other, 1)
		self.assertEqual(self.told(name), {"ficha": 66, "hoy": 66, "lista": 66})
		saldo.settle_for_checkout(name)  # lo primero que hace la ventana de la salida
		self.assertEqual([r["amount"] for r in checkout.checkout_context(name)["refunds"]], [66])

	def test_el_check_in_dice_lo_que_se_devuelve_como_la_ficha(self):
		"""95B, 4: pagada la persona y quitada antes de entrar, «Quién paga» ponía «queda por pagar 0» y nada de devolver."""
		for collect, paid_in, state in (("OTA", "cuenta", "refund_due"), ("Virtual card", "cuenta", "to_collect"),
		                                ("OTA", "caja", None)):
			with self.subTest(collect=collect, paid_in=paid_in):
				frappe.db.savepoint("ut_95b")
				name, paid = self.gone(collect, False, paid_in)
				frappe.local.document_cache = {}
				page, bill = api.reservation_detail(name), checkin.checkin_flow(name)["billing"]
				if state:
					self.assertEqual((bill["collection"]["state"], bill["collection"]["guest_refund"], bill["left_outside"]), (state, paid, None))
					self.assertEqual(bill["collection"], page["collection"])
				else:
					self.assertEqual((bill["collection"], bill["left_outside"]["amount"]), (None, page["money"]["outside"]["over"]["amount"]))
				frappe.db.rollback(save_point="ut_95b")
				frappe.local.document_cache = {}
		bill = checkin.checkin_flow(self.sold("OTA", False))["billing"]
		self.assertEqual((bill["collection"], bill["left_outside"]), (None, None))

	def of_group(self, letters: str, resident: bool) -> list[str]:
		"""Un grupo sin principal: H la cobra el hotel; O, Airbnb, con sus 200 de comisión; V, la tarjeta virtual. Con una letra, suelta."""
		names: list[str] = []
		for i, letter in enumerate(letters):
			names.append(self.sold({"H": "Hotel", "O": "OTA", "V": "Virtual card"}[letter], resident, room=i,
			                       guest=frappe.db.get_value("Reservation", names[0], "guest") if names else None))
			if letter == "O":
				frappe.db.set_value("Reservation", names[-1], "commission_amount", 200)
		if len(names) > 1:
			booking = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 96A", "check_in_date": d(0),
			                          "check_out_date": d(5)})
			frappe.db.set_value("Reservation", {"name": ("in", names)}, "group_booking", booking.insert(ignore_permissions=True).name)
		frappe.local.document_cache = {}
		return names

	def all_leave(self, names: tuple) -> tuple[float, float, float]:
		"""Salen en ese orden, cobrando y devolviendo lo que propone la salida: (cobrado, devuelto al huésped, vuelto a la tarjeta)."""
		self.now = 5
		frappe.db.set_value("Property", PROP, "business_date", d(5))
		frappe.clear_document_cache("Property", PROP)
		paid = back = card = 0.0
		for name in names:
			frappe.local.document_cache = {}
			saldo.settle_for_checkout(name)
			asked = checkout.checkout_context(name)
			for r in asked["refunds"]:
				api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT 96A", payment_row=r.get("payment_row"))
				back += r["amount"]
			for c in asked["collect"]:
				api.add_folio_payment(c["folio"], "Cash", c["amount"], kind="Payment")
				paid += c["amount"]
			for said in checkout.settle_and_check_out(name).get("give_back") or []:
				amount = int(re.sub(r"[.,]", "", re.search(r"US\$\s?([\d.,]+[.,]\d\d)", said)[1])) / 100
				if "goes back to the virtual card" in said:
					card += amount
				else:
					back += amount
		return round(paid, 2), round(back, 2), round(card, 2)

	def as_said(self, names: list, back: float, asks: float, card: float = 0) -> None:
		"""Antes de entrar y alojadas, la ficha, «Hoy», la lista y el check-in piden `asks` y devuelven `back`, y la ficha dice que
		vuelve `card` a la tarjeta; y la salida, en los dos órdenes, lo mismo."""
		for housed in (False, True):
			if housed:
				for i, name in enumerate(names):
					self.enters(name, i)
			else:
				self.assertEqual(sum(max(0, flt(checkin.checkin_flow(n)["billing"]["balance_due"])) for n in names), asks)
			frappe.local.document_cache = {}
			pages = [api.reservation_detail(n) for n in names]
			board = [r for r in api.front_desk_snapshot(PROP, d(0))["in_house" if housed else "arrivals"] if r["name"] in names]
			rows = [r for r in cp.to_collect(PROP)["rows"] if r["name"] in names]
			outside = [p["money"].get("outside") or {} for p in pages]
			self.assertEqual({k: round(sum(map(flt, x)), 2) for k, x in {
				"pide la ficha": [max(0, p["money"]["due"]) for p in pages], "pide «Hoy»": [max(0, r["balance_due"]) for r in board],
				"pide la lista": [r["amount"] for r in rows if r["state"] != "refund"],
				"devuelve la ficha": [flt((p["collection"] or {}).get("guest_refund")) or flt((o.get("over") or {}).get("amount"))
				                      for p, o in zip(pages, outside, strict=True)],
				"devuelve «Hoy»": [r["to_give_back"] for r in board], "devuelve la lista": [r["amount"] for r in rows if r["state"] == "refund"],
				"a la tarjeta": [o.get("card_back") for o in outside]}.items()}, {
				"pide la ficha": asks, "pide «Hoy»": asks, "pide la lista": asks, "devuelve la ficha": back, "devuelve «Hoy»": back,
				"devuelve la lista": back, "a la tarjeta": card}, housed)
		for order in (names, names[::-1]):
			frappe.db.savepoint("ut_96a_out")
			self.assertEqual(self.all_leave(order), (asks, back, card))
			frappe.db.rollback(save_point="ut_96a_out")
			frappe.local.document_cache = {}
			self.now = 0

	def platform_shortens(self, name: str) -> None:
		"""La plataforma la deja en tres noches, 630, con su registro (en las pruebas Frappe no lo guarda)."""
		doc = frappe.get_doc("Reservation", name)
		sent = {**json.loads(doc.ota_sent), "check_out": str(d(3)), "total": 630}
		cm._change_stay(frappe._dict(property=PROP), name, {
			**{k: sent[k] for k in ("check_in", "check_out", "adults", "children", "total")}, "sold_in": sent["check_in"],
			"sold_out": sent["check_out"], "sent": sent, "changed": {"check_out", "total"}, "over": [], "left": [], "currency": "USD",
			"ota_ref": doc.ota_ref, "guest_name": doc.guest_name, "channel": doc.channel, "payment_collect": "ota",
			"payment_type": "credit_card"}, self.dbl)
		frappe.get_doc({"doctype": "Version", "ref_doctype": "Reservation", "docname": name, "data": json.dumps({"changed": [
			["amount_after_tax", f"US$ {doc.amount_after_tax:.2f}", "US$ 693.00"], ["tax_amount", f"US$ {doc.tax_amount:.2f}", "US$ 63.00"]]}),
		}).insert(ignore_permissions=True)

	@contextmanager
	def anew(self, **case):
		"""Cada caso, desde cero."""
		frappe.db.savepoint("ut_96a")
		try:
			with self.subTest(**case):
				yield
		finally:
			frappe.db.rollback(save_point="ut_96a")
			frappe.local.document_cache = {}
			self.now = 0

	def test_en_un_grupo_sin_principal_la_salida_devuelve_tambien_lo_de_la_cuenta_del_grupo(self):
		"""96A, 3: con dinero en la cuenta de un grupo sin principal, las pantallas devolvían 205 o 100 y la salida, 105 o nada."""
		for amounts, in_bill, back in (((1155, 1050), 100, 205), ((1200,), 1000, 100)):
			with self.anew(amounts=amounts):
				names = self.of_group("HH", False)
				for name, amount in zip(names, amounts, strict=False):
					self.in_caja(name, amount)
				bill = open_group_folio(frappe.db.get_value("Reservation", names[0], "group_booking"))
				api.add_folio_payment(bill, "Cash", in_bill, kind="Payment")
				self.as_said(names, back, 0)

	def test_el_iva_que_va_dentro_del_cobro_de_la_tarjeta_no_vuelve_a_ella(self):
		"""96A, 6: 1.155 por la tarjeta de 1.050 de un residente («Sí») decía que 105 volvían a la tarjeta, y son su IVA (D-HR-181).
		Vuelve lo que pase de ahí; lo de un extranjero o de una cancelada, entero; y de una acortada, su IVA contra lo que se cargó,
		también si la acortó la plataforma."""
		for letters, resident, amount, shorter, first, back, card in (
				("V", True, 1155, None, 0, 0, 0), ("VV", True, 2310, None, 0, 0, 0), ("V", True, 1200, None, 0, 0, 45),
				("V", True, 1155, None, 105, 105, 0), ("V", True, 1155, "hotel", 0, 0, 462), ("V", True, 1155, "plataforma", 0, 0, 462),
				("V", True, 1050, "hotel", 0, 0, 420), ("V", True, 1050, "plataforma", 0, 0, 420), ("V", False, 1155, None, 0, 0, 105)):
			with self.anew(letters=letters, resident=resident, amount=amount, shorter=shorter, first=first):
				names = self.of_group(letters, resident)
				if first:
					api.record_advance(names[0], first, "Cash", reference="UT 96A")
				self.in_caja(names[0], amount, resident, virtual_card="Sí")
				if shorter == "hotel":
					api.amend_stay(names[0], str(d(0)), str(d(3)), confirm_price=1)
				elif shorter:
					self.platform_shortens(names[0])
				self.as_said(names, back, 0, card)
		with self.anew(cancelled=True):
			name, = self.of_group("V", True)
			self.in_caja(name, 1155, True, virtual_card="Sí")
			api.cancel_reservation(name, "Guest request", waive_fee=1)
			self.assertEqual(self.cards([name]), [[("refund", 1155)]])

	def test_lo_que_falta_justo_por_la_comision_que_dijo_la_plataforma_es_ella(self):
		"""96A, 7 y 9: una del hotel y otra de Airbnb (1.050, llegan 850), de residentes. Con 500 de seña, 1.400 y 105 decía que se
		devolvieran 745, y faltan 105. Con 2.110 por las dos (1.155, 850 y 105) pedía los 200 de comisión."""
		for first, amounts, asks in ((500, (1400, 105), 105), (0, (2110, 0), 0), (0, (0, 2110), 0)):
			with self.anew(first=first, amounts=amounts):
				names = self.of_group("HO", True)
				if first:
					api.record_advance(names[0], first, "Cash", reference="UT 96A")
				for name, amount in zip(names, amounts, strict=True):
					if amount:
						self.in_caja(name, amount, True)
				self.as_said(names, 0, asks)

	def test_a_la_venta_de_airbnb_le_falta_la_comision_y_ademas_una_persona(self):
		"""96A2: una del hotel, otra de Airbnb y una persona de más (200) en una de las dos, con un movimiento por todo. Con 1.900 decía que
		se devolvieran 650, o pedía 400 si se apuntaba en la de Airbnb: faltan 200. Quitada después de pagar 2.100, son del huésped."""
		for extra, paid_in in product((0, 1), (0, 1)):
			for resident, amount, gone, asks, back in ((False, 1900, False, 200, 0), (False, 2100, False, 0, 0), (True, 1900, False, 430, 0),
			                                           (True, 2005, False, 325, 0), (False, 2100, True, 0, 200)):
				with self.anew(extra=extra, paid_in=paid_in, resident=resident, amount=amount, gone=gone):
					names = self.of_group("HO", resident)
					self.charge(names[extra])
					self.in_caja(names[paid_in], amount, resident)
					if gone:
						now = self.as_user(tf.DESK_USER, party_change.party_preview, names[extra], 2)["current_amount"]
						self.as_user(tf.DESK_USER, party_change.change_party, names[extra], 2, expected_total=now, extra_amount=0, expected_extra=200)
						if not extra:  # el precio de la del hotel bajó: su registro, que Frappe no guarda en las pruebas
							frappe.get_doc({"doctype": "Version", "ref_doctype": "Reservation", "docname": names[0], "data": json.dumps({
								"changed": [["amount_after_tax", "US$ 1250.00", "US$ 1050.00"]]})}).insert(ignore_permissions=True)
					for housed in (False, True):
						for i, name in enumerate(names if housed else ()):
							self.enters(name, i)
						self.assertEqual(self.of_the_two(names), (back, back, back, asks), housed)
					for order in (names, names[::-1]):
						frappe.db.savepoint("ut_96a_out")
						self.assertEqual(self.all_leave(order), (asks, back, 0))
						frappe.db.rollback(save_point="ut_96a_out")
						frappe.local.document_cache = {}
						self.now = 0

	def test_la_lista_dice_lo_pagado_en_caja_por_quien_ya_no_viene_a_una_de_la_plataforma(self):
		"""96A, 13: una de Airbnb suelta, con 200 de una persona más en Caja y quitada: la ficha los devolvía y la lista callaba."""
		name, paid = self.gone("OTA", paid_in="caja")
		self.assertEqual(paid, 200)
		self.as_said([name], paid, 0)

	def test_dos_habitaciones_de_un_solo_huesped_cada_una_lo_suyo(self):
		a = self.sold("OTA", True)
		b = self.sold("OTA", True, room=1, guest=frappe.db.get_value("Reservation", a, "guest"))
		self.charge(b)
		for enter in (None, 0, 1):
			if enter is not None:
				self.enters((a, b)[enter], enter)
			self.assertEqual((set(self.left(a).values()), set(self.left(b).values())), ({105.0}, {325.0}), enter)

	def test_la_sena_de_un_grupo_se_pregunta_y_no_se_adivina(self):
		"""96C (D-HR-167): 500 de seña en Kamra y 800 en Caja por cada una. No se sabe si los 800 llevan la seña: la hoja no propone
		nada y manda lo que diga recepción. Venía puesto «Sí», y se pedían 500 ya pagados. Sin respuesta (una hoja vieja) no se pide
		nada, como antes; y si la seña se apunta también en Caja, faltan los 550."""
		self.rooms.append(make_room(PROP, self.trp, "UY89-3"))
		one, other = (0, 1), (1, 0)
		for letters, first, amounts, says, order, asks in (
				("HH", 500, (800, 800), "No", one, 0), ("HH", 500, (800, 800), "Sí", other, 500), ("HH", 500, (800, 800), None, one, 0),
				("HH", 500, (800, 800), None, other, 0), ("HH", 1050, (525, 525), "No", other, 0), ("HH", 1050, (525, 525), "Sí", one, 525),
				("HH", 500, (540, 1050), "No", one, 10), ("HH", 500, (540, 1050), "Sí", other, 510), ("HH", 500, (500, 1050), "Sí", one, 550),
				("HHO", 500, (800, 800), "No", one, 0), ("HHO", 500, (800, 800), "Sí", other, 500)):
			with self.anew(letters=letters, first=first, amounts=amounts, says=says, order=order):
				names = self.of_group(letters, False)
				api.record_advance(names[0], first, "Cash", reference="UT 96C")
				for i in order:
					asked = saldo.asks_includes(frappe.get_doc("Reservation", names[i]), {
						"amount": amounts[i], "currency": "USD", "payment_method": "Efectivo"})
					self.assertEqual((asked["paid"], asked["includes"]), (0, "No") if i else (first, None))
					self.in_caja(names[i], amounts[i], payment_method="Efectivo", includes_paid="No" if i else says)
				self.as_said(names, 0, asks)
		# y vale lo último que diga, sin tocar el monto: sin respuesta y luego «Sí» no pedía nada, y «No» y luego «Sí», 250
		for answers, asks in ((("No", "Sí"), 500), ((None, "Sí"), 500), (("Sí", "No"), 0), (("No", "Sí", "No"), 0)):
			with self.anew(answers=answers):
				names = self.of_group("HH", False)
				api.record_advance(names[0], 500, "Cash", reference="UT 96C")
				self.in_caja(names[0], 800, payment_method="Efectivo", includes_paid=answers[0])
				self.in_caja(names[1], 800)
				mov = frappe.db.get_value("UY Cash Movement", {"reservation": names[0]}, "name")
				for says in answers[1:]:
					self.as_user(tf.DESK_USER, caja.save_movement, json.dumps({"name": mov, "includes_paid": says, "paid_before": "500.00"}))
				self.as_said(names, 0, asks)

	def test_en_un_grupo_del_hotel_se_pide_lo_que_falta_en_caja(self):
		"""96A, 1: 500 por una de 1.050 y 1.050 por la otra, las dos del hotel, salían sin pedir los 550 (D-HR-165). Lo que le sobra a
		una paga a la otra, y el redondeo no se pide."""
		self.rooms.append(make_room(PROP, self.trp, "UY89-3"))
		for others, amounts, asks in ((("Hotel",), (500, 1050), 550), (("Hotel",), (1250, 300), 550), (("Hotel",) * 2, (500, 1050), 1600),
		                              (("Virtual card",), (500, 0), 550), (("Hotel",), (1000, 1100), 0), (("Hotel",), (2100, 0), 0),
		                              (("Hotel",), (1049.5, 1050), 0)):
			with self.subTest(others=others, amounts=amounts):
				frappe.db.savepoint("ut_96a")
				try:
					names = [self.sold("Hotel", False)]
					guest = frappe.db.get_value("Reservation", names[0], "guest")
					names += [self.sold(x, False, room=i, guest=guest) for i, x in enumerate(others, 1)]
					frappe.db.set_value("Reservation", {"name": ("in", names)}, "group_booking", frappe.get_doc({
						"doctype": "Group Booking", "property": PROP, "group_name": "UT 96A", "check_in_date": d(0),
						"check_out_date": d(5)}).insert(ignore_permissions=True).name)
					frappe.local.document_cache = {}
					for name, amount in zip(names, amounts, strict=False):
						if amount:
							self.in_caja(name, amount)
					if "Virtual card" in others:
						self.in_caja(names[1], 1050, virtual_card="Sí")
					self.assertEqual(sum(checkin.checkin_flow(n)["billing"]["balance_due"] for n in names), asks)
					for housed in (False, True):
						for i, name in enumerate(names if housed else ()):
							self.enters(name, i)
						self.assertEqual(self.of_the_two(names), (0, 0, 0, asks))
						board = api.front_desk_snapshot(PROP, d(0))["in_house" if housed else "arrivals"]
						self.assertEqual(sum(r["balance_due"] for r in board if r["name"] in names), asks)
						self.assertEqual(sum(r["amount"] for r in cp.to_collect(PROP)["rows"] if r["name"] in names), asks)
					for order in (names, names[::-1]):
						frappe.db.savepoint("ut_96a_out")
						if asks:
							with self.assertRaisesRegex(frappe.ValidationError, "is still owed"):
								self.leave_both(order)
							self.now = 5
							for name in order:
								saldo.settle_for_checkout(name)
							self.assertEqual(sum(x["amount"] for n in order for x in checkout.checkout_context(n)["collect"]), asks)
						else:
							self.assertEqual(self.leave_both(order), [None] * len(order))
						frappe.db.rollback(save_point="ut_96a_out")
						frappe.local.document_cache = {}
						self.now = 0
				finally:
					frappe.db.rollback(save_point="ut_96a")
					frappe.local.document_cache = {}
					self.now = 0


def load_tests(loader, _tests, _pattern):
	"""Solo las de aquí: las que hereda ya corren en su módulo."""
	import unittest
	return unittest.TestSuite([TestCambioPersonas(
		"test_one_more_guest_after_paying_what_was_missing_owes_only_the_difference"), *(
		TestDiferenciaDePlataforma(n) for n in vars(TestDiferenciaDePlataforma) if n.startswith("test_"))])
