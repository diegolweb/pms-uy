"""Revisión del lote 67 (🔴 1, HR-504): una reserva de Booking con tarjeta virtual cuya tarjeta se cobró en Caja Mayor con
«Sí» y el resto (el huésped de más, que la cuenta cobra aparte) en efectivo en Kamra, y que después se acorta. Dinero: una
prueba por comportamiento, contra la base del banco.
(1) Acortada antes de llegar (`amend_stay`, 3 → 2 noches): la salida no pide a la tarjeta lo que hay que devolver (pedía
30), devuelve al huésped los 30 de su efectivo que sobran, dice que los 66,66 que el movimiento trajo de más vuelven a la
tarjeta y deja salir.
(2) Salida anticipada en casa («All Nights», lo único que deja la tarjeta virtual): no pide 60 más a la tarjeta, devuelve
60 al huésped y deja salir.
(3) Un residente, todo pagado en Kamra (la tarjeta con su marca y su IVA en efectivo), con salida anticipada: la tarjeta no
trae el IVA de su documento del cargo de la salida; se le pedían 13,33 y luego no dejaba salir (ya pasaba en `main`).
Revisión 67C (67D):
(4) Acortada y vuelta a alargar (3 → 2 → 3 noches): la tarjeta sigue debiendo 200, lo que vendió la plataforma; la noche
que vuelve no le mete el huésped de más, que el huésped pagó aparte (la tarjeta pasaba a 230 y la salida le devolvía al
huésped 30 que no se le debían).
(5) En un grupo con otra habitación directa sin pagar, que sale antes: lo que el «Sí» trajo de más que la tarjeta no paga
esa habitación (su ficha y su salida pedían 3,34 de 100), y la salida de la de la tarjeta devuelve al huésped su efectivo
de más y dice que los 66,66 vuelven a la tarjeta: los 30 ya no pagan dos veces.
67E: la tarjeta cobrada en Kamra con su marca y el dinero del huésped en Caja Mayor («No»), acortada antes de llegar: lo
que la tarjeta trajo de más (66,66) vuelve a ella y no es lo que se le debe al huésped, cuyo dinero sigue pagando lo suyo.
(6) Suelta: la salida no le vuelve a pedir los 60 de su huésped de más, devuelve 66,66 a la tarjeta y le dice 30 suyos
(pedía 60 y le decía 90).
(7) En un grupo, la otra (directa, 100) sale antes: su ficha y su salida piden 70, y la de la tarjeta no pide nada ni dice
sobrante (la ficha de la otra decía 10, su salida pedía 70, y la de la tarjeta pedía 60 y decía 60 de sobra).
(8) En un grupo con la otra como principal, 50 del huésped en Caja sin nada suyo que pagar: la salida de la otra pide 50 y
no dice sobrante (decía 16,66: contaba como pagado lo de la tarjeta que vuelve a ella).
Revisión 67F (67G): la otra habitación del grupo (directa, 300, sin pagar) no llega a salir.
(12) Esta sale antes y la otra no se presenta: la campana de recepción dice los 50 que sobran en Caja (nadie los decía).
(13) La principal, directa, pagó en Caja las dos y 30 más, sale antes y la otra se cancela: la campana dice los 130.
(14) La otra ya no se presentó y esta sale la última: la salida dice los 50 (contaba como coste el cargo de la otra, que el
dinero de Caja no paga, y callaba).
(15) Lo mismo con esta de principal y su tarjeta, acortada, con 66,66 de más: la salida no pide nada, devuelve los 66,66 a
la tarjeta, dice los 50 y deja salir (pedía cobrar 66,66 y devolverlos a la vez, y luego no dejaba salir).
Completo del lote 67 (67H): una noche NUEVA, que la plataforma no vendió, entra en el total con su huésped de más, como la
cobra la cuenta (kamra `test_whole_price_dates`); la tarjeta no lo paga.
(16) Alargada antes de llegar de 3 a 4 noches: la tarjeta debe 300 (las 4 noches, sin huésped de más) y al huésped le toca
su huésped de más de las 4, 120 (la tarjeta pasaba a 330 y al huésped se le pedían 90).
(17) Acortada a 2 y alargada a 4: la noche que vuelve, sin él; la nueva, con él; la tarjeta, 300, y el huésped, 120."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, checkout, night_audit
from kamra.folio import open_folio
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_room, make_room_type
from kamra_uy.booking import residence
from kamra_uy.caja import api as caja, saldo
from kamra_uy.pure import uy_tax

PROP = "UT UY Tarjeta Acortada"
RATE = 40.0  # pesos por dólar, la cotización guardada de los «Sí» en pesos (revisión 68d)
DAYS = ("folio", "business_date", "ledger", "checkin", "checkout", "api", "night_audit", "channel_payments")


class TestTarjetaAcortada(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		residence.ensure_fields()
		self._stack.enter_context(patch.object(uy_tax.turismo, "en_alta_temporada", return_value=True))
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              advance_percent=0, registration_fee=0, cleaning_fee=0, free_cancel_days=30,
		              cancellation_fee="Full Stay", no_show_charge="Full Stay", waive_no_show_fee_for_ota=0,
		              business_date=d(0))
		self.rt = make_room_type(PROP, "UTA", base_price=100, adults_capacity=2, max_extra_beds=1)
		self.room = make_room(PROP, self.rt, "TA1")
		self.now = 0
		for m in DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		self.day(0)

	# --- montaje ------------------------------------------------------------------------------------------------

	def day(self, n: int) -> None:
		self.now = n
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	def booking(self, resident: bool, extra_guest: bool, sold: bool = False) -> str:
		"""Booking, 200 por 3 noches con tarjeta virtual; con `extra_guest`, un huésped de más de 30 por noche. Con `sold`,
		las fechas que vendió la plataforma guardadas en la reserva, sin su total (una tecleada a mano no lo trae): la
		salida anticipada las lee para saber qué noches vendió; si no, las busca en el historial, que bajo `run-tests` no
		las encontraba."""
		more = {"over_capacity_guests": 1, "over_capacity_charge": 30, "over_capacity_reason": "UT"} if extra_guest else {}
		x = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                       guest_name="UT Tarjeta Acortada", phone=f"+5989964{uuid.uuid4().int % 10000:04d}", adults=2,
		                       tax_resident="1" if resident else "0", assign_room=0, booked_via="Booking.com",
		                       ota_ref=f"UTTA-{uuid.uuid4().hex[:8]}", ota_total=200, ota_commission_pct=15,
		                       **more)["reservation"]
		frappe.db.set_value("Reservation", x, {"ota_collect": "Virtual card", "is_pay_at_hotel": 0, **({
			"ota_sent": json.dumps({"check_in": str(d(0)), "check_out": str(d(3))})} if sold else {})})
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport",
			"id_number": "UTTA1", "id_file": "/private/files/ut.png"})
		return x

	def card_in_caja(self, x: str, resident: bool) -> None:
		"""La tarjeta virtual, cobrada en el POS de Caja Mayor por lo que debe («Sí»), y lo demás que pide la ficha, en
		efectivo en Kamra."""
		card = round(channel_payments.card_due(x), 2)
		due = round(flt(api.reservation_detail(x)["money"]["due"]), 2)
		caja.save_movement(json.dumps({"reservation": x, "amount": f"{card:.2f}", "currency": "USD",
		                               "payment_method": "Tarjeta", "resident": "Sí" if resident else "No",
		                               "virtual_card": "Sí"}))
		if due - card > 0.02:
			api.record_advance(x, round(due - card, 2), "Cash")

	def leaving(self, x: str, day: int) -> dict:
		"""La salida como la abre el diálogo: salda con Caja Mayor y devuelve lo que pide y lo que avisa."""
		self.day(day)
		saldo.settle_for_checkout(x)
		return checkout.checkout_context(x)

	def leave(self, x: str, ctx: dict) -> float:
		"""Hace lo que dice la salida y saca la reserva: el saldo que queda en la cuenta del huésped."""
		for y in ctx["refunds"]:
			api.refund_folio_payment(y["folio"], y["amount"], y["mode"], "UT")
		api.check_out(x)
		return round(flt(frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"}, "balance")), 2)

	@staticmethod
	def money(ctx: dict) -> tuple:
		return ([round(y["amount"], 2) for y in ctx["collect"]],
		        [(round(y["amount"], 2), y["kind"]) for y in ctx["refunds"]], ctx["virtual_card"])

	# --- (1) acortada antes de llegar ---------------------------------------------------------------------------

	def test_shortened_before_arrival_gives_back_the_guests_cash_and_never_asks_the_card_again(self):
		x = self.booking(resident=False, extra_guest=True)
		self.card_in_caja(x, resident=False)  # 200 en Caja con «Sí» y 90 en efectivo
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # ahora cuesta 193,34: la tarjeta, 133,34; el huésped, 60
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.money(ctx), ([], [(30.0, "folio")], None))  # pedía 30 a la tarjeta
		back = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]
		self.assertEqual(len(back), 1)
		self.assertIn("66,66", back[0])  # lo que el «Sí» trajo de más vuelve a la tarjeta
		self.assertEqual(self.leave(x, ctx), 0.0)
		self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")

	# --- (2) salida anticipada en casa --------------------------------------------------------------------------

	def test_leaving_early_gives_back_the_guests_cash_and_never_asks_the_card_again(self):
		x = self.booking(resident=False, extra_guest=True, sold=True)
		self.card_in_caja(x, resident=False)
		api.check_in(x, room=self.room)
		self.day(1)
		checkout.apply_early_departure(x, "UT", "All Nights")  # 230: la tarjeta, 200 enteros; el huésped, 30
		ctx = self.leaving(x, 1)
		self.assertEqual(self.money(ctx), ([], [(60.0, "folio")], None))  # pedía 60 a la tarjeta
		self.assertFalse([n for n in ctx["notices"] if n["code"].startswith(("settled_card_back_", "settled_left_"))])
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- (3) un residente: el IVA de su documento no es de la tarjeta --------------------------------------------

	def test_a_residents_early_departure_does_not_ask_the_card_the_tax_of_their_document(self):
		x = self.booking(resident=True, extra_guest=False, sold=True)  # 220: 200 de la tarjeta y 20 de IVA del huésped
		folio = open_folio(frappe.get_doc("Reservation", x))
		api.add_folio_payment(folio, "Card", 200, kind="Payment",
		                      idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}ut{uuid.uuid4().hex}")
		api.add_folio_payment(folio, "Cash", 20, kind="Payment")
		api.check_in(x, room=self.room)
		self.day(1)
		checkout.apply_early_departure(x, "UT", "All Nights")
		self.assertEqual(round(channel_payments.card_due(x), 2), 0.0)  # era 13,33
		ctx = self.leaving(x, 1)
		self.assertEqual(self.money(ctx), ([], [], None))
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- (4) acortada y vuelta a alargar ------------------------------------------------------------------------

	def test_shortened_and_lengthened_again_keeps_the_card_at_what_the_platform_sold(self):
		x = self.booking(resident=False, extra_guest=True)
		self.card_in_caja(x, resident=False)  # 200 en Caja con «Sí» y 90 en efectivo
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		api.amend_stay(x, d(0), d(3), confirm_price=1)  # otra vez 290: la tarjeta, 200; el huésped, 90
		self.assertEqual(round(channel_payments.card_due(x), 2), 200.0)  # era 230
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 3)
		self.assertEqual(self.money(ctx), ([], [], None))  # devolvía 30 al huésped
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- (16, 17) una noche nueva: su huésped de más no es de la tarjeta --------------------------------------------

	def card_and_guest(self, x: str) -> tuple:
		doc = frappe.get_doc("Reservation", x)
		due = round(flt(api.reservation_detail(x)["money"]["due"]), 2)
		return round(channel_payments.card_due(x), 2), round(channel_payments.guest_part(doc, due), 2), due

	def test_a_new_night_brings_its_extra_guest_to_the_guest_not_to_the_card(self):
		x = self.booking(resident=False, extra_guest=True, sold=True)
		api.amend_stay(x, d(0), d(4), confirm_price=1)
		self.assertEqual(self.card_and_guest(x), (300.0, 120.0, 420.0))  # era (330, 90, 420)

	def test_shortened_then_lengthened_past_its_sale_the_new_night_brings_its_extra_guest_to_the_guest(self):
		x = self.booking(resident=False, extra_guest=True, sold=True)
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		api.amend_stay(x, d(0), d(4), confirm_price=1)
		self.assertEqual(self.card_and_guest(x), (300.0, 120.0, 420.0))  # era (330, 90, 420)

	# --- (5) en un grupo, la otra habitación sale antes ---------------------------------------------------------

	def test_in_a_group_what_the_card_brought_over_never_pays_another_room(self):
		x = self.booking(resident=False, extra_guest=True)
		second = make_room(PROP, self.rt, "TA2")
		other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(1),
		                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
		                           adults=2, tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", other, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UTTA2", "id_file": "/private/files/ut.png"})
		self.card_in_caja(x, resident=False)  # 200 en Caja con «Sí» y 90 en efectivo
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # la tarjeta, 133,34; el huésped, 60
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Tarjeta Acortada",
		                        "status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		api.check_in(other, room=second)
		self.day(1)
		self.assertEqual(round(flt(api.reservation_detail(other)["money"]["due"]), 2), 100.0)  # su ficha decía 3,34
		ctx = self.leaving(other, 1)
		self.assertEqual([round(y["amount"], 2) for y in ctx["collect"]], [100.0])  # pedía 3,34
		folio = ctx["collect"][0]["folio"]
		api.add_folio_payment(folio, "Cash", 100, kind="Payment")
		api.check_out(other)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.money(ctx), ([], [(30.0, "folio")], None))  # su efectivo de más, una sola vez
		back = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]
		self.assertEqual(len(back), 1)
		self.assertIn("66,66", back[0])
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- 67E: la tarjeta cobrada en Kamra y el dinero del huésped en Caja («No») ---------------------------------

	def card_in_kamra(self, x: str, more: float = 0.0) -> None:
		"""Lo del huésped (y `more` de más) en Caja Mayor con «No», y la tarjeta virtual cobrada en Kamra con su marca."""
		card = round(channel_payments.card_due(x), 2)
		guest = round(flt(api.reservation_detail(x)["money"]["due"]) - card + more, 2)
		if guest > 0.02:
			caja.save_movement(json.dumps({"reservation": x, "amount": f"{guest:.2f}", "currency": "USD",
			                               "payment_method": "Tarjeta", "resident": "No", "virtual_card": "No"}))
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", card, kind="Payment",
		                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")

	def other_room(self, x: str, main: bool = False, x_in: bool = True) -> tuple[str, str]:
		"""Otra habitación directa de 1 noche (100), sin pagar, en un grupo con `x`; con `main`, la principal que paga el
		grupo. Las dos, alojadas; sin `x_in`, `x` todavía por llegar."""
		second = make_room(PROP, self.rt, "TA2")
		other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(1),
		                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
		                           adults=2, tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", other, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UTTA2", "id_file": "/private/files/ut.png"})
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Tarjeta Acortada",
		                        "status": "Confirmed", **({"master_pays": "Room only", "master_reservation": other} if main else {})
		                        }).insert(ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		if x_in:
			api.check_in(x, room=self.room)
		api.check_in(other, room=second)
		return other, group

	@staticmethod
	def left_over(ctx: dict) -> list[str]:
		return [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_left_")]

	def test_the_guests_cash_pays_their_own_when_the_card_brought_more_than_it_pays(self):
		x = self.booking(resident=False, extra_guest=True)
		self.card_in_kamra(x)  # 90 del huésped de más en Caja con «No» y la tarjeta, 200, en Kamra
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # la tarjeta, 133,34; el huésped, 60
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.money(ctx), ([], [(66.66, "virtual_card")], None))  # pedía 60 al huésped
		after = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_after_card_")]
		self.assertEqual(len(after), 1)
		self.assertIn("30,00", after[0])  # decía 90: los 60 suyos se los volvía a pedir
		self.assertEqual(self.leave(x, ctx), 0.0)

	def test_in_a_group_the_guests_cash_pays_their_own_before_the_other_room(self):
		x = self.booking(resident=False, extra_guest=True)
		self.card_in_kamra(x)  # 90 en Caja con «No» y la tarjeta en Kamra
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		other, _group = self.other_room(x)
		self.day(1)
		self.assertEqual(round(flt(api.reservation_detail(other)["money"]["due"]), 2), 70.0)  # su ficha decía 10
		self.assertEqual(round(flt(api.reservation_detail(x)["money"]["due"]), 2), 0.0)  # la de la tarjeta decía 60
		ctx = self.leaving(other, 1)
		self.assertEqual([round(y["amount"], 2) for y in ctx["collect"]], [70.0])
		api.add_folio_payment(ctx["collect"][0]["folio"], "Cash", 70, kind="Payment")
		api.check_out(other)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.money(ctx), ([], [(66.66, "virtual_card")], None))  # pedía 60 al huésped
		self.assertEqual(self.left_over(ctx), [])  # y decía 60 de sobra
		self.assertEqual(self.leave(x, ctx), 0.0)

	def test_in_a_group_what_goes_back_to_the_card_is_not_left_over_in_caja(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)  # 50 en Caja con «No», sin nada suyo que pagar, y la tarjeta en Kamra
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # la tarjeta trae 66,66 de más
		other, _group = self.other_room(x, main=True)
		ctx = self.leaving(other, 1)
		self.assertEqual([round(y["amount"], 2) for y in ctx["collect"]], [50.0])
		self.assertEqual(self.left_over(ctx), [])  # decía 16,66 de sobra
		api.add_folio_payment(ctx["collect"][0]["folio"], "Cash", 50, kind="Payment")
		api.check_out(other)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.money(ctx), ([], [(66.66, "virtual_card")], None))
		self.assertEqual(self.left_over(ctx), [])
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- revisión 67DE (67F) --------------------------------------------------------------------------------------

	def test_the_card_movement_still_pays_the_card_when_the_guest_already_paid_more_than_theirs(self):
		x = self.booking(resident=True, extra_guest=True)
		self.card_in_caja(x, resident=True)  # 200 en Caja con «Sí» y 119 del huésped de más, con su IVA, en efectivo
		api.amend_stay(x, d(0), d(1), confirm_price=1)  # ahora la tarjeta, 66,67; el huésped, su huésped de más, 33
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 1)
		# pedía 66,67 a la tarjeta y no devolvía nada; luego devolvía 79,33 (119 − 39,67: el IVA de la noche de la plataforma,
		# 6,67, salía de su dinero). El «Sí» lleva ese IVA dentro (D-HR-181, pregunta 4; revisión 68b, 🟠 2: decisión del
		# hub, 68N-3): lo suyo es el huésped de más, 30 y su IVA, y se le devuelve 119 − 33 = 86
		self.assertEqual(self.money(ctx), ([], [(86.0, "folio")], None))
		back = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]
		self.assertEqual(len(back), 1)
		# decía 200,00: todo lo que trajo, y luego se le volvía a cobrar; luego 126,66: restaba también el IVA de la noche que
		# el «Sí» salda, y ese IVA lo lleva dentro el cobro de la tarjeta (D-HR-181, pregunta 4; 68N-4): 200 − 66,67
		self.assertIn("133,33", back[0])
		self.assertEqual(self.leave(x, ctx), 0.0)

	def test_in_a_group_the_last_one_out_says_what_is_left_in_caja_while_its_card_is_still_owed(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)  # 50 en Caja con «No», sin nada suyo que pagar, y la tarjeta en Kamra
		second = make_room(PROP, self.rt, "TA2")
		other = self.booking(resident=False, extra_guest=False)
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", other)), "Card", 200, kind="Payment",
		                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		api.amend_stay(other, d(0), d(4), confirm_price=1)  # una noche más: la salida la cobra a su tarjeta
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Tarjeta Acortada",
		                        "status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		api.check_in(other, room=second)
		ctx = self.leaving(x, 3)
		self.assertEqual((self.money(ctx), self.left_over(ctx)), (([], [], None), []))  # lo dice la última
		self.assertEqual(self.leave(x, ctx), 0.0)
		ctx = self.leaving(other, 4)
		self.assertEqual([round(y["amount"], 2) for y in ctx["collect"]], [100.0])
		said = self.left_over(ctx)
		self.assertEqual(len(said), 1)  # no lo decía nadie y los 50 se quedaban en Caja
		self.assertIn("50,00", said[0])

	def test_in_a_group_the_main_room_leaving_first_does_not_say_too_what_is_left_in_caja(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)  # 50 en Caja con «No», sin nada suyo que pagar, y la tarjeta en Kamra
		other, _group = self.other_room(x, main=True)
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", other)), "Cash", 100, kind="Payment")  # la suya, pagada
		ctx = self.leaving(other, 1)
		self.assertEqual((self.money(ctx), self.left_over(ctx)), (([], [], None), []))  # decía los 50 aquí y en la última
		api.check_out(other)
		ctx = self.leaving(x, 3)
		self.assertEqual(self.money(ctx), ([], [], None))
		said = self.left_over(ctx)
		self.assertEqual(len(said), 1)
		self.assertIn("50,00", said[0])
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- revisión 67F (67G): la otra del grupo no llega a salir ----------------------------------------------------

	def waiting_room(self, x: str, main: str | None = None) -> str:
		"""Otra habitación directa de 3 noches (300), sin pagar y sin llegar, en un grupo con `x`; con `main`, esa es la
		principal que paga las habitaciones del grupo."""
		make_room(PROP, self.rt, "TA3")
		other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                           guest_name="UT Tarjeta Acortada B", phone=f"+5989967{uuid.uuid4().int % 10000:04d}",
		                           adults=2, tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", other, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UTTA3", "id_file": "/private/files/ut.png"})
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Tarjeta Acortada",
		                        "status": "Confirmed", **({"master_pays": "Room only", "master_reservation": main}
		                                                  if main else {})}).insert(ignore_permissions=True,
		                                                                              ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		return other

	@staticmethod
	def bells() -> list[str]:
		return frappe.get_all("Kamra Notification", filters={"reference_doctype": "UY Cash Movement"}, pluck="subject")

	def test_in_a_group_what_is_left_in_caja_is_told_when_the_other_room_does_not_come_after_this_one_left(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)  # 50 en Caja con «No», sin nada suyo que pagar, y la tarjeta en Kamra
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		other = self.waiting_room(x)
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 2)
		self.assertEqual(self.left_over(ctx), [])  # no es la última: la otra aún puede llegar
		self.assertEqual(self.leave(x, ctx), 0.0)
		night_audit.eod_mark_no_show(other)
		said = self.bells()
		self.assertEqual(len(said), 1)  # nadie lo decía: los 50 se quedaban en Caja
		self.assertIn("50,00", said[0])

	def test_in_a_group_what_is_left_in_caja_is_told_when_the_other_room_is_cancelled_after_the_main_one_left(self):
		x = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                       guest_name="UT Tarjeta Acortada", phone=f"+5989968{uuid.uuid4().int % 10000:04d}", adults=2,
		                       tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UTTA4", "id_file": "/private/files/ut.png"})
		other = self.waiting_room(x, main=x)
		due = round(flt(api.reservation_detail(x)["money"]["due"]), 2)  # las dos: 600
		caja.save_movement(json.dumps({"reservation": x, "amount": f"{due + 30:.2f}", "currency": "USD",
		                               "payment_method": "Tarjeta", "resident": "No"}))
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # la suya, 200
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 2)
		self.assertEqual((self.money(ctx), self.left_over(ctx)), (([], [], None), []))
		self.assertEqual(self.leave(x, ctx), 0.0)
		api.cancel_reservation(other)  # su cargo, 300, lo paga lo que adelantó el grupo
		said = self.bells()
		self.assertEqual(len(said), 1)  # nadie lo decía: los 130 se quedaban en Caja
		self.assertIn("130,00", said[0])

	def test_in_a_group_the_last_one_out_says_what_is_left_in_caja_when_the_other_room_did_not_come(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		other = self.waiting_room(x)
		api.check_in(x, room=self.room)
		self.day(1)
		night_audit.eod_mark_no_show(other)  # su cargo no lo paga el dinero de Caja de esta
		ctx = self.leaving(x, 2)
		said = self.left_over(ctx)
		self.assertEqual(len(said), 1)  # contaba el cargo de la otra como coste y callaba
		self.assertIn("50,00", said[0])
		self.assertEqual(self.leave(x, ctx), 0.0)

	def test_the_main_room_leaves_when_the_other_did_not_come_and_its_card_brought_over(self):
		x = self.booking(resident=False, extra_guest=False)
		self.card_in_kamra(x, more=50)
		api.amend_stay(x, d(0), d(2), confirm_price=1)  # la tarjeta trae 66,66 de más
		other = self.waiting_room(x, main=x)
		api.check_in(x, room=self.room)
		self.day(1)
		night_audit.eod_mark_no_show(other)
		ctx = self.leaving(x, 2)
		# pedía cobrar 66,66 y devolverlos a la tarjeta (la ficha decía 16,66), y luego no dejaba salir
		self.assertEqual(self.money(ctx), ([], [(66.66, "virtual_card")], None))
		said = self.left_over(ctx)
		self.assertEqual(len(said), 1)
		self.assertIn("50,00", said[0])
		self.assertEqual(self.leave(x, ctx), 0.0)

	# --- 68J (8, de INV-67a): la salida que no se podía hacer, y la tarjeta cobrada en Caja que se pedía otra vez ----------

	def screens(self, x: str, ctx: dict) -> dict:
		"""Lo que dicen la ficha, «Pago de la reserva» y la salida."""
		detail = api.reservation_detail(x)
		money, coll, dep = detail["money"], detail.get("collection") or {}, detail.get("deposit") or {}
		out = {"ficha": (round(flt(money.get("due")), 2), round(flt(money.get("paid")), 2), money.get("outside")),
		       "aviso": {k: coll.get(k) for k in ("due", "guest_owes", "guest_refund", "outside", "outside_back", "card_due")
		                 if k in coll},
		       "pago": {k: dep.get(k) for k in ("paid", "due", "guest_due", "card_due") if k in dep},
		       "salida": (self.money(ctx), [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_")],
		                  [(b["code"], b.get("amount")) for b in ctx["blockers"]])}
		print("68J", x, json.dumps(out, default=str, ensure_ascii=False))
		return out

	def caja_in_screens(self, x: str, ctx: dict) -> tuple:
		"""Lo que dicen la ficha (lo que falta, lo pagado, lo que se devuelve), «Pago de la reserva» (lo que falta, lo
		pagado) y la salida (lo que pide, lo que devuelve)."""
		said = self.screens(x, ctx)
		collect, refunds, _card = said["salida"][0]
		return ((*said["ficha"][:2], round(flt(said["aviso"].get("guest_refund")), 2)),
		        (round(flt(said["pago"].get("due")), 2), round(flt(said["pago"].get("paid")), 2)),
		        (round(sum(collect), 2), round(sum(a for a, _kind in refunds), 2)))

	def g3a(self, group: bool) -> str:
		"""G3A de dev (INV-67b §1): Booking con tarjeta virtual, 200 por 3 noches, un huésped de más de 30 por noche y 40 de
		limpieza; en Caja Mayor la tarjeta con «Sí» (200) y lo del huésped (130) en Kamra. Con `group`, en un grupo sin
		principal con otra directa que no ha llegado y tiene su propio movimiento. Entra y se va el mismo día: «All Nights»
		(lo único que deja la tarjeta virtual), con 1 noche y las 2 que deja cargadas."""
		frappe.db.set_value("Property", PROP, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", PROP)
		x = self.booking(resident=False, extra_guest=True, sold=True)
		self.card_in_caja(x, resident=False)
		if group:
			make_room(PROP, self.rt, "TA2")  # la otra del grupo: con una sola habitación, no se vende
			other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
			                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
			                           adults=2, tax_resident="0", assign_room=0)["reservation"]
			caja.save_movement(json.dumps({"reservation": other, "amount": "300.00", "currency": "USD",
			                               "payment_method": "Efectivo", "resident": "No"}))
			g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68J G3",
			                    "status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
			for name in (x, other):
				frappe.db.set_value("Reservation", name, "group_booking", g)
			frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		checkout.apply_early_departure(x, "UT", "All Nights")
		return x

	def test_leaving_on_the_day_it_came_with_the_card_in_caja_refunds_what_the_sheet_says_and_leaves(self):
		for group in (False, True):
			with self.subTest(group=group):
				frappe.db.savepoint("ut_68j")
				try:
					x = self.g3a(group)
					ctx = self.leaving(x, 0)
					self.assertEqual(self.money(ctx), ([], [(60.0, "folio")], None))  # pedía 60 y la cuenta decía 0
					# las tres pantallas, lo mismo: nada que pagar, 330 pagados (los 200 de Caja ya son su línea en la
					# cuenta: la ficha no los dice aparte) y 60 que devolver; antes la ficha decía 0 y la salida pedía 60
					# En el grupo, el aviso de la ficha (`collection`, de vendor/kamra: carril 68F) dice 0 que devolver
					# y la salida, 60: eso es de 68F (FIN-68J), aquí no se mira
					said = self.caja_in_screens(x, ctx)
					if group:
						said = ((*said[0][:2], None), *said[1:])
					self.assertEqual(said, ((0.0, 330.0, None if group else 60.0), (0.0, 330.0), (0.0, 60.0)))
					again = self.leaving(x, 0)  # abrir otra vez la salida no lo deshace
					self.assertEqual(self.money(again), self.money(ctx))
					self.assertEqual(self.leave(x, again), 0.0)
					self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
				finally:
					frappe.db.rollback(save_point="ut_68j")
					frappe.local.document_cache = {}

	def lengthened_main(self) -> tuple[str, str]:
		"""RES-2026-01589 de dev (INV-67b, «El 8 con la política None»): un residente de Booking con tarjeta virtual, la
		principal («Room only») de un grupo con otra de recepción por llegar; la tarjeta cobrada en Caja con «Sí» (200) y su
		IVA (20) en Kamra. Entra y se alarga en casa 2 noches, que la tarjeta no paga."""
		# la política «None» de producción es la de Uruguay por defecto (`kamra_uy.hooks`, `early_departure_fee`)
		x = self.booking(resident=True, extra_guest=False, sold=True)
		self.card_in_caja(x, resident=True)
		make_room(PROP, self.rt, "TA2")  # la otra del grupo: con una sola habitación, no se vende
		other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
		                           adults=2, tax_resident="1", assign_room=0)["reservation"]
		g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68J None", "status": "Confirmed",
		                    "master_pays": "Room only", "master_reservation": x}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		# el total que vendió la plataforma, guardado como lo trae Booking (RES-2026-01589 lo tiene): sin él, la tarjeta
		# pagaría también las 2 noches que añade el hotel (el total propio), y en dev no las paga
		sent = json.loads(frappe.db.get_value("Reservation", x, "ota_sent") or "{}")
		sent.update(total=channel_payments._platform_took(frappe.get_doc("Reservation", x)), currency="USD")
		frappe.db.set_value("Reservation", x, "ota_sent", json.dumps(sent))
		frappe.local.document_cache = {}
		api.amend_stay(x, d(0), d(5), confirm_price=1)
		return x, other

	def test_lengthened_in_house_the_card_charged_in_caja_is_not_asked_again_before_its_day(self):
		x, _other = self.lengthened_main()
		self.assertEqual(round(channel_payments.card_due(x), 2), 200.0)
		ctx = self.leaving(x, 0)
		self.screens(x, ctx)
		self.assertIsNone(ctx["virtual_card"])  # «Cobre US$200,00 a la tarjeta virtual»: ya la cobró Caja
		# lo que se pide es del huésped: las 2 noches que añadió el hotel (2 × 100 y su IVA) menos su IVA de las 3 de la
		# plataforma, que ya pagó en Kamra y que el «Sí» da por pagado (D-HR-181, 68K; antes, nada)
		self.assertEqual(self.money(ctx), ([200.0], [], None))

	def test_lengthened_and_leaving_early_with_no_charge_refunds_what_the_sheet_says_and_leaves(self):
		x, _other = self.lengthened_main()
		self.leaving(x, 0)
		folio = frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"})
		api.add_folio_payment(folio, "Cash", 146.67, kind="Payment")  # el huésped paga en Kamra las 2 noches que añadió
		checkout.apply_early_departure(x, "UT", "None")  # solo las 2 añadidas: las de la plataforma se quedan
		ctx = self.leaving(x, 0)
		said = self.screens(x, ctx)
		# la cuenta: el huésped pagó en Kamra 20 (su IVA de las 3 noches de la plataforma, antes del «Sí») y 146,67 (por las
		# 2 noches del hotel); la salida antes con «None» quita esas 2 noches sin cargo, y el «Sí» paga la tarjeta y el IVA
		# de las 3 de la plataforma (D-HR-181): nada es suyo, se le devuelve todo, 20 + 146,67 = 166,67 (68N, L68-d2-1).
		# Antes de 68N la salida y la ficha decían 146,67: el «Sí» dejaba de pagar ese IVA al quedar la cuenta a favor
		self.assertEqual(self.money(ctx), ([], [(146.67, "folio"), (20.0, "folio")], None))
		# con la salida abierta y sin salir, la ficha de la principal («Room only») dice lo mismo: devolver 166,67; decía 0
		# (revisión 68, 🟡 1: lo guardaba para la otra) y, tras 68N, 20: solo lo de más de la parte de la tarjeta (68N-3)
		self.assertEqual((said["aviso"].get("due"), said["aviso"].get("guest_refund")), (0.0, 166.67))
		self.assertEqual(self.leaving(x, 0)["refunds"], ctx["refunds"])
		self.assertEqual(self.leave(x, ctx), 0.0)
		self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")

	# --- 68J (5 y 6, de INV-67a): un movimiento suelto salda lo que se debía al poner el monto ---------------------------

	def direct(self, photo: bool, nights: int = 3, amount: float | None = None) -> str:
		"""Una directa de un extranjero, `nights` noches de 100 sin IVA (lo declarado), pagada entera en Caja Mayor en
		efectivo antes de llegar, la cifra de su ficha. Sin la foto del documento, core le cobra el IVA (10) al entrar."""
		x = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(nights),
		                       guest_name="UT 68J Suelta", phone=f"+5989966{uuid.uuid4().int % 10000:04d}", adults=2,
		                       tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UT68J",
			"id_file": "/private/files/ut.png" if photo else ""})
		due = round(flt(api.reservation_detail(x)["money"]["due"]), 2)
		caja.save_movement(json.dumps({"reservation": x, "amount": f"{due if amount is None else amount:.2f}",
		                               "currency": "USD", "payment_method": "Efectivo", "resident": "No"}))
		return x

	def enters(self, x: str, photo: bool) -> None:
		from decimal import Decimal

		from frappe.utils import getdate

		from kamra_uy.fiscal import connector

		def core(doc, timeout=None):
			connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal("0" if photo else "10")
			                                 for r in doc.night_rates})
			return {}

		with patch.object(connector, "adjust_iva", side_effect=core):
			api.check_in(x, room=self.room)

	def test_a_loose_movement_does_not_pay_the_tax_the_missing_photo_adds_at_check_in(self):
		for photo, asked in ((False, [30.0]), (True, [])):
			with self.subTest(photo=photo):
				frappe.db.savepoint("ut_68j")
				x = self.direct(photo)
				self.assertEqual(saldo.paid_outside_of([x])[x].get("upto"), 300.0)
				self.enters(x, photo)
				ctx = self.leaving(x, 3)
				self.assertEqual(self.money(ctx), (asked, [], None))  # el IVA de la foto, 30, no se pedía
				self.assertEqual(saldo.paid_outside_of([x])[x].get("upto"), 0.0)
				self.assertFalse([n for n in ctx["notices"] if n["code"].startswith("settled_left_")])
				frappe.db.rollback(save_point="ut_68j")
				frappe.local.document_cache = {}

	def test_a_loose_movement_says_what_is_left_in_caja_when_the_stay_is_shortened_before_arrival(self):
		for photo, left in ((True, "US$200,00"), (False, "US$190,00")):
			with self.subTest(photo=photo):
				frappe.db.savepoint("ut_68j")
				x = self.direct(photo)
				api.amend_stay(x, d(0), d(1), confirm_price=1)  # 300 → 100: sobran 200 en Caja (110 sin la foto)
				self.assertEqual(saldo.paid_outside_of([x])[x].get("upto"), 300.0)
				self.enters(x, photo)
				ctx = self.leaving(x, 1)
				self.assertEqual(self.money(ctx), ([], [], None))
				said = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_left_")]
				self.assertEqual(len(said), 1)  # nadie lo decía
				self.assertIn(left, said[0])
				self.assertEqual(self.leave(x, ctx), 0.0)
				frappe.db.rollback(save_point="ut_68j")
				frappe.local.document_cache = {}

	def test_the_sheet_and_the_check_out_say_the_same_left_over_whatever_the_amount_and_leaving_early_or_not(self):
		"""Una regla para lo que sobra en Caja (68J): lo menor entre lo que debía la reserva al ponerle el monto (300) y su
		importe, menos lo saldado. Acortada antes de llegar o saliendo antes (política «None», la de producción), lo mismo; la
		ficha (`keeps` menos lo que se debe) y la salida, lo mismo. 150 por 300 y se queda una noche: sobran 50, no 200 (no
		se dice que sobra dinero que no entró, HR-511); 90 por 300: nada, y el movimiento salda la noche igual (D-HR-153)."""
		for amount, early, over in ((300, False, 200.0), (150, False, 50.0), (90, False, 0.0),
		                            (300, True, 200.0), (150, True, 50.0), (90, True, 0.0)):
			with self.subTest(amount=amount, early=early):
				frappe.db.savepoint("ut_68j")
				x = self.direct(True, amount=amount)
				got = saldo.paid_outside_of([x])[x]
				self.assertEqual((got.get("upto"), got.get("keeps")), (300.0, float(amount)))
				if not early:
					api.amend_stay(x, d(0), d(1), confirm_price=1)
					self.assertEqual(max(0.0, saldo.paid_outside_of([x])[x]["keeps"] - 100.0), over)  # la ficha
				self.enters(x, True)
				if early:
					self.leaving(x, 1)
					checkout.apply_early_departure(x, "UT", "None")
				ctx = self.leaving(x, 1)
				self.assertEqual(self.money(ctx), ([], [], None))
				said = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_left_")]
				self.assertEqual(len(said), 1 if over else 0, said)
				if over:
					self.assertIn(f"US${over:.0f},00", said[0])
				self.assertEqual(self.leave(x, ctx), 0.0)
				frappe.db.rollback(save_point="ut_68j")
				frappe.local.document_cache = {}

	# --- 68K (D-HR-181): con «Sí», las noches que añade el hotel se le piden al huésped ---------------------------------

	def platform_sold(self, x: str) -> None:
		"""El total que vendió la plataforma, guardado como lo trae Booking (las del canal lo tienen)."""
		sent = json.loads(frappe.db.get_value("Reservation", x, "ota_sent") or "{}")
		sent.update(total=channel_payments._platform_took(frappe.get_doc("Reservation", x)), currency="USD")
		frappe.db.set_value("Reservation", x, "ota_sent", json.dumps(sent))
		frappe.local.document_cache = {}

	def card_alone_in_caja(self, x: str, resident: bool, currency: str = "USD") -> None:
		"""La tarjeta virtual cobrada en el POS de Caja Mayor por lo que debe («Sí»), y nada más: con un residente, su IVA lo
		paga ese cobro (D-HR-153), como RES-2026-01589 en dev. En pesos (`currency`), a RATE, con la cotización del día
		GUARDADA, como la deja la salida (revisión 68d)."""
		card = round(channel_payments.card_due(x), 2)
		with patch("kamra_uy.fiscal.fx.quote", return_value=(str(RATE), None)):
			saved = caja.save_movement(json.dumps({
				"reservation": x, "amount": f"{card * (RATE if currency == 'UYU' else 1):.2f}", "currency": currency,
				"payment_method": "Tarjeta", "resident": "Sí" if resident else "No", "virtual_card": "Sí"}))
		if currency == "UYU":
			self.keep_rate(frappe.db.get_value(saldo.DOCTYPE, saved["name"], ["collection_date", "movement_date"],
			                                   as_dict=True))

	def keep_rate(self, m) -> None:
		"""La cotización del BCU del día del movimiento, guardada como la guarda `fx._lookup` (la que leen «Hoy», la ficha y
		`fx.stored_rate`); se borra al acabar (`forget_rates`)."""
		from kamra_uy.fiscal import fx
		from kamra_uy.pure import bcu

		on = frappe.utils.getdate(m.collection_date or m.movement_date)
		key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{on.isoformat()}"
		frappe.cache.delete_value(f"{key}:miss")
		frappe.cache.set_value(key, [str(RATE), on.isoformat()], expires_in_sec=3600)
		self.kept = [*getattr(self, "kept", []), key]
		self.assertEqual(flt(fx.stored_rate(PROP, "USD", on)), RATE)

	def forget_rates(self) -> None:
		for key in getattr(self, "kept", []):
			frappe.cache.delete_value([key, f"{key}:miss"])
		self.kept = []

	def four(self, x: str, day: int) -> tuple:
		"""Lo que piden la ficha, «Pago de la reserva» (con el 100 % de anticipo: lo que falta) y «Hoy», y lo que pide la
		salida al huésped y a la tarjeta."""
		from kamra.group_deposit import deposit_state

		frappe.local.document_cache = {}
		c = api.reservation_detail(x).get("collection") or {}
		ficha = round(flt(c.get("due")), 2) if c.get("state") == "to_collect" else 0.0
		pago = round(flt(deposit_state(frappe.get_doc("Reservation", x)).get("due")), 2)
		row = next((r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x), None)
		hoy = round(flt(row["amount"]), 2) if row else 0.0
		ctx = self.leaving(x, day)
		print("68K", x, json.dumps({"ficha": c, "hoy": row, "salida": self.money(ctx)}, default=str, ensure_ascii=False)[:900])
		return ficha, pago, hoy, round(sum(y["amount"] for y in ctx["collect"]), 2), ctx["virtual_card"]

	def pays_and_leaves(self, x: str, day: int) -> float:
		"""El huésped paga en Kamra lo que pide la salida y sale: el saldo de su cuenta."""
		ctx = self.leaving(x, day)
		for y in ctx["collect"]:
			api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
			                      kind="Payment")
		return self.leave(x, self.leaving(x, day))

	def full_advance(self, pct: int = 100) -> None:
		frappe.db.set_value("Property", PROP, {"advance_percent": pct, "deposit_pct": pct})
		frappe.clear_document_cache("Property", PROP)
		self.addCleanup(frappe.clear_document_cache, "Property", PROP)  # la caché no vuelve atrás con la base

	def test_lengthened_at_the_hotel_with_the_card_in_caja_the_guest_is_asked_the_new_nights(self):
		"""(18) Suelta, «Sí» por los 200 que vendió la plataforma (3 noches) y 2 noches más que añade el hotel, residente o
		no, con Caja antes de llegar o ya en casa y alargada antes o después de poner el movimiento: la ficha, «Pago», «Hoy»
		y la salida le piden al huésped esas 2 noches (con su IVA el residente; el de las 3 de la plataforma lo paga la
		tarjeta, D-HR-153), y a la tarjeta, nada. Antes, el «Sí» las pagaba y nadie las pedía (RES-2026-01589)."""
		self.full_advance()
		for resident, nights in ((False, 200.0), (True, 220.0)):
			for in_house in (False, True):
				for after in (False, True):
					with self.subTest(resident=resident, caja_in_house=in_house, lengthened_after_the_movement=after):
						frappe.db.savepoint("ut_68k")
						try:
							x = self.booking(resident=resident, extra_guest=False, sold=True)
							self.platform_sold(x)
							if in_house:
								api.check_in(x, room=self.room)
							if not after:
								api.amend_stay(x, d(0), d(5), confirm_price=1)
							self.card_alone_in_caja(x, resident)
							if after:
								api.amend_stay(x, d(0), d(5), confirm_price=1)
							if not in_house:
								api.check_in(x, room=self.room)
							self.assertEqual(round(channel_payments.card_due(x), 2), 200.0)
							self.assertEqual(self.four(x, 5), (nights, nights, nights, nights, None))
							self.assertEqual(self.pays_and_leaves(x, 5), 0.0)
							self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
						finally:
							frappe.db.rollback(save_point="ut_68k")
							frappe.local.document_cache = {}

	def test_lengthened_then_shortened_or_back_with_a_minibar_the_guest_is_asked_the_night_the_platform_did_not_sell(self):
		"""(19) Antes de llegar, alargada a 5 y acortada a 4, o acortada a 2 y alargada a 4 (la noche que vuelve es de la
		plataforma; en casa, Kamra no deja quitar noches que cobró ella), con un minibar de 20 apuntado después del «Sí»: se le
		pide al huésped la noche nueva (100) y el minibar, en las cuatro pantallas."""
		self.full_advance()
		for dates in ((d(5), d(4)), (d(2), d(4))):
			with self.subTest(dates=dates):
				frappe.db.savepoint("ut_68k")
				try:
					x = self.booking(resident=False, extra_guest=False, sold=True)
					self.platform_sold(x)
					self.card_alone_in_caja(x, resident=False)
					for out in dates:
						api.amend_stay(x, d(0), out, confirm_price=1)
					api.check_in(x, room=self.room)
					api.add_folio_charge(open_folio(frappe.get_doc("Reservation", x)), "Laundry", "UT Minibar 68K", 20, gst_rate=0)
					self.assertEqual(self.four(x, 4), (120.0, 120.0, 120.0, 120.0, None))
					self.assertEqual(self.pays_and_leaves(x, 4), 0.0)
				finally:
					frappe.db.rollback(save_point="ut_68k")
					frappe.local.document_cache = {}

	def test_in_a_group_the_main_room_or_another_with_the_card_in_caja_asks_its_guest_the_new_nights(self):
		"""(20) RES-2026-01589: la principal («Room only») de un grupo, residente, con «Sí» y su IVA (20) ya en Kamra,
		alargada en casa 2 noches (2 × 100 y su IVA, 220): se le piden 200, lo que esas noches cuestan menos lo que su dinero
		ya pagó, que paga primero lo suyo (HR-553k); y siendo la otra de un grupo cuya principal es otra habitación, sin el
		IVA en Kamra, los 220. A la tarjeta, nada."""
		with self.subTest("principal"):
			frappe.db.savepoint("ut_68k")
			try:
				x, _other = self.lengthened_main()
				self.full_advance()  # ya en casa: con el 100 % antes, la otra no se vendía sin pagar
				self.assertEqual(self.four(x, 5), (200.0, 200.0, 200.0, 200.0, None))
				self.assertEqual(self.pays_and_leaves(x, 5), 0.0)
			finally:
				frappe.db.rollback(save_point="ut_68k")
				frappe.local.document_cache = {}
				self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
		with self.subTest("no principal"):
			frappe.db.savepoint("ut_68k")
			try:
				x = self.booking(resident=True, extra_guest=False, sold=True)
				self.platform_sold(x)
				self.card_alone_in_caja(x, resident=True)
				other, _group = self.other_room(x, main=True)
				self.full_advance()  # después de llegar la otra: con el 100 %, sin pagar no entraría
				api.add_folio_payment(open_folio(frappe.get_doc("Reservation", other)), "Cash", 100, kind="Payment")
				api.amend_stay(x, d(0), d(5), confirm_price=1)
				self.assertEqual(self.four(x, 5), (220.0, 220.0, 220.0, 220.0, None))
				self.assertEqual(self.pays_and_leaves(x, 5), 0.0)
			finally:
				frappe.db.rollback(save_point="ut_68k")
				frappe.local.document_cache = {}

	def test_without_the_platforms_total_the_card_keeps_what_kamra_counts_its_own_and_the_guest_the_rest_of_the_new_nights(self):
		"""(21) Sin el total que vendió la plataforma (una tecleada a mano o de antes), la tarjeta paga lo que Kamra cuenta
		como suyo, también la habitación de las noches nuevas (67H, (16)): pedírsela al huésped sería pedirla dos veces. Lo
		que esas noches traen de más se le pide: el IVA del residente y el huésped de más (2 × 30), y también el de las 3
		noches de la plataforma (3 × 30: revisión 68). Las cuatro pantallas, lo mismo, y la cuenta sale a 0."""
		self.full_advance()
		for resident, extra, asked in ((True, False, 20.0), (False, True, 150.0)):
			with self.subTest(resident=resident, extra_guest=extra):
				frappe.db.savepoint("ut_68k")
				try:
					x = self.booking(resident=resident, extra_guest=extra, sold=True)
					self.card_alone_in_caja(x, resident)
					api.check_in(x, room=self.room)
					api.amend_stay(x, d(0), d(5), confirm_price=1)
					said = self.four(x, 5)
					# y el huésped de más de las 3 noches de la plataforma (90): lo cobra el hotel aparte del precio de la
					# plataforma y el «Sí» no lo paga (revisión 68, 🔴 1; lo pagaba y nadie lo pedía)
					self.assertEqual(said, (asked, asked, asked, asked, None))
					self.assertEqual(self.pays_and_leaves(x, 5), 0.0)
				finally:
					frappe.db.rollback(save_point="ut_68k")
					frappe.local.document_cache = {}

	def test_the_guests_own_money_in_caja_still_pays_their_part_and_the_card_is_asked_whole(self):
		"""(22) «No» en Caja (dinero del huésped) no cambia: alargada en casa, la salida pide la tarjeta entera (200) y al
		huésped lo que su dinero (100) no cubre de lo suyo, las 2 noches nuevas (200): 300 en total."""
		x = self.booking(resident=False, extra_guest=False, sold=True)
		self.platform_sold(x)
		caja.save_movement(json.dumps({"reservation": x, "amount": "100.00", "currency": "USD",
		                               "payment_method": "Efectivo", "resident": "No"}))
		api.check_in(x, room=self.room)
		api.amend_stay(x, d(0), d(5), confirm_price=1)
		ctx = self.leaving(x, 5)
		self.screens(x, ctx)
		self.assertEqual(((ctx["virtual_card"] or {}).get("amount"), round(sum(y["amount"] for y in ctx["collect"]), 2)),
		                 (200.0, 300.0))

	# --- 68K-2 (revisión 68, 🔴 1): lo que el hotel cobra aparte, con la tarjeta cobrada en Caja con «Sí» ---------------

	def apart(self, x: str, what: str) -> None:
		"""Lo que el hotel cobra aparte del precio de la plataforma: la limpieza (40), una mascota (25 la estancia) o los
		dos (con `booking(extra_guest=True)`, el huésped de más, 30 por noche, completa «todo»)."""
		frappe.db.set_value("Property", PROP, {"cleaning_fee": 40 if what in ("limpieza", "todo") else 0,
		                                       "pets_allowed": 1, "pet_charge": 25, "pet_charge_basis": "Per stay"})
		frappe.clear_document_cache("Property", PROP)
		self.addCleanup(frappe.clear_document_cache, "Property", PROP)  # la caché no vuelve atrás con la base
		if what in ("mascota", "todo"):
			frappe.db.set_value("Reservation", x, "pets", 1)
		frappe.local.document_cache = {}

	def apart_booking(self, what: str, resident: bool, room: str, in_house: bool) -> str:
		"""Booking, 200 por 3 noches con su total guardado, con lo de `what` aparte; la tarjeta cobrada en Caja con «Sí» por
		lo suyo (200) y nada más, antes de llegar o ya en casa (`in_house`); `room`: suelta, «principal» («Room only», de un
		grupo con otra por llegar) o «no principal» (la otra es la principal, las dos en casa). Sin pagar nada el huésped."""
		x = self.booking(resident=resident, extra_guest=what in ("huesped", "todo"), sold=True)
		self.platform_sold(x)
		self.apart(x, what)
		if room == "no principal":
			if not in_house:
				self.card_alone_in_caja(x, resident)
			self.other_room(x, main=True)
		else:
			if room == "principal":
				make_room(PROP, self.rt, "TA2")
				other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
				                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
				                           adults=2, tax_resident="1", assign_room=0)["reservation"]
				g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68K2", "status": "Confirmed",
				                    "master_pays": "Room only", "master_reservation": x}).insert(
					ignore_permissions=True, ignore_mandatory=True).name
				for name in (x, other):
					frappe.db.set_value("Reservation", name, "group_booking", g)
				frappe.local.document_cache = {}
			if not in_house:
				self.card_alone_in_caja(x, resident)
			api.check_in(x, room=self.room)
		if in_house:
			self.card_alone_in_caja(x, resident)
		self.assertTrue(channel_payments.card_paid_outside(frappe.get_doc("Reservation", x)))  # la tarjeta, cobrada en Caja
		return x

	# lo que el hotel cobra aparte, con su IVA el residente (el 10 %): la limpieza, la mascota, el huésped de más de 3 noches
	APART = {False: {"limpieza": 40.0, "mascota": 25.0, "huesped": 90.0, "todo": 155.0},
	         True: {"limpieza": 44.0, "mascota": 27.5, "huesped": 99.0, "todo": 170.5}}

	def test_the_card_in_caja_with_yes_leaves_what_the_hotel_charges_apart_to_the_guest(self):
		"""(23) Revisión 68: la tarjeta virtual cobrada en Caja con «Sí» por lo de la tarjeta (200), sin que el huésped haya
		pagado lo suyo: la limpieza, la mascota y el huésped de más (HR-504), cada uno solo y los tres, se le piden al huésped
		con su IVA, como cualquier venta del hotel, en la ficha, «Pago», «Hoy» y la salida; a la tarjeta, nada más. Suelta,
		principal y no principal de un grupo, residente y no, Caja antes de llegar o en casa. El IVA del residente de lo que
		vendió la plataforma (20) lo paga el «Sí» (D-HR-181, pregunta 4). Antes, el «Sí» lo daba todo por pagado y nadie lo
		pedía (`corre2.log`: 130 sin cobrar). Paga y sale a 0."""
		cases = [(w, "suelta") for w in ("limpieza", "mascota", "huesped", "todo")]
		cases += [("todo", "principal"), ("todo", "no principal")]
		for what, room in cases:
			for resident in (False, True):
				for in_house in (False, True):
					with self.subTest(apart=what, room=room, resident=resident, caja_in_house=in_house):
						frappe.db.savepoint("ut_68k2")
						try:
							x = self.apart_booking(what, resident, room, in_house)
							self.full_advance()  # ya en casa: con el 100 % antes, la otra del grupo no entraba sin pagar
							asked = self.APART[resident][what]
							day = 3
							self.assertEqual(self.four(x, day), (asked, asked, asked, asked, None))
							self.assertEqual(self.pays_and_leaves(x, day), 0.0)
							self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
						finally:
							frappe.db.rollback(save_point="ut_68k2")
							frappe.local.document_cache = {}
							self.full_advance(0)  # la caché de la Property no vuelve atrás con la base

	def test_the_card_in_caja_with_yes_the_hotels_nights_and_what_it_charges_apart_are_asked_once(self):
		"""(24) Lo mismo con 2 noches que añade el hotel (2 × 100 y su huésped de más 2 × 30, con su IVA el residente: 68K) y
		con parte ya pagada por el huésped en Kamra (50), que cuenta primero contra lo suyo: el huésped de más de esas noches
		va una vez, con ellas, y la mascota, una vez por la estancia. Suelta y no principal, residente y no."""
		for room in ("suelta", "no principal"):
			for resident in (False, True):
				for added, paid in ((True, 0.0), (False, 50.0), (True, 50.0)):
					with self.subTest(room=room, resident=resident, hotel_added_nights=added, guest_paid=paid):
						frappe.db.savepoint("ut_68k2")
						try:
							x = self.apart_booking("todo", resident, room, in_house=True)
							self.full_advance()
							nights = 0.0
							if added:
								api.amend_stay(x, d(0), d(5), confirm_price=1)
								nights = 286.0 if resident else 260.0
							if paid:
								api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", paid, kind="Payment")
							asked = round(self.APART[resident]["todo"] + nights - paid, 2)
							day = 5 if added else 3
							self.assertEqual(self.four(x, day), (asked, asked, asked, asked, None))
							self.assertEqual(self.pays_and_leaves(x, day), 0.0)
						finally:
							frappe.db.rollback(save_point="ut_68k2")
							frappe.local.document_cache = {}
							self.full_advance(0)

	def test_the_guests_own_money_in_caja_still_pays_what_the_hotel_charges_apart_by_its_amount(self):
		"""(25) «No» en Caja (dinero del huésped) no cambia: con lo que el hotel cobra aparte (155), su dinero lo paga por su
		importe y la salida pide la tarjeta entera (200) y al huésped lo que falta (155 − 100 = 55; con 155, nada): 255 y 200
		en total."""
		for amount, asked in ((100.0, 255.0), (155.0, 200.0)):
			with self.subTest(amount=amount):
				frappe.db.savepoint("ut_68k2")
				try:
					x = self.booking(resident=False, extra_guest=True, sold=True)
					self.platform_sold(x)
					self.apart(x, "todo")
					caja.save_movement(json.dumps({"reservation": x, "amount": f"{amount:.2f}", "currency": "USD",
					                               "payment_method": "Efectivo", "resident": "No"}))
					api.check_in(x, room=self.room)
					ctx = self.leaving(x, 3)
					self.screens(x, ctx)
					self.assertEqual(((ctx["virtual_card"] or {}).get("amount"), round(sum(y["amount"] for y in ctx["collect"]), 2)),
					                 (200.0, asked))
				finally:
					frappe.db.rollback(save_point="ut_68k2")
					frappe.local.document_cache = {}

	# --- 68N (L68-d2-1, medida en dev del 68): con «Sí», alargada en el hotel y salida antes, el IVA de la plataforma --------

	FEES = {"None": 0.0, "One Night": 100.0, "All Nights": 200.0}  # lo que cobra la salida antes por las 2 noches del hotel

	def signed(self, x: str, ctx: dict) -> dict:
		"""Lo que dicen la ficha, «Hoy» («Por cobrar») y la salida, con signo: más, a cobrar al huésped; menos, a devolverle;
		y «Pago de la reserva» (lo que falta y lo pagado)."""
		from kamra.group_deposit import deposit_state

		frappe.local.document_cache = {}
		c = api.reservation_detail(x).get("collection") or {}
		ficha = round(flt(c.get("due")), 2) if c.get("state") == "to_collect" else -round(flt(c.get("guest_refund")), 2)
		row = next((r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == x), None)
		dep = deposit_state(frappe.get_doc("Reservation", x))
		hoy = (-1 if row["state"] == "refund" else 1) * round(flt(row["amount"]), 2) if row else 0.0
		return {"ficha": ficha, "hoy": hoy,
		        "salida": round(sum(y["amount"] for y in ctx["collect"]) - sum(y["amount"] for y in ctx["refunds"]), 2),
		        "pago": (round(flt(dep.get("due")), 2), round(flt(dep.get("paid")), 2)), "tarjeta": ctx["virtual_card"]}

	def yes_in_caja(self, x: str, resident: bool, kamra_first: bool, **how) -> None:
		"""La tarjeta cobrada en Caja con «Sí» (`card_alone_in_caja`, con `how`: en pesos); con `kamra_first`,
		antes el huésped paga en Kamra lo demás que pide la ficha (su IVA de residente, la limpieza): antes de llegar, como
		anticipo; ya en casa, en su cuenta."""
		if not kamra_first:
			return self.card_alone_in_caja(x, resident, **how)
		card = round(channel_payments.card_due(x), 2)
		due = round(flt(api.reservation_detail(x)["money"]["due"]), 2)
		if due - card > 0.02:
			self.pay(x, round(due - card, 2))
		self.card_alone_in_caja(x, resident, **how)

	def pay(self, x: str, amount: float) -> None:
		"""El huésped paga `amount` en Kamra: antes de llegar, como anticipo; ya en casa, en su cuenta."""
		if frappe.db.get_value("Reservation", x, "status") == "Checked In":
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", amount, kind="Payment")
		else:
			api.record_advance(x, amount, "Cash")

	def leaving_early(self, resident: bool, lengthened: bool, policy: str, room: str, apart: bool, caja_in_house: bool,
	                  paid: str, kamra_first: bool = False) -> tuple[str, float, float]:
		"""Booking, 200 por 3 noches con su total guardado (con el residente, 220: su IVA lo da por pagado el «Sí»), con la
		limpieza (40 y su IVA) que el hotel cobra aparte o sin ella; la tarjeta cobrada en Caja con «Sí» (200) antes de
		llegar o ya en casa; suelta, principal («Room only», con otra por llegar) o no principal de un grupo; alargada en
		casa 2 noches (2 × 100 y su IVA) o no. El huésped paga en Kamra lo que pide la ficha («todo»), 50 («parte») o nada,
		y el día 3 sale antes: alargada, con `policy` por las 2 noches del hotel; sin alargar, «All Nights» (lo único que deja
		la tarjeta virtual). Con `kamra_first`, con el «Sí» el huésped paga en Kamra lo demás que pide la ficha (su IVA de las
		3 noches de la plataforma, la limpieza) y la salida se abre una vez antes de que pague, como RES-2026-01589 en dev
		(68J): el IVA lo paga también el «Sí», y lo suyo de más se le devuelve. Devuelve la reserva, lo que pagó el huésped y lo que es suyo al salir."""
		def in_caja(x: str, resident: bool) -> None:
			self.yes_in_caja(x, resident, kamra_first)
		tax = 1.1 if resident else 1.0
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if apart:
			self.apart(x, "limpieza")
		if room == "no principal":
			if not caja_in_house:
				in_caja(x, resident)
			self.other_room(x, main=True)
		else:
			if room == "principal":
				make_room(PROP, self.rt, "TA2")
				other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
				                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
				                           adults=2, tax_resident="1", assign_room=0)["reservation"]
				g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68N", "status": "Confirmed",
				                    "master_pays": "Room only", "master_reservation": x}).insert(
					ignore_permissions=True, ignore_mandatory=True).name
				for name in (x, other):
					frappe.db.set_value("Reservation", name, "group_booking", g)
				frappe.local.document_cache = {}
			if not caja_in_house:
				in_caja(x, resident)
			api.check_in(x, room=self.room)
		if caja_in_house:
			in_caja(x, resident)
		before = round(saldo.guest_paid_of([x])[x], 2) if kamra_first else 0.0
		self.full_advance()
		if lengthened:
			api.amend_stay(x, d(0), d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		own = round((40.0 if apart else 0.0) * tax + (200.0 * tax if lengthened else 0.0), 2)
		# antes de salir: lo del hotel; el IVA de las 3 noches de la plataforma, el «Sí»; menos lo que el huésped ya pagó
		self.assertEqual(asked, max(0.0, round(own - before, 2)))
		pay = {"todo": asked, "parte": 50.0, "nada": 0.0}[paid]
		if kamra_first:  # y, como en dev, la salida abierta una vez antes de que pague: apunta en la cuenta la línea de Caja
			self.leaving(x, self.now)
		if pay:
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", pay, kind="Payment")
		# antes de salir, la línea de Caja de la ficha y de «Pago» dice el importe del movimiento (200) y, aparte, el IVA
		# que da por pagado el «Sí» del residente (L68-d-1, 68N-2): decía 220
		# Con la salida ya abierta (`kamra_first`) y todo apuntado en la cuenta, no hay línea aparte: es su línea de la cuenta
		for line in self.caja_line(x):
			if line or not kamra_first:
				self.assertEqual(line, ("US$200,00", 20.0 if resident else None, resident))
		self.day(3 if lengthened else 1)
		checkout.apply_early_departure(x, "UT", policy if lengthened else None)
		return x, round(pay + before, 2), round((40.0 if apart else 0.0) * tax + (self.FEES[policy] * tax if lengthened else 0.0), 2)

	def test_the_card_in_caja_with_yes_still_pays_the_platforms_tax_when_leaving_early_leaves_the_bill_in_credit(self):
		"""(26) L68-d2-1 (medida en dev del 68, G8A; ya en el 67, INV-67b «El 8 con la política None»): tarjeta virtual de
		residente cobrada en Caja con «Sí» (200), alargada en casa 2 noches que el huésped paga en Kamra, y sale antes: con
		«None», pagado 200 + lo suyo y la salida devolvía lo suyo menos 20, el IVA de las 3 noches de la plataforma que el
		«Sí» daba por pagado antes de salir (dev: 370,50 de 434,50, con la limpieza de 44). Ahora el «Sí» lo sigue pagando con
		la cuenta a favor: se le devuelve todo lo que pagó salvo lo suyo al salir (la limpieza y el cargo de la salida antes
		por las noches del hotel, con su IVA), y con «One Night» o «All Nights» ese cargo se le pide a él, no lo paga el «Sí».
		La ficha, «Hoy», la salida y «Pago» dicen lo mismo; pagado = lo del huésped + lo de la plataforma (220 o 200); sale a
		0. Residente y extranjero, suelta, principal y no principal, con y sin la limpieza aparte, Caja antes de llegar o en
		casa, y el huésped con todo, parte o nada pagado; y con el «Sí», lo demás de la ficha (el IVA del residente, la
		limpieza) pagado en Kamra o no (68N-3: la principal «Room only» con su IVA pagado en Kamra decía devolver 20 en la
		ficha y la salida 166,67; aquí ese IVA lo pagaba siempre el «Sí» y no se veía)."""
		for resident in (True, False):
			for policy in ("None", "One Night", "All Nights"):
				for room in ("suelta", "principal", "no principal"):
					for apart in (True, False):
						for caja_in_house in (False, True):
							for kamra_first in (False, True) if resident or apart else (False,):
								for paid in ("todo", "parte", "nada"):
									self.check_leaving_early(resident, True, policy, room, apart, caja_in_house, paid,
									                         kamra_first)

	def test_the_card_in_caja_with_yes_not_lengthened_leaving_early_is_as_before(self):
		"""(27) Lo mismo sin alargar (la salida antes, «All Nights»: las noches son de la plataforma), como antes de 68N: lo
		del huésped es la limpieza, y la tarjeta con su IVA lo de la plataforma; con lo demás de la ficha pagado en Kamra o
		no (68N-3)."""
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for apart in (True, False):
					for caja_in_house in (False, True):
						for kamra_first in (False, True) if resident or apart else (False,):
							for paid in (("todo", "nada") if apart else ("nada",)):
								self.check_leaving_early(resident, False, "All Nights", room, apart, caja_in_house, paid,
								                         kamra_first)

	def check_leaving_early(self, resident, lengthened, policy, room, apart, caja_in_house, paid, kamra_first=False) -> None:
		with self.subTest(resident=resident, lengthened=lengthened, policy=policy, room=room, apart=apart,
		                  caja_in_house=caja_in_house, paid=paid, kamra_first=kamra_first):
			frappe.db.savepoint("ut_68n")
			try:
				x, pay, own = self.leaving_early(resident, lengthened, policy, room, apart, caja_in_house, paid, kamra_first)
				platform = 220.0 if resident else 200.0
				ctx = self.leaving(x, self.now)
				said = self.signed(x, ctx)
				print("68N", x, json.dumps(said, default=str))
				left = round(own - pay, 2)  # más, a cobrar al huésped; menos, a devolverle
				self.assertEqual((said["ficha"], said["hoy"], said["salida"], said["tarjeta"]), (left, left, left, None))
				# saliendo antes, la tarjeta paga todas las noches que vendió la plataforma: nada vuelve a ella (68N-4)
				self.assertEqual([n for n in ctx["notices"] if n["code"].startswith("settled_card_back_")], [])
				self.assertEqual(said["pago"], (max(0.0, left), round(pay + platform, 2)))
				# la línea de Caja de la ficha y de «Pago», si la hay, dice el importe del movimiento (200) y, aparte, el IVA
				# que da por pagado el «Sí» (L68-d-1); la cifra de lo que salda (220 o 200) no es la del movimiento
				for line in self.caja_line(x):
					if line:
						self.assertEqual(line, ("US$200,00", 20.0 if resident else None, resident))
				again = self.leaving(x, self.now)  # abrir otra vez la salida no lo cambia
				self.assertEqual(self.signed(x, again)["salida"], left)
				for y in again["collect"]:
					api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
					                      kind="Payment")
				self.assertEqual(self.leave(x, self.leaving(x, self.now)), 0.0)
				self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
			finally:
				frappe.db.rollback(save_point="ut_68n")
				frappe.local.document_cache = {}
				self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
				self.day(0)

	def place(self, x: str, room: str, x_in: bool = True) -> None:
		"""Suelta, nada; «principal», la principal («Room only») de un grupo con otra por llegar; «no principal», con la
		otra, principal y ya alojada, y esta entra con ella (sin `x_in`, todavía por llegar)."""
		if room == "no principal":
			self.other_room(x, main=True, x_in=x_in)
		elif room == "principal":
			make_room(PROP, self.rt, "TA2")
			other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
			                           guest_name="UT Tarjeta Acortada B", phone=f"+5989965{uuid.uuid4().int % 10000:04d}",
			                           adults=2, tax_resident="1", assign_room=0)["reservation"]
			g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68N-3", "status": "Confirmed",
			                    "master_pays": "Room only", "master_reservation": x}).insert(
				ignore_permissions=True, ignore_mandatory=True).name
			for name in (x, other):
				frappe.db.set_value("Reservation", name, "group_booking", g)
			frappe.local.document_cache = {}

	def new_dates(self, resident: bool, room: str, apart: bool, before: bool, kamra_first: bool, back_to: int,
	              paid: str) -> tuple[str, float, float]:
		"""Como `leaving_early`, pero las noches del hotel se quitan con «Cambiar fechas» (`amend_stay`), no con la salida
		anticipada: Booking, 200 por 3 noches; con `kamra_first`, lo demás de la ficha en Kamra antes del «Sí»; alargada a 5
		noches antes de llegar (`before`) o ya en casa, el huésped paga lo que pide la ficha («todo»), 50 («parte») o nada, y
		vuelve a `back_to` noches; entra (si no estaba) y el día `back_to` sale. Devuelve la reserva, lo que pagó el huésped en
		Kamra y lo que es suyo al salir (la limpieza y las noches del hotel que quedan, con su IVA)."""
		tax = 1.1 if resident else 1.0
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if apart:
			self.apart(x, "limpieza")
		self.place(x, room)
		if not before and room != "no principal":
			api.check_in(x, room=self.room)
		self.yes_in_caja(x, resident, kamra_first)
		self.full_advance()
		first = round(saldo.guest_paid_of([x])[x], 2)
		api.amend_stay(x, d(0), d(5), confirm_price=1)
		frappe.local.document_cache = {}
		asked = round(flt((api.reservation_detail(x).get("collection") or {}).get("due")), 2)
		self.assertEqual(asked, max(0.0, round((40.0 if apart else 0.0) * tax + 200.0 * tax - first, 2)))
		pay = {"todo": asked, "parte": 50.0, "nada": 0.0}[paid]
		if pay:
			self.pay(x, pay)
		api.amend_stay(x, d(0), d(back_to), confirm_price=1)
		frappe.local.document_cache = {}
		if before:
			api.check_in(x, room=self.room)
		self.day(back_to)
		return x, round(first + pay, 2), round((40.0 if apart else 0.0) * tax + 100.0 * (back_to - 3) * tax, 2)

	def test_the_card_in_caja_with_yes_new_dates_give_back_all_the_guest_paid_beyond_their_own(self):
		"""(29) Revisión 68b, 🔴 1 y 🟠 2 (68N-3): tarjeta virtual cobrada en Caja con «Sí» (200), alargada a 5 noches y de
		vuelta a 3 o 4 con «Cambiar fechas» (no con la salida anticipada), antes de llegar o en casa. El residente pagó en Kamra
		las 2 noches del hotel (220) y, al volver a 3, la ficha, «Hoy» y la salida le devolvían 200 (a 4, 90 en vez de 110):
		el IVA de las 3 noches de la plataforma (20) salía de su dinero, y no lo pagaba el «Sí» (D-HR-181, pregunta 4). Y su
		IVA pagado en Kamra antes del «Sí» se le devolvía o no según la estancia (sin alargar, no). Ahora se le devuelve todo
		lo que pagó de más que lo suyo, quite como quite las noches: la ficha, «Hoy», la salida y «Pago» dicen lo mismo;
		pagado = lo del huésped + lo de la plataforma (220 o 200); sale a 0. Residente y extranjero, suelta, principal y no
		principal, con y sin la limpieza aparte, antes de llegar y en casa, el IVA en Kamra antes del «Sí» o no, el huésped
		con todo, parte o nada pagado."""
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for apart in (True, False):
					for before in (True, False) if room != "no principal" else (False,):
						for kamra_first in (False, True) if resident or apart else (False,):
							for back_to in (3, 4):
								for paid in ("todo", "parte", "nada"):
									self.check_new_dates(resident, room, apart, before, kamra_first, back_to, paid)

	def check_new_dates(self, resident, room, apart, before, kamra_first, back_to, paid) -> None:
		with self.subTest(resident=resident, room=room, apart=apart, before=before, kamra_first=kamra_first,
		                  back_to=back_to, paid=paid):
			frappe.db.savepoint("ut_68n3")
			try:
				x, pay, own = self.new_dates(resident, room, apart, before, kamra_first, back_to, paid)
				platform = 220.0 if resident else 200.0
				ctx = self.leaving(x, self.now)
				said = self.signed(x, ctx)
				print("68N-3", x, json.dumps(said, default=str))
				left = round(own - pay, 2)  # más, a cobrar al huésped; menos, a devolverle
				self.assertEqual((said["ficha"], said["hoy"], said["salida"], said["tarjeta"]), (left, left, left, None))
				self.assertEqual(said["pago"], (max(0.0, left), round(pay + platform, 2)))
				again = self.leaving(x, self.now)  # abrir otra vez la salida no lo cambia
				self.assertEqual(self.signed(x, again)["salida"], left)
				for y in again["collect"]:
					api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
					                      kind="Payment")
				self.assertEqual(self.leave(x, self.leaving(x, self.now)), 0.0)
				self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
			finally:
				frappe.db.rollback(save_point="ut_68n3")
				frappe.local.document_cache = {}
				self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
				self.day(0)

	def cut_below(self, resident: bool, room: str, apart: bool, kamra_first: bool, nights: int,
	              **how) -> tuple[str, float, float]:
		"""Booking, 200 por 3 noches con su total guardado y la tarjeta cobrada en Caja con «Sí» (200) antes de llegar,
		suelta, principal («Room only») o no principal de un grupo, con la limpieza aparte (40 y su IVA) o sin ella; con
		`kamra_first`, lo demás de la ficha (el IVA del residente, la limpieza) pagado en Kamra antes del «Sí». «Cambiar
		fechas» la deja en `nights` noches, menos de las que vendió la plataforma (ya en casa no deja: es la salida
		anticipada, y la tarjeta paga todas las suyas, (27)); entra y ese día sale. Devuelve la reserva, lo que pagó el
		huésped en Kamra y lo que es suyo (la limpieza con su IVA)."""
		tax = 1.1 if resident else 1.0
		x = self.booking(resident=resident, extra_guest=False, sold=True)
		self.platform_sold(x)
		if apart:
			self.apart(x, "limpieza")
		self.place(x, room, x_in=False)
		self.yes_in_caja(x, resident, kamra_first, **how)
		self.full_advance()
		pay = round(saldo.guest_paid_of([x])[x], 2)
		api.amend_stay(x, d(0), d(nights), confirm_price=1)
		frappe.local.document_cache = {}
		api.check_in(x, room=self.room)
		self.day(nights)
		return x, pay, round((40.0 if apart else 0.0) * tax, 2)

	def test_the_card_in_caja_with_yes_cut_below_what_the_platform_sold_gives_back_to_the_card_its_part_whole(self):
		"""(30) 68N-4: tarjeta virtual cobrada en Caja con «Sí» (200 por 3 noches) y la estancia acortada con «Cambiar
		fechas» antes de llegar a 1 o 2 noches. Lo que vuelve a la tarjeta es lo que trajo menos su parte (lo que vendió la
		plataforma de las noches que quedan, `card_due`): 133,33 o 66,66. Con el residente, la salida decía 126,66 o 53,32:
		restaba también el IVA de esas noches que el «Sí» salda, y ese IVA lo lleva dentro el cobro de la tarjeta (D-HR-181,
		pregunta 4); en un grupo, la ficha decía 133,33 antes de abrir la salida. Ahora la salida dice lo de la ficha de un
		grupo; la ficha, «Hoy», «Pago» y la salida piden o devuelven al huésped lo mismo (lo que pagó menos la limpieza), nada
		a la tarjeta, y sale a 0. Residente y extranjero, suelta, principal y no principal, con y sin la limpieza, lo demás de
		la ficha pagado en Kamra antes del «Sí» o no."""
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for apart in (True, False):
					for kamra_first in (False, True) if resident or apart else (False,):
						for nights in (1, 2):
							self.check_cut_below(resident, room, apart, kamra_first, nights)

	def check_cut_below(self, resident, room, apart, kamra_first, nights) -> None:
		with self.subTest(resident=resident, room=room, apart=apart, kamra_first=kamra_first, nights=nights):
			frappe.db.savepoint("ut_68n4")
			try:
				x, pay, own = self.cut_below(resident, room, apart, kamra_first, nights)
				card = {1: "133,33", 2: "66,66"}[nights]  # 200 menos 66,67 por noche que queda, sin su IVA

				def page_back() -> float | None:
					frappe.local.document_cache = {}
					back = (api.reservation_detail(x)["money"].get("outside") or {}).get("card_back")
					return round(back, 2) if back is not None else None

				first = page_back()
				ctx = self.leaving(x, self.now)
				said = self.signed(x, ctx)
				back = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]
				print("68N-4", x, json.dumps({**said, "back": back, "page": first}, default=str, ensure_ascii=False)[:400])
				self.assertEqual(len(back), 1)
				self.assertIn(card, back[0])
				if room != "suelta":  # la ficha de un grupo lo dice también antes de abrir la salida: la misma cifra
					self.assertEqual(first, float(card.replace(",", ".")))
				left = round(own - pay, 2)  # más, a cobrar al huésped; menos, a devolverle
				self.assertEqual((said["ficha"], said["hoy"], said["salida"], said["tarjeta"]), (left, left, left, None))
				self.assertEqual(said["pago"][0], max(0.0, left))
				again = self.leaving(x, self.now)  # abrir otra vez la salida no lo cambia
				self.assertEqual(self.signed(x, again)["salida"], left)
				self.assertEqual([n["message"] for n in again["notices"] if n["code"].startswith("settled_card_back_")], back)
				for y in again["collect"]:
					api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
					                      kind="Payment")
				self.assertEqual(self.leave(x, self.leaving(x, self.now)), 0.0)
				self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
			finally:
				frappe.db.rollback(save_point="ut_68n4")
				frappe.local.document_cache = {}
				self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
				self.day(0)

	# --- 68N-2 (L68-d-1): la línea «Pagado en Caja Mayor CM-…» dice el importe del movimiento ----------------------------

	def caja_line(self, x: str) -> list:
		"""La línea de Caja de la ficha y de «Pago de la reserva»: (el importe escrito, lo que salda además de él, si es la
		tarjeta), o None sin línea."""
		from kamra.group_deposit import deposit_state

		frappe.local.document_cache = {}
		out = []
		for o in (api.reservation_detail(x)["money"].get("outside"),
		          deposit_state(frappe.get_doc("Reservation", x)).get("outside")):
			beyond = (o or {}).get("beyond") or {}
			out.append((o.get("written"), beyond.get("amount"), bool(beyond.get("card"))) if o else None)
		print("68N-2", x, json.dumps(out))
		return out

	def test_the_caja_line_says_the_movements_amount_and_apart_what_it_settles_beyond_it(self):
		"""(28) L68-d-1 (medida en dev del 68): la línea «Pagado en Caja Mayor CM-…» de la ficha decía lo que el movimiento
		salda ahora, no su importe: 220 con un «Sí» de 200 de un residente (el IVA de lo que vendió la plataforma, que da por
		pagado, D-HR-181), 156,67 en G3A (200, con 43,33 ya apuntados en la cuenta) y 240 con una suelta de 150 (salda toda
		la estancia, D-HR-153); y la salida, otra cifra. Ahora dice el importe (200, 200, 150) y, aparte, lo que salda además
		de él (20 con la tarjeta; 90 con la suelta), en la ficha y en «Pago»; ninguna cifra de dinero cambia."""
		from kamra.group_deposit import deposit_state

		for case in ("residente", "extranjero", "G3A", "suelta"):
			with self.subTest(case=case):
				frappe.db.savepoint("ut_68n2")
				try:
					if case == "suelta":
						frappe.db.set_value("Property", PROP, "cleaning_fee", 40)
						frappe.clear_document_cache("Property", PROP)
						x = self.direct(photo=True, nights=2, amount=150.0)
						settles, line = 240.0, ("US$150,00", 90.0, False)
					else:
						x = self.booking(resident=case == "residente", extra_guest=False, sold=True)
						self.platform_sold(x)
						self.card_alone_in_caja(x, resident=case == "residente")
						settles, line = (220.0, ("US$200,00", 20.0, True)) if case == "residente" \
							else (200.0, ("US$200,00", None, False))
						if case == "G3A":  # en casa, con 43,33 de la tarjeta ya apuntados en la cuenta por el movimiento
							api.check_in(x, room=self.room)
							movement = frappe.get_doc(saldo.DOCTYPE, {"reservation": x})
							folio = frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"})
							self.assertTrue(saldo._settle_folio(folio, movement, card=43.33, amount=43.33))
							settles = 156.67
					frappe.local.document_cache = {}
					# lo que salda ahora no cambia: es lo que cuenta como pagado
					self.assertEqual(round(flt(api.reservation_detail(x)["money"]["outside"]["amount"]), 2), settles)
					self.assertEqual(round(flt(deposit_state(frappe.get_doc("Reservation", x))["outside"]["amount"]), 2),
					                 settles)
					self.assertEqual(self.caja_line(x), [line, line])
				finally:
					frappe.db.rollback(save_point="ut_68n2")
					frappe.local.document_cache = {}
					frappe.db.set_value("Property", PROP, "cleaning_fee", 0)
					frappe.clear_document_cache("Property", PROP)

	# --- 68N-5 (revisión 68c, 🟡): con la salida abierta, la ficha dice lo que vuelve a la tarjeta como la salida ---------

	def card_back_said(self, x: str, ctx: dict | None) -> tuple:
		"""Lo que vuelve a la tarjeta según la ficha (`card_back` de su línea de Caja, None sin él) y, con `ctx`, según la
		salida (la cifra de sus avisos `settled_card_back_`, como la escribe; [] sin ninguno)."""
		frappe.local.document_cache = {}
		back = (api.reservation_detail(x)["money"].get("outside") or {}).get("card_back")
		said = [n["message"] for n in (ctx or {}).get("notices", []) if n["code"].startswith("settled_card_back_")]
		return (round(back, 2) if back is not None else None), said

	def check_card_back_open(self, x: str, card: str | None, pay: float, own: float) -> None:
		"""Antes de abrir la salida, con ella abierta y abierta otra vez: la ficha dice lo que la salida (`card`, «133,33», o
		nada); y ninguna cifra de dinero cambia: la ficha, «Hoy» y la salida piden o devuelven al huésped lo mismo, y sale a 0."""
		first, _ = self.card_back_said(x, None)
		ctx = self.leaving(x, self.now)
		after, said = self.card_back_said(x, ctx)
		print("68N-5", x, json.dumps({"antes": first, "abierta": after, "salida": said}, ensure_ascii=False))
		want = float(card.replace(",", ".")) if card else None
		self.assertEqual(len(said), 1 if card else 0)
		if card:
			self.assertIn(card, said[0])
		self.assertEqual((first, after), (want, want))
		left = round(own - pay, 2)  # más, a cobrar al huésped; menos, a devolverle
		money = self.signed(x, ctx)
		self.assertEqual((money["ficha"], money["hoy"], money["salida"], money["tarjeta"]), (left, left, left, None))
		again = self.leaving(x, self.now)  # abrir otra vez la salida no lo cambia
		self.assertEqual(self.card_back_said(x, again), (after, said))
		self.assertEqual(self.signed(x, again)["salida"], left)
		for y in again["collect"]:
			api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
			                      kind="Payment")
		self.assertEqual(self.leave(x, self.leaving(x, self.now)), 0.0)
		self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")

	def test_with_the_check_out_open_the_page_still_says_what_goes_back_to_the_card(self):
		"""(31) Revisión 68c, 🟡 (68N-5; ya pasaba antes del lote): tarjeta virtual cobrada en Caja con «Sí» (200 por 3
		noches). Acortada con «Cambiar fechas» antes de llegar a 1 o 2 noches, la salida dice que 133,33 o 66,66 vuelven a la
		tarjeta; la ficha de un grupo lo decía antes de abrir la salida y lo callaba después (la línea de Caja se iba: ya no
		salda nada), y la de una suelta no lo decía nunca. Ahora la ficha dice la cifra de la salida, antes de abrirla y con
		ella abierta. Saliendo antes ya en casa, la tarjeta paga todas sus noches: nada vuelve a ella y ni la ficha ni la
		salida dicen nada. Ninguna cifra de dinero cambia. Residente y extranjero, suelta, principal y no principal; en casa,
		con la tarjeta cobrada antes de llegar o ya en casa."""
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for nights in (1, 2):
					with self.subTest(case="acortada antes de llegar", resident=resident, room=room, nights=nights):
						frappe.db.savepoint("ut_68n5")
						try:
							x, pay, own = self.cut_below(resident, room, False, False, nights)
							self.check_card_back_open(x, {1: "133,33", 2: "66,66"}[nights], pay, own)
						finally:
							frappe.db.rollback(save_point="ut_68n5")
							frappe.local.document_cache = {}
							self.full_advance(0)
							self.day(0)
				for caja_in_house in (False, True):
					with self.subTest(case="sale antes en casa", resident=resident, room=room, caja_in_house=caja_in_house):
						frappe.db.savepoint("ut_68n5")
						try:
							x, pay, own = self.leaving_early(resident, False, "None", room, False, caja_in_house, "nada")
							self.check_card_back_open(x, None, pay, own)
						finally:
							frappe.db.rollback(save_point="ut_68n5")
							frappe.local.document_cache = {}
							self.full_advance(0)
							self.day(0)

	# --- 68N-6 (revisión 68d, 🟡): lo que vuelve a la tarjeta en la moneda del cobro y la línea de «Pago» -------------------

	def line_of(self, x: str) -> dict:
		"""La línea de Caja de la ficha y de «Pago de la reserva»: [(dónde, importe escrito)] o [] sin ella, lo que salda
		además de su importe, y lo que vuelve a la tarjeta (`back`, la cifra en la moneda del hotel;
		`text`, escrita en la del cobro si no es la del hotel)."""
		from kamra.group_deposit import deposit_state

		frappe.local.document_cache = {}
		out = {}
		for where, o in (("ficha", api.reservation_detail(x)["money"].get("outside")),
		                 ("pago", deposit_state(frappe.get_doc("Reservation", x)).get("outside"))):
			o = o or {}
			out[where] = {"lines": [(o.get("by"), o["written"])] if o.get("written") else [],
			              "beyond": (o.get("beyond") or {}).get("amount"),
			              "back": round(o["card_back"], 2) if o.get("card_back") is not None else None,
			              "text": o.get("card_text")}
		return out

	def card_back_notices(self, ctx: dict) -> list:
		return [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]

	def same_money_and_leaves(self, x: str, ctx: dict, pay: float, own: float) -> dict:
		"""Ninguna cifra de dinero cambia: la ficha, «Hoy» y la salida piden o devuelven al huésped lo mismo, nada a la
		tarjeta, abrir otra vez la salida no lo cambia, y sale a 0. Devuelve lo que dijeron (`signed`)."""
		left = round(own - pay, 2)  # más, a cobrar al huésped; menos, a devolverle
		money = self.signed(x, ctx)
		self.assertEqual((money["ficha"], money["hoy"], money["salida"], money["tarjeta"]), (left, left, left, None))
		again = self.leaving(x, self.now)
		self.assertEqual(self.signed(x, again)["salida"], left)
		for y in again["collect"]:
			api.add_folio_payment(y.get("folio") or open_folio(frappe.get_doc("Reservation", x)), "Cash", y["amount"],
			                      kind="Payment")
		self.assertEqual(self.leave(x, self.leaving(x, self.now)), 0.0)
		self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked Out")
		return money

	def undo(self, point: str) -> None:
		frappe.db.rollback(save_point=point)
		frappe.local.document_cache = {}
		self.forget_rates()
		self.full_advance(0)  # la caché de la Property no vuelve atrás con la base
		self.day(0)

	def test_a_yes_in_pesos_the_page_says_what_goes_back_to_the_card_in_pesos_as_the_check_out(self):
		"""(32) Revisión 68d, 🟡 2 (ya pasaba antes del lote): un hotel en dólares y la tarjeta virtual cobrada en Caja con
		«Sí» en pesos (8.000 a 40, con la cotización del día GUARDADA), acortada con «Cambiar fechas» antes de llegar a 1 o 2
		noches. La salida dice que $5.333,20 o $2.666,40 vuelven a la tarjeta, en pesos (`_money_there`); la ficha lo decía
		en dólares (133,33 o 66,66). Ahora lo escribe en pesos, con el mismo texto, antes de abrir la salida y con ella
		abierta; la cifra en dólares sigue igual y ninguna cifra de dinero cambia. Residente y extranjero; suelta, principal y
		no principal."""
		lang = frappe.local.lang
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for nights in (1, 2):
					with self.subTest(resident=resident, room=room, nights=nights):
						frappe.db.savepoint("ut_68n6")
						try:
							frappe.local.lang = "es"  # recepción, en español: los separadores del hotel, como la salida
							x, pay, own = self.cut_below(resident, room, False, False, nights, currency="UYU")
							pesos, usd = {1: ("$5.333,20", 133.33), 2: ("$2.666,40", 66.66)}[nights]
							first = self.line_of(x)["ficha"]
							ctx = self.leaving(x, self.now)
							after, said = self.line_of(x)["ficha"], self.card_back_notices(ctx)
							print("68N-6 pesos", x, json.dumps({"antes": first, "abierta": after, "salida": said},
							                                     ensure_ascii=False)[:600])
							self.assertEqual(len(said), 1)
							self.assertIn(pesos, said[0])
							self.assertEqual((first["text"], after["text"]), (pesos, pesos))
							self.assertEqual((first["back"], after["back"]), (usd, usd))
							self.same_money_and_leaves(x, ctx, pay, own)
						finally:
							frappe.local.lang = lang
							self.undo("ut_68n6")

	def test_with_the_check_out_open_pago_still_says_the_caja_line_as_the_page(self):
		"""(33) Revisión 68d, 🟡 4 (ya pasaba antes del lote): la tarjeta virtual cobrada en Caja con «Sí» (200), acortada
		antes de llegar a 1 o 2 noches. Abierta la salida, el movimiento ya no salda nada: la ficha sigue diciendo «Pagado en
		Caja Mayor CM-…: US$200,00» (con lo que vuelve a la tarjeta, 68N-5) y «Pago de la reserva» la perdía. Ahora «Pago» la
		dice como la ficha, y lo que pide (lo que falta, lo pagado, la tarjeta, si deja cobrar) es lo mismo que sin ella.
		Residente y extranjero; suelta, principal y no principal."""
		from kamra.group_deposit import deposit_state

		real = channel_payments.paid_outside_now
		for resident in (True, False):
			for room in ("suelta", "principal", "no principal"):
				for nights in (1, 2):
					with self.subTest(resident=resident, room=room, nights=nights):
						frappe.db.savepoint("ut_68n6")
						try:
							x, pay, own = self.cut_below(resident, room, False, False, nights)
							name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": x})
							ctx = self.leaving(x, self.now)
							line = self.line_of(x)
							print("68N-6 pago", x, json.dumps(line, ensure_ascii=False)[:500])
							self.assertEqual(line["ficha"]["lines"], [(f"{saldo._book()} {name}", "US$200,00")])
							self.assertEqual((line["pago"]["lines"], line["pago"]["beyond"]),
							                 (line["ficha"]["lines"], line["ficha"]["beyond"]))
							frappe.local.document_cache = {}
							now = deposit_state(frappe.get_doc("Reservation", x))
							with patch("kamra.channel_payments.paid_outside_now", side_effect=lambda res, **_k: real(res)):
								frappe.local.document_cache = {}
								without = deposit_state(frappe.get_doc("Reservation", x))  # sin la línea, como antes
							self.assertNotIn("outside", without)
							self.assertEqual({k: v for k, v in now.items() if k != "outside"}, without)
							self.same_money_and_leaves(x, ctx, pay, own)
						finally:
							self.undo("ut_68n6")
