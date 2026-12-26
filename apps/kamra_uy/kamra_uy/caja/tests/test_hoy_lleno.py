"""69D: «Hoy» (`front_desk_snapshot`) y «Por cobrar» (`to_collect`) con el hotel lleno. Cada alojada de las que pesan (la
tarjeta virtual cobrada en Caja Mayor o en Kamra, dinero en Caja, principal de un grupo) costaba unas 150 consultas en
«Hoy» y 110 en «Por cobrar»: con 25, más de 4.000 y el panel dejaba de esperar. Lo que ninguna alojada cambia se lee una
vez por lista (`kamra.reads.Memory`) y la proyección de su salida escribe solo lo que suma: unas 12 por alojada."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from kamra import api, channel_payments
from kamra.tests.audit_fixtures import make_room

from kamra_uy.caja.tests import test_tarjeta_acortada as ta

A_STAY = 20  # consultas de más por cada alojada de más: medido 12-13 con 5, 12 y 25 alojadas; antes, 107-146


class TestHoyLleno(ta.TestTarjetaAcortada):
	"""Los montajes de `TestTarjetaAcortada`; sus pruebas, en su módulo (abajo se quitan de esta clase)."""

	def setUp(self):
		super().setUp()
		self.free = [make_room(ta.PROP, self.rt, f"HL{i}") for i in range(40)]  # sitio de sobra: aquí no se mira el cupo

	def one_of_each(self, n: int) -> list[str]:
		"""Cuatro alojadas, por las llamadas de recepción: de Booking, la principal de un grupo con otra por llegar y su
		tarjeta cobrada en Caja («Sí»); de Booking, lo del huésped en Caja («No») y la tarjeta en Kamra; una directa pagada
		en Caja; y una directa sin pagar."""
		def room() -> None:
			self.room = self.free.pop(0)

		out = []
		room()
		out.append(self.apart_booking("limpieza", n % 2 == 0, "principal", in_house=False))
		room()
		x = self.booking(resident=n % 2 == 1, extra_guest=True, sold=True)
		self.platform_sold(x)
		self.card_in_kamra(x)
		api.check_in(x, room=self.room)
		out.append(x)
		room()
		x = self.direct(photo=True)
		self.enters(x, photo=True)
		out.append(x)
		room()
		x = self.direct(photo=True, amount=1)
		self.enters(x, photo=True)
		out.append(x)
		return out

	def queries(self) -> tuple[int, int, set]:
		"""(las de «Hoy», las de «Por cobrar», quién sale en casa en «Hoy»)."""
		sql, seen = frappe.local.db.sql, []

		def spy(query, *args, **kwargs):
			seen.append(query)
			return sql(query, *args, **kwargs)

		counts = []
		for screen in (lambda: api.front_desk_snapshot(ta.PROP, date=str(ta.d(0))), lambda: channel_payments.to_collect(ta.PROP)):
			frappe.local.document_cache = {}
			screen()  # la primera carga trae además lo que se guarda en la caché
			seen.clear()
			with patch.object(frappe.local.db, "sql", spy):
				got = screen()
			counts.append(len(seen))
			if "in_house" in got:
				in_house = {r["name"] for r in got["in_house"]}
		return (*counts, in_house)

	def test_each_stay_more_in_house_costs_the_today_board_and_the_list_to_collect_few_queries(self):
		first = self.one_of_each(0) + self.one_of_each(1)
		today, collect, who = self.queries()
		self.assertLessEqual({*first}, who)
		more = [x for n in range(2, 4) for x in self.one_of_each(n)]
		today_more, collect_more, who = self.queries()
		self.assertLessEqual({*first, *more}, who)
		a_stay = ((today_more - today) / len(more), (collect_more - collect) / len(more))
		print("69D consultas", (today, today_more), (collect, collect_more), "por alojada", a_stay)
		self.assertLessEqual(a_stay[0], A_STAY, f"«Hoy»: {today} → {today_more}")
		self.assertLessEqual(a_stay[1], A_STAY, f"«Por cobrar»: {collect} → {collect_more}")


for _name in [n for n in dir(ta.TestTarjetaAcortada) if n.startswith("test_")]:
	setattr(TestHoyLleno, _name, None)  # las heredadas corren en su módulo
