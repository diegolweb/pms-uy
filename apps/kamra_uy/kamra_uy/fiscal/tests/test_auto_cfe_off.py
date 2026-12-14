"""HR-486 (D-HR-153): con la factura automática apagada (`model.AUTO_CFE = False`) ningún CFE sale solo, y lo que el
camino viejo dejó preparado sin emitir se retira (fiscal/retiro.py) con el discard de core (HR-488). (1) Ni el check-in
(que sigue corrigiendo la cuenta), ni el cierre de la cuenta, ni la anulación, ni la seña de una No Show (también la que
salda Caja Mayor, HR-490) dejan tarea o CFE; la moneda del check-in no se ofrece. (2) `retiro`: una emitida no se toca
y core no se llama; una en contingencia pasa a «Not needed» y core la deja `discarded`. (3) «Reintentar»
(fiscal.api.retry) de una factura de Caja Mayor."""

from __future__ import annotations

import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from kamra import folio as folio_mod
from kamra.tests.audit_fixtures import d, ensure_user, make_guest, make_reservation

from kamra_uy.caja import api as caja_api
from kamra_uy.caja import factura
from kamra_uy.fiscal import api, connector, forfeit, model, retiro
from kamra_uy.fiscal.tests.test_connector import CORE, FiscalCase, _Resp
from kamra_uy.fiscal.tests.test_forfeit_flow import ForfeitCore
from kamra_uy.payments.tests.fixtures import PROP

DESK_USER = "auto-cfe-off-recepcion-ut@example.com"
REASON = "D-HR-153: la factura sale de Caja Mayor"


class RetiroCore(ForfeitCore):
	"""El core de las pruebas de la seña, más el discard de HR-488 (idempotente; 409 si ya se emitió)."""

	def request(self, method, url, data=None, headers=None, timeout=None):
		path = url[len(CORE):]
		if method == "POST" and path.endswith("/discard"):
			body = json.loads(data)
			self.calls.append((method, path, body, headers or {}))
			cfe = self.cfes[path.split("/")[4]]
			if cfe["status"] not in ("queued", "contingency", "discarded"):
				return _Resp(409, {"code": "cfe_not_discardable", "status": 409, "title": "x", "type": "about:blank",
				                   "request_id": "r", "detail": cfe["status"]})
			cfe.update(status="discarded", discard_reason=body["reason"])
			return _Resp(200, cfe)
		return super().request(method, url, data=data, headers=headers, timeout=timeout)


