"""Lote 70 (70D). Un cobro en pesos de Caja Mayor cuenta también mientras falta la cotización de su día (Redis reiniciado, y
las madrugadas tras un feriado, hasta las 04:00): la ficha, «Por cobrar» y la salida dicen la misma cifra, la de la última
cotización guardada, y al llegar la buena la diferencia cabe en el margen del cambio; la factura sigue esperando a la suya
(D-HR-74). Y los avisos de la factura: el IVA de todas las habitaciones que entran en ella (15a), lo cobrado en Kamra a la
principal cuando se factura otra (15b), y un anticipo no es posterior al movimiento porque el check-in lo pase a la
cuenta (15c). Los casos, por las llamadas de las pantallas, con el BCU simulado."""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import flt, getdate

from kamra import api, checkout, ledger, settings
from kamra.folio import open_folio
from kamra.payments import settle_payment_link
from kamra_uy.caja import rules, saldo, venta
from kamra_uy.caja.tests import test_factura_toda_la_venta as tv
from kamra_uy.fiscal import fx
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import bcu

ASKS_BCU = fx.fiscal_rate  # la de verdad: la suite fiscal la sustituye
LAST, GOOD = 40, 41  # la última del BCU antes del feriado y la buena, un 2,5 % más: dentro del margen del cambio (5 %)


