"""HR-553 (D-HR-172): lo pagado en Caja Mayor cuenta como cobrado en «Hoy» (`to_collect`) y en la ficha
(`reservation_detail.collection`), con la misma cifra en las dos. Dinero: una prueba por comportamiento.
(1) Booking en que cobra el hotel, por llegar y alojada: con movimiento, ni la ficha ni «Hoy» la piden; sin él, sí.
(2) Tarjeta virtual con efectivo del huésped: la tarjeta se pide ENTERA en las dos y la ficha dice lo que se le devuelve
después (lo pagado menos lo suyo); al salir, el efectivo no marca la tarjeta (D-HR-170): la cuenta la sigue pidiendo.
(3) Un grupo: el movimiento cuenta hasta su importe; lo que falta se pide (D-HR-165).
(5) HR-559 (D-HR-169): «Tarjeta» u «Otro» con la tarjeta virtual por cobrar no se guarda sin decir si fue ella; «Sí», la
paga y la marca (HR-507b); «No», es dinero del huésped, como el efectivo; uno guardado sin respuesta se pregunta en la ficha
y, hasta contestarlo, no cuenta ni marca nada y la salida espera.
(4) Con tarjeta virtual, la misma cifra de «se le devuelve después» que la ficha en la cuenta del check-out, en la ventana
de no presentado y en la carta de cancelación (D-HR-170).
(6) HR-553b: cobrada la tarjeta, lo del huésped en Caja por devolver lo siguen diciendo la ficha, «Hoy», la salida, la ventana
y la carta, en la moneda del movimiento, hasta que recepción apunta «Ya se le devolvió» (`api.given_back`)."""

from __future__ import annotations

import itertools
import json

import frappe
from frappe.utils import flt
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	ensure_user,
	make_guest,
	make_reservation,
	make_room,
	make_room_type,
)

from kamra_uy.caja import api, saldo
from kamra_uy.caja.tests import (
	test_saldo as _saldo,  # (el módulo, no la clase: si no, se corren también sus pruebas)
)
from kamra_uy.payments.tests.fixtures import make_uy_property

PROP = "UT UY Caja Hoy"
DESK_USER = "caja-hoy-recepcion-ut@example.com"


