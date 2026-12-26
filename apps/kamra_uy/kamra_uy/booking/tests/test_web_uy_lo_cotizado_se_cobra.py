"""68N-11 (L68c-d3-1): una reserva de la web de Uruguay (kamra_uy.booking.residence.book_rooms, la llamada que hace la
web; `book` con una habitación) cobra en la web, o pide en el hotel, lo que cotiza: las noches con su IVA y la limpieza
(y las mascotas) de CADA habitación, como 68G por kamra.public_api.book_rooms. La web, el enlace, la ficha, «Hoy» y
el check-in dicen la misma cifra antes y después de pagar (y «Pago», lo que se pide a cada huésped, `own_due`, con el
pago entero); y al llegar, pagada entera y con todas las noches en la cuenta, cada cuenta queda en 0 con la limpieza de
cada habitación en la suya: nada sin cobrar, nada de más. El total que cotiza la web (search_rooms) ya lleva la
limpieza de cada habitación; el IVA se le suma al reservar (residence.apply).

Combinaciones: 1, 2 y 3 habitaciones; residente y no; con limpieza, mascotas (solo con una: la web de varias no las
pide) y huéspedes de más, y sin ellos; el pago entero y el anticipo; pagado por el aviso de Mercado Pago y por la
página de la pasarela (payments.settle_payment_link).
"""

from __future__ import annotations

from datetime import timedelta

import frappe
from frappe.utils import flt
from kamra import api, payments, public_api

from kamra_uy.booking.tests import test_varias_habitaciones as hr524
from kamra_uy.payments.tests.fixtures import PROP

_SP = "web_uy_cotizado"
_NOW = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api", "kamra.books")


