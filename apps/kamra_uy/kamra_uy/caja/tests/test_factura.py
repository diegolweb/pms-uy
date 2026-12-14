"""«Generar factura» y la nota de crédito de un movimiento de Caja Mayor (HR-485) contra Kamra de verdad y el core
simulado de las pruebas del conector (el de la seña, con su regla `forfeit`). Lo que se aserta del lado de Kamra es la
PETICIÓN a core (líneas, fechas, clase room/forfeit, documento y copia, IVA dentro, pagos) y el estado que queda; las
tasas las pone el core simulado, como haría core. Una prueba por comportamiento (§4 del kickoff de Caja Mayor)."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from kamra.tests.audit_fixtures import d, ensure_user, make_guest, make_reservation

from kamra_uy.caja import api, factura, rules
from kamra_uy.fiscal import connector, model, sync
from kamra_uy.fiscal.tests.test_connector import FiscalCase, _Resp
from kamra_uy.fiscal.tests.test_forfeit_flow import ForfeitCore
from kamra_uy.payments.tests.fixtures import PROP

ADMIN_USER = "caja-factura-admin-ut@example.com"
DESK_USER = "caja-factura-recepcion-ut@example.com"
BUYER = {"name": "UT Cliente", "doc_type": "ci", "doc": "12345672", "country": "UY"}


class KeyedCore(ForfeitCore):
	"""Como core (services/core/src/idempotency.ts): guarda bajo la `Idempotency-Key` también lo que rechaza con 4xx (solo
	libera los 5xx); la misma clave con otro cuerpo, 409 `idempotency_conflict` (no reintentable)."""

	def __init__(self):
		super().__init__()
		self.refused: dict[str, tuple[str, _Resp]] = {}

	def request(self, method, url, data=None, headers=None, timeout=None):
		key = (headers or {}).get("Idempotency-Key")
		if key in self.refused:
			first, resp = self.refused[key]
			if first != data:
				self.calls.append((method, url[len("http://core.test"):], json.loads(data), headers or {}))
				resp = _Resp(409, {"code": "idempotency_conflict", "status": 409, "title": "x", "type": "about:blank",
				                   "request_id": "r"})
			return resp
		resp = super().request(method, url, data=data, headers=headers, timeout=timeout)
		if key and 400 <= resp.status_code < 500:
			self.refused[key] = (data, resp)
		return resp


class TestFactura(FiscalCase):
	def setUp(self):
		super().setUp()
		# la factura automática, apagada como en producción (D-HR-153); FiscalCase la enciende para el camino viejo
		self._stack.enter_context(patch.object(model, "AUTO_CFE", False))
		self.core = KeyedCore()
		self._stack.enter_context(patch.object(connector, "_session", return_value=self.core))
		ensure_user(ADMIN_USER, ["Hotel Admin"])
		ensure_user(DESK_USER, ["Front Desk"])

	# --- ayudas -----------------------------------------------------------------------------------------------------

	def as_user(self, user: str, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def booking(self, nights: int = 2, **guest) -> str:
		guest = make_guest("UT Caja Factura", **guest)
		return make_reservation(PROP, self.rt, d(0), d(nights), status="Confirmed", guest=guest).name

	def movement(self, res: str, amount: str = "350.00", resident: str = "Sí", user: str = DESK_USER) -> dict:
		data = {"reservation": res, "amount": amount, "currency": "USD", "payment_method": "Tarjeta",
		        "resident": resident}
		return self.as_user(user, api.save_movement, json.dumps(data))

	def manual(self, amount: str, currency: str = "UYU", resident: str = "Sí") -> dict:
		data = {"amount": amount, "currency": currency, "payment_method": "Efectivo", "description": "UT venta",
		        "property": PROP, "resident": resident}
		return self.as_user(ADMIN_USER, api.save_movement, json.dumps(data))

	def generate(self, name: str, user: str = DESK_USER, buyer: dict | None = None) -> dict:
		return self.as_user(user, factura.generate, name, json.dumps(buyer) if buyer else None)

	def sent(self) -> list[tuple[dict, dict]]:
		"""(cuerpo, cabeceras) de cada CFE pedido a core."""
		return [(b, h) for m, p, b, h in self.core.calls if m == "POST" and p == "/v1/fiscal/cfe"]

	def asked_since(self, mark: int) -> list[dict]:
		return [b for m, p, b, _h in self.core.calls[mark:] if p == "/v1/fiscal/iva/determine"]

	def rows(self, name: str) -> list:
		return frappe.get_all("UY CFE", filters={"movement": name}, fields=["*"], order_by="creation asc, name asc")

	# --- (1) residente en temporada -----------------------------------------------------------------------------------

	def test_a_resident_in_season_gets_one_line_at_10_with_the_iva_inside_and_an_e_ticket(self):
		mov = self.movement(self.booking())
		mark = len(self.core.calls)
		out = self.generate(mov["name"])
		[asked] = self.asked_since(mark)
		self.assertEqual({ln["kind"] for ln in asked["lines"]}, {"room"})
		self.assertEqual(asked["guest"], {"document": {"country": "UY", "copy_on_file": False}})
		[(body, headers)] = self.sent()
		self.assertTrue(body["prices_include_iva"])
		self.assertEqual([(ln["rate"], ln["unit_amount"]) for ln in body["lines"]], [("10", "350.00")])
		self.assertEqual(body["lines"][0]["description"], f"Alojamiento · Reserva {mov['reservation']}")
		self.assertEqual(body["payments"], [{"mode": "Tarjeta", "amount": "350.00"}])
		self.assertEqual((body["currency"], body["folio"], body["invoice_number"]),
		                 ("USD", mov["name"], f"{mov['name']}-F1"))
		# la cotización fiscal del BCU, como todo CFE de Kamra (core: fx_from_provider false)
		self.assertEqual(body["fx_rate"], connector.fx_rate(PROP, "USD"))
		self.assertEqual(headers["Idempotency-Key"], f"caja:{mov['name']}:F1")
		inv = out["invoice"]
		self.assertEqual((inv["state"], inv["cfe_type"], inv["total"], inv["currency"], inv["credited"]),
		                 ("issued", "e-ticket", "350.00", "USD", "0.00"))
		self.assertFalse(out["can_invoice"])
		# la fila no lleva reserva: el conector de la reserva no la cuenta
		[row] = self.rows(mov["name"])
		self.assertEqual((row.reservation, row.purpose), (None, "Movement"))
		self.assertEqual(connector.covered(mov["reservation"]), [])

	# --- (2) no residente con documento extranjero ----------------------------------------------------------------

	def test_a_non_resident_with_a_foreign_document_gets_an_export_invoice_at_0(self):
		res = self.booking(uy_document_country="Argentina", residence_country="Argentina", id_type="Passport",
		                   id_number="AB123456", id_file="/private/files/ut-pasaporte.png")
		mov = self.movement(res, resident="No")
		mark = len(self.core.calls)
		out = self.generate(mov["name"])
		[asked] = self.asked_since(mark)
		self.assertEqual(asked["guest"], {"document": {"country": "AR", "copy_on_file": True}})
		[(body, _h)] = self.sent()
		self.assertEqual([(ln["rate"], ln["reason_code"]) for ln in body["lines"]], [("0", "no_residente")])
		self.assertEqual((body["buyer"]["doc_number"], body["buyer"]["country"], body["buyer"]["doc_type"]),
		                 ("AB123456", "AR", "passport"))
		self.assertEqual(out["invoice"]["cfe_type"], "e-factura-exportacion")

	# --- (3) no-show: la seña ---------------------------------------------------------------------------------------

	def test_a_no_show_is_invoiced_as_a_forfeit(self):
		res = self.booking()
		frappe.db.set_value("Reservation", res, "status", "No Show")
		mov = self.movement(res, amount="200.00", user=ADMIN_USER)
		mark = len(self.core.calls)
		self.generate(mov["name"], user=ADMIN_USER)
		[asked] = self.asked_since(mark)
		self.assertEqual([(ln["kind"], ln["amount"]) for ln in asked["lines"]], [("forfeit", "200.00")])
		[(body, _h)] = self.sent()
		self.assertEqual([(ln["rate"], ln["reason_code"], ln["unit_amount"]) for ln in body["lines"]],
		                 [("22", "sena_retenida", "200.00")])
		self.assertTrue(body["prices_include_iva"])

	# --- (4) la estancia que cruza el comienzo de la temporada --------------------------------------------------------

	def test_a_stay_across_the_start_of_the_season_splits_the_amount_into_exempt_and_10(self):
		# como del 14 al 17 de noviembre: dos noches fuera de la alta temporada y la tercera dentro
		self.core.season = {d(2)}
		mov = self.movement(self.booking(nights=3), amount="300.00")
		mark = len(self.core.calls)
		self.generate(mov["name"])
		[asked] = self.asked_since(mark)
		self.assertEqual([ln["date"] for ln in asked["lines"]], [d(0), d(1), d(2)])
		[(body, _h)] = self.sent()
		self.assertEqual(sorted((ln["rate"], ln["unit_amount"]) for ln in body["lines"]),
		                 [("0", "200.00"), ("10", "100.00")])
		self.assertEqual(sum(float(ln["unit_amount"]) for ln in body["lines"]), 300)

	# --- (5) el comprador que pide la ley --------------------------------------------------------------------------

	def test_a_manual_resident_over_the_threshold_without_a_buyer_asks_for_the_document(self):
		mov = self.manual("40000.00")
		with self.assertRaises(factura.NeedsBuyer) as caught:
			self.generate(mov["name"], user=ADMIN_USER)
		self.assertIn("doc", caught.exception.needs)
		self.assertEqual(self.sent(), [])
		self.assertEqual(self.rows(mov["name"]), [])
		self.assertIn("doc", self.as_user(ADMIN_USER, factura.preview, mov["name"])["needs"])
		# con el documento que pide el modal, sale
		buyer = {"name": "UT Cliente", "doc_type": "ci", "doc": "12345672", "country": "UY"}
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=buyer)
		[(body, _h)] = self.sent()
		self.assertEqual((body["buyer"]["doc_number"], body["buyer"]["name"]), ("12345672", "UT Cliente"))
		self.assertEqual(out["invoice"]["state"], "issued")

	# --- (6) el doble clic ------------------------------------------------------------------------------------------

	def test_generating_twice_leaves_one_cfe_in_core_and_the_second_click_gets_409(self):
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		with self.assertRaises(rules.CajaConflict):
			self.generate(mov["name"])
		self.assertEqual(len(self.sent()), 1)
		# la respuesta de core que se perdió (Kamra no guardó nada): el reintento lleva la misma clave → el mismo CFE
		frappe.db.delete("UY CFE", {"movement": mov["name"]})
		frappe.db.set_value(rules.DOCTYPE, mov["name"], {"invoice_cfe": None, "had_invoice": 0})
		self.generate(mov["name"])
		keys = [h["Idempotency-Key"] for _b, h in self.sent()]
		self.assertEqual(keys, [f"caja:{mov['name']}:F1"] * 2)
		self.assertEqual(len(self.core.cfes), 1)

	# --- (7) la nota de crédito -------------------------------------------------------------------------------------

	def test_a_partial_credit_note_is_counted_and_a_total_one_lets_invoice_again_as_f2(self):
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "100.00", "UT ajuste del precio")
		self.assertEqual(out["invoice"]["credited"], "100.00")
		self.assertEqual([n["amount"] for n in out["credit_notes"]], ["100.00"])
		self.assertFalse(out["can_invoice"])
		[note] = self.core.bodies(f"/v1/fiscal/cfe/{self.rows(mov['name'])[0].core_cfe_id}/credit-note")
		self.assertEqual((note["reason"], sum(float(ln["amount"]) for ln in note["lines"])),
		                 ("UT ajuste del precio", 100))
		# lo que queda vivo, entero: vuelve «Generar factura» y la corregida es la -F2
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "250.00", "UT anulada")
		self.assertTrue(out["can_invoice"])
		self.generate(mov["name"])
		(body, headers) = self.sent()[-1]
		self.assertEqual((body["invoice_number"], headers["Idempotency-Key"]),
		                 (f"{mov['name']}-F2", f"caja:{mov['name']}:F2"))

	def test_a_partial_credit_note_for_the_difference_clears_the_mismatch_and_another_amount_does_not(self):
		# L39X-4: la marca compara el monto con lo vivo de la factura (total − acreditado), no con su total
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		self.as_user(ADMIN_USER, api.save_movement, json.dumps({"name": mov["name"], "amount": "300.00"}), True)
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_mismatch"), 1)
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "20.00", "UT otra cantidad")
		self.assertTrue(out["invoice_mismatch"])
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "30.00", "UT la diferencia")
		self.assertEqual(out["invoice"]["credited"], "50.00")
		self.assertFalse(out["invoice_mismatch"])
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_mismatch"), 0)

	# --- (8) core caído -----------------------------------------------------------------------------------------------

	def test_with_core_down_the_invoice_waits_and_the_sweep_sends_it_when_core_is_back(self):
		mov = self.movement(self.booking())
		self.core.down = True
		out = self.generate(mov["name"])
		self.assertEqual(out["invoice"]["state"], "pending")
		[row] = self.rows(mov["name"])
		self.assertEqual(row.status, "Pending")
		self.core.down = False
		sync.sweep()
		[row] = self.rows(mov["name"])
		self.assertEqual((row.status, row.core_status), ("Sent", "issued"))
		self.assertEqual(frappe.db.get_value(rules.DOCTYPE, mov["name"], "invoice_state"), "issued")
		[(body, _h)] = self.sent()[-1:]
		self.assertEqual([ln["unit_amount"] for ln in body["lines"]], ["350.00"])

	# --- (9) sin proveedor: el número del portal ----------------------------------------------------------------------

	def test_without_the_provider_the_number_from_the_portal_is_recorded_by_hand(self):
		self.core.contingency = True
		mov = self.movement(self.booking())
		out = self.generate(mov["name"])
		self.assertEqual(out["invoice"]["state"], "pending")
		out = self.as_user(DESK_USER, factura.record_manual, out["invoice"]["uy_cfe"], "A", "123", "2026-12-13")
		inv = out["invoice"]
		self.assertEqual((inv["state"], inv["by_hand"], inv["serie"], inv["number"], inv["invoice_date"]),
		                 ("issued", True, "A", "123", "2026-12-13"))
		[manual] = [b for m, p, b, _h in self.core.calls if p.endswith("/manual-issue")]
		self.assertEqual((manual["via"], manual["type_code"]), ("portal", 101))

	# --- (10) sin proveedor: la nota de crédito, también a mano --------------------------------------------------------

	def test_without_the_provider_the_credit_note_waits_and_is_recorded_by_hand_as_102(self):
		self.core.contingency = True
		mov = self.movement(self.booking())
		invoice = self.generate(mov["name"])["invoice"]
		self.as_user(DESK_USER, factura.record_manual, invoice["uy_cfe"], "A", "123", "2026-12-13")
		out = self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "350.00", "UT anulada")
		[note] = out["credit_notes"]
		self.assertEqual(note["state"], "pending")
		out = self.as_user(ADMIN_USER, factura.record_manual, note["uy_cfe"], "A", "124", "2026-12-13T10:30")
		self.assertEqual([(n["state"], n["number"]) for n in out["credit_notes"]], [("issued", "124")])
		self.assertEqual([b["type_code"] for m, p, b, _h in self.core.calls if p.endswith("/manual-issue")],
		                 [101, 102])
		self.assertTrue(out["can_invoice"])

	# --- (11) quién --------------------------------------------------------------------------------------------------

	def test_the_desk_invoices_the_movement_of_a_reservation_but_not_a_manual_one(self):
		mov = self.movement(self.booking())
		self.assertEqual(self.generate(mov["name"])["invoice"]["state"], "issued")
		manual = self.manual("100.00")
		with self.assertRaises(frappe.PermissionError):
			self.generate(manual["name"])
		self.assertEqual(len(self.sent()), 1)

	# --- 2.ª vuelta (REVISION-caja §HR-485) ---------------------------------------------------------------------------

	def test_after_core_refuses_the_buyer_the_next_click_uses_f2_and_the_movement_is_invoiced(self):
		# Kamra no pide el documento (por debajo de su tope), core sí (su `checkBuyer`): 422 guardado bajo la clave F1
		self.core.cap = 5000
		mov = self.manual("10000.00")
		with self.assertRaises(factura.NeedsBuyer) as caught:
			self.generate(mov["name"], user=ADMIN_USER)
		self.assertIn("doc", caught.exception.needs)
		self.assertEqual([(r.reference_number, r.status) for r in self.rows(mov["name"])],
		                 [(f"{mov['name']}-F1", "Not needed")])
		# con el comprador completo: la clave siguiente, no la F1 (core respondería idempotency_conflict)
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=BUYER)
		self.assertEqual([h["Idempotency-Key"] for _b, h in self.sent()],
		                 [f"caja:{mov['name']}:F1", f"caja:{mov['name']}:F2"])
		self.assertEqual(self.sent()[-1][0]["invoice_number"], f"{mov['name']}-F2")
		self.assertEqual(len(self.core.cfes), 1)
		self.assertEqual(out["invoice"]["state"], "issued")
		self.assertFalse(out["can_invoice"])

	def test_an_invoice_core_never_issued_and_stopped_by_the_sweep_lets_invoice_again_as_f2(self):
		mov = self.manual("40000.00")  # por encima del tope: pide el documento
		self.core.down = True
		self.generate(mov["name"], user=ADMIN_USER)
		self.core.down = False
		sync.sweep()  # sin nadie delante que dé el documento: «Needs attention»
		out = self.as_user(ADMIN_USER, api._movement, frappe.get_doc(rules.DOCTYPE, mov["name"]))
		self.assertEqual(out["invoice"]["state"], "needs_attention")
		self.assertTrue(out["can_invoice"])
		with self.assertRaises(factura.Unprocessable):  # no se emitió: no lleva nota de crédito
			self.as_user(ADMIN_USER, factura.credit_note, mov["name"], "100.00", "UT anulada")
		out = self.generate(mov["name"], user=ADMIN_USER, buyer=BUYER)
		self.assertEqual((out["invoice"]["state"], out["can_invoice"]), ("issued", False))
		self.assertEqual([(r.reference_number, r.status) for r in self.rows(mov["name"])],
		                 [(f"{mov['name']}-F1", "Not needed"), (f"{mov['name']}-F2", "Sent")])
		[(body, headers)] = self.sent()
		self.assertEqual((body["invoice_number"], headers["Idempotency-Key"]),
		                 (f"{mov['name']}-F2", f"caja:{mov['name']}:F2"))

	def test_a_second_click_that_meets_the_first_ones_commit_at_the_lock_gets_a_clean_409(self):
		# con dos conexiones, el clic que espera al cerrojo choca con la instantánea (1020, QueryDeadlockError): aquí se
		# simula el choque; la transacción nueva que pide (rollback) es la misma conexión de la prueba
		mov = self.movement(self.booking())
		self.generate(mov["name"])
		real, seen = factura._movement_for, []

		def racing(name, *, lock=False):
			seen.append(lock)
			if len(seen) == 1:
				raise frappe.QueryDeadlockError("(1020, 'Record has changed since last read')")
			return real(name, lock=lock)

		with patch.object(factura, "_movement_for", racing), patch.object(frappe.db, "rollback") as rollback:
			with self.assertRaises(rules.CajaConflict):
				self.generate(mov["name"])
		self.assertEqual((seen, rollback.call_count), ([True, True], 1))
		self.assertEqual(len(self.sent()), 1)

	def test_a_manual_with_an_invoice_attempt_core_refused_cannot_be_deleted_and_says_so(self):
		self.core.cap = 5000
		mov = self.manual("10000.00")
		with self.assertRaises(factura.NeedsBuyer):
			self.generate(mov["name"], user=ADMIN_USER)
		out = self.as_user(ADMIN_USER, api._movement, frappe.get_doc(rules.DOCTYPE, mov["name"]))
		self.assertEqual((out["had_invoice"], out["can_delete"]), (False, False))
		with self.assertRaises(rules.CajaConflict) as caught:
			self.as_user(ADMIN_USER, api.delete_movement, mov["name"])
		self.assertEqual(str(caught.exception), api.NO_DELETE_FISCAL)
		self.assertTrue(frappe.db.exists(rules.DOCTYPE, mov["name"]))
