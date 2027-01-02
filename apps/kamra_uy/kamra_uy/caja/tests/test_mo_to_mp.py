"""112B: «MO-TO MP» (una tarjeta cobrada con Mercado Pago escribiendo su número) es una tarjeta a todos los efectos. Dinero:
en cada caso con tarjeta —suelta, la virtual de la plataforma con «Sí», «No», sin contestar y sin dejar guardar sin
contestar, acortada con dinero que vuelve, en un grupo y devuelta— la ficha, «Hoy», la salida, el movimiento y el recibo dan
las mismas cifras que con «Tarjeta». Lo único que cambia es el nombre del medio."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments
from kamra.tests.audit_fixtures import d, make_room
from kamra_uy.caja import api as caja, rules, saldo
from kamra_uy.caja.tests import test_el_grupo_debe as eg, test_tarjeta_acortada as ta

CARD, MOTO = "Tarjeta", "MO-TO MP"


class TestMoToMp(eg.TestElGrupoDebe):
	"""Los montajes de `TestElGrupoDebe` y `TestTarjetaAcortada`; sus pruebas, en su módulo (abajo se quitan de esta clase)."""

	def saves(self, x: str, amount: float, card: str | None = None) -> dict:
		return caja.save_movement(json.dumps({
			"reservation": x, "amount": f"{amount:.2f}", "currency": "USD", "payment_method": CARD, "resident": "No",
			**({"virtual_card": card} if card else {})}))

	def figures(self, x: str) -> dict:
		"""Lo que dicen de la reserva la ficha, «Hoy», la hoja de registro, el movimiento y el recibo."""
		from kamra_uy.www import recibo_caja

		frappe.local.document_cache = {}
		page = api.reservation_detail(x)
		row = next((r for r in channel_payments.to_collect(ta.PROP)["rows"] if r["name"] == x), None)
		mov = caja.movement_for_reservation(x)["movement"]
		if mov:
			mov = {k: v for k, v in mov.items() if not k.endswith("_at")} | {
				"settled": [(s["folio"], s["amount"], s["currency"]) for s in mov["settled"]]}
			frappe.local.form_dict = frappe._dict(n=mov["name"])
			receipt = recibo_caja.get_context(frappe._dict())["body"]
		return {"ficha": page["money"], "cobro": page.get("collection"), "hoy": row, "tarjeta por cobrar": channel_payments.card_due(x),
		        "tarjeta del huésped": saldo.guests_card(x), "movimiento": mov, "recibo": mov and receipt}

	def out(self, x: str, day: int) -> dict:
		ctx = self.leaving(x, day)
		return {k: ctx[k] for k in ("collect", "refunds", "virtual_card", "blockers", "notices")}

	def loose(self) -> list:
		x = self.booking(resident=False, extra_guest=False)
		frappe.db.set_value("Reservation", x, {"ota_collect": "Hotel", "is_pay_at_hotel": 1})
		self.saves(x, 150)
		said = [self.figures(x)]
		api.check_in(x, room=self.room)
		return [*said, self.figures(x), self.out(x, 3), self.figures(x)]

	def virtual(self, card: str) -> list:
		"""Con el huésped de más, que paga él; acortada, lo que sobra vuelve: a la tarjeta («Sí») o al huésped («No»)."""
		x = self.booking(resident=False, extra_guest=True)
		with self.assertRaises(frappe.ValidationError) as asked:  # sin contestar no se guarda (D-HR-169)
			self.saves(x, 200)
		self.assertFalse(frappe.db.exists(rules.DOCTYPE, {"reservation": x}))
		self.saves(x, 200, card)
		said = [str(asked.exception), self.figures(x)]
		api.amend_stay(x, d(0), d(2), confirm_price=1)
		said.append(self.figures(x))
		api.check_in(x, room=self.room)
		return [*said, self.out(x, 2), self.figures(x)]

	def unanswered(self) -> list:
		"""Guardado sin la respuesta (antes de HR-559): se pregunta y no cuenta; contestado, cuenta."""
		x = self.booking(resident=False, extra_guest=False)
		name = self.saves(x, 200, "Sí")["name"]
		frappe.db.set_value(rules.DOCTYPE, name, "virtual_card", None)
		said = [self.figures(x)]
		self.assertTrue(said[0]["cobro"]["ask"])
		caja.answer_virtual_card(name, 1)
		return [*said, self.figures(x)]

	def returned(self) -> list:
		"""La tarjeta del huésped («No») y la virtual cobrada en Kamra: lo suyo se devuelve y se apunta."""
		x = self.booking(resident=False, extra_guest=False)
		name = self.saves(x, 200, "No")["name"]
		api.add_folio_payment(eg.open_folio(frappe.get_doc("Reservation", x)), "Card", channel_payments.card_due(x),
		                      kind="Payment", idempotency_key="virtual-card:ut112b")
		said = [self.figures(x)]
		caja.given_back(name)
		self.assertGreater(flt(frappe.db.get_value(rules.DOCTYPE, name, "given_back")), 0)
		return [*said, self.figures(x)]

	def group(self, card: str) -> list:
		stays = self.group_in_house(2, "paga todo", True, False)
		self.pays_in_caja(stays[0], 120.0, card, False, "USD")
		self.day(3)
		said = [self.figures(x) for x in stays]
		return [*said, self.told(stays, 3)[1], self.leave_all([stays[1], stays[0]])]

	def test_every_figure_is_the_same_as_with_tarjeta(self):
		self.rooms = [make_room(ta.PROP, self.rt, f"MM{i}") for i in range(2)]
		save = caja.save_movement

		def run(case, args, method: str) -> str:
			def paying(data, *a, **k):
				return save(data.replace(json.dumps(CARD), json.dumps(method)), *a, **k)

			frappe.db.savepoint("ut_112b")
			try:
				with patch.object(caja, "save_movement", paying), patch.object(eg, "PHONES", iter(range(10))), \
						patch.object(eg.uuid, "uuid4", side_effect=[eg.uuid.UUID(int=i + 1) for i in range(99)]):
					said = case(*args)
				self.assertEqual(frappe.get_all(rules.DOCTYPE, {"property": ta.PROP}, pluck="payment_method"), [method])
				return json.dumps(said, default=str, ensure_ascii=False, indent=1, sort_keys=True).replace(method, CARD)
			finally:
				frappe.db.rollback(save_point="ut_112b")
				frappe.local.document_cache = {}
				self.day(0)

		for case, args in ((self.loose, ()), (self.virtual, ("Sí",)), (self.virtual, ("No",)), (self.unanswered, ()),
		                   (self.returned, ()), (self.group, ("Sí",)), (self.group, ("No",))):
			with self.subTest(case=case.__name__, args=args):
				self.maxDiff = 3000
				self.assertEqual(run(case, args, MOTO), run(case, args, CARD))

	def test_one_saved_as_tarjeta_and_corrected_keeps_its_answer_and_its_figures(self):
		make_room(ta.PROP, self.rt, "MM0")
		for card in ("Sí", "No"):
			x = self.booking(resident=False, extra_guest=True)
			name = self.saves(x, 200, card)["name"]
			before = self.figures(x)
			caja.save_movement(json.dumps({"name": name, "payment_method": MOTO}))
			after = self.figures(x)
			self.assertEqual((after["movimiento"]["payment_method"], after["movimiento"]["virtual_card"]), (MOTO, card))
			self.assertEqual(*(json.dumps(f, default=str, ensure_ascii=False, sort_keys=True).replace(MOTO, CARD) for f in (after, before)))

	def test_it_goes_right_under_tarjeta_in_the_list_and_the_table(self):
		self.assertEqual(rules.PAYMENT_METHODS[:2], (CARD, MOTO))
		self.assertEqual(tuple(frappe.get_meta(rules.DOCTYPE).get_options("payment_method").split("\n")), rules.PAYMENT_METHODS)


for _name in [n for n in dir(eg.TestElGrupoDebe) if n.startswith("test_")]:
	setattr(TestMoToMp, _name, None)  # las heredadas corren en su módulo
