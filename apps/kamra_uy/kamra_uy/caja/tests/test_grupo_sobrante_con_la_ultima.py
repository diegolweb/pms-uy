"""68N-9: lo que sobra en la cuenta del GRUPO se dice con la habitación cuya salida lo devuelve (D-HR-165: la cuenta del grupo
se salda con la última en salir), no antes. Dinero: una prueba de comportamiento, contra la base del banco, con los montajes de
`test_tarjeta_acortada` y `test_tarjeta_antes_de_llegar` (sus pruebas no se repiten aquí).

De antes: con la otra habitación del grupo por llegar o en casa, la ficha, «Hoy» y «Por cobrar» de la principal («Room only»)
decían «devolver 100», lo que sobraba en la cuenta del grupo, y su salida no lo devolvía; la salida de la otra lo devolvía, y su
ficha decía 0 (y «Hoy» ni la enseñaba). Con la principal cancelada o no presentada, la ficha de la otra no lo decía y su salida
lo devolvía. Ahora cada ficha dice lo que hará su salida. Lo que hacen las salidas con el dinero no cambia."""

from __future__ import annotations

import uuid

import frappe
from frappe.utils import flt

from kamra import api, night_audit
from kamra.folio import open_group_folio
from kamra.payments import most_a_link_may_charge
from kamra_uy.caja.tests import test_tarjeta_acortada as ta
from kamra_uy.caja.tests import test_tarjeta_antes_de_llegar as tl
from kamra_uy.caja.tests.test_tarjeta_acortada import PROP, d, make_room

LIVE_THEN = ("por llegar", "en casa")


