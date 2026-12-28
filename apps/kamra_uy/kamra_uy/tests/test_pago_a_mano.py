"""HR-413: el correo al huésped cuando se registra un pago (el fundador, 03-12).

Un pago registrado antes de la llegada —a mano en recepción (`kamra.api.record_advance` y `add_folio_payment`, por su
envoltorio de kamra_uy.notifications.pago), o por el enlace o la tarjeta de la web sobre una reserva ya confirmada (el
aviso `payment.approved` de core, C-2)— manda UN correo al huésped con correo: la confirmación (si el pago la confirma o
nunca la recibió) o el correo «pago», con lo pagado, lo que falta y el recibo de esa línea. Nunca dos por el mismo pago,
nunca a quien no nos pagó (la tarjeta virtual o lo que cobra la plataforma), nunca durante la estadía ni por la garantía.

Las pruebas llaman a los envoltorios como lo hace la petición (una, de verdad, por /api/method con el override de
hooks.py) y cuentan la cola de correo por reserva y destinatario. Lo corre `bench run-tests --module
kamra_uy.tests.test_pago_a_mano`.
"""

import email
import uuid
from datetime import timedelta
from email import policy
from html import escape
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime
from kamra import api, cashier, ledger
from kamra.folio import open_folio, open_group_folio
from kamra.tests.audit_fixtures import d, ensure_user, make_guest, make_property, make_reservation, make_room

from kamra_uy.notifications import confirmation, formato, pago, texts
from kamra_uy.payments import webhook
from kamra_uy.payments.tests.fixtures import PROP, CobrosCase, _ensure_currency, event, signed
from kamra_uy.receipts import model

GUEST_MAIL = "huesped-hr413-ut@example.com"
HOTEL_MAIL = "reservas-hr413-ut@example.com"
ES = texts.TEXTOS["es"]
PAGO = texts.PAGO["es"]


