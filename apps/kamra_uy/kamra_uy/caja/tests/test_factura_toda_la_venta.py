"""Lote 69 (69C): la factura de un movimiento es por todo lo cobrado por la estancia, una sola vez (D-HR-163/164), y el
aviso de IVA dice el que se cobró (L68d-p-1); y lo que queda por cobrar se avisa antes (69C2). Dinero y fiscal: una prueba por comportamiento, contra la base del banco y el
core simulado de `test_factura` (sus pruebas no se repiten aquí). Los casos, por las llamadas de las pantallas."""

from __future__ import annotations

import json
import uuid
from decimal import ROUND_HALF_UP, Decimal
from itertools import count, product
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, checkout, night_audit
from kamra.folio import open_folio, open_group_folio
from kamra.payments import gateway_refund_reference, record_gateway_refund, settle_payment_link
from kamra.tests.audit_fixtures import d, make_room
from kamra_uy.booking import residence
from kamra_uy.caja import api as caja, factura, rules, saldo, venta
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.caja.tests.test_factura import DESK_USER, GOOD_RUT, HOME
from kamra_uy.fiscal import agency, connector, fx
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import uy_tax

PHONES = count(1)  # uno por huésped, nunca al azar: con el mismo número, dos de un caso eran la misma persona

CLEANING = 40.0
OVER = 30.0  # lo que el huésped paga de más con tarjeta virtual: vuelve a él
SEÑA = 100.0  # lo que cobró la pasarela en una directa
DAYS = ("folio", "business_date", "ledger", "checkin", "checkout", "api", "channel_payments")


