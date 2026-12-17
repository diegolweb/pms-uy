"""HR-507d: el patch que pone el 16 % de comisión de Despegar cuando el huésped paga en el hotel: solo a la agencia OTA
«Despegar», solo si está vacío, y sin tocar el 20 de la tarjeta virtual. HR-507f: el correo de pago de una de esas.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, nowdate
from kamra import api
from kamra.channel_manager import _commission_pct
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_reservation, make_room, make_room_type

from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.notifications.texts import TEXTOS
from kamra_uy.patches.v1_0 import despegar_comision_en_el_hotel as patch

PROP = "UT Correo Despegar"


class TestDespegarComision(AuditTestCase):
	def test_pone_el_16_solo_si_esta_vacio(self):
		for nombre in ("Despegar", "Expedia"):
			if not frappe.db.exists("Travel Agent", nombre):
				frappe.get_doc({"doctype": "Travel Agent", "agent_name": nombre}).insert(ignore_permissions=True)
			frappe.db.set_value("Travel Agent", nombre, {
				"agent_type": "OTA", "disabled": 0, "commission_pct": 20, "commission_pct_at_hotel": 0,
				"commission_taken_first": 0})
		self.assertEqual(_commission_pct("Despegar", "Hotel"), 20)
		patch.execute()
		self.assertEqual([_commission_pct("Despegar", quien) for quien in ("Hotel", "Virtual card", "OTA")], [16, 20, 20])
		self.assertEqual(_commission_pct("Expedia", "Hotel"), 20)
		primero = lambda nombre: frappe.db.get_value("Travel Agent", nombre, "commission_taken_first")  # noqa: E731
		self.assertEqual((primero("Despegar"), primero("Expedia")), (1, 0))
		# lo que el hotel cambie después no se pisa
		frappe.db.set_value("Travel Agent", "Despegar", {"commission_pct_at_hotel": 18, "commission_taken_first": 0})
		self.assertEqual((patch.execute(), _commission_pct("Despegar", "Hotel"), primero("Despegar")), ([], 18, 0))


class TestCorreoDePagoDespegar(AuditTestCase):
	properties = (PROP,)

	def test_lo_que_ya_pago_a_despegar_no_sale_como_pendiente(self):
		"""Venta de 1.250: 200 ya se los pagó a Despegar y 1.050 son del hotel."""
		make_property(PROP)
		tipo = make_room_type(PROP, "H507", base_price=250)
		habitacion = make_room(PROP, tipo, "507")
		res = make_reservation(PROP, tipo, check_in=nowdate(), check_out=add_days(nowdate(), 5), channel="Despegar")
		frappe.db.set_value("Reservation", res.name, {
			"source": "OTA", "ota_collect": "Hotel", "commission_amount": 200,
			"ota_sent": json.dumps({"total": 1250, "net": 1050, "who": "Hotel", "taken_first": True})})
		moneda = frappe.db.get_value("Property", PROP, "currency")
		usd = lambda importe: formato.importe(importe, moneda, "es")  # noqa: E731

		def correo():
			datos = confirmation._datos(frappe.get_doc("Reservation", res.name), confirmation._property(res), "es")
			return datos["pagado"], confirmation.render(datos, "es")[1]

		api.record_advance(res.name, 500, "Cash")
		pagado, html = correo()
		self.assertEqual(pagado, 700)
		self.assertIn(usd(550), html)
		api.record_advance(res.name, 550, "Cash")
		for momento in ("antes de entrar", "alojado"):  # alojado, ya con su línea en la cuenta: no se suma otra vez
			with self.subTest(momento):
				pagado, html = correo()
				self.assertEqual(pagado, 1250)
				self.assertIn(f"{usd(1250)} · {TEXTOS['es']['pagado']}", html)
				self.assertNotIn(texts.PAGO["es"]["pendiente"], html)
			if momento == "antes de entrar":
				api.check_in(res.name, room=habitacion)