class CasoDeCorreos(CobrosCase):
	"""El hotel, su cuenta de correo y las ayudas (también para test_correos_hr454)."""

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", booking_language="", email=HOTEL_MAIL,
		              address_line="Calle UT 413", city="Ciudad UT", phone="+000 0000 0413", free_cancel_days=5,
		              cancellation_fee="Full Stay", no_show_charge="Full Stay")
		self.outbox()
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Reservas 413", "email_id": HOTEL_MAIL,
		                "enable_outgoing": 1, "default_outgoing": 0, "smtp_server": "smtp.example.com",
		                "no_smtp_authentication": 1, "always_use_account_email_id_as_sender": 1,
		                "always_use_account_name_as_sender_name": 0}).insert(ignore_permissions=True)
		on = patch.object(texts, "BORRADORES_OK", True)
		on.start()
		self.addCleanup(on.stop)
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		self.started = now_datetime() - timedelta(seconds=1)
		# el Error Log no se deshace con el rollback: los de un test anterior (en ese segundo) no son de este
		self.earlier_logs = set(frappe.get_all("Error Log", {"creation": [">=", self.started]}, pluck="name"))
		self.dia = 40  # cada reserva, sus propias noches: el cupo del tipo de habitación no se agota
		# lo que devuelve tras_pago en cada pago (la regla que decidió), sin cambiar lo que hace
		self.decisiones = []
		real = pago.tras_pago

		def espia(*args):
			self.decisiones.append(real(*args))
			return self.decisiones[-1]

		spy = patch.object(pago, "tras_pago", espia)
		spy.start()
		self.addCleanup(spy.stop)

	# --- ayudas ---

	def reserva(self, status="Pending Payment", mail=GUEST_MAIL, total=1650, **fields):
		"""Una reserva de recepción (Manual) de `total` (precio a mano), de 3 noches desde dentro de 40 días."""
		guest = make_guest("UT Huésped 413", email=mail) if mail else make_guest("UT Sin correo 413")
		self.dia += 4
		res = make_reservation(PROP, self.rt, d(self.dia), d(self.dia + 3), status=status, guest=guest,
		                       **{"source": "Manual", "auto_price": 0, "amount_before_tax": total,
		                          "amount_after_tax": total, **fields})
		self.assertEqual(float(res.amount_after_tax), total)
		return res

	def plataforma(self, collect: str, channel="Booking.com"):
		return self.reserva(status="Confirmed", source="OTA", channel=channel, ota_ref=f"UT-413-{uuid.uuid4().hex[:8]}",
		                    ota_collect=collect)

	def http(self, cmd: str, **form):
		"""Una petición POST de Kamra a /api/method/<cmd> (la de su `call`), con la sesión de recepción del test."""
		from frappe.handler import execute_cmd
		from frappe.utils import get_url
		from werkzeug.test import EnvironBuilder

		request = EnvironBuilder(method="POST", base_url=get_url(), path=f"/api/method/{cmd}",
		                         environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_request()
		frappe.local.form_dict = frappe._dict({"cmd": cmd, **form})
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "request_ip", "127.0.0.1", create=True)):
			return execute_cmd(cmd)

	def correos(self, reservation: str) -> list[dict]:
		"""Lo encolado al huésped de `reservation`, en orden."""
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

	def frase(self, texto: str) -> str:
		"""`texto` como queda en el correo encolado: Frappe, al poner el CSS en línea, cambia «&nbsp;» por su carácter."""
		return confirmation._con_importes(texto).replace("&nbsp;", "\xa0")

	def copias(self) -> int:
		"""Las copias al correo del hotel (HR-408) encoladas en este test."""
		parents = frappe.get_all("Email Queue Recipient", {"recipient": HOTEL_MAIL}, pluck="parent")
		return len(frappe.get_all("Email Queue", {"name": ["in", parents or [""]], "creation": [">=", self.started]}))

	def logs(self) -> list:
		"""Los Error Log de los correos de este test (los de la confirmación, la copia y el pago)."""
		titulos = [confirmation.LOG_TITLE, confirmation.HOTEL_LOG_TITLE, confirmation.PAGO_LOG_TITLE]
		rows = frappe.get_all("Error Log", {"creation": [">=", self.started], "method": ["in", titulos]},
		                      ["name", "method", "error"])
		return [r for r in rows if r.name not in self.earlier_logs]

	def clave_del_recibo(self, fila: str) -> str:
		"""La clave del recibo de la línea `fila` (única: va en su enlace; «R-1» también está dentro de «R-12»)."""
		clave = frappe.db.get_value("UY Receipt", {"payment_row": fila, "kind": "Receipt"}, "access_key")
		self.assertTrue(clave, "la línea no tiene recibo")
		return clave

	def ultima_fila(self, reservation: str) -> str:
		folios = frappe.get_all("Folio", {"reservation": reservation}, pluck="name")
		return frappe.get_all("Folio Payment", {"parenttype": "Folio", "parent": ["in", folios]}, pluck="name",
		                      order_by="creation desc, idx desc", limit=1)[0]

	def usd(self, valor) -> str:
		return f"US$ {valor}"


