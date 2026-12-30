"""«Pagar tu reserva» (HR-418): los enlaces de pago de recepción llevan a la página de la web, y la página solo cobra un
enlace que se puede cobrar, sin importe propio.

Es dinero (handoff-HR-418 §4): una prueba por comportamiento. Core va simulado como en test_card (el doble de CoreClient,
con enlaces de UUID como los de core); el resto (Kamra, el folio, el idioma, la clave de cifrado) es el de verdad.
"""

import email
import inspect
import uuid
from datetime import UTC, datetime, timedelta
from email import policy
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime
from kamra import api as kamra_api
from kamra import payments as kamra_payments
from kamra import public_api
from kamra.folio import open_folio
from kamra.guest_email import RELAY_DOMAINS
from kamra.tests.audit_fixtures import d, make_guest, make_reservation, make_room

from kamra_uy.core.client import CoreError
from kamra_uy.notifications import confirmation, texts
from kamra_uy.payments import link_page, webhook
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase, event, signed
from kamra_uy.pure import link_page as rules

CORE = "http://core.example.com"
ORIGIN = "https://web.example.com"
TEMPLATE = f"{ORIGIN}/{{lang}}/reserva/pagar"
PUBLIC_KEY = "TEST-00000000-not-a-real-public-key"
CHARGE = {"amount": "73690.40", "currency": "UYU", "exchange_rate": "40.7129", "rate_as_of": "2026-12-03"}
EQUIVALENTS = [{"currency": "USD", "amount": "1810.00"}, {"currency": "BRL", "amount": "10647.08"}]
WALLET_URL = "http://mp-mock:8080/checkout/v1/redirect?pref_id=wallet-1"
APPROVED = {"payment_id": "0b0c1d2e-1111-4222-8333-777777777777", "provider_payment_id": "1234567890",
            "status": "approved", "status_detail": "accredited", "three_ds": None}
SENTINEL_TOKEN = "SENTINEL-TOK-418"


class Core:
	"""El doble de CoreClient para los enlaces: ids de UUID, el estado y la caducidad de cada uno, el cobro y el saldo."""

	def __init__(self):
		self.links: dict[str, dict] = {}
		self.calls: list[tuple] = []
		self.card_reply: dict = APPROVED
		self.fail: dict[str, Exception] = {}

	def __call__(self, base_url, api_key, *a, **k):
		return self

	def post(self, path, body, idempotency_key):
		self.calls.append(("POST", path, body, idempotency_key))
		kind = path.rsplit("/", 1)[-1]
		if kind in self.fail:
			raise self.fail[kind]
		if path == "/v1/payments/links":
			link_id = str(uuid.uuid4())
			self.links[link_id] = {"status": "pending", "amount": body.get("amount"), "currency": body.get("currency"),
			                       "expires_at": (datetime.now(UTC) + timedelta(hours=72)).isoformat()}
			return {"link_id": link_id, "url": f"http://mp-mock:8080/checkout/v1/redirect?pref_id={link_id}"}
		if kind == "card-payments":
			return self.card_reply
		if kind == "wallet":
			return {"url": WALLET_URL}
		if kind == "cancel":  # HR-429: anular (también al crear otro enlace en el mismo folio)
			link = self.links[path.rsplit("/", 2)[-2]]
			if link["status"] == "paid":
				raise CoreError(409, "link_paid", "el enlace ya está pagado")
			link["status"] = "cancelled"
			return {**link, "link_id": path.rsplit("/", 2)[-2]}
		raise AssertionError(f"ruta inesperada {path}")

	def get(self, path):
		self.calls.append(("GET", path, None, None))
		if "get" in self.fail:
			raise self.fail["get"]
		link_id = path.rsplit("/", 1)[-1]
		link = self.links[link_id]
		return {"link_id": link_id, "url": f"http://mp-mock:8080/checkout/v1/redirect?pref_id={link_id}",
		        "status": link["status"], "expires_at": link["expires_at"], "amount": link["amount"],
		        "currency": link["currency"], "pending_payment": link.get("pending_payment"), "purpose": "deposit", "created_at": datetime.now(UTC).isoformat(),
		        "card": {"public_key": PUBLIC_KEY, "charge": CHARGE, "equivalents": EQUIVALENTS}}

	def charges(self, since: int) -> list[tuple]:
		"""Lo que cobra o pide el saldo (no la lectura del enlace) desde la llamada `since`."""
		return [c for c in self.calls[since:] if c[0] == "POST" and c[1].rsplit("/", 1)[-1] in ("card-payments", "wallet")]


