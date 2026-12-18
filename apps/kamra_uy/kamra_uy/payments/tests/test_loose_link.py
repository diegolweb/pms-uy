"""«Enlace de Pagos Extra» (HR-525): solo un administrador lo genera; la página cobra su importe, una vez, y Kamra no guarda
nada de él.

Core va simulado como en test_link_page. Que se cobre una sola vez y que no llegue ningún aviso a Kamra lo prueba core
(services/core/test/payments/loose.test.ts).
"""

import uuid
from datetime import UTC, datetime, timedelta

import frappe
from kamra.tests.audit_fixtures import ensure_user

from kamra_uy.core.client import CoreError
from kamra_uy.payments import link_page, loose_link
from kamra_uy.payments.tests.fixtures import CODE, OTHER, OTHER_CODE, PROP
from kamra_uy.payments.tests.test_link_page import APPROVED, CHARGE, ORIGIN, WALLET_URL, PageCase
from kamra_uy.pure import loose_link as rules

PAGE = f"{ORIGIN}/es/pago"
# lo que el fundador no quiere que toque: ni reserva, ni caja, ni registro, ni correos
UNTOUCHED = ("Folio", "Folio Payment", "Reservation", "Payment Link Record", "UY Cash Movement", "UY Core Event", "Email Queue",
             "Communication", "Notification Log", "Error Log", "Guest")


