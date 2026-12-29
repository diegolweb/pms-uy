"""Los correos llegan, una vez y a quien toca (HR-454, la auditoría del 08-12: G-1, G-2, G-3 y G-7).

Lo corre `bench run-tests --module kamra_uy.tests.test_correos_hr454`. Nada se envía: se mira la cola.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, get_url, now_datetime, nowdate
from kamra.guest_email import GUEST_EMAIL_FIELD, RELAY_DOMAINS
from kamra.tests.audit_fixtures import make_guest, make_property

from kamra_uy.branding import aplica, marca
from kamra_uy.branding.tests.fixtures import paquete_de_prueba
from kamra_uy.contact import form
from kamra_uy.notifications import cambio, cola, confirmation, contacto, enlace, pago, resumen, soltada, texts
from kamra_uy.patches.v1_0 import correos_viejos_en_error
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure.expedia import SIGNOS
from kamra_uy.tests.test_pago_a_mano import ES, GUEST_MAIL, HOTEL_MAIL, CasoDeCorreos


class TestLaCola(CasoDeCorreos):
	"""G-1: lo que Frappe abandona a los 12 minutos se reintenta un día; si no sale, suena la campana."""

	def setUp(self):
		super().setUp()
		frappe.db.delete("Email Queue")
		frappe.db.delete("Kamra Notification", {"property": PROP})
		mudo = patch.object(frappe, "are_emails_muted", return_value=False)
		mudo.start()
		self.addCleanup(mudo.stop)

	def fallido(self, res: str | None, horas: float = 1, message_id: str = "", asunto: str = "Tu reserva",
	            enviados: int = 0) -> str:
		"""Un correo que Frappe dejó en «Error» hace `horas`, con `enviados` destinatarios que ya lo recibieron."""
		doc = frappe.get_doc({
			"doctype": "Email Queue", "status": "Error", "retry": 3, "sender": "hotel@example.com", "message_id": message_id,
			"message": f"Subject: {asunto}\nReply-To: ana@example.com\n\nx",
			"reference_doctype": "Reservation" if res else None, "reference_name": res,
			"recipients": [{"recipient": f"ya{i}@example.com", "status": "Sent"} for i in range(enviados)]
			+ [{"recipient": GUEST_MAIL, "status": "Not Sent"}]}).insert(ignore_permissions=True)
		frappe.db.set_value("Email Queue", doc.name, "creation", add_to_date(now_datetime(), hours=-horas),
		                    update_modified=False)
		return doc.name

	def estado(self, name: str) -> tuple:
		return frappe.db.get_value("Email Queue", name, ["status", "retry"])

	def campanas(self) -> list[str]:
		return frappe.get_all("Kamra Notification", {"reference_doctype": "Email Queue"}, pluck="subject")

	def test_lo_que_fallo_vuelve_a_la_cola_sin_repetir_a_quien_ya_lo_recibio(self):
		res = self.reserva(status="Confirmed").name
		frappe.db.delete("Email Queue")
		uno, a_medias = self.fallido(res), self.fallido(res, enviados=1)
		cola.reintenta()
		self.assertEqual(self.estado(uno), ("Not Sent", 3))
		self.assertEqual(self.estado(a_medias), ("Partially Sent", 3))
		self.assertEqual(self.campanas(), [])

	def test_pasado_un_dia_se_deja_y_suena_una_vez(self):
		res = self.reserva(status="Confirmed").name
		frappe.db.delete("Email Queue")
		name = self.fallido(res, horas=25)
		consulta = self.fallido(None, horas=25, message_id=f"{form.MESSAGE_ID_PREFIX}x@s", asunto="Consulta de la web: Ana")
		with patch("kamra.public_api.default_property", return_value=PROP):
			cola.reintenta()
			cola.reintenta()
		self.assertEqual(self.estado(name), ("Error", cola.RENDIDO))
		self.assertEqual(self.estado(consulta), ("Error", cola.RENDIDO))
		self.assertEqual(sorted(self.campanas()), sorted([
			cola.BELL_HUESPED.format(asunto="Tu reserva", para=GUEST_MAIL),
			cola.BELL_CONSULTA.format(asunto="Consulta de la web: Ana", para="ana@example.com")]))

	def test_una_confirmacion_no_llega_detras_de_la_cancelacion(self):
		res = self.reserva(status="Confirmed").name
		frappe.db.delete("Email Queue")
		confirmada = self.fallido(res, horas=2)
		frappe.db.set_value("Reservation", res, {"status": "Cancelled", "cancelled_on": add_to_date(now_datetime(),
		                                                                                           hours=-1)})
		cancelada = self.fallido(res, horas=0.9)
		cola.reintenta()
		self.assertEqual(self.estado(confirmada), ("Error", cola.RENDIDO))
		self.assertEqual(self.estado(cancelada), ("Not Sent", 3))

	def test_el_del_enlace_no_llega_cuando_ya_no_esta_abierto(self):
		"""Falló, recepción lo pasó por WhatsApp y el huésped pagó: media hora después no le llega «Pagar»."""
		from kamra.folio import open_folio

		res = self.reserva(status="Pending Payment")
		folio = open_folio(res)
		frappe.db.delete("Email Queue")
		correos = {}
		for estado, horas in (("Open", 5), ("Paid", 5), ("Replaced", 5), ("vencido", -1)):
			link_id = f"ut454b-{estado}"
			frappe.get_doc({"doctype": "Payment Link Record", "link_id": link_id, "folio": folio, "reservation": res.name,
			                "property": PROP, "amount": 100, "currency": "USD", "url": "https://x.example/p",
			                "state": "Open" if estado == "vencido" else estado,
			                "expires_at": add_to_date(now_datetime(), hours=horas)}).insert(ignore_permissions=True)
			correos[estado] = self.fallido(res.name, message_id=cola.message_id_del_enlace(link_id), asunto=estado)
		cola.reintenta()
		self.assertEqual({e: self.estado(n) for e, n in correos.items()}, {
			"Open": ("Not Sent", 3), "Paid": ("Error", cola.CALLADO), "Replaced": ("Error", cola.CALLADO),
			"vencido": ("Error", cola.RENDIDO)})
		self.assertEqual(self.campanas(), [cola.BELL_HUESPED.format(asunto="vencido", para=GUEST_MAIL)])

	def test_el_de_las_fechas_de_antes_no_llega_detras_del_que_lleva_las_nuevas(self):
		res = self.reserva(status="Confirmed")
		frappe.db.delete("Email Queue")
		frappe.db.delete("Version", {"ref_doctype": "Reservation", "docname": res.name})
		viejo = self.fallido(res.name, horas=3)

		def version(campo: str, horas: float) -> None:
			v = frappe.get_doc({"doctype": "Version", "ref_doctype": "Reservation", "docname": res.name,
			                    "data": frappe.as_json({"changed": [[campo, "a", "b"]]})}).insert(ignore_permissions=True)
			frappe.db.set_value("Version", v.name, "creation", add_to_date(now_datetime(), hours=-horas),
			                    update_modified=False)

		version("special_requests", 2.5)
		otro = self.fallido(res.name, horas=2)  # otro correo, con las mismas fechas: los dos valen
		cola.reintenta()
		self.assertEqual([self.estado(viejo), self.estado(otro)], [("Not Sent", 3)] * 2)
		frappe.db.set_value("Email Queue", {"name": ["in", [viejo, otro]]}, "status", "Error")
		version("check_out_date", 1)  # cambian las fechas, pero nadie se las ha escrito todavía
		cola.reintenta()
		self.assertEqual([self.estado(viejo), self.estado(otro)], [("Not Sent", 3)] * 2)
		frappe.db.set_value("Email Queue", {"name": ["in", [viejo, otro]]}, "status", "Error")
		nuevo = self.fallido(res.name, horas=0.9)
		cola.reintenta()
		self.assertEqual([self.estado(viejo), self.estado(otro)], [("Error", cola.RENDIDO)] * 2)
		self.assertEqual(self.estado(nuevo), ("Not Sent", 3))

	def test_los_que_ya_estaban_en_error_al_llegar_esto_no_salen_nunca(self):
		res = self.reserva(status="Confirmed").name
		frappe.db.delete("Email Queue")
		viejo = self.fallido(res, horas=1)
		correos_viejos_en_error.execute()
		cola.reintenta()
		self.assertEqual(self.estado(viejo), ("Error", cola.VIEJO))
		self.assertEqual(self.campanas(), [])


class TestAQuienYQueDice(CasoDeCorreos):
	def test_el_pago_en_la_cuenta_de_un_grupo_no_dice_que_pago_el_total(self):
		"""G-3: la cuenta común cuelga de la reserva principal; 400 de un grupo de 810 no pagan su habitación de 270."""
		res = self.reserva(status="Confirmed", total=270)
		folio = frappe.get_doc({"doctype": "Folio", "property": PROP, "folio_type": "Group", "reservation": res.name,
		                        "guest": res.guest, "status": "Open"})
		folio.append("payments", {"mode": "Bank Transfer", "amount": 400, "payment_kind": "Advance",
		                          "posting_date": nowdate()})
		folio.insert(ignore_permissions=True)
		fila = folio.payments[0].name
		self.assertEqual(pago.pagado(res.name), 0)
		self.assertEqual(pago.tras_pago(res.name, "Confirmed", fila), "pago")
		html = self.correos(res.name)[-1]["html"].split("</head>", 1)[-1]
		self.assertIn(self.frase(texts.PAGO["es"]["intro_pago"].format(importe="US$ 400")), html)
		for no in (ES["pagado_total"], f">{ES['total']}<", f"· {ES['pagado']}"):
			self.assertNotIn(no, html)

	def test_una_directa_nunca_escribe_al_correo_de_relevo_de_booking(self):
		"""G-7: vino por Booking y ahora llama."""
		relevo = f"rlopez.482913@{RELAY_DOMAINS[0]}"
		res = self.reserva(status="Confirmed", mail=relevo)
		self.assertEqual(confirmation.guest_email(res), "")
		self.assertEqual(self.correos(res.name), [])
		self.assertEqual(self.copias(), 1)  # al hotel sí le llega
		# y recepción lo ve: el enlace de pago no tiene a quién ir
		from kamra import api

		self.assertIsNone(api.payment_link_recipient(reservation=res.name)["email"])

	def test_cada_reserva_de_plataforma_escribe_a_su_alias(self):
		"""G-7: la segunda reserva de Booking de la misma persona trae otro alias."""
		from kamra import channel_payments

		uno, dos = (f"{x}@{RELAY_DOMAINS[0]}" for x in ("alias-uno", "alias-dos"))
		huesped = make_guest("UT Dos Veces", email=uno)
		res = self.reserva(status="Confirmed", source="OTA", channel="Booking.com", ota_ref="UT-454-2", ota_collect="Hotel")
		frappe.db.set_value("Reservation", res.name, "guest", huesped)
		res.reload()
		self.assertEqual(confirmation.guest_email(res), uno)
		channel_payments.apply_to(res, {"payment_collect": "property", "payment_type": "credit_card",
		                                "channel": "Booking.com", "email": dos})
		self.assertEqual(res.get(GUEST_EMAIL_FIELD), dos)
		self.assertEqual(confirmation.guest_email(res), dos)

	def test_un_correo_mal_escrito_no_se_da_por_enviado_y_suena_la_campana(self):
		"""G-10."""
		res = self.reserva(status="Pending Payment")
		frappe.db.set_value("Guest", res.guest, "email", "juan@gmail")
		self.assertFalse(confirmation.send(frappe.get_doc("Reservation", res.name)))
		self.assertFalse(frappe.db.get_value("Reservation", res.name, confirmation.SENT_FIELD))
		self.assertEqual(self.logs(), [])
		self.assertTrue(frappe.db.exists("Kamra Notification", {
			"reference_name": res.name,
			"subject": texts.BELL_CORREO_NO_VALIDO.format(huesped=res.guest_name)}))


class TestExpedia(CasoDeCorreos):
	"""88G: Expedia cambia `=`, `&`, `+`, las comillas y la `@` de cada correo por su código: ninguno los lleva."""

	RELEVO = f"ut88g.abc@m.{RELAY_DOMAINS[3]}"  # el de Expedia
	TOKEN = f"0b0c1d2e-1111-4222-8333-777777777777.0.{'ab' * 16}"

	def setUp(self):
		super().setUp()
		make_property(PROP, phone="+598 4248 3344")
		aplica.aplicar(paquete=paquete_de_prueba(contacto=[
			{"texto": "hola-ut@example.com", "href": "mailto:hola-ut@example.com"},
			{"texto": "+598 4248 3344", "href": "tel:+59842483344"},
			{"texto": "+598 99 000 001", "href": "https://wa.me/59899000001?text=Hola"}]))
		self.addCleanup(marca.olvidar)
		web = patch.dict(frappe.conf, {"hr_payment_page_url": "https://web.example.com/{lang}/reserva/pagar",
		                               "kamra_change_page_url": "https://web.example.com/{lang}/reserva/cambio"})
		web.start()
		self.addCleanup(web.stop)

	def todos(self, canal: str, idioma: str) -> dict[str, dict]:
		"""Cada correo que puede ir al huésped de una reserva de `canal`, compuesto: {cuál: {subject, texto}}."""
		res = self.plataforma("Hotel", channel=canal)
		frappe.db.set_value("Reservation", res.name, confirmation.LANGUAGE_FIELD, idioma, update_modified=False)
		pago.record_advance(res.name, 300, mode="Cash", idempotency_key=f"ut-88g-{res.name}")
		fila = self.ultima_fila(res.name)
		res = frappe.get_doc("Reservation", res.name)
		self.recibo = f"/recibo/{frappe.db.get_value('UY Receipt', {'payment_row': fila}, 'name')}/{self.clave_del_recibo(fila)}"
		prop = confirmation._property(res)
		ctx = frappe._dict(property=PROP, reservation=res, guest=frappe.get_doc("Guest", res.guest))
		datos = cambio._datos(res, prop, idioma)
		fechas = {"nueva_llegada": res.check_in_date, "nueva_salida": res.check_out_date}
		pagina = f"https://web.example.com/{idioma}/reserva"
		out = {
			"pago": confirmation.compose_pago(res, fila), "confirmación": confirmation.compose(res, por_pago=fila),
			"enlace": enlace.compose(res, {"amount": 300, "currency": "USD", "email": GUEST_MAIL, "link_id": "x",
			                               "url": f"{pagina}/pagar#t={self.TOKEN}", "vence": now_datetime()}),
			"resumen": resumen.compose(res, {"total": 1650, "paid": 300, "due": 1350}, None),
			"contacto": contacto.compose(ctx, "We've \"reserved\" it & it's +598 99 123 456 = ok", GUEST_MAIL),
			"soltada": soltada.compose(res, GUEST_MAIL),
		}
		for kind in ("dates", "cancel"):
			asunto, html = cambio.render_link(datos | fechas, kind, f"{pagina}/cambio#t={'t' * 43}", idioma)
			out[f"cambio {kind}"] = {"subject": asunto, "texto": confirmation.texto_si_plataforma(res, html, idioma)}
		return out

	def test_ningun_correo_a_un_huesped_de_expedia_lleva_esos_signos(self):
		for canal in ("Expedia", "Hotels.com"):
			for idioma in ("es", "pt", "en"):
				correos = self.todos(canal, idioma)
				for cual, mail in correos.items():
					with self.subTest(canal=canal, idioma=idioma, correo=cual):
						for parte in ("subject", "texto"):
							malos = [x for x in mail[parte].splitlines() if set(SIGNOS) & set(x)]
							self.assertEqual(malos, [], parte)
						self.assertIn("(598) 4248 3344", mail["texto"])
				for cual in ("pago", "confirmación"):
					self.assertRegex(correos[cual]["texto"], rf"(?m)^https?://\S+{self.recibo}$")
				self.assertIn(get_url(f"/pagar/{idioma}#{self.TOKEN}\n"), correos["enlace"]["texto"])
				for kind in ("dates", "cancel"):
					self.assertIn(get_url(f"/cambio/{idioma}#{'t' * 43}\n"), correos[f"cambio {kind}"]["texto"])

	def test_booking_y_las_directas_como_antes_y_el_relevo_de_expedia_sin_canal_tambien_limpio(self):
		correos = self.todos("Booking.com", "en")
		self.assertIn(f"/en/reserva/pagar#t={self.TOKEN}\n", correos["enlace"]["texto"])
		self.assertIn(self.recibo, correos["pago"]["texto"])
		self.assertIn("+598 4248 3344", correos["pago"]["texto"].splitlines())
		self.assertIn(HOTEL_MAIL, correos["pago"]["texto"].splitlines())
		self.assertIn("We've \"reserved\" it & it's +598 99 123 456 = ok", correos["contacto"]["texto"])

		self.assertIsNone(confirmation.compose(self.reserva(status="Confirmed"))["texto"])
		sin_canal = self.reserva(status="Confirmed", source="OTA", ota_ref="UT-88G", mail=self.RELEVO)
		self.assertIn("(598) 4248 3344", confirmation.compose(sin_canal)["texto"])
