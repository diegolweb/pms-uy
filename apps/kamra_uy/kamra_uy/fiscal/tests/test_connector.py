"""El conector fiscal de Kamra (HR-28) contra Kamra de verdad y un core simulado: IVA 0 y CFE en el check-in de un
no residente con la copia del documento, core caído sin parar a recepción, ajuste al cerrar, nota de crédito al anular,
aviso cfe.updated, bloque CFE del folio, el descuento de la estancia repartido por noches (HR-235) y la seña cobrada
antes de la llegada, con su recibo y sin CFE hasta el check-in (HR-125)."""

import base64
import io
import json
import os
import uuid
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.utils import add_days
from kamra import api as kamra_api
from kamra import checkin as kamra_checkin
from kamra.authz import act_as
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	ensure_user,
	make_guest,
	make_reservation,
	make_room,
	make_room_type,
)
from PIL import Image

from kamra_uy.fiscal import api, connector, forfeit, fx, model, sync, texts, webhook
from kamra_uy.payments.tests.fixtures import CODE, PROP, SECRET, gateway_settings, make_uy_property, signed

CORE = "http://core.test"
# domingo de Pascua de los años que usan las pruebas: los vectores de services/core/src/fiscal/iva/season.ts (HR-234),
# que es quien decide de verdad la alta temporada (16-nov al domingo de Pascua, los dos inclusive)
EASTER = {"2025": "04-20", "2026": "04-05", "2027": "03-28"}


def high_season(day: str) -> bool:
	month_day = day[5:]
	return month_day >= "11-16" or month_day <= EASTER[day[:4]]


class _Resp:
	def __init__(self, status: int, body: dict):
		self.status_code = status
		self.content = json.dumps(body).encode()


class FakeCore:
	"""Lo que contesta core (HR-25 y HR-26) para lo que usa el conector."""

	def __init__(self):
		self.calls, self.cfes, self.by_key, self.down, self.seq = [], {}, {}, False, 0
		# HR-447: la clave de Kamra sin `fiscal:write`
		self.forbidden = False
		# sin Gsoft conectado (HR-304): core guarda cada CFE en contingencia, sin serie ni número
		self.contingency = False
		# por qué, como lo dice core; con Gsoft conectado que no contesta, «provider_unavailable» (71G)
		self.contingency_code = "provider_not_configured"
		# al apuntar un número a mano, lo que Gsoft dijo de ese CFE (71G): «unverified», no se sabe; «issued», ya lo emitió
		self.manual = None
		# la alta temporada (D-HR-40, Decreto 267/001): el consumidor final que no está exento paga el 10 % solo en sus
		# noches. `season`, las noches de temporada a mano; `seasons`, el calendario de verdad (high_season, HR-235);
		# sin ninguno de los dos, todas las noches lo son
		self.season: set[str] | None = None
		self.seasons = False
		# HR-345: lo que no se emite en un solo comprobante responde 422 split_required (aquí, líneas de más de un
		# motivo); Kamra manda cada parte por separado (HR-346)
		self.split = False
		# HR-545: el tope del e-Ticket que da core (GET /v1/fiscal/cfe/eticket-threshold)
		self.eticket_threshold_uyu = "32117.00"

	def _high_season(self, day: str) -> bool:
		if self.season is not None:
			return day in self.season
		return not self.seasons or high_season(day)

	def _rate(self, guest: dict, buyer: dict, day: str) -> tuple[str, str, str]:
		# D-HR-179 (HR-269): con RUT uruguayo es una empresa uruguaya y paga el 10 todo el año, aunque el huésped sea
		# extranjero (las reglas de no residente de iva-rules.uy.yaml piden `buyer: [consumer]`); la agencia del MINTUR,
		# que core exime fuera de la alta temporada, aquí es un RUT más
		if buyer.get("type") == "rut":
			return "10", "residente_hospedaje", "minimum"
		# D-HR-74 (HR-344): sin RUT manda el país del documento, no dónde vive; el documento extranjero con su copia es
		# exportación (también la empresa extranjera con su identificación fiscal, que no tiene RUT: D-HR-180)
		document = guest.get("document") or {}
		if document.get("country") not in (None, "UY") and document.get("copy_on_file"):
			return "0", "no_residente", "export_and_assimilated"
		if not self._high_season(day):
			return "0", "hospedaje_fuera_temporada", "exempt"
		return "10", "residente_hospedaje", "minimum"

	@staticmethod
	def _negative_rate(lines: list[dict]) -> bool:
		"""Core no emite un CFE si un descuento deja en negativo el total de una tasa (fiscal/cfe/compute.ts)."""
		totals: dict[str, float] = {}
		for ln in lines:
			totals[ln["rate"]] = totals.get(ln["rate"], 0) + float(ln["unit_amount"]) * float(ln["quantity"])
		return any(total < -0.005 for total in totals.values())

	def paths(self, method: str = "POST") -> list[str]:
		return [p for m, p, _b, _h in self.calls if m == method]

	def bodies(self, path: str) -> list[dict]:
		return [b for _m, p, b, _h in self.calls if p == path]

	def _cfe(self, kind: str, total, **extra) -> dict:
		self.seq += 1
		now = f"2026-12-20T15:00:{self.seq:02d}Z"
		cfe = {"cfe_id": str(uuid.uuid4()), "status": "issued", "kind": kind, "serie": "A", "number": str(self.seq),
		       "cae": "90123456789", "security_code": "aB3dE5", "cae_range": {"from": "1", "to": "1000"},
		       "cae_expires_on": "2027-12-31", "qr_url": f"https://www.dgi.gub.uy/ctdcfe?n={self.seq}",
		       "created_at": now, "updated_at": now, "currency": "USD", "total": f"{total:.2f}", **extra}
		# HR-316: el CFE va en la moneda que pidió Kamra; la nota de crédito, en la de su CFE (como core)
		if self.contingency:
			cfe.update(status="contingency", serie=None, number=None, cae=None, security_code=None, qr_url=None,
			           contingency_since=now, error={"code": self.contingency_code, "message": "UT"})
		self.cfes[cfe["cfe_id"]] = cfe
		return cfe

	def request(self, method, url, data=None, headers=None, timeout=None):
		path = url[len(CORE):]
		body = json.loads(data) if data else None
		self.calls.append((method, path, body, headers or {}))
		if self.down:
			raise OSError("core is down")
		if self.forbidden and path.startswith("/v1/fiscal/"):
			return _Resp(403, {"code": "forbidden", "status": 403, "title": "x", "type": "about:blank", "request_id": "r"})
		key = (headers or {}).get("Idempotency-Key")
		if key and key in self.by_key:
			return _Resp(202, self.by_key[key])
		if method == "GET" and path.partition("?")[0] == "/v1/fiscal/cfe/eticket-threshold":
			# HR-545: el de services/core/config/cfe.uy.yaml (5000 UI × 6.4234)
			return _Resp(200, {"threshold_ui": "5000", "ui_value": "6.4234", "ui_year_close": 2025,
			                   "threshold_uyu": self.eticket_threshold_uyu})
		if path == "/v1/fiscal/iva/determine":
			out = []
			for ln in body["lines"]:
				rate, reason, category = self._rate(body["guest"], body.get("buyer") or {}, ln["date"])
				out.append({"line_id": ln["line_id"], "rate": rate, "reason_code": reason, "rule_id": reason,
				            "legal_ref": "x", "pending_accountant": True, "tax_category": category, "sources": []})
			return _Resp(200, {"rules_version": "test-1", "lines": out})
		if path == "/v1/fiscal/cfe" and method == "POST" and self._negative_rate(body["lines"]):
			return _Resp(422, {"code": "validation_failed", "status": 422, "title": "x", "type": "about:blank",
			                   "request_id": "r", "errors": [{"path": "/body/lines", "message":
			                                                  "un descuento no puede dejar en negativo el total de una tasa"}]})
		own = "e-factura" if (body or {}).get("buyer", {}).get("type") == "rut" else "e-ticket"
		reasons = {ln["reason_code"] for ln in body["lines"]} if path == "/v1/fiscal/cfe" and method == "POST" else set()
		if self.split and len(reasons) > 1:
			parts = [{"type": "e-factura-exportacion" if r == "no_residente" else own,
			          "line_ids": [ln["line_id"] for ln in body["lines"] if ln["reason_code"] == r]} for r in sorted(reasons)]
			return _Resp(422, {"code": "validation_failed", "status": 422, "title": "x", "type": "about:blank",
			                   "request_id": "r", "errors": [{"path": "/body/lines", "message": "en dos comprobantes",
			                                                  "reason": "split_required", "parts": parts}]})
		if path == "/v1/fiscal/cfe" and method == "POST":
			total = sum(float(ln["unit_amount"]) * float(ln["quantity"]) for ln in body["lines"])
			# la e-Factura de Exportación lleva solo exportación (HR-345)
			kind = "e-factura-exportacion" if reasons == {"no_residente"} else own
			out = self._cfe("original", total, type=kind, folio=body["folio"], invoice_number=body["invoice_number"],
			                currency=body["currency"])
		elif path.endswith("/credit-note"):
			original = self.cfes[path.split("/")[4]]
			total = sum(float(ln["amount"]) for ln in body.get("lines") or []) or float(original["total"])
			out = self._cfe("credit_note", total, type=f"nc-{original['type']}", references_cfe_id=original["cfe_id"],
			                currency=original["currency"])
		elif path.endswith("/manual-issue") and self.manual == "unverified" and not body.get("unverified_ok"):
			return _Resp(409, {"code": "cfe_unverified", "status": 409, "title": "x", "type": "about:blank", "request_id": "r",
			                   "detail": "Si ya salió, quedará dos veces ante la DGI."})
		elif path.endswith("/manual-issue") and self.manual == "issued":
			out = self.cfes[path.split("/")[4]]
			out.update(status="issued", issued_via="provider", serie="A", number="7", contingency_since=None, error=None,
			           issued_at="2026-12-20T15:01:00Z")
		elif path.endswith("/manual-issue"):
			out = self.cfes[path.split("/")[4]]
			out.update(status="issued", issued_via=body["via"], serie=body["serie"], number=body["number"],
			           issued_at=body["issued_at"], contingency_since=None)
		elif method == "GET" and path.startswith("/v1/fiscal/cfe/"):
			return _Resp(200, self.cfes[path.split("/")[4]])
		else:
			return _Resp(404, {"code": "not_found", "status": 404, "title": "x", "type": "about:blank",
			                   "request_id": "r"})
		if key:
			self.by_key[key] = out
		return _Resp(202, out)


class FiscalCase(AuditTestCase):
	properties = (PROP,)
	# HR-316: las pruebas de antes facturan en dólares, caiga hoy donde caiga en la temporada; TestInvoiceCurrency
	# usa la propuesta de verdad
	invoice_in: str | None = "USD"

	def setUp(self):
		super().setUp()
		# Kamra 2.8 (#649): check_in rechaza una llegada posterior a «hoy» (kamra.checkin.early_arrival_to); el
		# calendario de las pruebas también vale ahí (HR-319)
		self.at(d(0), "kamra.checkin")
		# estas pruebas son del camino de la reserva, que D-HR-153 deja tras el interruptor (model.AUTO_CFE = False)
		self._stack.enter_context(patch.object(model, "AUTO_CFE", True))
		if self.invoice_in:
			self._stack.enter_context(patch.object(model, "proposed_currency", return_value=self.invoice_in))
		make_uy_property()
		self.rt = make_room_type(PROP, "UYF", base_price=100)
		# Kamra no deja hacer el check-in sin habitación asignada (Reservation._occupied_rooms): como en recepción
		self.room = make_room(PROP, self.rt, "UYF-101")
		gateway_settings()
		# la caja tiene un cambio tecleado de 50 pesos por dólar; la factura toma la cotización fiscal del BCU, 40
		# (fiscal.fx, HR-348; cableada en connector.fx_quote por HR-346): un CFE con 40 no leyó la caja
		frappe.get_doc({"doctype": "Exchange Rate", "property": PROP, "currency": "UYU", "rate_date": d(0),
		                "buy_rate": 0.02, "sell_rate": 0.02, "market_rate": 0.02}).insert(ignore_permissions=True)
		if not hasattr(self, "bcu"):  # test_fx.FxCase pide al BCU simulado de verdad
			self.bcu_rate = self._stack.enter_context(patch.object(fx, "fiscal_rate", side_effect=self._fiscal_rate))
		self.core = FakeCore()
		self._stack.enter_context(patch.object(connector, "_session", return_value=self.core))
		self._stack.enter_context(patch.object(connector, "core_base_url", return_value=CORE))
		self.enqueue = self._stack.enter_context(patch.object(connector.frappe, "enqueue"))

	@staticmethod
	def _fiscal_rate(property, currency, on=None):
		if currency == "UYU":
			return fx.FiscalRate(Decimal(1), None)
		return fx.FiscalRate(Decimal(40), frappe.utils.getdate(d(-1)))

	def stay(self, residence="Argentina", copy=True, nights=2):
		# el país del documento (HR-346) y el de residencia, el mismo salvo que la prueba diga otra cosa
		fields = {"residence_country": residence, "uy_document_country": residence, "id_type": "DNI",
		          "id_number": "30111222"}
		if copy:
			fields["id_file"] = "/private/files/ut-dni.png"
		guest = make_guest("UT Huésped Fiscal", **fields)
		return make_reservation(PROP, self.rt, d(0), d(nights), status="Checked In", room=self.room, guest=guest)

	def documents(self, res, kind=None) -> list:
		filters = {"reservation": res.name, "kind": kind or ["!=", "Reconcile"]}
		return frappe.get_all(connector.DOCTYPE, filters=filters, fields=["*"], order_by="creation asc, name asc")

	def waiting(self, res) -> list:
		return frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name, "kind": "Reconcile",
		                                                  "status": "Pending"}, fields=["name", "error"])

	def settle_and_close(self, res, nights: int, start: str | None = None) -> str:
		from kamra.folio import _recalculate, close_folio, post_room_night

		res = frappe.get_doc("Reservation", res.name)
		for i in range(nights):
			post_room_night(res, str(add_days(start, i)) if start else d(i))
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		_recalculate(folio)
		folio.append("payments", {"posting_date": d(0), "payment_kind": "Payment", "mode": "Tarjeta extranjera",
		                          "amount": folio.balance})
		_recalculate(folio)
		folio.save(ignore_permissions=True)
		close_folio(folio.name)
		return folio.name