class TestGrupoSobranteConLaUltima(tl.TestTarjetaAntesDeLlegar):
	"""Los montajes de las dos clases de arriba; sus pruebas, en sus módulos (abajo se quitan de esta clase)."""

	def each(self, tag: str, run) -> None:
		"""Un caso, con su vuelta atrás: los casos no se ven entre sí."""
		with self.subTest(tag):
			frappe.db.savepoint("ut_68n9")
			try:
				run()
			finally:
				frappe.db.rollback(save_point="ut_68n9")
				frappe.local.document_cache = {}
				self.full_advance(0)
				frappe.clear_document_cache("Room Type", self.rt)
				self.forget_rates()
				self.day(0)

	def look(self, x: str) -> dict:
		"""La ficha, «Hoy» («Por cobrar») y «Pago»; y, con su cuenta abierta, lo que pide el enlace de la cuenta sin importe
		(api.folio_payment_link)."""
		got = self.screens(x)
		folio = frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest", "status": ("!=", "Closed")})
		if folio:
			left = most_a_link_may_charge(frappe.get_doc("Folio", folio))
			try:
				got["enlace"] = max(0.0, round(flt(api._guest_link_amount(x, left, 0.0) or left), 2))
			except frappe.ValidationError:  # «solo queda 0 por pagar»: no hay enlace
				got["enlace"] = 0.0
		else:
			got["enlace"] = None
		return got

	def goes(self, x: str) -> float:
		"""Lo que dice la salida (pide menos devuelve), y la hace: no queda nada en la cuenta del huésped."""
		said = self.said(self.leaving(x, 3))
		self.assertEqual(self.out(x), 0.0)
		return said

	def mount(self, who: str, card: str, resident: bool, extra: bool) -> tuple[str, str, str]:
		"""`x`: de Booking, 200 por 3 noches (220 con el IVA del residente), la tarjeta cobrada en Caja con «Sí» o en Kamra con
		lo del huésped en Caja con «No»; o directa («sin tarjeta»), que paga la cuenta del grupo. La otra: directa, 300 por 3
		noches. Un grupo «Room only» cuya principal es `x` («principal») o la otra («no principal»); en la cuenta del grupo, lo
		que paga y 100 de más; con `extra`, 50 de más del huésped de `x` en la suya."""
		if card == "sin tarjeta":
			x = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
			                       guest_name="UT 68N-9 A", phone=f"+5989968{uuid.uuid4().int % 10000:04d}", adults=2,
			                       tax_resident="1" if resident else "0", assign_room=0)["reservation"]
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", x, "guest"), {
				"uy_document_country": "Uruguay" if resident else "Argentina", "id_type": "Passport", "id_number": "UTN9A",
				"id_file": "/private/files/ut.png"})
		else:
			x = self.booking(resident=resident, extra_guest=False, sold=True)
			self.platform_sold(x)
			if card == "Sí":
				self.yes_in_caja(x, resident, kamra_first=False)
			else:
				self.card_in_kamra(x)
		make_room(PROP, self.rt, "TA3")
		other = api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                           guest_name="UT 68N-9 B", phone=f"+5989967{uuid.uuid4().int % 10000:04d}", adults=2,
		                           tax_resident="0", assign_room=0)["reservation"]
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", other, "guest"), {
			"uy_document_country": "Argentina", "id_type": "Passport", "id_number": "UTN9B", "id_file": "/private/files/ut.png"})
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 68N-9", "status": "Confirmed",
		                        "master_pays": "Room only", "master_reservation": x if who == "principal" else other}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		bill = open_group_folio(group)
		own = flt(frappe.db.get_value("Reservation", x, "amount_after_tax")) if card == "sin tarjeta" else 0.0
		api.add_folio_payment(bill, "Cash", round(300.0 + own + 100.0, 2), kind="Payment")
		if extra:
			self.pay(x, 50.0)
		return x, other, bill

	def check(self, who: str, other_then: str, card: str, resident: bool, extra: bool, order: str, tag: str) -> None:
		x, other, bill = self.mount(who, card, resident, extra)
		if other_then == "en casa":
			api.check_in(other, room=make_room(PROP, self.rt, "TA3"))
		elif other_then == "cancela":
			api.cancel_reservation(other, reason="UT")
		elif other_then == "no viene":
			night_audit.eod_mark_no_show(other)
		frappe.local.document_cache = {}
		first = self.look(x)
		api.check_in(x, room=self.room)
		now = self.look(x)
		# antes de llegar, lo que dice en casa; la ficha, lo que «Hoy»; un enlace no pide lo que no se debe. «Pago» de una
		# directa que paga la cuenta del grupo cuenta lo pagado ahí solo antes de llegar: de antes, y no dice nada que devolver
		self.assertEqual((first["ficha"], first["hoy"]), (now["ficha"], now["hoy"]), tag)
		if card != "sin tarjeta":
			self.assertEqual(first["pago"], now["pago"], tag)
		self.assertEqual(now["ficha"], now["hoy"], tag)
		self.assertEqual(now["enlace"], max(0.0, now["ficha"]), tag)
		said = {}
		if other_then not in LIVE_THEN:
			said[x] = (now, self.goes(x))
		elif order == "x primero":
			o = self.look(other)
			self.assertEqual(o["ficha"], o["hoy"], tag)
			said[x] = (now, self.goes(x))
			if other_then == "por llegar":
				if card != "sin tarjeta":
					# la otra ya era la que salda la cuenta del grupo: la salida de x no cambia lo que dice. Sin tarjeta, las
					# dos las paga esa cuenta, y la otra pasa a decirlo al salir x
					self.assertEqual(self.look(other)["ficha"], o["ficha"], tag)
				api.check_in(other, room=make_room(PROP, self.rt, "TA3"))
			said[other] = (self.look(other), self.goes(other))
		else:
			said[other] = (self.look(other), self.goes(other))
			said[x] = (self.look(x), self.goes(x))
		for n, (page, out) in said.items():
			# lo que dicen la ficha y «Hoy» justo antes de la salida es lo que hace la salida, en cada habitación
			self.assertEqual((page["ficha"], page["hoy"]), (out, out), f"{tag} {'x' if n == x else 'otra'}")
		# entre todas, se devuelve lo de más del grupo (100) una vez, y lo de más del huésped de x (con «No», residente, su
		# IVA lo pagó en Caja: le vuelven 30); la cuenta del grupo queda en 0
		mine = (30.0 if card == "No" and resident else 50.0) if extra else 0.0
		self.assertEqual(round(sum(out for _page, out in said.values()), 2), -(100.0 + mine), tag)
		self.assertEqual(round(flt(frappe.db.get_value("Folio", bill, "balance")), 2), 0.0, tag)
		if other_then in LIVE_THEN and (order == "x primero" or card == "sin tarjeta"):
			# x sale con la otra aún por llegar o en casa: su salida no salda la cuenta del grupo, y su ficha no dice los 100
			self.assertEqual(said[x][1], -mine if order == "x primero" else -(100.0 + mine), tag)

	def test_what_is_over_on_the_group_s_bill_is_told_by_the_room_whose_check_out_gives_it_back(self):
		for who in ("principal", "no principal"):
			for other_then in ("por llegar", "en casa", "cancela", "no viene"):
				for card in ("No", "Sí", "sin tarjeta"):
					for resident in (True, False):
						for extra in (False, True):
							for order in ("x primero", "otra primero") if other_then == "en casa" else ("x primero",):
								tag = f"{who} otra={other_then} {card} res={int(resident)} mas50={int(extra)} {order}"
								self.each(tag, lambda a=(who, other_then, card, resident, extra, order, tag): self.check(*a))


# las pruebas de las clases de arriba corren en sus módulos: aquí, solo la de esta
for _name in [n for n in (*vars(ta.TestTarjetaAcortada), *vars(tl.TestTarjetaAntesDeLlegar)) if n.startswith("test_")]:
	setattr(TestGrupoSobranteConLaUltima, _name, None)
