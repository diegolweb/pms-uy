"""Lote 71 (71D), por las llamadas de las pantallas y con el papel de recepción:
- la entrada anticipada ofrece las habitaciones libres desde hoy, no las de las noches reservadas, y dice lo que se debe
  al precio nuevo;
- en «Pago», «Esperado» menos «Recibido» es lo pendiente también con un extra (tarjeta virtual) y en la última del grupo."""

import json

import frappe
from frappe.utils import flt
from kamra import api, checkin
from kamra.tests.audit_fixtures import d, ensure_user
from kamra_uy.caja import api as caja
from kamra_uy.caja.tests import test_grupo_pantallas_y_salida as gp
from kamra_uy.caja.tests import test_pago_dice_la_salida as pago_salida

DESK = "ut-71d-recepcion@example.com"
PROP = gp.PROP


class TestPantallas71D(pago_salida.TestPagoDiceLaSalida, gp.TestGrupoPantallasYSalida):
	def setUp(self):
		super().setUp()
		ensure_user(DESK, ["Front Desk"])
		self.bad, self.rate, self.is_direct = [], None, False

	def at_the_desk(self, fn, *args, **kwargs):
		"""La llamada de la pantalla, como recepción."""
		frappe.set_user(DESK)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	# --- 2 y 3: la entrada anticipada ----------------------------------------------------------------------------------
	def booked(self, first, last, room=None, resident=True, photo=True) -> str:
		x = api.create_booking(
			property=PROP, room_type=self.rt, check_in_date=d(first), check_out_date=d(last), guest_name="UT 71D", adults=2,
			phone=f"+5989966{next(gp.base.PHONES) % 10000:04d}", tax_resident="1" if resident else "0", assign_room=0)["reservation"]
		if frappe.db.get_value("Reservation", x, "status") == "Pending Payment":
			api.confirm_pending_reservation(x)
		self.guest(x, resident)
		if not photo:
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), "id_file", None)
		if room:
			api.move_reservation(x, room, reason="UT")
		return x

	def test_an_early_arrival_is_offered_the_rooms_free_from_today_and_told_its_new_price(self):
		a, b, c, e = self.rooms
		self.at_the_desk(api.check_in, self.booked(0, 1), room=a)  # ocupada esta noche; se va el día que llega la otra
		self.booked(0, 1, room=b)  # reservada para esta noche, sin llegar
		x = self.booked(1, 3, room=c, resident=False, photo=False)
		free = lambda **k: {r["name"] for r in self.at_the_desk(api.movable_rooms, reservation=x, **k) if r["free"]}  # noqa: E731
		self.assertEqual(free(), {a, b, c, e})  # «Cambiar de habitación» en la ficha: las noches reservadas
		self.assertEqual(free(early_arrival=1), {c, e})
		y = self.booked(1, 3)  # sin habitación: la que se elige en el propio check-in
		self.assertEqual({r["name"] for r in self.at_the_desk(checkin.checkin_flow, y)["rooms"]}, {e})
		# el resumen: 200 → 300, y 300 por cobrar y 30 de IVA sin la foto; lo cobrado es 330
		p = self.at_the_desk(api.amend_stay_preview, x, d(0), d(3), early_arrival=1)
		self.assertEqual((p["current_amount"], p["new_amount"], p["owes"]), (
			200.0, 300.0, {"balance_due": 300.0, "card_due": 0.0, "photo_missing_tax": 30.0}))
		self.assertEqual(frappe.db.get_value("Reservation", x, ["check_in_date", "amount_after_tax"]),
		                 (frappe.utils.getdate(d(1)), 200.0))  # la vista previa no escribe nada
		self.at_the_desk(api.check_in, x, early_arrival=1, confirm_price=1)
		self.assertEqual(flt(frappe.db.get_value("Reservation", x, "amount_after_tax")), 330.0)

	# --- 4: «Pago» ------------------------------------------------------------------------------------------------------
	def figures(self, x) -> tuple:
		frappe.local.document_cache = {}
		p = self.at_the_desk(api.reservation_detail, x)["deposit"]
		return tuple(round(flt(v), 2) for v in (p["expected"], p["paid"], p.get("still_due", p["due"])))

	def test_expected_less_received_is_what_is_still_due(self):
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)  # toda la estancia por adelantado, como el hotel
		frappe.clear_document_cache("Property", PROP)
		x = self.card_stay(False, "al reservar")
		self.assertEqual(self.figures(x), (250.0, 0.0, 250.0))  # sin nada recibido, con el extra, como la ficha (72A)
		self.at_the_desk(caja.save_movement, json.dumps({
			"reservation": x, "amount": "35.00", "currency": "USD", "payment_method": "Efectivo", "resident": "No",
			"virtual_card": "No"}))
		self.assertEqual(self.figures(x), (250.0, 35.0, 215.0))
		self.assertEqual(flt(api._deposit_state(frappe.get_doc("Reservation", x))["expected"]), 200.0)  # lo que la confirma
		self.charge(x, False)  # la tarjeta, 200, y después una noche menos: 100 vuelven a la tarjeta y no pagan el extra
		api.amend_stay(x, d(0), d(1), confirm_price=1)
		self.assertEqual(self.figures(x), (250.0, 235.0, 15.0))
		# la última del grupo, con las noches pagadas en su cuenta y un minibar suyo
		group, main, (last,) = self.group(1, gp.ROOM, False, 0.0)
		self.charge(main, False)
		self.on_the_bill(group, 200.0)
		self.enter(main, last)
		api.post_stay_charge(last, "Minibar", "UT", 40.0)
		self.until(2)
		self.leave(main)
		self.assertEqual(self.figures(last), (40.0, 0.0, 40.0))


for _name in {n for c in TestPantallas71D.__mro__[1:] for n in vars(c) if n.startswith("test_")}:
	setattr(TestPantallas71D, _name, None)  # las heredadas corren en su módulo