class TestCajaHoy(AuditTestCase):
	properties = (PROP, _saldo.PROP)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)  # en USD
		self.rt = make_room_type(PROP, "UYH", base_price=1000)
		ensure_user(DESK_USER, ["Front Desk"])
		self.n = 0

	# --- montaje ------------------------------------------------------------------------------------------------

	def stay(self, status="Confirmed", collect="Hotel", channel="Booking.com", group: str | None = None):
		self.n += 1
		guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number=f"3015{self.n:03d}")
		return make_reservation(PROP, self.rt, d(0), d(2), status=status, room=make_room(PROP, self.rt, f"H{self.n:02d}"),
		                        guest=guest, channel=channel, ota_collect=collect)

	def move(self, res, amount, method="Efectivo", currency="USD", card: str | None = None):
		frappe.set_user(DESK_USER)
		try:
			return api.save_movement(json.dumps({"reservation": res.name, "amount": f"{amount:.2f}", "currency": currency,
			                                     "payment_method": method, "resident": "No",
			                                     **({"virtual_card": card} if card else {})}))
		finally:
			frappe.set_user("Administrator")

	def told(self, res) -> tuple:
		"""(estado, por cobrar, a devolver después) de la ficha, y lo que «Hoy» dice de ella (None si no sale)."""
		from kamra import api as kamra_api
		from kamra import channel_payments

		col = kamra_api.reservation_detail(res.name).get("collection") or {}
		row = next((r for r in channel_payments.to_collect(res.property)["rows"] if r["name"] == res.name), None)
		return col.get("state"), col.get("due"), col.get("guest_refund"), row and (row["state"], row["amount"])

	# --- (1) suelta, el hotel cobra -----------------------------------------------------------------------------

	def test_paid_in_caja_before_arrival_or_in_house_is_not_asked_again(self):
		for status, hoy in (("Confirmed", "now"), ("Checked In", "in_house")):
			with self.subTest(status):
				paid, control = self.stay(status), self.stay(status)
				owed = self.told(control)[1]
				self.assertGreater(owed, 0)
				self.assertEqual(self.told(control), ("to_collect", owed, 0.0, (hoy, owed)))
				self.move(paid, owed * 0.25)  # suelta: salda todo sin mirar el importe (D-HR-153)
				self.assertEqual(self.told(paid), ("collected", 0.0, 0.0, None))

	# --- (2) tarjeta virtual ------------------------------------------------------------------------------------

	def test_guest_cash_with_a_virtual_card_asks_the_card_whole_and_gives_back_the_rest_after(self):
		for status in ("Confirmed", "Checked In"):
			with self.subTest(status):
				res = self.stay(status, collect="Virtual card", channel="Expedia")
				from kamra.channel_payments import card_due

				card = card_due(res.name)
				own = round(flt(res.amount_after_tax) - card, 2)  # lo suyo: el IVA del check-in de la alojada
				self.move(res, 1000)
				state, due, back, row = self.told(res)
				self.assertEqual((state, due, row[1]), ("to_collect", card, card))
				self.assertEqual(back, round(1000 - own, 2))

	def test_guest_cash_never_marks_the_virtual_card_at_check_out(self):
		"""El 🟠 de HR-537d por Caja Mayor: el efectivo pagaba (y marcaba) la tarjeta, que no se cobraba nunca."""
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
		helper.n = 0
		make_uy_property(_saldo.PROP)
		helper.rt = make_room_type(_saldo.PROP, "UYS")
		for method in ("Efectivo", "Transferencia"):
			with self.subTest(method):
				res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "0", f"HC{method[:2]}")
				body = {"reservation": res.name, "amount": "250.00", "currency": "USD", "payment_method": method,
				        "resident": "No"}
				frappe.set_user(DESK_USER)
				try:
					api.save_movement(json.dumps(body))
					post_remaining_nights(res)
					saldo.settle_for_checkout(res.name)
				finally:
					frappe.set_user("Administrator")
				self.assertNotIn("tarjeta", [who for who, _x in _saldo.TestSaldo.paid(helper, folio)])
				self.assertEqual(card_due(res.name), 250.0)
				self.assertTrue(checkout_context(res.name)["virtual_card"])
				_state, due, back, row = self.told(res)
				self.assertEqual((due, back, row[1]), (250.0, 250.0, 250.0))

	def test_the_check_out_the_no_show_window_and_the_letter_say_what_the_page_says_goes_back(self):
		from kamra import api as kamra_api
		from kamra import night_audit
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		self.at()
		frappe.db.set_value("Property", PROP, {"no_show_charge": "First Night", "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		# la cuenta del check-out: lo pagado menos lo suyo (el IVA de la alojada), en su moneda
		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		self.move(res, 1000)
		post_remaining_nights(res)
		saldo.settle_for_checkout(res.name)
		back = self.told(res)[2]
		self.assertGreater(back, 0)
		said = [n["message"] for n in checkout_context(res.name)["notices"] if n["code"].startswith("settled_after_card")]
		self.assertEqual(len(said), 1)
		self.assertIn(saldo._money(PROP, back, "USD"), said[0])
		# la ventana de no presentado: antes de marcarla, lo que la ficha dice después
		res = self.stay(collect="Virtual card", channel="Expedia")
		self.move(res, 1000)
		pre = night_audit.no_show_preview(res.name)
		night_audit.eod_mark_no_show(res.name)
		_state, due, back, _row = self.told(frappe.get_doc("Reservation", res.name))
		self.assertEqual((due, back), (card_due(res.name), 1000.0))
		self.assertEqual((pre["paid"], pre["card_due_after"], pre["credit_after"], pre["owes_after"]), (1000.0, due, back, 0.0))
		# la carta de cancelación
		self.n += 1
		guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number=f"3015{self.n:03d}")
		res = make_reservation(PROP, self.rt, d(1), d(3), status="Confirmed", guest=guest, channel="Expedia",
		                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
		self.move(res, 1000)
		kamra_api._do_cancel(frappe.get_doc("Reservation", res.name), reason="Guest request", inside_window=True)
		res = frappe.get_doc("Reservation", res.name)
		self.assertGreater(flt(res.cancellation_fee), 0)
		back = self.told(res)[2]
		self.assertEqual(back, 1000.0)
		letter = kamra_api.cancellation_letter(res.name)["reservation"]
		self.assertEqual((letter["advance_paid"], letter["refund_due"]), (1000.0, back))

	# --- (6) HR-553b: cobrada la tarjeta, lo del huésped en Caja se sigue diciendo hasta apuntar la devolución -----

	def charge_card(self, res):
		"""La tarjeta virtual de la plataforma, cobrada entera en Kamra con su marca (lo que queda por cobrarle)."""
		from kamra import api as kamra_api
		from kamra.channel_payments import VIRTUAL_CARD_KEY, card_due
		from kamra.folio import open_folio
		from kamra.tests.audit_fixtures import guest_folio

		card = card_due(res.name)
		self.assertGreater(card, 0)
		kamra_api.add_folio_payment(guest_folio(res.name) or open_folio(res), "Card", card, reference="UT HR553b",
		                            idempotency_key=f"{VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")
		self.assertEqual(card_due(res.name), 0.0)
		return card

	def back(self, res) -> tuple:
		"""(lo que la ficha dice que se le devuelve de Caja, su guest_refund, la línea de «Hoy» de eso)."""
		from kamra import api as kamra_api
		from kamra import channel_payments

		col = kamra_api.reservation_detail(res.name).get("collection") or {}
		row = next((r for r in channel_payments.to_collect(res.property)["rows"]
		            if r["name"] == res.name and r.get("outside")), None)
		told = col.get("outside_back")
		if told:  # en la moneda del movimiento, escrita como las demás de la ficha; la misma en «Hoy»
			from kamra.localization import money_text

			self.assertEqual(told["text"], money_text(res.property, told["amount"]))
			self.assertEqual(row and row["outside"]["text"], told["text"])
		return (told and told["amount"]), col.get("guest_refund"), row and (row["state"], row["amount"])

	def given(self, res):
		frappe.set_user(DESK_USER)
		try:
			return api.given_back(api.movement_for_reservation(res.name)["movement"]["name"])
		finally:
			frappe.set_user("Administrator")

	def test_once_the_card_is_charged_the_guests_caja_money_still_goes_back_until_it_is_recorded(self):
		"""El hueco del 65A (su B 1; D-HR-170): cobrada la tarjeta, nada recordaba lo pagado en Caja por devolver."""
		from kamra import api as kamra_api
		from kamra import night_audit
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		self.at()
		frappe.db.set_value("Property", PROP, {"no_show_charge": "First Night", "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)

		def after_card(res):
			return [n["message"] for n in checkout_context(res.name)["notices"] if n["code"].startswith("settled_after_card")]

		# alojada: tarjeta cobrada DESPUÉS del efectivo; lo suyo (el IVA) lo paga el efectivo, lo demás vuelve
		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		self.move(res, 1000)
		card = self.charge_card(res)
		own = round(flt(res.amount_after_tax) - card, 2)
		back = round(1000 - own, 2)
		self.assertGreater(own, 0)
		self.assertEqual(self.back(res), (back, back, ("refund", back)))
		self.assertEqual(self.told(res)[:2], ("collected", 0.0))  # lo suyo ya está pagado en Caja: no se pide
		post_remaining_nights(res)
		saldo.settle_for_checkout(res.name)
		(said,) = after_card(res)
		self.assertIn(saldo._money(PROP, back, "USD"), said)
		self.assertIn("already", said)
		self.assertEqual(self.back(res), (back, back, ("refund", back)))
		# apuntada la devolución, nada
		self.given(res)
		self.assertEqual(self.back(res), (None, 0.0, None))
		self.assertEqual(after_card(res), [])
		with self.assertRaises(frappe.ValidationError):
			self.given(res)  # ni dos veces

		# no presentada, de una noche: la ventana, con la tarjeta ya cobrada, dice lo que vuelve
		self.n += 1
		guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number=f"3015{self.n:03d}")
		res = make_reservation(PROP, self.rt, d(0), d(1), status="Confirmed", guest=guest, channel="Expedia",
		                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
		self.move(res, 1000)
		self.charge_card(res)
		pre = night_audit.no_show_preview(res.name)
		self.assertEqual((pre["outside_back_after"], pre["credit_after"]), (1000.0, 0.0))
		night_audit.eod_mark_no_show(res.name)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual(self.back(res), (1000.0, 1000.0, ("refund", 1000.0)))
		self.given(res)
		self.assertEqual(self.back(res), (None, 0.0, None))

		# cancelada tarde, la tarjeta cobrada después: la carta dice lo mismo que la ficha
		self.n += 1
		guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number=f"3015{self.n:03d}")
		res = make_reservation(PROP, self.rt, d(1), d(3), status="Confirmed", guest=guest, channel="Expedia",
		                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
		self.move(res, 1000)
		kamra_api._do_cancel(frappe.get_doc("Reservation", res.name), reason="Guest request", inside_window=True)
		res = frappe.get_doc("Reservation", res.name)
		self.charge_card(res)
		self.assertEqual(self.back(res)[:2], (1000.0, 1000.0))
		letter = kamra_api.cancellation_letter(res.name)["reservation"]
		self.assertEqual((letter["advance_paid"], letter["refund_due"]), (1000.0, 1000.0))
		# recepción baja el monto (sin factura, lo edita: D-HR-154): lo que queda es lo que vuelve
		moved = api.movement_for_reservation(res.name)["movement"]
		frappe.set_user(DESK_USER)
		try:
			api.save_movement(json.dumps({"name": moved["name"], "reservation": res.name, "amount": "400.00",
			                              "currency": "USD", "payment_method": "Efectivo", "resident": "No"}))
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.back(res)[:2], (400.0, 400.0))
		self.given(res)
		self.assertEqual(self.back(res), (None, 0.0, None))

	# --- (5) HR-559: ¿fue la tarjeta virtual? ------------------------------------------------------------------

	def test_a_card_movement_is_asked_whether_it_was_the_virtual_card_yes_pays_it_no_is_the_guests(self):
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context
		from kamra.folio import post_remaining_nights

		def out(res):
			post_remaining_nights(res)
			frappe.set_user(DESK_USER)
			try:
				saldo.settle_for_checkout(res.name)
			finally:
				frappe.set_user("Administrator")
			return card_due(res.name), checkout_context(res.name)

		for method in ("Tarjeta", "Otro"):
			with self.subTest(method):
				# sin respuesta no se guarda
				res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
				card = card_due(res.name)
				self.assertRaisesRegex(frappe.ValidationError, "tarjeta virtual de Expedia", self.move, res, card, method)
				self.assertFalse(frappe.db.exists(saldo.DOCTYPE, {"reservation": res.name}))
				# «Sí»: es la tarjeta, la paga y la marca; la salida no la vuelve a pedir
				self.move(res, card, method, card="Sí")
				self.assertEqual(self.told(res), ("collected", 0.0, 0.0, None))
				left, ctx = out(res)
				self.assertEqual((left, ctx["virtual_card"]), (0.0, None))
				# «No»: la tarjeta del huésped, dinero suyo: la tarjeta se sigue pidiendo entera y lo demás se devuelve después
				res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
				card = card_due(res.name)
				own = round(flt(res.amount_after_tax) - card, 2)
				self.move(res, 1000, method, card="No")
				state, due, back, row = self.told(res)
				self.assertEqual((state, due, back, row[1]), ("to_collect", card, round(1000 - own, 2), card))
				left, ctx = out(res)
				self.assertEqual(left, card)
				self.assertTrue(ctx["virtual_card"])

	def test_a_card_movement_saved_without_the_answer_is_asked_on_the_booking_and_nothing_counts_till_then(self):
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context

		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		card = card_due(res.name)
		self.move(res, card, "Tarjeta", card="Sí")
		name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
		frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)  # uno de antes de HR-559
		asks = (kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask")
		self.assertEqual([(a["movement"], a["amount"]) for a in asks], [(name, card)])
		# no cuenta: se pide todo, la tarjeta entera, y lo del huésped aparte, como la salida (68-K1)
		col = kamra_api.reservation_detail(res.name)["collection"]
		self.assertEqual((col["due"], col["guest_owes"]), (card, round(flt(res.amount_after_tax) - card, 2)))
		self.assertIn("virtual_card_ask", [b["code"] for b in checkout_context(res.name)["blockers"]])
		frappe.set_user(DESK_USER)
		try:
			api.answer_virtual_card(name, 1)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(saldo.DOCTYPE, name, "virtual_card"), "Sí")
		self.assertFalse((kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask"))
		self.assertEqual(self.told(res)[:2], ("collected", 0.0))

	def test_a_virtual_card_said_not_to_go_through_then_charged_in_caja_claims_nothing_of_the_platform(self):
		"""HR-557d (revisión del 65K): marcada «La tarjeta no pasó» y DESPUÉS cobrada en Caja Mayor con «Sí», la ficha
		seguía poniendo «A reclamar a Booking.com» lo de la tarjeta, que ya se cobró, cuando la salida no deja nada a
		reclamar. No reclama nada a la plataforma: lo que queda (el extra) es del huésped, lo que le pide la salida. Y «Hoy»
		(HR-553i, revisión del 65L) la quitaba por la marca: ahora pide el extra, del hotel, con la cifra de la ficha."""
		from kamra import api as kamra_api
		from kamra import channel_payments
		from kamra.channel_payments import HOTEL, VIRTUAL_CARD, card_due, mark_card_declined
		from kamra.tests.audit_fixtures import guest_folio

		res = self.stay("Checked In", collect="Virtual card")
		card = card_due(res.name)
		self.assertGreater(card, 0)
		mark_card_declined(res.name)
		self.move(res, card, "Tarjeta", card="Sí")  # pasó, después, en el TPV de Caja
		kamra_api.add_folio_charge(guest_folio(res.name), "Laundry", "UT Minibar HR-557d", 100, gst_rate=0)
		col = kamra_api.reservation_detail(res.name)["collection"]
		self.assertIsNone(col["card_declined"])  # sin «A reclamar a Booking.com»
		self.assertNotEqual((col["state"], col["collector"]), ("to_collect", VIRTUAL_CARD))
		self.assertEqual(col["guest_owes"], 0.0)
		row = next((r for r in channel_payments.to_collect(res.property)["rows"] if r["name"] == res.name), None)
		self.assertEqual(row and (row["state"], row["amount"], row["collector"]), ("in_house", col["due"], HOTEL))  # «Hoy»
		self.assertEqual(col["due"], self.leaves(res))  # lo del huésped: lo que le pide la salida

	def test_a_virtual_card_charged_in_caja_cannot_be_said_not_to_go_through(self):
		"""HR-553i (revisión del 65L): al revés que la anterior, primero cobrada en Caja Mayor con «Sí» y después marcada «La
		tarjeta no pasó»: se dejaba marcar y el registro apuntaba la tarjeta entera «a reclamar a Booking.com», cuando ni la
		ficha ni la salida reclaman nada. Ya no deja: no le queda tarjeta por cobrar."""
		from kamra.channel_payments import CARD_DECLINED_ON, card_due, mark_card_declined

		res = self.stay("Checked In", collect="Virtual card")
		card = card_due(res.name)
		self.assertGreater(card, 0)
		self.move(res, card, "Tarjeta", card="Sí")
		self.assertRaisesRegex(frappe.ValidationError, "no virtual card left to charge", mark_card_declined, res.name)
		self.assertIsNone(frappe.db.get_value("Reservation", res.name, CARD_DECLINED_ON))
		self.assertFalse(frappe.get_all("Agent Action Log", filters={"reference_name": res.name,
		                                                             "action_type": "virtual_card_declined"}))

	def test_a_virtual_card_charged_in_caja_cannot_be_said_not_to_go_through_on_a_no_show_or_a_cancel(self):
		"""HR-553j (revisión del 65N): lo mismo que la anterior en una no presentada o cancelada tarde. Si el huésped ya pagó
		con dinero suyo, el «Sí» no salda nada en la cuenta (la tarjeta primero, entera: D-HR-170) y sigue quedando tarjeta
		por cobrar; `card_paid_outside` no mira las terminadas, así que se dejaba marcar «La tarjeta no pasó» y el registro
		apuntaba la tarjeta «a reclamar a Expedia», ya cobrada en Caja Mayor. Ya no deja. (Desde HR-553o el «Sí» salda la tarjeta
		en la cuenta también ahí y no queda tarjeta por cobrar: aquí no la salda, para que quede la guarda del «Sí» sola,
		HR-553p.)"""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra import night_audit
		from kamra.channel_payments import CARD_DECLINED_ON, card_due, mark_card_declined

		self.at()
		frappe.db.set_value("Property", PROP, {"no_show_charge": "First Night", "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		for ended in ("no_show", "cancel"):
			with self.subTest(ended):
				self.n += 1
				guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
				                   id_type="DNI", id_number=f"3015{self.n:03d}")
				res = make_reservation(PROP, self.rt, d(0 if ended == "no_show" else 1), d(2 if ended == "no_show" else 3),
				                       status="Confirmed", guest=guest, channel="Expedia",
				                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
				kamra_api.record_advance(res.name, card_due(res.name), "Cash", reference="UT HR-553j")  # dinero suyo
				if ended == "no_show":
					night_audit.eod_mark_no_show(res.name)
				else:
					kamra_api._do_cancel(frappe.get_doc("Reservation", res.name), reason="Guest request", inside_window=True)
				with patch("kamra_uy.caja.saldo._card_over_theirs", return_value=[]):  # sin saldarla (la siguiente prueba)
					self.move(res, card_due(res.name), "Tarjeta", card="Sí")
				self.assertIn(frappe.db.get_value("Reservation", res.name, "status"), ("No Show", "Cancelled"))
				self.assertGreater(card_due(res.name), 0)  # queda tarjeta: la rechaza solo el «Sí» del movimiento
				self.assertRaisesRegex(frappe.ValidationError, "no virtual card left to charge", mark_card_declined, res.name)
				self.assertIsNone(frappe.db.get_value("Reservation", res.name, CARD_DECLINED_ON))
				self.assertFalse(frappe.get_all("Agent Action Log", filters={"reference_name": res.name,
				                                                             "action_type": "virtual_card_declined"}))

	def test_a_virtual_card_charged_in_caja_is_charged_on_a_no_show_or_a_cancel_the_guest_already_paid(self):
		"""HR-553o (L65I-A2-1, medida en dev 65i): una no presentada o cancelada tarde con tarjeta virtual cuyo cargo ya pagó
		el huésped con dinero suyo (en efectivo antes, NS5; con su tarjeta en «Cuenta» después, contestado «No», NS4), y la
		tarjeta cobrada en Caja Mayor con «Sí». El «Sí» no apuntaba nada (no quedaba nada pendiente): la ficha y «Hoy» seguían
		pidiendo la tarjeta, «Cuenta» la dejaba cobrar otra vez (pagado 500 de 250) y el dinero del huésped esperaba. Ahora la
		tarjeta queda cobrada en la ficha, «Hoy», «Pago de la reserva» y el registro, y lo suyo, a devolver ya. También con una
		seña que paga solo una parte del cargo (400 de 1.000, HR-553p): el «Sí» apuntaba la tarjeta solo hasta lo pendiente
		(600) y seguía pidiendo los otros 400 de la tarjeta, que «Cuenta» dejaba cobrar otra vez, sin nada a devolver."""
		from kamra import api as kamra_api
		from kamra import channel_payments, night_audit
		from kamra.channel_payments import VIRTUAL_CARD_KEY, card_asks, card_due
		from kamra.tests.audit_fixtures import guest_folio

		self.at()
		frappe.db.set_value("Property", PROP, {"no_show_charge": "First Night", "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		for ended in ("no_show", "cancel"):
			for theirs, part in itertools.product(("cash", "card_no"), (1, 0.4)):
				with self.subTest(ended=ended, theirs=theirs, part=part):
					self.n += 1
					guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
					                   id_type="DNI", id_number=f"3015{self.n:03d}")
					res = make_reservation(PROP, self.rt, d(0 if ended == "no_show" else 1), d(2 if ended == "no_show" else 3),
					                       status="Confirmed", guest=guest, channel="Expedia",
					                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
					paid = round(card_due(res.name) * part, 2) if theirs == "cash" else 0.0
					if paid:  # NS5: «Registrar pago» en efectivo, antes
						kamra_api.record_advance(res.name, paid, "Cash", reference="UT HR-553o")
					if ended == "no_show":
						night_audit.eod_mark_no_show(res.name)
					else:
						kamra_api._do_cancel(frappe.get_doc("Reservation", res.name), reason="Guest request", inside_window=True)
					folio = guest_folio(res.name)
					card = card_due(res.name)
					self.assertGreater(card, 0)
					if not paid:  # NS4: su tarjeta en «Cuenta», después: se pregunta de quién era
						paid = round(card * part, 2)
						kamra_api.add_folio_payment(folio, "Card", paid, reference="UT HR-553o")
						self.assertTrue(card_asks(frappe.get_doc("Reservation", res.name)))
					if part < 1:  # la seña: solo una parte del cargo, queda algo pendiente
						self.assertGreater(flt(frappe.db.get_value("Folio", folio, "balance")), 0)
					self.move(res, card, "Tarjeta", card="Sí")
					for a in card_asks(frappe.get_doc("Reservation", res.name)):
						channel_payments.answer_card_payment(a["payment"], 0)  # «No»: era la suya
					res = frappe.get_doc("Reservation", res.name)
					self.assertEqual(card_due(res.name), 0.0)
					detail = kamra_api.reservation_detail(res.name)
					col, dep = detail["collection"] or {}, detail["deposit"] or {}
					self.assertEqual((col.get("state"), flt(col.get("refund"))), ("refund_due", paid))  # la ficha: lo suyo, ya
					self.assertEqual((flt(dep.get("due")), flt(dep.get("card_due"))), (0.0, 0.0))  # «Pago de la reserva»
					row = next((r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == res.name), None)
					self.assertEqual(row and (row["state"], row["amount"]), ("refund", paid))  # «Hoy»
					self.assertRaisesRegex(frappe.ValidationError, "nothing left to charge to the virtual card",
					                       kamra_api.add_folio_payment, folio, "Card", 1, reference="UT HR-553o",
					                       idempotency_key=f"{VIRTUAL_CARD_KEY}ut:{res.name}")  # «Cuenta»
					self.assertTrue(frappe.get_all("Agent Action Log", filters={  # el registro
						"reference_name": folio, "action_type": "payment_received", "rationale": ("like", "%Caja Mayor%")}))

	# --- (3) grupo ----------------------------------------------------------------------------------------------

	def test_in_a_group_the_movement_counts_up_to_its_amount(self):
		from kamra import api as kamra_api

		stays = [self.stay() for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2),
		                        "master_reservation": stays[0].name, "master_pays": "Room only"}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		kamra_api.group_master_folio(group)
		whole = self.told(stays[0])[1]
		self.assertEqual(whole, 4000.0)
		self.move(stays[0], 2500)
		self.assertEqual(self.told(stays[0]), ("to_collect", 1500.0, 0.0, ("now", 1500.0)))
		frappe.db.set_value(saldo.DOCTYPE, {"reservation": stays[0].name}, "amount", 3999.5)  # dentro del dólar
		self.assertEqual(self.told(stays[0]), ("collected", 0.0, 0.0, None))

	# --- (7) la revisión del 65 («sube: no»): lo que pidió arreglar --------------------------------------------

	def test_gone_with_its_card_declined_the_page_asks_the_card_whole_and_says_what_goes_back(self):
		"""🟠 1: alojada con «La tarjeta no pasó» y efectivo en Caja, ya fuera: la ficha pedía a la plataforma la tarjeta
		menos lo del huésped (1.200 de 2.000) y no decía lo que se le devuelve. Ahora, como la salida: la tarjeta entera y,
		aparte, lo pagado menos lo suyo."""
		from kamra import api as kamra_api
		from kamra import channel_payments as cp
		from kamra.folio import post_remaining_nights
		from kamra.tests.audit_fixtures import guest_folio

		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		card = cp.card_due(res.name)
		cp.mark_card_declined(res.name)
		self.move(res, 1000)
		post_remaining_nights(res)
		frappe.set_user(DESK_USER)
		try:
			saldo.settle_for_checkout(res.name)
		finally:
			frappe.set_user("Administrator")
		own = round(flt(frappe.db.get_value("Folio", guest_folio(res.name), "grand_total")) - card, 2)
		self.assertGreater(own, 0)
		kamra_api.check_out(res.name)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual(res.status, "Checked Out")
		col = kamra_api.reservation_detail(res.name)["collection"]
		self.assertEqual((col["state"], col["collector"], col["due"], col["guest_refund"]),
		                 ("to_collect", "Virtual card", card, round(1000 - own, 2)))
		self.assertTrue(col["card_declined"])
		self.assertIsNone(self.told(res)[3])  # a reclamar a la plataforma: no está en «Hoy»

	def test_an_old_card_movement_without_the_answer_is_asked_on_a_no_show_and_a_late_cancel(self):
		"""🟠 2: un «Tarjeta» u «Otro» de antes de HR-559 sin respuesta, en una no presentada o cancelada tarde: nada lo
		preguntaba y todo esperaba la respuesta. Se pregunta mientras la tarjeta tenga algo por cobrar, como `outside_asks`."""
		from kamra import api as kamra_api
		from kamra import night_audit
		from kamra.channel_payments import card_due, outside_asks

		self.at()
		frappe.db.set_value("Property", PROP, {"no_show_charge": "First Night", "cancellation_fee": "First Night"})
		frappe.clear_document_cache("Property", PROP)
		for ended in ("no_show", "cancel"):
			with self.subTest(ended):
				self.n += 1
				guest = make_guest(f"UT Caja Hoy {self.n}", residence_country="Argentina", uy_document_country="Argentina",
				                   id_type="DNI", id_number=f"3015{self.n:03d}")
				res = make_reservation(PROP, self.rt, d(0 if ended == "no_show" else 1), d(2 if ended == "no_show" else 3),
				                       status="Confirmed", guest=guest, channel="Expedia",
				                       room=make_room(PROP, self.rt, f"H{self.n:02d}"), ota_collect="Virtual card")
				self.move(res, 300, "Tarjeta", card="No")
				name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
				frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)  # uno de antes de HR-559
				if ended == "no_show":
					night_audit.eod_mark_no_show(res.name)
				else:
					kamra_api._do_cancel(frappe.get_doc("Reservation", res.name), reason="Guest request", inside_window=True)
				res = frappe.get_doc("Reservation", res.name)
				self.assertGreater(card_due(res.name), 0)
				self.assertEqual([a["movement"] for a in outside_asks(res)], [name])
				asks = (kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask") or []
				self.assertEqual([a["movement"] for a in asks], [name])

	def test_today_and_the_page_never_ask_the_bcu_a_rate_not_stored(self):
		"""🟠 3: «Hoy» y la ficha preguntaban al BCU por cada fecha sin la cotización guardada (≈ 5 s con el BCU caído, cada
		5 min). Ahora solo lo guardado: sin él, el movimiento no cuenta (se pide la tarjeta entera y lo suyo) y la cotización se
		pide al fondo; guardada, cuenta. Desde HR-553n, «Pago» (en la misma ficha) sí la pide, como la salida: una vez, y
		con el BCU caído el fallo queda guardado 5 min y la siguiente mirada no pregunta."""
		from unittest.mock import patch

		from kamra import channel_payments
		from kamra.channel_payments import card_due

		from kamra_uy.fiscal import fx
		from kamra_uy.pure import bcu

		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		card = card_due(res.name)
		own = round(flt(res.amount_after_tax) - card, 2)
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			self.move(res, 40000, currency="UYU")  # 1.000 dólares a 40
		m = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name}, ["collection_date", "movement_date"], as_dict=True)
		day = frappe.utils.getdate(m.collection_date or m.movement_date)
		key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{day.isoformat()}"
		frappe.cache.delete_value([key, f"{key}:miss"])
		asked = []
		try:
			with patch("kamra_uy.localization.uruguay.bcu_quotes", side_effect=ConnectionError("UT: el BCU caído")) as bcu_down, \
					patch("kamra_uy.fiscal.fx.fetch_later", side_effect=lambda *a: asked.append(a)):
				channel_payments.to_collect(res.property)  # «Hoy» solo, antes que la ficha: si preguntara, aquí se ve
				bcu_down.assert_not_called()
				state, due, back, row = self.told(res)
				self.assertEqual(bcu_down.call_count, 1)  # «Pago» (HR-553n); ni «Hoy» ni el aviso de la ficha
				self.told(res)
				self.assertEqual(bcu_down.call_count, 1)  # el fallo, guardado: nadie espera otra vez
		finally:
			frappe.cache.delete_value([key, f"{key}:miss"])
		self.assertEqual((state, due, back, row[1]), ("to_collect", card, 0.0, card))  # lo del huésped, aparte (68-K1)
		self.assertIn((PROP, "USD", str(day)), asked)
		frappe.cache.set_value(key, ["40", str(frappe.utils.add_days(day, -1))], expires_in_sec=60)
		try:
			with patch("kamra_uy.localization.uruguay.bcu_quotes") as bcu_net:
				state, due, back, row = self.told(res)
			bcu_net.assert_not_called()
		finally:
			frappe.cache.delete_value(key)
		self.assertEqual((state, due, back, row[1]), ("to_collect", card, round(1000 - own, 2), card))

	def test_in_a_group_the_page_and_today_settle_its_own_bill_whole_as_the_check_out(self):
		"""🟠 4 (B del hub): en un grupo, la ficha y «Hoy» contaban el movimiento hasta su importe también para su propia
		cuenta, y la salida (HR-510) la salda entera. Ahora lo mismo que la salida: su cuenta entera, sin mirar el importe;
		a las demás, solo lo que sobre."""
		stays = [self.stay() for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy suelto",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		whole = self.told(stays[0])[1]
		self.assertEqual(whole, 2000.0)
		self.move(stays[0], 1500)  # menos que su cuenta: la salda entera, y a la otra no le llega nada
		self.assertEqual(self.told(stays[0]), ("collected", 0.0, 0.0, None))
		self.assertEqual(self.told(stays[1])[1], 2000.0)
		frappe.db.set_value(saldo.DOCTYPE, {"reservation": stays[0].name}, "amount", 2500)  # lo que sobra, a la otra
		self.assertEqual(self.told(stays[0]), ("collected", 0.0, 0.0, None))
		self.assertEqual(self.told(stays[1]), ("to_collect", 1500.0, 0.0, ("now", 1500.0)))
		# como la salida: alojada, su cuenta la salda el movimiento entera
		from kamra.folio import post_remaining_nights
		from kamra.tests.audit_fixtures import guest_folio

		frappe.db.set_value(saldo.DOCTYPE, {"reservation": stays[0].name}, "amount", 1500)
		stays[0].db_set("status", "Checked In", update_modified=False)
		self.assertEqual(self.told(stays[0])[:2], ("collected", 0.0))
		post_remaining_nights(frappe.get_doc("Reservation", stays[0].name))
		frappe.set_user(DESK_USER)
		try:
			saldo.settle_for_checkout(stays[0].name)
		finally:
			frappe.set_user("Administrator")
		self.assertLessEqual(flt(frappe.db.get_value("Folio", guest_folio(stays[0].name), "balance")), 0.01)

	def test_in_a_group_a_virtual_card_charged_in_caja_is_paid_everywhere_as_the_check_out(self):
		"""HR-553i (revisión del 65L, del 65I): en un grupo, la habitación con tarjeta virtual cobrada en Caja con «Sí» no
		contaba como pagada: la ficha, «Pago de la reserva» y «Hoy» seguían pidiendo la tarjeta, «Cuenta» dejaba cobrarla otra
		vez y su movimiento se repartía entero a la otra habitación, mientras la salida la saldaba (`card_only`). Ahora como
		suelta: la tarjeta y la estancia pagadas, el extra del huésped, con la misma cifra en todas; a la otra, nada."""
		from kamra import api as kamra_api
		from kamra import channel_payments
		from kamra.channel_payments import HOTEL, VIRTUAL_CARD, VIRTUAL_CARD_KEY, card_due
		from kamra.tests.audit_fixtures import guest_folio

		stays = [self.stay("Checked In", collect="Virtual card"), self.stay("Checked In")]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy tarjeta",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		res, mate = stays
		other = self.told(mate)[1]
		self.assertGreater(other, 0)
		card = card_due(res.name)
		self.assertGreater(card, 0)
		self.move(res, card, "Tarjeta", card="Sí")
		folio = guest_folio(res.name)
		before = flt(frappe.db.get_value("Folio", folio, "balance"))
		kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553i", 100, gst_rate=0)
		extra = round(flt(frappe.db.get_value("Folio", folio, "balance")) - before, 2)
		self.assertGreater(extra, 0)
		detail = kamra_api.reservation_detail(res.name)
		col, dep = detail["collection"] or {}, detail["deposit"]
		self.assertEqual(detail["money"]["due"], extra)  # «Facturación»
		self.assertEqual((col.get("state"), col.get("collector"), col.get("due")), ("to_collect", HOTEL, extra))
		# «Pago de la reserva» (el adelanto de la estancia, sin los extras): pagado, la tarjeta incluida
		self.assertEqual((flt(dep["due"]), flt(dep.get("card_due")), (dep.get("outside") or {}).get("card")), (0.0, 0.0, True))
		row = next((r for r in channel_payments.to_collect(PROP)["rows"] if r["name"] == res.name), None)
		self.assertEqual(row and (row["amount"], row["collector"]), (extra, HOTEL))  # «Hoy»
		self.assertNotEqual(row and row["collector"], VIRTUAL_CARD)
		self.assertRaisesRegex(frappe.ValidationError, "nothing left to charge to the virtual card",
		                       kamra_api.add_folio_payment, folio, "Card", card, reference="UT HR-553i",
		                       idempotency_key=f"{VIRTUAL_CARD_KEY}ut:{res.name}")  # «Cuenta»
		self.assertEqual(self.told(mate)[1], other)  # el movimiento era la tarjeta: a la otra no le paga nada
		self.assertEqual(self.leaves(res), extra)  # la salida: el extra, al huésped
		self.assertEqual(card_due(res.name), 0.0)

	def given_back_card(self):
		"""Alojada con tarjeta virtual, 1.000 en efectivo en Caja y la tarjeta cobrada: (la reserva, lo que se le devuelve)."""
		res = self.stay("Checked In", collect="Virtual card", channel="Expedia")
		self.move(res, 1000)
		card = self.charge_card(res)
		return res, round(1000 - (flt(res.amount_after_tax) - card), 2)

	def test_two_given_back_at_once_record_it_once(self):
		"""🟡 5: dos «Ya se le devolvió» a la vez: la segunda leía la ficha de antes del cerrojo y lo apuntaba dos veces,
		por encima del monto. Ahora apunta lo que vio la ficha sobre lo de antes que ella vio: la segunda, nada."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra import channel_payments, reservation_state

		res, back = self.given_back_card()
		name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
		seen = channel_payments.collection(res, kamra_api._stay_balance(res.name))
		got = reservation_state.paid_outside_bills_of([res.name])
		self.assertEqual(seen["outside_back"]["amount"], back)
		self.given(res)
		self.assertEqual(flt(frappe.db.get_value(saldo.DOCTYPE, name, "given_back")), back)
		# la otra pulsación, con lo que leyó antes de que la primera soltara el cerrojo
		with patch.object(channel_payments, "collection", return_value=seen), \
				patch.object(reservation_state, "paid_outside_bills_of", return_value=got):
			with self.assertRaises(frappe.ValidationError):
				self.given(res)
		self.assertEqual(flt(frappe.db.get_value(saldo.DOCTYPE, name, "given_back")), back)

	def test_the_movements_credit_note_counts_as_given_back(self):
		"""9 (dinero): la nota de crédito del movimiento no apagaba «se le devuelven»: devuelto por esa vía por el
		administrador, se podía devolver otra vez. Cuenta como devuelto, sin sumarse a «Ya se le devolvió» (la misma
		devolución) y sin contar lo que el monto ya bajó."""
		res, back = self.given_back_card()
		name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
		invoiced = {"invoice_amount": 1000, "invoice_currency": "USD"}
		frappe.db.set_value(saldo.DOCTYPE, name, {**invoiced, "invoice_credited": 300})
		self.assertEqual(self.back(res), (round(back - 300, 2), round(back - 300, 2), ("refund", round(back - 300, 2))))
		frappe.db.set_value(saldo.DOCTYPE, name, "invoice_credited", back)  # devuelto entero con la nota
		self.assertEqual(self.back(res), (None, 0.0, None))
		with self.assertRaises(frappe.ValidationError):
			self.given(res)
		# la nota que deja el monto en lo vivo de la factura: lo que bajó ya no está en él, no se descuenta dos veces
		frappe.db.set_value(saldo.DOCTYPE, name, {"amount": 900, "invoice_credited": 100})
		self.assertEqual(self.back(res)[:2], (round(back - 100, 2), round(back - 100, 2)))
		# y con «Ya se le devolvió» encima de una nota parcial: lo mayor, no la suma
		frappe.db.set_value(saldo.DOCTYPE, name, {"amount": 1000, "invoice_credited": 300})
		self.given(res)
		self.assertEqual(flt(frappe.db.get_value(saldo.DOCTYPE, name, "given_back")), back)
		self.assertEqual(self.back(res), (None, 0.0, None))

	# --- (8) HR-553c (medida del 65, L65D-1): también «Facturación», «Pago de la reserva» y «Llegadas» ---------------

	def shows(self, res) -> dict:
		"""Lo que enseñan de `res` la ficha («Facturación»: pagado, saldo y dónde se pagó; «Pago de la reserva»: recibido,
		pendiente y si ofrece cobrar), «Hoy» («Llegadas»: pagado y saldo) y «Por cobrar» (None si no la pide)."""
		from kamra import api as kamra_api
		from kamra import channel_payments

		detail = kamra_api.reservation_detail(res.name)
		m, dep = detail["money"], detail["deposit"]
		row = next(r for r in kamra_api.front_desk_snapshot(PROP, d(0))["arrivals"] if r.name == res.name)
		col = next((r for r in channel_payments.to_collect(res.property)["rows"] if r["name"] == res.name), None)
		return {"ficha": (m["paid"], m["due"]), "fuera": m.get("outside"),
		        "pago": (dep["paid"], dep["due"], dep["can_take"]), "pago_fuera": dep.get("outside"),
		        "llegadas": (row["paid_total"], row["balance_due"]), "por_cobrar": col and col["amount"]}

	def link_asks(self, res, amount: float) -> str | None:
		"""El error al pedir un enlace de pago de `amount`, o None si el tope lo deja pasar (la pasarela, aparte)."""
		from kamra import api as kamra_api

		try:
			kamra_api.deposit_payment_link(res.name, amount=amount)
		except frappe.ValidationError as e:
			return str(e)
		return None

	def leaves(self, res) -> float:
		"""Lo que pide la salida: alojada, todas sus noches cargadas y saldada con Caja como al salir (settle_for_checkout)."""
		from kamra.folio import post_remaining_nights
		from kamra.tests.audit_fixtures import guest_folio

		frappe.db.set_value("Reservation", res.name, "status", "Checked In", update_modified=False)
		frappe.local.document_cache = {}
		doc = frappe.get_doc("Reservation", res.name)
		post_remaining_nights(doc)
		frappe.set_user(DESK_USER)
		try:
			saldo.settle_for_checkout(res.name)
		finally:
			frappe.set_user("Administrator")
		return round(flt(frappe.db.get_value("Folio", guest_folio(res.name), "balance")), 2)

	def test_leaving_before_its_day_the_dialog_asks_what_the_page_and_the_check_out_ask(self):
		"""68J (hallazgo de 68H, de antes): alojada y antes del día previsto, el diálogo de salida (`checkout_context`, el
		`keep` de `saldo.before_check_out`, HR-511) guardaba como del huésped lo que ya estaba en la cuenta y el movimiento
		salda: pagada entera en Caja con un extra cargado antes del movimiento, pedía 44 con la ficha en 0; con la tarjeta
		virtual cobrada en Caja («Sí») y un minibar de 110, pedía 135 (el minibar y los 25 del IVA del huésped) con la ficha
		en 110. Ahora el diálogo, la ficha y la salida dicen lo mismo."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra.checkout import checkout_context
		from kamra.folio import open_folio
		from kamra.tests.audit_fixtures import make_room_type
		from kamra_uy.caja.tests import test_saldo as _saldo
		from kamra_uy.payments.tests.fixtures import make_uy_property

		def asks(res) -> tuple:
			"""(lo que pide el diálogo, lo que dice la ficha, lo que pide la salida)."""
			ctx = checkout_context(res.name)
			frappe.local.document_cache = {}
			page = round(flt(kamra_api.reservation_detail(res.name)["money"]["due"]), 2)
			return round(sum(flt(c["amount"]) for c in ctx["collect"]), 2), page, self.leaves(res)

		res = self.stay("Checked In")
		kamra_api.add_folio_charge(open_folio(frappe.get_doc("Reservation", res.name)), "Misc", "UT 68J extra", 40)
		self.move(res, flt(res.amount_after_tax), "Tarjeta")
		self.assertEqual(asks(res), (0.0, 0.0, 0.0))  # pedía 44
		helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
		helper.n = 0
		make_uy_property(_saldo.PROP)
		helper.rt = make_room_type(_saldo.PROP, "UYS")
		res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "1", "68JB")
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			self.move(res, 250, "Tarjeta", card="Sí")
		kamra_api.add_folio_charge(folio, "Laundry", "UT 68J minibar", 100, gst_rate=0)
		self.assertEqual(asks(res), (110.0, 110.0, 110.0))  # pedía 135

	def test_paid_in_caja_the_page_the_deposit_and_arrivals_say_it_paid_with_the_same_figure(self):
		"""L65D-1 🟠: con todo pagado en Caja Mayor antes de llegar, la ficha decía «Pagado 0 · Saldo pendiente», «Pago de la
		reserva: No pagado» con «Registrar pago» y «Enviar enlace de pago», y «Llegadas» «Sin pagar». Ahora, en una directa
		(A2) y en una de Booking en que cobra el hotel (E1): pagada, dicho dónde, nada que cobrar ni enlace que mandar, y la
		misma cifra que «Por cobrar» y la salida."""
		for case, kw in (("A2 directa", {"collect": None, "channel": None}), ("E1 Booking, cobra el hotel", {})):
			with self.subTest(case):
				res = self.stay(**kw)
				total = round(flt(res.amount_after_tax), 2)
				before = self.shows(res)
				self.assertEqual((before["ficha"], before["llegadas"]), ((0.0, total), (0.0, total)))
				self.assertTrue(before["pago"][2])
				move = self.move(res, total)
				name = move.get("name") if isinstance(move, dict) else None
				now = self.shows(res)
				self.assertEqual(now["ficha"], (total, 0.0))
				self.assertEqual(now["llegadas"], (total, 0.0))
				self.assertIsNone(now["por_cobrar"])
				self.assertEqual(now["fuera"]["amount"], total)
				self.assertTrue(now["fuera"]["by"].startswith("Caja Mayor "))
				if name:
					self.assertEqual(now["fuera"]["by"], f"Caja Mayor {name}")
				self.assertEqual((now["pago"][1], now["pago"][2]), (0.0, False))  # ni «Registrar pago» ni enlace
				self.assertGreaterEqual(now["pago"][0], total)
				self.assertEqual(now["pago_fuera"]["amount"], total)
				self.assertIn("left to pay", self.link_asks(res, 10) or "")  # un enlace nunca pide lo pagado en Caja
				self.assertLessEqual(self.leaves(res), 0.01)  # la salida: lo mismo, nada

	def test_a_group_paid_in_caja_both_rooms_paid_or_only_the_rest_asked(self):
		"""GB: un grupo directo de dos, el movimiento en la primera. Por toda la cuenta de las dos: las dos pagadas. Por la
		suya y parte de la otra (la regla del 65E #4: su cuenta entera y a las demás lo que sobre): la otra pide solo el resto,
		en la ficha, «Pago de la reserva», el enlace y «Llegadas», lo mismo."""
		stays = [self.stay(collect=None, channel=None) for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy GB",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		each = round(flt(stays[0].amount_after_tax), 2)
		self.assertEqual([self.shows(s)["llegadas"] for s in stays], [(0.0, each)] * 2)
		self.move(stays[0], each * 2)
		for s in stays:
			now = self.shows(s)
			self.assertEqual((now["ficha"], now["llegadas"], now["pago"][1:]), ((each, 0.0), (each, 0.0), (0.0, False)))
			self.assertEqual(now["fuera"]["amount"], each)
			self.assertTrue(now["fuera"]["by"].startswith("Caja Mayor "))
		frappe.db.set_value(saldo.DOCTYPE, {"reservation": stays[0].name}, "amount", each + 500)
		first, other = self.shows(stays[0]), self.shows(stays[1])
		self.assertEqual((first["ficha"], first["llegadas"], first["pago"][2]), ((each, 0.0), (each, 0.0), False))
		rest = round(each - 500, 2)
		self.assertEqual((other["ficha"], other["llegadas"]), ((500.0, rest), (500.0, rest)))
		self.assertEqual(other["fuera"]["amount"], 500.0)
		self.assertTrue(other["pago"][2])  # lo que falta sí se ofrece
		self.assertLessEqual(other["pago"][1], rest)
		self.assertEqual(other["pago_fuera"]["amount"], 500.0)
		self.assertIn("left to pay", self.link_asks(stays[1], rest + 1) or "")  # solo el resto
		self.assertIsNone(other["por_cobrar"])

	def test_with_a_virtual_card_the_page_the_deposit_and_arrivals_are_as_before(self):
		"""Con tarjeta virtual nada cambia (D-HR-169/170): la tarjeta entera; lo del huésped, después (el aviso)."""
		res = self.stay(collect="Virtual card", channel="Expedia")
		before = self.shows(res)
		self.move(res, 1000)
		now = self.shows(res)
		self.assertEqual((now["ficha"], now["llegadas"], now["pago"]),
		                 (before["ficha"], before["llegadas"], before["pago"]))
		self.assertIsNone(now["fuera"])
		self.assertIsNone(now["pago_fuera"])

	# --- (9) HR-553d (revisión del 65F): el enlace ya mandado o de la cuenta, la tarjeta virtual cobrada en Caja, WhatsApp --

	def open_link(self, res, amount: float) -> tuple:
		"""(folio, id) de un enlace de pago abierto de `amount` en la cuenta de `res`, como lo deja la pasarela al crearlo."""
		from kamra import payments
		from kamra.folio import open_folio

		folio = frappe.get_doc("Folio", open_folio(frappe.get_doc("Reservation", res.name)))
		link_id = f"ut-caja-hoy-{res.name}"
		payments._record_open(folio, link_id, "https://pago.example/ut", amount, "USD", "Booking deposit")
		frappe.db.set_value("Folio", folio.name, {"payment_link_id": link_id, "payment_link_amount": amount},
		                    update_modified=False)
		return frappe.get_doc("Folio", folio.name), link_id

	def test_paid_in_caja_after_a_link_was_sent_the_link_charges_nothing_and_is_closed(self):
		"""🟠 de la revisión del 65F: un enlace mandado antes de pagar en Caja Mayor y abierto después cobraba otra vez, y
		desde «Cuenta» se creaba uno por lo ya pagado. Ahora la página del enlace no lo cobra («changed»), guardar el
		movimiento cierra el enlace abierto y el enlace de la cuenta no se crea por lo pagado en Caja."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra import payments

		from kamra_uy.payments import link_page

		res = self.stay(collect=None, channel=None)
		total = round(flt(res.amount_after_tax), 2)
		folio, link_id = self.open_link(res, total)
		page = link_page._Link(folio, frappe.get_doc("Reservation", res.name), link_id, int(total * 100), None, None, None)
		self.assertEqual((payments.most_a_link_may_charge(folio), page.charges_too_much(total)), (total, False))
		with patch.object(frappe, "enqueue") as queue:
			self.move(res, total)
		jobs = [c.kwargs["folio"] for c in queue.call_args_list if c.args[:1] == ("kamra.payments.close_links_over",)]
		self.assertEqual(jobs, [folio.name])
		folio = frappe.get_doc("Folio", folio.name)
		page = link_page._Link(folio, frappe.get_doc("Reservation", res.name), link_id, int(total * 100), None, None, None)
		self.assertEqual((payments.most_a_link_may_charge(folio), page.charges_too_much(total)), (0.0, True))
		self.assertTrue(page.charges_too_much(1))
		self.assertRaisesRegex(frappe.ValidationError, "left to pay", kamra_api.folio_payment_link, folio.name, 10)

		def annul(link, **kw):
			frappe.db.set_value(payments.RECORD, {"link_id": link}, "state", "Annulled")
			return {}
		with patch.object(payments, "annul_link", side_effect=annul):
			self.assertEqual(payments.close_links_over(folio.name), [link_id])
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": link_id}, "state"), "Annulled")
		self.assertEqual(link_page._gone(link_id), "annulled")  # ya no queda nada: el hotel no manda otro

	def test_paid_in_caja_in_part_a_link_asks_only_the_rest(self):
		"""Pagada en parte en Caja (un grupo, la regla del 65E #4): el enlace abierto por el total se cierra, uno por el
		resto se queda y la página cobra solo el resto."""
		from unittest.mock import patch

		from kamra import payments

		stays = [self.stay(collect=None, channel=None) for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy GB enlace",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		each = round(flt(stays[0].amount_after_tax), 2)
		folio, _ = self.open_link(stays[1], each)
		with patch.object(frappe, "enqueue") as queue:
			self.move(stays[0], each + 500)
		jobs = {c.kwargs["folio"] for c in queue.call_args_list if c.args[:1] == ("kamra.payments.close_links_over",)}
		self.assertIn(folio.name, jobs)  # el del grupo también
		rest = round(each - 500, 2)
		self.assertEqual(payments.most_a_link_may_charge(frappe.get_doc("Folio", folio.name)), rest)

	def test_a_virtual_card_charged_in_caja_is_paid_on_the_page_the_deposit_and_arrivals(self):
		"""🟠 de la revisión del 65F: la tarjeta virtual cobrada en el datáfono de Caja («Sí» a «¿Es la tarjeta virtual?»):
		«Por cobrar» y el aviso la daban cobrada, pero «Facturación» daba el saldo entero y «Pago de la reserva» ofrecía cobrar
		la tarjeta. Ahora la misma cifra en ficha, «Pago de la reserva», «Llegadas», «Por cobrar» y la salida, sin ofrecerla."""
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due

		res = self.stay(collect="Virtual card", channel="Expedia")
		total = round(flt(res.amount_after_tax), 2)
		card = card_due(res.name)
		before = self.shows(res)
		self.assertEqual(before["ficha"], (0.0, total))
		self.move(res, card, "Tarjeta", card="Sí")
		now = self.shows(res)
		self.assertEqual((now["ficha"], now["llegadas"], now["por_cobrar"]), ((total, 0.0), (total, 0.0), None))
		self.assertEqual((now["fuera"]["amount"], now["fuera"].get("card")), (total, True))
		self.assertEqual((now["pago"][1], now["pago"][2]), (0.0, False))  # ni «Registrar pago» ni la tarjeta
		dep = kamra_api.reservation_detail(res.name)["deposit"]
		self.assertEqual(flt(dep.get("card_due")), 0.0)
		self.assertIn("left to pay", self.link_asks(res, 10) or "")
		self.assertEqual(card_due(res.name), card)  # nada se marca ni se salda aquí: lo hace la salida
		self.assertLessEqual(self.leaves(res), 0.01)
		self.assertEqual(card_due(res.name), 0.0)

	def test_a_virtual_card_charged_in_caja_is_not_offered_nor_charged_again_on_the_bill(self):
		"""🟠 de la revisión del 65G: con la tarjeta virtual cobrada en Caja («Sí»), «Cuenta» abría con la tarjeta rellena por
		el importe entero (`virtual_card_due`) y el servidor dejaba cobrarla otra vez, marcada como de la tarjeta."""
		from kamra import api as kamra_api
		from kamra.channel_payments import VIRTUAL_CARD_KEY, card_due
		from kamra.tests.audit_fixtures import guest_folio

		res = self.stay(status="Checked In", collect="Virtual card", channel="Expedia")
		folio, card = guest_folio(res.name), card_due(res.name)
		self.assertEqual(flt(kamra_api.folio_invoice(folio)["stay"]["virtual_card_due"]), card)
		self.move(res, card, "Tarjeta", card="Sí")
		self.assertEqual(flt(kamra_api.folio_invoice(folio)["stay"]["virtual_card_due"]), 0.0)
		self.assertRaisesRegex(frappe.ValidationError, "nothing left to charge to the virtual card",
		                       kamra_api.add_folio_payment, folio, "Card", card, reference="UT HR-553e",
		                       idempotency_key=f"{VIRTUAL_CARD_KEY}ut:{res.name}")
		self.assertEqual(card_due(res.name), card)  # nada se marca ni se salda aquí: lo hace la salida

	def test_whatsapp_payment_request_has_the_same_cap_as_the_page_link(self):
		"""🟡 de la revisión del 65F: el pedido de pago por WhatsApp tomaba el importe sin tope de saldo ni de Caja."""
		from unittest.mock import patch

		from kamra import whatsapp

		res = self.stay(collect=None, channel=None)
		frappe.db.set_value("Guest", res.guest, "phone", "+59899000111")
		total = round(flt(res.amount_after_tax), 2)
		conn = frappe._dict(tpl_payment_request="ut_pago", meta_language="es")
		with patch.object(whatsapp, "_conn", return_value=conn), \
				patch.object(whatsapp, "send_template", return_value={"sent": False}) as sent:
			self.assertRaisesRegex(frappe.ValidationError, "left to pay", whatsapp.send_payment_request, res.name,
			                       total + 1, "en recepción")
			whatsapp.send_payment_request(res.name, total, "en recepción")
			self.move(res, total)
			self.assertRaisesRegex(frappe.ValidationError, "left to pay", whatsapp.send_payment_request, res.name, 10,
			                       "en recepción")
		self.assertEqual(sent.call_count, 1)

	# --- (10) la medida en dev del 65 (FIN-DEV-lote65f): «Pendiente de pago», el movimiento viejo sin contestar y los extras -

	def test_pending_payment_paid_in_caja_is_paid_everywhere_and_stays_pending(self):
		"""HR-553f (L65F-1 🟠): una reserva «Pendiente de pago» (como nacen las de recepción) pagada en Caja Mayor seguía
		«sin pagar» en la ficha, «Pago de la reserva» y «Llegadas», y su enlace cobraba otra vez. Ahora cuenta como pagada,
		con la misma cifra, en una suelta y en un grupo directo pagado entero en la 1.ª; no se confirma sola."""
		from kamra.folio import open_folio
		from kamra.payments import most_a_link_may_charge

		res = self.stay(status="Pending Payment", collect=None, channel=None)
		total = round(flt(res.amount_after_tax), 2)
		self.move(res, total)
		now = self.shows(res)
		self.assertEqual((now["ficha"], now["llegadas"], now["pago"][1:]), ((total, 0.0), (total, 0.0), (0.0, False)))
		self.assertIn("left to pay", self.link_asks(res, 10) or "")
		stays = [self.stay(status="Pending Payment", collect=None, channel=None) for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy GP",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		each = round(flt(stays[0].amount_after_tax), 2)
		self.move(stays[0], each * 2)
		for s in stays:
			now = self.shows(s)
			self.assertEqual((now["ficha"], now["llegadas"], now["pago"][1:]), ((each, 0.0), (each, 0.0), (0.0, False)))
		self.assertIn("left to pay", self.link_asks(stays[0], 10) or "")
		folio = frappe.get_doc("Folio", open_folio(frappe.get_doc("Reservation", stays[0].name)))
		self.assertEqual(most_a_link_may_charge(folio), 0.0)
		self.assertEqual({frappe.db.get_value("Reservation", s.name, "status") for s in [res, *stays]}, {"Pending Payment"})

	def old_move(self, res, amount: float) -> str:
		"""Un movimiento «Tarjeta» de antes de HR-559: guardado sin decir si fue la tarjeta virtual."""
		self.move(res, amount, "Tarjeta", card="No")
		name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
		frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)
		return name

	def answer(self, movement: str, card: int):
		frappe.set_user(DESK_USER)
		try:
			api.answer_virtual_card(movement, card)
		finally:
			frappe.set_user("Administrator")

	def test_an_old_unanswered_card_movement_stops_charging_the_card_and_the_check_out(self):
		"""HR-559b (L65F-3 🟠): con un movimiento viejo «Tarjeta» sin contestar, la tarjeta virtual se cobraba (marcada) y,
		cobrada, la salida ya no esperaba: si ese movimiento ERA la tarjeta, la plataforma quedaba cobrada dos veces. Ahora,
		hasta contestar, el servidor no deja cobrarla ni salir; contestar se puede siempre."""
		from kamra import api as kamra_api
		from kamra.channel_payments import VIRTUAL_CARD_KEY, card_due
		from kamra.checkout import checkout_context
		from kamra.tests.audit_fixtures import guest_folio

		def charge(res, amount):
			return kamra_api.add_folio_payment(guest_folio(res.name), "Card", amount, reference="UT HR-559b",
			                                   idempotency_key=f"{VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")

		for said in (0, 1):
			with self.subTest("No" if not said else "Sí"):
				res = self.stay("Checked In", collect="Virtual card")
				card = card_due(res.name)
				name = self.old_move(res, 100)
				self.assertRaisesRegex(frappe.ValidationError, "Answer first", charge, res, card)
				self.assertRaisesRegex(frappe.ValidationError, "Answer first", kamra_api.check_out, res.name)
				self.answer(name, said)
				if said:  # fue la tarjeta: ya cobrada
					self.assertRaisesRegex(frappe.ValidationError, "nothing left to charge", charge, res, card)
				else:
					charge(res, card)
					self.assertEqual(card_due(res.name), 0.0)
				self.assertNotIn("virtual_card_ask", [b["code"] for b in checkout_context(res.name)["blockers"]])
		# la tarjeta ya cobrada antes (datos de antes): la ficha lo sigue preguntando y la salida espera
		res = self.stay("Checked In", collect="Virtual card")
		self.charge_card(res)
		name = self.old_move(res, 100)
		asks = (kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask") or []
		self.assertEqual([a["movement"] for a in asks], [name])
		self.assertIn("virtual_card_ask", [b["code"] for b in checkout_context(res.name)["blockers"]])
		self.assertRaisesRegex(frappe.ValidationError, "Answer first", kamra_api.check_out, res.name)
		self.answer(name, 0)
		self.assertFalse((kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask"))

	def test_a_virtual_card_charged_in_caja_never_pays_the_extras(self):
		"""HR-553g (L65F-2, D-HR-170): con la tarjeta virtual cobrada en Caja («Sí»), un extra tecleado después no se le pedía a
		nadie: la ficha daba 0, el enlace al huésped «solo quedan US$0,00» y la salida lo saldaba con el movimiento de la
		tarjeta. Ahora el movimiento de la tarjeta salda solo lo de la tarjeta: el extra lo debe el huésped, en la ficha, el
		enlace y la salida, con la misma cifra."""
		from kamra import api as kamra_api
		from kamra.api import _left_for_a_link
		from kamra.channel_payments import card_due
		from kamra.payments import most_a_link_may_charge
		from kamra.tests.audit_fixtures import guest_folio

		res = self.stay("Checked In", collect="Virtual card")
		self.move(res, 10, "Tarjeta", card="Sí")
		own = kamra_api.reservation_detail(res.name)["money"]["due"]  # sin el extra: nada (la estancia, pagada)
		self.assertEqual(own, 0.0)
		folio = guest_folio(res.name)
		before = flt(frappe.db.get_value("Folio", folio, "balance"))
		kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553g", 100, gst_rate=0)
		extra = round(flt(frappe.db.get_value("Folio", folio, "balance")) - before, 2)
		self.assertGreater(extra, 0)
		guest = round(own + extra, 2)
		self.assertEqual(kamra_api.reservation_detail(res.name)["money"]["due"], guest)
		self.assertEqual(_left_for_a_link(frappe.get_doc("Reservation", res.name)), guest)
		self.assertEqual(most_a_link_may_charge(frappe.get_doc("Folio", folio)), guest)
		self.assertNotIn("left to pay", self.link_asks(res, extra) or "")
		self.assertEqual(self.leaves(res), guest)  # la salida se lo pide al huésped
		self.assertEqual(card_due(res.name), 0.0)  # y la tarjeta, saldada con el movimiento

	def test_an_unanswered_card_movement_without_its_rate_is_asked_all_the_same_and_stops_the_check_out(self):
		"""HR-553i (revisión del 65L, la sugerencia del FIN-65L): un movimiento «Tarjeta» en pesos sin contestar si fue la
		tarjeta virtual, sin la cotización del BCU guardada (el BCU caído), no se preguntaba en la ficha y la salida no frenaba:
		no salda nada (HR-553h), así que pedía al huésped la tarjeta entera y todo lo demás. Ahora se pregunta igual (sin la
		cifra en dólares: su importe en pesos) y la salida espera la respuesta."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra.channel_payments import outside_asks
		from kamra.checkout import checkout_context

		from kamra_uy.fiscal import fx
		from kamra_uy.pure import bcu

		res = self.stay("Checked In", collect="Virtual card")
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			self.move(res, 40000, "Tarjeta", currency="UYU", card="No")
		name = frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})
		frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)  # de antes de HR-559: sin la respuesta
		m = frappe.db.get_value(saldo.DOCTYPE, name, ["collection_date", "movement_date"], as_dict=True)
		key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{frappe.utils.getdate(m.collection_date or m.movement_date)}"
		frappe.cache.delete_value([key, f"{key}:miss"])
		down = fx.FxPendingError("UT HR-553i: el BCU no contesta")
		with patch("kamra_uy.fiscal.fx._lookup", side_effect=AssertionError("«Hoy» o la ficha preguntaron al BCU")), \
				patch("kamra_uy.fiscal.fx.fetch_later"), patch("kamra_uy.fiscal.fx.quote", side_effect=down):
			asks = (kamra_api.reservation_detail(res.name).get("collection") or {}).get("ask") or []
			self.assertEqual([(a["movement"], a["amount"]) for a in asks], [(name, None)])
			self.assertIn("40", asks[0]["text"])  # su importe, en pesos
			self.assertEqual([a["movement"] for a in outside_asks(res)], [name])
			self.assertIn("virtual_card_ask", [b["code"] for b in checkout_context(res.name)["blockers"]])
			self.assertRaisesRegex(frappe.ValidationError, "Answer first", kamra_api.check_out, res.name)

	def test_an_unanswered_card_movement_settles_nothing_so_yes_still_asks_the_extras(self):
		"""HR-553h (revisión del 65I): con el movimiento «Tarjeta» sin contestar, abrir la salida (`settle_for_checkout`) lo
		saldaba como dinero del huésped, extras incluidos; el «Sí» de después solo apuntaba la tarjeta y el minibar quedaba
		pagado por ella, sin pedírselo a nadie. Al desplegar, todo movimiento viejo llega así. Ahora, sin contestar, no
		salda nada; con «Sí», la salida pide el extra al huésped; con «No», la tarjeta entera, como antes."""
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.tests.audit_fixtures import guest_folio

		for said in (1, 0):
			with self.subTest("Sí" if said else "No"):
				res = self.stay("Checked In", collect="Virtual card")
				card = card_due(res.name)
				name = self.old_move(res, card)
				folio = guest_folio(res.name)
				before = flt(frappe.db.get_value("Folio", folio, "balance"))
				kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553h", 100, gst_rate=0)
				extra = round(flt(frappe.db.get_value("Folio", folio, "balance")) - before, 2)
				self.assertGreater(extra, 0)
				whole = self.leaves(res)  # la salida, abierta antes de contestar: nada saldado
				self.assertGreater(whole, card + extra - 0.01)
				self.assertEqual(card_due(res.name), card)
				self.answer(name, said)
				if said:  # fue la tarjeta: la salda, y el extra se le pide al huésped
					self.assertEqual(self.leaves(res), extra)
					self.assertEqual(card_due(res.name), 0.0)
				else:  # dinero del huésped: salda lo demás y la tarjeta se sigue pidiendo entera
					self.assertEqual(self.leaves(res), card)
					self.assertEqual(card_due(res.name), card)

	def test_a_virtual_card_charged_in_caja_with_the_documents_tax_asks_the_extras_once_and_leaves(self):
		"""HR-553k (medida del 65, L65H-1): tarjeta virtual cobrada en Caja con «Sí» (250), el IVA del documento del huésped
		(25) y un minibar (110 con su IVA). La ficha, «Hoy» y la salida pedían el minibar (el movimiento salda tarjeta + IVA), pero cobrado
		eso, `check_out` daba 417 «aún se deben US$25,00»: lo tecleado que se le pedía al huésped no restaba lo que él ya había
		pagado, y el IVA quedaba sin saldar. Pasaba con la salida antes de tiempo (la tarjeta, sin noches publicadas, pagaba el
		minibar) y con el extra pagado antes, también el día de la salida. Ahora en los tres casos la ficha dice lo mismo que la
		salida, el huésped paga el minibar una vez y la estancia sale saldada."""
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due

		helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
		helper.n = 0
		make_uy_property(_saldo.PROP)
		helper.rt = make_room_type(_saldo.PROP, "UYS")
		for case in ("antes de tiempo", "antes de tiempo, el extra pagado antes", "el día de la salida, el extra pagado antes"):
			with self.subTest(case):
				res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "1", f"QK{len(case)}")  # 250 + 25 de IVA
				self.move(res, 250, "Tarjeta", card="Sí")
				before = flt(frappe.db.get_value("Folio", folio, "balance"))
				kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553k", 100, gst_rate=0)
				extra = round(flt(frappe.db.get_value("Folio", folio, "balance")) - before, 2)  # 110, con su IVA
				self.assertEqual((kamra_api.reservation_detail(res.name)["money"]["due"], self.told(res)[1]), (extra, extra))
				first = "antes" in case.split(",")[-1]
				if first:
					kamra_api.add_folio_payment(folio, "Cash", extra, reference="UT HR-553k extra")
				if case.startswith("el día"):
					self.assertEqual(self.leaves(res), 0.0)  # las noches publicadas y saldada con Caja: no queda nada
				else:
					frappe.set_user(DESK_USER)
					try:
						saldo.settle_for_checkout(res.name)  # la salida, abierta antes de publicar las noches
					finally:
						frappe.set_user("Administrator")
				if not first:
					kamra_api.add_folio_payment(folio, "Cash", extra, reference="UT HR-553k extra")
				self.assertEqual(kamra_api.reservation_detail(res.name)["money"]["due"], 0.0)  # pagado: no pide el IVA
				frappe.set_user(DESK_USER)
				try:
					kamra_api.check_out(res.name)  # antes: 417 «aún se deben US$25,00»
				finally:
					frappe.set_user("Administrator")
				self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
				self.assertLessEqual(abs(flt(frappe.db.get_value("Folio", folio, "balance"))), 0.01)
				self.assertEqual(card_due(res.name), 0.0)
				cash = frappe.get_all("Folio Payment", filters={"parent": folio, "mode": "Cash"}, pluck="amount")
				self.assertEqual(round(sum(map(flt, cash)), 2), extra)  # el minibar, una vez; el IVA lo saldó el movimiento

	def test_guest_money_in_caja_with_a_virtual_card_pays_their_part_by_its_amount_at_any_moment(self):
		"""HR-553l (medida del 65, L65H-2; la opción B del hub): tarjeta virtual de Booking (250), el IVA del documento del
		huésped (25) y un minibar (110 con su IVA), y dinero suyo en Caja con «No» (una «Tarjeta» que no fue la virtual).
		La tarjeta se cobra ENTERA; lo suyo (135) lo paga su dinero de Caja POR SU IMPORTE y lo que sobre se le devuelve
		después de cobrar la tarjeta (D-HR-170/172). Antes, cada pantalla daba otra cifra y la salida, tres según cuándo
		saliera: con 100 en Caja, la ficha pedía solo la tarjeta (250), el enlace de «Cuenta» 135, «Pago de la reserva» 110,
		y la salida 110 y devolvía 75 (sin noches publicadas), 135 y devolvía 100 (con una) o nada (el día de la salida: el
		movimiento saldaba «sin mirar el importe»). Ahora, con 100: 35 a pagar y nada a devolver; con 200: nada a pagar y
		65 a devolver; igual en la ficha, «Hoy», «Pago de la reserva», el enlace y la salida, en los tres momentos."""
		from contextlib import nullcontext
		from unittest.mock import patch

		from frappe.utils import add_days, getdate
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context
		from kamra.folio import post_room_night
		from kamra.payments import most_a_link_may_charge

		helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
		helper.n = 0
		make_uy_property(_saldo.PROP)
		helper.rt = make_room_type(_saldo.PROP, "UYS")

		def link(res, folio) -> float | str:
			"""Lo que pide un enlace de «Cuenta» sin importe (`folio_payment_link`): sin cifra propia, lo que queda."""
			left = most_a_link_may_charge(frappe.get_doc("Folio", folio))
			try:
				return kamra_api._guest_link_amount(res.name, left, 0.0) or left
			except frappe.ValidationError:
				return "nada que pedir"

		def as_desk(f, *a):
			frappe.set_user(DESK_USER)
			try:
				return f(*a)
			finally:
				frappe.set_user("Administrator")

		def later(*_a, **_k):
			return str(add_days(getdate(), 2))

		for paid, nights, owes, back in ((100, 0, 35.0, 0.0), (100, 1, 35.0, 0.0), (100, 2, 35.0, 0.0), (200, 1, 0.0, 65.0)):
			case = f"{paid} en Caja, " + ("sin noches publicadas", "con una publicada", "el día de la salida")[nights]
			with self.subTest(case):
				res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "1", f"QL{paid}{nights}")  # 250 + 25 de IVA
				self.move(res, paid, "Tarjeta", card="No")
				kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553l", 100, gst_rate=10)  # 110
				if nights == 1:
					post_room_night(frappe.get_doc("Reservation", res.name), res.check_in_date)
				day = (patch("kamra.business_date.hotel_today", side_effect=later),
				       patch("kamra.business_date.get_business_date", side_effect=later)) if nights == 2 else ()
				with day[0] if day else nullcontext(), day[1] if day else nullcontext():
					frappe.local.document_cache = {}
					card = card_due(res.name)
					self.assertEqual(card, 250.0)
					# antes de abrir la salida: la ficha (la tarjeta y lo suyo), «Hoy» (la tarjeta primero), el pago y el enlace
					self.assertEqual(self.told(res), ("to_collect", card, back, ("in_house", card)))
					# lo suyo, aparte de la tarjeta, como la salida (68-K1)
					self.assertEqual(kamra_api.reservation_detail(res.name)["collection"]["guest_owes"], owes)
					self.assertEqual(kamra_api.reservation_detail(res.name)["deposit"]["due"], owes)
					self.assertEqual(link(res, folio), owes or "nada que pedir")
					# la salida: la tarjeta entera y lo que le falta a su dinero, nada más
					as_desk(saldo.settle_for_checkout, res.name)
					frappe.local.document_cache = {}
					asked = round(sum(flt(c["amount"]) for c in checkout_context(res.name)["collect"]), 2)
					self.assertEqual(asked, card + owes)
					kamra_api.add_folio_payment(folio, "Card", card, reference="UT HR-553l tarjeta",
					                            idempotency_key=f"virtual-card:ut553l:{res.name}")
					frappe.local.document_cache = {}
					# cobrada la tarjeta: lo suyo, o lo que se le devuelve, en la ficha, «Hoy», el pago y el enlace
					self.assertEqual(self.told(res), ("to_collect", owes, 0.0, ("in_house", owes)) if owes
					                 else ("collected", 0.0, back, ("refund", back)))
					self.assertEqual(kamra_api.reservation_detail(res.name)["deposit"]["due"], owes)
					self.assertEqual(link(res, folio), owes or "nada que pedir")
					if owes:
						kamra_api.add_folio_payment(folio, "Cash", owes, reference="UT HR-553l huésped")
					as_desk(kamra_api.check_out, res.name)
				frappe.local.document_cache = {}
				self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
				self.assertLessEqual(abs(flt(frappe.db.get_value("Folio", folio, "balance"))), 0.01)
				self.assertEqual(card_due(res.name), 0.0)
				lines = frappe.get_all("Folio Payment", filters={"parent": folio, "idempotency_key": ("like", "caja:%")},
				                       pluck="amount")
				self.assertEqual(round(sum(map(flt, lines)), 2), round(paid - back, 2))  # su dinero pagó lo suyo
				self.assertEqual(self.told(res)[2], back)  # y lo que sobra, a devolver después de la tarjeta

	# --- (12) HR-553m (revisión del 65R): la cifra de arriba de la ficha, la cotización al contestar «No» y el grupo ---------

	def card_and_minibar(self, tag: str, paid: float, currency: str = "USD") -> tuple:
		"""Tarjeta virtual de Booking (250 + 25 del IVA del documento del huésped), un minibar de 110 y `paid` del huésped
		en Caja con «Tarjeta» y «No», como en HR-553l: (la reserva, su cuenta, el movimiento)."""
		from unittest.mock import patch

		from kamra import api as kamra_api

		helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
		helper.n = 0
		make_uy_property(_saldo.PROP)
		helper.rt = make_room_type(_saldo.PROP, "UYS")
		res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "1", tag)
		with patch("kamra_uy.fiscal.fx.quote", return_value=("40", None)):
			self.move(res, paid, "Tarjeta", currency=currency, card="No")
		kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553m", 100, gst_rate=10)
		frappe.local.document_cache = {}
		return res, folio, frappe.db.get_value(saldo.DOCTYPE, {"reservation": res.name})

	def as_desk(self, f, *a):
		frappe.set_user(DESK_USER)
		try:
			return f(*a)
		finally:
			frappe.set_user("Administrator")

	def link_left(self, res, folio) -> float | str:
		"""Lo que pide un enlace de «Cuenta» sin importe: sin cifra propia, lo que queda."""
		from kamra import api as kamra_api
		from kamra.payments import most_a_link_may_charge

		left = most_a_link_may_charge(frappe.get_doc("Folio", folio))
		try:
			return kamra_api._guest_link_amount(res.name, left, 0.0) or left
		except frappe.ValidationError:
			return "nada que pedir"

	def test_the_page_s_balance_with_a_virtual_card_and_guest_money_in_caja_is_its_notice_s(self):
		"""HR-553m (revisión del 65R, 🟡 2): con tarjeta virtual y 100 del huésped en Caja con «No», arriba de la ficha
		(«Saldo pendiente») no contaba ese dinero: 385, o 135 con la tarjeta cobrada, mientras su aviso decía 285 o 35.
		Ahora las dos, 285 y 35, y dice que lo pagó en Caja Mayor."""
		from kamra import api as kamra_api

		res, folio, name = self.card_and_minibar("QM2", 100)
		for charged, due in ((False, 285.0), (True, 35.0)):
			with self.subTest("con la tarjeta cobrada" if charged else "antes de cobrar la tarjeta"):
				if charged:
					kamra_api.add_folio_payment(folio, "Card", 250, reference="UT HR-553m tarjeta",
					                            idempotency_key=f"virtual-card:ut553m:{res.name}")
					frappe.local.document_cache = {}
				detail = kamra_api.reservation_detail(res.name)
				# arriba, todo; el aviso, la tarjeta y lo del huésped aparte (68-K1)
				self.assertEqual((detail["money"]["due"], detail["collection"]["due"] + detail["collection"]["guest_owes"]),
				                 (due, due))
				self.assertEqual(detail["money"]["outside"]["amount"], 100.0)
				self.assertIn(name, detail["money"]["outside"]["by"])

	def test_guest_money_in_caja_in_pesos_with_a_virtual_card_keeps_its_rate_when_answered_no(self):
		"""HR-553m (revisión del 65R, 🟡 3): 4.000 pesos del huésped en Caja (100 dólares a 40) con «Tarjeta», contestado
		«No» en la ficha sin la cotización del BCU guardada: «Hoy», la ficha, «Pago de la reserva» y el enlace no lo
		contaban (pedían lo suyo entero, 135) y la salida, que pide la cotización, 35. Ahora contestar «No» la guarda y
		todas dicen 35 sin preguntar al BCU."""
		from datetime import timedelta
		from decimal import Decimal
		from unittest.mock import patch

		from frappe.utils import getdate
		from kamra import api as kamra_api
		from kamra.checkout import checkout_context

		from kamra_uy.fiscal import fx
		from kamra_uy.pure import bcu

		res, folio, name = self.card_and_minibar("QM3", 4000, currency="UYU")
		frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)  # sin contestar todavía
		m = frappe.db.get_value(saldo.DOCTYPE, name, ["collection_date", "movement_date"], as_dict=True)
		on = getdate(m.collection_date or m.movement_date)
		key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{on}"
		frappe.cache.delete_value([key, f"{key}:miss"])
		since, until = bcu.fiscal_window(on)
		quotes = [bcu.BcuQuote(since + timedelta(days=k), fx._code("USD"), Decimal(40), Decimal(40))
		          for k in range((until - since).days + 1)]
		bcu_up = patch("kamra_uy.localization.uruguay.bcu_quotes", return_value=quotes)
		try:
			with bcu_up:
				self.answer(name, 0)
			# guardada: nadie va a la red (el enlace y «Pago» la piden desde HR-553n, pero la encuentran)
			with patch("kamra_uy.localization.uruguay.bcu_quotes") as bcu_net, patch("kamra_uy.fiscal.fx.fetch_later"):
				frappe.local.document_cache = {}
				self.assertEqual(self.told(res), ("to_collect", 250.0, 0.0, ("in_house", 250.0)))  # 35 suyos, aparte (68-K1)
				self.assertEqual(kamra_api.reservation_detail(res.name)["deposit"]["due"], 35.0)
				self.assertEqual(self.link_left(res, folio), 35.0)
			bcu_net.assert_not_called()
			with bcu_up:
				self.as_desk(saldo.settle_for_checkout, res.name)
				frappe.local.document_cache = {}
				self.assertEqual(round(sum(flt(c["amount"]) for c in checkout_context(res.name)["collect"]), 2), 285.0)
		finally:
			frappe.cache.delete_value([key, f"{key}:miss"])

	def test_in_a_group_guest_money_with_a_virtual_card_pays_their_part_and_only_the_rest_the_group(self):
		"""HR-553m (revisión del 65R, 🟡 1; D-HR-165): en un grupo, la habitación con tarjeta virtual y dinero del huésped en
		Caja con «No» por lo suyo (el IVA de su documento y un minibar) más 50: las pantallas lo contaban dos veces, en lo
		suyo y en la bolsa del grupo: a la otra habitación le pagaban todo y al huésped se le devolvían 50 después de la
		tarjeta. Ahora paga primero lo suyo y solo el sobrante (50) va al grupo: a él no se le devuelve nada, ni en la ficha
		ni en la salida."""
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.tests.audit_fixtures import guest_folio

		stays = [self.stay("Checked In", collect="Virtual card"), self.stay("Checked In")]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Caja Hoy HR-553m",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		res, mate = stays
		other = self.told(mate)[1]
		self.assertGreater(other, 50)
		card = card_due(res.name)
		folio = guest_folio(res.name)
		kamra_api.add_folio_charge(folio, "Laundry", "UT Minibar HR-553m", 100, gst_rate=0)
		own = round(flt(kamra_api._stay_balance(res.name)["due"]) - card, 2)  # el IVA de su documento y el minibar
		self.assertGreater(own, 100)
		self.move(res, own + 50)
		frappe.local.document_cache = {}
		self.assertEqual(self.told(res), ("to_collect", card, 0.0, ("in_house", card)))
		self.assertEqual(kamra_api.reservation_detail(res.name)["money"]["due"], card)
		self.assertEqual(self.told(mate)[1], round(other - 50, 2))
		self.charge_card(res)
		frappe.local.document_cache = {}
		self.assertEqual(self.told(res)[1:3], (0.0, 0.0))
		self.assertEqual(self.told(mate)[1], round(other - 50, 2))
		said = self.as_desk(saldo.before_check_out, res.name)
		self.assertEqual([x for x in said if x.get("after_card")], [])  # la salida: nada que devolverle
		self.assertEqual(self.leaves(res), 0.0)

	def test_in_a_group_another_room_leaving_before_the_card_is_asked_what_its_page_says(self):
		"""HR-553n (revisión del 65S, 🟡 1; D-HR-165): en un grupo, la habitación con tarjeta virtual y dinero del huésped en
		Caja («No») por lo suyo más 50. Si la otra habitación salía antes de cobrar la tarjeta, a ese dinero se le restaba todo
		lo que debía la suya, con la tarjeta: la salida de la otra le pedía su cuenta entera, mientras su ficha y «Hoy» ya le
		daban 50 por pagados, y esos 50 volvían al final por `_left_over`. Ahora le pide lo mismo que sus pantallas, con la
		tarjeta cobrada antes, después o nunca, y al final no sobra nada."""
		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.checkout import checkout_context
		from kamra.tests.audit_fixtures import guest_folio

		for when in ("antes", "después", "nunca"):
			with self.subTest(f"la tarjeta, cobrada {when} de salir la otra"):
				frappe.db.savepoint("ut553n")
				try:
					stays = [self.stay("Checked In", collect="Virtual card"), self.stay("Checked In")]
					group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": f"UT HR-553n {when}",
					                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
						ignore_permissions=True).name
					for s in stays:
						frappe.db.set_value("Reservation", s.name, "group_booking", group)
					frappe.local.document_cache = {}
					res, mate = stays
					other = self.told(mate)[1]
					card = card_due(res.name)
					kamra_api.add_folio_charge(guest_folio(res.name), "Laundry", "UT Minibar HR-553n", 100, gst_rate=0)
					own = round(flt(kamra_api._stay_balance(res.name)["due"]) - card, 2)  # el IVA de su documento y el minibar
					self.move(res, own + 50)
					if when == "antes":
						self.charge_card(res)
					frappe.local.document_cache = {}
					self.assertEqual(self.told(mate)[1], round(other - 50, 2))  # su ficha
					self.assertEqual(self.leaves(mate), round(other - 50, 2))  # y su salida (antes: `other`)
					for row in checkout_context(mate.name)["collect"]:
						kamra_api.add_folio_payment(row["folio"], "Cash", row["amount"])
					frappe.db.set_value("Reservation", mate.name, "status", "Checked Out")  # pagó y salió (sin acortarla)
					if when == "después":
						self.charge_card(res)
					frappe.local.document_cache = {}
					said = self.as_desk(saldo.before_check_out, res.name)
					self.assertEqual([x for x in said if x.get("left") or x.get("after_card")], [])  # antes: devolver 50
					self.assertEqual(self.leaves(res), 0.0 if when != "nunca" else card)
				finally:
					frappe.db.rollback(save_point="ut553n")

	def test_guest_money_in_caja_in_pesos_with_a_virtual_card_keeps_its_figure_once_its_rate_is_no_longer_kept(self):
		"""HR-553n (revisión del 65S, 🟡 2): la cotización de los 4.000 pesos del huésped («No», 100 dólares a 40) solo vivía
		en la caché (7 días; 5 min si cae en un feriado; un reinicio de Redis la borra). Pasado eso, la ficha, «Pago de la
		reserva» y el enlace volvían a pedir lo suyo entero (385, 135 y 135) mientras la salida, que la pide, pedía 35. Ahora
		el enlace y «Pago» la piden como la salida, y la ficha, que se calcula después de «Pago», la encuentra: 285, 35 y 35
		desde la primera mirada. Y contestar «No» no espera al BCU más de `fx.WITHIN_S`, también con el DNS colgado (la fila
		del movimiento está bloqueada): pasado ese tope, se guarda igual."""
		import time
		from datetime import timedelta
		from decimal import Decimal
		from unittest.mock import patch

		from frappe.utils import getdate
		from kamra import api as kamra_api

		from kamra_uy.fiscal import fx
		from kamra_uy.pure import bcu

		res, folio, name = self.card_and_minibar("QM4", 4000, currency="UYU")
		m = frappe.db.get_value(saldo.DOCTYPE, name, ["collection_date", "movement_date"], as_dict=True)
		on = getdate(m.collection_date or m.movement_date)
		key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{on}"
		since, until = bcu.fiscal_window(on)
		quotes = [bcu.BcuQuote(since + timedelta(days=k), fx._code("USD"), Decimal(40), Decimal(40))
		          for k in range((until - since).days + 1)]
		try:
			frappe.db.set_value(saldo.DOCTYPE, name, "virtual_card", None)
			frappe.cache.delete_value([key, f"{key}:miss"])
			with self.subTest("contestar «No» con el BCU colgado"), patch("kamra_uy.fiscal.fx.WITHIN_S", 0.3, create=True), \
					patch("kamra_uy.localization.uruguay.bcu_quotes", side_effect=lambda *a: time.sleep(3) or quotes):
				began = time.monotonic()
				self.answer(name, 0)
				self.assertLess(time.monotonic() - began, 2.5)  # antes: lo que tardara el BCU (aquí, 3 s)
			self.assertEqual(frappe.db.get_value(saldo.DOCTYPE, name, "virtual_card"), "No")
			frappe.cache.delete_value([key, f"{key}:miss"])  # caducada, o Redis reiniciado
			with self.subTest("la cotización, ya no guardada"), \
					patch("kamra_uy.localization.uruguay.bcu_quotes", return_value=quotes), \
					patch("kamra_uy.fiscal.fx.fetch_later"):
				frappe.local.document_cache = {}
				detail = kamra_api.reservation_detail(res.name)
				frappe.cache.delete_value([key, f"{key}:miss"])
				self.assertEqual((detail["collection"]["due"], detail["deposit"]["due"], self.link_left(res, folio)),
				                 (250.0, 35.0, 35.0))  # antes: 385, 135, 135; la tarjeta, y lo suyo aparte (68-K1)
		finally:
			frappe.cache.delete_value([key, f"{key}:miss"])

	# --- (13) 68H (L67-p2-4, de antes): «Cuenta» pide lo que la ficha y la salida, sin lo ya pagado en Caja --------------

	def bill_asks(self, res) -> tuple:
		"""(lo que «Cuenta» dice que queda al check-out, el importe con que abre su enlace, si el servidor lo deja crear),
		como lo calcula FolioView: `at_checkout.due` o, sin él, el saldo; el enlace, con la tarjeta virtual por cobrar, solo
		lo del huésped (`guest_due`). Sin enlace que ofrecer, `True`."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra.folio import open_folio

		folio = open_folio(frappe.get_doc("Reservation", res.name))
		frappe.local.document_cache = {}
		data = kamra_api.folio_invoice(folio)
		at = data.get("at_checkout")
		to_pay = round(flt(at["due"]) if at else max(0.0, flt(data["folio"]["balance"])), 2)
		stay = data["stay"]
		link = min(to_pay, flt(stay["guest_due"])) if stay.get("virtual_card") and stay.get("guest_due") is not None \
			else to_pay
		if link <= 0.005:
			return to_pay, 0.0, True
		with patch("kamra.payments.create_payment_link", return_value={"url": "https://pago.example/ut"}):
			try:
				kamra_api.folio_payment_link(folio, round(link, 2))
			except frappe.ValidationError as e:
				return to_pay, round(link, 2), str(e)
		return to_pay, round(link, 2), True

	def check_out_asks(self, res) -> float:
		"""Lo que pide la salida: alojada (la de una por llegar, como si hubiera llegado), sus noches cargadas y saldada con
		Caja como al salir (`leaves`, settle_for_checkout); la tarjeta virtual por cobrar, en su cuenta."""
		return self.leaves(res)

	def caja_cases(self, status: str):
		"""(nombre, la reserva, si se mide su salida) de cada combinación: tarjeta en recepción (cobra el hotel) y tarjeta
		virtual de la plataforma cobrada en Caja («Sí») o con dinero del huésped («No»), entera o en parte. Alojadas, las de
		tarjeta virtual como las vende la plataforma (250 de la tarjeta + 25 del IVA del huésped, `sold_by`)."""
		from unittest.mock import patch

		from kamra import api as kamra_api
		from kamra.channel_payments import card_due
		from kamra.folio import open_folio

		def bill(r):
			return open_folio(frappe.get_doc("Reservation", r.name))

		res = self.stay(status)
		kamra_api.add_folio_charge(bill(res), "Misc", "UT 68H extra", 40)  # una por llegar con algo ya en su cuenta
		self.move(res, flt(res.amount_after_tax), "Tarjeta")
		yield "tarjeta en recepción, entera", res, True
		stays = [self.stay(status) for _ in range(2)]
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": f"UT 68H {status}",
		                        "status": "Confirmed", "check_in_date": d(0), "check_out_date": d(2)}).insert(
			ignore_permissions=True).name
		for s in stays:
			frappe.db.set_value("Reservation", s.name, "group_booking", group)
		frappe.local.document_cache = {}
		kamra_api.add_folio_charge(bill(stays[1]), "Misc", "UT 68H extra", 40)
		self.move(stays[0], round(flt(stays[0].amount_after_tax) + 500, 2), "Tarjeta")
		# por llegar, la salida de una sola habitación del grupo no es la del grupo: solo alojadas
		yield "tarjeta en recepción, en parte (grupo)", stays[1], status == "Checked In"
		quote = patch("kamra_uy.fiscal.fx.quote", return_value=("40", None))
		if status == "Checked In":
			helper = _saldo.TestSaldo("test_the_movement_pays_the_platform_s_card_and_check_out_asks_for_nothing")
			helper.n = 0
			make_uy_property(_saldo.PROP)
			helper.rt = make_room_type(_saldo.PROP, "UYS")
			for tag, case, amount, card, extra in (
					("HA", "tarjeta virtual cobrada en Caja, entera", 250, "Sí", 0),
					("HB", "tarjeta virtual cobrada en Caja, queda un extra", 250, "Sí", 100),
					("HC", "tarjeta virtual, el huésped paga lo suyo en Caja", 25, "No", 0),
					("HD", "tarjeta virtual, el huésped paga en Caja parte de lo suyo", 10, "No", 0),
					("HE", "tarjeta virtual, el huésped paga en Caja parte de lo suyo y un extra", 60, "No", 100)):
				res, folio = _saldo.TestSaldo.sold_by(helper, "Booking.com", "1", f"68{tag}")
				with quote:
					self.move(res, amount, "Tarjeta", card=card)
				if extra:
					kamra_api.add_folio_charge(folio, "Laundry", "UT 68H minibar", extra, gst_rate=0)
				yield case, res, True
			return
		for case, amount, card, extra in (("tarjeta virtual cobrada en Caja, entera", None, "Sí", 0),
		                                  ("tarjeta virtual cobrada en Caja, queda un extra", None, "Sí", 40),
		                                  ("tarjeta virtual, el huésped paga en Caja parte de un extra", 50, "No", 100)):
			res = self.stay(status, collect="Virtual card", channel="Expedia")
			if extra:
				kamra_api.add_folio_charge(bill(res), "Misc", "UT 68H extra", extra)
			with quote:
				self.move(res, amount or card_due(res.name), "Tarjeta", card=card)
			yield case, res, False

	def test_the_bill_asks_what_the_page_and_the_check_out_ask_after_caja(self):
		"""L67-p2-4 (68H, de antes): con la estancia pagada en Caja Mayor, «Cuenta» decía «Queda por pagar al check-out»
		todo lo de la salida y abría un enlace por eso (146,67) que el servidor rechazaba (417), mientras la ficha decía 0.
		Ahora, alojada y antes de llegar, entera y en parte, con tarjeta en recepción o la virtual: «Cuenta» pide lo que la
		ficha y la salida (por llegar, sin las noches aún en su cuenta, nunca más que la ficha), y su enlace, si lo ofrece,
		el servidor lo crea."""
		from kamra import api as kamra_api

		rows = []
		for status in ("Checked In", "Confirmed"):
			for case, res, leaves in self.caja_cases(status):
				bill, link, made = self.bill_asks(res)
				page = round(flt(kamra_api.reservation_detail(res.name)["money"]["due"]), 2)
				rows.append((status, case, bill, page, self.check_out_asks(res) if leaves else None, link, made))
		table = "\n".join(" | ".join(str(x) for x in r) for r in rows)
		for status, case, bill, page, out, _link, made in rows:
			with self.subTest(f"{status}: {case}"):
				self.assertIs(made, True, table)  # nunca propone un enlace que el servidor rechace
				self.assertLessEqual(bill, page + 0.005, table)  # ni pide más que la ficha
				if status == "Checked In":
					self.assertEqual((bill, page), (out, out), table)
				elif out is not None:
					self.assertEqual(page, out, table)
