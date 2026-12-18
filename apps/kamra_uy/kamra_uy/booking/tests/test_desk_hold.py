"""HR-332, HR-437 y HR-456 (D-HR-122): la reserva hecha a mano espera el pago 24 horas desde que se le MANDA el enlace; la
de la web, 120 minutos desde que se hace.

kamra_uy enciende `hold_unpaid_desk_bookings` y pone `desk_hold_minutes` en 1440 en las propiedades del sitio (hooks.py,
kamra_setting_defaults). En una propiedad del hotel (cobro completo al reservar: «Full online», deposit_pct 100,
hold_minutes 120), la reserva que hace recepción (kamra.api.create_booking) nace en «Pago pendiente» y sin plazo: no se
cancela nunca porque el hotel tarde. Al mandar o copiar su enlace (kamra.payments.link_sent) tiene 24 horas, y pasadas la
cancela el trabajo que suelta las de la web (kamra.reservation_state.expire_holds, cada 15 minutos). La que se paga queda
confirmada y no vence. Con `desk_hold_minutes` en 0, espera lo mismo que la de la web.

Lo corre `bench run-tests --module kamra_uy.booking.tests.test_desk_hold`.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import get_datetime, now_datetime
from kamra import api, no_show, settings
from kamra.folio import open_folio
from kamra.payments import settle_payment_link
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import AuditTestCase, d, ensure_user, make_room, make_room_type

from kamra_uy.payments.tests.fixtures import gateway_settings, make_uy_property

PROP = "UT Recepción Retención"
DESK = "recepcion-retencion-ut@example.com"


class TestDeskHold(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		frappe.db.set_value("Property", PROP, {"booking_payment_mode": "Full online", "deposit_pct": 100,
		                                       "hold_minutes": 120})
		frappe.clear_document_cache("Property", PROP)
		self.rt = make_room_type(PROP, "RET", base_price=100)
		make_room(PROP, self.rt, "T101")
		make_room(PROP, self.rt, "T102")
		make_room(PROP, self.rt, "T103")
		ensure_user(DESK, ["Front Desk"])

	def phone_booking(self, n: int) -> str:
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- test fixture
		try:
			return api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(10), check_out_date=d(12),
			                          guest_name=f"UT Teléfono Retención {n}", phone=f"+5989933{n:04d}", adults=2,
			                          tax_resident="0")["reservation"]
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture

	def send_link(self, name: str) -> None:
		link = api.deposit_payment_link(name)
		self.assertIn("24 ", link["message"].rsplit("\n", 1)[-1])
		api.payment_link_sent(link["link_id"])

	def test_vence_a_las_24_horas_de_mandar_el_enlace_y_sin_mandarlo_nunca(self):
		gateway_settings(PROP, test_mode=1)
		unsent, unpaid, paid = (self.phone_booking(n) for n in (1, 2, 3))
		for name in (unsent, unpaid, paid):
			self.assertEqual(frappe.db.get_value("Reservation", name, ["status", "hold_expires_on"]), ("Pending Payment", None))
		sent = now_datetime()
		for name in (unpaid, paid):
			self.send_link(name)
			expires = frappe.db.get_value("Reservation", name, "hold_expires_on")
			self.assertAlmostEqual((get_datetime(expires) - sent).total_seconds() / 60, 24 * 60, delta=2)

		folio = open_folio(frappe.get_doc("Reservation", paid))
		total = float(frappe.db.get_value("Reservation", paid, "amount_after_tax"))
		self.assertTrue(settle_payment_link(folio, "ut-link-retencion", total, reference="ut-pago-retencion"))

		def at(minutes: int) -> list[str]:
			with patch("frappe.utils.now_datetime", return_value=sent + timedelta(minutes=minutes)):
				expire_holds()
			return [frappe.db.get_value("Reservation", name, "status") for name in (unsent, unpaid, paid)]

		self.assertEqual(at(24 * 60 - 2), ["Pending Payment", "Pending Payment", "Confirmed"])
		self.assertEqual(at(24 * 60 + 3), ["Pending Payment", "Cancelled", "Confirmed"])
		self.assertEqual(at(30 * 24 * 60), ["Pending Payment", "Cancelled", "Confirmed"])

	def test_con_0_la_de_recepcion_espera_lo_mismo_que_la_de_la_web(self):
		gateway_settings(PROP, test_mode=1)
		self.addCleanup(settings.clear_cache, PROP)
		settings.write_kv(PROP, "desk_hold_minutes", 0)
		settings.clear_cache(PROP)
		name, sent = self.phone_booking(4), now_datetime()
		api.payment_link_sent(api.deposit_payment_link(name)["link_id"])
		expires = frappe.db.get_value("Reservation", name, "hold_expires_on")
		self.assertAlmostEqual((get_datetime(expires) - sent).total_seconds() / 60, 120, delta=2)

	def test_el_hotel_guarda_un_dia_mas_a_quien_pago_toda_la_estadia(self):
		# HR-456 (D-HR-123): el ajuste de Kamra, encendido en las propiedades del hotel
		self.assertEqual(no_show.policy(PROP).hold_paid, 1)

	def test_el_mensaje_del_enlace_va_en_el_idioma_de_la_reserva_con_la_url_sola(self):
		"""HR-528: el idioma, el de la reserva (no el de quien lo genera); las fechas y el importe, como se leen en él; y la URL
		en su línea, con una en blanco arriba y otra abajo."""
		gateway_settings(PROP, test_mode=1)
		casos = {
			"es": ("Hola, {0}:", "Para garantizar tu reserva {1} en {2} (01-01-2031 → 06-01-2031), paga US$ 1.210,50 aquí:",
			       "El enlace vale 24 horas."),
			"pt": ("Olá, {0}:", "Para garantir sua reserva {1} em {2} (01-01-2031 → 06-01-2031), pague US$ 1.210,50 aqui:",
			       "O link vale por 24 horas."),
			"en": ("Hello, {0}:",
			       "To secure your booking {1} at {2} (1 Jan 2031 → 6 Jan 2031), please pay US$ 1,210.50 here:",
			       "The link is valid for 24 hours."),
		}
		name = self.phone_booking(4)
		frappe.db.set_value("Reservation", name, {"check_in_date": "2031-01-01", "check_out_date": "2031-01-06",
		                                          "amount_after_tax": 1210.5}, update_modified=False)
		for idioma, (saludo, cuerpo, plazo) in casos.items():
			with self.subTest(idioma=idioma):
				frappe.db.set_value("Reservation", name, "uy_booking_language", idioma, update_modified=False)
				link = api.deposit_payment_link(name, amount=1210.5)
				datos = ("UT Teléfono Retención 4", name, PROP)
				self.assertEqual(link["message"], "\n\n".join(
					[saludo.format(*datos), cuerpo.format(*datos), link["url"], plazo]))