class TestPagoAMano(CasoDeCorreos):
	# --- S1: el caso de la captura, por la petición de verdad ---

	def test_s1_el_pago_que_confirma_la_de_recepcion_manda_una_confirmacion_con_lo_pagado_y_su_recibo(self):
		res = self.reserva()
		self.assertEqual(self.correos(res.name), [])
		out = self.http("kamra.api.record_advance", reservation=res.name, amount=500, mode="Cash",
		                idempotency_key="ut-413-s1")
		self.assertEqual(out["status"], "Confirmed")
		self.assertEqual(self.decisiones, ["confirmacion"], "el override de hooks.py no se aplicó a la petición")
		(mail,) = self.correos(res.name)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(mail["subject"], ES["asunto"].format(hotel=PROP))
		self.assertIn(escape(ES["intro"]), mail["html"])
		self.assertNotIn(escape(texts.BORRADORES["es"]["intro_recepcion"]), mail["html"])
		for texto in (self.usd("500"), PAGO["pendiente"], self.usd("1.150"), self.usd("1.650")):
			self.assertIn(texto, mail["html"])
		self.assertIn(self.clave_del_recibo(self.ultima_fila(res.name)), mail["html"])
		self.assertEqual(self.copias(), 1)
		self.assertTrue(frappe.db.get_value("Reservation", res.name, confirmation.SENT_FIELD))
		self.assertEqual(self.logs(), [])

	# --- S2: la web retenida que paga en recepción ---

	def test_s2_la_web_retenida_pagada_en_recepcion_recibe_su_confirmacion_y_el_hotel_su_copia(self):
		res = self.reserva(source="Website")
		pago.record_advance(res.name, 1650, mode="Bank Transfer", idempotency_key="ut-413-s2")
		self.assertEqual(self.decisiones, ["confirmacion"])
		(mail,) = self.correos(res.name)
		self.assertIn(f"{self.usd('1.650')} · {ES['pagado']}", mail["html"])
		self.assertIn(escape(ES["pagado_total"]), mail["html"])
		self.assertNotIn(PAGO["pendiente"], mail["html"])
		self.assertEqual(self.copias(), 1)

	# --- S3/S4: la ya confirmada, pago a pago ---

	def test_s3_s4_cada_pago_de_una_confirmada_manda_su_correo_con_el_acumulado_y_su_recibo(self):
		res = self.reserva(status="Confirmed")
		self.assertEqual(len(self.correos(res.name)), 1)  # su confirmación, al crearla (HR-374)
		marca = frappe.db.get_value("Reservation", res.name, [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD])
		copias = self.copias()

		pago.record_advance(res.name, 300, mode="Cash", idempotency_key="ut-413-s3")
		primera = self.ultima_fila(res.name)
		_, mail = self.correos(res.name)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(mail["subject"], PAGO["asunto_pago"].format(hotel=PROP))
		self.assertIn(self.frase(PAGO["intro_pago"].format(importe=self.usd("300"))), mail["html"])
		self.assertNotIn(escape(ES["intro"]), mail["html"])
		self.assertIn(f"<strong>{self.usd('300')}</strong>", mail["html"])  # lo pagado
		self.assertIn(f"<strong>{self.usd('1.350')}</strong>", mail["html"])  # lo que falta
		self.assertIn(self.clave_del_recibo(primera), mail["html"])
		self.assertIn("data-cancelacion", mail["html"])

		pago.record_advance(res.name, 1350, mode="Cash", idempotency_key="ut-413-s4")
		_, _, mail = self.correos(res.name)
		self.assertIn(self.frase(PAGO["intro_pago"].format(importe=self.usd("1.350"))), mail["html"])
		self.assertIn(f"{self.usd('1.650')} · {ES['pagado']}", mail["html"])
		self.assertIn(escape(ES["pagado_total"]), mail["html"])
		self.assertIn(self.clave_del_recibo(self.ultima_fila(res.name)), mail["html"])
		self.assertNotIn(self.clave_del_recibo(primera), mail["html"])

		self.assertEqual(self.decisiones, ["pago", "pago"])
		self.assertEqual(frappe.db.get_value("Reservation", res.name,
		                                     [confirmation.SENT_FIELD, confirmation.SENT_TO_FIELD]), marca)
		self.assertEqual(self.copias(), copias)  # sin copia al hotel por un pago (D-S413-10)

	# --- S6 / D-S413-3: pesos por el folio ---

	def test_s6_un_pago_en_pesos_por_el_folio_dice_lo_recibido_y_lo_pagado_cuenta_las_lineas(self):
		_ensure_currency("UYU")
		ledger.upsert_exchange_rate(PROP, "UYU", 0.025, 0.026)  # 1 peso = 0,025 dólares: 20.000 pesos = US$ 500
		res = self.reserva(status="Confirmed")
		folio = open_folio(res)
		pago.add_folio_payment(folio, "Bank Transfer", 20000, currency="UYU", kind="Payment")
		_, mail = self.correos(res.name)
		self.assertIn(self.frase(PAGO["intro_pago"].format(importe=f"$ 20.000 ({self.usd('500')})")), mail["html"])
		self.assertIn(f"<strong>{self.usd('500')}</strong>", mail["html"])  # Pagado: la suma de las líneas
		self.assertIn(f"<strong>{self.usd('1.150')}</strong>", mail["html"])
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "advance_paid") or 0), 0)
		self.assertEqual(pago.pagado(res.name), 500)
		self.assertEqual(self.decisiones, ["pago"])

	# --- HR-466 (D-HR-126): efectivo, en dólares y en pesos, y transferencia, hasta la caja cerrada ---

	def test_hr466_el_efectivo_y_la_transferencia_confirman_lo_dicen_el_recibo_y_el_correo_y_la_caja_cuadra(self):
		_ensure_currency("UYU")
		ledger.upsert_exchange_rate(PROP, "UYU", 0.025, 0.025)
		caja, reservas = cashier.open_session(PROP, 100)["name"], []
		for mode, kwargs, dice in (("Cash", {"amount": 1650}, "Efectivo"),
		                           ("Cash", {"amount": 66000, "currency": "UYU"}, "Efectivo"),
		                           ("Bank Transfer", {"amount": 1650, "reference": "UT-466"}, "Transferencia bancaria")):
			with self.subTest(mode=mode, **kwargs):
				res = self.reserva()
				reservas.append(res.name)
				out = pago.record_advance(res.name, mode=mode, **kwargs)
				self.assertEqual((frappe.db.get_value("Reservation", res.name, "status"), out["deposit"]["due"]), ("Confirmed", 0))
				(mail,) = self.correos(res.name)
				self.assertIn("Medio de pago", mail["html"])
				self.assertIn(f">{dice}</strong>", mail["html"])
				recibo = frappe.get_doc("UY Receipt", {"reservation": res.name})
				self.assertIn(("Medio de pago", dice), model.view(recibo.as_dict())["filas"])
		# el enlace y la web no llevan la línea
		self.assertIsNone(model.medio("Payment Link", "es"))
		visto = cashier.session_as_dict(caja)
		self.assertEqual((visto["totals"]["expected_cash"], visto["foreign_money"]), (1750, {"UYU": 66000}))
		# se cancelan a tiempo y se devuelve en efectivo: los dólares en dólares y los pesos en pesos, los mismos billetes que
		# trajo aunque el cambio ya sea otro
		ledger.upsert_exchange_rate(PROP, "UYU", 0.026, 0.026)
		for res, currency, vuelve in ((reservas[0], None, 0), (reservas[1], "UYU", -66000)):
			api._do_cancel(frappe.get_doc("Reservation", res), no_fee=True)
			folio = frappe.get_doc("Folio", {"reservation": res})
			api.refund_folio_payment(folio.name, reason="Cancelada a tiempo", payment_row=folio.payments[0].name, currency=currency)
			folio.reload()
			self.assertEqual((folio.payments[-1].amount, folio.payments[-1].fx_amount or 0, folio.balance), (-1650, vuelve, 0))
		constancia = frappe.get_doc("UY Receipt", {"reservation": reservas[1], "kind": "Refund"})
		self.assertEqual((constancia.charged_currency, abs(constancia.charged_amount)), ("UYU", 66000))
		visto = cashier.session_as_dict(caja)
		self.assertEqual((visto["totals"]["expected_cash"], visto["totals"]["foreign_cash"], visto["foreign_money"]),
		                 (100, 0, {}))
		# la transferencia no está en el cajón
		cerrada = cashier.close_session(caja, counted_cash=100)
		self.assertEqual((cerrada["status"], cerrada["variance"]), ("Closed", 0))

	# --- los que no mandan nada ---

	def test_ninguno_replica_sin_correo_en_casa_garantia_plataforma_que_no_cobramos_planilla_y_retenida(self):
		# S11: el doble clic (la misma clave) no asienta ni avisa otra vez
		res = self.reserva(status="Confirmed")
		pago.record_advance(res.name, 100, mode="Cash", idempotency_key="ut-413-doble")
		antes = len(self.correos(res.name))
		self.assertEqual(pago.record_advance(res.name, 100, mode="Cash", idempotency_key="ut-413-doble")
		                 .get("idempotent_replay"), 1)
		self.assertEqual(len(self.correos(res.name)), antes, "réplica")

		# S14: sin correo, al huésped nada; la copia al hotel, como siempre (HR-408: no depende del huésped)
		copias = self.copias()
		sin = self.reserva(mail=None)
		pago.record_advance(sin.name, 500, mode="Cash")
		self.assertEqual(self.correos(sin.name), [], "sin correo")
		self.assertEqual(self.copias(), copias + 1, "sin correo: la copia al hotel no se pierde")

		# S8: durante la estadía
		casa = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=make_room(PROP, self.rt, "M413"),
		                        guest=make_guest("UT En casa 413", email=GUEST_MAIL, residence_country="Argentina",
		                                         uy_document_country="Argentina"),  # el check-in lo exige (HR-304)
		                        source="Manual")
		en_casa = len(self.correos(casa.name))
		pago.add_folio_payment(open_folio(casa), "Cash", 200, kind="Payment")
		self.assertEqual(len(self.correos(casa.name)), en_casa, "Checked In")

		# S9: la garantía
		garantia = self.reserva(status="Confirmed")
		pago.add_folio_payment(open_folio(garantia), "Cash", 200, kind="Security Deposit")
		self.assertEqual(len(self.correos(garantia.name)), 1, "Security Deposit")

		# S17: la tarjeta virtual de la plataforma y lo que cobra la plataforma (Airbnb)
		for collect, channel in (("Virtual card", "Booking.com"), ("OTA", "Airbnb")):
			ota = self.plataforma(collect, channel)
			if collect == "OTA":  # ahí el hotel solo cobra lo suyo (HR-496): un extra
				api.add_folio_charge(open_folio(ota), "Misc", "Traslado", 200)
			pago.record_advance(ota.name, 200, mode="Cash")
			self.assertEqual(self.correos(ota.name), [], collect)

		# la planilla (setup/carga.py): sin correo al huésped
		with patch.dict(frappe.flags, {"kamra_uy_sin_correo_al_huesped": True}):
			planilla = self.reserva(status="Confirmed")
			pago.record_advance(planilla.name, 200, mode="Cash")
		self.assertEqual(self.correos(planilla.name), [], "planilla")

		# S13: una parte de lo pedido, por el folio de una retenida, no la confirma (HR-452: todo lo pedido, sí)
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		retenida = self.reserva(status="Held")
		pedido = api._deposit_state(retenida)["due"]
		pago.add_folio_payment(open_folio(retenida), "Cash", round(pedido / 2, 2), kind="Payment")
		self.assertEqual(frappe.db.get_value("Reservation", retenida.name, "status"), "Held")
		self.assertEqual(self.correos(retenida.name), [], "Held")
		self.assertEqual(self.logs(), [])

	# --- HR-452: el anticipo de un grupo ---

	def test_el_anticipo_que_cubre_el_grupo_confirma_todas_y_cada_una_recibe_su_correo_una_vez(self):
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		grupo = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Grupo 413",
		                        "check_in_date": d(44), "check_out_date": d(56), "status": "Confirmed"}).insert(
			ignore_permissions=True).name
		tres = [self.reserva(group_booking=grupo) for _ in range(3)]
		pedido = sum(api._deposit_state(r)["due"] for r in tres)
		self.assertGreater(pedido, 0)
		cuenta = open_group_folio(grupo)
		for parte, estado, correos in ((pedido / 3, "Pending Payment", 0), (pedido * 2 / 3, "Confirmed", 1)):
			pago.add_folio_payment(cuenta, "Cash", round(parte, 2), kind="Advance")
			self.assertEqual([frappe.db.get_value("Reservation", r.name, "status") for r in tres], [estado] * 3)
			self.assertEqual([len(self.correos(r.name)) for r in tres], [correos] * 3)

	# --- C-1: la plataforma que cobra el hotel ---

	def test_c1_la_de_plataforma_que_cobra_el_hotel_recibe_el_correo_del_pago_sin_cancelacion(self):
		ota = self.plataforma("Hotel")
		self.assertEqual(self.correos(ota.name), [])  # al entrar, al huésped nada (les escribe la plataforma)
		pago.record_advance(ota.name, 200, mode="Cash", idempotency_key="ut-413-c1")
		(mail,) = self.correos(ota.name)
		self.assertEqual(mail["to"], [GUEST_MAIL])
		self.assertEqual(mail["subject"], PAGO["asunto_pago"].format(hotel=PROP))
		# HR-425: le llega por la mensajería de la plataforma, que convierte el HTML: UNA sola parte, text/plain
		self.assertEqual(mail["tipos"], ["text/plain"])
		self.assertIsNone(mail["html"])
		texto = mail["texto"]
		self.assertNotIn("<", texto)  # ni etiquetas ni entidades
		self.assertNotIn("&amp;", texto)
		self.assertNotIn("&#", texto)
		self.assertNotIn(mail["subject"], texto)  # el asunto, solo como asunto
		self.assertIn(PAGO["intro_pago"].format(importe=self.usd("200")), texto)
		lineas = texto.splitlines()
		# sin la política del hotel: la cancelación de una de plataforma la da la plataforma (antes, sin «data-cancelacion» en el HTML)
		self.assertNotIn(texts.CANCELACION["es"]["titulo"], [linea.strip() for linea in lineas])
		ota.reload()
		for rotulo, valor in ((ES["referencia"], ota.name), (ES["llegada"], formato.fecha_corta(ota.check_in_date, "es")),
		                      (ES["salida"], formato.fecha_corta(ota.check_out_date, "es")),
		                      (ES["total"], self.usd("1.650")), (ES["pagado"], self.usd("200"))):
			self.assertIn(f"{rotulo}: {valor}", lineas)  # un dato por línea, «Etiqueta: valor»
		self.assertNotIn("\n\n\n", texto)  # una línea en blanco entre bloques, no más
		clave = self.clave_del_recibo(self.ultima_fila(ota.name))
		(url,) = [w.strip("().") for w in texto.split() if clave in w]
		self.assertTrue(url.startswith("http") and clave in url, url)  # el recibo, con su URL entera
		# los mismos textos en el mismo orden: la entrada, los datos y el recibo
		orden = [texto.index(x) for x in (PAGO["intro_pago"].format(importe=self.usd("200")),
		                                  f"{ES['referencia']}: {ota.name}", url)]
		self.assertEqual(orden, sorted(orden))
		self.assertFalse(frappe.db.get_value("Reservation", ota.name, confirmation.SENT_FIELD))
		self.assertEqual(self.decisiones, ["pago"])

	# --- C-2: el enlace o la web sobre una confirmada ---

	def test_84e_el_recibo_de_una_de_booking_sin_iva_lo_manda_al_check_in_y_con_el_iva_cobrado_no_lo_dice(self):
		"""El fundador, 28-12 (una de Booking): el 10 % que falta se paga en el check-in, no «al momento de la reserva»."""
		def texto(**fields) -> str:
			res = self.reserva(status="Confirmed", source="OTA", channel="Booking.com", ota_collect="Hotel",
			                   ota_ref=f"UT-84E-{uuid.uuid4().hex[:8]}", **fields)
			pago.record_advance(res.name, 500, mode="Cash", idempotency_key=f"ut-84e-{res.name}")
			(mail,) = self.correos(res.name)
			return " ".join((mail["html"] or mail["texto"]).split())

		with patch.object(confirmation, "aviso_iva_residentes", return_value=True):  # noches de temporada
			sin_iva = texto()
			con_iva = texto(tax_amount=150, amount_before_tax=1500)
		self.assertIn(ES["iva"], sin_iva)
		self.assertIn("al momento del check-in", sin_iva)
		self.assertNotIn("al momento de la reserva", sin_iva)
		self.assertNotIn("10% de IVA", con_iva)

	def test_c2_el_enlace_pagado_sobre_una_confirmada_manda_el_correo_del_pago_una_vez(self):
		res = self.reserva(status="Confirmed")
		folio = open_folio(res)
		pago_id = str(uuid.uuid4())
		body = event("payment.approved", folio, amount="250.00", payment_id=pago_id)
		self.assertEqual(webhook.receive(*signed(body))["status"], "Applied")
		_, mail = self.correos(res.name)
		self.assertEqual(mail["subject"], PAGO["asunto_pago"].format(hotel=PROP))
		self.assertIn("text/html", mail["tipos"])  # HR-425: la de recepción (no de plataforma), en HTML como antes
		self.assertIn(self.frase(PAGO["intro_pago"].format(importe=self.usd("250"))), mail["html"])
		fila = frappe.db.get_value("Folio Payment", {"parent": folio, "reference": pago_id}, "name")
		self.assertIn(self.clave_del_recibo(fila), mail["html"])
		# el mismo aviso otra vez, y el mismo pago con otro aviso: nada más
		self.assertEqual(webhook.receive(*signed(body)), {"duplicate": True})
		otro = dict(body, event_id=str(uuid.uuid4()))
		self.assertEqual(webhook.receive(*signed(otro))["status"], "Duplicate")
		self.assertEqual(len(self.correos(res.name)), 2)
		self.assertEqual(self.decisiones, ["pago"])

	def test_hr514_un_choque_al_encolar_el_correo_no_pierde_el_pago_ni_lo_cobra_dos_veces(self):
		"""La base deshace la transacción entera, con sus puntos de vuelta: aquí, hasta el de antes de la petición."""
		deshace, encola = frappe.db.rollback, confirmation.encolar
		for estado, quien in (("Confirmed", "recepción"), ("Pending Payment", "recepción"), ("Confirmed", "enlace")):
			with self.subTest(estado=estado, quien=quien):
				res = self.reserva(status=estado)
				folio = open_folio(res)
				antes = len(self.correos(res.name))
				frappe.db.savepoint("ut_hr514")
				choques = []

				def choca_una_vez(*args, choques=choques, **kwargs):
					if not choques:
						choques.append(1)
						deshace(save_point="ut_hr514")
						raise frappe.QueryDeadlockError("1020")
					return encola(*args, **kwargs)

				with patch.object(confirmation, "encolar", choca_una_vez), patch.object(
						frappe.db, "rollback", lambda *, save_point=None: deshace(save_point=save_point or "ut_hr514")):
					if quien == "enlace":
						aviso = event("payment.approved", folio, amount="100.00", payment_id=str(uuid.uuid4()))
						self.assertEqual(webhook.receive_with_retry(*signed(aviso))["status"], "Applied")
					else:
						self.http("kamra.api.record_advance", reservation=res.name, amount=100, mode="Cash",
						          idempotency_key=f"ut-514-{res.name}")
				self.assertEqual(choques, [1])
				self.assertEqual(frappe.get_all("Folio Payment", {"parent": folio}, pluck="amount"), [100])
				self.assertEqual(len(self.correos(res.name)), antes + 1)

	# --- el envoltorio no se salta el permiso ni el PIN de caja de Kamra ---

	def test_el_envoltorio_conserva_el_permiso_y_el_pin_de_caja(self):
		res = self.reserva()
		with patch("kamra.authz.require_cashier_pin", side_effect=frappe.ValidationError("PIN")) as pin:
			with self.assertRaises(frappe.ValidationError):
				pago.record_advance(res.name, 500, mode="Cash", pin="4130")
		self.assertEqual(pin.call_args.args, (PROP, "4130"))
		self.assertFalse(pago.a_mano(res.name))
		frappe.set_user(ensure_user("sin-permiso-413-ut@example.com", []))  # nosemgrep: frappe-setuser -- tearDown vuelve a Administrator
		with self.assertRaises(frappe.PermissionError):
			pago.record_advance(res.name, 500, mode="Cash")
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelve la sesión del test
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Pending Payment")
		self.assertEqual(self.correos(res.name), [])
		self.assertEqual(self.decisiones, [])
