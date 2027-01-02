"""La cotización de la factura (HR-348, D-HR-74 respuesta 7): el dólar billete comprador del BCU del día hábil anterior,
pedida al BCU y nunca tomada del Exchange Rate de la caja; sin ella el CFE espera y sale solo."""

import time
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from unittest.mock import patch

import frappe
from kamra import api as api_kamra
from kamra import folio, ledger, settings
from kamra.tests.audit_fixtures import d, make_reservation

from kamra_uy.fiscal import api, connector, fx, sync
from kamra_uy.fiscal.tests.test_connector import FiscalCase
from kamra_uy.localization.tests.test_uruguay_pack import _bcu_post
from kamra_uy.payments.tests.fixtures import PROP

# la respuesta real del BCU del martes 24-11-2026 a las 16:42 (del 19 al 23; del 24 todavía nada)
LIVE = (Path(__file__).resolve().parents[3] / "tests" / "unit" / "uy" / "fixtures"
        / "bcu-cotizaciones-2026-11-24.xml").read_bytes()
TUESDAY_3PM = datetime(2026, 11, 24, 15, 0)
# la misma respuesta cuando el BCU ya publicó, tarde, la del martes 24
LATE = LIVE.replace(b"\t\t\t\t</datoscotizaciones>", b"\t\t\t\t\t<datoscotizaciones.dato xmlns=\"Cotiza\"><Fecha>2026-11-24</Fecha>"
                    b"<Moneda>2225</Moneda><Nombre>DLS. USA BILLETE</Nombre><CodigoISO>DLS.</CodigoISO><Emisor>ESTADOS "
                    b"UNIDOS</Emisor><TCC>40.800000</TCC><TCV>40.800000</TCV><ArbAct>1.000000</ArbAct>"
                    b"<FormaArbitrar>0</FormaArbitrar></datoscotizaciones.dato>\n\t\t\t\t</datoscotizaciones>")


class FxCase(FiscalCase):
	def setUp(self):
		super().setUp()
		self.now = self._stack.enter_context(patch.object(fx, "_now", return_value=TUESDAY_3PM))
		for key in ("kamra_uy:fx_fiscal", "kamra:fx_market:", "kamra:fx_not_offered:"):
			frappe.cache.delete_keys(key)
			self.addCleanup(frappe.cache.delete_keys, key)

	def bcu(self, up: bool = True, body: bytes = LIVE):
		import requests

		return patch("requests.Session.post", _bcu_post(body) if up else _bcu_post(fail=requests.ConnectionError("no route")))