class TestCheckIn(FiscalCase):
	def test_asking_the_iva_lets_the_request_start_over_and_issuing_a_cfe_does_not(self):
		# HR-502b: si la base deshace el check-in después, la pregunta del IVA (en core solo calcula) puede repetirse; la
		# factura, no
		frappe.flags.kamra_no_way_back = False
		self.addCleanup(frappe.flags.pop, "kamra_no_way_back", None)
		res = self.stay()
		self.assertTrue(self.core.bodies("/v1/fiscal/iva/determine"))
		self.assertFalse(frappe.flags.kamra_no_way_back)
		connector.process_reservation(res.name)
		self.assertTrue(self.core.bodies("/v1/fiscal/cfe"))
		self.assertTrue(frappe.flags.kamra_no_way_back)

	def test_a_non_resident_with_the_copy_pays_iva_0_and_gets_the_cfe_at_check_in(self):
		res = self.stay()
		res.reload()
		self.assertTrue(res.night_rates)
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {0.0})
		asked = self.core.bodies("/v1/fiscal/iva/determine")[0]
		self.assertEqual(asked["guest"], {"residence_country": "AR",
		                                  "document": {"type": "dni", "country": "AR", "copy_on_file": True}})
		self.assertEqual(asked["property"], CODE)
		self.enqueue.assert_called()

		out = connector.process_reservation(res.name)
		self.assertEqual(out, {"sent": 1, "pending": 0, "attention": 0})
		[cfe] = self.documents(res)
		self.assertEqual((cfe.kind, cfe.status, cfe.core_status, cfe.serie), ("Original", "Sent", "issued", "A"))
		sent = self.core.bodies("/v1/fiscal/cfe")[0]
		self.assertEqual([ln["rate"] for ln in sent["lines"]], ["0", "0"])
		self.assertEqual(sent["invoice_number"], f"{res.name}/1")
		self.assertEqual(sent["fx_rate"], "40")
		self.assertEqual(sent["buyer"]["doc_type"], "dni")

		block = api.folio_cfe(connector._guest_folio(res.name))
		self.assertFalse(block["contingency"])
		[doc] = block["documents"]
		# el no residente va en e-Factura de Exportación (D-HR-74, pregunta 6; HR-345)
		self.assertEqual((doc["title"], doc["serie"], doc["number"]), ("e-Factura de Exportación", "A", cfe.number))
		self.assertTrue(doc["qr_url"].startswith("https://www.dgi.gub.uy/"))

	def test_without_the_copy_of_the_document_the_guest_pays_the_resident_rate(self):
		res = self.stay(copy=False)
		res.reload()
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {10.0})

	def booked(self, residence="Argentina", copy=True, nights=3, **fields):
		"""Una reserva confirmada, antes del check-in: lo que cotizó Kamra (la web, recepción)."""
		guest = {"residence_country": residence, "uy_document_country": residence, "id_type": "DNI",
		         "id_number": "30111222"}
		if copy:
			guest["id_file"] = "/private/files/ut-dni.png"
		return make_reservation(PROP, self.rt, d(0), d(nights), room=self.room,
		                        guest=make_guest("UT Huésped Fiscal", **guest), **fields)

	def check_in_and_bill(self, res) -> tuple[list, list]:
		"""El check-in, el CFE y las noches en el folio: ([(importe, IVA)] del folio, [(importe, IVA)] del CFE)."""
		from kamra.folio import post_room_night

		res.status = "Checked In"
		res.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		res = frappe.get_doc("Reservation", res.name)
		nights = (frappe.utils.getdate(res.check_out_date) - frappe.utils.getdate(res.check_in_date)).days
		for i in range(nights):
			post_room_night(res, d(i))
		# de todas las cuentas de la reserva: con empresa, la habitación puede ir a la suya (default_company_billing)
		charges = [c for f in frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
		           for c in frappe.get_doc("Folio", f).charges if c.charge_type == "Room"]
		charged = [(round(float(c.amount), 2), float(c.gst_rate))
		           for c in sorted(charges, key=lambda c: str(c.posting_date))]
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		billed = [(round(float(ln["unit_amount"]) * float(ln["quantity"]), 2), float(ln["rate"])) for ln in sent["lines"]]
		return charged, billed

	def assert_quoted_without_iva(self, res):
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {0.0})
		self.assertEqual((float(res.tax_amount or 0), float(res.amount_after_tax)), (0.0, float(res.amount_before_tax)))

	def test_the_stay_is_quoted_without_iva_and_check_in_adds_what_core_bills_night_by_night(self):
		# HR-239: la reserva se cotiza sin IVA para todos; en el check-in el folio suma el 10 % donde core lo factura
		# (HR-28): al residente, solo en las noches de temporada (aquí, todas menos la primera; D-HR-40)
		res = self.booked(copy=False)  # sin la copia del documento, core lo trata como residente
		self.assert_quoted_without_iva(res)
		self.core.season = {d(1), d(2)}
		charged, billed = self.check_in_and_bill(res)
		self.assertEqual([rate for _, rate in charged], [0.0, 10.0, 10.0])
		self.assertEqual(charged, billed)
		res.reload()
		self.assertAlmostEqual(float(res.tax_amount), sum(float(r.rate) * float(r.gst_rate) / 100
		                                                  for r in res.night_rates), places=2)

	def test_a_foreigner_pays_no_iva_at_check_in_either(self):
		res = self.booked()
		self.assert_quoted_without_iva(res)
		charged, billed = self.check_in_and_bill(res)
		self.assertEqual([rate for _, rate in charged], [0.0, 0.0, 0.0])
		self.assertEqual(charged, billed)
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "tax_amount") or 0), 0.0)

	def test_a_buyer_with_rut_pays_the_10_on_every_night(self):
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Viajes SA",
		                          "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		# el huésped trae cédula: fuera de la temporada, sin el RUT, pagaría 0
		res = self.booked(company=company)
		frappe.db.set_value("Guest", res.guest, {"id_type": "National ID", "uy_document_country": None})
		self.assert_quoted_without_iva(res)
		self.core.season = {d(1)}  # el RUT no mira la temporada
		charged, billed = self.check_in_and_bill(res)
		self.assertEqual([rate for _, rate in charged], [10.0, 10.0, 10.0])
		self.assertEqual(charged, billed)
		self.assertEqual(self.core.bodies("/v1/fiscal/iva/determine")[0]["buyer"], {"type": "rut"})

	def test_a_core_down_at_check_in_brings_its_own_iva_when_it_is_back(self):
		# core y Kamra no dicen lo mismo (aquí, la temporada): vale lo de core, que es lo que se factura
		from kamra_uy.pure import turismo

		self.core.down = True
		with patch.object(turismo, "en_alta_temporada", return_value=False):
			res = self.stay(copy=False)
		res.reload()
		self.assert_quoted_without_iva(res)
		self.core.down = False
		connector.process_reservation(res.name)
		res.reload()
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {10.0})
		before = float(res.amount_before_tax)
		self.assertAlmostEqual(float(res.tax_amount), before * 0.10, places=2)
		self.assertAlmostEqual(float(res.amount_after_tax), before * 1.10, places=2)
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual({ln["rate"] for ln in sent["lines"]}, {"10"})

	def test_who_checks_in_and_leaves_with_core_down_pays_the_iva_of_the_invoice(self):
		# HR-458: cuatro noches de 100, dos en temporada; se cobraban 400 y la factura salía por 420
		from kamra_uy.pure import turismo

		season = self.core.season = {d(0), d(1)}
		self._stack.enter_context(patch.object(turismo, "en_alta_temporada", side_effect=lambda day: str(day)[:10] in season))
		for n, (country, copy, total) in enumerate((("Argentina", False, 420.0), ("Uruguay", False, 420.0),
		                                            ("Argentina", True, 400.0))):
			with self.subTest(country=country, copy=copy):
				self.core.down = True
				self.room = make_room(PROP, self.rt, f"UYF-458{n}")
				res = self.stay(residence=country, copy=copy, nights=4)
				self.assertEqual(connector.process_reservation(res.name)["sent"], 0)
				folio = frappe.get_doc("Folio", self.settle_and_close(res, 4))
				frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
				self.core.down = False
				connector.process_reservation(res.name)
				self.assertEqual(self.waiting(res), [])
				[invoice] = self.documents(res)
				self.assertEqual((invoice.kind, invoice.status), ("Original", "Sent"))
				billed = sum(float(ln["unit_amount"]) * (1 + float(ln["rate"]) / 100) for ln in json.loads(invoice.lines_json))
				res.reload()
				paid = sum(float(p.amount) for p in folio.payments)
				self.assertEqual([round(float(x), 2) for x in (res.amount_after_tax, folio.grand_total, paid, billed)],
				                 [total] * 4)
				self.assertEqual([r.error for r in connector._rows(res.name, kind="Reconcile") if r.error], [])

	def test_a_core_that_is_down_does_not_stop_check_in_and_the_folio_shows_it(self):
		self.core.down = True
		res = self.stay()
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In")
		out = connector.process_reservation(res.name)
		self.assertEqual(out["sent"], 0)
		block = api.folio_cfe(connector._guest_folio(res.name))
		self.assertTrue(block["contingency"])
		self.assertTrue(block["status_text"])
		[task] = self.documents(res, kind="Reconcile")
		self.assertEqual(task.status, "Pending")
		self.assertTrue(task.error)

		self.core.down = False
		sync.sweep()
		[cfe] = self.documents(res)
		self.assertEqual((cfe.status, cfe.core_status), ("Sent", "issued"))
		self.assertFalse(api.folio_cfe(connector._guest_folio(res.name))["contingency"])


