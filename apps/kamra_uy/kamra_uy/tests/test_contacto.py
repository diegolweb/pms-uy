"""HR-430: el correo con que recepción inicia una conversación con el huésped (el fundador, 07-12: «Si, a reservas@»).

El cuadro «Iniciar conversación» del panel llama a `kamra.guest_contact.start_email`, que hooks.py cambia por
kamra_uy.notifications.contacto: UN correo al huésped de ESA reserva (su correo, leído del servidor), en el idioma de la
reserva (una reserva en pt da el asunto en pt). Sin correo, un error y nada en la cola.

La prueba llama como la petición del panel (/api/method, con el override de hooks.py). Lo corre
`bench run-tests --module kamra_uy.tests.test_contacto`.
"""

import email
from email import policy
from unittest.mock import patch

import frappe
from kamra.tests.audit_fixtures import d, make_guest, make_reservation

from kamra_uy.notifications import confirmation, texts
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase

GUEST_MAIL = "huesped-hr430-ut@example.com"
OTHER_MAIL = "otro-hr430-ut@example.com"
CMD = "kamra.guest_contact.start_email"


class TestContacto(CobrosCase):
	def setUp(self):
		super().setUp()
		self.outbox()
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)

	def http(self, **form):
		"""La petición POST del panel a /api/method/kamra.guest_contact.start_email (la de su `call`)."""
		from frappe.handler import execute_cmd
		from frappe.utils import get_url
		from werkzeug.test import EnvironBuilder

		request = EnvironBuilder(method="POST", base_url=get_url(), path=f"/api/method/{CMD}",
		                         environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_request()
		frappe.local.form_dict = frappe._dict({"cmd": CMD, **form})
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "request_ip", "127.0.0.1", create=True)):
			return execute_cmd(CMD)

	def reserva(self, guest: str, idioma: str):
		res = make_reservation(PROP, self.rt, d(40), d(43), status="Confirmed", guest=guest, source="Manual")
		frappe.db.set_value("Reservation", res.name, confirmation.LANGUAGE_FIELD, idioma, update_modified=False)
		return res

	def correos(self, reservation: str) -> list[dict]:
		out = []
		for name in frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": reservation},
		                           pluck="name", order_by="creation asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			partes = {p.get_content_type(): p.get_content() for p in msg.walk() if not p.is_multipart()}
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]),
			            "html": partes.get("text/html") or ""})
		return out

	def test_va_al_huesped_de_esa_reserva_en_su_idioma_y_sin_correo_no_sale_nada(self):
		make_guest("UT Otro 430", email=OTHER_MAIL)  # otro huésped con correo: nunca el de esta reserva
		res = self.reserva(make_guest("UT Lucía", email=GUEST_MAIL), "pt")
		antes = len(self.correos(res.name))  # la confirmación de la reserva, si salió
		# un correo que mande el navegador no cuenta: el destinatario se lee del huésped de la reserva
		out = self.http(property=PROP, reservation=res.name, text="Olá!\n\nO quarto já está pronto.",
		                email=OTHER_MAIL)
		self.assertEqual(out, {"sent_to": GUEST_MAIL})
		(mail,) = self.correos(res.name)[antes:]
		self.assertEqual(mail["to"], [GUEST_MAIL])
		hotel = frappe.db.get_value("Property", PROP, "property_name") or PROP
		self.assertEqual(mail["subject"], texts.CONTACTO["pt"]["asunto"].format(hotel=hotel, ref=res.name))
		self.assertIn("O quarto já está pronto.", mail["html"])
		self.assertIn("Olá UT Lucía,", mail["html"])

		sin = self.reserva(make_guest("UT Sin correo 430"), "es")
		antes = frappe.db.count("Email Queue")
		with self.assertRaises(frappe.ValidationError):
			self.http(property=PROP, reservation=sin.name, text="Hola")
		self.assertEqual(frappe.db.count("Email Queue"), antes)
