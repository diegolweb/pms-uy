"""El paquete uruguayo dentro de Kamra: se resuelve por el hook, cotiza con las tasas configurables de la propiedad,
nombra el impuesto «IVA» en la cuenta, cobra con «Tarjeta local» y «Tarjeta extranjera» y toma el tipo de cambio del BCU
(con `requests.Session.post` parcheado con la respuesta guardada: ningún test llama al BCU).

Lo corre `bench run-tests --app kamra_uy`.
"""

import ssl
import subprocess
import tempfile
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from kamra import api, cashier, ledger, localization
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra_uy.localization import uruguay
from kamra_uy.pure import bcu, uy_tax

PROP_UY = "UT UY Roosevelt"
BCU_REPLY = (Path(__file__).resolve().parents[3] / "tests" / "unit" / "uy" / "fixtures"
             / "bcu-cotizaciones-2026-11-12.xml").read_bytes()
FRIDAY = "2026-11-13"
UY_MODES = ["Cash", "Tarjeta local", "Tarjeta extranjera", "Bank Transfer"]
# los Select de Kamra donde se guarda un modo de pago: el paquete les añade los suyos (fixtures/property_setter.json)
MODE_SELECTS = (("Folio Payment", "mode"), ("Cashier Transaction", "mode"), ("POS Order", "payment_mode"),
                ("Banquet Receipt", "mode"))


def _ensure_currency(code: str) -> None:
	if not frappe.db.exists("Currency", code):
		frappe.get_doc({"doctype": "Currency", "currency_name": code, "enabled": 1}).insert(ignore_permissions=True)


def make_uy_property(**fields) -> str:
	_ensure_currency("UYU")
	payload = {"country": "Uruguay", "currency": "UYU", "business_date": TODAY,
	           "uy_iva_room_pct": 10, "uy_iva_standard_pct": 22}
	payload.update(fields)
	return make_property(PROP_UY, **payload)


class TestUruguayResolves(IntegrationTestCase):
	def test_hook_claims_uruguay(self):
		self.assertEqual(localization.pack_for_country("Uruguay").__name__, "kamra_uy.localization.uruguay")

	def test_supported_countries_lists_uruguay(self):
		countries = {row["country"]: row for row in localization.supported_countries()}
		self.assertEqual(countries["Uruguay"]["currency"], "UYU")
		self.assertEqual(countries["Uruguay"]["timezone"], "America/Montevideo")
		self.assertEqual(countries["Uruguay"]["tax_label"], "IVA")
		self.assertEqual(countries["Uruguay"]["tax_id_label"], "RUT")

	def test_custom_fields_are_installed(self):
		prop = frappe.get_meta("Property")
		self.assertEqual(prop.get_field("uy_iva_room_pct").fieldtype, "Percent")
		self.assertEqual(str(prop.get_field("uy_iva_room_pct").default), "10")
		self.assertEqual(str(prop.get_field("uy_iva_standard_pct").default), "22")
		residence = frappe.get_meta("Guest").get_field("residence_country")
		self.assertEqual((residence.fieldtype, residence.options), ("Link", "Country"))

	def test_payment_mode_selects_keep_kamra_options_and_add_the_cards(self):
		import json

		for doctype, fieldname in MODE_SELECTS:
			with self.subTest(doctype=doctype):
				path = Path(frappe.get_app_path("kamra", "kamra", "doctype", frappe.scrub(doctype),
				                                f"{frappe.scrub(doctype)}.json"))
				standard = next(f["options"] for f in json.loads(path.read_text())["fields"]
				                if f["fieldname"] == fieldname).split("\n")
				options = frappe.get_meta(doctype).get_field(fieldname).options.split("\n")
				# la lista ENTERA: si Kamra suma o quita un modo, la guarda falla hasta alinear el fixture. HR-490: la
				# línea del folio suma «Other», modo de núcleo de Kamra (CORE_PAYMENT_MODES) que su Select no trae y con
				# el que Caja Mayor salda el folio (kamra_uy/caja/saldo.py)
				extra = ["Other"] if doctype == "Folio Payment" else []
				self.assertEqual(options, standard + extra + ["Tarjeta local", "Tarjeta extranjera"])