class TestTheDocumentDecides(FiscalCase):
	"""D-HR-74 en Kamra (HR-346): manda el país del documento, no dónde vive; la copia queda unida al CFE; la factura a
	una empresa lleva el anexo de huéspedes; lo que core no emite junto sale en un CFE por parte; la cotización es la
	fiscal del BCU y sin ella el CFE espera."""

	def checked_in(self, nights=2, company=None, **guest):
		fields = {"id_type": "Passport", "id_number": "P123", "id_file": "/private/files/ut-pasaporte.png", **guest}
		room = make_room(PROP, self.rt, f"D{uuid.uuid4().hex[:5]}")
		res = make_reservation(PROP, self.rt, d(0), d(nights), room=room, company=company,
		                       guest=make_guest("UT Documento", **fields))
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		return frappe.get_doc("Reservation", res.name)

	def test_the_country_of_the_document_decides_not_where_the_guest_lives(self):
		# un extranjero que vive en Uruguay, con pasaporte argentino y su copia: exportación, 0
		res = self.checked_in(residence_country="Uruguay", uy_document_country="Argentina")
		self.assertEqual(self.core.bodies("/v1/fiscal/iva/determine")[-1]["guest"],
		                 {"residence_country": "UY", "document": {"type": "passport", "country": "AR",
		                                                          "copy_on_file": True}})
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {0.0})
		# un uruguayo que vive afuera, con su cédula: residente, el 10 en la temporada
		res = self.checked_in(residence_country="Argentina", id_type="National ID", id_number="12345678")
		self.assertEqual(self.core.bodies("/v1/fiscal/iva/determine")[-1]["guest"]["document"],
		                 {"type": "ci", "country": "UY", "copy_on_file": True})
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {10.0})

	def test_the_country_the_desk_writes_decides_not_the_name_of_the_document(self):
		# HR-447: «cédula» también es la de Paraguay o la de Chile; con su país y su copia, exportación y su documento
		for country, code, kind, rate in (("Paraguay", "PY", "dni", 0.0), ("Chile", "CL", "dni", 0.0),
		                                  ("Argentina", "AR", "dni", 0.0), ("Uruguay", "UY", "ci", 10.0)):
			with self.subTest(country=country):
				res = self.checked_in(id_type="National ID", id_number="4567890", uy_document_country=country)
				self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {rate})
				connector.process_reservation(res.name)
				sent = self.core.bodies("/v1/fiscal/cfe")[-1]["buyer"]
				self.assertEqual((sent["country"], sent["doc_type"], sent["doc_number"]), (code, kind, "4567890"))

	def test_a_uruguayan_company_with_foreign_guests_pays_its_iva_and_keeps_the_copy(self):
		# D-HR-179/180 (HR-269): con RUT uruguayo es una empresa uruguaya, al 10 aunque sus huéspedes sean extranjeros;
		# sin noches de exportación, la factura no lleva el anexo (model.needs_annex), y la copia queda unida al CFE
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Empresa Anexo",
		                          "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		res = self.checked_in(company=company, uy_document_country="Argentina", nationality="ARG")
		for o in ({"full_name": "UT Acompañante BR", "age": 40, "id_type": "Passport", "id_number": "BR777",
		           "nationality": "Brazil"},
		          {"full_name": "UT Acompañante UY", "age": 35, "id_type": "National ID", "id_number": "11112222",
		           "nationality": "Uruguayan"},
		          {"full_name": "UT Menor", "age": 8, "id_type": "Passport", "id_number": "AR999", "nationality": "ARG"}):
			frappe.get_doc({"doctype": "Stay Occupant", "parent": res.name, "parenttype": "Reservation",
			                "parentfield": "occupants", **o}).db_insert()
		connector.process_reservation(res.name)
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual(sent["buyer"]["type"], "rut")
		self.assertEqual({ln["rate"] for ln in sent["lines"]}, {"10"})
		self.assertNotIn("guests_annex", sent)
		self.assertTrue(all("tax_category" not in ln for ln in sent["lines"]))
		[cfe] = self.documents(res)
		self.assertEqual(cfe.document_copy, "/private/files/ut-pasaporte.png")

	def test_the_annex_reads_the_demonym_kamra_keeps_as_the_country_of_the_passport(self):
		# HR-433: Kamra 2.8.6 guarda «Argentine»; el acompañante con pasaporte entra con AR, no se pierde. El anexo solo
		# viaja con noches de exportación a un RUT, que desde D-HR-179 no hay: se mide en lo que arma el conector
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Empresa Gentilicio",
		                          "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		res = self.checked_in(company=company, uy_document_country="Argentina", nationality="Argentine")
		frappe.get_doc({"doctype": "Stay Occupant", "parent": res.name, "parenttype": "Reservation",
		                "parentfield": "occupants", "full_name": "UT Acompañante AR", "age": 40, "id_type": "Passport",
		                "id_number": "AR777", "nationality": "Argentine"}).db_insert()
		res = frappe.get_doc("Reservation", res.name)
		titular = frappe.db.get_value("Guest", res.guest, "full_name")
		self.assertEqual(connector.guest_inputs(res)["annex"], [
			{"name": titular, "nationality": "AR", "country": "AR", "doc_type": "passport", "doc_number": "P123"},
			{"name": "UT Acompañante AR", "nationality": "AR", "country": "AR", "doc_type": "passport",
			 "doc_number": "AR777"}])
		connector.process_reservation(res.name)
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual(({ln["rate"] for ln in sent["lines"]}, "guests_annex" in sent), ({"10"}, False))

	def test_what_core_will_not_issue_together_goes_out_in_one_cfe_per_part(self):
		self.core.split = True
		self.core.season = {d(1)}
		# con cédula, la primera noche fuera de la temporada y la segunda al 10: el core simulado no las junta
		res = self.checked_in(id_type="National ID", id_number="12345678")
		out = connector.process_reservation(res.name)
		self.assertEqual(out, {"sent": 2, "pending": 0, "attention": 0})
		asked, *parts = self.documents(res, kind="Original")
		self.assertEqual((asked.status, asked.error),
		                 ("Not needed", texts.SPLIT_INTO.format(count=2, types="e-Ticket, e-Ticket")))
		self.assertEqual([(p.status, p.reference_number) for p in parts],
		                 [("Sent", f"{res.name}/2"), ("Sent", f"{res.name}/3")])
		first, *sent = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual([b["invoice_number"] for b in sent], [f"{res.name}/2", f"{res.name}/3"])
		self.assertEqual(sorted(ln["line_id"] for b in sent for ln in b["lines"]),
		                 sorted(ln["line_id"] for ln in first["lines"]))
		self.assertEqual([{ln["rate"] for ln in b["lines"]} for b in sent], [{"0"}, {"10"}])
		# y lo facturado en las partes cuenta: al cerrar la cuenta no sale nada más
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 3)

	def test_without_the_bcu_rate_the_cfe_waits_and_nobody_is_asked_to_type_it(self):
		self.bcu_rate.side_effect = lambda p, c, on=None: fx.FiscalRate(Decimal(1), None) if c == "UYU" else None
		res = self.checked_in(uy_document_country="Argentina")
		out = connector.process_reservation(res.name)
		self.assertEqual(out, {"sent": 0, "pending": 1, "attention": 0})
		self.assertEqual([t.error for t in self.waiting(res)], [fx.FX_PENDING])
		self.assertEqual({o["note"] for o in api.invoice_currency(res.name)["options"]}, {fx.FX_PENDING})


class TestTheCopyAndTheInvoice(FiscalCase):
	"""HR-447: la copia que llevó la factura vale hasta después de la salida; sin foto, recepción ve lo que se suma y al
	subirla se corrigen las noches, la cuenta y la factura; lo que falta del documento espera y sale solo."""

	def leave(self, res) -> None:
		"""La salida de recepción: Kamra da la salida, descarta los documentos (valor de fábrica) y luego cierra."""
		frappe.db.set_value("Property", PROP, "id_retention", "Verify & Discard")
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		kamra_api._scrub_stay_ids(frappe.get_doc("Reservation", res.name))
		self.assertIsNone(frappe.db.get_value("Guest", res.guest, "id_file"))

	def kinds(self, res) -> list[tuple]:
		return [(r.kind, r.cfe_type, r.total) for r in self.documents(res)]

	def total_on_the_bill(self, res) -> float:
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		return round(sum(float(c.amount) * (1 + float(c.gst_rate or 0) / 100) for c in folio.charges), 2)

	def test_a_foreigner_with_the_photo_gets_nothing_more_at_check_out(self):
		res = self.stay()
		connector.process_reservation(res.name)
		before = self.kinds(res)
		self.leave(res)
		self.assertEqual(frappe.db.get_value("Guest", res.guest, "id_number"), "••••1222")
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		self.assertEqual(self.kinds(res), before)
		[close] = [t for t in self.documents(res, kind="Reconcile") if t.purpose == "Close"]
		self.assertEqual((close.status, close.error or ""), ("Not needed", ""))

	def test_what_is_billed_at_check_out_carries_the_whole_number_and_the_copy(self):
		from kamra.folio import _recalculate

		res = self.stay()
		connector.process_reservation(res.name)
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		folio.append("charges", {"posting_date": d(1), "charge_type": "Misc", "description": "Minibar", "qty": 1,
		                         "rate": 10, "amount": 10, "gst_rate": 0, "reservation": res.name})
		_recalculate(folio)
		folio.save(ignore_permissions=True)
		self.leave(res)
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		first, extra = self.documents(res)
		self.assertEqual((extra.kind, extra.document_copy), ("Original", first.document_copy))
		sent = self.core.bodies("/v1/fiscal/cfe")[-1]
		self.assertEqual((sent["buyer"]["doc_number"], {ln["rate"] for ln in sent["lines"]}), ("30111222", {"0"}))

	def test_without_the_photo_the_desk_sees_what_it_costs_and_uploading_it_puts_everything_right(self):
		from kamra.folio import post_room_night
		from kamra.tests.test_guest_documents import _png

		res = self.stay(copy=False)
		connector.process_reservation(res.name)
		res.reload()
		base, iva = float(res.amount_before_tax), float(res.tax_amount)
		self.assertAlmostEqual(iva, base * 0.10, places=2)
		self.assertEqual(kamra_checkin.checkin_flow(res.name)["residence"]["photo_missing_tax"], round(iva, 2))
		post_room_night(res, d(0))  # la primera noche ya está en la cuenta, al 10
		self.assertGreater(self.total_on_the_bill(res), base / 2)

		kamra_api.upload_id_document(res.name, _png())
		res.reload()
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {0.0})
		self.assertAlmostEqual(float(res.amount_after_tax), base, places=2)
		self.assertAlmostEqual(self.total_on_the_bill(res), base / 2, places=2)
		self.assertIsNone(kamra_checkin.checkin_flow(res.name)["residence"]["photo_missing_tax"])

		connector.process_reservation(res.name)
		self.assertEqual([k[:2] for k in self.kinds(res)], [
			("Original", "e-ticket"), ("Credit note", "nc-e-ticket"), ("Original", "e-factura-exportacion")])
		self.assertEqual(self.documents(res)[1].reason, texts.REASON_DOCUMENT)
		self.assertEqual(self.documents(res)[2].document_copy, res.id_document)

		# y a la salida, nada más: ni comprobantes ni el aviso de «otro IVA»
		self.leave_with_the_copy_kept(res)
		self.assertEqual(len(self.documents(res)), 3)
		[close] = [t for t in self.documents(res, kind="Reconcile") if t.purpose == "Close"]
		self.assertEqual((close.status, close.error or ""), ("Not needed", ""))

	def photographed(self):
		"""Un no residente en casa con la foto de su documento, sacada en recepción, y la dirección de la foto."""
		res = self.stay(copy=False)
		return res, self.photograph(res)

	def photograph(self, res) -> str:
		out = io.BytesIO()
		Image.new("RGB", (60, 40), tuple(os.urandom(3))).save(out, "PNG")  # cada foto, distinta
		with act_as(self.staff("Front Desk")):
			kamra_api.upload_id_document(res.name, "data:image/png;base64," + base64.b64encode(out.getvalue()).decode())
		url = frappe.db.get_value("Reservation", res.name, "id_document")
		self.addCleanup(lambda path: os.path.exists(path) and os.remove(path), frappe.get_site_path(url.lstrip("/")))
		return url

	@staticmethod
	def staff(role: str) -> str:
		return ensure_user(f"ut.copia.{role.lower().replace(' ', '')}@example.com", [role])

	def test_the_copy_stays_with_the_invoice_whoever_issues_it(self):
		# HR-470c: finanzas no baja la foto de la reserva, pero la factura que reintenta se queda con su copia
		res, url = self.photographed()
		[task, *_] = frappe.get_all(connector.DOCTYPE, {"reservation": res.name, "kind": "Reconcile"}, pluck="name")
		frappe.db.set_value(connector.DOCTYPE, task, "status", "Needs attention")
		finance = self.staff("Finance")
		with act_as(finance):
			api.retry(task)
			self.assertEqual(frappe.session.user, finance)
		[cfe] = [c for c in self.documents(res) if c.document_copy]
		self.assertEqual((cfe.document_copy, cfe.owner), (url, finance))
		self.assertTrue(frappe.db.exists("File", {"file_url": url, "attached_to_doctype": connector.DOCTYPE,
		                                          "attached_to_name": cfe.name}))

		self.assertNotEqual(self.photograph(res), url)
		frappe.db.after_commit.run()  # ahí borra Frappe del disco lo que ya no cuelga de nada
		self.assertTrue(os.path.exists(frappe.get_site_path(url.lstrip("/"))))

	def test_finance_sees_the_copy_of_an_invoice_and_the_other_roles_do_not(self):
		from frappe.core.doctype.file.utils import find_file_by_url

		def who(url):
			seen = set()
			for role in ("Front Desk", "Finance", "Night Auditor", "Revenue Manager", "Housekeeping"):
				with act_as(self.staff(role)):
					if find_file_by_url(url):
						seen.add(role)
			return seen

		res, url = self.photographed()
		self.assertEqual(who(url), {"Front Desk"})
		connector.process_reservation(res.name)
		self.assertEqual([c.document_copy for c in self.documents(res) if c.document_copy], [url])
		self.assertEqual(who(url), {"Front Desk", "Finance"})

	def leave_with_the_copy_kept(self, res) -> None:
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)

	def test_a_document_corrected_after_the_first_night_leaves_one_total(self):
		# C-12: de extranjero a uruguayo con una noche cargada; la reserva, la cuenta y la factura, lo mismo
		from kamra.folio import post_room_night

		res = self.stay()
		connector.process_reservation(res.name)
		post_room_night(frappe.get_doc("Reservation", res.name), d(0))
		guest = frappe.get_doc("Guest", res.guest)
		guest.uy_document_country = "Uruguay"
		guest.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		self.leave_with_the_copy_kept(res)
		res.reload()
		self.assertAlmostEqual(self.total_on_the_bill(res), float(res.amount_after_tax), places=2)
		self.assertEqual([k[0] for k in self.kinds(res)], ["Original", "Credit note", "Original"])

	def test_a_number_corrected_after_the_invoice_issues_it_again_with_the_right_one(self):
		res = self.stay()
		connector.process_reservation(res.name)
		kamra_checkin.save_guest_details(res.name, id_number="30111333")
		connector.process_reservation(res.name)
		first, credit, second = self.documents(res)
		self.assertEqual((credit.kind, credit.references_cfe, credit.total), ("Credit note", first.name, first.total))
		self.assertEqual((second.kind, second.total), ("Original", first.total))
		self.assertEqual([b["buyer"]["doc_number"] for b in self.core.bodies("/v1/fiscal/cfe")], ["30111222", "30111333"])
		# y a la salida, nada más
		self.leave_with_the_copy_kept(res)
		self.assertEqual(len(self.documents(res)), 3)

	def test_a_night_billed_before_arrival_takes_the_iva_of_the_check_in(self):
		# R-4: la noche cargada por adelantado va al 0 de la cotización; el check-in pone el 10 en la reserva y en la cuenta
		from kamra.folio import post_room_night

		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, guest=make_guest(
			"UT Adelantado", id_type="National ID", id_number="45678901", uy_document_country="Uruguay"))
		post_room_night(res, d(0))
		self.assertAlmostEqual(self.total_on_the_bill(res), 100.0, places=2)
		res = frappe.get_doc("Reservation", res.name)
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		self.assertAlmostEqual(self.total_on_the_bill(res), 110.0, places=2)
		res = frappe.get_doc("Reservation", res.name)
		post_room_night(res, d(1))
		self.assertAlmostEqual(self.total_on_the_bill(res), float(res.amount_after_tax), places=2)

	def test_in_house_the_guest_cannot_take_the_iva_off_from_their_link(self):
		# R-1: una cédula sin país escrito es uruguaya; ya alojado, el enlace no la cambia por un RG brasileño
		from kamra import public_api

		submit = getattr(public_api.precheckin_submit, "__wrapped__", public_api.precheckin_submit)
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, guest=make_guest(
			"UT Cédula", nationality="Uruguayan"))
		token = frappe.generate_hash(length=32)
		frappe.db.set_value("Reservation", res.name, "precheckin_token", token)
		# antes de llegar, su enlace funciona como siempre
		submit(token=token, id_type="National ID", id_number="45678901", nationality="Uruguayan")
		self.assertEqual(frappe.db.get_value("Guest", res.guest, ["id_number", "uy_document_country"]), ("45678901", None))
		res = frappe.get_doc("Reservation", res.name)
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		# el país que se supuso queda escrito
		self.assertEqual(frappe.db.get_value("Guest", res.guest, "uy_document_country"), "Uruguay")
		total = float(frappe.db.get_value("Reservation", res.name, "amount_after_tax"))

		with self.assertRaises(frappe.ValidationError):
			submit(token=token, id_type="RG", id_number="1234567", nationality="Brazilian")
		with patch.object(public_api, "_save_id_image", return_value="/private/files/ut-otra.jpg"):
			submit(token=token, id_image="data:image/png;base64,x")  # la foto sola, sí
		connector.process_reservation(res.name)
		res.reload()
		self.assertEqual({float(r.gst_rate) for r in res.night_rates}, {10.0})
		self.assertEqual(float(res.amount_after_tax), total)
		self.assertEqual([k[:2] for k in self.kinds(res)], [("Original", "e-ticket")])

	def sent_link(self, res):
		"""Manda el enlace de pago del total de ahora; devuelve la función que dice (su estado, los avisos a recepción)."""
		from kamra import localization, payments

		for name, value in (("create_gateway_link", {"return_value": ("ut-enlace", "https://pay.example.test/1")}),
		                    ("gateway_cancels_links", {"return_value": True}), ("cancel_gateway_link", {"return_value": {}})):
			self._stack.enter_context(patch.object(localization, name, **value))
		total = float(frappe.db.get_value("Reservation", res.name, "amount_after_tax"))
		payments.create_payment_link(connector._guest_folio(res.name), amount=total)

		def now():
			return (frappe.db.get_value(payments.RECORD, {"link_id": "ut-enlace"}, "state"),
			        frappe.db.count("Kamra Notification", {"reference_name": res.name, "subject": ("like", f"{res.name}:%")}))
		return now

	def test_the_photo_that_changes_the_total_annuls_the_payment_link_of_before(self):
		from kamra.tests.test_guest_documents import _png

		res = self.stay(copy=False)
		connector.process_reservation(res.name)
		link = self.sent_link(res)
		self.assertEqual(link(), ("Open", 0))
		kamra_api.upload_id_document(res.name, _png())
		self.assertEqual(link(), ("Annulled", 1))

	def test_the_iva_that_core_gives_after_the_check_in_annuls_the_payment_link_of_before(self):
		from kamra_uy.pure import turismo

		self.core.down = True
		with patch.object(turismo, "en_alta_temporada", return_value=False):
			res = self.stay(copy=False)
		link = self.sent_link(res)
		self.core.down = False
		connector.process_reservation(res.name)
		self.assertEqual(link(), ("Annulled", 1))

	def test_with_a_voucher_the_photo_that_arrives_later_leaves_one_total(self):
		# HR-448: extranjero sin foto, con cupón y un huésped adicional, y una noche cargada; al subir la foto, la reserva,
		# la cuenta y la factura quedan sin IVA y en el mismo total
		from kamra.folio import post_room_night

		voucher = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UT448",
		                          "discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(
			ignore_permissions=True).name
		guest = make_guest("UT Huésped con Cupón", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number="30111222")
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, guest=guest,
		                       voucher=voucher, over_capacity_charge=30)
		res.reload()
		self.assertEqual((float(res.discount_amount), float(res.amount_after_tax)), (20.0, 264.0))  # 180 + 60, más el 10 %
		connector.process_reservation(res.name)
		post_room_night(frappe.get_doc("Reservation", res.name), d(0))
		self.assertEqual(self.total_on_the_bill(res), 132.0)
		doc = frappe.get_doc("Guest", guest)
		doc.id_file = "/private/files/ut-dni.png"
		doc.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		self.assertEqual(self.total_on_the_bill(res), 120.0)
		before = self.kinds(res)
		self.leave_with_the_copy_kept(res)
		res.reload()
		self.assertEqual((float(res.amount_after_tax), self.total_on_the_bill(res)), (240.0, 240.0))
		self.assertEqual(self.kinds(res), before)  # a la salida, nada más

	def test_the_invoice_waits_for_the_number_of_the_document_and_goes_out_once_written(self):
		# I-5: la foto sin el número
		res = self.stay()
		frappe.db.set_value("Guest", res.guest, "id_number", None)
		connector.process_reservation(res.name)
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])
		self.assertEqual([t.error for t in self.waiting(res)], [texts.NUMBER_MISSING])
		self.assertIn(res.name, api.pending(PROP)["number_missing"])
		kamra_checkin.save_guest_details(res.name, id_number="30111222")
		connector.process_reservation(res.name)
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual(sent["buyer"]["doc_number"], "30111222")
		# R-3: la de corregir se crea aunque la del check-in siga esperando (podía estar calculándose ya); aquí sobra
		self.assertEqual([(t.purpose, t.status) for t in self.documents(res, kind="Reconcile")],
		                 [("Check-in", "Done"), ("Document", "Not needed")])
		self.assertEqual(api.pending(PROP)["number_missing"], [])

	def test_a_key_without_the_permission_waits_and_goes_out_when_it_has_it(self):
		from kamra_uy.patches.v1_0 import facturas_sin_permiso

		self.core.forbidden = True
		res = self.stay()
		self.assertEqual(connector.process_reservation(res.name), {"sent": 0, "pending": 1, "attention": 0})
		# una fila de antes de HR-447, parada por la clave: el parche la devuelve a la cola
		[task] = self.waiting(res)
		frappe.db.set_value(connector.DOCTYPE, task.name, "status", "Needs attention")
		facturas_sin_permiso.execute()
		self.core.forbidden = False
		sync.sweep()
		self.assertEqual([k[:2] for k in self.kinds(res)], [("Original", "e-factura-exportacion")])

	def test_every_deploy_keeps_the_documents_in_uruguay_only(self):
		from kamra.tests.audit_fixtures import PROP_A, make_property

		from kamra_uy.fiscal import retention

		self.addCleanup(frappe.clear_document_cache, "Property", PROP_A)
		make_property(PROP_A, country="India", id_retention="Verify & Discard")
		frappe.db.set_value("Property", PROP, "id_retention", "Verify & Discard")
		self.assertIn(PROP, retention.keep_documents())
		self.assertEqual([frappe.db.get_value("Property", p, "id_retention") for p in (PROP, PROP_A)],
		                 ["Store", "Verify & Discard"])
		self.assertNotIn(PROP, retention.keep_documents())