class PageCase(CobrosCase):
	"""La página con core de doble (también la de los enlaces sueltos, test_loose_link)."""

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		conf = patch.dict(frappe.conf, {"hr_core_base_url": CORE, "booking_return_origins": [ORIGIN],
		                                link_page.CONF_KEY: TEMPLATE})
		conf.start()
		self.addCleanup(conf.stop)
		self.core = Core()
		double = patch("kamra_uy.payments.mercadopago.CoreClient", self.core)
		double.start()
		self.addCleanup(double.stop)
		self.addCleanup(frappe.local.response.pop, "http_status_code", None)

	def desk_link(self, status: str = "Confirmed", amount: float = 1810, **fields) -> tuple[str, str, dict, str]:
		"""Una reserva con el «Enviar enlace de pago» de recepción: (reserva, folio, lo que devuelve, el token)."""
		res, folio = self.booking(status=status, **fields)
		out = kamra_api.deposit_payment_link(res, amount=amount)
		_, _, token = out["url"].partition("#t=")
		return res, folio, out, token

	def pay(self, token: str, **over) -> dict:
		args = {"card_token": "tok-card-ut-418", "payment_method_id": "visa", "payer_email": "pagador-ut@example.com",
		        "charge_amount": CHARGE["amount"], "charge_currency": CHARGE["currency"]}
		args.update(over)
		return link_page.pay(token, **args)

	def status_code(self):
		return frappe.local.response.pop("http_status_code", None)