class TestUruguayPack(AuditTestCase):
	properties = (PROP_UY,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_uy_property()

	def test_pack_for_the_property(self):
		self.assertIs(localization.pack_for(PROP_UY), uruguay)

	def test_default_rates(self):
		# la noche se cotiza sin IVA para todos (D-HR-40, HR-239); los cargos de recepción siguen ofreciendo 10 y 22
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, None, 1000), Decimal("0"))
		self.assertEqual(uruguay.fnb_tax_rate(PROP_UY), 22.0)
		self.assertEqual(localization.services_tax_rate(uruguay, PROP_UY), 22.0)
		self.assertEqual(uruguay.tax_rate_options(PROP_UY), [0, 10, 22])

	def test_room_type_rate_wins_where_the_price_includes_iva(self):
		rt = frappe.get_doc("Room Type", make_room_type(PROP_UY, "UY12", tax_percent=12))
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, rt, 1000), Decimal("0"))
		make_uy_property(rates_include_tax=1)
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, rt, 1000), Decimal("12"))

	def test_rates_are_configured_per_property(self):
		make_uy_property(uy_iva_room_pct=11, uy_iva_standard_pct=20)
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, {"tax_percent": 0}, 1000), Decimal("0"))
		self.assertEqual(uruguay.fnb_tax_rate(PROP_UY), 20.0)
		self.assertEqual(uruguay.tax_rate_options(PROP_UY), [0, 11, 20])
		make_uy_property(uy_iva_room_pct=11, uy_iva_standard_pct=20, rates_include_tax=1)
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, {"tax_percent": 0}, 1000), Decimal("11"))

	def test_india_rates_of_the_property_are_not_used(self):
		make_uy_property(gst_rate_low=5, gst_rate_high=18, uy_iva_room_pct=0, uy_iva_standard_pct=0, rates_include_tax=1)
		self.assertEqual(uruguay.calculate_room_tax(PROP_UY, None, 1000), Decimal("10"))
		self.assertEqual(uruguay.fnb_tax_rate(PROP_UY), 22.0)