class TestPesosSinCotizacion(tv.TestFacturaTodaLaVenta):
	def setUp(self):
		super().setUp()
		self.on = getdate(tv.d(0))
		self.published = [(self.on - timedelta(days=k), LAST) for k in range(6, 12)]  # falta algún día hábil hasta hoy
		self._stack.enter_context(patch("kamra_uy.localization.uruguay.bcu_quotes", side_effect=lambda *a: [
			bcu.BcuQuote(day, fx._code("USD"), Decimal(rate), Decimal(rate)) for day, rate in self.published]))
		self._stack.enter_context(patch.object(fx, "_now", side_effect=lambda p: datetime.combine(self.on, time(3))))
		self._stack.enter_context(patch.object(fx, "fetch_later"))
		self._stack.enter_context(patch.object(fx, "fiscal_rate", side_effect=ASKS_BCU))
		self._stack.enter_context(patch("kamra_uy.localization.uruguay.nowdate", return_value=str(self.on)))
		self.forget()
		self.addCleanup(self.forget)
		frappe.db.delete("Exchange Rate", {"property": PROP})
		settings.write_kv(PROP, "fx_currencies", "UYU")
		frappe.db.set_value("Property", PROP, "business_date", tv.d(0))
		frappe.clear_document_cache("Property", PROP)
		ledger.fetch_exchange_rates(PROP)  # la carga diaria de la caja, en la base

	def forget(self) -> None:
		"""Redis reiniciado."""
		for k in range(-1, bcu.FISCAL_LOOKBACK_DAYS + 2):
			key = f"{fx._KEY}:{fx._code('USD')}:{bcu.FISCAL_SIDE}:{(self.on - timedelta(days=k)).isoformat()}"
			frappe.cache.delete_value([key, f"{key}:miss"])

	def quoted(self, rate: int | None) -> None:
		"""El BCU publica la del día anterior al cobro (None, aún no)."""
		self.forget()
		self.published = [q for q in self.published if q[0] != self.on - timedelta(days=1)]
		if rate:
			self.published.append((self.on - timedelta(days=1), rate))
			fx.quote(PROP, "USD", self.on)  # la deja guardada, como el barrido

	def grouped(self, buyer: str = "residente", rooms: int = 2) -> list[str]:
		"""Un grupo de directas que paga la principal, la primera."""
		names = [self.booked(buyer, platform=False) for _ in range(rooms)]
		g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 70D", "status": "Confirmed",
		                    "master_pays": "Room only", "master_reservation": names[0]}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in names:
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}
		return names

	def link(self, x: str, amount: float = 100) -> None:
		settle_payment_link(open_folio(frappe.get_doc("Reservation", x)), "", amount, reference=f"ut-{uuid.uuid4().hex[:8]}")

	# --- los casos en pesos, a 40: (reserva, movimiento) --------------------------------------------------------------------

	def shortened(self):
		"""Una directa de 330 pagada en Caja y acortada una noche: 110 vuelven."""
		x = self.booked("residente", platform=False)
		mov = self.in_caja(x, 330 * LAST, "Efectivo", "Sí", currency="UYU")
		api.amend_stay(x, tv.d(0), tv.d(2), confirm_price=1)
		return x, mov

	def own_part(self):
		"""Booking con tarjeta virtual: el huésped pagó sus 20 de IVA."""
		x = self.booked("residente", platform=True)
		return x, self.in_caja(x, 20 * LAST, "Efectivo", "Sí", currency="UYU")

	def own_part_and_more(self):
		"""La misma, la tarjeta cobrada en Kamra y 30 de más del huésped."""
		x = self.booked("residente", platform=True)
		mov = self.in_caja(x, 50 * LAST, "Efectivo", "Sí", currency="UYU")
		self.card_in_kamra(x)
		return x, mov

	def whole_group(self):
		"""La principal de un grupo de 660 pagó 560 en Caja y 100 por un enlace."""
		x, _other = self.grouped()
		self.link(x)
		return x, self.in_caja(x, 560 * LAST, "Efectivo", "Sí", currency="UYU", includes_paid="No")

	def told(self, x: str) -> dict:
		"""Y lo que se devuelve de Caja: el aviso de la ficha y el de la salida."""
		out = super().told(x)
		frappe.db.savepoint("ut_70d_salida")
		out["ficha, de Caja"] = frappe.as_json(api.reservation_detail(x)["money"].get("outside") or {}, indent=None)
		self.day(2)
		saldo.settle_for_checkout(x)
		out["salida, de Caja"] = [n["message"] for n in checkout.checkout_context(x)["notices"] if "Caja" in n["message"]]
		frappe.db.rollback(save_point="ut_70d_salida")
		self.day(0)
		frappe.local.document_cache = {}
		return out

	def in_pesos(self, make, waits: bool) -> list[str]:
		self.quoted(None)
		wrong = []
		x, mov = make()
		self.assertEqual(getdate(frappe.db.get_value(rules.DOCTYPE, mov, "movement_date")), self.on)
		api.check_in(x, room=self.room)
		told = {}
		for when, rate in (("feriado", None), ("reiniciado", None), ("buena igual", LAST), ("buena", GOOD)):
			self.quoted(rate)
			if when == "feriado":  # el barrido ya preguntó y no hay: el fallo, guardado
				self.assertIsNone(fx.fiscal_rate(PROP, "USD", self.on))
			told[when] = self.told(x)
			if rate is None and waits:
				wrong += self.waits(when, mov)
			elif rate is None and tv.cents(self.preview(mov)["amount"]) != tv.cents(frappe.db.get_value(rules.DOCTYPE, mov, "amount")):
				wrong.append(f"{when}: factura {self.preview(mov)['amount']}, y nada se suma ni se devuelve")
		print("70D", make.__name__, told)
		for when in ("feriado", "reiniciado"):
			if told[when] != told["buena igual"]:
				wrong.append(f"{when} {told[when]}, con la cotización {told['buena igual']}")
		slack = saldo.ROUNDING + flt(frappe.db.get_value(rules.DOCTYPE, mov, "amount")) / LAST * (saldo.FX_MARGIN - 1)
		for key in {*told["feriado"]["ficha"], *told["buena"]["ficha"]}:
			gap = abs(told["feriado"]["ficha"].get(key, 0) - told["buena"]["ficha"].get(key, 0))
			if gap > slack + 0.005:
				wrong.append(f"al llegar la buena, {key} cambia {gap:.2f}, margen {slack:.2f}")
		return wrong

	def waits(self, when: str, mov: str) -> list[str]:
		"""La factura espera a la cotización de su día."""
		try:
			return [f"{when}: factura {self.preview(mov)['amount']} sin su cotización"]
		except rules.CajaConflict as e:
			return [] if str(e) == venta.NO_RATE else [f"{when}: {e}"]

	def group_in_pesos(self, dollars: float) -> tuple[str, str]:
		"""Un grupo de 600 sin IVA que paga la principal en Caja, en pesos a 40, con las dos en casa."""
		x, other = self.grouped("extranjero")
		mov = self.in_caja(x, dollars * LAST, "Efectivo", "No", currency="UYU")
		api.check_in(x, room=self.room)
		api.check_in(other, room=frappe.db.get_value("Room", {"property": PROP, "room_number": "UYF-102"}))
		return x, mov

	def group_over_without_its_rate(self) -> list[str]:
		"""70F: 50 dólares de más: la salida avisa de devolver 2.000 pesos y la factura iba por los 26.000 sin esperar."""
		self.quoted(None)
		_x, mov = self.group_in_pesos(650)
		wrong = self.waits("grupo, 50 de más", mov)
		self.quoted(LAST)
		amount = self.preview(mov)["amount"]
		print("70F grupo, 50 de más, con su cotización", amount)
		return wrong if tv.cents(amount) == tv.cents(600 * LAST) else [*wrong, f"con su cotización, factura {amount}"]

	def group_exact_without_its_rate(self) -> list[str]:
		"""70F: justo lo que cuesta, nada vuelve: la factura sale por lo escrito, sin esperar."""
		self.quoted(None)
		_x, mov = self.group_in_pesos(600)
		amount = self.preview(mov)["amount"]
		return [] if tv.cents(amount) == tv.cents(600 * LAST) else [f"factura {amount}"]

	def group_with_a_lower_rate(self) -> list[str]:
		"""70F: cobrado a 40 y el BCU a 39: la diferencia cabe en el margen del cambio, también después de salir las dos."""
		self.quoted(LAST - 1)
		x, mov = self.group_in_pesos(600)
		said = {"en casa": self.preview(mov)["amount"]}
		self.leaves(x, 3)
		self.leaves(frappe.db.get_value("Reservation", {
			"group_booking": frappe.db.get_value("Reservation", x, "group_booking"), "name": ("!=", x)}), 3)
		said["fuera"] = self.preview(mov)["amount"]
		print("70F a 39", said)
		return [f"{when}: factura {a}, cobrado {600 * LAST}" for when, a in said.items() if tv.cents(a) != tv.cents(600 * LAST)]

	# --- los avisos de la factura --------------------------------------------------------------------------------------------

	def vat_of_the_rooms(self) -> list[str]:
		"""15a: la principal paga dos habitaciones de 330 (30 de IVA cada una) y la factura sale sin IVA: el aviso dice 60; con
		la otra pagando en su movimiento, los 30 de la suya."""
		x, other = self.grouped()
		mov = self.in_caja(x, 660, "Efectivo", "No", includes_paid="No")
		said = {"dos": self.preview(mov)["vat_differs"]}
		api.check_in(x, room=self.room)
		said["dos, en casa"] = self.preview(mov)["vat_differs"]
		self.in_caja(other, 330, "Efectivo", "No", includes_paid="No")
		said["la otra, aparte"] = self.preview(mov)["vat_differs"]
		print("70D 15a", said)
		return [f"15a {k}: {said[k]}, se cobraron {v}" for k, v in (("dos", 60), ("dos, en casa", 60), ("la otra, aparte", 30))
		        if tv.cents((said[k] or {}).get("vat") or 0) != tv.cents(v)]

	def money_of_the_main(self) -> list[str]:
		"""15b: 100 cobrados en Kamra a la principal y el movimiento en la otra: la factura es la de siempre y avisa de los 100;
		con un movimiento de la principal, van en el suyo y no avisa."""
		x, other = self.grouped()
		self.link(x)
		mov = self.in_caja(other, 560, "Efectivo", "Sí", includes_paid="No")
		shown = self.preview(mov)
		wrong = [] if shown.get("main_apart") == {"amount": "100.00", "currency": "USD"} else [f"15b avisa {shown.get('main_apart')}"]
		if tv.cents(shown["amount"]) != tv.cents(560):
			wrong.append(f"15b factura {shown['amount']}")
		mine = self.preview(self.in_caja(x, 10, "Efectivo", "Sí", includes_paid="No"))
		if mine.get("main_apart") or self.preview(mov).get("main_apart"):
			wrong.append("15b avisa y van en la factura de la principal")
		print("70D 15b", shown.get("main_apart"), shown["amount"], mine["amount"])
		return wrong

	def advance_before(self) -> list[str]:
		"""15c: un anticipo de 100 y después el movimiento, por el total: tras el check-in sigue siendo de antes."""
		x, _other = self.grouped()
		self.link(x)
		self.in_caja(x, 330, "Efectivo", "Sí")
		[m] = [m for m in saldo._movements(frappe.get_doc("Reservation", x))]

		def before():
			return saldo._paid_apart(x, None, saldo._collected_at(m))[0]

		was = before()
		api.check_in(x, room=self.room)
		print("70D 15c", was, before())
		return [] if (was, before()) == (100, 100) else [f"15c lo cobrado antes: {was}, tras el check-in {before()}"]

	def test_pesos_count_with_the_last_rate_and_the_invoice_says_what_it_leaves_out(self):
		wrong = []
		for make, waits in ((self.shortened, True), (self.own_part, False), (self.own_part_and_more, True), (self.whole_group, True)):
			wrong += self.each_alone(make.__name__, lambda: self.in_pesos(make, waits))
		for run in (self.group_over_without_its_rate, self.group_exact_without_its_rate, self.group_with_a_lower_rate,
		            self.vat_of_the_rooms, self.money_of_the_main, self.advance_before):
			wrong += self.each_alone(run.__name__, run)
		self.assertEqual(wrong, [], f"{len(wrong)} fallos")


for _name in [n for n in dir(tv.TestFacturaTodaLaVenta) if n.startswith("test")]:
	if _name not in vars(TestPesosSinCotizacion):
		setattr(TestPesosSinCotizacion, _name, None)  # las de su clase, en su módulo y no otra vez aquí
del _name