class TestClosingAndVoiding(FiscalCase):
	def test_without_the_residence_the_cfe_waits_and_goes_out_once_the_desk_gives_it(self):
		# HR-304: un huésped en casa sin país de residencia (de antes de HR-304, o borrado después) no se factura como
		# residente: la tarea espera, el folio lo dice, y sale en cuanto recepción indica el país
		res = self.stay()
		# sin ganchos, como un dato viejo: el DNI no dice de qué país es y la residencia no vale (HR-346)
		frappe.db.set_value("Guest", res.guest, "uy_document_country", None)
		connector.process_reservation(res.name)
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])
		pending = self.waiting(res)
		self.assertEqual([t.error for t in pending], [texts.RESIDENCE_MISSING])
		block = api.folio_cfe(connector._guest_folio(res.name))
		self.assertTrue(block["residence_missing"])
		self.assertEqual(block["status_text"], texts.RESIDENCE_MISSING)
		self.assertTrue(api.preview(res.name)["residence_missing"])

		self.enqueue.reset_mock()
		guest = frappe.get_doc("Guest", res.guest)
		guest.uy_document_country = "Argentina"
		guest.save(ignore_permissions=True)
		self.assertTrue(any(c.kwargs.get("reservation") == res.name for c in self.enqueue.call_args_list))
		connector.process_reservation(res.name)
		self.assertEqual(self.waiting(res), [])
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 1)
		self.assertFalse(api.folio_cfe(connector._guest_folio(res.name))["residence_missing"])

	def test_without_gsoft_the_desk_sees_the_pending_invoice_and_the_manager_records_the_one_made_in_the_portal(self):
		# HR-304: lo que queda en contingencia sale en /facturas con lo que hay que copiar en el portal, y quien
		# administra (71G; recepción, no: ve que tiene que llamar al Gerente) registra la serie y el número del portal: deja de estar pendiente y core ya no lo emitirá
		self.core.contingency = True
		res = self.stay()
		connector.process_reservation(res.name)
		[item] = [i for i in api.pending(PROP)["items"] if i["reservation"] == res.name]
		self.assertTrue(item["in_core"])
		# la e-Factura de Exportación del no residente se registra a mano como 121 o, en contingencia, 221 (HR-346)
		self.assertEqual(item["codes"], [121, 221])
		self.assertEqual(item["title"], "e-Factura de Exportación")
		self.assertTrue(item["lines"])
		self.assertEqual((item["state"], item["way_text"]), ("", texts.WAITING_ADMIN["portal"]))  # un solo aviso (72B)
		self.assertEqual(api.pending(PROP, "2000-01-01")["items"], [])
		desk = ensure_user("recepcion-facturas@roosevelt.test", ["Front Desk"])
		manager = ensure_user("gerente-facturas@roosevelt.test", ["Hotel Admin"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- test fixture
		try:
			[seen] = [i for i in api.pending(PROP)["items"] if i["reservation"] == res.name]
			self.assertEqual((seen["way_text"], seen["recordable"]), (texts.NOT_ALONE, False))
			with self.assertRaises(frappe.PermissionError):
				api.record_manual(item["name"], "portal", 121, "a", "0001234", "2026-12-07T10:30")
			frappe.set_user(manager)  # nosemgrep: frappe-setuser -- test fixture
			out = api.record_manual(item["name"], "portal", 121, "a", "0001234", "2026-12-07T10:30")
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual((out["serie"], out["number"], out["core_status"]), ("A", "1234", "issued"))
		core_id = frappe.db.get_value(connector.DOCTYPE, item["name"], "core_cfe_id")
		[body] = self.core.bodies(f"/v1/fiscal/cfe/{core_id}/manual-issue")
		self.assertEqual(body, {"via": "portal", "type_code": 121, "serie": "A", "number": "1234",
		                        "issued_at": "2026-12-07T10:30:00-03:00"})
		self.assertNotIn(res.name, [i["reservation"] for i in api.pending(PROP)["items"]])
		with self.assertRaises(frappe.ValidationError):
			api.record_manual(item["name"], "portal", 121, "A", "1235", "2026-12-07T10:31")
		with self.assertRaises(frappe.ValidationError):
			api.record_manual(item["name"], "fax", 121, "A", "1235", "2026-12-07T10:31")

	def test_the_page_of_pending_invoices_is_for_hotel_staff(self):
		from kamra_uy.www import facturas as page

		ctx = page.get_context(frappe._dict())
		self.assertIn(PROP, ctx.choices + [ctx.property])
		nobody = ensure_user("sin-rol-facturas@roosevelt.test", ["Housekeeping"])
		for user in (nobody, "Guest"):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
			try:
				with self.assertRaises(frappe.PermissionError):
					page.get_context(frappe._dict())
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture

	def test_closing_what_was_billed_at_check_in_issues_nothing_more(self):
		res = self.stay()
		connector.process_reservation(res.name)
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		self.assertEqual(len(self.documents(res)), 1)
		tasks = self.documents(res, kind="Reconcile")
		self.assertEqual([t.status for t in tasks], ["Done", "Not needed"])

	def test_voiding_the_bill_issues_the_credit_note_of_the_cfe(self):
		res = self.stay()
		connector.process_reservation(res.name)
		folio = self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		res.reload()
		res.status = "Checked Out"
		res.db_set("status", "Checked Out", update_modified=False)

		from kamra.folio import cancel_invoice

		cancel_invoice(folio, "Nombre equivocado")
		connector.process_reservation(res.name)
		original, credit = self.documents(res)
		self.assertEqual((credit.kind, credit.status, credit.references_cfe), ("Credit note", "Sent", original.name))
		# la nota de crédito de una e-Factura de Exportación es la suya (122), no la del e-ticket (HR-346)
		self.assertEqual(credit.cfe_type, "nc-e-factura-exportacion")
		self.assertIn("Nombre equivocado", credit.reason)
		sent = self.core.bodies(f"/v1/fiscal/cfe/{original.core_cfe_id}/credit-note")[0]
		self.assertEqual(sum(float(ln["amount"]) for ln in sent["lines"]), float(original.total))

	def test_undoing_the_check_in_credits_the_cfe(self):
		res = self.stay()
		connector.process_reservation(res.name)
		frappe.db.set_value("Reservation", res.name, "status", "Confirmed")
		connector.queue_task(frappe.get_doc("Reservation", res.name), "Void", None, texts.REASON_CHECK_IN_UNDONE)
		connector.process_reservation(res.name)
		original, credit = self.documents(res)
		self.assertEqual((original.kind, credit.kind, credit.reason), ("Original", "Credit note",
		                                                              texts.REASON_CHECK_IN_UNDONE))


class TestWhoAndWhichNumber(FiscalCase):
	"""HR-460: la factura, a nombre de quien la paga; el número copiado del portal se corrige; el IVA que core no pudo dar
	al cambiar la estancia no se pierde."""

	GOOD, BAD = "219999990016", "219999990017"

	def company(self, name="UT Empresa 460", rut=GOOD) -> str:
		return frappe.get_doc({"doctype": "Corporate Account", "company_name": f"{name} {uuid.uuid4().hex[:6]}",
		                       "gstin": rut}).insert(ignore_permissions=True).name

	def resident(self):
		res = self.stay(residence="Uruguay", copy=False)
		frappe.db.set_value("Guest", res.guest, {"id_type": "National ID", "id_number": "12345672"})
		res.reload()
		return res

	def test_the_company_asked_for_after_check_in_gets_the_invoice(self):
		self.core.contingency = True
		res = self.resident()
		connector.process_reservation(res.name)
		company = self.company()
		kamra_api.change_stay_company(res.name, "La pidió en recepción", company=company)
		connector.process_reservation(res.name)
		ticket, credit, invoice = self.documents(res)
		self.assertEqual((ticket.cfe_type, credit.cfe_type, invoice.cfe_type), ("e-ticket", "nc-e-ticket", "e-factura"))
		self.assertEqual((credit.references_cfe, credit.total, credit.reason),
		                 (ticket.name, ticket.total, texts.REASON_COMPANY))
		self.assertEqual(json.loads(invoice.request_json)["buyer"]["rut"], self.GOOD)
		# /facturas dice todo lo que hay que escribir en la nota de crédito (I-4)
		[note] = [i for i in api.pending(PROP)["items"] if i["name"] == credit.name]
		self.assertEqual(note["buyer"]["doc_number"], "12345672")
		self.assertEqual([(ln["description"][:12], ln["rate"]) for ln in note["lines"]], [("Alojamiento ", "10")] * 2)
		self.assertIn("todavía sin registrar", note["corrects"])
		api.record_manual(ticket.name, "portal", 101, "A", "1234", "2026-12-07T10:30")
		[note] = [i for i in api.pending(PROP)["items"] if i["name"] == credit.name]
		self.assertEqual(note["corrects"], "Corrige: e-Ticket A-1234 del 07/12/2026")
		# otra vez al huésped
		kamra_api.change_stay_company(res.name, "La paga él", company=None)
		connector.process_reservation(res.name)
		self.assertEqual([r.cfe_type for r in self.documents(res)][3:], ["nc-e-factura", "e-ticket"])

	def test_a_rut_with_a_wrong_digit_is_refused_and_the_one_put_right_issues_the_invoice_again(self):
		from kamra_uy.fiscal import events

		with patch.object(events, "only_uruguay", return_value=True):
			with self.assertRaisesRegex(frappe.ValidationError, self.BAD):
				self.company(rut=self.BAD)
			company = self.company(rut="")
			res = self.resident()
			connector.process_reservation(res.name)
			frappe.db.set_value("Corporate Account", company, "gstin", self.BAD)  # guardado de antes
			kamra_api.change_stay_company(res.name, "UT", company=company)
			connector.process_reservation(res.name)
			self.assertEqual(len(self.documents(res)), 1)
			doc = frappe.get_doc("Corporate Account", company)
			doc.contact_name = "UT"  # lo demás se sigue pudiendo tocar
			doc.save()
			doc.gstin = "21 999999 0016"
			doc.save()
		connector.process_reservation(res.name)
		self.assertEqual([r.cfe_type for r in self.documents(res)], ["e-ticket", "nc-e-ticket", "e-factura"])

	def test_a_number_copied_wrong_is_corrected_with_a_reason(self):
		self.core.contingency = True
		res = self.stay()
		connector.process_reservation(res.name)
		[cfe] = self.documents(res)
		api.record_manual(cfe.name, "portal", 121, "A", "1234", "2026-12-07T10:30")
		[shown] = [r for r in api.pending(PROP)["recorded"] if r["name"] == cfe.name]
		self.assertEqual((shown["serie"], shown["number"], shown["issued_at"]), ("A", "1234", "2026-12-07T10:30"))
		with self.assertRaisesRegex(frappe.ValidationError, texts.CORRECTION_REASON):
			api.record_manual(cfe.name, "portal", 121, "A", "1243", "2026-12-07T10:30")
		out = api.record_manual(cfe.name, "portal", 121, "A", "1243", "2026-12-07T10:30", correction_reason="Cifras cambiadas")
		self.assertEqual(out["number"], "1243")
		[cfe] = self.documents(res)
		history = json.loads(cfe.request_json)["manual_history"]
		self.assertEqual([(h["number"], h.get("correction_reason")) for h in history],
		                 [("1234", None), ("1243", "Cifras cambiadas")])

	def test_the_iva_core_could_not_give_when_the_stay_changed_is_not_lost(self):
		from kamra_uy.pure import turismo

		res = self.resident()
		connector.process_reservation(res.name)
		self.core.down = True
		with patch.object(turismo, "en_alta_temporada", return_value=True):
			res = frappe.get_doc("Reservation", res.name)
			res.check_out_date = d(3)
			res.save()
		res.reload()
		self.assertEqual([float(r.gst_rate) for r in res.night_rates], [10.0] * 3)
		self.assertAlmostEqual(float(res.amount_after_tax), float(res.amount_before_tax) * 1.1, places=2)
		connector.process_reservation(res.name)
		[waiting] = self.waiting(res)
		self.assertIn("sin respuesta", waiting.error)
		self.assertEqual(api.folio_fiscal_documents(connector._guest_folio(res.name))["state"], "pending")
		self.core.down = False
		connector.process_reservation(res.name)
		self.assertEqual(self.waiting(res), [])
		self.assertEqual([r.total for r in self.documents(res)], ["200.00", "100.00"])

	def leaves_before_core_is_back(self, res, change, in_season: bool, net: float) -> list:
		"""Una noche cargada, `change` con core caído, paga y se va; core vuelve después. La reserva, la cuenta y lo
		pagado, con el IVA de la factura: `net` + 10 %. Devuelve los CFE."""
		from kamra.folio import post_room_night

		from kamra_uy.pure import turismo

		connector.process_reservation(res.name)
		post_room_night(frappe.get_doc("Reservation", res.name), d(0))
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), net)
		self.core.down = True
		with patch.object(turismo, "en_alta_temporada", return_value=in_season):
			change()
		connector.process_reservation(res.name)
		self.assertEqual(len(self.documents(res)), 1)
		res.reload()
		total = round(net * 1.1, 2)
		self.assertEqual((float(res.amount_before_tax), float(res.amount_after_tax)), (net, total))
		folio = frappe.get_doc("Folio", self.settle_and_close(res, 3))
		self.assertAlmostEqual(float(folio.grand_total), total, places=2)
		self.assertAlmostEqual(sum(float(p.amount) for p in folio.payments), total, places=2)
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		self.core.down = False
		connector.process_reservation(res.name)
		self.assertEqual(self.waiting(res), [])
		# ningún cargo a otra tasa que la de su factura, y una sola factura viva
		self.assertEqual([r.error for r in connector._rows(res.name, kind="Reconcile") if r.error], [])
		first, credit, invoice = self.documents(res)
		self.assertEqual((credit.kind, credit.references_cfe, credit.total), ("Credit note", first.name, first.total))
		self.assertEqual(float(invoice.total), net)
		self.assertEqual({ln["rate"] for ln in json.loads(invoice.lines_json)}, {"10"})
		return [first, credit, invoice]

	def test_the_company_asked_for_with_core_down_is_charged_the_iva_of_its_invoice(self):
		# fuera de temporada: el uruguayo, sin IVA; su empresa, el 10. Con un cupón del 10 %, se cobraban 270 y la factura
		# salía por 297
		self.core.season = set()
		guest = make_guest("UT Huésped Fiscal", residence_country="Uruguay", uy_document_country="Uruguay",
		                   id_type="National ID", id_number="12345672")
		voucher = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "discount_type": "Percent", "value": 10,
		                          "voucher_code": f"UT460{uuid.uuid4().hex[:4].upper()}", "min_nights": 1, "max_uses": 0,
		                          }).insert(ignore_permissions=True).name
		res = make_reservation(PROP, self.rt, d(0), d(3), status="Checked In", room=self.room, guest=guest,
		                       voucher=voucher)
		company = self.company()
		docs = self.leaves_before_core_is_back(
			res, lambda: kamra_api.change_stay_company(res.name, "La pidió al salir", company=company),
			in_season=False, net=270.0)
		self.assertEqual([r.cfe_type for r in docs], ["e-ticket", "nc-e-ticket", "e-factura"])

	def test_the_document_corrected_with_core_down_is_charged_the_iva_of_its_invoice(self):
		# en temporada, de extranjero con su foto (sin IVA) a uruguayo (el 10)
		res = self.stay(nights=3)

		def corrected():
			guest = frappe.get_doc("Guest", res.guest)
			guest.uy_document_country = "Uruguay"
			guest.save(ignore_permissions=True)

		self.leaves_before_core_is_back(res, corrected, in_season=True, net=300.0)