class TestTheInvoiceRate(FxCase):
	def test_it_is_the_bcu_billete_buyer_rate_of_the_previous_business_day_not_the_desk_row(self):
		# FiscalCase deja en la caja un cambio tecleado a mano de 40 pesos por dólar (Manual): la factura no lo mira
		settings.write_kv(PROP, "fx_margin_pct", 2)
		with self.bcu() as post:
			self.assertEqual(fx.fiscal_rate(PROP, "USD"), fx.FiscalRate(Decimal("40.721000"), datetime(2026, 11, 23).date()))
			self.assertEqual(fx.quote(PROP, "USD"), ("40.721", "2026-11-23"))
			# un lunes: la del viernes
			self.assertEqual(fx.quote(PROP, "USD", "2026-11-23"), ("40.629", "2026-11-20"))
			self.assertEqual(fx.quote(PROP, "UYU"), ("1", None))
		body = post.call_args_list[0].kwargs["data"]
		self.assertIn(b"<cot:item>2225</cot:item>", body)
		self.assertNotIn(b"<cot:item>2222</cot:item>", body)
		self.assertIn(b"<cot:FechaHasta>2026-11-23</cot:FechaHasta>", body)
		# la del 24 ya está guardada: no se vuelve a preguntar
		with self.bcu() as again:
			self.assertEqual(fx.rate(PROP, "USD"), "40.721")
		again.assert_not_called()

	def test_without_the_bcu_there_is_no_rate_and_nothing_asks_to_type_it(self):
		with self.bcu(up=False) as post:
			self.assertIsNone(fx.fiscal_rate(PROP, "USD"))
			with self.assertRaises(connector.FiscalError) as cm:
				fx.quote(PROP, "USD")
			self.assertIsInstance(cm.exception, fx.FxPendingError)
		self.assertEqual(str(cm.exception), fx.FX_PENDING)
		self.assertNotIn("cárgue", fx.FX_PENDING.lower())
		self.assertNotIn("finanzas", fx.FX_PENDING.lower())
		# un BCU caído se vuelve a preguntar al cabo de unos minutos, no en cada pantalla
		self.assertEqual(post.call_count, 1)
		with self.bcu(up=False):
			self.assertIn("el BCU no contestó", fx.diagnose(PROP)["reason"])

	def test_before_4_am_after_a_weekday_without_a_quote_it_waits(self):
		# miércoles 25 a las 03:59 sin la del martes 24: puede que el BCU no la haya publicado; desde las 04:00, feriado
		self.now.return_value = datetime(2026, 11, 25, 3, 59)
		with self.bcu():
			self.assertIsNone(fx.fiscal_rate(PROP, "USD", "2026-11-25"))
		frappe.cache.delete_keys("kamra_uy:fx_fiscal")
		self.now.return_value = datetime(2026, 11, 25, 4, 0)
		with self.bcu():
			self.assertEqual(fx.quote(PROP, "USD", "2026-11-25"), ("40.721", "2026-11-23"))

	def test_the_holiday_quote_taken_in_the_morning_stays_while_the_bcu_does_not_answer(self):
		# 77A: de 17:00 a 18:30 el BCU no contesta; la que saltó el feriado se perdía a los 5 minutos y la factura esperaba
		self._stack.enter_context(patch.object(fx, "MISS_TTL", 1))
		day, taken = "2026-11-25", ("40.721", "2026-11-23")
		self.now.return_value = datetime(2026, 11, 25, 9, 0)
		with self.bcu():
			self.assertEqual(fx.quote(PROP, "USD", day), taken)
		time.sleep(1.2)
		self.now.return_value = datetime(2026, 11, 25, 17, 30)
		with self.bcu(up=False) as post:
			self.assertEqual(fx.quote(PROP, "USD", day), taken)
			self.assertEqual(fx.quote(PROP, "USD", day), taken)
			self.assertEqual(post.call_count, 1)  # se le pregunta como mucho cada MISS_TTL
			self.assertEqual(fx.stored_rate(PROP, "USD", day), Decimal("40.721"))
			# el diagnóstico pregunta siempre, dice qué pasa y no la pierde
			told = fx.diagnose(PROP)
			self.assertEqual((told["rate"], told["bcu_day"]), ("40.721000", "2026-11-23"))
			self.assertIn("el BCU no contestó", told["reason"])
			self.assertEqual(post.call_count, 2)
		time.sleep(1.2)
		# tarda más de lo que se le espera: tampoco se pierde
		with patch("kamra_uy.localization.uruguay.bcu_quotes", side_effect=lambda *a: time.sleep(1)):
			self.assertEqual(fx.quote(PROP, "USD", day, within=0.1), taken)
		time.sleep(1.2)
		with self.bcu(body=LATE):
			self.assertEqual(fx.quote(PROP, "USD", day), ("40.8", "2026-11-24"))

	def test_a_shorter_answer_never_replaces_the_quote_taken_with_an_older_one(self):
		# revisión 77: tomada la del 24, una respuesta que se queda en el 23 no la cambia
		day, late = "2026-11-25", ("40.8", "2026-11-24")
		self.now.return_value = datetime(2026, 11, 25, 9, 0)
		with self.bcu(body=LATE):
			self.assertEqual(fx.quote(PROP, "USD", day), late)
		with self.bcu():
			self.assertEqual(fx.diagnose(PROP)["bcu_day"], late[1])
			self.assertEqual(fx.quote(PROP, "USD", day), late)

	def test_a_quote_the_bcu_publishes_late_replaces_the_holiday_one_at_the_next_sweep(self):
		# HR-355: la del lunes 23 se tomó el miércoles a las 04:00 porque el martes 24 no tenía cotización (¿feriado?); si
		# el BCU publica tarde la del 24, la factura pasa a esa al volver a mirar, no al cabo de los 7 días de HIT_TTL
		self._stack.enter_context(patch.object(fx, "MISS_TTL", 1))
		self.now.return_value = datetime(2026, 11, 25, 3, 0)
		with self.bcu():
			self.assertIsNone(fx.fiscal_rate(PROP, "USD", "2026-11-25"))
		time.sleep(1.2)
		self.now.return_value = datetime(2026, 11, 25, 4, 0)
		with self.bcu():
			self.assertEqual(fx.quote(PROP, "USD", "2026-11-25"), ("40.721", "2026-11-23"))
		time.sleep(1.2)
		with self.bcu(body=LATE) as post:
			self.assertEqual(fx.quote(PROP, "USD", "2026-11-25"), ("40.8", "2026-11-24"))
			# y esa, la del día hábil anterior, sí se guarda: no se vuelve a preguntar
			time.sleep(1.2)
			self.assertEqual(fx.quote(PROP, "USD", "2026-11-25"), ("40.8", "2026-11-24"))
		self.assertEqual(post.call_count, 1)


