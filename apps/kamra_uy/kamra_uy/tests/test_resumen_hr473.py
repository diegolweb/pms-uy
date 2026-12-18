"""HR-473: «Enviar información de la reserva» (la dirección, 10-12: «1: los totales · 2: También a las OTAs»).

Solo lo que cuesta dinero o datos (pruebas proporcionales): las cifras del resumen son las de la cuenta
(`kamra.api._stay_balance` y `kamra.channel_payments.collection` de la misma reserva, lo que enseñan el cajón, «Hoy» y la
salida) en los nueve casos de D-S473-M, y el correo va a quien debe (kamra.guest_email.of_booking) sin datos que no
debe. Las reservas de plataforma llegan por el camino de las plataformas (`book` y `cancel` de la prueba de cobros de
Kamra, HR-380), con su propiedad. El envío se pide como lo pide el panel (/api/method, con el override de hooks.py).
Lo corre `bench run-tests --module kamra_uy.tests.test_resumen_hr473`.
"""

import email
import re
from email import policy
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, nowdate
from kamra import api
from kamra import channel_payments as cp
from kamra.folio import open_folio
from kamra.guest_email import RELAY_DOMAINS

# el módulo, no su clase: con la clase aquí, el cargador de pruebas correría también las suyas
from kamra.tests import test_channel_payments_flow as cobros
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

from kamra_uy.notifications import confirmation, resumen

PROP = cobros.PROP
CMD = "kamra.api.email_booking_summary"
GUEST_MAIL = "huesped-hr473-ut@example.com"
RELAY = f"ut473.abc@{RELAY_DOMAINS[0]}"  # el de relevo de Booking.com, como HR-454