class TestLooseLink(PageCase):
	def new(self, amount="100.5", currency="USD", prop=PROP) -> tuple[dict, str]:
		out = loose_link.create(prop, amount, currency)
		url, _, token = out["url"].partition("#t=")
		self.assertEqual(url, PAGE)
		return out, token

	def core_link(self, token: str) -> dict:
		return self.core.links[token.split(".")[0]]

	def test_it_asks_core_for_the_amount_for_72_hours_and_nothing_else(self):
		out, token = self.new()
		self.assertEqual((out["amount"], out["currency"]), ("100.50", "USD"))
		body = self.core.calls[-1][2]
		until = datetime.fromisoformat(body.pop("expires_at"))
		self.assertLess(abs(until - datetime.now(UTC) - timedelta(hours=72)), timedelta(minutes=1))
		self.assertEqual(body, {"property": CODE, "amount": "100.50", "currency": "USD", "purpose": "other", "return_url": PAGE})
		self.assertTrue(rules.is_token(token))

	def test_an_amount_or_a_currency_that_is_not_one_is_refused_without_asking_core(self):
		n = len(self.core.calls)
		for amount, currency in (("0", "USD"), ("-5", "UYU"), ("", "USD"), ("nan", "USD"), ("cien", "UYU"), ("10", "EUR"), ("10", "")):
			with self.assertRaises(frappe.ValidationError, msg=f"{amount} {currency}"):
				loose_link.create(PROP, amount, currency)
		self.assertEqual(self.core.calls[n:], [])

	def test_only_an_administrator(self):
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[loose_link.create], ["POST"])
		self.assertNotIn(loose_link.create, frappe.guest_methods)
		self.addCleanup(frappe.set_user, "Administrator")
		n = len(self.core.calls)
		for roles in (["Front Desk"], ["Finance"], ["Revenue Manager"], ["Kamra Agent"], ["Hotel Admin", "Kamra Agent"]):
			user = f"extra-{uuid.uuid4().hex[:6]}@example.com"
			frappe.set_user("Administrator")
			ensure_user(user, roles)
			frappe.set_user(user)
			with self.assertRaises(frappe.PermissionError, msg=str(roles)):
				loose_link.create(PROP, "10", "USD")
		self.assertEqual(self.core.calls[n:], [])
		frappe.set_user("Administrator")
		ensure_user("extra-admin@example.com", ["Hotel Admin"])
		frappe.set_user("extra-admin@example.com")
		self.new()

	def test_the_page_shows_the_amount_charges_it_and_kamra_keeps_nothing(self):
		before = {dt: frappe.db.count(dt) for dt in UNTOUCHED}
		_, token = self.new("250", "UYU")
		seen = link_page.view(token)
		self.assertIsNone(seen["code"])
		self.assertIsNone(seen["reservation"])
		self.assertEqual((seen["link"]["amount"], seen["link"]["currency"]), (250.0, "UYU"))
		self.assertTrue(seen["card"])
		self.assertEqual(self.pay(token, payer_email="paga@example.com")["status"], "approved")
		_, path, body, _ = self.core.calls[-1]
		self.assertEqual(path, f"/v1/payments/links/{token.split('.')[0]}/card-payments")
		self.assertEqual(body["payer"], {"email": "paga@example.com"})
		self.assertEqual(body["expected_charge"], {"amount": CHARGE["amount"], "currency": CHARGE["currency"]})
		self.assertNotIn("amount", body)
		self.assertEqual({dt: frappe.db.count(dt) for dt in UNTOUCHED}, before)

	def test_the_wallet_comes_back_to_the_page_in_its_language_without_the_token(self):
		_, token = self.new()
		frappe.local.lang = "pt"
		self.assertEqual(link_page.wallet(token), {"url": WALLET_URL, "code": None})
		self.assertEqual(self.core.calls[-1][2], {"return_url": f"{ORIGIN}/pt/pago"})

	def test_paid_expired_or_in_process_is_never_charged(self):
		for change, code in (({"status": "paid"}, "paid"), ({"status": "expired"}, "expired"), ({"status": "cancelled"}, "expired"),
		                     ({"expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}, "expired"),
		                     ({"pending_payment": {"payment_id": APPROVED["payment_id"], "since": "x", "challenge": False}},
		                      "payment_in_process")):
			_, token = self.new()
			self.core_link(token).update(change)
			n = len(self.core.calls)
			seen = link_page.view(token)
			self.assertEqual((seen["code"], seen["card"], seen["mp_url"]), (code, False, None))
			self.assertEqual(self.pay(token)["code"], code)
			self.assertEqual(link_page.wallet(token), {"url": None, "code": code})
			self.assertEqual(self.core.charges(n), [])

	def test_a_token_made_up_changed_or_of_another_kind_is_403_and_core_is_not_asked(self):
		_, token = self.new()
		link_id, sig = token.split(".")
		_, _, _, of_a_booking = self.desk_link()
		booking_link, _, booking_sig = of_a_booking.split(".")
		n = len(self.core.calls)
		for wrong in (f"{uuid.uuid4()}.{sig}", f"{link_id}.{'0' * 32}", f"{booking_link}.{booking_sig}", f"{link_id}.0.{sig}",
		              f"{link_id}.{rules.signature(link_page._key(), 'HR-NADIE', link_id)}"):
			self.assertEqual(link_page.view(wrong), {"code": "invalid"}, wrong)
			self.assertEqual(self.status_code(), 403)
			self.assertEqual(self.pay(wrong)["code"], "invalid")
			self.assertEqual(self.status_code(), 403)
			self.assertEqual(link_page.wallet(wrong), {"url": None, "code": "invalid"})
			self.assertEqual(self.status_code(), 403)
		self.assertEqual(self.core.calls[n:], [])

	def test_the_link_of_another_property_is_charged_by_that_property(self):
		_, token = self.new(prop=OTHER)
		self.assertEqual(self.core.calls[-1][2]["property"], OTHER_CODE)
		self.assertEqual(loose_link._open(token)[0].key_id, OTHER_CODE)

	def test_if_core_or_the_page_fail_there_is_no_link(self):
		self.core.fail["links"] = CoreError(503, "upstream_unavailable", "", retryable=True)
		with self.assertRaises(frappe.ValidationError):
			loose_link.create(PROP, "10", "USD")
		self.core.fail.clear()
		frappe.conf[link_page.CONF_KEY] = None
		with self.assertRaises(frappe.ValidationError):
			loose_link.create(PROP, "10", "USD")

