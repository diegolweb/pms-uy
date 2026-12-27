"""73C: bajado el precio de una reserva ya pagada, la vista previa, la ficha, «Hoy» y «Por cobrar» dicen lo que sobra, lo
mismo que la salida; y con la factura hecha, el recuadro lo avisa antes de guardar."""

from __future__ import annotations

import json

import frappe
from frappe.utils import flt
from kamra import api, channel_payments
from kamra.tests.audit_fixtures import AuditTestCase, d, make_room_type

from kamra_uy.caja import api as caja
from kamra_uy.caja.rules import DOCTYPE
from kamra_uy.payments.tests.fixtures import make_uy_property

PROP = "UT UY Precio Bajado"


class TestPrecioBajado(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)  # en USD
		self.rt = make_room_type(PROP, "UYB", base_price=100)

	def rooms(self, count: int) -> list[str]:
		"""Una suelta, o un grupo cuya primera habitación paga las demás: por la pantalla de reservar."""
		if count == 1:
			names = [api.create_booking(PROP, self.rt, d(0), d(2), "UT Bajado", tax_resident="0")["reservation"]]
		else:
			names = api.create_group_booking(PROP, "UT Bajado", d(0), d(2), json.dumps([{"room_type": self.rt, "count": count}]),
			                                 "UT Bajado", tax_resident="0", master_index=0, master_pays="Room only")["created"]
		for name in names:
			if frappe.db.get_value("Reservation", name, "status") == "Pending Payment":
				api.confirm_pending_reservation(name)
		return names

	def lowered(self, name: str, price: float = 60) -> dict:
		typed = [{"date": d(1), "price": price}]
		seen = api.stay_prices_preview(name, typed)
		api.set_stay_prices(name, typed, expected_total=seen["new_amount"])
		frappe.local.document_cache = {}
		return seen

	def said(self, name: str) -> dict:
		"""Lo que sobra, por pantalla."""
		page = api.reservation_detail(name)
		over = ((page["money"].get("outside") or {}).get("over") or {}).get("amount")
		row = next(r for r in api.front_desk_snapshot(PROP, d(0))["arrivals"] if r["name"] == name)
		return {"ficha": flt(over or (page.get("collection") or {}).get("refund")), "hoy": -flt(row["balance_due"]),
		        "insignia": flt(row.get("to_give_back")),
		        "por cobrar": sum(r["amount"] for r in channel_payments.to_collect(PROP)["rows"]
		                          if r["name"] == name and r["state"] == "refund")}

	def test_every_screen_says_what_is_over_once_the_price_of_a_paid_stay_goes_down(self):
		for how in ("Kamra", "Caja Mayor", "con principal"):
			with self.subTest(how):
				name = self.rooms(2 if how == "con principal" else 1)[-1]
				total = flt(frappe.db.get_value("Reservation", name, "amount_after_tax"))
				if how == "Caja Mayor":
					move = caja.save_movement(json.dumps({"reservation": name, "amount": f"{total:.2f}", "currency": "USD",
					                                      "payment_method": "Efectivo", "resident": "No"}))["name"]
					# con su factura viva: bajar de lo facturado se avisa antes de guardar; subir, no
					frappe.db.set_value(DOCTYPE, move, {"invoice_cfe": "UT", "invoice_amount": total, "invoice_currency": "USD"})
					ask = lambda price: api.stay_prices_preview(name, [{"date": d(1), "price": price}]).get("invoiced")  # noqa: E731, B023
					self.assertEqual((ask(60), ask(150)), (f"US${total:.2f}".replace(".", ","), None))
				else:
					api.record_advance(name, total, "Cash")
				seen = self.lowered(name)
				over = round(total - seen["new_amount"], 2)
				self.assertGreater(over, 0)
				self.assertEqual(self.said(name) | {"vista previa": -flt(seen["new_balance"])},
				                 dict.fromkeys(("ficha", "hoy", "insignia", "por cobrar", "vista previa"), over))
