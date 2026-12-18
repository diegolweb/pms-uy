"""HR-419: «Enviar por correo» del enlace de pago (el fundador, 04-12: «2 sí, el botón»).

El botón del panel «Pago de la reserva» y del folio llama a `kamra.api.email_payment_link`, que hooks.py cambia por
kamra_uy.notifications.enlace: UN correo al huésped de la reserva con ESE enlace, leído del folio por su `link_id`
(nunca la URL ni el importe que mande el navegador), en el idioma de la reserva. Sin correo, de otra reserva o ya
pagado: un error claro y nada en la cola.

Las pruebas llaman como la petición del panel (/api/method, con el override de hooks.py). El enlace se deja en el folio
como lo deja `kamra.payments.create_payment_link` (payment_link_id, _url, _amount) y core se simula en
`mercadopago.link_card`. Lo corre `bench run-tests --module kamra_uy.tests.test_enlace_por_correo`.
"""

import email
from email import policy
from unittest.mock import patch

import frappe
from kamra.folio import open_folio
from kamra.tests.audit_fixtures import d, make_guest, make_reservation

from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.payments import mercadopago
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase

GUEST_MAIL = "huesped-hr419-ut@example.com"
CMD = "kamra.api.email_payment_link"


class TestEnlacePorCorreo(CobrosCase):
	def setUp(self):
		super().setUp()
		self.outbox()
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		self.dia = 60
		self.core = patch.object(mercadopago, "link_card", return_value={"status": "pending"})
		self.link_card = self.core.start()
		self.addCleanup(self.core.stop)

	# --- ayudas ---

	def reserva(self, mail=GUEST_MAIL, idioma="pt"):
		guest = make_guest("UT Huésped 419", email=mail) if mail else make_guest("UT Sin correo 419")
		self.dia += 4
		res = make_reservation(PROP, self.rt, d(self.dia), d(self.dia + 3), status="Pending Payment", guest=guest,
		                       source="Manual")
		frappe.db.set_value("Reservation", res.name, confirmation.LANGUAGE_FIELD, idioma, update_modified=False)
		return res

	def enlace(self, res, link_id: str, amount: float = 585.0) -> tuple[str, str]:
		"""El enlace en el folio de la reserva, como lo deja create_payment_link: (folio, url)."""
		folio = open_folio(res)
		url = f"https://hotelrooseveltpunta.com/pt/reserva/pagar#t={link_id}"
		frappe.db.set_value("Folio", folio, {"payment_link_id": link_id, "payment_link_url": url,
		                                     "payment_link_amount": amount}, update_modified=False)
		return folio, url

	def http(self, **form):
		"""La petición POST del panel a /api/method/kamra.api.email_payment_link (la de su `call`)."""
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
			# HR-425: el de una plataforma no tiene parte HTML («html» None) y su texto es «texto»
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]),
			            "html": partes.get("text/html"), "tipos": [p.get_content_type() for p in msg.walk()],
			            "texto": (partes.get("text/plain") or "").replace("\r\n", "\n")})
		return out

	# --- con correo ---

	def test_mandarlo_por_correo_arranca_las_24_horas_y_el_correo_dice_hasta_cuando(self):
		# HR-456 (D-HR-122): el plazo cuenta desde que se manda, también el de la reserva que espera ese pago
		from frappe.utils import get_datetime, now_datetime
		from kamra.payments import RECORD

		res = self.reserva(idioma="es")
		folio, url = self.enlace(res, "ut456-link-a")
		frappe.get_doc({"doctype": RECORD, "link_id": "ut456-link-a", "folio": folio, "reservation": res.name,
		                "property": PROP, "amount": 585, "currency": "USD", "url": url, "state": "Open",
		                "expires_at": frappe.utils.add_to_date(now_datetime(), hours=24)}).insert(ignore_permissions=True)
		self.assertIsNone(frappe.db.get_value("Reservation", res.name, "hold_expires_on"))
		antes = len(self.correos(res.name))
		self.http(link_id="ut456-link-a", reservation=res.name)
		vence = get_datetime(frappe.db.get_value("Reservation", res.name, "hold_expires_on"))
		self.assertAlmostEqual((vence - now_datetime()).total_seconds() / 3600, 24, delta=0.1)
		html = self.correos(res.name)[antes:][0]["html"]
		self.assertIn(f"a las {get_datetime(frappe.db.get_value(RECORD, {'link_id': 'ut456-link-a'}, 'expires_at')):%H:%M}.", html)
		self.assertIn(texts.ENLACE["es"]["sin_pagar"], html)

	def test_con_correo_sale_un_correo_en_pt_con_la_url_y_el_importe_del_registro(self):
		res = self.reserva()
		folio, url = self.enlace(res, "ut419-link-a")
		antes = len(self.correos(res.name))
		# lo que mande el navegador además del link_id (una URL, un importe) no cuenta
		out = self.http(link_id="ut419-link-a", reservation=res.name, url="https://otra.example.com/pagar", amount=1)
		self.assertEqual(out, {"sent_to": GUEST_MAIL, "link_id": "ut419-link-a"})
		nuevos = self.correos(res.name)[antes:]
		self.assertEqual(len(nuevos), 1)
		mail = nuevos[0]
		self.assertEqual(mail["to"], [GUEST_MAIL])
		e = texts.ENLACE["pt"]
		self.assertEqual(mail["subject"], e["asunto"].format(hotel=frappe.db.get_value("Property", PROP,
		                                                                             "property_name") or PROP))
		self.assertIn("text/html", mail["tipos"])  # HR-425: la de recepción (no de plataforma), en HTML como antes
		self.assertIn(url, mail["html"])
		self.assertIn("US$ 585", mail["html"])
		self.assertIn(e["boton"], mail["html"])
		self.assertIn(e["a_pagar"], mail["html"])
		self.assertNotIn("otra.example.com", mail["html"])
		self.assertNotIn(folio, mail["html"])  # ni el folio ni el modo de pago: solo lo de la reserva
		self.link_card.assert_called_once()
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "email_payment_link",
		                                                      "reference_doctype": "Folio", "reference_name": folio}))

	def test_al_huesped_de_una_plataforma_le_sale_en_texto_con_la_url_entera(self):
		"""HR-425: el de una reserva de Booking le llega por la mensajería de la plataforma: una sola parte text/plain."""
		res = self.reserva(idioma="es")
		frappe.db.set_value("Reservation", res.name, {"source": "OTA", "channel": "Booking.com",
		                                              "ota_ref": "UT-425-ENLACE", "status": "Confirmed"},
		                    update_modified=False)
		self.assertTrue(confirmation.de_plataforma(frappe.get_doc("Reservation", res.name)))
		_, url = self.enlace(res, "ut425-link-a", amount=1260)
		antes = len(self.correos(res.name))
		self.assertEqual(self.http(link_id="ut425-link-a", reservation=res.name)["sent_to"], GUEST_MAIL)
		(mail,) = self.correos(res.name)[antes:]
		self.assertEqual(mail["tipos"], ["text/plain"])
		self.assertIsNone(mail["html"])
		texto, t, e = mail["texto"], texts.TEXTOS["es"], texts.ENLACE["es"]
		self.assertNotIn("<", texto)
		self.assertNotIn("&amp;", texto)
		self.assertNotIn(mail["subject"], texto)  # el asunto, solo como asunto
		lineas = texto.splitlines()
		for linea in (f"{t['referencia']}: {res.name}", f"{t['llegada']}: {formato.fecha_corta(res.check_in_date, 'es')}",
		              f"{t['salida']}: {formato.fecha_corta(res.check_out_date, 'es')}", f"{e['a_pagar']}: US$ 1.260"):
			self.assertIn(linea, lineas)  # un dato por línea
		self.assertIn(f"\n\n{e['boton']}:\n\n{url}\n\n", texto)  # HR-528: la página de pago, entera y sola en su línea
		# en texto no hay botón: ni «Si el botón no funciona…» ni la URL repetida
		self.assertNotIn(e["enlace"], texto)
		self.assertEqual(texto.count(url), 1)
		self.assertNotIn("\n\n\n", texto)

	# --- sin correo, de otra reserva, ya pagado: nada en la cola ---

	def test_sin_correo_da_un_error_claro_y_no_encola_nada(self):
		res = self.reserva(mail=None)
		self.enlace(res, "ut419-link-b")
		antes = len(self.correos(res.name))
		with self.assertRaisesRegex(frappe.ValidationError, "The guest has no email address"):
			self.http(link_id="ut419-link-b", reservation=res.name)
		self.assertEqual(len(self.correos(res.name)), antes)

	def test_el_enlace_de_otra_reserva_se_rechaza_y_no_encola_nada(self):
		res, otra = self.reserva(), self.reserva()
		self.enlace(res, "ut419-link-c")
		self.enlace(otra, "ut419-link-d")
		antes = len(self.correos(res.name)) + len(self.correos(otra.name))
		with self.assertRaisesRegex(frappe.ValidationError, "not this booking's current link"):
			self.http(link_id="ut419-link-d", reservation=res.name)
		self.assertEqual(len(self.correos(res.name)) + len(self.correos(otra.name)), antes)

	def test_un_enlace_ya_pagado_se_rechaza_y_no_encola_nada(self):
		res = self.reserva()
		self.enlace(res, "ut419-link-e")
		antes = len(self.correos(res.name))
		self.link_card.return_value = {"status": "paid"}
		with self.assertRaisesRegex(frappe.ValidationError, "already been paid"):
			self.http(link_id="ut419-link-e", reservation=res.name)
		self.assertEqual(len(self.correos(res.name)), antes)