class TestTheCfeOnTheFolio(FiscalCase):
	"""HR-307: recepción ve el CFE de la reserva en su folio (kamra.api.folio_invoice, `fiscal_documents`), pendiente,
	en contingencia o emitido con su serie y número, y el aviso de la residencia; y llega a /facturas desde el menú
	(kamra.api.property_locale, `desk_pages`) y desde la propia tarjeta mientras algo no esté emitido."""

	PAGE = "/facturas?property=" + quote(PROP)

	def card(self, res) -> dict | None:
		return kamra_api.folio_invoice(connector._guest_folio(res.name))["fiscal_documents"]

	def test_the_issued_cfe_shows_with_its_type_series_and_number_before_the_bill_is_settled(self):
		res = self.stay()
		connector.process_reservation(res.name)
		[cfe] = self.documents(res)
		bill = kamra_api.folio_invoice(connector._guest_folio(res.name))
		card = bill["fiscal_documents"]
		self.assertEqual((card["title"], card["state"], card["notice"], card["link"]),
		                 (model.DESK_TITLE, "issued", "", None))
		[doc] = card["documents"]
		self.assertEqual((doc["label"], doc["state"], doc["number"]),
		                 ("e-Factura de Exportación", "issued", f"Serie A, número {cfe.number}"))
		# la factura de Kamra sigue siendo provisional y no lleva bloque impreso: el CFE no es el de ZATCA
		self.assertIsNone(bill["statutory"])
		self.assertFalse(bill["document"]["is_final"])

	def test_a_cfe_in_contingency_shows_as_such_and_leads_to_the_pending_invoices_until_it_is_recorded(self):
		self.core.contingency = True
		res = self.stay()
		connector.process_reservation(res.name)
		card = self.card(res)
		self.assertEqual(card["state"], "contingency")
		[doc] = card["documents"]
		self.assertEqual((doc["state"], doc["number"], doc["text"]), ("contingency", None, texts.NOT_ALONE))
		self.assertEqual(card["link"], {"label": model.PENDING_PAGE, "url": self.PAGE})

		[item] = [i for i in api.pending(PROP)["items"] if i["reservation"] == res.name]
		api.record_manual(item["name"], "portal", 121, "A", "0001234", "2026-12-07T10:30")
		card = self.card(res)
		self.assertEqual((card["state"], card["link"]), ("issued", None))
		self.assertEqual(card["documents"][0]["number"], "Serie A, número 1234")

	def test_a_core_that_does_not_answer_leaves_the_cfe_pending(self):
		self.core.down = True
		res = self.stay()
		connector.process_reservation(res.name)
		card = self.card(res)
		self.assertEqual((card["state"], card["notice"]), ("pending", ""))
		self.assertEqual(card["link"], {"label": model.PENDING_PAGE, "url": self.PAGE})

	def test_without_the_residence_the_folio_says_what_to_do(self):
		res = self.stay()
		# sin ganchos, como un dato viejo: el DNI no dice de qué país es y la residencia no vale (HR-346)
		frappe.db.set_value("Guest", res.guest, "uy_document_country", None)
		connector.process_reservation(res.name)
		card = self.card(res)
		self.assertEqual((card["state"], card["notice"], card["documents"]), ("pending", texts.RESIDENCE_MISSING, []))
		self.assertEqual(card["link"], {"label": model.PENDING_PAGE, "url": self.PAGE})

	def test_a_booking_not_checked_in_has_no_card(self):
		res = make_reservation(PROP, self.rt, d(1), d(3), room=self.room)
		folio = connector._guest_folio(res.name)
		if folio:
			self.assertIsNone(kamra_api.folio_invoice(folio)["fiscal_documents"])
		self.assertIsNone(api.folio_fiscal_documents("FOLIO-QUE-NO-EXISTE"))

	def test_the_menu_takes_the_desk_to_the_pending_invoices(self):
		self.assertEqual(kamra_api.property_locale(PROP)["desk_pages"], [
			{"label": model.PENDING_PAGE, "url": self.PAGE,
			 "roles": ["Front Desk", "Finance", "Hotel Admin", "System Manager", "Administrator"]}])