class TestAutoCfeOff(FiscalCase):
	def setUp(self):
		super().setUp()
		# FiscalCase enciende el camino viejo para sus pruebas; aquí, como en producción (D-HR-153)
		self._stack.enter_context(patch.object(model, "AUTO_CFE", False))
		self.core = RetiroCore()
		self._stack.enter_context(patch.object(connector, "_session", return_value=self.core))
		ensure_user(DESK_USER, ["Front Desk"])

	@contextmanager
	def old_path(self):
		with patch.object(model, "AUTO_CFE", True):
			yield

	def cfe_rows(self, reservation: str, **filters) -> list:
		return frappe.get_all(connector.DOCTYPE, filters={"reservation": reservation, **filters}, fields=["*"],
		                      order_by="creation asc, name asc")

	def discards(self) -> list[str]:
		return [p for m, p, _b, _h in self.core.calls if m == "POST" and p.endswith("/discard")]

	# --- (1) ningún CFE solo ------------------------------------------------------------------------------------------

	def test_check_in_leaves_no_cfe_row_and_still_corrects_a_night_billed_before_arrival(self):
		# R-4: la noche cargada por adelantado va al 0 de la cotización; el check-in pone el 10 en la reserva y en la
		# cuenta también sin la tarea «Check-in» (D-HR-153 punto 2, HR-486: connector.correct_stay_tax)
		from kamra.folio import post_room_night

		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, guest=make_guest(
			"UT Adelantado Apagado", id_type="National ID", id_number="45678901", uy_document_country="Uruguay"))
		post_room_night(res, d(0))
		self.assertAlmostEqual(self.total_on_the_bill(res), 100.0, places=2)
		res = frappe.get_doc("Reservation", res.name)
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		self.assertAlmostEqual(self.total_on_the_bill(res), 110.0, places=2)
		self.assertEqual(self.cfe_rows(res.name), [])
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])
		self.assertNotIn("kamra_uy.fiscal.connector.process_reservation",
		                 [c.args[0] for c in self.enqueue.call_args_list if c.args])

	def test_check_in_ignores_the_currency_of_a_desk_screen_opened_before(self):
		# una pestaña del panel de antes del despliegue todavía manda invoice_currency (HR-316): se ignora (kamra
		# .localization.set_invoice_currency sin nada que elegir) y el huésped entra, sin ninguna fila UY CFE
		from kamra import api as kamra_api

		for n, currency in enumerate(("UYU", "USD", "EUR")):
			guest = make_guest(f"UT Moneda Vieja {n}", residence_country="Argentina", uy_document_country="Argentina",
			                   id_type="DNI", id_number=f"3011148{n}", id_file="/private/files/ut-dni.png")
			res = make_reservation(PROP, self.rt, d(0), d(2), room=self._room(f"UYF-48{n}"), guest=guest)
			kamra_api.check_in(res.name, invoice_currency=currency)
			self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In", currency)
			self.assertEqual(self.cfe_rows(res.name), [], currency)

	def _room(self, number: str) -> str:
		from kamra.tests.audit_fixtures import make_room

		return make_room(PROP, self.rt, number)

	def total_on_the_bill(self, res) -> float:
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		return round(sum(float(c.amount) * (1 + float(c.gst_rate or 0) / 100) for c in folio.charges), 2)

	def test_closing_the_bill_and_voiding_leave_no_task_and_no_cfe(self):
		res = self.stay()
		folio = self.settle_and_close(res, 2)
		self.assertEqual(self.cfe_rows(res.name), [])
		self.assertIsNone(connector.queue_task(frappe.get_doc("Reservation", res.name), "Void", folio, "UT anulada"))
		self.assertEqual(self.cfe_rows(res.name, purpose=["in", ["Close", "Void"]]), [])
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])
		# la moneda de la factura ya no se elige en el check-in: Kamra oculta el paso con None (HR-316)
		self.assertIsNone(api.invoice_currency(res.name))

	def test_a_no_show_with_its_deposit_bills_nothing_also_when_caja_mayor_settles_it(self):
		guest = make_guest("UT Seña Apagada", residence_country="Argentina", uy_document_country="Argentina",
		                   id_type="Passport", id_number="AB654321")
		res = make_reservation(PROP, self.rt, d(-2), d(-1), room=self.room, guest=guest)
		folio = frappe.get_doc("Folio", folio_mod.open_folio(res))
		folio.append("payments", {"posting_date": d(0), "payment_kind": "Advance", "mode": "Tarjeta extranjera",
		                          "amount": 50})
		folio_mod._recalculate(folio)
		folio.save(ignore_permissions=True)
		# la auditoría nocturna (kamra.folio.apply_no_show): «No Show» sin sus ganchos, y el cargo en la cuenta
		frappe.db.set_value("Reservation", res.name, "status", "No Show")
		res = frappe.get_doc("Reservation", res.name)
		folio_mod.post_policy_fee(res, "First Night",
		                          folio_mod.fee_label(res.property, folio_mod.NO_SHOW_FEE, "First Night"),
		                          posting_date=d(0))
		forfeit.on_folio_update(frappe.get_doc("Folio", connector._guest_folio(res.name)))
		# Caja Mayor salda la penalidad pendiente al guardar el movimiento (HR-490): tampoco factura la seña
		frappe.set_user(DESK_USER)
		try:
			mov = caja_api.save_movement(json.dumps({"reservation": res.name, "amount": "100.00", "currency": "USD",
			                                         "payment_method": "Tarjeta", "resident": "No"}))
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(mov["settled"])
		# una tarea de la seña que quedara «Queued» de antes de apagarla tampoco sale
		frappe.get_doc({"doctype": connector.DOCTYPE, "kind": "Reconcile", "purpose": forfeit.PURPOSE,
		                "status": forfeit.QUEUED, "property": PROP, "reservation": res.name, "currency": "USD",
		                "folio": connector._guest_folio(res.name)}).insert(ignore_permissions=True)
		forfeit.process(res.name)
		forfeit.sweep()
		self.assertEqual(self.cfe_rows(res.name, kind=["!=", "Reconcile"]), [])
		self.assertEqual([r.status for r in self.cfe_rows(res.name)], [forfeit.QUEUED])
		self.assertEqual(self.core.bodies("/v1/fiscal/cfe"), [])

	# --- (2) la retirada de lo preparado y nunca emitido --------------------------------------------------------------

	def test_retirar_never_touches_an_issued_one_and_discards_one_in_contingency(self):
		with self.old_path():
			issued = self.stay()
			connector.process_reservation(issued.name)
			self.core.contingency = True
			held = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In",
			                        room=self._another_room(), guest=make_guest(
			                            "UT Contingencia", residence_country="Argentina",
			                            uy_document_country="Argentina", id_type="DNI", id_number="30111333",
			                            id_file="/private/files/ut-dni.png"))
			connector.process_reservation(held.name)
		[done] = self.cfe_rows(issued.name, kind="Original")
		[waiting] = self.cfe_rows(held.name, kind="Original")
		self.assertEqual((done.status, done.core_status), ("Sent", "issued"))
		self.assertEqual((waiting.status, waiting.core_status), ("Sent", "contingency"))
		# una preparada que nunca se intentó mandar (sin id en core)
		never = frappe.get_doc({"doctype": connector.DOCTYPE, "kind": "Original", "purpose": "Check-in",
		                        "status": "Pending", "property": PROP, "reservation": issued.name,
		                        "currency": "USD"}).insert(ignore_permissions=True).name

		listed = {r["name"]: r for r in retiro.listar()}
		self.assertEqual(set(listed), {waiting.name, never})
		self.assertEqual((listed[waiting.name]["in_core"], listed[never]["in_core"]), ("sí", "no"))
		self.assertEqual(listed[waiting.name]["guest_name"], "UT Contingencia")

		with self.assertRaises(frappe.ValidationError):
			retiro.retirar([done.name], REASON)
		with self.assertRaises(frappe.ValidationError):  # nada a medias: con una emitida en la lista, ninguna
			retiro.retirar([waiting.name, done.name], REASON)
		self.assertEqual(self.discards(), [])
		self.assertEqual(frappe.db.get_value(connector.DOCTYPE, waiting.name, "status"), "Sent")

		out = retiro.retirar([waiting.name, never], REASON)
		self.assertEqual(sorted(out["retired"]), sorted([waiting.name, never]))
		self.assertEqual(out["failed"], [])
		self.assertEqual(self.discards(), [f"/v1/fiscal/cfe/{waiting.core_cfe_id}/discard"])
		self.assertEqual(self.core.cfes[waiting.core_cfe_id]["status"], "discarded")
		after = frappe.db.get_value(connector.DOCTYPE, waiting.name, ["status", "core_status", "error"], as_dict=True)
		self.assertEqual((after.status, after.core_status, after.error), ("Not needed", "discarded", REASON))
		self.assertEqual(frappe.db.get_value(connector.DOCTYPE, never, "status"), "Not needed")
		self.assertEqual(frappe.db.get_value(connector.DOCTYPE, done.name, ["status", "core_status"]),
		                 ("Sent", "issued"))
		self.assertEqual(retiro.listar(), [])

	def _another_room(self) -> str:
		from kamra.tests.audit_fixtures import make_room

		return make_room(PROP, self.rt, "UYF-486")

	# --- (3) «Reintentar» de una factura de Caja Mayor ----------------------------------------------------------------

	def test_retry_sends_a_caja_mayor_invoice_by_its_movement(self):
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Confirmed", guest=make_guest("UT Reintento"))
		frappe.set_user(DESK_USER)
		try:
			mov = caja_api.save_movement(json.dumps({"reservation": res.name, "amount": "350.00", "currency": "USD",
			                                         "payment_method": "Tarjeta", "resident": "Sí"}))
			self.core.down = True
			factura.generate(mov["name"])
		finally:
			frappe.set_user("Administrator")
			self.core.down = False
		[row] = frappe.get_all(connector.DOCTYPE, filters={"movement": mov["name"]}, fields=["name", "reservation"])
		self.assertIsNone(row.reservation)
		frappe.db.set_value(connector.DOCTYPE, row.name, {"status": "Needs attention", "error": "UT rechazada"})
		out = api.retry(row.name)
		self.assertEqual((out["sent"], out["movement"]), (1, mov["name"]))
		self.assertEqual(frappe.db.get_value(connector.DOCTYPE, row.name, "status"), "Sent")
		self.assertEqual(len(self.core.bodies("/v1/fiscal/cfe")), 1)