class TestTheDeskRate(FxCase):
	"""HR-466 (D-HR-127): los pesos del mostrador son los de la web y la factura, al céntimo y con el mismo día del BCU."""

	def setUp(self):
		super().setUp()
		frappe.db.delete("Exchange Rate", {"property": PROP})
		frappe.db.delete("Property Setting", {"property": PROP, "setting_key": ["like", "fx_%"]})
		settings.write_kv(PROP, "fx_currencies", "UYU")
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		self.day("2026-11-24")
		self.folio = folio.open_folio(self.stay())

	def day(self, day: str):
		for where in ("kamra_uy.localization.uruguay.nowdate", "kamra.ledger.nowdate"):
			self._stack.enter_context(patch(where, return_value=day))

	def hourly(self, body: bytes = LIVE):
		with self.bcu(body=body):
			return ledger._fetch_rates(PROP, only_missing=True)

	def test_the_desk_the_web_and_the_invoice_give_the_same_pesos(self):
		self.hourly()
		with self.bcu():
			invoice = fx.fiscal_rate(PROP, "USD").rate
		self.assertEqual(invoice, Decimal("40.721"))
		desk = ledger.payment_rate(PROP, "UYU")["rate"]
		for dollars in ("100", "297", "1120", "1233.33", "0.01", "7890.45"):
			with self.subTest(dollars=dollars):
				# la web: céntimos por la cotización, la mitad hacia arriba (services/core/src/payments/fx.ts, convertCents)
				web = (Decimal(dollars) * invoice).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
				self.assertEqual(Decimal(str(ledger.home_to_fx(dollars, desk))), web)
				self.assertEqual(ledger.fx_to_home(web, desk), float(dollars))
		# hasta la cuenta: lo que enseña en pesos, cobrado en billetes, la salda en dólares
		api_kamra.add_folio_charge(self.folio, "Laundry", "Lavandería", 297, gst_rate=22)
		due = frappe.db.get_value("Folio", self.folio, "balance")
		self.assertGreater(due, 0)
		pesos = ledger.folio_in_currency(self.folio, "UYU")["balance"]
		self.assertEqual(Decimal(str(pesos)), (Decimal(str(due)) * invoice).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
		api_kamra.add_folio_payment(self.folio, "Cash", pesos, currency="UYU")
		self.assertEqual(frappe.db.get_value("Folio", self.folio, "balance"), 0)

	def test_a_rate_with_the_old_margin_is_put_right_and_what_was_paid_with_it_stays(self):
		old = round(1 / 40.721 * 0.98, 9)
		frappe.get_doc({"doctype": "Exchange Rate", "property": PROP, "currency": "UYU", "source": "Online",
		                "rate_date": ledger.get_business_date(PROP), "buy_rate": old, "sell_rate": old,
		                "market_rate": round(1 / 40.721, 9)}).insert(ignore_permissions=True)
		api_kamra.add_folio_payment(self.folio, "Cash", 4000, currency="UYU")
		before = frappe.db.get_value("Folio", self.folio, ["balance", "payments_total"])
		self.hourly()
		self.assertAlmostEqual(ledger.payment_rate(PROP, "UYU")["rate"], 1 / 40.721, places=8)
		doc = frappe.get_doc("Folio", self.folio)
		doc.save(ignore_permissions=True)
		self.assertEqual((doc.balance, doc.payments_total), before)
		self.assertEqual((doc.payments[-1].fx_amount, doc.payments[-1].exchange_rate, doc.payments[-1].amount),
		                 (4000, old, ledger.fx_to_home(4000, old)))

	def test_past_midnight_the_desk_takes_the_new_quote_though_the_business_date_stands(self):
		self.hourly()
		self.day("2026-11-25")  # la auditoría nocturna aún no pasó: la fecha del hotel es la misma
		self.hourly(LATE)
		self.assertAlmostEqual(ledger.payment_rate(PROP, "UYU")["rate"], 1 / 40.8, places=8)
		self.assertEqual(frappe.db.count("Exchange Rate", {"property": PROP}), 1)

	def test_a_booking_is_paid_in_pesos_from_its_own_panel(self):
		self.hourly()
		booking = make_reservation(PROP, self.rt, d(5), d(7), status="Pending Payment")
		pesos = ledger.home_to_fx(booking.amount_after_tax, ledger.payment_rate(PROP, "UYU")["rate"])
		out = api_kamra.record_advance(booking.name, pesos, mode="Cash", currency="UYU")
		booking.reload()
		self.assertEqual((out["status"], booking.advance_paid, out["deposit"]["due"]),
		                 ("Confirmed", booking.amount_after_tax, 0))
		row = frappe.get_doc("Folio", out["folio"]).payments[-1]
		self.assertEqual((row.mode, row.currency, row.fx_amount, row.payment_kind), ("Foreign Cash", "UYU", pesos, "Advance"))

	def test_without_the_bcu_the_desk_and_caja_mayor_use_the_same_last_kept_quote(self):
		# 2-ene-2027: el BCU calla desde la víspera y el día de Kamra cambia sin su fila. Recepción sigue con la última
		# guardada, los mismos pesos que los saldos de Caja Mayor, y dice de qué día del BCU es
		self.hourly()
		with self.bcu():
			fx.fiscal_rate(PROP, "USD", "2026-11-24")
		frappe.db.set_value("Exchange Rate", {"property": PROP}, "rate_date", "2026-11-24")
		later = "2026-11-26"
		with patch("kamra.ledger.get_business_date", return_value=later), self.bcu(up=False):
			shown = ledger.rate_to_show(PROP)
			self.assertEqual((shown["last_kept"], shown["rate_date"]), (True, "2026-11-24"))
			self.assertEqual((shown["rate_source"], shown["source_date"]), ("BCU", "2026-11-23"))
			known = fx.last_known(PROP, "USD", later)
			self.assertEqual(known, Decimal("40.721"))
			for dollars in ("100", "297", "1233.33", "7890.45"):
				with self.subTest(dollars=dollars):
					pesos = (Decimal(dollars) * known).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
					self.assertEqual(Decimal(str(ledger.home_to_fx(dollars, shown["rate"]))), pesos)


class TestTheCfeWaitsForTheRate(FxCase):
	def setUp(self):
		super().setUp()
		# el cableado de HR-346: connector.fx_quote → fx.quote
		self._stack.enter_context(patch.object(connector, "fx_quote", fx.quote))

	def test_the_cfe_waits_for_the_bcu_and_goes_out_on_its_own(self):
		with self.bcu(up=False):
			res = self.stay()
			out = connector.process_reservation(res.name)
		self.assertEqual(out, {"sent": 0, "pending": 1, "attention": 0})
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])
		self.assertEqual([t.error for t in self.waiting(res)], [fx.FX_PENDING])

		frappe.cache.delete_keys("kamra_uy:fx_fiscal")
		with self.bcu():
			sync.sweep()
		self.assertEqual(self.waiting(res), [])
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual((sent["currency"], sent["fx_rate"]), ("USD", "40.721"))
		# y el check-in dice de qué día es la cotización
		with self.bcu():
			notes = [o["note"] for o in api.invoice_currency(res.name)["options"]]
		self.assertTrue(all("cotización del BCU del 23-11-2026" in n for n in notes), notes)


class TestTheDeskLoadsThePeso(FxCase):
	def test_a_dollar_property_in_uruguay_gets_the_peso_from_the_daily_load(self):
		# HR-348: en una propiedad en dólares el peso es la moneda extranjera de la caja; antes no estaba en la lista y
		# la carga diaria no lo traía nunca
		frappe.db.delete("Exchange Rate", {"property": PROP})
		frappe.db.delete("Property Setting", {"property": PROP, "setting_key": ["like", "fx_%"]})
		settings.write_kv(PROP, "fx_auto_fetch", 1)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		self.assertEqual(settings.list_setting(PROP, "fx_currencies"), ["UYU", "ARS", "BRL", "EUR"])
		with self.bcu(), patch("kamra_uy.localization.uruguay.nowdate", return_value="2026-11-24"), \
				patch("frappe.db.commit"):
			ledger.auto_fetch_exchange_rates()
		row = frappe.db.get_value("Exchange Rate", {"property": PROP, "currency": "UYU"},
		                          ["market_rate", "source"], as_dict=True)
		self.assertEqual(row.source, "Online")
		self.assertAlmostEqual(row.market_rate, 1 / 40.721, places=9)
