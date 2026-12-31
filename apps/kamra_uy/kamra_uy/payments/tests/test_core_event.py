"""Los avisos firmados de core en el folio (HR-30): cobro, devolución y contracargo, una vez por aviso y por pago.

Lo corre `bench run-tests --app kamra_uy` (o `--module kamra_uy.payments.tests.test_core_event`).
"""

import json
import quopri
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra import payments as kamra_payments
from kamra.tests.audit_fixtures import ensure_user
from kamra_uy.core.client import CoreError
from kamra_uy.payments import payer, texts, webhook
from kamra_uy.payments.tests.fixtures import (
	CODE,
	FINANCE,
	OTHER,
	OTHER_CODE,
	OTHER_SECRET,
	PROP,
	CobrosCase,
	event,
	signed,
)

PAY_1 = "7a2b0c11-1111-4222-8333-555555555555"
PAY_2 = "7a2b0c11-1111-4222-8333-999999999999"


class TestCoreEvent(CobrosCase):
	def receive(self, body: dict, **sign_over) -> dict:
		raw, headers = signed(body, **sign_over)
		return webhook.receive(raw, headers)

	def stored(self, body: dict):
		return frappe.get_doc("UY Core Event", body["event_id"])

	def mails(self) -> int:
		return frappe.db.count("Email Queue", {"reference_doctype": "UY Core Event"})

	# --- cobro --------------------------------------------------------------

	def test_an_approved_payment_posts_once_with_its_mode_and_confirms_the_hold(self):
		res, folio = self.booking("Held")
		body = event("payment.approved", folio, mode="Tarjeta extranjera", card_country="AR")
		self.assertEqual(self.receive(body)["status"], "Applied")
		(row,) = self.rows(folio)
		self.assertEqual((row.mode, row.reference, row.payment_kind, row.amount),
		                 ("Tarjeta extranjera", PAY_1, "Advance", 1250.5))
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Confirmed")
		self.assertEqual(float(frappe.db.get_value("Reservation", res, "advance_paid")), 1250.5)
		stored = self.stored(body)
		self.assertEqual((stored.status, stored.event_type, stored.property, stored.folio, stored.payment_id,
		                  stored.core_property), ("Applied", "payment.approved", PROP, folio, PAY_1, CODE))

	def test_the_same_event_twice_is_a_duplicate(self):
		_, folio = self.booking()
		body = event("payment.approved", folio)
		self.receive(body)
		self.assertEqual(self.receive(body), {"duplicate": True})
		self.assertEqual(len(self.rows(folio)), 1)

	def test_two_payments_of_one_link_are_two_rows(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		self.receive(event("payment.approved", folio, payment_id=PAY_2, amount="100.00"))
		self.assertEqual(sorted(r.reference for r in self.rows(folio)), sorted([PAY_1, PAY_2]))

	def test_another_event_for_a_payment_already_posted_is_a_duplicate(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		again = event("payment.approved", folio)
		self.assertEqual(self.receive(again)["status"], "Duplicate")
		self.assertEqual(len(self.rows(folio)), 1)

	def test_without_the_card_country_it_is_a_payment_link(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio, card_country=None, mode="Payment Link"))
		self.assertEqual(self.rows(folio)[0].mode, "Payment Link")

	# --- firma y propiedad --------------------------------------------------

	def test_it_waits_behind_the_desk_before_it_reads_and_only_if_signed(self):
		"""HR-518: con recepción guardando a la vez leía la reserva antes de esperar, chocaba las tres veces y core recibía
		un 500. Lo que se asienta mientras espera (aquí, el mismo aviso) ya lo ve; y un aviso sin firma no para a nadie."""
		_, folio = self.booking()
		body, waited = event("payment.approved", folio), []

		def behind(prop):
			waited.append(prop)
			if len(waited) == 1:
				self.receive(body)

		with patch.object(webhook, "wait_turn", side_effect=behind):
			self.assertEqual(self.receive(body), {"duplicate": True})
			self.assertEqual(waited, [PROP, PROP])
			with self.assertRaises(frappe.PermissionError):
				self.receive(event("payment.approved", folio), secret="not-the-secret")
		self.assertEqual(len(waited), 2)
		self.assertEqual(len(self.rows(folio)), 1)

	def test_a_bad_signature_is_refused_and_posts_nothing(self):
		_, folio = self.booking()
		body = event("payment.approved", folio)
		with self.assertRaises(frappe.PermissionError):
			self.receive(body, secret="not-the-secret")
		self.assertEqual(self.rows(folio), [])
		self.assertFalse(frappe.db.exists("UY Core Event", body["event_id"]))

	def test_a_stale_signature_is_refused(self):
		_, folio = self.booking()
		with self.assertRaises(frappe.PermissionError):
			self.receive(event("payment.approved", folio), t=1)

	def test_another_property_cannot_post_on_this_folio(self):
		_, folio = self.booking()
		for kind in ("payment.approved", "payment.refunded", "payment.charged_back"):
			with self.subTest(kind=kind), self.assertRaises(frappe.PermissionError):
				self.receive(event(kind, folio, property=OTHER_CODE), secret=OTHER_SECRET)
		self.assertEqual(self.rows(folio), [])

	def test_an_unknown_property_is_refused(self):
		_, folio = self.booking()
		with self.assertRaises(frappe.PermissionError):
			self.receive(event("payment.approved", folio, property="HR-NADIE"))

	def test_a_changed_event_id_header_is_refused(self):
		_, folio = self.booking()
		with self.assertRaises(frappe.PermissionError):
			self.receive(event("payment.approved", folio), event_id="otro-id")

	def test_a_body_that_is_not_an_event_is_a_400(self):
		with self.assertRaises(webhook.InvalidEvent) as err:
			webhook.receive(b'{"type": "cfe.accepted"}', {})
		self.assertEqual(err.exception.http_status_code, 400)

	# --- devolución y contracargo ------------------------------------------

	def test_a_partial_refund_posts_once(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio, mode="Tarjeta local"))
		body = event("payment.refunded", folio, amount="100.00")
		self.assertEqual(self.receive(body)["status"], "Applied")
		self.assertEqual(self.receive(body), {"duplicate": True})
		again = event("payment.refunded", folio, amount="100.00", refund_id=body["refund_id"])
		self.assertEqual(self.receive(again)["status"], "Duplicate")
		refunds = [r for r in self.rows(folio) if r.payment_kind == "Refund"]
		self.assertEqual([(r.amount, r.reference, r.mode) for r in refunds],
		                 [(-100.0, f"refund:{PAY_1}:{body['refund_id']}", "Tarjeta local")])

	def test_two_equal_refunds_on_purpose_are_two_once_the_first_is_known(self):
		# HR-444: la primera se quedó sin respuesta, pero su aviso ya la apuntó: la segunda, pedida a propósito, sale
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		keys, fail, reply = [], [True], {}

		class Core:
			def __init__(self, *a, **k):
				pass

			def post(self, path, body, key):
				keys.append(key)
				if fail[0]:
					raise CoreError(None, "upstream_unavailable", "", retryable=True)
				return {"status": "pending", **reply}

		n = uuid.uuid4().hex
		self.addCleanup(frappe.cache.delete_value, f"kamra_uy_refund_unanswered:{PAY_1}:30.00")
		ask = lambda press: kamra_payments.refund_via_gateway(folio, PAY_1, 30, "x", idempotency_key=n + press)  # noqa: E731
		with patch("kamra_uy.payments.mercadopago.CoreClient", Core), \
				patch.dict(frappe.conf, {"hr_core_base_url": "http://core.example.com"}):
			for press, kind in (("a", "payment.refunded"), ("b", "payment.refund_rejected")):
				fail[0] = True
				with self.assertRaises(frappe.ValidationError):
					ask(press)
				self.receive(event(kind, folio, amount="30.00"))
			fail[0], reply["refund_id"] = False, str(uuid.uuid4())
			ask("c")
			self.assertEqual(len(set(keys)), 3)
			# el aviso de una que core sí contestó no suelta la clave de la que espera: repetirla no la dobla
			fail[0] = True
			with self.assertRaises(frappe.ValidationError):
				ask("d")
			self.receive(event("payment.refunded", folio, amount="30.00", refund_id=reply["refund_id"]))
			fail[0], reply["refund_id"] = False, str(uuid.uuid4())
			ask("e")
			self.assertEqual(keys[4], keys[3])

	def test_a_refund_not_answered_and_then_rejected_goes_out_when_the_same_press_asks_again(self):
		"""El panel guarda la clave de la que se quedó sin respuesta. Si el aviso dice que no se hizo, repetirla pide otra
		(core contestaría a la vieja lo de la primera vez, y no saldría nada); si se hizo, sigue siendo la misma."""
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		keys, fail = [], [True]

		class Core:
			def __init__(self, *a, **k):
				pass

			def post(self, path, body, key):
				keys.append(key)
				if fail[0]:
					raise CoreError(None, "upstream_unavailable", "", retryable=True)
				return {"status": "pending", "refund_id": str(uuid.uuid4())}

		self.addCleanup(frappe.cache.delete_value, f"kamra_uy_refund_unanswered:{PAY_1}:30.00")
		with patch("kamra_uy.payments.mercadopago.CoreClient", Core), \
				patch.dict(frappe.conf, {"hr_core_base_url": "http://core.example.com"}):
			for kind, distinct in (("payment.refund_rejected", 2), ("payment.refunded", 1)):
				keys.clear()
				press = uuid.uuid4().hex
				ask = lambda: kamra_payments.refund_via_gateway(folio, PAY_1, 30, "x", idempotency_key=press)  # noqa: B023, E731
				fail[0] = True
				for _again in range(2):  # sin respuesta ni aviso, repetirla es la misma
					with self.assertRaises(frappe.ValidationError):
						ask()
				self.assertEqual(len(set(keys)), 1)
				self.receive(event(kind, folio, amount="30.00"))
				fail[0] = False
				ask()
				self.assertEqual(len(set(keys)), distinct, kind)
				self.assertEqual(ask()["idempotent_replay"], 1)  # y ya contestada, no se pide más
				self.assertEqual(len(keys), 3)

	def test_a_total_refund_returns_the_whole_payment(self):
		res, folio = self.booking()
		self.receive(event("payment.approved", folio))
		self.receive(event("payment.refunded", folio, amount="1250.50"))
		self.assertAlmostEqual(kamra_payments.refunded_for_payment(frappe.get_doc("Folio", folio), PAY_1), 1250.5)
		self.assertEqual(float(frappe.db.get_value("Reservation", res, "advance_paid")), 0)

	def test_a_chargeback_after_a_partial_refund_takes_only_the_rest_and_needs_a_person(self):
		self.outbox()
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		self.receive(event("payment.refunded", folio, amount="100.00"))
		body = event("payment.charged_back", folio, amount="1250.50")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		chargeback = [r for r in self.rows(folio) if r.reference == f"chargeback:{PAY_1}"]
		self.assertEqual([r.amount for r in chargeback], [-1150.5])
		self.assertEqual(self.stored(body).status, "Needs attention")
		self.assertEqual(self.mails(), 1)

	def test_a_chargeback_of_a_payment_already_refunded_posts_nothing(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		self.receive(event("payment.refunded", folio, amount="1250.50"))
		body = event("payment.charged_back", folio, amount="1250.50")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertFalse([r for r in self.rows(folio) if r.reference.startswith("chargeback:")])

	# --- el pago que llega tarde (HR-31) ----------------------------------------

	def expired(self) -> tuple[str, str]:
		"""Una reserva web cuya retención venció: Kamra la canceló y liberó la habitación."""
		from frappe.utils import add_to_date, now_datetime

		from kamra.reservation_state import HOLD_EXPIRY_NOTE, expire_holds

		res, folio = self.booking("Pending Payment", hold_expires_on=add_to_date(now_datetime(), minutes=30))
		frappe.db.set_value("Reservation", res, "hold_expires_on", add_to_date(now_datetime(), minutes=-1))
		expire_holds()
		self.assertEqual(frappe.db.get_value("Reservation", res, ["status", "cancellation_note"]),
		                 ("Cancelled", HOLD_EXPIRY_NOTE))
		return res, folio

	def test_a_late_payment_is_posted_flagged_for_finance_and_never_reactivates_the_booking(self):
		self.outbox()
		res, folio = self.expired()
		body = event("payment.approved", folio)
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		(row,) = self.rows(folio)
		self.assertEqual((row.reference, row.amount), (PAY_1, 1250.5))
		self.assertEqual(self.stored(body).detail, "late payment: posted")
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Cancelled")
		mail = frappe.get_all("Email Queue", {"reference_doctype": "UY Core Event",
		                                      "reference_name": body["event_id"]}, pluck="name")
		self.assertEqual(len(mail), 1)
		raw = frappe.db.get_value("Email Queue", mail[0], "message")  # MIME en quoted-printable
		self.assertIn(texts.ACTION_LATE_PAYMENT, quopri.decodestring(raw.encode()).decode("utf-8", "replace"))
		self.assertEqual(self.receive(body), {"duplicate": True})
		again = event("payment.approved", folio)  # otro aviso del mismo pago
		self.assertEqual(self.receive(again)["status"], "Duplicate")
		self.assertEqual(len(self.rows(folio)), 1)
		self.assertEqual(self.mails(), 1)

	def test_a_payment_on_an_annulled_link_is_posted_and_needs_attention(self):
		# HR-429 (C1 = A, handoff §4.8): el cobro se asienta como cualquiera, el aviso queda para Finanzas
		self.outbox()
		res, folio = self.booking("Held")
		body = event("payment.approved", folio)
		frappe.get_doc({"doctype": "Payment Link Record", "link_id": body["link_id"], "folio": folio,
		                "reservation": res, "property": PROP, "amount": 1250.5, "currency": "USD",
		                "state": "Annulled"}).insert(ignore_permissions=True)
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		(row,) = self.rows(folio)
		self.assertEqual((row.reference, row.amount, row.payment_kind), (PAY_1, 1250.5, "Advance"))
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Confirmed")
		self.assertTrue(self.stored(body).detail.startswith("paid on an annulled link: posted"))
		self.assertEqual(frappe.db.get_value("Payment Link Record", {"link_id": body["link_id"]},
		                                     ["state", "late_payment"]), ("Annulled", 1))
		mail = frappe.get_all("Email Queue", {"reference_doctype": "UY Core Event",
		                                      "reference_name": body["event_id"]}, pluck="name")
		self.assertEqual(len(mail), 1)
		raw = frappe.db.get_value("Email Queue", mail[0], "message")  # MIME en quoted-printable
		self.assertIn(texts.ACTION_ANNULLED_LINK, quopri.decodestring(raw.encode()).decode("utf-8", "replace"))
		self.assertEqual(self.receive(event("payment.approved", folio))["status"], "Duplicate")

	def bells(self, folio: str) -> list[str]:
		return frappe.get_all("Kamra Notification", {"reference_name": folio, "module": "front-desk"}, pluck="subject")

	def test_a_second_payment_of_the_same_link_is_posted_and_the_desk_is_told(self):
		# HR-444 (B-2): el dinero entró dos veces; nunca «Applied» en silencio
		_, folio = self.booking("Held")
		first = event("payment.approved", folio)
		self.assertEqual(self.receive(first)["status"], "Applied")
		self.assertEqual(self.bells(folio), [])
		second = event("payment.approved", folio, payment_id="7a2b0c11-1111-4222-8333-5555555559aa",
		               already_paid_by=first["payment_id"])
		self.assertEqual(self.receive(second)["status"], "Needs attention")
		self.assertEqual(len(self.rows(folio)), 2)
		self.assertTrue(self.stored(second).detail.startswith("second payment of the same link: posted"))
		(bell,) = self.bells(folio)
		self.assertIn("pagó dos veces", bell)

	def test_a_refund_that_was_not_made_is_told_and_posts_nothing(self):
		_, folio = self.booking("Held")
		self.receive(event("payment.approved", folio))
		body = event("payment.refund_rejected", folio, amount="30.00")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(len(self.rows(folio)), 1)
		(bell,) = self.bells(folio)
		self.assertIn(texts.ACTION_REFUND_REJECTED, bell)

	# --- un enlace de pago extra cobrado dos veces (HR-525) -------------------

	def extra(self, **over) -> dict:
		body = event("payment.extra_not_refunded", None, amount="100.00", refund_id=str(uuid.uuid4()),
		             provider_payment_id="1325987001", paid_at="2031-03-12T12:00:00Z",
		             charged={"amount": "4071.04", "currency": "UYU", "exchange_rate": "40.7104"}, **over)
		del body["folio"]
		return body

	def test_an_extra_link_charged_twice_mails_finance_once_and_leaves_nothing_else(self):
		self.outbox()
		untouched = ("Folio", "Folio Payment", "Payment Link Record", "UY Cash Movement", "Kamra Notification")
		before = {doctype: frappe.db.count(doctype) for doctype in untouched}
		body = self.extra()
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.receive(body), {"duplicate": True})
		(mail,) = frappe.get_all("Email Queue", {"reference_doctype": "UY Core Event", "reference_name": body["event_id"]},
		                         pluck="name")
		raw = quopri.decodestring(frappe.db.get_value("Email Queue", mail, "message").encode()).decode("utf-8", "replace")
		for text in ("Un enlace de pago extra se pagó dos veces", "$ 4.071,04 (US$ 100)", "1325987001",
		             "devuelva ese pago desde Mercado Pago"):
			self.assertIn(text, raw)
		self.assertEqual({doctype: frappe.db.count(doctype) for doctype in untouched}, before)

	def test_an_extra_link_charged_twice_rings_the_bell_when_no_mail_can_go_out(self):
		self.outbox()
		body = self.extra()
		with patch.object(frappe, "sendmail", side_effect=frappe.OutgoingEmailError):
			self.assertEqual(self.receive(body)["status"], "Needs attention")
		(bell,) = frappe.get_all("Kamra Notification", {"property": PROP, "module": "finance"}, pluck="subject")
		self.assertIn("se cobró dos veces", bell)

	def test_a_late_payment_on_a_closed_folio_is_flagged_and_not_posted(self):
		self.outbox()
		res, folio = self.expired()
		frappe.db.set_value("Folio", folio, "status", "Closed")
		body = event("payment.approved", folio)
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.rows(folio), [])
		self.assertEqual(self.stored(body).detail, "late payment: folio closed, not posted")
		self.assertEqual(self.mails(), 1)
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Cancelled")

	def test_a_payment_on_a_no_show_is_a_late_payment_too(self):
		res, folio = self.booking("Confirmed")
		frappe.db.set_value("Reservation", res, "status", "No Show")
		body = event("payment.approved", folio)
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.stored(body).detail, "late payment: posted")
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "No Show")

	def test_a_late_payment_arrives_as_the_service_sends_it_without_a_session(self):
		# en hr-gate el aviso entra sin sesión (Guest), no como Administrator
		res, folio = self.expired()
		body = event("payment.approved", folio)
		raw, headers = signed(body)
		frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- test fixture: the receiver is called without a session
		try:
			out = webhook.receive(raw, headers)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual(out["status"], "Needs attention")
		self.assertEqual(self.stored(body).detail, "late payment: posted")
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Cancelled")

	def test_an_event_for_finance_is_kept_even_when_no_mail_can_go_out(self):
		# un sitio con alguien de Finanzas y sin cuenta de correo saliente (hr-gate): frappe.sendmail LANZA
		# OutgoingEmailError (HTTP 501), y el aviso se perdía con la transacción mientras core lo reintentaba (HR-224).
		# El aviso se guarda igual, sin correo, y el correo que no salió queda en el Error Log del aviso.
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		for name in frappe.get_all("Email Account", {"enable_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "enable_outgoing", 0)
		ensure_user(FINANCE, ["Finance"])
		_, folio = self.expired()
		body = event("payment.approved", folio)
		with patch.dict(frappe.flags, {"mute_emails": False}):  # con correos silenciados, Frappe pone una cuenta falsa
			out = self.receive(body)
		self.assertEqual(out["status"], "Needs attention")
		self.assertEqual(self.stored(body).detail, "late payment: posted")
		self.assertEqual(len(self.rows(folio)), 1)
		self.assertEqual(self.mails(), 0)
		self.assertTrue(frappe.db.exists("Error Log", {"reference_doctype": "UY Core Event",
		                                               "reference_name": body["event_id"]}))

	def test_the_late_payment_action_says_what_to_do(self):
		self.assertIn("no se puede reactivar", texts.ACTION_LATE_PAYMENT)  # HR-444: Kamra no deja
		self.assertIn("devuelve el pago desde el folio", texts.ACTION_LATE_PAYMENT)

	def test_a_refund_on_a_closed_folio_needs_attention_and_mails_finance(self):
		self.outbox()
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		frappe.db.set_value("Folio", folio, "status", "Closed")
		body = event("payment.refunded", folio, amount="100.00")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(len(self.rows(folio)), 1)
		self.assertEqual(self.stored(body).detail, "folio_closed")
		mail = frappe.get_all("Email Queue", {"reference_doctype": "UY Core Event",
		                                      "reference_name": body["event_id"]}, pluck="name")
		self.assertEqual(len(mail), 1)
		recipients = frappe.get_all("Email Queue Recipient", {"parent": mail[0]}, pluck="recipient")
		self.assertIn(FINANCE, recipients)
		message = frappe.db.get_value("Email Queue", mail[0], "message")
		self.assertIn(texts.REVIEW_SUBJECT.format(property=PROP), message)

	def test_a_payment_on_a_closed_folio_needs_attention(self):
		self.outbox()
		_, folio = self.booking()
		frappe.db.set_value("Folio", folio, "status", "Closed")
		body = event("payment.approved", folio)
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.rows(folio), [])
		self.assertEqual(self.mails(), 1)

	def test_another_currency_needs_attention(self):
		self.outbox()
		_, folio = self.booking()
		body = event("payment.approved", folio, currency="UYU")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.rows(folio), [])
		self.assertEqual(self.mails(), 1)

	def test_a_usd_link_charged_in_pesos_confirms_and_keeps_the_pesos_and_the_rate(self):
		"""D-HR-68 (HR-324), el caso de `dev`: core avisa los USD del enlace y lo que Mercado Pago cobró en UYU."""
		res, folio = self.booking("Pending Payment", hold_expires_on=add_to_date(now_datetime(), minutes=30))
		body = event("payment.approved", folio, amount="110.00",
		             charged={"amount": "4478.14", "currency": "UYU", "exchange_rate": "40.710364"})
		self.assertEqual(self.receive(body)["status"], "Applied")
		(row,) = self.rows(folio)
		self.assertEqual((row.amount, row.currency, row.fx_amount), (110.0, "UYU", 4478.14))
		self.assertAlmostEqual(row.exchange_rate * row.fx_amount, 110.0, places=2)
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Confirmed")
		self.assertEqual(float(frappe.db.get_value("Reservation", res, "advance_paid")), 110.0)
		self.assertEqual(self.stored(body).detail, "posted; charged UYU 4478.14 at 40.710364")

	def test_a_folio_that_does_not_exist_needs_attention(self):
		self.outbox()
		body = event("payment.approved", "FOLIO-NO-EXISTE")
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		stored = self.stored(body)
		self.assertFalse(stored.folio)
		self.assertEqual(stored.property, PROP)
		self.assertEqual(self.mails(), 1)

	def test_an_unexpected_error_stores_nothing(self):
		_, folio = self.booking()
		body = event("payment.approved", folio)
		with patch("kamra.payments.handle_webhook", side_effect=RuntimeError("boom")), \
				self.assertRaises(RuntimeError):
			self.receive(body)
		self.assertFalse(frappe.db.exists("UY Core Event", body["event_id"]))

	def test_the_event_log_is_read_only_for_people(self):
		meta = frappe.get_meta("UY Core Event")
		roles = {p.role: p for p in meta.permissions}
		self.assertTrue({"Finance", "Hotel Admin"} <= set(roles))
		for role in ("Finance", "Hotel Admin"):
			self.assertTrue(roles[role].read)
			self.assertFalse(roles[role].write or roles[role].create or roles[role].delete)
		self.assertEqual(meta.autoname, "field:event_id")
		self.assertEqual(meta.module, "Kamra UY")

	# --- el documento de quien pagó (HR-360) -------------------------------------

	def payer_doc(self, res: str) -> tuple:
		return tuple(frappe.db.get_value("Reservation", res, [payer.TYPE_FIELD, payer.NUMBER_FIELD]) or ())

	def test_the_payer_document_is_kept_on_the_booking_and_only_a_deposit_replaces_it(self):
		res, folio = self.booking("Held")
		body = event("payment.approved", folio, payer={"doc_type": "ci", "doc_number": "48765431"})
		self.assertEqual(self.receive(body)["status"], "Applied")
		self.assertEqual(self.payer_doc(res), ("ci", "48765431"))
		# otro cobro que no es la seña no lo cambia; uno sin payer, tampoco
		self.receive(event("payment.approved", folio, payment_id=str(uuid.uuid4()), amount="10.00", purpose="balance",
		                   payer={"doc_type": "passport", "doc_number": "X1"}))
		self.receive(event("payment.approved", folio, payment_id=str(uuid.uuid4()), amount="10.00"))
		self.assertEqual(self.payer_doc(res), ("ci", "48765431"))
		self.receive(event("payment.approved", folio, payment_id=str(uuid.uuid4()), amount="10.00",
		                   payer={"doc_type": "rut", "doc_number": "212345670018"}))
		self.assertEqual(self.payer_doc(res), ("rut", "212345670018"))
		self.assertEqual(len(self.rows(folio)), 4)

		# sin payer, o con uno que no tiene la forma del contrato, el cobro entra igual y no se guarda nada
		other, other_folio = self.booking("Held")
		bad = event("payment.approved", other_folio, payment_id=str(uuid.uuid4()),
		            payer={"doc_type": "cedula", "doc_number": "1"})
		self.assertEqual(self.receive(bad)["status"], "Applied")
		self.assertFalse(any(self.payer_doc(other)))

	def test_the_payer_document_goes_to_the_booking_and_nowhere_else(self):
		# un pago tardío: «Needs attention», correo a Finanzas y aviso guardado; el número no sale en ninguno
		self.outbox()
		number = "48765431"
		res, folio = self.expired()
		body = event("payment.approved", folio, payer={"doc_type": "ci", "doc_number": number})
		self.assertEqual(self.receive(body)["status"], "Needs attention")
		self.assertEqual(self.payer_doc(res), ("ci", number))
		self.assertNotIn(number, json.dumps(self.stored(body).as_dict(), default=str))
		messages = frappe.get_all("Email Queue", {"reference_doctype": "UY Core Event"}, pluck="message")
		self.assertTrue(messages)
		for raw in messages:
			self.assertNotIn(number, quopri.decodestring(raw.encode()).decode("utf-8", "replace"))
		for log in frappe.get_all("Error Log", fields=["method", "error"]):
			self.assertNotIn(number, f"{log.method} {log.error}")
		# sin historial de cambios de la reserva con el documento
		self.assertFalse(frappe.get_all("Version", {"ref_doctype": "Reservation", "docname": res,
		                                            "data": ["like", f"%{number}%"]}))

	# --- una transacción perdida (HR-365) -----------------------------------
	# Un interbloqueo, o el 1020 del aislamiento por instantánea de MariaDB, deshace la transacción entera y Frappe lo
	# lanza como QueryDeadlockError: el aviso se vuelve a aplicar desde una transacción limpia, y si no, no se guarda.

	def full_rollbacks(self) -> list:
		"""Cuenta los frappe.db.rollback() sin savepoint y no hace nada con ellos (acabarían con el savepoint del test);
		el rollback a un savepoint, el del tearDown incluido, sigue corriendo."""
		real, calls = frappe.local.db.rollback, []

		def rollback(*args, save_point=None, **kwargs):
			if save_point:
				return real(*args, save_point=save_point, **kwargs)
			calls.append(1)

		self._stack.enter_context(patch.object(frappe.local.db, "rollback", side_effect=rollback))
		return calls

	def receive_with_retry(self, body: dict) -> dict:
		raw, headers = signed(body)
		return webhook.receive_with_retry(raw, headers)

	def test_a_refund_whose_transaction_is_lost_is_applied_again_once(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		body = event("payment.refunded", folio, amount="100.00")
		real, tries = kamra_payments.record_gateway_refund, []

		def refund(*args, **kwargs):
			tries.append(1)
			if len(tries) == 1:
				raise frappe.QueryDeadlockError("Record has changed since last read in table 'tabSeries'")
			return real(*args, **kwargs)

		rollbacks = self.full_rollbacks()
		with patch("kamra.payments.record_gateway_refund", side_effect=refund):
			self.assertEqual(self.receive_with_retry(body), {"ok": True, "status": "Applied"})
		self.assertEqual(len(tries), 2)
		self.assertEqual(len(rollbacks), 1)
		refunds = [r for r in self.rows(folio) if r.payment_kind == "Refund"]
		self.assertEqual([(r.amount, r.reference) for r in refunds], [(-100.0, f"refund:{PAY_1}:{body['refund_id']}")])
		self.assertEqual(self.stored(body).status, "Applied")

	def test_a_refund_lost_three_times_raises_and_keeps_no_event(self):
		_, folio = self.booking()
		self.receive(event("payment.approved", folio))
		body = event("payment.refunded", folio, amount="100.00")
		rollbacks = self.full_rollbacks()
		with patch("kamra.payments.record_gateway_refund",
		           side_effect=frappe.QueryDeadlockError("Deadlock found when trying to get lock")) as refund, \
				self.assertRaises(frappe.QueryDeadlockError):
			self.receive_with_retry(body)
		self.assertEqual(refund.call_count, 3)
		self.assertEqual(len(rollbacks), 3)
		self.assertFalse(frappe.db.exists("UY Core Event", body["event_id"]))
		self.assertFalse([r for r in self.rows(folio) if r.payment_kind == "Refund"])


# --- alcance estricto por propiedad (HR-152) ------------------------------------------------------------------------

EVENT = "UY Core Event"
SCOPE_QUERY = "kamra.authz.property_query_conditions"
SCOPE_CHECK = "kamra.authz.property_has_permission"
READ_PATHS = ("frappe.get_list", "/api/resource (lista)", "/api/resource (ficha)", "frappe.has_permission")


def seen(doctype: str, names: list[str]) -> dict[str, set[str]]:
	"""Lo que la sesión actual alcanza de `names` por cada camino de lectura de Frappe: frappe.get_list, la lista y la
	ficha de /api/resource (frappe.api.v1, lo que sirve esa ruta) y frappe.has_permission (Desk y los enlaces)."""
	from frappe.api import v1

	listed = set(frappe.get_list(doctype, filters={"name": ["in", names]}, pluck="name", limit_page_length=0))
	rest = {"fields": json.dumps(["name"]), "filters": json.dumps({"name": ["in", names]}), "limit_page_length": 0}
	with patch.dict(frappe.form_dict, rest, clear=True):
		rest_listed = {row["name"] for row in v1.document_list(doctype)}
	rest_read = set()
	with patch.dict(frappe.form_dict, {}, clear=True):
		for name in names:
			try:
				v1.read_doc(doctype, name)
			except frappe.PermissionError:
				continue
			rest_read.add(name)
	allowed = {name for name in names if frappe.has_permission(doctype, "read", name)}
	return dict(zip(READ_PATHS, (listed, rest_listed, rest_read, allowed), strict=True))


def everywhere(names) -> dict[str, set[str]]:
	return {path: set(names) for path in READ_PATHS}


class TestCoreEventPropertyScope(CobrosCase):
	"""El registro de avisos de core guarda el folio, el pago, el estado y el detalle de cada cobro, devolución y
	contracargo: sigue el alcance por propiedad de Kamra. Con kamra_strict_property_scope, alguien de Finanzas sin User
	Permission de Property no lista ni lee ningún aviso; limitado a una propiedad no ve los de otra, con la bandera a
	False y a True. El receptor (sin sesión y con ignore_permissions) guarda igual."""

	def setUp(self):
		super().setUp()
		ensure_user(FINANCE, ["Finance"])
		frappe.db.delete("User Permission", {"user": FINANCE, "allow": "Property"})
		self.events = {PROP: self.logged(PROP), OTHER: self.logged(OTHER)}
		self.names = sorted(self.events.values())

	def tearDown(self):
		super().tearDown()
		frappe.clear_cache(user=FINANCE)  # la caché de User Permission vive fuera de la transacción deshecha

	@staticmethod
	def logged(prop: str | None) -> str:
		"""Un aviso ya guardado de `prop` (la regla de alcance solo lee la propiedad)."""
		return frappe.get_doc({"doctype": EVENT, "event_id": str(uuid.uuid4()), "event_type": "payment.approved",
		                       "status": "Applied", "property": prop, "core_property": CODE, "payment_id": PAY_1,
		                       "received_at": now_datetime()}).insert(ignore_permissions=True).name

	def as_finance(self, *properties: str):
		for p in properties:
			frappe.get_doc({"doctype": "User Permission", "user": FINANCE, "allow": "Property",
			                "for_value": p}).insert(ignore_permissions=True)
		frappe.clear_cache(user=FINANCE)
		frappe.set_user(FINANCE)  # nosemgrep: frappe-setuser -- the Finance persona under test

	@staticmethod
	def strict(on: bool = True):
		return patch.dict(frappe.conf, {"kamra_strict_property_scope": int(on)})

	def test_every_property_linked_doctype_of_the_module_is_under_the_property_scope(self):
		# los del módulo Kamra UY; UY CFE es del módulo Fiscal y queda fuera de HR-152 (cabo anotado en FIN-HR-152)
		linked = {
			row.parent for row in frappe.get_all(
				"DocField", filters={"fieldname": "property", "fieldtype": "Link", "options": "Property",
				                     "parenttype": "DocType"}, fields=["parent"])
			if frappe.db.get_value("DocType", row.parent, "module") == "Kamra UY"
			and not frappe.get_meta(row.parent).istable and not frappe.get_meta(row.parent).issingle
		}
		self.assertLessEqual({EVENT, "UY Contingency Settings", "UY Contingency Snapshot"}, linked)
		queries, checks = frappe.get_hooks("permission_query_conditions"), frappe.get_hooks("has_permission")
		for doctype in sorted(linked):
			with self.subTest(doctype=doctype):
				self.assertIn(SCOPE_QUERY, queries.get(doctype, []))
				self.assertIn(SCOPE_CHECK, checks.get(doctype, []))

	def test_strict_scope_hides_every_event_from_finance_without_property_permissions(self):
		self.as_finance()
		with self.strict():
			self.assertEqual(seen(EVENT, self.names), everywhere([]))

	def test_without_the_strict_scope_finance_without_property_permissions_reads_every_property(self):
		self.as_finance()
		with self.strict(False):
			self.assertEqual(seen(EVENT, self.names), everywhere(self.names))

	def test_finance_limited_to_one_property_never_sees_another_propertys_events(self):
		self.as_finance(OTHER)
		for on in (False, True):
			with self.subTest(strict=on), self.strict(on):
				self.assertEqual(seen(EVENT, self.names), everywhere([self.events[OTHER]]))

	def test_strict_scope_hides_an_event_without_property_from_finance_limited_to_one(self):
		orphan = self.logged(None)
		self.as_finance(OTHER)
		with self.strict():
			self.assertEqual(seen(EVENT, [orphan]), everywhere([]))

	def test_strict_scope_keeps_a_system_manager_chain_wide(self):
		ensure_user(FINANCE, ["Finance", "System Manager"])
		self.as_finance()
		with self.strict():
			self.assertEqual(seen(EVENT, self.names), everywhere(self.names))

	def test_the_receiver_still_writes_under_strict_scope_without_a_session(self):
		_, folio = self.booking()
		body = event("payment.approved", folio)
		raw, headers = signed(body)
		with self.strict():
			frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- test fixture: the receiver is called without a session
			try:
				out = webhook.receive(raw, headers)
				again = webhook.receive(raw, headers)
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual((out["status"], again), ("Applied", {"duplicate": True}))
		stored = frappe.get_doc(EVENT, body["event_id"])
		self.assertEqual((stored.status, stored.property, stored.folio, stored.payment_id), ("Applied", PROP, folio, PAY_1))
		self.assertEqual([row.reference for row in self.rows(folio)], [PAY_1])
