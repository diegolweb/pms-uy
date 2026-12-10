"""HR-476: «Reenviar confirmación de pago» (la dirección, 10-12: «Solamente se activa cuando el pago está completo al
100 %»).

Solo lo que cuesta dinero o datos (pruebas proporcionales): con saldo pendiente no sale ningún correo, y pagada entera sale
UNO, el «pago» del último cobro del huésped (no el de la seña), al correo del huésped de la reserva, sin tocar la huella
de la confirmación. El envío se pide como lo pide el panel (/api/method, con el override de hooks.py).
Lo corre `bench run-tests --module kamra_uy.tests.test_reenvio_pago_hr476`.
"""

import email
from email import policy
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, nowdate
from kamra import api, payment_receipt
from kamra.folio import open_folio
from kamra.guest_email import of_booking

# el módulo, no su clase: con la clase aquí, el cargador de pruebas correría también las suyas
from kamra.tests import test_channel_payments_flow as cobros
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	make_guest,
	make_property,
	make_reservation,
	make_room_type,
)

from kamra_uy.notifications import confirmation, texts

PROP = cobros.PROP
CMD = "kamra.payment_receipt.email_payment_receipt"
GUEST_MAIL = "huesped-hr476-ut@example.com"


class TestReenvioPagoHR476(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, email="reservas-ut476@example.com", phone="+598 4248 0476")
		self.rt = make_room_type(PROP, "H476", base_price=1000)
		frappe.local.outgoing_email_account = {}
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Reenvio", "email_id": "reenvio@example.com",
		                "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		# los nombres de las reservas se repiten de una corrida a otra (todo se deshace): ni el tope ni el doble clic
		# de una corrida anterior cuentan aquí
		for prefijo in ("rl:kamra.payment_receipt", "rl:kamra_uy.notifications.reenvio", "kamra_uy:reenvio_pago:"):
			frappe.cache.delete_keys(prefijo)

	def tearDown(self):
		frappe.local.outgoing_email_account = {}
		super().tearDown()

	# --- ayudas ---

	def con_sena(self):
		"""Una reserva propia confirmada con una seña de 300 (pago parcial)."""
		guest = make_guest("UT Huésped 476", email=GUEST_MAIL, phone="+598 99 476 476")
		hoy = getdate(nowdate())
		res = make_reservation(PROP, self.rt, str(add_days(hoy, 20)), str(add_days(hoy, 23)), status="Confirmed",
		                       guest=guest, source="Manual")
		frappe.db.set_value("Reservation", res.name, confirmation.LANGUAGE_FIELD, "es", update_modified=False)
		res = frappe.get_doc("Reservation", res.name)
		self.folio = open_folio(res)
		api.add_folio_payment(self.folio, "Cash", 300, reference="UT HR476 seña")
		return res

	def http(self, **form):
		"""La petición POST del panel a /api/method/kamra.payment_receipt.email_payment_receipt (la de su `call`)."""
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
		for name in frappe.get_all("Email Queue", {"reference_name": reservation}, pluck="name", order_by="creation asc"):
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			partes = {p.get_content_type(): p.get_content() for p in msg.walk() if not p.is_multipart()}
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]),
			            "doctype": doc.reference_doctype, "html": partes.get("text/html") or ""})
		return out

	def frase(self, fila: str, res) -> str:
		"""La entrada del correo «pago» con el importe de la línea `fila`, como queda en el correo encolado."""
		moneda = confirmation._datos(res, confirmation._property(res), "es")["moneda"]
		importe = confirmation._importe_del_pago(fila, moneda, "es")
		texto = texts.PAGO["es"]["intro_pago"].format(importe=importe)
		return confirmation._con_importes(texto).replace("&nbsp;", "\xa0")

	def pagar_el_resto(self, res) -> str:
		"""Registra lo que falta y devuelve el nombre de esa línea (la última)."""
		resto = api._stay_balance(res.name)["due"]
		self.assertGreater(resto, 300)
		api.add_folio_payment(self.folio, "Card", resto, reference="UT HR476 resto")
		return frappe.get_all("Folio Payment", {"parent": self.folio, "reference": "UT HR476 resto"}, pluck="name")[0]

	# --- las pruebas ---

	def test_1_solo_pagada_entera(self):
		res = self.con_sena()
		antes = frappe.db.count("Email Queue", {"reference_name": res.name})
		r = payment_receipt.payment_receipt_recipient(res.name)
		self.assertTrue(r["reason"])
		self.assertIsNone(r["email"])
		with self.assertRaises(frappe.ValidationError):
			self.http(reservation=res.name)
		self.assertEqual(frappe.db.count("Email Queue", {"reference_name": res.name}), antes)

		self.pagar_el_resto(res)
		r = payment_receipt.payment_receipt_recipient(res.name)
		self.assertIsNone(r["reason"])
		self.assertEqual(r["email"], of_booking(frappe.get_doc("Reservation", res.name)))

	def test_2_reenvia_el_pago_del_ultimo_cobro(self):
		res = self.con_sena()
		sena = frappe.get_all("Folio Payment", {"parent": self.folio, "reference": "UT HR476 seña"}, pluck="name")[0]
		ultima = self.pagar_el_resto(res)
		res = frappe.get_doc("Reservation", res.name)
		huella = frappe.db.get_value("Reservation", res.name, [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD])
		antes = self.correos(res.name)

		self.assertEqual(self.http(reservation=res.name)["sent_to"], of_booking(res))

		mails = self.correos(res.name)
		self.assertEqual(len(mails), len(antes) + 1)
		mail = mails[-1]
		self.assertEqual(mail["to"], [of_booking(res)])
		self.assertEqual(mail["doctype"], "Reservation")
		self.assertEqual(mail["subject"], confirmation.compose_pago(res, ultima)["subject"])
		self.assertIn(self.frase(ultima, res), mail["html"])
		self.assertNotIn(self.frase(sena, res), mail["html"])
		self.assertEqual(
			frappe.db.get_value("Reservation", res.name, [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD]), huella)