class TestDiscountByNight(FiscalCase):
	"""HR-235: el descuento de la reserva se reparte entre las noches, proporcional al importe de cada una y con el
	redondeo en la última, y cada trozo va con la fecha de su noche, para que core le ponga la tasa de esa noche."""

	def setUp(self):
		super().setUp()
		self.core.seasons = True

	@staticmethod
	def nights(res) -> list:
		return sorted(res.night_rates, key=lambda row: str(row.stay_date))

	def resident_stay(self, check_in: str, check_out: str, discount: float, rates=(), room: str | None = None):
		"""Un residente (consumidor final) con su descuento, que hace el check-in como en recepción."""
		guest = make_guest("UT Huésped Residente", residence_country="Uruguay", id_type="National ID",
		                   id_number="19119187")
		res = make_reservation(PROP, self.rt, check_in, check_out, room=room or self.room, guest=guest)
		for row, rate in zip(self.nights(res), rates, strict=False):
			frappe.db.set_value("Reservation Night Rate", row.name, "rate", rate)
		frappe.db.set_value("Reservation", res.name, "discount_amount", discount)
		res = frappe.get_doc("Reservation", res.name)
		res.flags.allow_past_check_in = True
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		return res

	@staticmethod
	def by_rate(lines: list[dict]) -> dict[str, float]:
		out: dict[str, float] = {}
		for ln in lines:
			out[ln["rate"]] = out.get(ln["rate"], 0) + float(ln["unit_amount"])
		return out

	def test_each_night_takes_its_share_of_the_discount_and_the_last_one_the_rounding(self):
		res = make_reservation(PROP, self.rt, "2025-11-14", "2025-11-17", room=self.room)

		def pieces() -> list[tuple]:
			return [(ln["line_id"], ln["date"], ln["kind"], ln["amount"]) for ln in connector.stay_lines(res)
			        if ln["line_id"].endswith(":Discount")]

		for row, rate in zip(self.nights(res), (100, 100, 200), strict=True):
			row.rate = rate
		res.discount_amount = 50
		self.assertEqual(pieces(), [("2025-11-14:Discount", "2025-11-14", "room", "-12.50"),
		                            ("2025-11-15:Discount", "2025-11-15", "room", "-12.50"),
		                            ("2025-11-16:Discount", "2025-11-16", "room", "-25.00")])
		for row in res.night_rates:
			row.rate = 100
		res.discount_amount = 100
		self.assertEqual([p[3] for p in pieces()], ["-33.33", "-33.33", "-33.34"])
		# los huéspedes adicionales no llevan el descuento (kamra.pricing.quote): no cuentan en el reparto (HR-448)
		for row, rate in zip(self.nights(res), (100, 100, 200), strict=True):
			row.rate = rate
		res.over_capacity_charge = 50
		res.discount_amount = 55
		self.assertEqual([p[3] for p in pieces()], ["-13.75", "-13.75", "-27.50"])
		# sin ninguna noche con importe no hay con qué repartir: el descuento va entero con la primera, como antes
		for row in res.night_rates:
			row.rate = 0
		res.over_capacity_charge = 0
		res.discount_amount = 10
		self.assertEqual(pieces(), [("2025-11-14:Discount", "2025-11-14", "room", "-10.00")])

	def test_across_the_season_each_piece_of_the_discount_takes_the_rate_of_its_night(self):
		cases = (("2025-11-14", "2025-11-17", ["0", "0", "10"]),   # 14 y 15-nov exentas, 16-nov al 10 %
		         ("2026-04-04", "2026-04-07", ["10", "10", "0"]))  # sábado y domingo de Pascua al 10 %, el lunes no
		for n, (check_in, check_out, rates) in enumerate(cases):
			with self.subTest(check_in=check_in):
				self.core.calls.clear()
				room = make_room(PROP, self.rt, f"UYF-2{n}")
				res = self.resident_stay(check_in, check_out, discount=60, rates=(100, 100, 200), room=room)
				res.reload()
				self.assertEqual([float(r.gst_rate) for r in self.nights(res)], [float(r) for r in rates])
				[asked] = self.core.bodies("/v1/fiscal/iva/determine")
				nights = [ln["date"] for ln in asked["lines"] if ln["line_id"].endswith(":Room")]
				self.assertEqual([ln["date"] for ln in asked["lines"] if ln["line_id"].endswith(":Discount")], nights)

				self.assertEqual(connector.process_reservation(res.name), {"sent": 1, "pending": 0, "attention": 0})
				[sent] = self.core.bodies("/v1/fiscal/cfe")
				rooms = [ln for ln in sent["lines"] if ln["line_id"].endswith(":Room")]
				pieces = [ln for ln in sent["lines"] if ln["line_id"].endswith(":Discount")]
				self.assertEqual([(ln["line_id"].split(":")[0], ln["rate"]) for ln in pieces],
				                 [(ln["line_id"].split(":")[0], ln["rate"]) for ln in rooms])
				self.assertEqual([ln["unit_amount"] for ln in pieces], ["-15.00", "-15.00", "-30.00"])
				# el IVA del descuento cuadra con el de las noches que rebaja: cada tasa baja lo mismo que la estancia
				# entera (60 de 400, el 15 %)
				self.assertEqual({r: -total / self.by_rate(rooms)[r] for r, total in self.by_rate(pieces).items()},
				                 {"0": 0.15, "10": 0.15})

				desired = connector.adjust_iva(res)["lines"]
				without = [ln for ln in desired if not ln["line_id"].endswith(":Discount")]
				self.assertEqual(model.room_rate_by_date(desired), model.room_rate_by_date(without))

	def test_a_discount_bigger_than_the_nights_before_the_season_no_longer_leaves_a_rate_negative(self):
		# 15-nov exenta y 16-nov al 10 %: con los 150 del descuento en la primera noche, la tasa exenta quedaba en -50 y
		# core no emitía el CFE
		res = self.resident_stay("2025-11-15", "2025-11-17", discount=150, rates=(100, 100))
		self.assertEqual(connector.process_reservation(res.name), {"sent": 1, "pending": 0, "attention": 0})
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual([(ln["line_id"], ln["unit_amount"], ln["rate"]) for ln in sent["lines"]
		                  if ln["line_id"].endswith(":Discount")],
		                 [("2025-11-15:Discount", "-75.00", "0"), ("2025-11-16:Discount", "-75.00", "10")])

	def test_with_core_down_at_check_in_each_night_has_its_rate_and_its_share_of_the_discount(self):
		# core no contestó en el check-in y cada noche lleva ya el IVA de las reglas de Kamra (HR-458); la tarea del CFE lo
		# confirma, y cada trozo del descuento, que va a la tasa de su noche, no le cambia la tasa a ninguna
		self.core.down = True
		res = self.resident_stay("2025-11-14", "2025-11-17", discount=60, rates=(100, 100, 200))
		res.reload()
		self.assertEqual([float(r.gst_rate) for r in self.nights(res)], [0.0, 0.0, 10.0])
		self.core.down = False
		self.assertEqual(connector.process_reservation(res.name), {"sent": 1, "pending": 0, "attention": 0})
		res.reload()
		self.assertEqual([float(r.gst_rate) for r in self.nights(res)], [0.0, 0.0, 10.0])
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual([(ln["line_id"], ln["unit_amount"], ln["rate"]) for ln in sent["lines"]
		                  if ln["line_id"].endswith(":Discount")],
		                 [("2025-11-14:Discount", "-15.00", "0"), ("2025-11-15:Discount", "-15.00", "0"),
		                  ("2025-11-16:Discount", "-30.00", "10")])

	def test_at_the_close_the_bill_spreads_the_discount_like_the_check_in(self):
		res = self.resident_stay("2025-11-14", "2025-11-17", discount=60, rates=(100, 100, 200))
		connector.process_reservation(res.name)
		[sent] = self.core.bodies("/v1/fiscal/cfe")
		folio = frappe.get_doc("Folio", self.settle_and_close(res, 3, start="2025-11-14"))
		bill = connector.account_lines([folio])
		self.assertEqual([(ln["date"], ln["amount"]) for ln in bill if ln.get("charge")],
		                 [(ln["line_id"].split(":")[0], ln["unit_amount"]) for ln in sent["lines"]
		                  if ln["line_id"].endswith(":Discount")])
		core_property, client = connector.client_for(PROP)
		desired, _ = connector.determine(client, core_property, res, bill, connector.guest_inputs(res),
		                                 connector._currency(PROP), [])
		self.assertEqual([ln["rate"] for ln in desired if ln.get("charge")], ["0", "0", "10"])
		# Kamra cobra el descuento con cada noche, a la tasa de esa noche (HR-448): nada que avisar
		self.assertEqual(connector._posted_at_other_rate([folio], desired), 0)

	def test_a_stay_with_a_voucher_gets_nothing_more_at_check_out(self):
		# I-2 y M-6: noches sin IVA y con él, y cupón: la cuenta suma el total y el cierre no pide ninguna nota de crédito
		res = self.resident_stay("2025-11-14", "2025-11-17", discount=60, rates=(100, 100, 200))
		connector.process_reservation(res.name)
		before = [r.name for r in self.documents(res)]
		folio = frappe.get_doc("Folio", self.settle_and_close(res, 3, start="2025-11-14"))
		self.assertAlmostEqual(float(folio.grand_total), 357.0, places=2)  # 340 + el 10 % de 170
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		connector.process_reservation(res.name)
		self.assertEqual([r.name for r in self.documents(res)], before)

	def test_on_the_bill_the_discount_follows_the_nights_still_charged(self):
		def charge(name: str, kind: str, amount: float, day: str, **extra) -> frappe._dict:
			return frappe._dict(name=name, charge_type=kind, amount=amount, posting_date=day, description=kind, gst_rate=0,
			                    **extra)

		def lines(*charges) -> list[tuple]:
			return [(ln["line_id"], ln["date"], ln["amount"]) for ln in connector.account_lines(
				[frappe._dict(charges=list(charges))]) if ln["line_id"].startswith("dto")]

		# la noche anulada ya no lleva descuento
		self.assertEqual(lines(charge("r14", "Room", 100, "2025-11-14"), charge("r15", "Room", 100, "2025-11-15"),
		                       charge("r16", "Room", 200, "2025-11-16"),
		                       charge("v16", "Room", -200, "2025-11-17", reversal_of="r16"),
		                       charge("dto", "Discount", -60, "2025-11-14")),
		                 [("dto:2025-11-14", "2025-11-14", "-30.00"), ("dto:2025-11-15", "2025-11-15", "-30.00")])
		# sin noches en la cuenta, el descuento va como está
		self.assertEqual(lines(charge("dto", "Discount", -60, "2025-11-14")), [("dto", "2025-11-14", "-60.00")])


class TestGroupMasterFolio(FiscalCase):
	"""HR-362: el folio maestro de un grupo (folio «Group», que Kamra ancla a la reserva principal) lleva las noches de
	todas las habitaciones. Cada cargo cuenta para su habitación (connector.owner): el ajuste de cierre de la principal
	no factura las noches que ya facturó el check-in de las otras, lo cargado solo al maestro sale una vez al pagador
	del grupo, y al cerrar el maestro se concilia cada habitación."""

	def setUp(self):
		super().setUp()
		self.company = frappe.get_doc({"doctype": "Corporate Account", "company_name": f"UT Grupo {uuid.uuid4().hex[:6]}",
		                               "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		self.gb = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Grupo Fiscal",
		                          "company": self.company, "check_in_date": d(0), "check_out_date": d(2),
		                          "status": "Confirmed"}).insert(ignore_permissions=True)
		# dos habitaciones del grupo, a nombre de su empresa (kamra.api.pickup_group_room les pone la del grupo), con
		# pasaporte argentino y su copia, a un RUT uruguayo: su IVA, el 10 (D-HR-179)
		self.main, self.other = (
			make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=make_room(PROP, self.rt, f"G{n}"),
			                 company=self.company, group_booking=self.gb.name,
			                 guest=make_guest(name, id_type="Passport", id_number=doc, uy_document_country="Argentina",
			                                  residence_country="Argentina", nationality="ARG",
			                                  id_file="/private/files/ut-pasaporte.png"))
			for n, name, doc in (("101", "UT Principal", "PA-1"), ("102", "UT Segunda", "PB-2")))
		# la habitación principal paga la habitación de todas: Kamra lleva cada noche al folio maestro
		self.gb.db_set({"master_reservation": self.main.name, "master_pays": "Room only"})
		for res in (self.main, self.other):
			connector.process_reservation(res.name)

	def post_nights(self, res, nights: int = 2) -> None:
		from kamra.folio import post_room_night

		res = frappe.get_doc("Reservation", res.name)
		for i in range(nights):
			post_room_night(res, d(i))

	def master(self) -> str:
		return frappe.db.get_value("Folio", {"group_booking": self.gb.name, "folio_type": "Group"})

	@staticmethod
	def settle(folio_name: str) -> None:
		from kamra.folio import _recalculate, close_folio

		folio = frappe.get_doc("Folio", folio_name)
		_recalculate(folio)
		if folio.balance:
			folio.append("payments", {"posting_date": d(0), "payment_kind": "Payment", "mode": "Tarjeta extranjera",
			                          "amount": folio.balance})
			_recalculate(folio)
			folio.save(ignore_permissions=True)
		close_folio(folio.name)

	def check_out(self, res) -> None:
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		self.settle(connector._guest_folio(res.name))
		connector.process_reservation(res.name)

	def close_master(self) -> None:
		self.settle(self.master())
		for res in (self.main, self.other):
			connector.process_reservation(res.name)

	def test_closing_the_master_bills_no_night_that_each_check_in_already_billed(self):
		self.post_nights(self.main)
		self.post_nights(self.other)
		master = frappe.get_doc("Folio", self.master())
		self.assertEqual(master.reservation, self.main.name)
		self.assertEqual(sorted(c.reservation for c in master.charges if c.charge_type == "Room"),
		                 sorted([self.main.name] * 2 + [self.other.name] * 2))
		# la otra habitación se va antes de cobrar el maestro (que sigue abierto, kamra.checkout): sus noches no se
		# devuelven
		self.check_out(self.other)
		self.close_master()
		for res in (self.main, self.other):
			[cfe] = self.documents(res)
			self.assertEqual(cfe.purpose, "Check-in")
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 2)
		self.assertFalse([p for p in self.core.paths() if p.endswith("/credit-note")])
		self.assertEqual([t.status for t in self.documents(self.other, kind="Reconcile")],
		                 ["Done", "Not needed", "Not needed"])

	def test_what_is_charged_only_to_the_master_goes_out_once_to_the_group_payer(self):
		self.post_nights(self.main)
		self.post_nights(self.other)
		kamra_api.add_folio_charge(self.master(), "Food & Beverage", "UT Cena del grupo", 300, posting_date=d(0))
		self.close_master()
		self.check_out(self.main)
		self.check_out(self.other)
		self.assertEqual(len(self.documents(self.other)), 1)
		_check_in, dinner = self.documents(self.main)
		sent = json.loads(dinner.request_json)
		self.assertEqual((sent["buyer"]["type"], sent["buyer"]["rut"]), ("rut", "219999990016"))
		# lo de la reserva principal ya facturado va a la misma tasa, pero la cena sale como cena (HR-448d), no como ajuste
		self.assertEqual([(ln["description"], ln["unit_amount"]) for ln in sent["lines"]],
		                 [(model.charge_text("Food & Beverage", "UT Cena del grupo", d(0), False), "300.00")])
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 3)

	def test_each_cfe_of_the_master_bills_its_room_at_the_rut_rate_and_the_annex_lists_its_guests(self):
		# el anexo de cada habitación lleva a los suyos; a core no viaja, que sin exportación no va (D-HR-179)
		frappe.get_doc({"doctype": "Stay Occupant", "parent": self.other.name, "parenttype": "Reservation",
		                "parentfield": "occupants", "full_name": "UT Acompañante BR", "age": 40,
		                "id_type": "Passport", "id_number": "BR777", "nationality": "Brazil"}).db_insert()
		# una noche más en cada habitación, después del check-in: el maestro la lleva y ningún check-in la facturó
		self.post_nights(self.main, 3)
		self.post_nights(self.other, 3)
		master = frappe.get_doc("Folio", self.master())
		self.close_master()
		annex = {}
		for res in (self.main, self.other):
			_check_in, night = self.documents(res)
			sent = json.loads(night.request_json)
			self.assertEqual(({ln["rate"] for ln in sent["lines"]}, sent["buyer"]["type"]), ({"10"}, "rut"))
			self.assertNotIn("guests_annex", sent)
			[extra] = [c for c in master.charges if c.reservation == res.name and str(c.posting_date) == d(2)]
			self.assertEqual(sum(float(ln["unit_amount"]) for ln in sent["lines"]), float(extra.amount))
			annex[res.name] = [g["name"] for g in connector.guest_inputs(frappe.get_doc("Reservation", res.name))["annex"]]
		titular = {r.name: frappe.db.get_value("Guest", r.guest, "full_name") for r in (self.main, self.other)}
		self.assertEqual(annex, {self.main.name: [titular[self.main.name]],
		                         self.other.name: [titular[self.other.name], "UT Acompañante BR"]})


