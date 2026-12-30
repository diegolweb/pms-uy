"""85B: el agradecimiento tras la salida (kamra_uy/notifications/gracias.py). Los daños que no pueden pasar: mandarlo dos
veces, a quien no toca, a una salida deshecha, o con cupón, web o contacto del hotel a un huésped de plataforma.

Channex no se llama: lo contesta FakeChannex (kamra.tests.test_guest_contact), que apunta cada mensaje.
Lo corre `bench run-tests --module kamra_uy.tests.test_gracias`.
"""

import email
import json
from datetime import timedelta
from email import policy
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, get_url, now_datetime, nowdate
from kamra import assistant_conversations as ac
from kamra import channel_messages as cmsg
from kamra import guest_contact
from kamra.channels import channex
from kamra.guest_email import GUEST_EMAIL_FIELD, RELAY_DOMAINS
from kamra.tests.test_channex_feed import _ChannexConnectionMixin
from kamra.tests.test_guest_contact import FakeChannex

from kamra_uy.notifications import cola, confirmation, gracias

MAIL = "lucia-85b@example.com"
SUGERENCIAS = "admin-85b@example.com"
WEB = "https://hotel-85b.example"
GOOGLE = "https://search.google.com/local/writereview?placeid=UT85B"
TELEFONO = "+598 4248 0085"


