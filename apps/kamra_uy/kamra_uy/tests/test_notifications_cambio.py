"""Las gestiones de la IA al titular (HR-400): el enlace para confirmar un cambio y el aviso de cambio aplicado.

Las gestiones salen como las saca el conserje: `propose_change` y `send` de Kamra; Kamra llama, tras su commit, a los
ganchos que declara hooks.py (aquí el commit no ocurre: el gancho corre en el acto). WhatsApp y Meta son dobles:
ninguna prueba sale a la red.

Lo corre `bench run-tests --module kamra_uy.tests.test_notifications_cambio`.
"""

import email
import json
import re
from datetime import timedelta
from email import policy
from functools import partial
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime, nowdate
from kamra import assistant_changes as changes
from kamra import assistant_conversations as ac
from kamra import public_api, whatsapp
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

from kamra_uy.notifications import cambio, formato, texts

PROP = "UT Cambio Titular"
NUMBER = "59899000400"  # como lo guarda Meta
E164 = "+" + NUMBER
OTHER_NUMBER = "+59899000401"
EMAIL = "titular-cambio-ut@example.com"
HOTEL_MAIL = "hotel-cambio-ut@example.com"
HOTEL_PHONE = "+000 0000 0400"
PAGE = "https://hotel.example/{lang}/reserva/cambio"