class TestLinkPage(PageCase):
	# --- 1. el token -----------------------------------------------------------------------------------------

	def test_the_three_are_public_and_post_only(self):
		for fn in (link_page.view, link_page.pay, link_page.wallet):
			self.assertIn(fn, frappe.whitelisted)
			self.assertIn(fn, frappe.guest_methods)
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fn], ["POST"])

	def test_an_altered_token_is_invalid_403_and_core_is_not_asked(self):
		_, _, _, token = self.desk_link()
		link, cents, sig = token.split(".")
		flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
		n = len(self.core.calls)
		for wrong in (f"{uuid.uuid4()!s}.{cents}.{sig}", f"{link}.{int(cents) + 1}.{sig}", f"{link}.{cents}.{flipped}",
		              "nada", ""):
			self.assertEqual(link_page.view(wrong), {"code": "invalid"}, wrong)
			self.assertEqual(self.status_code(), 403)
			self.assertEqual(self.pay(wrong)["code"], "invalid")
			self.assertEqual(self.status_code(), 403)
			self.assertEqual(link_page.wallet(wrong), {"url": None, "code": "invalid"})
			self.assertEqual(self.status_code(), 403)
		self.assertEqual(self.core.calls[n:], [])

	def test_a_newer_link_on_the_folio_replaces_the_old_one(self):
		res, _, _, old = self.desk_link()
		new = kamra_api.deposit_payment_link(res, amount=500)["url"].partition("#t=")[2]
		n = len(self.core.calls)
		self.assertEqual(link_page.view(old), {"code": "replaced"})
		self.assertEqual(self.status_code(), 403)
		self.assertEqual(self.pay(old)["code"], "replaced")
		self.assertEqual(self.status_code(), 403)
		self.assertEqual(link_page.wallet(old)["code"], "replaced")
		self.assertEqual(self.core.calls[n:], [])
		self.assertIsNone(link_page.view(new)["code"])

	def test_an_annulled_link_is_403_annulled_and_never_charged(self):
		# HR-429 (handoff §4.7): recepción lo anula; core lo deja cancelled; la página no da datos ni llama al cobro
		_, folio, out, token = self.desk_link()
		kamra_api.annul_payment_link(out["link_id"])
		self.assertIn(("POST", f"/v1/payments/links/{out['link_id']}/cancel"), [c[:2] for c in self.core.calls])
		self.assertEqual(frappe.db.get_value("Payment Link Record", {"link_id": out["link_id"]}, "state"), "Annulled")
		self.assertFalse(frappe.db.get_value("Folio", folio, "payment_link_id"))
		n = len(self.core.calls)
		self.assertEqual(link_page.view(token), {"code": "annulled"})
		self.assertEqual(self.status_code(), 403)
		self.assertEqual(self.pay(token)["code"], "annulled")
		self.assertEqual(self.status_code(), 403)
		self.assertEqual(link_page.wallet(token), {"url": None, "code": "annulled"})
		self.assertEqual(self.status_code(), 403)
		self.assertEqual(self.core.charges(n), [])

	# --- 2. la URL: solo los dos botones de recepción y solo con la configuración ------------------------------

	def test_the_desk_deposit_link_goes_to_the_page_and_the_folio_keeps_the_link_as_today(self):
		res, folio, out, token = self.desk_link(amount=1810)
		self.assertEqual(out["url"], f"{ORIGIN}/es/reserva/pagar#t={token}")
		self.assertEqual(rules.parse_token(link_page._key(), token), (out["link_id"], 0))
		row = frappe.db.get_value("Folio", folio, ["payment_link_id", "payment_link_url", "payment_link_amount"],
		                          as_dict=True)
		self.assertEqual((row.payment_link_id, row.payment_link_url, float(row.payment_link_amount)),
		                 (out["link_id"], out["url"], 1810.0))
		self.assertIn(out["url"], out["message"])  # lo que recepción copia o manda por WhatsApp
		# el enlace del folio (el saldo en la estadía), igual; en el idioma de la reserva web
		frappe.db.set_value("Reservation", res, link_page.LANGUAGE_FIELD, "pt")
		frappe.db.set_value("Folio", folio, "balance", 250)
		url = kamra_api.folio_payment_link(folio)["url"]
		self.assertTrue(url.startswith(f"{ORIGIN}/pt/reserva/pagar#t="), url)

	def test_without_the_config_the_desk_keeps_mercado_pago(self):
		res, _ = self.booking(status="Confirmed")
		with patch.dict(frappe.conf, {link_page.CONF_KEY: ""}):
			url = kamra_api.deposit_payment_link(res, amount=100)["url"]
		self.assertTrue(url.startswith("http://mp-mock:8080/"), url)
		# una plantilla que no vale (sin {lang}) tampoco cambia nada: Mercado Pago, con su Error Log
		with patch.dict(frappe.conf, {link_page.CONF_KEY: f"{ORIGIN}/es/reserva/pagar"}):
			url = kamra_api.deposit_payment_link(res, amount=100)["url"]
		self.assertTrue(url.startswith("http://mp-mock:8080/"), url)

	def test_the_web_booking_goes_to_the_page_in_its_language_and_a_change_keeps_mercado_pago(self):
		# HR-478: el enlace de la seña de la reserva web, a «Pagar tu reserva» en el idioma de la reserva
		res, folio = self.booking(status="Pending Payment")
		frappe.db.set_value("Reservation", res, link_page.LANGUAGE_FIELD, "pt")
		url = public_api._deposit_link(res, 300, None)
		self.assertTrue(url.startswith(f"{ORIGIN}/pt/reserva/pagar#t="), url)
		link_id = frappe.db.get_value("Folio", folio, "payment_link_id")
		view = link_page.view(url.partition("#t=")[2])
		# con tarjeta, también la página de Mercado Pago del enlace: la red de seguridad de la web
		self.assertIs(view["card"], True)
		self.assertEqual(view["mp_url"], f"http://mp-mock:8080/checkout/v1/redirect?pref_id={link_id}")
		# la diferencia de un cambio (assistant_changes) y los demás llamadores: create_payment_link sin guest_page
		out = kamra_payments.create_payment_link(folio, amount=120, purpose="Stay change")
		self.assertTrue(out["url"].startswith("http://mp-mock:8080/"), out["url"])

	# --- 3. lo que no se paga no llega al cobro -----------------------------------------------------------------

	def assert_refused_without_charging(self, token: str, code: str):
		n = len(self.core.calls)
		view = link_page.view(token)
		self.assertEqual(view["code"], code)
		self.assertEqual((view["card"], view["mp_url"]), (False, None))
		self.assertTrue(view["reservation"]["name"])  # 200 con los datos de la reserva
		self.assertIsNone(self.status_code())
		self.assertEqual(self.pay(token)["code"], code)
		self.assertEqual(link_page.wallet(token), {"url": None, "code": code})
		self.assertEqual(self.core.charges(n), [], code)

	def test_a_cancelled_booking_is_cancelled(self):
		res, _, _, token = self.desk_link()
		frappe.db.set_value("Reservation", res, "status", "Cancelled")
		self.assert_refused_without_charging(token, "cancelled")

	def test_a_closed_folio_is_closed(self):
		_, folio, _, token = self.desk_link()
		frappe.db.set_value("Folio", folio, "status", "Closed")
		self.assert_refused_without_charging(token, "closed")

	def test_a_link_core_has_paid_is_paid(self):
		_, _, out, token = self.desk_link()
		self.core.links[out["link_id"]]["status"] = "paid"
		self.assert_refused_without_charging(token, "paid")

	def test_a_payment_in_review_is_not_paid_again(self):
		_, _, out, token = self.desk_link()  # HR-444 (B-2)
		self.core.links[out["link_id"]]["pending_payment"] = {"payment_id": "p-1", "since": "2031-03-12T12:00:00Z"}
		self.assert_refused_without_charging(token, "payment_in_process")

	def test_a_bank_check_left_halfway_can_be_paid_again(self):
		_, _, out, token = self.desk_link()  # HR-455
		self.assertIs(link_page.view(token)["challenge"], False)
		self.core.links[out["link_id"]]["pending_payment"] = {"payment_id": "p-1", "since": "2031-03-12T12:00:00Z", "challenge": True}
		view = link_page.view(token)
		self.assertEqual((view["code"], view["card"], view["challenge"]), (None, True, True))
		n = len(self.core.calls)
		self.assertEqual(self.pay(token)["status"], "approved")
		self.assertEqual(len(self.core.charges(n)), 1)

	def test_a_link_for_more_than_is_left_to_pay_is_changed(self):
		res, _, _, token = self.desk_link()  # HR-444 (B-4): la red, aunque nadie anulara el enlace
		frappe.db.set_value("Reservation", res, "amount_after_tax", 1200)
		self.assert_refused_without_charging(token, "changed")

	def totals(self, token: str) -> tuple:
		view = link_page.view(token)
		return view["code"], view["reservation"]["total"], view["reservation"]["paid"], view["reservation"]["pending"]

	def test_with_a_voucher_the_page_shows_and_charges_the_discounted_total(self):
		# HR-444 (L-3) y HR-448: el cupón va con cada noche; la cuenta nace a 0 y lo pendiente es el total con descuento
		voucher = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UT444PAGE",
		                          "discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(
			ignore_permissions=True).name
		res, folio = self.booking(status="Confirmed", voucher=voucher)
		self.assertEqual(float(frappe.db.get_value("Folio", folio, "grand_total")), 0)
		total = round(float(frappe.db.get_value("Reservation", res, "amount_after_tax")), 2)
		token = kamra_api.deposit_payment_link(res, amount=total)["url"].partition("#t=")[2]
		self.assertEqual(self.totals(token), (None, total, 0.0, total))
		n = len(self.core.calls)
		self.assertEqual(self.pay(token)["status"], "approved")
		self.assertEqual(len(self.core.charges(n)), 1)

	def test_in_house_the_page_shows_the_whole_stay_and_what_is_left(self):
		# HR-444 (B-7): 2 noches, una pagada y solo una cargada: el total es el de la estadía, no lo cargado hasta hoy
		from kamra.folio import post_room_night

		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", guest=make_guest(
			"UT Alojado Cobros", residence_country="Argentina", uy_document_country="Argentina"),
		                       room=make_room(PROP, self.rt, "UYC7"))
		folio = open_folio(res)
		post_room_night(res, d(0))
		half = round(float(res.amount_after_tax) / 2, 2)
		kamra_payments.settle_payment_link(folio, "l-alojado", half, reference="pay-alojado")
		left = round(float(res.amount_after_tax) - half, 2)
		token = kamra_api.folio_payment_link(folio, amount=left)["url"].partition("#t=")[2]
		self.assertEqual(self.totals(token), (None, round(float(res.amount_after_tax), 2), half, left))

	def test_with_a_company_on_credit_the_page_and_the_summary_show_only_the_guest_s(self):
		# la empresa paga la habitación a crédito; el huésped, las comidas (lote 45, 45n): total − pagado = pendiente, siempre
		from kamra_uy.notifications import resumen

		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Empresa 45n", "credit_allowed": 1,
		                          "billing_rules": [{"charge_type": "Room", "pay_by": "Company"}]}).insert(
			ignore_permissions=True).name
		group = frappe.get_doc({"doctype": "Group Booking", "group_name": "UT Grupo 45n", "property": PROP,
		                        "check_in_date": d(0), "check_out_date": d(2)}).insert(ignore_permissions=True).name
		room = make_room(PROP, self.rt, "UYC45N")
		for status in ("Confirmed", "Checked In"):
			for group_booking in (None, group):
				for paid in (0, 5):
					with self.subTest(status=status, group=bool(group_booking), paid=paid):
						frappe.db.savepoint("ut_45n")
						res = make_reservation(PROP, self.rt, d(0), d(2), status=status, company=company, guest=make_guest(
							"UT Empresa Cobros", residence_country="Argentina", uy_document_country="Argentina"),
							room=room if status == "Checked In" else None, group_booking=group_booking,
							pays_own_charges=1 if group_booking else 0)
						folio = open_folio(res)
						kamra_api.add_folio_charge(folio, "Food & Beverage", "UT cena", 13.57)
						if paid:
							kamra_payments.settle_payment_link(folio, "l-45n", paid, reference="pay-45n")
						money = kamra_api._stay_balance(res.name)
						self.assertGreater(money["covered"], 0)
						left = money["due"]
						self.assertGreater(left, 0)
						token = kamra_api.folio_payment_link(folio, amount=left)["url"].partition("#t=")[2]
						self.assertEqual(self.totals(token), (None, round(paid + left, 2), float(paid), round(left, 2)))
						rows = dict(resumen.importes(res, money, None, False)["filas"])
						self.assertEqual((rows["total"], rows.get("pagado", 0)), (round(paid + left, 2), paid))
						frappe.db.rollback(save_point="ut_45n")

	def test_hr468_it_says_when_cancelling_already_costs_the_whole_stay(self):
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 7, "cancellation_fee": "Full Stay"})
		res, _, _, token = self.desk_link()  # llega d(5)

		def days(today: str) -> int:
			with patch("kamra.sold_terms.nowdate", return_value=today):
				return link_page.view(token)["reservation"]["late_cancel_days"]

		self.assertEqual([days(d(n)) for n in (-20, -2, -1, 5)], [0, 0, 7, 7])
		# la de una plataforma, por las condiciones de la plataforma; y al alojado, la llegada ya pasó
		for field, value in (("source", "OTA"), ("status", "Checked In")):
			before = frappe.db.get_value("Reservation", res, field)
			frappe.db.set_value("Reservation", res, field, value)
			self.assertEqual(days(d(5)), 0, value)
			frappe.db.set_value("Reservation", res, field, before)
		# 90A: reservada por la web de madrugada para la noche en curso: su llegada ya es la víspera, y cancelarla cuesta igual
		self.assertEqual(days(d(6)), 0)
		self.assertIs(link_page.view(token)["reservation"]["arrives_now"], False)
		frappe.db.set_value("Reservation", res, {"source": "Website", "creation": f"{d(6)} 04:00:00"}, update_modified=False)
		self.assertEqual(days(d(6)), 7)
		self.assertIs(link_page.view(token)["reservation"]["arrives_now"], True)

	def test_an_expired_link_is_expired(self):
		_, _, out, token = self.desk_link()
		self.core.links[out["link_id"]]["expires_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
		self.assert_refused_without_charging(token, "expired")
		self.core.links[out["link_id"]]["status"] = "expired"
		self.assert_refused_without_charging(token, "expired")

	def test_a_link_that_ended_while_the_room_is_kept_is_renewed_under_the_same_address(self):
		# HR-444 y HR-456: el enlace venció (se mandó más tarde de crearlo y core no lo alargó) y la retención sigue viva
		_, folio, out, token = self.desk_link(status="Pending Payment", hold_expires_on=now_datetime() + timedelta(minutes=30))
		old = out["link_id"]
		self.core.links[old].update(status="expired", pending_payment={"payment_id": "p-1", "since": "2031-03-12T12:00:00Z"})
		self.assertEqual(link_page.view(token)["code"], "payment_in_process")
		self.core.links[old]["pending_payment"] = None
		self.core.fail["links"] = CoreError(503, "upstream_unavailable", retryable=True)
		self.assertEqual(link_page.view(token)["code"], "expired")  # no se pudo pedir: la próxima vez se intenta otra vez
		del self.core.fail["links"]
		view = link_page.view(token)
		self.assertEqual((view["code"], view["card"], view["link"]["amount"]), (None, True, 1810.0))
		new = frappe.db.get_value("Folio", folio, "payment_link_id")
		self.assertNotEqual(new, old)
		n = len(self.core.calls)
		self.assertEqual(self.pay(token)["status"], "approved")
		self.assertEqual([c[1] for c in self.core.charges(n)], [f"/v1/payments/links/{new}/card-payments"])
		self.assertEqual(len(self.core.links), 2)
		# si recepción manda otro, la dirección vieja deja de valer, como siempre
		kamra_payments.create_payment_link(folio, amount=100, guest_page=True)
		self.assertEqual(link_page.view(token), {"code": "replaced"})

	def test_a_payment_taken_after_the_link_makes_it_paid_since(self):
		res, _, _, token = self.desk_link(amount=1810)
		kamra_api.record_advance(res, 200, mode="Cash")
		self.assert_refused_without_charging(token, "paid_since")

	def test_with_core_down_it_is_unavailable_and_nothing_is_charged(self):
		_, _, _, token = self.desk_link()
		self.core.fail["get"] = CoreError(503, "upstream_unavailable", retryable=True)
		self.assert_refused_without_charging(token, "unavailable")

	# --- 4. el importe es el del enlace ---------------------------------------------------------------------------

	def test_view_shows_the_booking_this_payment_and_the_card_without_contact_data(self):
		res, _, _, token = self.desk_link(amount=1810)
		view = link_page.view(token)
		self.assertEqual((view["code"], view["card"], view["public_key"]), (None, True, PUBLIC_KEY))
		self.assertEqual(view["mp_url"], f"http://mp-mock:8080/checkout/v1/redirect?pref_id={rules.parse_token(link_page._key(), token)[0]}")
		self.assertEqual(view["link"]["amount"], 1810.0)
		self.assertEqual(view["charge"], {"amount": 73690.40, "currency": "UYU", "exchange_rate": "40.7129",
		                                  "rate_as_of": "2026-12-03"})
		self.assertEqual(view["reservation"]["name"], res)
		self.assertIs(view["reservation"]["non_refundable"], False)
		# HR-424: solo si el huésped tiene email (un sí/no); el email, nunca
		self.assertIs(view["reservation"].pop("has_email"), True)
		text = frappe.as_json(view)
		for private in ("huesped-cobros@example.com", "email", "phone", "@"):
			self.assertNotIn(private, text)

	def test_view_says_no_email_when_the_guest_has_none_or_a_bad_one(self):
		res, _, _, token = self.desk_link(amount=1810)
		guest = frappe.db.get_value("Reservation", res, "guest")
		for value in ("", "no-es-un-correo"):
			frappe.db.set_value("Guest", guest, "email", value)
			self.assertIs(link_page.view(token)["reservation"]["has_email"], False)

	def test_pay_with_an_empty_payer_email_charges_with_the_guest_email(self):
		# HR-424: con `has_email`, la página manda `payer_email` vacío y Kamra pone el de la reserva
		_, _, _, token = self.desk_link(amount=1810)
		n = len(self.core.calls)
		self.assertEqual(self.pay(token, payer_email="")["status"], "approved")
		(call,) = [c for c in self.core.calls[n:] if c[1].endswith("/card-payments")]
		self.assertEqual(call[2]["payer"]["email"], "huesped-cobros@example.com")

	def mails(self, res: str) -> list[tuple[list[str], list[str], str]]:
		"""(destinatarios, tipos MIME de sus partes, su texto ya decodificado) de lo encolado a la reserva `res`, en orden."""
		out = []
		for name in frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": res},
		                           pluck="name", order_by="creation asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			parts = [p for p in msg.walk() if not p.is_multipart()]
			out.append(([r.recipient for r in doc.recipients], [p.get_content_type() for p in parts],
			            "\n".join(str(p.get_content()) for p in parts)))
		return out

	def paid_on_the_page(self, res: str, folio: str, token: str, payer_email: str, amount: str = "1810.00") -> list:
		"""`pay` con `payer_email` y el aviso `payment.approved` de core de ese enlace: lo encolado por ese pago."""
		before = len(self.mails(res))
		self.assertEqual(self.pay(token, payer_email=payer_email)["status"], "approved")
		link_id = frappe.db.get_value("Folio", folio, "payment_link_id")
		self.payment_id = str(uuid.uuid4())
		body = event("payment.approved", folio, link_id=link_id, payment_id=self.payment_id, amount=amount)
		self.assertEqual(webhook.receive(*signed(body))["status"], "Applied")
		self.assertFalse(frappe.db.get_value("Folio", folio, link_page.PAYER_EMAIL_FIELD))  # llegó: se borra
		return self.mails(res)[before:]

	def test_hr427_without_a_booking_email_the_payment_mail_goes_to_the_email_typed_on_the_page(self):
		# HR-427: la página promete el recibo por correo; sin correo en la reserva, va al que escribió quien paga
		self.outbox()
		payer = "empresa-paga-427-ut@example.com"

		# reserva sin correo: UN correo de su pago (aquí la confirmación con su recibo, que nunca tuvo), al que escribió;
		# el huésped sigue sin correo y la confirmación no deja huella (quien paga no es el titular: sin gestión de la IA)
		res, folio, _, token = self.desk_link(amount=1810)
		guest = frappe.db.get_value("Reservation", res, "guest")
		frappe.db.set_value("Guest", guest, "email", "")
		frappe.db.set_value("Reservation", res, {confirmation.SENT_FIELD: None, confirmation.SENT_TO_FIELD: None})
		((to, kinds, _),) = self.paid_on_the_page(res, folio, token, payer)
		self.assertEqual(to, [payer])
		self.assertIn("text/html", kinds)
		self.assertFalse(frappe.db.get_value("Guest", guest, "email"))
		self.assertTrue(frappe.db.get_value("Reservation", res, confirmation.SENT_FIELD))
		self.assertFalse(frappe.db.get_value("Reservation", res, confirmation.SENT_TO_FIELD))

		# reserva con correo: la página manda `payer_email` vacío (HR-424) y el correo va al de la reserva, como antes
		# (cada reserva, sus noches: el cupo del tipo de habitación no se agota)
		res, folio, _, token = self.desk_link(amount=1810, check_in_date=d(10), check_out_date=d(12))
		((to, _, _),) = self.paid_on_the_page(res, folio, token, "")
		self.assertEqual(to, ["huesped-cobros@example.com"])

		# de plataforma que cobra el hotel, sin correo: el «pago», a quien pagó, en text/plain (HR-425)
		res, folio, _, token = self.desk_link(amount=1810, check_in_date=d(15), check_out_date=d(17), source="OTA",
		                                      channel="Booking.com",
		                                      ota_ref=f"UT-427-{uuid.uuid4().hex[:8]}", ota_collect="Hotel")
		guest = frappe.db.get_value("Reservation", res, "guest")
		frappe.db.set_value("Guest", guest, "email", "")
		((to, kinds, _),) = self.paid_on_the_page(res, folio, token, payer)
		self.assertEqual(to, [payer])
		self.assertEqual(kinds, ["text/plain"])
		self.assertFalse(frappe.db.get_value("Guest", guest, "email"))

		# ya alojado (el enlace del folio, durante la estancia): UN correo con el recibo de ese pago, al de la reserva;
		# lo que registra recepción durante la estancia sigue sin correo (D-S413-4: test_pago_a_mano, S8)
		guest = make_guest("UT Alojado 427", email="alojado-427-ut@example.com", residence_country="Argentina",
		                   uy_document_country="Argentina")  # el check-in lo exige (HR-304)
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=make_room(PROP, self.rt, "M427"),
		                       guest=guest, source="Manual").name
		folio = open_folio(frappe.get_doc("Reservation", res))
		_, _, token = kamra_payments.create_payment_link(folio, amount=1810, purpose="Stay bill",
		                                                 guest_page=True)["url"].partition("#t=")
		((to, _, message),) = self.paid_on_the_page(res, folio, token, "")
		self.assertEqual(to, ["alojado-427-ut@example.com"])
		row = frappe.db.get_value("Folio Payment", {"parent": folio, "reference": self.payment_id}, "name")
		key = frappe.db.get_value("UY Receipt", {"payment_row": row, "kind": "Receipt"}, "access_key")
		self.assertTrue(key, "la línea no tiene recibo")
		self.assertIn(key, message)
		self.assertNotIn("confirmada", message.lower())  # D-HR-112: su pago, no una reserva confirmada
		self.assertNotIn("check-in", message.lower())  # ni la factura ni la hora del check-in, que ya pasó
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Checked In")

	def test_hr454_a_direct_booking_on_a_relay_profile_asks_for_an_email_and_its_payment_mail_arrives(self):
		# vino por Booking y vuelve directo: su ficha lleva el correo de relevo, al que una directa nunca escribe
		self.outbox()
		res, folio, _, token = self.desk_link(amount=1810)
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"), "email",
		                    f"rlopez.482913@{RELAY_DOMAINS[0]}")
		frappe.db.set_value("Reservation", res, {confirmation.SENT_FIELD: None, confirmation.SENT_TO_FIELD: None})
		self.assertIs(link_page.view(token)["reservation"]["has_email"], False)
		((to, _, _),) = self.paid_on_the_page(res, folio, token, "vuelve-directo-454-ut@example.com")
		self.assertEqual(to, ["vuelve-directo-454-ut@example.com"])

	def test_hr466_whoever_pays_our_link_gets_the_receipt_whatever_the_platform_collects(self):
		"""G-8 (D-HR-129): Airbnb y la tarjeta virtual de Booking, al correo que dio al pagar; nunca al de relevo. Lo que
		cobra la plataforma sigue sin correo (test_pago_a_mano, S17)."""
		self.outbox()
		payer = "paga-una-noche-mas-466-ut@example.com"
		for n, (channel, collect) in enumerate((("Airbnb", "OTA"), ("Booking.com", "Virtual card"), ("Booking.com", ""),
		                                        ("Booking.com", "Hotel"))):
			with self.subTest(channel=channel, collect=collect):
				res, folio = self.booking(status="Confirmed", check_in_date=d(20 + 5 * n), check_out_date=d(22 + 5 * n),
				                          source="OTA", channel=channel, ota_collect=collect,
				                          ota_ref=f"UT-466-{uuid.uuid4().hex[:8]}")
				kamra_api.add_folio_charge(folio, "Laundry", "UT", 50)
				_, _, token = kamra_api.folio_payment_link(folio, amount=50)["url"].partition("#t=")
				frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"), "email",
				                    f"rlopez.482913@{RELAY_DOMAINS[0]}")
				self.assertIs(link_page.view(token)["reservation"]["has_email"], False)  # la página pide el suyo
				((to, _, message),) = self.paid_on_the_page(res, folio, token, payer, "50.00")  # uno por pago
				self.assertEqual(to, [payer])
				row = frappe.db.get_value("Folio Payment", {"parent": folio, "reference": self.payment_id}, "name")
				self.assertIn(frappe.db.get_value("UY Receipt", {"payment_row": row, "kind": "Receipt"}, "access_key"), message)
				# la habitación que cobró la plataforma no sale como pendiente de pago
				self.assertEqual(texts.PAGO["es"]["pendiente"] in message, collect in ("", "Hotel"))

	def test_pay_sends_core_no_amount_and_the_same_card_token_gives_the_same_key(self):
		_, _, out, token = self.desk_link(amount=1810)
		# el método no admite un importe: la firma es la de card.pay (los pesos vistos solo para comparar)
		self.assertEqual(list(inspect.signature(link_page.pay).parameters), [
			"token", "card_token", "payment_method_id", "issuer_id", "payer_email", "identification_type",
			"identification_number", "device_id", "charge_amount", "charge_currency"])
		n = len(self.core.calls)
		self.assertEqual(self.pay(token)["status"], "approved")
		self.assertEqual(self.pay(token)["status"], "approved")
		first, second = [c for c in self.core.calls[n:] if c[1].endswith("/card-payments")]
		self.assertEqual(first[1], f"/v1/payments/links/{out['link_id']}/card-payments")
		self.assertEqual(set(first[2]), {"token", "payment_method_id", "payer", "expected_charge"})
		self.assertEqual(first[2]["expected_charge"], {"amount": CHARGE["amount"], "currency": "UYU"})
		self.assertEqual(first[3], second[3])

	def test_a_charge_changed_of_core_reaches_the_web_as_charge_changed(self):
		_, _, _, token = self.desk_link()
		self.core.fail["card-payments"] = CoreError(409, "charge_changed", "los pesos cambiaron")
		self.assertEqual(self.pay(token)["code"], "charge_changed")

	def test_the_card_token_and_the_page_token_never_reach_an_error_log(self):
		_, _, _, token = self.desk_link()
		self.core.fail["card-payments"] = CoreError(500, "internal_error", f"boom {SENTINEL_TOKEN} {token}")
		earlier = frappe.get_all("Error Log", {"method": link_page.LOG_TITLE}, pluck="name")  # los de otras pruebas se quedan
		self.assertEqual(self.pay(token, card_token=SENTINEL_TOKEN)["code"], "unavailable")
		logs = frappe.get_all("Error Log", {"method": link_page.LOG_TITLE, "name": ["not in", earlier or [""]]}, pluck="error")
		self.assertTrue(logs)
		for text in logs:
			self.assertNotIn(SENTINEL_TOKEN, text)
			self.assertNotIn(token, text)

	def test_an_unexpected_error_in_view_is_unavailable_and_its_log_has_no_token(self):
		_, _, _, token = self.desk_link()
		earlier = frappe.get_all("Error Log", {"method": link_page.LOG_TITLE}, pluck="name")  # los de otras pruebas se quedan
		with patch("kamra_uy.payments.mercadopago.link_card", side_effect=RuntimeError(f"boom {token}")):
			self.assertEqual(link_page.view(token), {"code": "unavailable"})
		self.assertEqual(self.status_code(), 503)
		logs = frappe.get_all("Error Log", {"method": link_page.LOG_TITLE, "name": ["not in", earlier or [""]]}, pluck="error")
		self.assertTrue(logs)
		for text in logs:
			self.assertIn("RuntimeError", text)
			self.assertNotIn(token, text)

	def test_wallet_goes_back_to_the_return_of_the_link(self):
		_, _, out, token = self.desk_link()
		n = len(self.core.calls)
		self.assertEqual(link_page.wallet(token), {"url": WALLET_URL, "code": None})
		(call,) = self.core.charges(n)
		self.assertEqual((call[1], call[2]), (f"/v1/payments/links/{out['link_id']}/wallet", {}))
