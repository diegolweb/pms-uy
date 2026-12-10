"""La seña perdida (HR-347) contra Kamra de verdad y un core simulado: la cancelación fuera de plazo de una reserva
pagada deja un CFE «Forfeit» por lo retenido con el 22 % dentro, el no-show de la auditoría deja uno solo, la empresa
con RUT va en e-Factura, la devolución después es una nota de crédito y, sin documento por encima del tope, queda en
Facturas pendientes con «falta el documento del comprador» hasta que recepción lo carga."""

import json
from unittest.mock import patch

import frappe
from kamra import api as kamra_api
from kamra import folio as folio_mod
from kamra.tests.audit_fixtures import d, make_guest, make_reservation, make_room

from kamra_uy.booking import residence
from kamra_uy.fiscal import api, connector, forfeit
from kamra_uy.fiscal.tests.test_connector import FakeCore, FiscalCase, _Resp
from kamra_uy.payments import payer, webhook
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import uy_tax


class ForfeitCore(FakeCore):
	"""El core de las pruebas del conector, más la regla de la seña (HR-344: `forfeit` → 22 %, sena_retenida) y el
	tope del e-Ticket sin documento (compute.ts, checkBuyer) en `cap`."""

	def __init__(self):
		super().__init__()
		self.cap: float | None = None

	def request(self, method, url, data=None, headers=None, timeout=None):
		body = json.loads(data) if data else None
		path = url[len("http://core.test"):]
		if path == "/v1/fiscal/iva/determine" and any(ln["kind"] == "forfeit" for ln in body["lines"]):
			self.calls.append((method, path, body, headers or {}))
			return _Resp(200, {"rules_version": "test-1", "lines": [
				{"line_id": ln["line_id"], "rate": "22", "reason_code": "sena_retenida", "rule_id": "sena_retenida",
				 "legal_ref": "x", "pending_accountant": False, "tax_category": "basic", "sources": []}
				for ln in body["lines"]]})
		if (path == "/v1/fiscal/cfe" and method == "POST" and self.cap is not None
		        and body["buyer"]["type"] == "consumer" and "doc_number" not in body["buyer"]
		        and sum(float(ln["unit_amount"]) for ln in body["lines"]) > self.cap):
			self.calls.append((method, path, body, headers or {}))
			error = {"path": "/body/buyer/doc_number", "message": "por el monto tiene que identificar al comprador"}
			return _Resp(422, {"code": "validation_failed", "status": 422, "title": "x", "type": "about:blank",
			                   "request_id": "r", "errors": [error]})
		return super().request(method, url, data=data, headers=headers, timeout=timeout)