class TestGroupWhoseMainRoomDoesNotStay(FiscalCase):
	"""HR-375: la principal del grupo (la ancla del folio maestro) no se aloja con el maestro ya abierto. El dinero del
	grupo en el maestro no es su seña, y lo cargado a mano en el maestro sale una vez, al pagador del grupo
	(connector.group_payer), con la ancla de Kamra o reanclado por recepción."""

	post_nights = TestGroupMasterFolio.post_nights
	master = TestGroupMasterFolio.master
	settle = staticmethod(TestGroupMasterFolio.settle)

	def setUp(self):
		super().setUp()
		self.company = frappe.get_doc({"doctype": "Corporate Account", "company_name": f"UT Grupo {uuid.uuid4().hex[:6]}",
		                               "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		self.gb = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Grupo Sin Principal",
		                          "company": self.company, "check_in_date": d(0), "check_out_date": d(2),
		                          "status": "Confirmed"}).insert(ignore_permissions=True)
		# la principal aún no llegó; la segunda está en casa y su check-in ya facturó sus dos noches
		self.main, self.other = (
			make_reservation(PROP, self.rt, d(0), d(2), status=status, room=make_room(PROP, self.rt, f"G{n}"),
			                 company=self.company, group_booking=self.gb.name,
			                 guest=make_guest(name, id_type="Passport", id_number=doc, uy_document_country="Argentina",
			                                  residence_country="Argentina", nationality="ARG",
			                                  id_file="/private/files/ut-pasaporte.png"))
			for n, name, doc, status in (("301", "UT Principal Ausente", "PC-3", "Confirmed"),
			                             ("302", "UT Segunda En Casa", "PD-4", "Checked In")))
		self.gb.db_set({"master_reservation": self.main.name, "master_pays": "Room only"})
		connector.process_reservation(self.other.name)
		# las noches de la segunda van al maestro, que Kamra ancla a la principal (viva mientras está «Confirmed»)
		self.post_nights(self.other)
		self.assertEqual(frappe.db.get_value("Folio", self.master(), "reservation"), self.main.name)

	def cancel_main(self) -> None:
		res = frappe.get_doc("Reservation", self.main.name)
		res.status = "Cancelled"
		frappe.flags.kamra_cancelling = True  # como kamra.api._do_cancel
		try:
			res.save(ignore_permissions=True)
		finally:
			frappe.flags.kamra_cancelling = False

	def test_the_group_money_in_the_master_is_never_the_deposit_of_its_main_room(self):
		from kamra import folio as folio_mod

		master = frappe.get_doc("Folio", self.master())
		folio_mod._recalculate(master)
		self.assertGreater(master.balance, 0)
		# el grupo paga a cuenta en el maestro las noches de la segunda habitación
		master.append("payments", {"posting_date": d(0), "payment_kind": "Payment", "mode": "Tarjeta extranjera",
		                           "amount": master.balance})
		folio_mod._recalculate(master)
		master.save(ignore_permissions=True)
		# la principal no viene (kamra.folio.apply_no_show): «No Show» sin sus ganchos, la penalidad en su folio propio
		# y nada pagado en él
		frappe.db.set_value("Reservation", self.main.name, "status", "No Show")
		main = frappe.get_doc("Reservation", self.main.name)
		self.assertGreater(folio_mod.post_policy_fee(main, "First Night", "No-show charge (First Night)",
		                                             posting_date=d(0)), 0)
		for name in (connector._guest_folio(main.name), self.master()):
			forfeit.on_folio_update(frappe.get_doc("Folio", name))
		# lo pagado en el maestro no es suyo: no le queda nada retenido que facturar
		self.assertFalse(forfeit._due(main))
		forfeit.process(main.name)
		self.assertEqual(self.documents(main), [])
		[cfe] = self.documents(self.other)
		self.assertEqual(cfe.purpose, "Check-in")
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 1)

	def dinner_goes_once_to_the_other_room(self, reanchor: bool) -> None:
		kamra_api.add_folio_charge(self.master(), "Food & Beverage", "UT Cena del grupo", 300, posting_date=d(0))
		master = frappe.get_doc("Folio", self.master())
		[dinner] = [c for c in master.charges if c.description == "UT Cena del grupo"]
		self.assertEqual(dinner.reservation, self.main.name)
		self.cancel_main()
		if reanchor:
			# recepción pone de principal a la habitación que sí está (Kamra mueve el maestro con ella)
			kamra_api.set_group_master(self.gb.name, self.other.name)
			self.assertEqual(frappe.db.get_value("Folio", self.master(), "reservation"), self.other.name)
		self.settle(self.master())
		for res in (self.main, self.other):
			connector.process_reservation(res.name)
		self.assertEqual(self.documents(self.main), [])
		check_in, billed = self.documents(self.other)
		self.assertEqual(check_in.purpose, "Check-in")
		sent = json.loads(billed.request_json)
		self.assertEqual(sum(Decimal(ln["unit_amount"]) * Decimal(ln.get("quantity", 1)) for ln in sent["lines"]),
		                 Decimal("300.00"))
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 2)

	def test_when_the_main_room_does_not_stay_the_master_dinner_goes_once_to_the_group_payer(self):
		self.dinner_goes_once_to_the_other_room(reanchor=False)

	def test_reanchored_by_the_desk_the_master_dinner_goes_once_to_the_new_main_room(self):
		self.dinner_goes_once_to_the_other_room(reanchor=True)


class TestCoreEvent(FiscalCase):
	def test_cfe_updated_brings_the_dgi_state_and_ignores_older_or_foreign_events(self):
		res = self.stay()
		connector.process_reservation(res.name)
		[row] = self.documents(res)
		cfe = {**self.core.cfes[row.core_cfe_id], "dgi_status": "accepted", "updated_at": "2026-12-20T16:00:00Z"}
		event = {"event_id": str(uuid.uuid4()), "type": "cfe.updated", "property": CODE, "cfe": cfe}
		self.assertEqual(webhook.receive(*signed(event, SECRET))["ok"], True)
		self.assertEqual(frappe.db.get_value(connector.DOCTYPE, row.name, "dgi_status"), "accepted")

		older = {**event, "event_id": str(uuid.uuid4()), "cfe": {**cfe, "updated_at": "2026-12-20T15:59:00Z"}}
		self.assertEqual(webhook.receive(*signed(older, SECRET)), {"duplicate": True})
		unknown = {**event, "event_id": str(uuid.uuid4()), "cfe": {**cfe, "cfe_id": str(uuid.uuid4())}}
		self.assertEqual(webhook.receive(*signed(unknown, SECRET)), {"ignored": True})
		with self.assertRaises(frappe.PermissionError):
			webhook.receive(*signed(event, "otro-secreto-que-no-es"))
		with self.assertRaises(webhook.InvalidEvent):
			webhook.receive(b"{}", {})


class TestInvoiceCurrency(FiscalCase):
	"""HR-316 (D-HR-57, D-HR-60): recepción elige antes del check-in si la factura sale en dólares o en pesos; por
	defecto, dólares del 16 de noviembre al domingo de Turismo y pesos el resto del año. Los precios siguen en dólares:
	solo el CFE se convierte, con la cotización del BCU que carga Kamra (aquí, 1 UYU = 0,025 USD: 40 pesos por dólar),
	y lleva su tipo de cambio. La nota de crédito sale en la moneda de su factura."""

	invoice_in = None

	def foreigner(self):
		return make_guest("UT Huésped Moneda", residence_country="Argentina", uy_document_country="Argentina",
		                  id_type="DNI", id_number="30111222",
		                  id_file="/private/files/ut-dni.png")

	def checked_in(self, check_in: str, check_out: str):
		"""Un check-in en esas fechas, como en recepción pero sin elegir moneda."""
		res = make_reservation(PROP, self.rt, check_in, check_out, room=self.room, guest=self.foreigner())
		res = frappe.get_doc("Reservation", res.name)
		res.flags.allow_past_check_in = True
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		connector.process_reservation(res.name)
		return res

	def sent(self) -> dict:
		[body] = self.core.bodies("/v1/fiscal/cfe")
		return body

	def test_a_check_in_in_high_season_is_invoiced_in_dollars_with_the_bcu_rate(self):
		res = self.checked_in("2025-12-20", "2025-12-22")
		body = self.sent()
		self.assertEqual((body["currency"], body["fx_rate"]), ("USD", "40"))
		self.assertEqual([ln["unit_amount"] for ln in body["lines"]], ["100.00", "100.00"])
		[cfe] = self.documents(res)
		self.assertEqual((cfe.currency, cfe.source_currency or "", cfe.total), ("USD", "", "200.00"))

	def test_a_check_in_out_of_season_is_invoiced_in_pesos_converted_from_the_dollars(self):
		res = self.checked_in("2026-05-10", "2026-05-12")
		body = self.sent()
		self.assertEqual((body["currency"], body["fx_rate"]), ("UYU", "1"))
		self.assertEqual([ln["unit_amount"] for ln in body["lines"]], ["4000.00", "4000.00"])
		self.assertTrue(all("source_amount" not in ln for ln in body["lines"]))
		[cfe] = self.documents(res)
		self.assertEqual((cfe.currency, cfe.source_currency, cfe.source_fx_rate, cfe.total),
		                 ("UYU", "USD", "40", "8000.00"))
		# el precio no cambia: la reserva y su IVA siguen en dólares
		res.reload()
		self.assertEqual(float(res.amount_before_tax), 200.0)
		self.assertEqual(self.core.bodies("/v1/fiscal/iva/determine")[-1]["lines"][0]["currency"], "USD")

	def booked_today(self):
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, guest=self.foreigner())
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Clean")
		return res

	def test_the_check_in_screen_proposes_by_season_and_says_the_rate(self):
		res = self.booked_today()
		offer = kamra_checkin.checkin_flow(res.name)["invoice_currency"]
		self.assertEqual([o["code"] for o in offer["options"]], ["USD", "UYU"])
		self.assertEqual(offer["currency"], model.proposed_currency(d(0)))
		self.assertEqual(offer["title"], model.CURRENCY_TITLE)
		usd, uyu = offer["options"]
		self.assertIn("1 USD = 40 UYU", usd["note"])
		self.assertIn("se convierten de USD", uyu["note"])

	def test_the_desk_picks_the_other_currency_and_the_cfe_goes_out_in_it(self):
		res = self.booked_today()
		other = "UYU" if model.proposed_currency(d(0)) == "USD" else "USD"
		kamra_api.check_in(res.name, invoice_currency=other)
		connector.process_reservation(res.name)
		body = self.sent()
		self.assertEqual(body["currency"], other)
		self.assertEqual(body["fx_rate"], "40" if other == "USD" else "1")
		self.assertEqual([ln["unit_amount"] for ln in body["lines"]],
		                 ["100.00", "100.00"] if other == "USD" else ["4000.00", "4000.00"])

	def test_a_currency_the_hotel_does_not_invoice_in_is_refused_and_the_guest_stays_out(self):
		res = self.booked_today()
		with self.assertRaises(frappe.ValidationError):
			kamra_api.check_in(res.name, invoice_currency="EUR")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")

	def test_the_credit_note_of_an_invoice_in_pesos_goes_in_pesos(self):
		res = self.checked_in("2026-05-10", "2026-05-12")
		frappe.db.set_value("Reservation", res.name, "status", "Confirmed")
		connector.queue_task(frappe.get_doc("Reservation", res.name), "Void", None, texts.REASON_CHECK_IN_UNDONE)
		connector.process_reservation(res.name)
		original, credit = self.documents(res)
		self.assertEqual((credit.kind, credit.currency), ("Credit note", "UYU"))
		sent = self.core.bodies(f"/v1/fiscal/cfe/{original.core_cfe_id}/credit-note")[0]
		self.assertEqual(sorted(ln["amount"] for ln in sent["lines"]), ["4000.00", "4000.00"])
		self.assertTrue(all(set(ln) == {"line_id", "amount"} for ln in sent["lines"]))
		# y ya no queda nada cubierto: ni en pesos ni en dólares
		self.assertEqual(connector.covered(res.name), [])

	def test_a_stay_extended_at_close_is_billed_in_the_currency_of_its_check_in(self):
		res = self.checked_in("2026-05-10", "2026-05-12")
		frappe.db.set_value("Reservation", res.name, "check_out_date", "2026-05-13")
		self.settle_and_close(frappe.get_doc("Reservation", res.name), 3, start="2026-05-10")
		connector.process_reservation(res.name)
		first, extension = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual((first["currency"], extension["currency"]), ("UYU", "UYU"))
		self.assertEqual(sum(float(ln["unit_amount"]) for ln in extension["lines"]), 4000.0)

	def test_the_pending_invoices_page_says_the_rate_to_type_in_the_portal(self):
		self.core.contingency = True
		low = self.checked_in("2026-05-10", "2026-05-12")
		high = make_reservation(PROP, self.rt, "2025-12-20", "2025-12-22", room=make_room(PROP, self.rt, "UYF-102"),
		                        guest=self.foreigner())
		high = frappe.get_doc("Reservation", high.name)
		high.flags.allow_past_check_in = True
		high.status = "Checked In"
		high.save(ignore_permissions=True)
		connector.process_reservation(high.name)
		items = {i["reservation"]: i for i in api.pending(PROP)["items"]}
		self.assertEqual((items[low.name]["currency"], items[low.name]["fx"]),
		                 ("UYU", model.CONVERTED_LINE.format(source="USD", rate="40")))
		self.assertEqual([ln["amount"] for ln in items[low.name]["lines"]], ["4000.00", "4000.00"])
		self.assertEqual((items[high.name]["currency"], items[high.name]["fx"]),
		                 ("USD", model.FX_LINE.format(currency="USD", rate="40")))