class TestResumenHR473(AuditTestCase):
	properties = (PROP,)
	# las reservas de plataforma, por el camino de las plataformas (HR-380)
	book = cobros.ChannelPaymentsFlowTestCase.book
	cancel = cobros.ChannelPaymentsFlowTestCase.cancel

	def setUp(self):
		super().setUp()
		# la propiedad y la conexión de la prueba de cobros (HR-380), con el correo y el teléfono del hotel
		make_property(PROP, free_cancel_days=5, cancellation_fee="First Night", no_show_charge="First Night",
		              waive_no_show_fee_for_ota=1, email="reservas-ut473@example.com", phone="+598 4248 0473")
		self.currency = frappe.db.get_value("Property", PROP, "currency")
		self.rt = make_room_type(PROP, "H380", base_price=1000)
		self.room = make_room(PROP, self.rt, "380")
		self.room2 = make_room(PROP, self.rt, "381")
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP,
		                            "provider": "AioSell", "active": 1, "external_property_id": "hr380"}).insert(
			ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
		                "room_type": self.rt, "external_room_id": "h380"}).insert(ignore_permissions=True)
		self.today = getdate(nowdate())
		frappe.local.outgoing_email_account = {}
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Resumen", "email_id": "resumen@example.com",
		                "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		# los nombres de las reservas se repiten de una corrida a otra (todo se deshace): ni el tope ni el doble clic
		# de una corrida anterior cuentan aquí
		frappe.cache.delete_keys("rl:kamra_uy.notifications.resumen")
		frappe.cache.delete_keys("kamra_uy:resumen:")
		self.dia = 60

	def tearDown(self):
		frappe.local.outgoing_email_account = {}
		super().tearDown()

	# --- ayudas ---

	def propia(self, status="Confirmed", mail=GUEST_MAIL, arrive_in=None, nights=3, room=None, **fields):
		guest = make_guest("UT Huésped 473", email=mail, phone="+598 99 473 473", id_type="Passport",
		                   id_number="UT473DOC", address_line="Calle Falsa 473")
		if arrive_in is None:
			self.dia += 5
			arrive_in = self.dia
		# con el día de hoy de verdad, como `book`: el check-in lo compara con él
		res = make_reservation(PROP, self.rt, str(add_days(self.today, arrive_in)),
		                       str(add_days(self.today, arrive_in + nights)), status=status, guest=guest,
		                       source="Manual", room=room, **fields)
		frappe.db.set_value("Reservation", res.name, confirmation.LANGUAGE_FIELD, "es", update_modified=False)
		return frappe.get_doc("Reservation", res.name)

	def cifras(self, name, de_grupo=None) -> tuple[dict, dict, dict | None, dict]:
		"""(filas como dict, money, col, el resultado entero) de la reserva `name`, como las lee el resumen."""
		res = frappe.get_doc("Reservation", name)
		money = api._stay_balance(name)
		col = cp.collection(res, money)
		out = resumen.importes(res, money, col, de_grupo)
		return dict(out["filas"]), money, col, out

	def http(self, **form):
		"""La petición POST del panel a /api/method/kamra.api.email_booking_summary (la de su `call`)."""
		from frappe.handler import execute_cmd
		from frappe.utils import get_url
		from werkzeug.test import EnvironBuilder

		request = EnvironBuilder(method="POST", base_url=get_url(), path=f"/api/method/{CMD}",
		                         environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_request()
		frappe.local.form_dict = frappe._dict({"cmd": CMD, **form})
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "request_ip", "127.0.0.1", create=True)):
			return execute_cmd(CMD)

	def correos(self, reservation: str) -> list[dict]:
		out = []
		for name in frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": reservation},
		                           pluck="name", order_by="creation asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			partes = {p.get_content_type(): p.get_content() for p in msg.walk() if not p.is_multipart()}
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]),
			            "html": partes.get("text/html"), "texto": (partes.get("text/plain") or "").replace("\r\n", "\n")})
		return out

	def enviado(self, name) -> dict:
		antes = len(self.correos(name))
		self.assertEqual(self.http(reservation=name)["sent_to"], confirmation.guest_email(frappe.get_doc("Reservation", name)))
		mails = self.correos(name)
		self.assertEqual(len(mails), antes + 1)
		return mails[-1]

	# --- las cifras: las de la cuenta, campo a campo (D-S473-M) ---

	def test_1_propia_con_pago_parcial(self):
		res = self.propia()
		api.add_folio_payment(open_folio(res), "Cash", 300, reference="UT HR473")
		filas, money, _, out = self.cifras(res.name)
		self.assertEqual(filas, {"total": money["total"], "pagado": money["paid"], "pendiente": money["due"]})
		self.assertEqual((money["paid"], out["nota"]), (300.0, None))
		self.assertGreater(money["due"], 0)

	def test_2_alojada_con_noches_por_cargar_dice_lo_que_dira_la_salida(self):
		res = self.propia(arrive_in=0, nights=3, room=self.room)
		api.check_in(res.name, room=self.room)
		api.add_folio_payment(guest_folio(res.name), "Card", 500, reference="UT HR473")
		filas, money, _, _ = self.cifras(res.name)
		self.assertEqual(filas["pendiente"], api._stay_balance(res.name)["due"])
		# lo mismo que enseña el cajón en ese instante, con las noches que faltan por cargar
		self.assertEqual(filas["pendiente"], api.reservation_detail(res.name)["money"]["due"])
		self.assertEqual(filas["total"], money["total"])

	def test_3_con_la_cuenta_bloqueada_no_sale_nada(self):
		res = self.propia(arrive_in=0, nights=3, room=self.room)
		api.check_in(res.name, room=self.room)
		antes = frappe.db.count("Email Queue", {"reference_name": res.name})
		held = frappe.QueryTimeoutError("Lock wait timeout exceeded; try restarting transaction")
		with patch("kamra.folio.post_remaining_nights", side_effect=held):
			self.assertTrue(api._stay_balance(res.name).get("unknown"))
			with self.assertRaises(frappe.ValidationError):
				self.http(reservation=res.name)
			with self.assertRaises(frappe.ValidationError):
				resumen.importes(res, api._stay_balance(res.name), None)
		self.assertEqual(frappe.db.count("Email Queue", {"reference_name": res.name}), antes)

	def test_4_la_plataforma_cobro_la_estadia_solo_el_consumo(self):
		res = self.book("ota", "bank_transfer", 0, nights=2, rate=500)
		self.assertEqual(res.ota_collect, "OTA")
		api.check_in(res.name, room=self.room)
		api.add_folio_charge(guest_folio(res.name), "Laundry", "UT Lavandería 473", 120, gst_rate=0)
		filas, money, _, out = self.cifras(res.name)
		self.assertEqual(filas, {"pendiente_hotel": money["due"]})
		self.assertEqual((filas["pendiente_hotel"], out["nota"]), (120.0, "nota_plataforma"))

	def test_5_tarjeta_virtual_sin_cobrar_sin_importes(self):
		res = self.book("ota", "credit_card", 30, nights=2, rate=500)
		filas, _, col, out = self.cifras(res.name)
		self.assertEqual((res.ota_collect, col["collector"]), ("Virtual card", "Virtual card"))
		self.assertEqual((filas, out["nota"]), ({}, "nota_plataforma"))

	def test_6_tarjeta_virtual_cobrada_lo_que_queda_es_del_huesped(self):
		res = self.book("ota", "credit_card", 0, nights=2, rate=1000)
		api.check_in(res.name, room=self.room)
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "Bank Transfer", 2000, reference="UT card",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut473:{folio}")
		api.add_folio_charge(folio, "Laundry", "UT Lavandería 473", 80, gst_rate=0)
		filas, _, col, _ = self.cifras(res.name)
		self.assertEqual((col["collector"], col["state"]), ("Hotel", "to_collect"))
		self.assertEqual(filas, {"pendiente_hotel": col["due"]})
		self.assertEqual(filas["pendiente_hotel"], 80.0)

	def test_7_plataforma_que_cobra_el_hotel_como_una_propia(self):
		res = self.book("property", "credit_card", 30, penalty_in=25)
		self.assertEqual(res.ota_collect, "Hotel")
		filas, money, _, out = self.cifras(res.name)
		self.assertEqual(filas, {"total": money["total"], "pendiente": money["due"]})
		self.assertEqual((filas["total"], filas["pendiente"], out["nota"]), (1000.0, 1000.0, None))

	def test_8_cancelada_con_devolucion_a_tu_favor(self):
		res = self.book("property", "credit_card", 30, penalty_in=25)
		api.record_advance(res.name, 1000, "Card", reference="UT HR473")
		res = self.cancel(res)
		filas, _, col, _ = self.cifras(res.name)
		self.assertEqual((res.status, col["state"]), ("Cancelled", "refund_due"))
		self.assertEqual(filas["a_favor"], col["refund"])
		self.assertEqual(filas["a_favor"], 1000.0)

	def test_8b_a_tu_favor_no_lleva_lo_que_vuelve_a_la_tarjeta_de_la_plataforma(self):  # HR-530
		for efectivo in (0, 40):
			with self.subTest(efectivo=efectivo):
				res = self.book("ota", "credit_card", 0 if efectivo else 1, nights=2, rate=500)
				if efectivo:
					api.record_advance(res.name, efectivo, "Cash", reference="UT HR530")
				api.record_advance(res.name, 1000, "Bank Transfer", reference="UT HR530",
				                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut530:{res.name}")
				res = self.cancel(res, fee=0)
				filas, _, col, out = self.cifras(res.name)
				self.assertEqual((col["state"], col["refund"]), ("refund_due", 1000.0 + efectivo))
				self.assertEqual((filas, out["nota"]), ({"a_favor": 40.0} if efectivo else {}, "nota_plataforma"))

	def test_9_la_habitacion_la_paga_el_grupo_sin_importes(self):
		out = api.create_group_booking(PROP, "UT Grupo 473", d(20), d(22),
		                               [{"room_type": self.rt, "count": 2, "adults": 2}],
		                               guest_name="UT Grupo 473", phone="+598 99 000 473")
		stays = out["created"]
		for name in stays:
			if frappe.db.get_value("Reservation", name, "status") == "Pending Payment":
				api.confirm_pending_reservation(name)
		bill = api.group_master_folio(out["group_booking"])["folio"]
		cost = sum(float(frappe.db.get_value("Reservation", n, "amount_after_tax")) for n in stays)
		api.add_folio_payment(bill, "Card", cost, kind="Advance")
		res = frappe.get_doc("Reservation", stays[0])
		money = api._stay_balance(res.name)
		self.assertTrue(resumen.paga_el_grupo(res, money))
		filas, _, _, out = self.cifras(res.name)
		self.assertEqual((filas, out["nota"]), ({}, "nota_grupo"))

	# --- a quién va y qué no lleva ---

	def test_directa_va_al_correo_del_perfil_y_no_lleva_lo_que_no_debe(self):
		mp = frappe.get_doc({"doctype": "Meal Plan", "property": PROP, "code": "MAP", "label": "UT Media pensión 473",
		                     "price_per_adult": 0, "price_per_child": 0}).insert(ignore_permissions=True).name
		res = self.propia(meal_plan=mp)
		api.add_folio_payment(open_folio(res), "Cash", 100, reference="UT HR473")
		huella = frappe.db.get_value("Reservation", res.name, [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD])
		mail = self.enviado(res.name)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		html = mail["html"]
		self.assertIn("Desayuno incluido", html)
		self.assertNotIn("Media pensión", html)
		for dato in ("UT473DOC", "+598 99 473 473", GUEST_MAIL, "Calle Falsa 473", "/pago", "#t=", "Passport"):
			self.assertNotIn(dato, html, dato)
		# los únicos enlaces: el correo del hotel y, si lo hay, el recibo (nunca el de pago ni el de cambiar)
		for href in re.findall(r'href="([^"]+)"', html):
			self.assertTrue(href.startswith("mailto:") or "/recibo" in href, href)
		self.assertEqual(frappe.db.get_value("Reservation", res.name,
		                                     [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD]), huella)

	def test_las_notas_de_la_reserva_no_van_al_huesped(self):
		"""special_requests es de recepción (sus notas, las de la IA y las de la plataforma, con importes): el correo al
		huésped no lleva ninguna línea suya ni el rótulo «Tus peticiones» (revisión de la ola 472-476)."""
		notas = ("Recepción: cliente habitual, ofrecerle la 380", "[IA 10-12] Pide cuna; avisar a pisos",
		         "Service: Breakfast × 2, 30 USD")
		res = self.propia(special_requests="\n".join(notas))
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "special_requests"), "\n".join(notas))
		mail = self.enviado(res.name)
		self.assertIn("Desayuno incluido", mail["html"])  # el correo salió entero
		for parte in (mail["html"], mail["texto"]):
			for dato in (*notas, "cliente habitual", "Pide cuna", "Breakfast", "30 USD", "Tus peticiones",
			             "data-peticiones"):
				self.assertNotIn(dato, parte, dato)

	def test_de_plataforma_va_al_correo_que_mando_la_plataforma_en_texto(self):
		res = self.book("ota", "bank_transfer", 30, nights=2, rate=500)
		frappe.db.set_value("Reservation", res.name, "uy_ota_guest_email", RELAY, update_modified=False)
		mail = self.enviado(res.name)
		self.assertEqual(mail["to"], [RELAY])
		self.assertIsNone(mail["html"])  # HR-425: en texto
		self.assertIn("Desayuno incluido", mail["texto"])
		self.assertNotIn("1.000", mail["texto"])  # lo que cobró la plataforma no se repite

	def test_directa_con_solo_un_relevo_no_tiene_a_quien(self):
		res = self.propia(mail=RELAY)
		self.assertEqual(confirmation.guest_email(res), "")
		self.assertEqual(api.booking_summary_recipient(res.name)["email"], None)
		self.assertTrue(api.booking_summary_recipient(res.name)["reason"])
		antes = frappe.db.count("Email Queue", {"reference_name": res.name})
		with self.assertRaises(frappe.ValidationError):
			self.http(reservation=res.name)
		self.assertEqual(frappe.db.count("Email Queue", {"reference_name": res.name}), antes)