class TestLoCotizadoSeCobra(hr524.TestVariasHabitaciones):
	"""Con la propiedad, las habitaciones y las ayudas de HR-524B (reservar por la web, pagar por el aviso), sin sus
	pruebas: esas corren en su módulo."""

	def policy(self, advance: int | None = None, cleaning: float = 0, pets: bool = False) -> None:
		values = {"cleaning_fee": cleaning, "pets_allowed": 1 if pets else 0, "pet_charge": 15 if pets else 0,
		          "pet_charge_basis": "Per stay"}
		values.update({"booking_payment_mode": "Advance percent", "advance_percent": advance} if advance else
		              {"booking_payment_mode": "Full online", "advance_percent": 0})
		frappe.db.set_value("Property", PROP, values)
		frappe.clear_document_cache("Property", PROP)

	def booked(self, rooms: list[tuple[str, int]], resident: str, pets: int = 0) -> tuple[dict, list]:
		"""La reserva por la llamada de la web: `book` con una habitación, `book_rooms` con varias."""
		if len(rooms) == 1:
			(rt, guests), = rooms
			out = self.book_one(rt, guests, resident=resident, **({"pets": pets} if pets else {}))
			return out, [frappe.get_doc("Reservation", out["reservation"])]
		return (out := self.book_rooms(rooms, resident=resident)), self.rooms_of(out)

	def fees(self, res) -> float:
		"""La limpieza y las mascotas de la habitación, con su IVA (kamra.folio.stay_fees)."""
		from kamra.folio import stay_fees

		return round(sum(flt(a) * (1 + flt(t) / 100) for a, t in stay_fees(res)), 2)

	def screens(self, names: list[str], day) -> dict:
		"""Lo que pide de cada habitación cada pantalla: la ficha, «Hoy» (las llegadas del día), «Pago» (lo que pide al
		huésped de la habitación) y el check-in."""
		from kamra.checkin import build_context
		from kamra.group_deposit import deposit_state

		snap = api.front_desk_snapshot(PROP, date=str(day))
		hoy = {r["name"]: r for g in ("arrivals", "in_house") for r in snap.get(g) or [] if isinstance(r, dict)}
		out = {}
		for n in names:
			res = frappe.get_doc("Reservation", n)
			dep = deposit_state(res)
			out[n] = {
				"ficha": round(flt(api.reservation_detail(n)["money"]["due"]), 2),
				"hoy": round(flt(hoy[n]["balance_due"]), 2) if n in hoy else None,
				"pago": round(flt(dep.get("own_due", dep.get("due"))), 2) if dep.get("can_take", True) else 0.0,
				"check-in": round(flt(build_context(res)["billing"]["balance_due"]), 2),
			}
		return out

	def assert_same_everywhere(self, names: list[str], day, left: float, advance_left: float | None, when: str):
		"""La ficha, «Hoy» y el check-in dicen lo mismo de cada habitación, y entre todas, lo que la web deja para el
		hotel; «Pago» (el anticipo), entre todas, lo que queda del que pidió la web (alojadas, ya no lo pide)."""
		seen = self.screens(names, day)
		for n, s in seen.items():
			stay = {k: v for k, v in s.items() if k != "pago"}
			self.assertEqual(len(set(stay.values())), 1, f"{when} {n}: {s} · {self.bills(names)}")
		# alojadas, lo que debe la cuenta del grupo lo dice aparte (`group_owes`, una vez para todas)
		group = max((flt(api._stay_balance(n).get("group_owes")) for n in names), default=0.0)
		self.assertEqual(round(sum(s["ficha"] for s in seen.values()) + group, 2), left,
		                 f"{when}: {seen} · grupo {group} · {self.bills(names)}")
		if advance_left is not None:
			self.assertEqual(round(sum(s["pago"] for s in seen.values()), 2), advance_left, f"{when} «Pago»: {seen}")

	def bills(self, names: list[str]) -> list:
		"""Las cuentas de la reserva, para el mensaje de un fallo: su saldo y sus líneas."""
		out = []
		for f in frappe.get_all("Folio", filters={"reservation": ("in", names)}, fields=["name", "reservation", "balance"]):
			doc = frappe.get_doc("Folio", f.name)
			out.append((f.reservation[-5:], flt(f.balance), [(c.charge_type, flt(c.amount), flt(c.get("tax_amount")))
			                                                 for c in doc.charges],
			            [(p.get("mode_of_payment") or p.get("payment_mode"), flt(p.amount)) for p in doc.payments]))
		return out

	def run_case(self, rooms, resident: str, advance: int | None, cleaning: float, pets: int, via: str):
		self.policy(advance, cleaning, pets=bool(pets))
		out, booked = self.booked(rooms, resident, pets)
		main = out["reservation"]
		names = [r.name for r in booked]
		total = round(sum(flt(r.amount_after_tax) for r in booked), 2)
		# lo cotizado: cada habitación, sus noches y su limpieza (y sus mascotas), y la web dice ese total
		for r in booked:
			fee = round((cleaning + (15 if pets else 0)) * (1 + max(flt(n.gst_rate) for n in r.night_rates) / 100), 2)
			self.assertEqual(self.fees(r), fee, r.name)
		self.assertEqual(out["amount_after_tax"], total)
		asked = out["advance_due"]
		self.assertEqual(round(out["balance_at_hotel"], 2), round(total - asked, 2))
		# el enlace de la web cobra lo que pidió la web
		self.assertEqual(public_api._deposit_left(frappe.get_doc("Reservation", main)), asked)
		folio = frappe.db.get_value("Folio", self.folio(main), ["name", "payment_link_id", "payment_link_amount"],
		                            as_dict=True)
		self.assertEqual(round(flt(folio.payment_link_amount), 2), asked)
		self.assert_same_everywhere(names, self.ci, total, None if advance else asked, "antes de pagar")

		if via == "aviso":
			self.assertEqual(self.pay(main, asked)["status"], "Applied")
		else:
			self.assertTrue(payments.settle_payment_link(folio.name, folio.payment_link_id, asked))
		left = round(total - asked, 2)
		self.assertEqual({frappe.db.get_value("Reservation", n, "status") for n in names}, {"Confirmed"})
		status = public_api.booking_status(out["status_token"])
		self.assertEqual((round(status["advance_paid"], 2), round(status["balance_at_hotel"], 2)), (asked, left))
		self.assertEqual(public_api._deposit_left(frappe.get_doc("Reservation", main)), 0.0)
		self.assert_same_everywhere(names, self.ci, left, None if advance else 0.0, "tras pagar")
		if len(names) > 1:
			from kamra.group_money import in_the_end

			self.assertEqual(in_the_end(out["group_booking"]).over(), [])  # nada que devolver

		# al llegar, todas, y con TODAS sus noches en la cuenta: cada cuenta, lo que se dijo
		from kamra.folio import post_room_night

		frappe.db.set_value("Property", PROP, "business_date", self.ci)
		frappe.clear_document_cache("Property", PROP)
		with self.on_the_day(self.ci):
			taken = set()
			guest = frappe.db.get_value("Reservation", main, "guest")  # el documento, el que declaró en la web
			frappe.db.set_value("Guest", guest, {"uy_document_country": "Uruguay" if resident == "1" else "Argentina",
			                                     "residence_country": "Uruguay" if resident == "1" else "Argentina"})
			for n in names:
				res = frappe.get_doc("Reservation", n)
				room = res.get("room") or next(r for r in frappe.get_all(
					"Room", filters={"property": PROP, "room_type": res.room_type}, pluck="name", order_by="name")
					if r not in taken)
				taken.add(room)
				api.check_in(n, room=room)
			for n in names:
				res = frappe.get_doc("Reservation", n)
				# pagada entera, todas sus noches (lo que la cuenta cobrará); con anticipo, la primera (como 68G)
				for i in range((self.co - self.ci).days if not left else 1):
					post_room_night(res, self.ci + timedelta(days=i))
			self.assertEqual(round(sum(flt(frappe.db.get_value("Reservation", n, "amount_after_tax")) for n in names), 2),
			                 total)  # el IVA, el que declaró en la web (sin core, ver on_the_day)
			self.assert_same_everywhere(names, self.ci, left, None, "alojadas")
		if left:
			return
		bills = frappe.get_all("Folio", filters={"reservation": ("in", names)}, fields=["reservation", "balance"])
		bills += frappe.get_all("Folio", filters={"group_booking": out.get("group_booking") or "-", "folio_type": "Group"},
		                        fields=["reservation", "balance"])
		self.assertEqual(round(sum(flt(b.balance) for b in bills), 2), left, f"cuentas {bills}")
		if cleaning:
			for n in names:  # la limpieza de cada una, en su cuenta
				charged = frappe.get_all("Folio Charge", filters={
					"parent": ("in", frappe.get_all("Folio", filters={"reservation": n}, pluck="name") or ["-"]),
					"charge_type": "Cleaning Fee"}, pluck="amount")
				self.assertEqual(round(sum(flt(a) for a in charged), 2), cleaning, n)
		if not left:
			for b in bills:
				self.assertLessEqual(abs(flt(b.balance)), 0.005, f"cuentas {bills}")

	def on_the_day(self, day):
		from contextlib import ExitStack
		from unittest.mock import patch

		from kamra_uy.booking import residence
		from kamra_uy.fiscal import connector

		def declared(res, *a, **k):
			# lo que core decida con el documento en el check-in no es de esta prueba (el doble de core no contesta):
			# el IVA de lo declarado en la web, como sin cambio de documento
			connector.apply_room_rates(res, residence.iva_rates(res, res.get(residence.FIELD)))
			return {"lines": []}

		stack = ExitStack()
		for m in _NOW:
			stack.enter_context(patch(f"{m}.nowdate", return_value=str(day)))
		stack.enter_context(patch.object(connector, "adjust_iva", side_effect=declared))
		# y lo cargado en la cuenta (la limpieza), a la tasa de su noche reservada, como antes de llegar
		stack.enter_context(patch.object(connector, "account_rates",
		                                 side_effect=lambda res, lines: connector.booked_rates(res, lines)))
		return stack

	def each(self, cases):
		for case in cases:
			with self.subTest(**dict(zip(("rooms", "resident", "advance", "cleaning", "pets", "via"), case,
			                             strict=True))):
				frappe.db.savepoint(_SP)
				try:
					self.run_case(*case)
				finally:
					frappe.db.rollback(save_point=_SP)

	def test_dos_habitaciones_con_limpieza_cobra_la_de_cada_una(self):
		# el caso de dev (L68c-d3-1): residente, pago entero, con limpieza
		self.each([([(self.trp, 2), (self.dbl, 2)], r, None, 40, 0, via)
		           for r in ("1", "0") for via in ("aviso", "pagina")])

	def test_tres_habitaciones_con_huespedes_de_mas_y_limpieza(self):
		self.each([([(self.dbl, 2), (self.trp, 3), (self.apt, 4)], r, None, 40, 0, via)
		           for r in ("1", "0") for via in ("aviso", "pagina")])

	def test_con_anticipo_la_limpieza_de_cada_una_se_pide_en_el_hotel(self):
		self.each([(rooms, r, adv, 40, 0, "aviso")
		           for rooms in ([(self.trp, 2), (self.dbl, 2)], [(self.dbl, 2), (self.trp, 3), (self.apt, 4)])
		           for r in ("1", "0") for adv in (30, 99)])

	def test_sin_limpieza_como_antes(self):
		self.each([(rooms, r, adv, 0, 0, "aviso")
		           for rooms in ([(self.trp, 2), (self.dbl, 2)], [(self.dbl, 2), (self.trp, 3), (self.apt, 4)])
		           for r in ("1", "0") for adv in (None, 30)])

	def test_una_habitacion_con_limpieza_y_mascota_como_antes(self):
		self.each([([(self.trp, 3)], r, adv, cleaning, pets, "aviso")
		           for r in ("1", "0") for adv in (None, 30) for cleaning in (0, 40) for pets in (0, 1)])


for _name in [n for n in vars(hr524.TestVariasHabitaciones) if n.startswith("test")]:
	setattr(TestLoCotizadoSeCobra, _name, None)  # las de HR-524B, en su módulo y no otra vez aquí