class TestTheQuoteHasNoIva(AuditTestCase):
	"""HR-239: la cotización en línea y su anticipo van sin IVA para todos, y el precio que Kamra manda al channel
	manager (`channel_ari._plan_night_rate`, el `room_total` de `quote`) es el de antes."""

	properties = (PROP_UY,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_uy_property()
		self.rt = make_room_type(PROP_UY, "UYQ", base_price=230)
		self.check_in, self.check_out = frappe.utils.add_days(TODAY, 30), frappe.utils.add_days(TODAY, 35)

	def test_the_quote_and_its_total_carry_no_iva(self):
		from kamra.pricing import quote

		q = quote(PROP_UY, self.rt, self.check_in, self.check_out, adults=2)
		self.assertGreater(q["room_total"], 0)
		self.assertEqual({n["gst_rate"] for n in q["nightly"]}, {0.0})
		self.assertEqual((q["tax_amount"], q["amount_after_tax"]), (0.0, q["amount_before_tax"]))
		# con el gancho de antes, la misma estancia llevaba el 10 % (lo que el extranjero pagaba de más al reservar)
		with patch.object(uruguay, "calculate_room_tax", _hook_before_hr239):
			before = quote(PROP_UY, self.rt, self.check_in, self.check_out, adults=2)
		self.assertEqual(before["room_total"], q["room_total"])
		self.assertAlmostEqual(before["tax_amount"], q["room_total"] * 0.10, places=2)

	def test_the_price_sent_to_the_channel_manager_does_not_change(self):
		from kamra.channel_ari import _plan_night_rate

		for included in (0, 1):
			with self.subTest(rates_include_tax=included):
				make_uy_property(rates_include_tax=included)
				now = _plan_night_rate(PROP_UY, self.rt, None, self.check_in)
				with patch.object(uruguay, "calculate_room_tax", _hook_before_hr239):
					before = _plan_night_rate(PROP_UY, self.rt, None, self.check_in)
				self.assertIsNotNone(now)
				self.assertGreater(now, 0)
				self.assertEqual(now, before)

	def test_the_levy_setting_of_kamra_2_8_changes_nothing_in_uruguay(self):
		"""HR-319 (Kamra #664): «Displayed rates include the levy» solo actúa con una tasa (levy) por encima de 0, y
		Uruguay no tiene: encendido, la cotización, el precio que va al channel manager y los decimales de la noche
		reservada (2) quedan como están, con el IVA fuera del precio."""
		from kamra.channel_ari import _plan_night_rate
		from kamra.pricing import quote, room_net_rate, room_rate_digits

		make_uy_property()
		off = quote(PROP_UY, self.rt, self.check_in, self.check_out, adults=2)
		ari_off = _plan_night_rate(PROP_UY, self.rt, None, self.check_in)
		make_uy_property(rates_include_levy=1)
		on = quote(PROP_UY, self.rt, self.check_in, self.check_out, adults=2)
		self.assertEqual([(n["rate"], n["gst_rate"]) for n in on["nightly"]],
		                 [(n["rate"], n["gst_rate"]) for n in off["nightly"]])
		self.assertEqual((on["room_total"], on["amount_after_tax"]), (off["room_total"], off["amount_after_tax"]))
		self.assertEqual(_plan_night_rate(PROP_UY, self.rt, None, self.check_in), ari_off)
		self.assertEqual(room_rate_digits(PROP_UY), 2)
		self.assertEqual(room_net_rate(PROP_UY, frappe.get_doc("Room Type", self.rt), 230),
		                 (Decimal("230"), Decimal("0")))


def _hook_before_hr239(property, room_type_doc, nightly_rate) -> Decimal:
	"""`calculate_room_tax` antes de HR-239: la tasa de habitación (10) para todos al cotizar."""
	return uy_tax.room_rate(room_type_doc.get("tax_percent") if room_type_doc else None, 10)

	def test_mercado_pago_is_the_online_gateway(self):
		self.assertEqual(localization.payment_gateways(localization.pack_for(PROP_UY)), ["Mercado Pago"])
		from kamra_uy.payments import mercadopago

		self.assertIs(uruguay.payment_provider("Mercado Pago"), mercadopago)
		with self.assertRaises(frappe.ValidationError):
			uruguay.payment_provider("Razorpay")

	def test_front_desk_vocabulary(self):
		self.assertEqual(localization.payment_modes(uruguay), UY_MODES)
		self.assertEqual(localization.instant_payment_modes(uruguay), ["Tarjeta local", "Tarjeta extranjera"])
		# la tarjeta virtual la emite la plataforma: la salida y la cuenta la proponen con la extranjera (HR-509b)
		self.assertEqual(localization.front_desk_vocabulary(uruguay)["virtual_card_payment_mode"], "Tarjeta extranjera")
		localization.assert_payment_mode(PROP_UY, "Tarjeta extranjera")
		localization.assert_payment_mode(PROP_UY, "Tarjeta local")
		with self.assertRaises(frappe.ValidationError):
			localization.assert_payment_mode(PROP_UY, "UPI")
		ids = localization.id_types(uruguay)
		self.assertIn("DNI", ids)
		self.assertIn("Passport", ids)
		self.assertEqual(localization.default_currency(uruguay), "UYU")
		self.assertEqual(localization.home_country_iso3(uruguay), "URY")
		self.assertEqual(localization.privacy_terms(uruguay)["notice_languages"], ["es", "pt", "en"])

	def test_locale_symbols(self):
		loc = uruguay.locale(frappe.get_doc("Property", PROP_UY))
		self.assertEqual((loc["locale"], loc["currency"], loc["currency_symbol"]), ("es-UY", "UYU", "$"))
		self.assertEqual((loc["tax_label"], loc["tax_id_label"], loc["tax_rates"]), ("IVA", "RUT", [0, 10, 22]))
		self.assertEqual(uruguay.locale(frappe._dict(currency="USD"))["currency_symbol"], "US$")
		brl = (frappe.db.get_value("Currency", "BRL", "symbol") or "").strip() or "BRL "
		self.assertEqual(uruguay.locale(frappe._dict(currency="BRL"))["currency_symbol"], brl)
		self.assertEqual(localization.money_text(PROP_UY, 1250), "$1,250.00")

	def test_amount_in_words_follows_the_property_currency(self):
		prop = frappe.get_doc("Property", PROP_UY)
		self.assertEqual(localization.amount_in_words(uruguay, prop, 1250.5),
		                 "pesos uruguayos mil doscientos cincuenta con 50/100")
		self.assertTrue(uruguay.amount_in_words(frappe._dict(currency="USD"), 1).startswith("dólares"))

	def test_invoice_context(self):
		ctx = uruguay.invoice_context(frappe._dict(name=None))
		self.assertEqual({k: ctx[k] for k in ("tax_label", "tax_id_label", "service_code", "sac", "place_of_supply")},
		                 {"tax_label": "IVA", "tax_id_label": "RUT", "service_code": None, "sac": None,
		                  "place_of_supply": None})
		self.assertEqual(ctx["split"], [("iva", Decimal("1"))])
		self.assertIn("no es un comprobante fiscal", ctx["footer"])
		self.assertEqual(localization.invoice_title(uruguay), "Detalle de cuenta")

	def _stay(self):
		rt = make_room_type(PROP_UY, "STD", base_price=3000)
		# en Uruguay no hay check-in sin el país del documento del huésped (HR-304, HR-346): la factura depende de él
		guest = make_guest("UT Huésped AR", residence_country="Argentina", uy_document_country="Argentina")
		res = make_reservation(PROP_UY, rt, d(-1), d(1), status="Checked In", guest=guest,
		                       room=make_room(PROP_UY, rt, "UY101"))
		return guest_folio(res.name)

	def test_the_bill_names_iva_and_rut_and_never_gst(self):
		bill = api.folio_invoice(self._stay())
		self.assertEqual(bill["property"]["tax_label"], "IVA")
		self.assertEqual(bill["property"]["tax_id_label"], "RUT")
		self.assertIsNone(bill["property"]["place_of_supply"])
		labels = {**bill["property"], **bill["document"]}
		for key, value in labels.items():
			if isinstance(value, str) and ("label" in key or key in ("title", "footer", "tax_note")):
				self.assertNotIn("GST", value, key)
		self.assertTrue(bill["document"]["amount_in_words"].startswith("pesos uruguayos "))
		self.assertEqual(bill["document"]["footer"], uruguay.invoice_context(frappe._dict())["footer"])

	def test_a_foreign_card_payment_lands_in_the_instant_bucket(self):
		folio = self._stay()
		session = cashier.open_session(PROP_UY, 500)["name"]
		api.add_folio_payment(folio, "Tarjeta extranjera", 1000)
		api.add_folio_payment(folio, "Tarjeta local", 300)
		modes = sorted(row.mode for row in frappe.get_doc("Folio", folio).payments)
		self.assertEqual(modes, ["Tarjeta extranjera", "Tarjeta local"])
		totals = cashier._recompute_session_totals(session, persist=False)
		self.assertEqual((totals["upi"], totals["card"]), (1300.0, 0.0))

	def test_a_folio_with_a_negative_total_opens_with_its_bill(self):
		# HR-405: una reserva web con cupón asienta el descuento al reservar y cobra el resto; antes de la llegada (o
		# tras cancelar) el folio suma menos que cero y su vista no abría (folio_invoice lanzaba en las letras)
		from kamra import folio as kamra_folio
		from kamra import payments

		rt = make_room_type(PROP_UY, "STD", base_price=3000)
		res = make_reservation(PROP_UY, rt, d(10), d(11), guest=make_guest("UT Huésped cupón"))
		folio = guest_folio(res.name)
		self.assertTrue(folio)
		kamra_folio.post_allowance(folio, 81, "UT descuento del cupón")
		cashier.open_session(PROP_UY, 500)
		api.add_folio_payment(folio, "Cash", 9)
		self.assertLess(frappe.db.get_value("Folio", folio, "grand_total"), 0)

		# lo que la pantalla del folio pide al cargar (FolioView.tsx): la cuenta, sus folios hermanos y lo devolvible
		bill = api.folio_invoice(folio)
		self.assertEqual(bill["document"]["amount_in_words"], "menos pesos uruguayos ochenta y uno con 00/100")
		self.assertEqual([p["amount"] for p in bill["payments"]], [9])
		self.assertIn(folio, [f["name"] for f in api.reservation_folios(res.name)])
		self.assertIn("payments", payments.gateway_refunds(folio))

		# lo de siempre no cambia: un total positivo y uno cero se escriben igual que antes
		prop = frappe.get_doc("Property", PROP_UY)
		self.assertEqual(uruguay.amount_in_words(prop, 1250.5), "pesos uruguayos mil doscientos cincuenta con 50/100")
		self.assertEqual(uruguay.amount_in_words(prop, 0), "pesos uruguayos cero con 00/100")


def _bcu_post(body: bytes = BCU_REPLY, fail: Exception | None = None):
	resp = MagicMock()
	resp.raw.read.side_effect = lambda n=None, **kw: body[:n]
	return MagicMock(side_effect=fail) if fail else MagicMock(return_value=resp)


def _openssl(*args) -> None:
	subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)