class TestCambio(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		# la cuenta saliente que encontró sendmail vive en frappe.local todo `run-tests`: sin vaciarla saldría la de otro test
		frappe.local.outgoing_email_account = {}
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Cambio", "email_id": "cambio@example.com",
		                "enable_outgoing": 1, "default_outgoing": 1, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		make_property(PROP, country="India", free_cancel_days=5, cancellation_fee="First Night", currency="USD",
		              email=HOTEL_MAIL, phone=HOTEL_PHONE, booking_language="")
		code = frappe.generate_hash(length=6).upper()
		rt = make_room_type(PROP, "K" + code, base_price=1000, adults_capacity=2)
		room = make_room(PROP, rt, "K" + code)
		for dt in (ac.SETTINGS, "Payment Gateway Settings"):
			for name in frappe.get_all(dt, {"property": PROP}, pluck="name"):
				frappe.delete_doc(dt, name, ignore_permissions=True, force=True)
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay",
		                "enabled": 1, "test_mode": 1}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": ac.SETTINGS, "property": PROP, "enabled": 1, "mode_whatsapp": "Auto",
		                "changes_arrival": "Auto", "changes_dates": "Auto", "changes_cancel": "Auto",
		                "change_min_days": 5, "change_link_whatsapp": 1}).insert(ignore_permissions=True)
		self.graph: list[dict] = []
		self.meta_ok = True
		for target, attr, spec in (
			(ac, "_after_commit", {"side_effect": lambda fn: fn()}),
			(ac, "_deliver", {"return_value": ("WAMSG-UT400", now_datetime())}),
			(whatsapp, "_conn", {"return_value": frappe._dict(name=None, phone_number="59800000400")}),
			(whatsapp, "_post_graph", {"side_effect": self._graph}),
		):
			self._stack.enter_context(patch.object(target, attr, **spec))
		self._stack.enter_context(patch.dict(frappe.conf, {"kamra_change_page_url": PAGE}))
		frappe.get_doc({"doctype": "WhatsApp Message", "property": PROP, "direction": "Inbound",
		                "status": "Received", "message_type": "Text", "from_number": NUMBER}).insert(
			ignore_permissions=True)
		self.guest = make_guest("Lucía", last_name="Inventada", phone=E164, email=EMAIL)
		self.ci, self.co = add_days(nowdate(), 20), add_days(nowdate(), 23)
		res = make_reservation(PROP, rt, self.ci, self.co, guest=self.guest, room=room, source="Website",
		                       uy_booking_language="pt")
		self.res = res.name
		frappe.db.set_value("Reservation", self.res, "advance_paid", res.amount_after_tax)
		# la confirmación que salió a ese correo: lo que pide holder_email
		self.confirmation = frappe.get_doc({
			"doctype": "Email Queue", "reference_doctype": "Reservation", "reference_name": self.res,
			"sender": HOTEL_MAIL, "message": "Confirmada", "status": "Sent",
			"recipients": [{"recipient": EMAIL}]}).insert(ignore_permissions=True).name
		self.started = now_datetime() - timedelta(seconds=1)
		self.earlier_logs = set(frappe.get_all("Error Log", filters={"creation": [">=", self.started]}, pluck="name"))

	# --- ayudas ---

	def _graph(self, conn, payload):
		self.graph.append(payload)
		return (True, f"wamid.UT400.{len(self.graph)}") if self.meta_ok else (False, "Meta no lo aceptó (UT)")

	def propose(self, kind, **payload) -> str:
		out = changes.propose_change(PROP, "whatsapp", E164, kind, json.dumps(payload))
		self.assertEqual(out["state"], "proposed", out)
		return out["request"]

	def send(self, request) -> dict:
		return ac.send(PROP, "whatsapp", E164, "Listo, te mandamos el enlace.",
		               idempotency_key=frappe.generate_hash(length=8), change_request=request)

	def dates(self) -> dict:
		return {"check_in": add_days(self.ci, 1), "check_out": add_days(self.co, 1)}

	def body(self, request, kind="dates", **over) -> dict:
		return {"property": PROP, "request": request, "reservation": self.res, "kind": kind,
		        "url": changes.page_url("t" * 43), "channel": "whatsapp", "conversation": E164,
		        "whatsapp": kind == "dates", **over}

	def mails(self) -> list[dict]:
		rows = frappe.get_all("Email Queue", {"reference_doctype": "Reservation", "reference_name": self.res,
		                                      "name": ["!=", self.confirmation]}, pluck="name", order_by="creation asc")
		out = []
		for name in rows:
			doc = frappe.get_doc("Email Queue", name)
			msg = email.message_from_string(doc.message, policy=policy.default)
			html = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/html")
			text = next((p.get_content() for p in msg.walk() if p.get_content_type() == "text/plain"), "")
			out.append({"to": [r.recipient for r in doc.recipients], "subject": str(msg["Subject"]), "html": html,
			            "text": text, "reply_to": str(msg["Reply-To"] or "")})
		return out

	def subject(self, key, idioma="pt") -> str:
		return texts.CAMBIO[idioma][key].format(hotel=PROP)

	def error_logs(self) -> list:
		rows = frappe.get_all("Error Log", filters={"creation": [">=", self.started]},
		                      fields=["name", "method", "error"])
		return [r for r in rows if r.name not in self.earlier_logs]

	def bells(self) -> list[str]:
		return frappe.get_all("Kamra Notification", filters={"property": PROP, "creation": [">=", self.started]},
		                      pluck="subject")

	def sent_whatsapp(self) -> list:
		return frappe.get_all("WhatsApp Message", filters={"property": PROP, "direction": "Outbound"},
		                      fields=["to_number", "content", "status"])

	# --- el enlace ---

	def test_the_link_goes_to_the_confirmation_email_and_that_whatsapp_in_the_booking_language(self):
		for hook, path in ((changes.LINK_HOOK, "on_change_link"), (changes.APPLIED_HOOK, "on_change_applied")):
			self.assertIn(f"kamra_uy.notifications.cambio.{path}", frappe.get_hooks(hook))
		request = self.propose("dates", **self.dates())
		self.assertEqual(self.send(request)["change"], {"state": "awaiting_holder"})
		# WhatsApp: a esa conversación, con el enlace en pt (el idioma de la reserva)
		self.assertEqual(len(self.graph), 1)
		self.assertEqual(self.graph[0]["to"], NUMBER)
		url = _url(self.graph[0]["text"]["body"])
		self.assertTrue(url.startswith("https://hotel.example/pt/reserva/cambio#t="), url)
		token = url.split("#t=", 1)[1]
		self.assertEqual(changes.by_token(token)[0].name, request)
		# el correo: solo al de la confirmación, el enlace solo en el botón
		[mail] = self.mails()
		self.assertEqual((mail["to"], mail["subject"]), ([EMAIL], self.subject("asunto_enlace_dates")))
		self.assertEqual(mail["reply_to"], HOTEL_MAIL)
		self.assertEqual(mail["html"].count(token), 1)
		self.assertIn(f'href="{url}"', mail["html"])
		self.assertLessEqual(mail["text"].count(token), 1)
		for key in ("titulo_enlace_dates", "fechas_nuevas", "boton_enlace", "vigencia", "no_lo_pediste"):
			self.assertIn(texts.CAMBIO["pt"][key], mail["html"])
		self.assertIn(formato.fecha_corta(self.dates()["check_in"], "pt"), mail["html"])
		# lo que queda en la conversación (lo que leen recepción y la IA) no lleva el enlace
		[row] = self.sent_whatsapp()
		self.assertEqual(row.content, texts.CAMBIO["pt"]["whatsapp_dates"].format(referencia=self.res,
		                                                                         enlace=cambio.OCULTO))
		self.assertNotIn(token, json.dumps(self.error_logs(), default=str))

	def test_cancelling_goes_only_by_email_and_never_to_another_number(self):
		self.send(self.propose("cancel"))
		self.assertEqual([m["subject"] for m in self.mails()], [self.subject("asunto_enlace_cancel")])
		self.assertEqual(self.graph, [])
		# aunque se pidiera WhatsApp para cancelar, o para fechas a un número que no es el de la reserva: nada
		request = self.propose("dates", **self.dates())
		cambio.on_change_link(self.body(request, kind="cancel", whatsapp=True))
		cambio.on_change_link(self.body(request, conversation=OTHER_NUMBER))
		self.assertEqual(self.graph, [])
		self.assertEqual(len(self.mails()), 3)
		self.assertTrue(all(m["to"] == [EMAIL] for m in self.mails()))

	def test_without_the_confirmation_email_nothing_goes_and_the_desk_bell_rings(self):
		request = self.propose("dates", **self.dates())
		frappe.db.set_value("Guest", self.guest, "email", "otro-correo-ut@example.com")  # no es al que salió
		cambio.on_change_link(self.body(request))
		self.assertEqual((self.mails(), self.graph, self.sent_whatsapp()), ([], [], []))
		self.assertIn(cambio.BELL_SIN_CORREO.format(self.res), self.bells())

	def test_a_failed_send_undoes_only_the_send_and_logs_neither_the_link_nor_the_email(self):
		request = self.propose("dates", **self.dates())
		self.meta_ok = False

		def refused(**kw):
			raise RuntimeError(f"{kw['recipients']} {kw['message']}")  # un error que llevara el correo y el enlace

		with patch.object(frappe, "sendmail", side_effect=refused):
			self.assertEqual(self.send(request)["change"], {"state": "awaiting_holder"})
		self.assertEqual(frappe.db.get_value(changes.DT, request, "state"), "awaiting_holder")
		self.assertEqual(self.mails(), [])
		logs = self.error_logs()
		self.assertEqual({r.method for r in logs}, {cambio.LINK_LOG_TITLE, cambio.WHATSAPP_LOG_TITLE})
		url = _url(self.graph[0]["text"]["body"])
		seen = json.dumps(logs, default=str) + json.dumps(self.sent_whatsapp(), default=str)
		for secret in (url.split("#t=", 1)[1], "#t=", EMAIL):
			self.assertNotIn(secret, seen)
		self.assertIn(cambio.BELL_NO_SALIO.format(self.res), self.bells())

	def test_an_unexpected_error_after_queueing_undoes_the_mail_and_rings_the_bell(self):
		request = self.propose("dates", **self.dates())
		with patch.object(cambio, "_whatsapp_allowed", side_effect=RuntimeError("imprevisto")):
			cambio.on_change_link(self.body(request))
		# el correo ya encolado se deshizo: la campana «no salió» dice la verdad
		self.assertEqual((self.mails(), self.graph), ([], []))
		self.assertIn(cambio.BELL_NO_SALIO.format(self.res), self.bells())
		self.assertEqual([(r.method, r.error) for r in self.error_logs()], [(cambio.LINK_LOG_TITLE, "RuntimeError")])

	def test_hr514_un_choque_no_pierde_el_enlace_ni_manda_el_whatsapp_dos_veces(self):
		"""La base deshace la transacción entera, con sus puntos de vuelta: una vez al encolar el correo; otra, con el
		WhatsApp ya en la calle."""
		deshace, encola, oculta = frappe.db.rollback, frappe.sendmail, cambio._hide
		request, waiting = self.propose("dates", **self.dates()), lambda: None

		for donde in ("correo", "whatsapp"):
			with self.subTest(donde=donde):
				self.graph.clear()
				antes, choques = len(self.mails()), []
				en_la_conversacion = {"reservation": self.res, "direction": "Outbound", "status": "Sent"}
				anotados = frappe.db.count("WhatsApp Message", en_la_conversacion)

				def choca(*args, _de_verdad, choques=choques, **kwargs):
					if not choques:
						choques.append(1)
						deshace(save_point="ut_hr514")
						raise frappe.QueryDeadlockError("1020")
					return _de_verdad(*args, **kwargs)

				frappe.db.savepoint("ut_hr514")
				que = (patch.object(frappe, "sendmail", partial(choca, _de_verdad=encola)) if donde == "correo" else
				       patch.object(cambio, "_hide", partial(choca, _de_verdad=oculta)))
				frappe.db.after_commit.add(waiting)
				with (que, patch.object(whatsapp, "_post_graph", side_effect=self._graph), patch.object(frappe.db, "commit"),
				      patch.object(frappe.db, "rollback",
				                   lambda *, save_point=None: deshace(save_point=save_point or "ut_hr514"))):
					cambio.on_change_link(self.body(request))
				self.assertEqual((choques, len(self.mails()) - antes, len(self.graph)), ([1], 1, 1))
				# el que salió queda en la conversación de recepción, aunque chocara después de salir (HR-522)
				self.assertEqual(frappe.db.count("WhatsApp Message", en_la_conversacion), anotados + 1)
				self.assertNotIn(cambio.BELL_NO_SALIO.format(self.res), self.bells())
				self.assertIn(waiting, frappe.db.after_commit.cut(0))  # lo que esperaba detrás sigue en la cola

	# --- el correo de la confirmación, para siempre (HR-398b) ---

	def test_the_confirmation_email_still_counts_once_the_mail_queue_is_cleared(self):
		from kamra_uy.notifications import confirmation
		from kamra_uy.patches.v1_0 import huella_correo_confirmacion

		self.assertIn("kamra_uy.notifications.confirmation.went_to", frappe.get_hooks(changes.EMAIL_HOOK))
		frappe.db.set_value("Reservation", self.res, confirmation.SENT_FIELD, now_datetime())
		# el parche: la huella sale de lo que queda en la cola (la confirmación a ese correo), sin el correo
		huella_correo_confirmacion.execute()
		guardada = frappe.db.get_value("Reservation", self.res, confirmation.SENT_TO_FIELD)
		self.assertEqual(guardada, confirmation.huella(EMAIL))
		self.assertNotIn(EMAIL, guardada)
		# Frappe borra la cola a los 30 días: el enlace sigue saliendo a ese correo
		frappe.db.delete("Email Queue", {"name": self.confirmation})
		self.assertEqual(changes.holder_email(self.res), EMAIL)
		self.send(self.propose("cancel"))
		self.assertEqual([m["to"] for m in self.mails()], [[EMAIL]])
		# a otro correo, nunca
		frappe.db.set_value("Guest", self.guest, "email", "otro-correo-ut@example.com")
		self.assertIsNone(changes.holder_email(self.res))
		# sin prueba de a qué correo salió, el parche no inventa la huella
		frappe.db.set_value("Reservation", self.res, confirmation.SENT_TO_FIELD, None)
		huella_correo_confirmacion.execute()
		self.assertFalse(frappe.db.get_value("Reservation", self.res, confirmation.SENT_TO_FIELD))

	# --- el cambio aplicado ---

	def test_the_applied_notice_says_what_changed_the_amount_and_if_it_was_not_you(self):
		self.send(self.propose("dates", **self.dates()))
		token = _url(self.graph[-1]["text"]["body"]).split("#t=", 1)[1]
		total = public_api.change_view(token)["new"]["total"]
		self.assertEqual(public_api.change_confirm(token, seen_total=total), {"state": "applied"})
		applied = [m for m in self.mails() if m["subject"] == self.subject("asunto_aplicado")]
		self.assertEqual(len(applied), 1)
		html, c = applied[0]["html"], texts.CAMBIO["pt"]
		self.assertEqual(applied[0]["to"], [EMAIL])
		for line in (c["titulo_aplicado"], c["intro_aplicado_dates"], c["no_fuiste_tu"],
		             f"{formato.fecha_corta(self.ci, 'pt')} → {formato.fecha_corta(self.co, 'pt')}",
		             f"{formato.fecha_corta(self.dates()['check_in'], 'pt')} → "
		             f"{formato.fecha_corta(self.dates()['check_out'], 'pt')}",
		             formato.importe(frappe.db.get_value("Reservation", self.res, "amount_after_tax"), "USD", "pt")):
			self.assertIn(line, html)
		# la cancelación (el enlace, del botón del correo): sin cargo y lo pagado vuelve
		paid = frappe.db.get_value("Reservation", self.res, "advance_paid")
		self.send(self.propose("cancel"))
		link = next(m for m in self.mails() if m["subject"] == self.subject("asunto_enlace_cancel"))["html"]
		token = _url(link).split("#t=", 1)[1]
		total = public_api.change_view(token)["current"]["total"]
		self.assertEqual(public_api.change_confirm(token, seen_total=total), {"state": "applied"})
		html = [m for m in self.mails() if m["subject"] == self.subject("asunto_aplicado")][-1]["html"]
		for line in (c["intro_aplicado_cancel"], c["sin_cargo"], c["te_devolvemos"], c["devolucion_medio"],
		             formato.importe(paid, "USD", "pt"), c["no_fuiste_tu"]):
			self.assertIn(line, html)

	# --- los textos ---

	def test_the_texts_come_from_texts_py_in_es_pt_and_en(self):
		self.assertEqual(texts.CAMBIO["es"]["no_fuiste_tu"], "Si no fuiste tú, escríbenos.")
		claves = set(texts.CAMBIO["es"])
		for idioma in ("pt", "en"):
			self.assertEqual(set(texts.CAMBIO[idioma]), claves, idioma)
		for idioma, t in texts.CAMBIO.items():
			for clave, texto in t.items():
				self.assertTrue(texto.strip(), (idioma, clave))
				self.assertEqual(sorted(_huecos(texto)), sorted(_huecos(texts.CAMBIO["es"][clave])), (idioma, clave))
		for kind in ("dates", "cancel"):
			for key in ("asunto_enlace_", "titulo_enlace_", "intro_enlace_"):
				self.assertIn(key + kind, claves)
		for kind in ("dates", "cancel", "arrival", "note"):
			self.assertIn("intro_aplicado_" + kind, claves)


def _url(texto: str) -> str:
	"""El enlace de un solo uso de un WhatsApp o del href de un correo."""
	return re.search(r"https://hotel\.example/[a-z]{2}/reserva/cambio#t=[A-Za-z0-9_-]+", texto).group(0)


def _huecos(texto: str) -> list[str]:
	import string

	return [campo for _t, campo, _f, _c in string.Formatter().parse(texto) if campo]