def cents(x) -> Decimal:
	return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class TestFacturaTodaLaVenta(tf.TestFactura):
	def setUp(self):
		super().setUp()
		residence.ensure_fields()
		agency.ensure_fields()
		self._stack.enter_context(patch.object(uy_tax.turismo, "en_alta_temporada", return_value=True))
		self.now = 0
		for n in (2, 3):  # las del grupo
			make_room(PROP, self.rt, f"UYF-10{n}")
		for m in DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		self.company = frappe.get_doc({"doctype": "Corporate Account", "gstin": GOOD_RUT, "company_name":
		                               f"UT Empresa {uuid.uuid4().hex[:6]}"}).insert(ignore_permissions=True).name
		self.addCleanup(frappe.clear_document_cache, "Property", PROP)

	def hotel(self, cleaning: float) -> None:
		frappe.db.set_value("Property", PROP, {
			"advance_percent": 0, "registration_fee": 0, "cleaning_fee": cleaning, "free_cancel_days": 30,
			"cancellation_fee": "Full Stay", "no_show_charge": "Full Stay", "business_date": d(0)})
		frappe.clear_document_cache("Property", PROP)
		self.now = 0
		connector._session.return_value = self.core = tf.KeyedCore()  # el número del movimiento vuelve con cada caso

	def booked(self, buyer: str, platform: bool) -> str:
		"""3 noches: directa a 100, o de Booking por 200 con tarjeta virtual. `buyer`: residente, extranjero, o extranjero a
		cuenta de una empresa con RUT (sus noches llevan el IVA, D-HR-179)."""
		more = {"booked_via": "Booking.com", "ota_ref": f"UT69-{uuid.uuid4().hex[:8]}", "ota_total": 200,
		        "ota_commission_pct": 15} if platform else {}
		x = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3), adults=2,
		                       guest_name="UT 69C", phone=f"+5989969{next(PHONES) % 10000:04d}", assign_room=0,
		                       tax_resident="1" if buyer == "residente" else "0", **more)["reservation"]
		if platform:
			frappe.db.set_value("Reservation", x, {"ota_collect": "Virtual card", "is_pay_at_hotel": 0, "ota_sent": json.dumps(
				{"check_in": str(d(0)), "check_out": str(d(3))})})
		uy = buyer == "residente"
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Uruguay" if uy else "Argentina", "residence_country": "Uruguay" if uy else "Argentina",
			"id_type": "Passport", "id_number": "UT69C", "id_file": "/private/files/ut.png"})
		if buyer == "rut":
			doc = frappe.get_doc("Reservation", x)
			doc.company = self.company
			doc.save(ignore_permissions=True)
		return x

	def group(self, x: str, paid: bool = True) -> None:
		"""`x`, la principal («Room only») de un grupo con otra habitación por llegar, ya pagada en Kamra en su cuenta (`paid`)."""
		other = self.booked("extranjero", platform=False)
		if paid:
			api.record_advance(other, round(flt(api.reservation_detail(other)["money"]["due"]), 2), "Cash")
		g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 69C", "status": "Confirmed",
		                    "master_pays": "Room only", "master_reservation": x}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}

	def due(self, x: str) -> float:
		return round(flt(api.reservation_detail(x)["money"]["due"]), 2)

	def in_caja(self, x: str, amount: float, method: str, resident: str, **more) -> str:
		data = {"reservation": x, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": method,
		        "resident": resident, **more}
		return self.as_user(DESK_USER, caja.save_movement, json.dumps(data))["name"]

	def card_in_kamra(self, x: str) -> None:
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", round(channel_payments.card_due(x), 2),
		                      kind="Payment", idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")

	def preview(self, name: str, **buyer) -> dict:
		frappe.local.document_cache = {}
		return self.as_user(DESK_USER, factura.preview, name, json.dumps(buyer) if buyer else None)

	def leaves(self, x: str, day: int) -> None:
		"""La salida, como la hace recepción: devuelve lo que dice y cobra lo que pide."""
		self.now = day
		frappe.db.set_value("Property", PROP, "business_date", d(day))
		frappe.clear_document_cache("Property", PROP)
		saldo.settle_for_checkout(x)
		ctx = checkout.checkout_context(x)
		for y in ctx["refunds"]:
			api.refund_folio_payment(y["folio"], y["amount"], y["mode"], "UT")
		self.assertEqual(ctx["collect"], [])
		api.check_out(x)

	# --- los casos: (movimiento, total que se factura, [(dónde, medio, importe)], IVA cobrado) -----------------------------

	def platform_sale(self, where: str, buyer: str, clean: bool, over: bool, room: str):
		"""Booking: la tarjeta (200) en Kamra y lo del huésped en Caja con «No», o la tarjeta en Caja con «Sí» y lo del
		huésped en Kamra; con `over`, el huésped paga 30 de más."""
		x = self.booked(buyer, platform=True)
		if room == "principal":
			self.group(x)
		taxed = buyer != "extranjero"
		fee = CLEANING * (1.1 if taxed else 1) if clean else 0.0
		answer = "Sí" if buyer == "residente" else "No"
		back = OVER if over else 0.0
		own = round((20.0 if taxed else 0.0) + fee, 2)  # el IVA de su documento y la limpieza
		vat = (20.0 if taxed else 0.0) + (4.0 if taxed and clean else 0.0)
		if where == "kamra":
			if own + back <= 0:
				return None  # no hay movimiento: no pagó nada en Caja
			self.assertEqual(self.due(x), round(200 + own, 2))
			mov = self.in_caja(x, own + back, "Efectivo", answer, **({"includes_paid": "No"} if room == "principal" else {}))
			self.card_in_kamra(x)
			return x, mov, 200 + own, [("caja", "Efectivo", own), ("kamra", "Card", 200.0)], vat
		if fee + back:  # con «Sí», el IVA de las noches va dentro de la tarjeta (D-HR-181): lo suyo es la limpieza
			api.record_advance(x, round(fee + back, 2), "Cash")
		mov = self.in_caja(x, 200, "Tarjeta", answer, virtual_card="Sí")
		return x, mov, 200 + fee, [("caja", "Tarjeta", 200.0), ("kamra", "Cash", fee)], vat

	def direct_sale(self, includes: bool, buyer: str, clean: bool, over: bool, room: str):
		"""Una directa: 100 por la pasarela y el resto en Caja; con `includes`, el monto es el total y los lleva dentro; con
		`over`, se acorta una noche después de pagar."""
		x = self.booked(buyer, platform=False)
		if room == "principal":
			self.group(x)
		taxed = buyer != "extranjero"
		by = 1.1 if taxed else 1.0
		total = round((300 + (CLEANING if clean else 0)) * by, 2)
		self.assertEqual(self.due(x), total)
		settle_payment_link(open_folio(frappe.get_doc("Reservation", x)), "", SEÑA, reference=f"ut-{uuid.uuid4().hex[:8]}")
		says = {"includes_paid": "Sí" if includes else "No"} if room == "principal" else {}
		if includes and room == "principal":
			says["paid_before"] = f"{SEÑA:.2f}"
		mov = self.in_caja(x, total if includes else total - SEÑA, "Tarjeta", "Sí" if buyer == "residente" else "No", **says)
		vat = (30.0 + (4.0 if clean else 0.0)) if taxed else 0.0
		if over:
			api.amend_stay(x, d(0), d(2), confirm_price=1)
			total, vat = round(total - 100 * by, 2), vat - (10.0 if taxed else 0.0)
		return x, mov, total, [("caja", "Tarjeta", total - SEÑA), ("kamra", "Payment Link", SEÑA)], vat

	def check(self, x: str, mov: str, total: float, parts: list, vat: float, buyer: str) -> list[str]:
		wrong = []
		shown = self.preview(mov)
		rate = Decimal(0 if buyer == "extranjero" else 10)
		billed = sum((Decimal(ln["amount"]) for ln in shown["lines"]), Decimal(0))
		if billed != cents(total) or cents(shown.get("amount") or billed) != billed:
			wrong.append(f"factura {billed}, cobrado {total:.2f}")
		iva = sum((Decimal(ln["amount"]) * Decimal(ln["rate"]) / (100 + Decimal(ln["rate"])) for ln in shown["lines"]), Decimal(0))
		if cents(iva) != cents(cents(total) * rate / (100 + rate)):
			wrong.append(f"IVA {cents(iva)}")
		paid = [(p["where"], p["mode"], cents(p["amount"])) for p in shown.get("payments") or []]
		if paid != [(where, mode, cents(a)) for where, mode, a in parts if cents(a) > 0]:
			wrong.append(f"cobros {paid}")
		if shown["vat_differs"]:
			wrong.append(f"avisa sin motivo: {shown['vat_differs']}")
		if vat:  # la misma factura, a nombre de un extranjero: sale sin IVA y el aviso dice el que se cobró
			frappe.db.set_value(rules.DOCTYPE, mov, "resident", "No")
			said = self.preview(mov, rut=None)["vat_differs"] or {}
			frappe.db.set_value(rules.DOCTYPE, mov, "resident", "Sí" if buyer == "residente" else "No")
			if cents(said.get("vat") or 0) != cents(vat):
				wrong.append(f"aviso {said.get('vat')}, IVA cobrado {vat:.2f}")
		return wrong

	def issue(self, mov: str, total: float, buyer: str) -> list[str]:
		"""La emite (contra el core simulado): los cobros suman el total, el movimiento no queda «no coincide», no sale dos
		veces y la nota de crédito está topada por ella."""
		given = {} if buyer == "residente" else {**HOME, "doc_type": "passport", "doc": "UT69C", "country": "AR"} if buyer == "extranjero" else {"address": "Rambla 1", "city": "Maldonado"}
		mark = len(self.sent())
		out = self.generate(mov, buyer=given or None)
		wrong = []
		[(body, _h)] = self.sent()[mark:]
		paid = sum((Decimal(p["amount"]) for p in body["payments"]), Decimal(0))
		if paid != cents(total) or cents(out["invoice"]["total"]) != cents(total):
			wrong.append(f"emitida {out['invoice']['total']}, cobros {paid}")
		if out["invoice_mismatch"] or out["can_invoice"]:
			wrong.append(f"no coincide {out['invoice_mismatch']}, otra vez {out['can_invoice']}")
		with self.assertRaises(rules.CajaConflict):
			self.generate(mov)
		try:
			self.as_user(tf.ADMIN_USER, factura.credit_note, mov, f"{total + 1:.2f}", "UT")
			wrong.append("nota de crédito por más que la factura")
		except factura.Unprocessable:
			pass
		return wrong

	def each_alone(self, tag: str, run) -> list[str]:
		frappe.db.savepoint("ut_69c_mas")
		try:
			self.hotel(0)
			try:
				bad = run()
			except Exception as e:
				import traceback
				print("69C", tag, "ERROR", traceback.format_exc()[-1500:])
				bad = [f"{type(e).__name__}: {str(e)[:200]}"]
			print("69C", tag, "OK" if not bad else bad)
			return [f"{tag} · {w}" for w in bad]
		finally:
			frappe.db.rollback(save_point="ut_69c_mas")
			frappe.local.document_cache = {}

	def in_pesos(self) -> list[str]:
		"""100 dólares por la pasarela y los otros 230 en Caja, en pesos a 40: la factura, en pesos, por los 330."""
		x = self.booked("residente", platform=False)
		settle_payment_link(open_folio(frappe.get_doc("Reservation", x)), "", SEÑA, reference=f"ut-{uuid.uuid4().hex[:8]}")
		with patch.object(fx, "fiscal_rate", side_effect=lambda p, c, on=None, within=None: self._fiscal_rate(p, c, on)):
			mov = self.in_caja(x, 9200, "Efectivo", "Sí", currency="UYU")
			return self.check(x, mov, 13200, [("caja", "Efectivo", 9200.0), ("kamra", "Payment Link", 4000.0)], 0, "residente")

	def note(self, mov: str, amount: float, hand: float | None = None) -> dict:
		"""La nota de crédito. Si pregunta cuánto se le devolvió al huésped en mano (71C), `hand` o, sin decirlo, lo que propone."""
		ask = saldo.note_question(frappe.get_doc(rules.DOCTYPE, mov), amount)
		said = [f"{ask['guess'] if hand is None else hand:.2f}"] if ask else []
		return self.as_user(tf.ADMIN_USER, factura.credit_note, mov, f"{amount:.2f}", "UT", *said)

	def again_after_the_note(self) -> list[str]:
		"""Booking, la tarjeta en Kamra y 50 del huésped en Caja, 30 de más: anulada con su nota de crédito, la factura
		vuelve a salir por lo mismo, sin los 30 que siguen por devolver."""
		x, mov, total, parts, vat = self.platform_sale("kamra", "residente", False, True, "suelta")
		wrong = self.issue(mov, total, "residente")
		out = self.note(mov, total)
		if not out["can_invoice"] or out["invoice_mismatch"]:
			wrong.append("la nota por el total no deja facturar otra vez")
		return wrong + self.check(x, mov, total, parts, vat, "residente")

	# --- lo que queda por cobrar, dicho antes de facturar (69C2) -------------------------------------------------------------

	def says_left(self, tag: str, x: str, mov: str, left: float, billed: float, page: bool = True) -> list[str]:
		"""El aviso dice `left`, que es lo que la ficha dice que falta, y la factura es por lo cobrado, con aviso o sin él."""
		shown = self.preview(mov)
		said = shown.get("still_due") or {}
		drawer = api.reservation_detail(x)
		c = drawer["collection"]
		card = c and c["collector"] == channel_payments.VIRTUAL_CARD and c["state"] == "to_collect"
		ficha = round(flt(c["due"]) + flt(c["guest_owes"]), 2) if card else round(flt(drawer["money"]["due"]) + flt(drawer["money"].get("group_owes")), 2)
		wrong = []
		if cents(said.get("amount") or 0) != cents(left) or (left and said.get("currency") != "USD") or (not left and said):
			wrong.append(f"{tag}: avisa {said or None}, faltan {left:.2f}")
		if page and cents(ficha) != cents(left):
			wrong.append(f"{tag}: la ficha dice {ficha}, faltan {left:.2f}")
		if cents(shown["amount"]) != cents(billed):
			wrong.append(f"{tag}: factura {shown['amount']}, cobrado {billed:.2f}")
		print("69C2", tag, f"aviso={said.get('amount')} ficha={ficha} factura={shown['amount']}", "OK" if not wrong else wrong)
		return wrong

	def left_of_a_platform_sale(self, charged: bool, owes: bool, room: str, buyer: str) -> list[str]:
		"""Booking con tarjeta virtual (200) y la limpieza y el IVA del huésped, en Caja con «No», entero o 15 de menos."""
		self.hotel(CLEANING)
		x = self.booked(buyer, platform=True)
		if room == "principal":
			self.group(x)
		pending = 15.0 if owes else 0.0
		paid = (64.0 if buyer == "residente" else 40.0) - pending
		mov = self.in_caja(x, paid, "Efectivo", "Sí" if buyer == "residente" else "No",
		                   **({"includes_paid": "No"} if room == "principal" else {}))
		if charged:
			self.card_in_kamra(x)
		left, billed = pending + (0 if charged else 200), paid + (200 if charged else 0)
		wrong = self.says_left("antes", x, mov, left, billed)
		api.check_in(x, room=self.room)
		return wrong + self.says_left("en casa", x, mov, left, billed)

	def left_of_a_cancelled_one(self, charged: bool) -> list[str]:
		"""La misma, cancelada con su cargo: lo que falta es la tarjeta; cobrada, nada."""
		x = self.booked("extranjero", platform=True)
		api.add_folio_charge(open_folio(frappe.get_doc("Reservation", x)), "Laundry", "UT", 30)
		mov = self.in_caja(x, 30, "Efectivo", "No")
		if charged:
			self.card_in_kamra(x)
		api.cancel_reservation(x)
		return self.says_left("cancelada", x, mov, 0 if charged else 200, 230 if charged else 30)

	def left_of_a_group(self) -> list[str]:
		"""Una directa principal de un grupo que paga ella (300 y 300), con 250 en Caja: faltan 350, también con ella alojada
		(ahí la ficha dice los 600 de la cuenta del grupo, sin contar lo de Caja), que es lo que pide la última salida."""
		x, other = self.booked("extranjero", platform=False), self.booked("extranjero", platform=False)
		g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 69C2", "status": "Confirmed",
		                    "master_pays": "Room only", "master_reservation": x}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}
		mov = self.in_caja(x, 250, "Efectivo", "No", includes_paid="No")
		wrong = self.says_left("grupo, antes", x, mov, 350, 250)
		api.check_in(x, room=self.room)
		wrong += self.says_left("grupo, en casa", x, mov, 350, 250, page=False)
		api.check_in(other, room=frappe.db.get_value("Room", {"property": PROP, "room_number": "UYF-102"}))
		self.leaves(x, 3)
		saldo.settle_for_checkout(other)
		asked = round(sum(flt(c["amount"]) for c in checkout.checkout_context(other)["collect"]), 2)
		return wrong + ([] if asked == 350 else [f"la última salida pide {asked}"])

	# --- la nota de crédito por lo devuelto en Kamra (69H) --------------------------------------------------------------------

	def day(self, n: int) -> None:
		self.now = n
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	def told(self, x: str) -> dict:
		"""Lo que dicen de `x` la ficha, «Por cobrar» y su salida (si está en casa): lo que se devuelve y lo que se pide."""
		frappe.local.document_cache = {}
		page = api.reservation_detail(x)
		c, money = page.get("collection") or {}, page["money"]
		out = {"ficha": {k: round(flt(v), 2) for k, v in {
			"tarjeta": c.get("refund"), "huésped": c.get("guest_refund"), "Caja": (c.get("outside_back") or {}).get("amount"),
			"falta": c.get("due"), "debe": c.get("guest_owes"), "saldo": money.get("due"), "grupo": money.get("group_owes")}.items() if flt(v)},
			"por cobrar": [(r["state"], round(flt(r["amount"]), 2)) for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x]}
		if frappe.db.get_value("Reservation", x, "status") == "Checked In":
			frappe.db.savepoint("ut_69h_salida")
			self.day(3)
			saldo.settle_for_checkout(x)
			ctx = checkout.checkout_context(x)
			out["salida"] = ([round(flt(r["amount"]), 2) for r in ctx["collect"]], [round(flt(r["amount"]), 2) for r in ctx["refunds"]])
			frappe.db.rollback(save_point="ut_69h_salida")
			self.day(0)
			frappe.local.document_cache = {}
		if group := frappe.db.get_value("Reservation", x, "group_booking"):  # lo que dice la salida de la última
			other = frappe.db.get_value("Reservation", {"group_booking": group, "name": ("!=", x)})
			frappe.db.savepoint("ut_69h_grupo")
			self.day(0)
			api.check_in(other, room=frappe.db.get_value("Room", {"property": PROP, "room_number": "UYF-102"}))
			if frappe.db.get_value("Reservation", x, "status") == "Checked In":
				self.day(3)
				saldo.settle_for_checkout(x)
				ctx = checkout.checkout_context(x)
				for row in ctx["collect"]:
					api.add_folio_payment(row["folio"], "Card", row["amount"], kind="Payment",
					                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
				api.check_out(x)
			self.day(3)
			saldo.settle_for_checkout(other)
			ctx = checkout.checkout_context(other)
			out["última"] = ([round(flt(r["amount"]), 2) for r in ctx["collect"]], [round(flt(r["amount"]), 2) for r in ctx["refunds"]],
			                 [n["message"] for n in ctx["notices"] if "Caja" in n["message"]])
			frappe.db.rollback(save_point="ut_69h_grupo")
			self.day(0)
			frappe.local.document_cache = {}
		return out

	def note_for_the_card(self, how: str, clean: bool, method: str, room: str, pesos: bool, order: str, over: float = 0.0, more: float = 0.0) -> list[str]:
		"""Booking, la tarjeta en Kamra y lo del huésped en Caja; facturada; se cancela o no se presenta con cargo de una
		noche (gratis, con `over`) o se aloja, y el hotel devuelve a la tarjeta. `order`: R, devolverlo (r, la mitad); N, la nota por eso (n, por 10
		menos); G, «Ya se le devolvió». La nota no cambia nada de lo que se dice, en ningún orden; la de
		10 menos no cubre esa devolución y es dinero del huésped, con la marca puesta. `room` «cuenta»: la principal de
		un grupo que debe la otra, y lo devuelto son 100 que el huésped había puesto en la cuenta del grupo.
		`more`: lo que el huésped puso de más en Caja (toda la estancia o más: la factura no lleva nada además del monto)."""
		self.hotel(CLEANING if clean else 0)
		fee = "None" if over else "First Night"
		frappe.db.set_value("Property", PROP, {"cancellation_fee": fee, "no_show_charge": fee, **({"free_cancel_days": 0} if over else {})})
		frappe.clear_document_cache("Property", PROP)
		x = self.booked("residente", platform=True)
		if room != "suelta":
			self.group(x, paid=room == "principal")
		per = 40 if pesos else 1
		own = round(20 + (44 if clean else 0) + over + more, 2)
		mov = self.in_caja(x, own * per, method, "Sí", currency="UYU" if pesos else "USD", **({"virtual_card": "No"} if method == "Tarjeta" else {}),
		                   **({"includes_paid": "No"} if room != "suelta" else {}))
		self.card_in_kamra(x)
		if room == "cuenta":
			bill = open_group_folio(frappe.db.get_value("Reservation", x, "group_booking"))
			api.add_folio_payment(bill, "Cash", 100, kind="Payment")
		self.generate(mov)
		if how == "cancelada":
			api.cancel_reservation(x)
		elif how == "no presentada":
			self.day(1)
			night_audit.eod_mark_no_show(x)
		else:
			api.check_in(x, room=self.room)
		back = round(flt((api.reservation_detail(x)["collection"] or {}).get("refund")), 2) if how != "en casa" else 50.0
		mode = "Card"
		folio = frappe.db.get_value("Folio Payment", {"idempotency_key": ("like", "virtual-card:ut%"), "parent": (
			"in", frappe.get_all("Folio", filters={"reservation": x}, pluck="name"))}, "parent")
		if room == "cuenta":
			back, mode, folio = 100.0, "Cash", bill
		half = round(back / 2, 2)
		wrong = []

		def play(steps: str) -> dict:
			sent = 0.0
			for i, step in enumerate(steps):
				if step in "Rr":
					amount = half if step == "r" and "r" in steps[i + 1:] else round(back - sent, 2)
					sent += amount
					api.refund_folio_payment(folio, amount, mode, "UT")
				elif step == "G":
					with patch.object(frappe.db, "commit"):
						self.as_user(DESK_USER, caja.given_back, mov)
				else:
					amount = back - (10 if step == "n" else 0)
					self.note(mov, amount * per, min(amount, own) * per if step == "n" else 0)
			return self.told(x)

		frappe.db.savepoint("ut_69h")
		without = play(order.replace("N", "").replace("n", ""))
		frappe.db.rollback(save_point="ut_69h")
		frappe.local.document_cache = {}
		shown = play(order)
		if "n" in order:  # la equivocada: no se le debe nada y, en casa, vuelve a deber lo suyo
			if shown["ficha"].get("huésped") or (how == "en casa" and sum(shown["salida"][0]) != 50 + own):
				wrong.append(f"con la nota equivocada dice {shown}")
		elif shown != without:
			wrong.append(f"con la nota dice {shown} y sin ella {without}")
		owed = {} if "G" in order else {"huésped": round(own - (0 if over else 6.67), 2)}
		if how != "en casa" and room == "suelta" and without["ficha"].get("huésped", 0) != owed.get("huésped", 0):
			wrong.append(f"la ficha dice {without['ficha']}, se le deben {owed}")
		if how == "en casa" and more and room == "suelta" and without["ficha"].get("huésped") != more:
			wrong.append(f"la ficha dice {without['ficha']}, se le deben {more}")
		if how == "en casa" and not more and room != "cuenta" and without["salida"][0] != [50.0]:
			wrong.append(f"la salida pide {without['salida'][0]}, faltan 50")
		mark = frappe.db.get_value(rules.DOCTYPE, mov, "invoice_mismatch")
		if bool(mark) != ("n" in order) or rules.mismatch(frappe.get_doc(rules.DOCTYPE, mov)) != bool(mark):
			wrong.append(f"«La factura no coincide»: {mark}")
		print("69H", how, f"limpieza={int(clean)} {method} {room} {'UYU' if pesos else 'USD'} {order}", f"tarjeta={back}", without, "OK" if not wrong else wrong)
		return wrong

	def note_for_the_guest(self, how: str, backs: tuple, note: float, owed: float, pesos: bool = False, old: bool = False) -> list[str]:
		"""64 en Caja (44 de más), la tarjeta en Kamra; facturada; se devuelven `backs` a la tarjeta y la nota es por `note`: lo
		que se le dio al huésped se contesta en ella. Se le deben `owed`, y en casa,
		con un minibar de 40 (44 con IVA) después, la salida cobra lo devuelto a la tarjeta y lo que ya no cubre su dinero.
		`old`: una factura solo por lo de Caja (`invoice_apart` 0)."""
		frappe.db.set_value("Property", PROP, "cancellation_fee", "First Night")
		frappe.clear_document_cache("Property", PROP)
		x = self.booked("residente", platform=True)
		per = 40 if pesos else 1
		mov = self.in_caja(x, 64 * per, "Efectivo", "Sí", currency="UYU" if pesos else "USD")
		self.card_in_kamra(x)
		if old:
			with patch.object(venta, "collected", side_effect=lambda doc: [{"where": "caja", "mode": doc.payment_method, "amount": flt(doc.amount)}]):
				self.generate(mov)
		else:
			self.generate(mov)
		if how == "cancelada":
			api.cancel_reservation(x)
		else:
			api.check_in(x, room=self.room)
		folio = frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"})
		for amount in backs:
			api.refund_folio_payment(folio, amount, "Card", "UT")
		hand = 0 if owed else min(note, 44 if how == "en casa" else note)
		self.note(mov, note * per, hand * per)
		shown, wrong = self.told(x), []
		if shown["ficha"].get("huésped", 0) != owed:
			wrong.append(f"se le deben {owed} y dice {shown}")
		if how == "en casa":
			api.post_stay_charge(x, "Minibar", "UT", 40)
			asked, back = self.told(x)["salida"]
			shown["con minibar"] = round(sum(asked) - sum(back), 2)
			if shown["con minibar"] != round(sum(backs) + 44 - owed, 2):
				wrong.append(f"con el minibar la salida cobra {shown['con minibar']} y son {sum(backs) + 44 - owed}")
		mark = bool(frappe.db.get_value(rules.DOCTYPE, mov, "invoice_mismatch"))
		if mark != (note != sum(backs) + hand):
			wrong.append(f"«La factura no coincide»: {mark}")
		print("69H huésped", how, backs, note, "UYU" if pesos else "USD", "antes" if old else "", shown, "OK" if not wrong else wrong)
		return wrong

	def link_after_the_invoice(self, room: str, pesos: bool) -> list[str]:
		"""En casa, con 44 de más en Caja; ya facturada, el huésped paga 50 por un enlace y la pasarela se los devuelve. No iban
		en la factura: la nota por los 44 que se le dieron en Caja los quita de lo que se le debe, como sin el enlace. En el
		grupo, un enlace de 44 en su cuenta: con la misma cifra que la nota, «La factura no coincide» se quitaba."""
		x = self.booked("residente", platform=True)
		if room == "principal":
			self.group(x)
		per = 40 if pesos else 1
		mov = self.in_caja(x, 64 * per, "Efectivo", "Sí", currency="UYU" if pesos else "USD",
		                   **({"includes_paid": "No"} if room == "principal" else {}))
		self.card_in_kamra(x)
		self.generate(mov)
		api.check_in(x, room=self.room)

		def note() -> dict:
			self.note(mov, 44 * per)
			return {**self.told(x), "marca": frappe.db.get_value(rules.DOCTYPE, mov, "invoice_mismatch")}

		frappe.db.savepoint("ut_69h")
		without = note()
		frappe.db.rollback(save_point="ut_69h")
		frappe.local.document_cache = {}
		folio = open_group_folio(frappe.db.get_value("Reservation", x, "group_booking")) if room == "principal" else open_folio(
			frappe.get_doc("Reservation", x))
		paid, link = f"ut-{uuid.uuid4().hex[:8]}", 44 if room == "principal" else 50
		self.assertTrue(settle_payment_link(folio, "", link, reference=paid))
		self.assertTrue(record_gateway_refund(folio, gateway_refund_reference("refund", paid, "r1"), link, "Payment Link", "UT")["posted"])
		shown = note()
		wrong = [] if shown == without else [f"con el enlace dice {shown} y sin él {without}"]
		if shown["ficha"].get("huésped") or shown["por cobrar"]:
			wrong.append(f"no se le debe nada y dice {shown}")
		print("69H enlace", room, "UYU" if pesos else "USD", without, "OK" if not wrong else wrong)
		return wrong

	def test_a_credit_note_for_what_went_back_to_the_card_never_hides_what_the_guest_is_owed(self):
		cases = [
			("cancelada", False, "Efectivo", "suelta", False, "RN"), ("cancelada", True, "Tarjeta", "suelta", False, "NR"),
			("cancelada", True, "Efectivo", "suelta", True, "rNr"), ("cancelada", False, "Tarjeta", "suelta", True, "RNG"),
			("cancelada", True, "Efectivo", "principal", False, "RN"), ("cancelada", False, "Tarjeta", "principal", True, "NR"),
			("cancelada", True, "Efectivo", "suelta", False, "RGN"), ("cancelada", True, "Efectivo", "suelta", False, "Rn"),
			("no presentada", False, "Tarjeta", "suelta", False, "rNr"), ("no presentada", True, "Efectivo", "suelta", False, "NRG"),
			("no presentada", True, "Tarjeta", "suelta", True, "RN"), ("no presentada", False, "Efectivo", "principal", False, "NR"),
			("no presentada", True, "Tarjeta", "principal", True, "rNr"), ("no presentada", False, "Efectivo", "suelta", True, "RGN"),
			("en casa", False, "Efectivo", "suelta", False, "RN"), ("en casa", True, "Tarjeta", "suelta", False, "NR"),
			("en casa", True, "Efectivo", "suelta", True, "rNr"), ("en casa", False, "Tarjeta", "suelta", True, "Rn"),
			("en casa", True, "Tarjeta", "principal", False, "RN"), ("en casa", False, "Efectivo", "principal", True, "NR"),
			("en casa", True, "Efectivo", "cuenta", False, "RN"), ("en casa", False, "Tarjeta", "cuenta", True, "NR"),
			("cancelada", False, "Efectivo", "suelta", False, "RN", OVER),
			# el huésped puso en Caja toda la estancia (220) o más (230)
			("cancelada", False, "Efectivo", "suelta", False, "RN", 0.0, 200.0), ("cancelada", False, "Tarjeta", "suelta", True, "NR", 0.0, 210.0),
			("en casa", False, "Efectivo", "suelta", False, "NR", 0.0, 200.0), ("cancelada", False, "Efectivo", "principal", False, "NR", 0.0, 200.0)]
		wrong = []
		with patch.object(fx, "fiscal_rate", side_effect=lambda p, c, on=None, within=None: self._fiscal_rate(p, c, on)), \
				patch.object(fx, "stored_rate", side_effect=lambda p, c, on=None: Decimal(1 if c == "UYU" else 40)):
			for case in cases:
				wrong += self.each_alone(f"nota {case}", lambda: self.note_for_the_card(*case))
			for case in (("en casa", (50.0,), 44.0, 0.0), ("en casa", (50.0,), 44.0, 0.0, True), ("en casa", (50.0,), 44.0, 0.0, False, True),
			             ("cancelada", (133.33,), 57.33, 0.0), ("cancelada", (133.33,), 57.33, 0.0, False, True),
			             ("en casa", (50.0,), 94.0, 0.0), ("en casa", (30.0, 50.0), 50.0, 44.0), ("en casa", (30.0, 50.0), 80.0, 44.0)):
				wrong += self.each_alone(f"huésped {case}", lambda: self.note_for_the_guest(*case))
			for case in (("suelta", False), ("suelta", True), ("principal", False)):
				wrong += self.each_alone(f"enlace {case}", lambda: self.link_after_the_invoice(*case))
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")

	def test_the_preview_says_what_is_still_to_collect_as_the_page_does_and_the_invoice_is_the_same(self):
		wrong = []
		for charged, owes, room, buyer in product((False, True), (False, True), ("suelta", "principal"), ("residente", "extranjero")):
			tag = f"tarjeta={'cobrada' if charged else 'por cobrar'} huésped={'debe' if owes else 'al día'} {room} {buyer}"
			wrong += self.each_alone(tag, lambda: self.left_of_a_platform_sale(charged, owes, room, buyer))
			if room == "suelta" and not owes and buyer == "extranjero":
				wrong += self.each_alone(f"cancelada, {tag}", lambda: self.left_of_a_cancelled_one(charged))
		wrong += self.each_alone("la cuenta del grupo", self.left_of_a_group)
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")

	def test_the_invoice_is_all_that_was_collected_for_the_stay_once_and_its_vat_note_says_what_was_charged(self):
		cases = [("booking", *c) for c in product(("kamra", "caja"), ("residente", "extranjero", "rut"), (False, True),
		                                          (False, True), ("suelta", "principal"))]
		cases += [("directa", *c) for c in product((False, True), ("residente", "extranjero", "rut"), (False, True),
		                                           (False, True), ("suelta", "principal"))]
		wrong, seen = [], 0
		for kind, how, buyer, clean, over, room in cases:
			tag = f"{kind} {how} {buyer} limpieza={int(clean)} devolver={int(over)} {room}"
			frappe.db.savepoint("ut_69c")
			try:
				self.hotel(CLEANING if clean else 0)
				case = (self.platform_sale if kind == "booking" else self.direct_sale)(how, buyer, clean, over, room)
				if not case:
					continue
				seen += 1
				x, mov, total, parts, vat = case
				bad = [f"antes: {w}" for w in self.check(x, mov, total, parts, vat, buyer)]
				api.check_in(x, room=self.room)
				bad += [f"en casa: {w}" for w in self.check(x, mov, total, parts, vat, buyer)]
				if room == "suelta":  # la salida cobra y devuelve eso mismo: la factura no cambia
					self.leaves(x, 2 if kind == "directa" and over else 3)
					if not clean:  # el hotel enciende la limpieza después: quien ya salió no la pagó (CM-00239 de dev)
						frappe.db.set_value("Property", PROP, "cleaning_fee", CLEANING)
						frappe.clear_document_cache("Property", PROP)
					bad += [f"tras salir: {w}" for w in self.check(x, mov, total, parts, vat, buyer)]
				bad += self.issue(mov, total, buyer)
				print("69C", tag, f"total={total:.2f}", "OK" if not bad else bad)
				wrong += [f"{tag} · {w}" for w in bad]
			except Exception as e:
				import traceback
				print("69C", tag, "ERROR", frappe.local.response.get("needs"), traceback.format_exc()[-1500:])
				wrong.append(f"{tag} · {type(e).__name__}: {str(e)[:200]}")
			finally:
				frappe.db.rollback(save_point="ut_69c")
				frappe.local.document_cache = {}
				frappe.clear_document_cache("Property", PROP)
		wrong += self.each_alone("en pesos", self.in_pesos) + self.each_alone("otra vez tras la nota", self.again_after_the_note)
		self.assertEqual(seen, 94)
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")


for _name in [n for n in dir(tf.TestFactura) if n.startswith("test")]:
	if _name not in vars(TestFacturaTodaLaVenta):
		setattr(TestFacturaTodaLaVenta, _name, None)  # las de su clase, en su módulo y no otra vez aquí
del _name
