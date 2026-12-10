"""HR-470: con los permisos de las tablas recortados, una cuenta que solo tiene «Front Desk» sigue haciendo en Uruguay todo
su día, de la reserva a la caja cerrada, por las mismas peticiones que hace el panel (`/api/method`, con los envoltorios de
kamra_uy): si una función guardara con el permiso de la tabla, que recepción ya no tiene, aquí sale. Y la auditoría nocturna
hace el check-in. Los rechazos por /api/resource están en kamra.tests.test_table_permissions.
"""

from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import getdate
from kamra import api
from kamra.tests.audit_fixtures import TODAY, d, ensure_user, make_room
from kamra.tests.test_table_permissions import photo

from kamra_uy.fiscal import connector
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.tests.test_pago_a_mano import GUEST_MAIL, CasoDeCorreos


def core(doc, timeout=None):
	connector.apply_room_rates(doc, {str(getdate(r.stay_date)): Decimal(0) for r in doc.night_rates})
	return {}


class TestRecepcionDePuntaAPunta(CasoDeCorreos):
	def setUp(self):
		super().setUp()
		self.hoy(TODAY)
		self.rooms = [make_room(PROP, self.rt, n) for n in ("P1", "P2", "P3")]
		on = patch.object(connector, "adjust_iva", side_effect=core)
		on.start()
		self.addCleanup(on.stop)

	def hoy(self, dia: str):
		self.at(dia, "kamra.folio", "kamra.business_date", "kamra.api", "kamra.ledger")
		frappe.db.set_value("Property", PROP, "business_date", dia)
		frappe.clear_document_cache("Property", PROP)

	def entra(self, papel: str):
		correo = f"ut-470-{papel.lower().replace(' ', '')}@example.com"
		frappe.set_user(ensure_user(correo, [papel]))  # nosemgrep: frappe-setuser -- el papel que se prueba

	def test_un_dia_entero_con_solo_el_papel_de_recepcion(self):
		self.entra("Front Desk")
		pide = self.http
		caja = pide("kamra.cashier.open_session", property=PROP, opening_float=100)["name"]
		res = pide("kamra.api.create_booking", property=PROP, room_type=self.rt, check_in_date=TODAY, check_out_date=d(3),
		           guest_name="UT Recorrido", phone="+59899000471", adults=1, room=self.rooms[0], email=GUEST_MAIL,
		           tax_resident="1")["reservation"]
		pide("kamra.api.declare_residence", reservation=res, tax_resident="0")
		pide("kamra.api.record_advance", reservation=res, amount=100, mode="Cash", idempotency_key="ut-470-1")
		pide("kamra.api.save_special_requests", reservation=res, special_requests="Llega tarde")
		pide("kamra.api.amend_stay", reservation=res, check_in_date=TODAY, check_out_date=d(2), confirm_price=1)
		pide("kamra.api.move_reservation", reservation=res, new_room=self.rooms[1], confirm_price=1)
		# el check-in guiado, con la foto
		pide("kamra.api.upload_id_document", reservation=res, data=photo())
		pide("kamra.checkin.save_guest_details", reservation=res, id_type="Passport", id_number="UT470",
		     residence_country="Argentina")
		pide("kamra.checkin.sign_registration_card", reservation=res, on_paper=1)
		pide("kamra.checkin.issue_keys", reservation=res, key_count=1, key_cards="12")
		pide("kamra.api.check_in", reservation=res)
		folio = frappe.db.get_value("Folio", {"reservation": res, "folio_type": "Guest"})
		huesped = frappe.db.get_value("Reservation", res, "guest")
		pide("kamra.guest_documents.save_guest_profile", guest=huesped,
		     values=frappe.as_json({"vip": 1, "id_number": "UT470B", "uy_document_country": "Argentina"}))
		# un extra, uno mal puesto que se anula, y un cobro de más que se devuelve
		pide("kamra.api.add_folio_charge", folio=folio, charge_type="Misc", description="UT extra", amount=30)
		pide("kamra.api.add_folio_charge", folio=folio, charge_type="Misc", description="UT error", amount=7)
		mala = next(c.name for c in frappe.get_doc("Folio", folio).charges if c.description == "UT error")
		pide("kamra.api.void_folio_charge", folio=folio, charge_row=mala, reason="Mal puesto")
		pide("kamra.api.add_folio_payment", folio=folio, mode="Cash", amount=50, idempotency_key="ut-470-2")
		pide("kamra.api.refund_folio_payment", folio=folio, amount=20, mode="Cash", reason="Pagó de más")
		# la salida y la caja
		self.hoy(d(2))
		falta = api._stay_balances([res], exact=True)[res]["due"]
		self.assertGreater(falta, 0)
		pide("kamra.api.add_folio_payment", folio=folio, mode="Cash", amount=falta, idempotency_key="ut-470-3")
		pide("kamra.api.check_out", reservation=res)
		fila = frappe.db.get_value("Reservation", res, ["status", "room", "special_requests", "key_cards"])
		self.assertEqual(fila[:3], ("Checked Out", self.rooms[1], "Llega tarde"))
		pagado = float(frappe.db.get_value("Folio", folio, "payments_total"))
		cerrada = pide("kamra.cashier.close_session", session=caja, counted_cash=100 + pagado)
		self.assertEqual((cerrada["status"], float(cerrada["variance"])), ("Closed", 0.0))

	def test_el_grupo_el_que_llega_sin_reserva_y_deshacer_un_check_in(self):
		self.entra("Front Desk")
		pide = self.http
		pide("kamra.cashier.open_session", property=PROP, opening_float=0)
		llega = pide("kamra.api.walk_in", property=PROP, room_type=self.rt, room=self.rooms[2], check_out_date=d(1),
		             guest_name="UT Sin Reserva", phone="+59899000472", adults=1, id_type="Passport", id_number="UT472",
		             tax_resident="0", defer_check_in=1)["reservation"]
		pide("kamra.checkin.save_guest_details", reservation=llega, residence_country="Brazil")
		pide("kamra.api.check_in", reservation=llega)
		frappe.db.set_value("Reservation", llega, "checked_in_at", f"{TODAY} 15:00:00")  # el reloj de verdad no es el del test
		pide("kamra.api.reverse_check_in", reservation=llega, reason="No era su habitación")
		self.assertEqual(frappe.db.get_value("Reservation", llega, "status"), "Confirmed")
		pide("kamra.api.change_booking_guest", reservation=llega, guest_name="UT Otra Persona", phone="+59899000473",
		     reason="Reservó por ella")
		pide("kamra.api.cancel_reservation", reservation=llega, reason="No viene")
		self.assertEqual(frappe.db.get_value("Reservation", llega, "status"), "Cancelled")
		# un grupo: se reserva, se ponen los nombres, se mueve de fechas y se le asignan habitaciones
		grupo = pide("kamra.api.create_group_booking", property=PROP, group_name="UT Grupo 470", check_in_date=d(10),
		             check_out_date=d(12), rooms=frappe.as_json([{"room_type": self.rt, "count": 2}]),
		             guest_name="UT Titular", phone="+59899000475", tax_resident="0")
		filas = frappe.get_all("Reservation", {"group_booking": grupo["group_booking"]}, pluck="name", order_by="name")
		self.assertEqual(len(filas), 2)
		pide("kamra.api.set_rooming_names", group_booking=grupo["group_booking"],
		     names=frappe.as_json([{"reservation": filas[1], "guest_name": "UT Acompañante 470"}]))
		pide("kamra.api.group_assign_rooms", group_booking=grupo["group_booking"])
		pide("kamra.api.group_amend_dates", group_booking=grupo["group_booking"], check_in_date=d(10), check_out_date=d(13),
		     confirm_price=1)
		self.assertEqual({str(x) for x in frappe.get_all("Reservation", {"name": ["in", filas]}, pluck="check_out_date")}, {d(13)})
		self.assertEqual(str(frappe.db.get_value("Group Booking", grupo["group_booking"], "check_out_date")), d(13))

	def test_la_auditoria_nocturna_da_la_entrada(self):
		self.entra("Front Desk")
		res = self.http("kamra.api.create_booking", property=PROP, room_type=self.rt, check_in_date=TODAY, check_out_date=d(1),
		                guest_name="UT De Noche", phone="+59899000474", adults=1, room=self.rooms[0],
		                tax_resident="0")["reservation"]
		self.entra("Night Auditor")
		self.http("kamra.checkin.save_guest_details", reservation=res, id_type="Passport", id_number="UT474",
		          residence_country="Argentina")
		self.http("kamra.api.check_in", reservation=res)
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Checked In")