def _issue(folder: Path, name: str, issuer: str | None, *extensions: str) -> None:
	"""Un certificado de prueba `name`.pem, firmado por `issuer` (None: por sí mismo)."""
	signer = ["-CA", folder / f"{issuer}.pem", "-CAkey", folder / f"{issuer}.key"] if issuer else []
	_openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", 2,
	         "-subj", f"/CN=UT {name}", "-keyout", folder / f"{name}.key", "-out", folder / f"{name}.pem", *signer,
	         *(part for extension in extensions for part in ("-addext", extension)))


class TestBcuCertificate(TestCase):
	"""93B: el servidor del BCU manda solo su certificado, sin el intermedio. Aquí, uno local que hace lo mismo."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		folder = tempfile.TemporaryDirectory()
		cls.addClassCleanup(folder.cleanup)
		cls.folder = Path(folder.name)
		ca = ("basicConstraints=critical,CA:TRUE", "keyUsage=critical,keyCertSign,cRLSign")
		_issue(cls.folder, "root", None, *ca)
		_issue(cls.folder, "intermediate", "root", *ca)
		_issue(cls.folder, "other", "root", *ca)
		_issue(cls.folder, "leaf", "intermediate", "basicConstraints=critical,CA:FALSE",
		       "subjectAltName=DNS:localhost")

		class Reply(BaseHTTPRequestHandler):
			def do_GET(self):
				self.send_response(200)
				self.send_header("Content-Length", "2")
				self.end_headers()
				self.wfile.write(b"ok")

			def log_message(self, *args):
				pass

		context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
		context.load_cert_chain(cls.folder / "leaf.pem", cls.folder / "leaf.key")
		class Server(ThreadingHTTPServer):
			def handle_error(self, *args):
				pass  # el cliente que rechaza el certificado corta: es lo que se prueba

		server = Server(("127.0.0.1", 0), Reply)
		server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
		cls.port = server.server_port
		threading.Thread(target=server.serve_forever, daemon=True).start()
		cls.addClassCleanup(server.server_close)
		cls.addClassCleanup(server.shutdown)

	def ask(self, intermediate: str | None, host: str = "localhost", root: str = "root") -> str:
		session = uruguay._bcu_session(intermediate) if intermediate else uruguay._bcu_session()
		with session:
			# `verify` con la raíz de prueba hace de certifi
			return session.get(f"https://{host}:{self.port}/", timeout=5, verify=str(self.folder / f"{root}.pem")).text

	def pem(self, name: str) -> str:
		return (self.folder / f"{name}.pem").read_text()

	def test_the_missing_intermediate_completes_the_chain(self):
		self.assertEqual(self.ask(self.pem("intermediate")), "ok")

	def test_everything_else_is_still_rejected(self):
		import requests

		for why, args in {
			"otro emisor": (self.pem("other"),),
			"el intermedio del BCU, que no es el suyo": (None,),
			"otro nombre": (self.pem("intermediate"), "127.0.0.1"),
			"el intermedio no vale como raíz": (self.pem("intermediate"), "localhost", "other"),
		}.items():
			with self.subTest(why), self.assertRaises(requests.exceptions.SSLError):
				self.ask(*args)

	def test_the_stored_intermediate_is_the_one_certum_signed(self):
		import certifi
		from cryptography import x509
		from cryptography.hazmat.primitives import hashes

		stored = x509.load_pem_x509_certificate(bcu.BCU_INTERMEDIATE_PEM.encode())
		self.assertEqual(stored.fingerprint(hashes.SHA256()).hex(),
		                 "f54ce21ea0f79548f1201a619049ca15f065e49a69f26fb9cf1282c7eecf9c4c")
		root = next(c for c in x509.load_pem_x509_certificates(Path(certifi.where()).read_bytes())
		            if c.subject == stored.issuer)
		stored.verify_directly_issued_by(root)


class TestUruguayBcuRates(AuditTestCase):
	properties = (PROP_UY,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		self._stack.enter_context(patch("kamra_uy.localization.uruguay.nowdate", return_value=FRIDAY))
		# la respuesta guardada del 12-11 solo trae el dólar 2222; desde HR-348 la caja toma por defecto el 2225, que
		# vale lo mismo (tests/unit/uy/test_bcu.py)
		self._stack.enter_context(patch.dict(bcu.DEFAULT_CODES, {"USD": 2222}))
		make_uy_property()
		frappe.db.delete("Exchange Rate", {"property": PROP_UY})
		frappe.db.delete("Property Setting", {"property": PROP_UY, "setting_key": ["like", "fx_%"]})
		from kamra import settings
		settings.write_kv(PROP_UY, "fx_currencies", "USD, EUR")
		settings.write_kv(PROP_UY, "fx_margin_pct", 2)
		settings.clear_cache(PROP_UY)
		self.addCleanup(settings.clear_cache, PROP_UY)
		for k in ("kamra:fx_not_offered:", "kamra:fx_market:"):
			frappe.cache.delete_keys(k)
			self.addCleanup(frappe.cache.delete_keys, k)

	def row(self, cur):
		return frappe.db.get_value("Exchange Rate", {"property": PROP_UY, "currency": cur},
		                           ["buy_rate", "sell_rate", "market_rate", "source"], as_dict=True)

	def test_fetch_stores_the_previous_close_with_the_margin(self):
		post = _bcu_post()
		with patch("requests.Session.post", post), patch("requests.get") as open_feed:
			out = ledger._fetch_rates(PROP_UY)
		open_feed.assert_not_called()
		self.assertEqual(sorted(out["updated"]), ["EUR", "USD"])
		self.assertEqual(out["as_of"], "2026-11-12")
		usd = self.row("USD")
		self.assertEqual(usd.source, "Online")
		self.assertAlmostEqual(usd.market_rate, 40.589, places=9)
		self.assertAlmostEqual(usd.buy_rate, round(40.589 * 0.98, 9), places=9)
		self.assertAlmostEqual(usd.sell_rate, round(40.589 * 1.02, 9), places=9)
		self.assertAlmostEqual(self.row("EUR").market_rate, 44.850845, places=9)
		# la llamada: el servicio del BCU, sin redirecciones, con tope de tiempo, 10 días hacia atrás
		args, kwargs = post.call_args
		self.assertEqual(args[0], bcu.BCU_URL)
		self.assertEqual(kwargs["timeout"], 5)
		self.assertIs(kwargs["allow_redirects"], False)
		self.assertEqual(kwargs["headers"]["SOAPAction"], bcu.SOAP_ACTION)
		self.assertIn(b"<cot:FechaDesde>2026-11-03</cot:FechaDesde>", kwargs["data"])
		self.assertIn(b"<cot:FechaHasta>2026-11-13</cot:FechaHasta>", kwargs["data"])
		self.assertIn(b"<cot:item>2222</cot:item>", kwargs["data"])

	def test_the_accountant_changes_side_and_day_without_code(self):
		conf = {"kamra_uy_bcu": {"side": "TCV", "day_offset": 0, "codes": {"USD": 2222}}}
		with patch.dict(frappe.conf, conf), patch("requests.Session.post", _bcu_post()):
			rates, as_of = uruguay.market_rates("UYU")
		self.assertEqual(rates, {"USD": 40.611})
		self.assertEqual(as_of, "2026-11-13")

	def test_a_dollar_home_gets_cross_rates(self):
		with patch("requests.Session.post", _bcu_post()):
			rates, _ = uruguay.market_rates("USD")
		self.assertAlmostEqual(rates["UYU"], 1 / 40.589, places=9)
		self.assertNotIn("USD", rates)

	def test_todays_manual_rate_is_kept(self):
		ledger.upsert_exchange_rate(PROP_UY, "USD", 39.5, 41.5)
		with patch("requests.Session.post", _bcu_post()):
			out = ledger._fetch_rates(PROP_UY)
		self.assertEqual(out["kept_manual"], ["USD"])
		self.assertEqual((self.row("USD").buy_rate, self.row("USD").source), (39.5, "Manual"))
		self.assertEqual(self.row("EUR").source, "Online")

	def test_failures_point_to_the_currency_desk(self):
		import requests

		for post in (_bcu_post(fail=requests.Timeout("read timed out")),
		             _bcu_post(BCU_REPLY.replace(b"<status>1</status>", b"<status>0</status>")),
		             _bcu_post(b"x" * (300 * 1024)),
		             _bcu_post(b"<r><respuestastatus><status>1</status></respuestastatus>"
		                       b"<datoscotizaciones/></r>")):
			with self.subTest(post=post), patch("requests.Session.post", post), \
					self.assertRaises(frappe.ValidationError) as cm:
				ledger._fetch_rates(PROP_UY)
			self.assertIn("type them in on the Currency Desk", str(cm.exception))
		self.assertFalse(frappe.db.exists("Exchange Rate", {"property": PROP_UY}))