class TestForfeit(FiscalCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		self.core = ForfeitCore()
		self._stack.enter_context(patch.object(connector, "_session", return_value=self.core))

	def booked(self, paid: float | None = None, **fields):
		"""Una reserva confirmada (aún no llegó) con lo pagado por adelantado en su cuenta; sin `paid`, todo."""
		guest = fields.pop("guest", None) or make_guest("UT Seña", residence_country="Argentina",
		                                                uy_document_country="Argentina", id_type="Passport",
		                                                id_number="AB123456")
		res = make_reservation(PROP, self.rt, d(3), d(5), room=self.room, guest=guest, **fields)
		folio = frappe.get_doc("Folio", folio_mod.open_folio(res))
		folio.append("payments", {"posting_date": d(0), "payment_kind": "Advance", "mode": "Tarjeta extranjera",
		                          "amount": paid if paid is not None else float(res.amount_after_tax or 0)})
		folio_mod._recalculate(folio)
		folio.save(ignore_permissions=True)
		return frappe.get_doc("Reservation", res.name)

	@staticmethod
	def refund(res, amount: float) -> None:
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		if amount > 0.005:
			folio.append("payments", {"posting_date": d(0), "payment_kind": "Refund", "mode": "Tarjeta extranjera",
			                          "amount": -round(amount, 2)})
		folio_mod._recalculate(folio)
		folio.save(ignore_permissions=True)

	def cancel_late(self, res):
		"""Lo que hace kamra.api._do_cancel dentro del plazo: el cargo de la política y la reserva «Cancelled»."""
		folio_mod.post_policy_fee(res, "Full Stay",
		                          folio_mod.fee_label(res.property, folio_mod.CANCELLATION_FEE, "Full Stay"))
		res = frappe.get_doc("Reservation", res.name)
		res.status = "Cancelled"
		frappe.flags.kamra_cancelling = True  # como _do_cancel: la guarda de Reservation exige pasar por ahí
		try:
			res.save(ignore_permissions=True)
		finally:
			frappe.flags.kamra_cancelling = False
		return res

	def fee_total(self, res) -> float:
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		return round(sum(float(c.total) for c in folio.charges if forfeit.is_forfeit_charge(c.as_dict())), 2)

	def forfeits(self, res, **filters) -> list:
		return frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name, "purpose": forfeit.PURPOSE,
		                                                  "kind": ["!=", "Reconcile"], **filters},
		                      fields=["*"], order_by="creation asc, name asc")

	def sent_forfeits(self) -> list[dict]:
		return [b for b in self.core.bodies("/v1/fiscal/cfe") if b["lines"][0]["line_id"].startswith("forfeit-")]

	def test_a_late_cancellation_of_a_paid_booking_bills_what_is_retained_with_22_inside_once(self):
		res = self.booked()
		res = self.cancel_late(res)
		total = self.fee_total(res)
		self.assertGreater(total, 0)
		[task] = frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name, "kind": "Reconcile"},
		                        fields=["purpose", "status"])
		self.assertEqual((task.purpose, task.status), (forfeit.PURPOSE, forfeit.QUEUED))
		self.assertIn("kamra_uy.fiscal.forfeit.process", [c.args[0] for c in self.enqueue.call_args_list])

		forfeit.process(res.name)
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual((row.kind, row.status, row.cfe_type), ("Original", "Sent", "e-ticket"))
		[body] = self.sent_forfeits()
		self.assertTrue(body["prices_include_iva"])
		self.assertEqual([(ln["unit_amount"], ln["rate"]) for ln in body["lines"]], [(f"{total:.2f}", "22")])
		[asked] = [b for b in self.core.bodies("/v1/fiscal/iva/determine") if b["lines"][0]["kind"] == "forfeit"]
		self.assertEqual(asked["lines"][0]["amount"], f"{total:.2f}")

		# la cuenta de una reserva que no se alojó no se vuelve a facturar al cerrarla
		self.refund(res, float(res.amount_after_tax) - total)
		folio_mod.close_folio(connector._guest_folio(res.name))
		self.assertFalse(frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name, "purpose": "Close"}))
		forfeit.process(res.name)
		self.assertEqual(len(self.forfeits(res)), 1)

	def test_a_fee_in_two_tax_rates_with_a_voucher_bills_the_booking_total_once(self):
		"""El comprobante sale por lo mismo que la cuenta: el total de la reserva (HR-441), aunque el cargo vaya en una
		línea por tasa y la cuenta se abriera con el descuento del cupón."""
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "SENA10",
		                "discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(
			ignore_permissions=True)
		voucher = frappe.db.get_value("Discount Voucher", {"property": PROP, "voucher_code": "SENA10"})
		# documento uruguayo, la primera noche con IVA y la segunda sin él; todo pagado
		with patch("kamra_uy.pure.turismo.en_alta_temporada", side_effect=lambda night: str(night) == d(3)):
			res = self.booked(voucher=voucher, uy_declared_residence=uy_tax.RESIDENT)
			self.assertGreater(float(res.discount_amount), 0)
			self.assertGreater(float(res.tax_amount), 0)
			res = self.cancel_late(res)
		total = round(float(res.amount_after_tax), 2)
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		self.assertEqual((round(float(folio.grand_total), 2), float(folio.balance)), (total, 0.0))
		fees = forfeit.forfeit_charges([c.as_dict() for c in folio.charges])
		self.assertEqual([float(c["gst_rate"]) for c in fees], [10.0, 0.0])
		forfeit.process(res.name)
		self.assertEqual([[ln["unit_amount"] for ln in b["lines"]] for b in self.sent_forfeits()], [[f"{total:.2f}"]])

	def test_a_no_show_from_the_night_audit_leaves_one_document_even_if_the_hook_runs_twice(self):
		res = self.booked()
		# kamra.folio.apply_no_show: la reserva pasa a «No Show» sin sus ganchos y el cargo guarda el folio
		frappe.db.set_value("Reservation", res.name, "status", "No Show")
		res = frappe.get_doc("Reservation", res.name)
		folio_mod.post_policy_fee(res, "First Night", folio_mod.fee_label(res.property, folio_mod.NO_SHOW_FEE, "First Night"),
		                          posting_date=d(0))
		folio = frappe.get_doc("Folio", connector._guest_folio(res.name))
		forfeit.on_folio_update(folio)
		forfeit.on_folio_update(folio)
		self.assertEqual(len(frappe.get_all(connector.DOCTYPE, filters={"reservation": res.name,
		                                                                  "kind": "Reconcile"})), 1)
		forfeit.process(res.name)
		forfeit.sweep()
		[row] = self.forfeits(res)
		self.assertEqual(row.status, "Sent")
		self.assertIn("no presentarse", self.sent_forfeits()[0]["lines"][0]["description"])

	def test_a_company_with_rut_gets_an_e_factura(self):
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT Viajes SA",
		                          "gstin": "21-999999-0016"}).insert(ignore_permissions=True).name
		res = self.cancel_late(self.booked(company=company))
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual(row.cfe_type, "e-factura")
		self.assertEqual(self.sent_forfeits()[0]["buyer"]["rut"], "219999990016")

	def test_a_waived_fee_bills_nothing_and_a_refund_afterwards_is_a_credit_note(self):
		waived = self.cancel_late(self.booked())
		folio = connector._guest_folio(waived.name)
		[fee] = [c.name for c in frappe.get_doc("Folio", folio).charges if forfeit.is_forfeit_charge(c.as_dict())]
		folio_mod.void_charge(folio, fee, "Exonerado por el Gerente")
		forfeit.process(waived.name)
		self.assertEqual(self.forfeits(waived), [])

		res = self.cancel_late(self.booked())
		total = self.fee_total(res)
		forfeit.process(res.name)
		# vuelve todo lo pagado de más y, además, 30 de la seña
		self.refund(res, float(res.amount_after_tax) - total + 30)
		forfeit.process(res.name)
		original, credit = self.forfeits(res)
		self.assertEqual((credit.kind, credit.references_cfe, credit.status), ("Credit note", original.name, "Sent"))
		self.assertEqual(json.loads(credit.lines_json), [{"line_id": "forfeit-1", "amount": "30.00"}])
		self.assertEqual(credit.reason, forfeit.REASON_REFUND)

	def test_over_the_cap_without_a_document_it_waits_in_pending_invoices_until_the_document_is_loaded(self):
		guest = make_guest("UT Seña Sin Documento")
		res = self.cancel_late(self.booked(guest=guest))
		self.core.cap = 1.0
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual((row.status, row.error), ("Needs attention", forfeit.DOC_MISSING))
		[item] = [i for i in api.pending(PROP)["items"] if i["reservation"] == res.name]
		self.assertEqual(item["state"], forfeit.DOC_MISSING)
		# otro cambio de la cuenta no duplica lo que espera el documento
		forfeit.on_folio_update(frappe.get_doc("Folio", connector._guest_folio(res.name)))
		self.assertEqual(len(self.forfeits(res)), 1)

		g = frappe.get_doc("Guest", guest)
		# el país del documento lo completa (HR-346): sin él, el pasaporte no dice de qué país es
		g.update({"residence_country": "Argentina", "uy_document_country": "Argentina", "id_type": "Passport",
		          "id_number": "AB123456"})
		g.save(ignore_permissions=True)
		forfeit.process(res.name)
		old, new = self.forfeits(res)
		self.assertEqual((old.status, new.status), ("Not needed", "Sent"))
		self.assertEqual(self.sent_forfeits()[-1]["buyer"]["doc_number"], "AB123456")
		self.assertNotIn(res.name, [i["reservation"] for i in api.pending(PROP)["items"]])

	def test_the_buyer_document_carries_the_country_that_issued_it_not_the_residence(self):
		# HR-346 con HR-347: un uruguayo con pasaporte que vive en Argentina; la seña lleva su documento uruguayo
		guest = make_guest("UT Seña Uruguayo", residence_country="Argentina", uy_document_country="Uruguay",
		                   id_type="Passport", id_number="UY765432")
		res = self.cancel_late(self.booked(guest=guest))
		self.core.cap = 1.0
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual(row.status, "Sent")
		buyer = self.sent_forfeits()[-1]["buyer"]
		self.assertEqual((buyer["country"], buyer["doc_type"], buyer["doc_number"]), ("UY", "passport", "UY765432"))

	def test_a_foreign_cedula_without_its_country_written_is_not_billed_as_uruguayan(self):
		# HR-447: como en la estancia, la «cédula» de un paraguayo sin país escrito no se supone de Uruguay
		guest = make_guest("UT Seña Paraguayo", nationality="Paraguayan", id_type="National ID", id_number="4567890")
		self.assertNotIn("doc_number", forfeit._buyer(self.booked(guest=guest)))

	# --- el documento de quien pagó por Mercado Pago (HR-360) -----------------------------------------------------------

	def with_payer(self, res, kind="ci", number="48765431"):
		frappe.db.set_value("Reservation", res.name, {payer.TYPE_FIELD: kind, payer.NUMBER_FIELD: number})
		return frappe.get_doc("Reservation", res.name)

	def test_over_the_cap_without_the_guest_document_it_goes_out_with_the_payer_one(self):
		res = self.with_payer(self.booked(guest=make_guest("UT Seña Pagador")))
		res = self.cancel_late(res)
		self.core.cap = 1.0
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual(row.status, "Sent")
		buyer = self.sent_forfeits()[-1]["buyer"]
		self.assertEqual((buyer["type"], buyer["country"], buyer["doc_type"], buyer["doc_number"]),
		                 ("consumer", "UY", "ci", "48765431"))
		self.assertNotIn(res.name, [i["reservation"] for i in api.pending(PROP)["items"]])

	def test_with_the_guest_document_loaded_the_guest_one_wins_over_the_payer(self):
		res = self.cancel_late(self.with_payer(self.booked()))
		self.core.cap = 1.0
		forfeit.process(res.name)
		buyer = self.sent_forfeits()[-1]["buyer"]
		self.assertEqual((buyer["country"], buyer["doc_type"], buyer["doc_number"]), ("AR", "passport", "AB123456"))

	def test_a_payer_document_that_arrives_while_it_waits_sends_it(self):
		res = self.cancel_late(self.booked(guest=make_guest("UT Seña Espera Pagador")))
		self.core.cap = 1.0
		forfeit.process(res.name)
		[row] = self.forfeits(res)
		self.assertEqual(row.error, forfeit.DOC_MISSING)
		self.enqueue.reset_mock()
		webhook._remember_payer(connector._guest_folio(res.name),
		                        {"purpose": "deposit", "payer": {"doc_type": "ci", "doc_number": "48765431"}})
		self.assertIn("kamra_uy.fiscal.forfeit.process", [c.args[0] for c in self.enqueue.call_args_list])
		forfeit.process(res.name)
		old, new = self.forfeits(res)
		self.assertEqual((old.status, new.status), ("Not needed", "Sent"))
		self.assertEqual(self.sent_forfeits()[-1]["buyer"]["doc_number"], "48765431")

	def group_of_three(self, main_room: bool, paid_first: bool):
		"""Tres habitaciones de un grupo, pagadas en la cuenta del GRUPO, y la primera cancelada fuera de plazo: (la
		cancelada, la cuenta del grupo). `main_room`: la cancelada es la principal."""
		gb = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Grupo Con Cargo",
		                     "check_in_date": d(3), "check_out_date": d(5), "status": "Confirmed"}).insert(
			ignore_permissions=True)
		stays = [make_reservation(PROP, self.rt, d(3), d(5), room=make_room(PROP, self.rt, f"GC{n}"), group_booking=gb.name,
		                          guest=make_guest(f"UT Grupo {n}", residence_country="Argentina", id_type="Passport",
		                                           uy_document_country="Argentina", id_number=f"GC{n}")) for n in (1, 2, 3)]
		if main_room:
			kamra_api.set_group_master(gb.name, stays[0].name)
		bill = kamra_api.group_master_folio(gb.name)["folio"]
		total = round(sum(float(r.amount_after_tax) for r in stays), 2)
		steps = [lambda: kamra_api.add_folio_payment(bill, "Cash", total, kind="Advance"),
		         lambda: kamra_api.cancel_reservation(stays[0].name)]
		for step in steps if paid_first else reversed(steps):
			step()
		return frappe.get_doc("Reservation", stays[0].name), bill

	def test_the_fee_of_a_room_whose_group_paid_is_billed_once_and_credited_if_it_is_taken_off(self):
		"""HR-461c: lo pagado en la cuenta del grupo paga el cargo de la que no viene, antes o después de cancelarla y
		también si es la principal, así que su comprobante sale; si el gerente quita el cargo, sale la nota de crédito."""
		frappe.db.set_value("Property", PROP, {"free_cancel_days": 7, "cancellation_fee": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		self._stack.enter_context(patch("kamra.api.nowdate", return_value=d(0)))
		for main_room, paid_first in ((False, True), (False, False), (True, True), (True, False)):
			with self.subTest(main_room=main_room, paid_first=paid_first):
				frappe.db.savepoint("ut_grupo")
				sent = len(self.sent_forfeits())
				res, bill = self.group_of_three(main_room, paid_first)
				fee = round(float(res.amount_after_tax), 2)
				forfeit.process(res.name)
				forfeit.process(res.name)
				[row] = self.forfeits(res)
				self.assertEqual((row.kind, row.status), ("Original", "Sent"))
				[body] = self.sent_forfeits()[sent:]
				self.assertEqual([ln["unit_amount"] for ln in body["lines"]], [f"{fee:.2f}"])

				folio = connector._guest_folio(res.name)
				for c in forfeit.forfeit_charges([c.as_dict() for c in frappe.get_doc("Folio", folio).charges]):
					kamra_api.void_folio_charge(folio, c["name"], "Exonerado por el Gerente")
				forfeit.process(res.name)
				_original, credit = self.forfeits(res)
				self.assertEqual((credit.kind, credit.status), ("Credit note", "Sent"))
				# el dinero del cargo vuelve a la cuenta donde se pagó
				self.assertEqual(float(frappe.db.get_value("Folio", folio, "balance")), 0.0)
				self.assertAlmostEqual(-float(frappe.db.get_value("Folio", bill, "balance")), 3 * fee, 2)
				frappe.db.rollback(save_point="ut_grupo")
				frappe.local.document_cache = {}