class TestTheDepositBeforeArrival(FiscalCase):
	"""HR-125 (D-HR-74, respuesta del estudio a la pregunta 11): la seña cobrada antes de la llegada NO emite CFE; su
	comprobante es el recibo del hotel (R-<n>, HR-349) y el de Mercado Pago. La estancia entera se factura una sola vez,
	en el check-in, y ese CFE lleva la seña como lo ya cobrado: al huésped le queda por pagar la estancia menos la seña.
	La seña PERDIDA (cancelación fuera de plazo o no-show) es otra cosa: fiscal.forfeit, HR-347 (test_forfeit_flow)."""

	def test_the_deposit_issues_no_cfe_only_its_receipt_and_the_check_in_invoice_deducts_it(self):
		from kamra.folio import open_folio

		from kamra_uy.payments import webhook as payments_webhook
		from kamra_uy.payments.tests.fixtures import event as payment_event
		from kamra_uy.receipts import issue as receipts

		guest = make_guest("UT Huésped Seña", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="DNI", id_number="30111222", id_file="/private/files/ut-dni.png")
		# la reserva web: retenida hasta que llega el pago de la seña (kamra.public_api.book)
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Pending Payment", room=self.room, guest=guest,
		                       hold_expires_on=frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=30))
		folio = open_folio(res)

		# 1) pagar la seña: el recibo, y ningún CFE (ni tarea en UY CFE ni POST /v1/fiscal/cfe a core)
		payments_webhook.receive(*signed(payment_event("payment.approved", folio, amount="80.00", purpose="deposit")))
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")
		[receipt] = frappe.get_all(receipts.DOCTYPE, filters={"reservation": res.name}, fields=["kind", "amount"])
		self.assertEqual((receipt.kind, receipt.amount), ("Receipt", 80.0))
		self.assertEqual(connector.process_reservation(res.name), {"sent": 0, "pending": 0, "attention": 0})
		self.assertEqual(frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name}), [])
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])

		# 2) el check-in: un CFE por la estancia entera (la seña no se facturó antes) con la seña como lo ya cobrado
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Clean")
		kamra_api.check_in(res.name, invoice_currency="USD")
		connector.process_reservation(res.name)
		[body] = self.core.bodies("/v1/fiscal/cfe")
		self.assertEqual(sum(Decimal(ln["unit_amount"]) * Decimal(ln["quantity"]) for ln in body["lines"]),
		                 Decimal("200.00"))
		self.assertEqual(body["payments"], [{"mode": "Payment Link", "amount": "80.00"}])
		[cfe] = self.documents(res)
		self.assertEqual((cfe.kind, cfe.total), ("Original", "200.00"))

		# 3) la salida: se cobra lo que falta (la estancia menos la seña), sin otro CFE ni otro recibo
		self.settle_and_close(res, 2)
		connector.process_reservation(res.name)
		paid = [p.amount for p in frappe.get_doc("Folio", folio).payments]
		self.assertEqual(paid, [80.0, 120.0])
		self.assertEqual(len(self.documents(res)), 1)
		self.assertEqual(len(frappe.get_all(receipts.DOCTYPE, filters={"reservation": res.name})), 1)


class TestAShorterStayKeepsTheCent(FiscalCase):
	"""HR-448e (E5a): tres noches facturadas en el check-in y una dormida. Lo devuelto por la nota de crédito, con su IVA
	redondeado aparte, dejaba facturado 290,00 − 193,34 = 96,66 y la cuenta cobró 96,67: lo facturado es lo cobrado."""

	def invoiced(self, res) -> Decimal:
		total, rates = Decimal(0), {}
		for doc in self.documents(res):
			by: dict[str, Decimal] = {}
			for ln in json.loads(doc.lines_json or "[]"):
				if doc.kind == "Original":
					rates[(doc.name, ln["line_id"])] = ln["rate"]
					amount = Decimal(ln["unit_amount"]) * Decimal(ln.get("quantity") or 1)
				else:
					amount = Decimal(ln["amount"])
				rate = rates[(doc.name if doc.kind == "Original" else doc.references_cfe, ln["line_id"])]
				by[rate] = by.get(rate, Decimal(0)) + amount
			gross = sum((model._gross(n, r) for r, n in by.items()), Decimal(0))
			total += gross if doc.kind == "Original" else -gross
		return total

	def test_one_night_slept_of_three_billed_at_check_in(self):
		rt = make_room_type(PROP, "UYC", base_price=87.88)
		room = make_room(PROP, rt, "UYC-101")
		guest = make_guest("UT Huésped Céntimo", residence_country="Uruguay", uy_document_country="Uruguay",
		                   id_type="National ID", id_number="11111111")
		res = make_reservation(PROP, rt, d(0), d(3), status="Checked In", room=room, guest=guest)
		connector.process_reservation(res.name)
		self.assertEqual(self.invoiced(res), Decimal("290.00"))  # 263,64 + 26,36
		frappe.db.set_value("Reservation", res.name, {"check_out_date": d(1), "status": "Checked Out"},
		                    update_modified=False)
		folio = frappe.get_doc("Folio", self.settle_and_close(res, 1))
		connector.process_reservation(res.name)
		self.assertEqual(Decimal(str(round(folio.grand_total, 2))), Decimal("96.67"))
		self.assertEqual(self.invoiced(res), Decimal("96.67"))
		self.assertAlmostEqual(float(folio.payments_total), 96.67, places=2)


class TestAnExtraOnTheBillAtCheckOut(FiscalCase):
	"""HR-448d: un extra de la cuenta (el minibar) hasta la salida. La cuenta lo cobra con el IVA con el que lo factura el
	CFE, y el CFE lo pone con su texto: la reserva, la cuenta, lo cobrado y lo facturado, lo mismo al céntimo."""

	def invoiced_by_rate(self, res) -> dict[str, Decimal]:
		out: dict[str, Decimal] = {}
		for c in connector.covered(res.name):
			out[model._rate_key(c["rate"])] = out.get(model._rate_key(c["rate"]), Decimal(0)) + Decimal(c["amount"])
		return {k: v.quantize(Decimal("0.01")) for k, v in out.items() if v}

	def charged_by_rate(self, folio) -> dict[str, Decimal]:
		from kamra.folio import voided_rows

		voided, out = voided_rows(folio), {}
		for c in folio.charges:
			if c.name in voided or c.get("reversal_of"):
				continue
			key = model._rate_key(str(c.gst_rate or 0))
			out[key] = out.get(key, Decimal(0)) + Decimal(str(c.amount))
		return {k: v.quantize(Decimal("0.01")) for k, v in out.items() if v}

	def stays_with_the_minibar(self, residence: str, copy: bool, amount: float, then=None) -> None:
		res = self.stay(residence=residence, copy=copy)
		connector.process_reservation(res.name)
		kamra_api.post_stay_charge(res.name, "Misc", "UT Minibar", amount)
		if then:
			then(res)
		frappe.db.set_value("Reservation", res.name, "status", "Checked Out", update_modified=False)
		folio = frappe.get_doc("Folio", self.settle_and_close(res, 2))
		connector.process_reservation(res.name)
		res.reload()
		# lo cobrado es la cuenta; lo facturado, tasa a tasa, lo que la cuenta cobró a cada tasa
		self.assertAlmostEqual(float(folio.payments_total), float(folio.grand_total), places=2)
		self.assertEqual(self.invoiced_by_rate(res), self.charged_by_rate(folio))
		invoiced = sum((net * (1 + Decimal(rate) / 100) for rate, net in self.invoiced_by_rate(res).items()),
		               Decimal(0))
		self.assertAlmostEqual(float(invoiced), float(folio.payments_total), places=2)
		self.assertAlmostEqual(float(res.amount_after_tax) + amount * (1 + float(self.charged_rate(folio)) / 100),
		                       float(folio.grand_total), places=2)
		# el minibar sale como minibar, no como «Ajuste de la estancia»
		texts_sent = [ln["description"] for b in self.core.bodies("/v1/fiscal/cfe") for ln in b["lines"]]
		self.assertNotIn(model.ADJUSTMENT_TEXT, texts_sent)
		self.assertTrue(any("UT Minibar" in t for t in texts_sent), texts_sent)
		[close] = [t for t in self.documents(res, kind="Reconcile") if t.purpose == "Close"]
		self.assertEqual(close.error or "", "")

	@staticmethod
	def charged_rate(folio) -> Decimal:
		from kamra.folio import voided_rows

		voided = voided_rows(folio)
		[minibar] = [c for c in folio.charges if c.charge_type == "Misc" and not c.get("reversal_of")
		             and c.name not in voided]
		return Decimal(str(minibar.gst_rate))

	def test_a_foreigner_without_the_photo(self):
		self.stays_with_the_minibar("Argentina", False, 20)

	def test_a_uruguayan_document(self):
		self.stays_with_the_minibar("Uruguay", False, 17.35)

	def test_a_foreigner_with_the_photo(self):
		self.stays_with_the_minibar("Argentina", True, 13.33)

	def test_charged_at_the_old_rate_before_the_upgrade(self):  # HR-448e
		# el check-in y el minibar, con el código anterior: el minibar al 0 %; el parche de la subida lo pone al 10 %
		from kamra.folio import _recalculate

		from kamra_uy.patches.v1_0 import extras_al_iva_de_su_factura

		def before_the_upgrade(res):
			folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
			for c in folio.charges:
				if c.charge_type == "Misc":
					c.gst_rate = 0
			_recalculate(folio)
			folio.save(ignore_permissions=True)
			self.assertEqual(self.charged_rate(folio), Decimal(0))
			extras_al_iva_de_su_factura.execute()
			self.assertEqual(self.charged_rate(frappe.get_doc("Folio", folio.name)), Decimal(10))

		self.stays_with_the_minibar("Uruguay", False, 40, then=before_the_upgrade)

	def test_the_photo_after_the_minibar(self):
		# el minibar se cargó al 10 % (extranjero sin la foto); llega la foto: la estancia pasa al 0 % y el minibar también
		from kamra.tests.test_guest_documents import _png

		def photo(res):
			kamra_api.upload_id_document(res.name, _png())
			connector.process_reservation(res.name)
			folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
			self.assertEqual(self.charged_rate(folio), Decimal("0"))

		self.stays_with_the_minibar("Argentina", False, 20, then=photo)


class TestAnExtraOnTheBillInPesos(TestAnExtraOnTheBillAtCheckOut):
	invoice_in = "UYU"
