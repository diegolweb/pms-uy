"""112D: «Generar factura» pregunta con qué fecha se hace (el fundador, 2-1-2027; cambia el punto 1 de D-HR-153). Facturas
de verdad ante la DGI: la fecha elegida, SU cotización (D-HR-74) y que la que espera conserve las dos. Contra la base del
banco, el core simulado de `test_factura` y un BCU simulado; es el sábado 2-1-2027 a las 10:00 en Montevideo."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import frappe
from kamra.tests.audit_fixtures import make_room

from kamra_uy.caja import api, factura, rules
from kamra_uy.caja.tests import test_factura as tf
from kamra_uy.caja.tests.test_factura import ADMIN_USER, BUYER, DESK_USER
from kamra_uy.fiscal import api as fiscal_api
from kamra_uy.fiscal import connector, fx, model, sync
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import bcu
from kamra_uy.www import facturas

TODAY, CHOSEN = "2027-01-02", "2026-12-29"
# lo que publicó el BCU: ni el 25-12, ni el 31-12, ni el 1-1
PUBLISHED = {"2026-11-27": "40.1", "2026-11-30": "40.2", "2026-12-24": "40.9", "2026-12-28": "41.1", "2026-12-29": "41.2",
             "2026-12-30": "41.3"}


class DatedCore(tf.KeyedCore):
	"""Como core, dice cuándo lo emitió: hoy, sea cual sea la fecha del comprobante."""

	def _cfe(self, kind, total, **extra):
		return super()._cfe(kind, total, **{"issued_at": f"{TODAY}T13:00:00Z", **extra})

	def request(self, method, url, data=None, headers=None, timeout=None):
		# el tope del e-Ticket cambia el 1 de enero; sin `?date`, el de hoy (112C)
		self.eticket_threshold_uyu = "32117.00" if "?date=2026" in url else "33730.00"
		return super().request(method, url, data=data, headers=headers, timeout=timeout)


class TestFechaDeLaFactura(tf.TestFactura):
	def setUp(self):
		super().setUp()
		for n in (2, 3):  # varias ventas en una prueba, cada una en su habitación
			make_room(PROP, self.rt, f"UYF-10{n}")
		self.core = connector._session.return_value = DatedCore()
		self._stack.enter_context(patch.object(fx, "fiscal_rate", side_effect=tf.ASKS_BCU))
		self.now = datetime(2027, 1, 2, 10, 0)
		self._stack.enter_context(patch.object(fx, "_now", side_effect=lambda _p: self.now))
		self.bcu_down = False
		self._stack.enter_context(patch("kamra_uy.localization.uruguay.bcu_quotes", side_effect=self.quotes))
		self.forget_quotes()
		self.addCleanup(self.forget_quotes)

	@staticmethod
	def forget_quotes() -> None:
		frappe.cache.delete_keys(fx._KEY)

	def quotes(self, codes, since, until):
		if self.bcu_down:
			raise OSError("UT: el BCU no contesta")
		return [bcu.BcuQuote(date.fromisoformat(day), 2225, Decimal(rate), Decimal(rate))
		        for day, rate in PUBLISHED.items() if since <= date.fromisoformat(day) <= until]

	def sale(self, currency: str = "USD", amount: str = "350.00") -> str:
		return self.as_user(DESK_USER, api.save_movement, json.dumps({
			"reservation": self.booking(), "amount": amount, "currency": currency, "payment_method": "Tarjeta",
			"resident": "Sí", "movement_date": TODAY}))["name"]

	def issue(self, name: str, on: str | None = None) -> dict:
		return self.as_user(DESK_USER, factura.generate, name, json.dumps(BUYER), issue_date=on)["invoice"]

	def shown(self, name: str, on: str | None = None) -> dict:
		return self.as_user(DESK_USER, factura.preview, name, json.dumps(BUYER), issue_date=on)["issue"]

	def dated(self, mark: int = 0) -> list[tuple]:
		"""(fecha del comprobante, cotización) de cada CFE pedido a core."""
		return [(b.get("issue_date"), b["fx_rate"]) for b, _h in self.sent()[mark:]]

	def kept(self, name: str) -> list[str | None]:
		return [str(r.issue_date) if r.issue_date else None for r in self.rows(name) if r.status != "Not needed"]

	# --- la fecha y su cotización -------------------------------------------------------------------------------------

	def test_without_a_date_it_is_as_before(self):
		name = self.sale()
		self.assertEqual(self.shown(name), {"date": TODAY, "min": "2026-12-01", "max": TODAY,
		                                    "fx": {"rate": "41.3", "day": "2026-12-30"}})
		inv = self.issue(name)
		[(body, _h)] = self.sent()
		self.assertNotIn("issue_date", body)
		self.assertEqual((body["fx_rate"], inv["invoice_date"], self.kept(name)), ("41.3", TODAY, [None]))

	def test_a_past_date_goes_in_the_invoice_with_its_own_rate(self):
		# el 29, la del 28; el domingo 27, la del jueves 24 (el 25 es feriado); el 1-12, la del 30-11. Ya publicadas: no
		# esperan a las 04:00 de hoy
		self.now = datetime(2027, 1, 2, 1, 0)
		for on, rate, day in ((CHOSEN, "41.1", "2026-12-28"), ("2026-12-27", "40.9", "2026-12-24"),
		                      ("2026-12-01", "40.2", "2026-11-30")):
			with self.subTest(on=on):
				name, mark = self.sale(), len(self.sent())
				self.assertEqual(self.shown(name, on)["fx"], {"rate": rate, "day": day})
				inv = self.issue(name, on)
				self.assertEqual((self.dated(mark), self.kept(name)), ([(on, rate)], [on]))
				self.assertEqual((inv["state"], inv["invoice_date"]), ("issued", on))

	def test_in_pesos_there_is_a_date_and_no_rate(self):
		name = self.sale("UYU", "14000.00")
		self.bcu_down = True
		self.assertEqual(self.shown(name, CHOSEN), {"date": CHOSEN, "min": "2026-12-01", "max": TODAY})
		self.issue(name, CHOSEN)
		self.assertEqual((self.dated(), self.kept(name)), ([(CHOSEN, "1")], [CHOSEN]))

	def test_the_ledger_and_its_export_say_the_chosen_date(self):
		name = self.sale()
		self.issue(name, CHOSEN)
		self.assertEqual(str(frappe.db.get_value(rules.DOCTYPE, name, "invoice_date")), CHOSEN)
		[row] = self.as_user(ADMIN_USER, api.list_movements, date_from=TODAY, date_to=TODAY, q=name)["rows"]
		self.assertEqual(row["invoice"]["invoice_date"], CHOSEN)
		self.as_user(ADMIN_USER, api.export_movements, fmt="csv", date_from=TODAY, date_to=TODAY, q=name)
		head, line = [ln.split(";") for ln in bytes(frappe.local.response["filecontent"]).decode("utf-8-sig").splitlines()
		              if ln.startswith((name, "Número"))]
		self.assertEqual(line[head.index("Fecha de facturación")], CHOSEN)

	def test_the_e_ticket_threshold_is_the_one_of_the_date(self):
		name = self.sale("UYU", "36300.00")  # 33.000 netos: pasa el tope de diciembre y no el de enero

		def needs(on: str | None) -> list[str]:
			return self.as_user(DESK_USER, factura.preview, name, issue_date=on)["needs"]
		for on, asks in ((CHOSEN, True), (None, False), (TODAY, False), ("2026-12-31", True)):  # cada año guarda el suyo
			with self.subTest(on=on):
				self.assertEqual("doc" in needs(on), asks)
		with self.assertRaises(frappe.ValidationError):
			self.as_user(DESK_USER, factura.generate, name, issue_date=CHOSEN)
		self.assertEqual(self.rows(name), [])
		# core no contesta: el último que dio para ese año
		for year in ("2026", "2027"):
			frappe.cache.delete_value(f"kamra_uy:eticket_threshold:{PROP}:{year}")
		self.core.down = True
		self.assertEqual([str(connector.eticket_threshold(PROP, on)) for on in (CHOSEN, TODAY)], ["32117.00", "33730.00"])

	# --- lo que no se admite ------------------------------------------------------------------------------------------

	def test_the_server_refuses_a_date_to_come_or_too_old(self):
		name = self.sale()
		for on in ("2027-01-03", "2026-11-30", "2026-13-01", "20261229", "29/12/2026"):
			for call in (self.shown, self.issue):
				with self.subTest(on=on, call=call.__name__), self.assertRaises(factura.Unprocessable):
					call(name, on)
		self.assertEqual((self.sent(), self.rows(name)), ([], []))
		# a las 23:30 del 31, el 1 de enero aún no llegó: manda el reloj de Montevideo
		self.now = datetime(2026, 12, 31, 23, 30)
		with self.assertRaises(factura.Unprocessable):
			self.issue(name, "2027-01-01")
		self.assertEqual(self.issue(name, "2026-11-01")["state"], "pending")  # el día 1 del mes anterior vale; sin BCU de entonces, espera

	def test_a_second_click_never_makes_another_even_with_another_date(self):
		name = self.sale()
		self.issue(name, CHOSEN)
		for on in (CHOSEN, "2026-12-30", None):
			with self.subTest(on=on), self.assertRaises(rules.CajaConflict):
				self.issue(name, on)
		self.assertEqual((self.dated(), len(self.core.cfes)), ([(CHOSEN, "41.1")], 1))

	# --- la que espera ------------------------------------------------------------------------------------------------

	def test_one_that_waits_keeps_its_date_and_its_rate_when_it_goes_out(self):
		"""Sin cotización, con core caído al calcular y con core caído al mandarla: sale otro día, hasta con la fecha ya fuera
		de lo que se puede elegir, con la suya."""
		for why in ("cotización", "core", "envío"):
			with self.subTest(why=why):
				self.now = datetime(2027, 1, 2, 10, 0)
				self.forget_quotes()
				name, mark = self.sale(), len(self.sent())
				self.bcu_down, self.core.down = why == "cotización", why == "core"
				if why == "envío":
					with self.refusing(f"caja:{name}:F1", status=503):
						inv = self.issue(name, CHOSEN)
					mark = len(self.sent())
				else:
					inv = self.issue(name, CHOSEN)
				self.assertEqual((inv["state"], inv["invoice_date"], self.kept(name)), ("pending", CHOSEN, [CHOSEN]))
				self.bcu_down = self.core.down = False
				self.now = datetime(2027, 2, 10, 10, 0)
				self.forget_quotes()
				sync.sweep()
				self.assertEqual(self.dated(mark)[-1], (CHOSEN, "41.1"))
				[row] = [r for r in self.rows(name) if r.status != "Not needed"]
				self.assertEqual((row.status, str(row.issue_date)), ("Sent", CHOSEN))
				self.assertEqual(str(frappe.db.get_value(rules.DOCTYPE, name, "invoice_date")), CHOSEN)

	def test_one_that_stopped_is_offered_again_with_the_date_it_had(self):
		name = self.sale()
		self.core.down = True
		self.issue(name, CHOSEN)
		self.core.down = False
		[row] = self.rows(name)
		frappe.db.set_value("UY CFE", row.name, {"status": "Needs attention", "error": "UT"})
		self.assertEqual(self.shown(name)["date"], CHOSEN)
		self.now = datetime(2027, 2, 10, 10, 0)  # ya no se puede elegir: la de hoy
		self.assertEqual(self.shown(name)["date"], "2027-02-10")

	# --- la venta en dos facturas ---------------------------------------------------------------------------------------

	def test_the_two_invoices_of_a_sale_carry_the_same_date(self):
		for down in (False, True):
			with self.subTest(down=down):
				name, mark = self.crossing(), len(self.sent())
				self.core.down = down
				self.issue(name, CHOSEN)
				if down:
					self.core.down = False
					self.now = datetime(2027, 1, 5, 10, 0)
					sync.sweep()
					self.now = datetime(2027, 1, 2, 10, 0)
				self.assertEqual(self.dated(mark), [(CHOSEN, "41.1")] * 3)  # la pedida entera y sus dos partes
				self.assertEqual(self.kept(name), [CHOSEN, CHOSEN])

	def test_the_missing_one_takes_the_date_of_the_first(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F3"):
			self.issue(name, CHOSEN)
		self.now = datetime(2027, 2, 10, 10, 0)  # la de la otra vale aunque ya no se pudiera elegir
		offered = self.shown(name)
		self.assertEqual((offered["date"], offered["min"], offered["fx"]),
		                 (CHOSEN, CHOSEN, {"rate": "41.1", "day": "2026-12-28"}))
		with self.assertRaises(factura.Unprocessable):
			self.issue(name, "2026-12-30")  # ni la de la otra ni una que se pueda elegir
		mark = len(self.sent())
		self.issue(name, offered["date"])
		self.assertEqual((self.dated(mark), self.kept(name)), ([(CHOSEN, "41.1")], [CHOSEN, CHOSEN]))

	def test_the_missing_one_waiting_for_its_rate_keeps_the_date_of_the_first(self):
		name = self.crossing()
		with self.refusing(f"caja:{name}:F3"):
			self.issue(name, CHOSEN)
		self.forget_quotes()
		self.bcu_down = True
		self.issue(name)  # sin decirla, también la de la primera
		self.bcu_down = False
		self.now = datetime(2027, 1, 5, 10, 0)
		self.forget_quotes()
		mark = len(self.sent())
		sync.sweep()
		self.assertEqual((self.dated(mark), self.kept(name)), ([(CHOSEN, "41.1")], [CHOSEN, CHOSEN]))

	# --- la nota de crédito y el número a mano --------------------------------------------------------------------------

	def test_the_credit_note_keeps_its_own_day_and_cites_the_date_of_its_invoice(self):
		name = self.sale()
		self.issue(name, CHOSEN)
		out = self.as_user(ADMIN_USER, factura.credit_note, name, "350.00", "UT", guest_in_hand="0")
		[note] = out["credit_notes"]
		self.assertEqual(note["date"], TODAY)
		[(_m, _p, body, _h)] = [c for c in self.core.calls if c[1].endswith("/credit-note")]
		self.assertNotIn("issue_date", body)
		[invoice] = [r for r in self.rows(name) if r.kind == "Original"]
		self.assertTrue(model.corrects(invoice).endswith("29/12/2026"), model.corrects(invoice))

	def test_the_waiting_list_says_the_date_to_make_it_with(self):
		"""/facturas dice con qué hacerla en el portal: la cotización que enseña es la de la fecha elegida, no la de hoy."""
		self.core.contingency = True
		name = self.sale()
		uy_cfe = self.issue(name, CHOSEN)["uy_cfe"]
		[item] = [i for i in fiscal_api.pending(PROP)["items"] if i["name"] == uy_cfe]
		self.assertEqual(item["date"], CHOSEN)
		facturas._as_read(PROP, item)
		self.assertEqual(item["date"], "29/12/2026")
		source = Path(frappe.get_app_path("kamra_uy", "www", "facturas.html")).read_text(encoding="utf-8")
		page = frappe.render_template(source.split("{% block page_content %}")[1].split("{% endblock %}")[0],
		                              {"property": PROP, "items": [item], "admin": True, "vias": facturas.VIAS, "csrf_token": ""})
		self.assertIn("Fecha de la factura: 29/12/2026", page)

	def test_a_number_from_the_portal_brings_its_own_date(self):
		self.core.contingency = True
		name = self.sale()
		inv = self.issue(name, CHOSEN)
		self.assertEqual(inv["invoice_date"], CHOSEN)
		out = self.as_user(ADMIN_USER, factura.record_manual, inv["uy_cfe"], "A", "123", "2026-12-30")
		self.assertEqual(out["invoice"]["invoice_date"], "2026-12-30")


for _name in [n for n in dir(tf.TestFactura) if n.startswith("test")]:
	if _name not in vars(TestFechaDeLaFactura):
		setattr(TestFechaDeLaFactura, _name, None)  # las de su clase, en su módulo y no otra vez aquí
del _name
