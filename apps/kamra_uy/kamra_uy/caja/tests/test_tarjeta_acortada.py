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

	def other_room(self, x: str, main: bool = False) -> tuple[str, str]:
		"""Otra habitación directa de 1 noche (100), sin pagar, en un grupo con `x`; con `main`, la principal que paga el
		grupo. Las dos, alojadas."""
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
		api.amend_stay(x, d(0), d(1), confirm_price=1)  # ahora la tarjeta, 66,67; el huésped, 39,67
		api.check_in(x, room=self.room)
		ctx = self.leaving(x, 1)
		self.assertEqual(self.money(ctx), ([], [(79.33, "folio")], None))  # pedía 66,67 a la tarjeta y no devolvía nada
		back = [n["message"] for n in ctx["notices"] if n["code"].startswith("settled_card_back_")]
		self.assertEqual(len(back), 1)
		self.assertIn("133,33", back[0])  # decía 200,00: todo lo que trajo, y luego se le volvía a cobrar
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