class TestGracias(_ChannexConnectionMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		sin_commit = patch.object(frappe.local.db, "commit")  # cada paso confirma: aquí todo se deshace al acabar
		sin_commit.start()
		self.addCleanup(sin_commit.stop)
		self.tag = frappe.generate_hash(length=8)
		frappe.db.set_value("Property", self.property, {
			"property_name": "Hotel 85B", "city": "Punta del Este", "email": "reservas-85b@example.com", "phone": TELEFONO,
			"booking_language": "es", "google_reviews_url": GOOGLE})
		frappe.clear_document_cache("Property", self.property)
		frappe.local.outgoing_email_account = {}
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Gracias", "email_id": "gracias@example.com",
		                "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		self.vale = frappe.get_doc({"doctype": "Discount Voucher", "property": self.property, "voucher_code": "GRACIAS10",
		                            "discount_type": "Percent", "value": 10, "min_nights": 1}).insert(ignore_permissions=True)
		for key in (cmsg._LIVE, cmsg._OFF, cmsg._ERROR):
			frappe.cache.delete_value(key.format(connection=self.conn.name))
		frappe.db.delete(cmsg.DT, {"connection": self.conn.name})
		frappe.get_doc({"doctype": ac.SETTINGS, "property": self.property, "enabled": 1}).insert(ignore_permissions=True)
		self.addCleanup(frappe.conf.__setitem__, "booking_return_origins", frappe.conf.get("booking_return_origins"))
		frappe.conf["booking_return_origins"] = [WEB]
		self.enciende()

	def tearDown(self):
		frappe.local.outgoing_email_account = {}
		frappe.db.rollback()
		frappe.clear_document_cache("Property", self.property)
		super().tearDown()

	# --- ayudas ---

	def enciende(self, enabled=1, hace_h=72, **filas):
		out = gracias.guarda_ajustes(self.property, enabled, "GRACIAS10", SUGERENCIAS, json.dumps([
			{"channel": c, "via": filas.get(c, v[0]), "review_url": GOOGLE if c == gracias.DIRECTAS else
			 gracias.ENLACES.get(c, "")} for c, v in gracias.VIAS.items()]))
		if enabled:
			frappe.db.set_value(gracias.AJUSTES, self.property, "enabled_since", now_datetime() - timedelta(hours=hace_h))
		return out

	def huesped(self, mail=MAIL, **campos) -> str:
		return frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada", "email": mail,
		                       **campos}).insert(ignore_permissions=True).name

	def salida(self, hace_min=61, guest=None, ota=None, status="Checked Out", **campos) -> str:
		"""Una reserva con la salida hecha hace `hace_min` minutos; con `ota`, de esa plataforma y traída por Channex."""
		plataforma = {"source": "OTA", "channel": ota, "ota_ref": f"R-{frappe.generate_hash(length=6)}"} if ota else {
			"source": "Website"}
		res = frappe.get_doc({"doctype": "Reservation", "property": self.property, "room_type": self.room_type,
		                      "guest": guest or self.huesped(), "status": "Confirmed", "check_in_date": add_days(nowdate(), 10),
		                      "check_out_date": add_days(nowdate(), 12), "adults": 2, **plataforma, **campos}).insert(
			ignore_permissions=True).name
		frappe.db.set_value("Reservation", res, {
			"status": status, "actual_check_out": now_datetime() - timedelta(minutes=hace_min) if status == "Checked Out"
			else None}, update_modified=False)
		if ota:
			frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": f"rev-{res}", "connection": self.conn.name,
			                "booking_id": f"bk-{res}", "ota_name": ota, "status": "Acked",
			                "results": json.dumps([{"result": "booked", "reservation": res}])}).insert(ignore_permissions=True)
		return res

	def pasa(self, fake=None) -> list[str]:
		"""Una pasada del barrido. Los mensajes que salieron por el chat."""
		fake = fake or FakeChannex(f"th-{self.tag}-{frappe.generate_hash(length=4)}")
		with patch.object(channex, "_request", side_effect=fake):
			gracias.sweep()
		return [c[2]["message"]["message"] for c in fake.calls if c[0] == "POST"]

	def correos(self, *reservas) -> list:
		return frappe.get_all("Email Queue", filters={"reference_doctype": "Reservation", "reference_name": ["in", reservas],
		                                              "message_id": ["like", f"%{gracias.PREFIX}%"]},
		                      fields=["name", "message", "message_id"])

	def texto(self, fila) -> str:
		msg = email.message_from_string(fila.message, policy=policy.default)
		return f"{msg['Reply-To']}\n" + "\n".join(p.get_content() for p in msg.walk() if p.get_content_maintype() == "text")

	def como(self, res):
		return frappe.db.get_value("Reservation", res, gracias.HOW_FIELD)

	def motivo(self, res):
		return (gracias.estado(res) or {}).get("reason")

	# --- 1 a 4: una sola vez, y solo tras una salida que sigue hecha ---

	def test_dos_pasadas_y_una_salida_deshecha_y_vuelta_a_hacer_mandan_uno(self):
		res = self.salida()
		self.pasa()
		self.pasa()
		self.assertEqual(len(self.correos(res)), 1)
		self.assertEqual(self.como(res), "correo+cupon")
		frappe.db.set_value("Reservation", res, {"status": "Checked In", "actual_check_out": None})
		self.pasa()
		frappe.db.set_value("Reservation", res, {"status": "Checked Out",
		                                         "actual_check_out": now_datetime() - timedelta(minutes=61)})
		self.pasa()
		self.assertEqual(len(self.correos(res)), 1)

	def test_deshecha_antes_de_la_hora_o_entre_medias_no_manda(self):
		pronto, deshecha = self.salida(hace_min=50), self.salida(guest=self.huesped("otra-85b@example.com"))
		self.pasa()
		self.assertEqual(self.correos(pronto), [])
		frappe.db.delete("Email Queue", {"reference_name": deshecha})
		# la pasada la vio salida, y se deshace antes de que le toque
		frappe.db.set_value("Reservation", deshecha, {"status": "Checked In", "actual_check_out": None, gracias.SENT_FIELD: None,
		                                              gracias.HOW_FIELD: None})
		self.assertIsNone(gracias._una(self.property, deshecha))
		self.assertEqual(self.correos(deshecha), [])

	def test_el_que_no_salio_a_la_primera_no_se_reintenta_si_la_salida_se_deshizo(self):
		res = self.salida()
		self.pasa()
		fila = self.correos(res)[0].name
		frappe.db.set_value("Email Queue", fila, {"status": "Error", "retry": 3})
		cola.reintenta()
		self.assertEqual(frappe.db.get_value("Email Queue", fila, "status"), "Not Sent")
		frappe.db.set_value("Email Queue", fila, {"status": "Error", "retry": 3})
		frappe.db.set_value("Reservation", res, "status", "Checked In")
		cola.reintenta()
		self.assertEqual(frappe.db.get_value("Email Queue", fila, ["status", "retry"]), ("Error", cola.CALLADO))

	def test_apagado_o_salida_de_antes_de_encenderlo_no_manda(self):
		res = self.salida(hace_min=120)
		self.enciende(0)
		self.pasa()
		self.assertIsNone(gracias.estado(res))
		self.enciende(1, hace_h=1)
		self.pasa()
		self.assertEqual(self.correos(res), [])
		self.assertIsNone(gracias.estado(res))
		# nace apagado
		frappe.delete_doc(gracias.AJUSTES, self.property, force=True)
		self.assertEqual(gracias.ajustes(self.property)["enabled"], 0)
		self.pasa()
		self.assertEqual(self.correos(res), [])

	def test_tres_habitaciones_con_el_mismo_correo_uno_y_a_la_ultima(self):
		a, b = self.salida(), self.salida(hace_min=70, guest=self.huesped(MAIL.upper()))
		c = self.salida(status="Checked In")
		self.pasa()
		self.assertEqual(self.correos(a, b, c), [])
		self.assertEqual(self.motivo(a), "alojado")
		frappe.db.set_value("Reservation", c, {"status": "Checked Out",
		                                       "actual_check_out": now_datetime() - timedelta(minutes=61)})
		self.pasa()
		self.pasa()
		self.assertEqual(len(self.correos(a, b, c)), 1)
		self.assertEqual(sorted(str(self.como(r)).partition(":")[0] for r in (a, b, c)), ["correo+cupon", "repetida", "repetida"])

	# --- 5: a un huésped de plataforma, por su chat y sin nada del hotel ---

	def test_las_plataformas_van_por_su_chat_sin_cupon_ni_contacto(self):
		for idioma in ("es", "pt", "en"):
			for n, (ota, canal) in enumerate((("BookingCom", "Booking.com"), ("Expedia", "Expedia"), ("AirBNB", "Airbnb"))):
				with self.subTest(ota=ota, idioma=idioma):
					res = self.salida(ota=ota, guest=self.huesped(f"suyo-{n}-{idioma}-85b@example.com"))
					frappe.db.set_value("Reservation", res, {GUEST_EMAIL_FIELD: f"abc.1@{RELAY_DOMAINS[0]}",
					                                         confirmation.LANGUAGE_FIELD: idioma})
					enviados = self.pasa()
					self.assertEqual(len(enviados), 1)
					self.assertEqual(self.pasa(), [])
					self.assertEqual(self.correos(res), [])
					self.assertEqual(self.como(res), "chat")
					texto = enviados[0]
					self.assertIn(canal, texto)
					self.assertIn("Lucía", texto)
					for prohibido in ("GRACIAS10", "10", "@", "google", "whatsapp", "4248", "85b.example", "descuento",
					                  "desconto", "discount", "{", "}"):
						self.assertNotIn(prohibido, texto.lower() if prohibido.islower() else texto)
					enlaces = [p for p in texto.split() if p.startswith("http")]
					self.assertEqual(enlaces, [gracias.ENLACES[canal]])

	def test_88g_lo_que_sale_por_el_chat_de_expedia_va_sin_los_signos_que_estropea(self):
		"""Recepción (en un hilo que ya hay y abriendo uno) y el asistente: lo mismo que se manda es lo que se enseña. A
		Booking, tal cual."""
		token = f"0b0c1d2e-1111-4222-8333-777777777777.0.{'ab' * 16}"
		texto = (f"Pague aquí: {WEB}/es/reserva/pagar#t={token}\nReserve aquí: {WEB}/en/book?cupon=VERANO10&src=chat\n"
		         f"WhatsApp: {TELEFONO} & \"gracias\"")
		limpio = (f"Pague aquí: {get_url("/pagar/es")}#{token}\n"
		          f"Reserve aquí: {get_url("/reservar/en")}#cupon/VERANO10/src/chat/fin\n"
		          "WhatsApp: (598) 4248 0085 y “gracias”")
		web = patch.dict(frappe.conf, {"hr_payment_page_url": f"{WEB}/{{lang}}/reserva/pagar", "booking_return_origins": [WEB]})
		web.start()
		self.addCleanup(web.stop)
		for ota, sale in (("Expedia", limpio), ("BookingCom", texto)):
			with self.subTest(ota=ota):
				res = self.salida(ota=ota, status="Confirmed")
				mandados = []

				def channex_dice(conn, method, path, *, params=None, payload=None, tid=f"th-{self.tag}-{ota}", van=mandados):
					if method == "GET":
						return {"meta": {"page": 1, "limit": 100, "total": 0}, "data": []}
					van.append(payload["message"]["message"])
					return {"data": {"id": f"m{len(van)}", "attributes": {"message": van[-1], "sender": "property"},
					                 "relationships": {"message_thread": {"data": {"id": tid}}}}}

				with patch.object(channex, "_request", side_effect=channex_dice):
					guest_contact.start_ota(self.property, res, texto)  # abre el hilo
					hilo = f"hilo-{self.tag}-{ota}"
					frappe.get_doc({"doctype": cmsg.DT, "thread_id": hilo, "property": self.property, "provider": ota,
					                "connection": self.conn.name, "reservation": res, "message_count": 1,
					                "notified_count": 1, "last_sender": "guest"}).insert(ignore_permissions=True)
					out = cmsg.reply(self.property, hilo, texto)
					facts = ac._conversation(self.property, "ota", hilo)
					ac._deliver(facts, texto)
				self.assertEqual(out["text"], sale)
				self.assertEqual(ac._as_sent(facts, texto), sale)
				self.assertEqual(mandados, [sale] * 3)

	def test_la_ia_queda_en_pausa_y_un_mensaje_sin_contestar_espera(self):
		res = self.salida(ota="BookingCom")
		hilo = f"th-{self.tag}"
		frappe.get_doc({"doctype": cmsg.DT, "thread_id": hilo, "property": self.property, "connection": self.conn.name,
		                "provider": "BookingCom", "reservation": res, "message_count": 2, "notified_count": 2,
		                "last_sender": "guest"}).insert(ignore_permissions=True)
		self.assertEqual(self.pasa(), [])
		self.assertEqual(self.motivo(res), "sin_contestar")
		frappe.db.delete(cmsg.DT, {"name": hilo})
		self.assertEqual(len(self.pasa(FakeChannex(hilo))), 1)
		hasta = frappe.db.get_value(ac.DT, ac.row_name(self.property, "ota", hilo), "state_until")
		if hasta:  # con el índice vacío, start_ota deja la conversación para el primer barrido de Kamra
			self.assertGreater(get_datetime(hasta), now_datetime() + timedelta(days=gracias.IA_PAUSA_D - 1))

	def test_despegar_y_las_demas_nada_aunque_tengan_correo_y_la_fila_a_mano(self):
		with self.assertRaises(frappe.ValidationError):
			self.enciende(1, Despegar=gracias.CORREO)
		doc = frappe.get_doc(gracias.AJUSTES, self.property)
		fila = next(f for f in doc.channels if f.channel == gracias.DESPEGAR)
		frappe.db.set_value("UY Thanks Channel", fila.name, "via", gracias.CORREO)
		if not frappe.db.exists("Travel Agent", "Despegar"):
			frappe.get_doc({"doctype": "Travel Agent", "agent_name": "Despegar", "agent_type": "OTA"}).insert(
				ignore_permissions=True)
		frappe.db.set_value("Travel Agent", "Despegar", "agent_type", "OTA")
		reservas = [self.salida(ota="Despegar.com.uy"), self.salida(ota="Agoda", guest=self.huesped("agoda-85b@example.com")),
		            self.salida(guest=self.huesped("agencia-85b@example.com"), travel_agent="Despegar")]
		self.assertEqual(self.pasa(), [])
		self.assertEqual(self.correos(*reservas), [])
		for res in reservas:
			self.assertEqual(self.motivo(res), "no_enviar")

	# --- 6 y 7: a quién no, y el cupón que no vale ---

	def test_sin_un_correo_suyo_no_sale(self):
		casos = {self.salida(guest=self.huesped(f"abc.1@{RELAY_DOMAINS[0]}")): "sin_correo",
		         self.salida(guest=self.huesped(f"x@m.{RELAY_DOMAINS[3]}")): "sin_correo",
		         self.salida(guest=self.huesped("")): "sin_correo",
		         self.salida(guest=self.huesped("reservas-85b@example.com")): "sin_correo"}
		self.assertEqual(self.pasa(), [])
		self.assertEqual(self.correos(*casos), [])
		self.assertEqual({r: self.motivo(r) for r in casos}, casos)

	def test_el_de_una_directa_lleva_la_resena_en_su_idioma_y_el_cupon_solo_si_vale(self):
		res = self.salida()
		frappe.db.set_value("Reservation", res, confirmation.LANGUAGE_FIELD, "pt")
		self.pasa()
		texto = self.texto(self.correos(res)[0])
		self.assertTrue(texto.startswith(SUGERENCIAS))
		for dice in (f"{GOOGLE}&hl=pt", f"{WEB}/pt/reservar?cupon=GRACIAS10", "GRACIAS10"):
			self.assertIn(dice, texto)
		frappe.db.set_value("Discount Voucher", self.vale.name, "disabled", 1)
		otra = self.salida(guest=self.huesped("otra-85b@example.com"))
		self.pasa()
		texto = self.texto(self.correos(otra)[0])
		self.assertEqual(self.como(otra), "correo")
		self.assertNotIn("GRACIAS10", texto)
		self.assertNotIn("10", texto.replace("4248 0085", "").split("google.com")[0].partition("Lucía")[2])
		self.assertFalse(gracias.ajustes(self.property)["voucher_ok"])

	# --- 8: el chat que falla ---

	def test_un_chat_que_falla_no_se_repite_y_se_ve(self):
		res = self.salida(ota="AirBNB")
		llamadas = []

		def cae(conn, method, path, *, params=None, payload=None):
			if method == "GET":
				return {"meta": {"page": 1, "limit": 100, "total": 0}, "data": []}
			llamadas.append(path)
			raise channex.ChannexError(500, "Internal Server Error")

		with patch.object(frappe.local.db, "rollback"), \
				patch.object(gracias, "_apunta", wraps=gracias._apunta) as apunta:
			# aquí el commit no es de verdad: sin deshacer lo marcado
			self.pasa(cae_con_calls(cae))
		self.assertEqual(len(llamadas), 1)
		# el fallo es el 500 de Channex, que Kamra dice con sus palabras; no uno de esta prueba
		fallo = apunta.call_args.args[1]
		self.assertIsInstance(fallo, frappe.ValidationError)
		self.assertEqual(getattr(fallo.__context__, "status", None), 500)
		self.assertEqual(self.pasa(), [])
		self.assertEqual(self.como(res), gracias.FALLO_CHAT)
		self.assertEqual(self.motivo(res), "fallo_chat")

	def test_la_prueba_va_apagada_y_no_marca_ninguna_reserva(self):
		self.enciende(0)
		res = self.salida()
		for canal in (gracias.DIRECTAS, gracias.AIRBNB):
			gracias.prueba(self.property, canal, "es", "yo-85b@example.com")
		filas = frappe.get_all("Email Queue Recipient", filters={"recipient": "yo-85b@example.com"}, pluck="parent")
		self.assertEqual(len(filas), 2)
		self.assertIsNone(frappe.db.get_value("Reservation", res, gracias.SENT_FIELD))


class cae_con_calls:
	"""Un Channex de mentira hecho de una función, con el `calls` que lee `pasa`."""

	def __init__(self, fn):
		self.fn, self.calls = fn, []

	def __call__(self, *args, **kwargs):
		return self.fn(*args, **kwargs)
