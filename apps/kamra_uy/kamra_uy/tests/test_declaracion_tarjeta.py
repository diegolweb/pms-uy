"""D-HR-203: la hoja que firma el huésped lleva la declaración de su tarjeta SOLO si pagó la reserva con una tarjeta suya, y
siempre en ese caso: ni la virtual de una plataforma, ni lo que cobra ella, ni efectivo, transferencia o saldo de Mercado
Pago. Los números de Mercado Pago llegan solos (core, una vez); los de una tarjeta cobrada a mano los escribe recepción, una
vez por reserva. Con el papel de recepción y por las peticiones que hace el panel. Los números son inventados.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import frappe

from kamra import payments
from kamra.channel_payments import VIRTUAL_CARD
from kamra.folio import open_folio
from kamra.tests.audit_fixtures import d, ensure_user
from kamra_uy.core.client import CoreError
from kamra_uy.payments.tests.fixtures import OTHER, PROP
from kamra_uy.tests.test_pago_a_mano import CasoDeCorreos

FIRMA = "data:image/png;base64,iVBORw0KGgo="
FALTAN = {"cards": [], "ask": True}


class Core:
	"""El servicio de cobros: {pago: sus números, None (saldo) o un CoreError}; cuenta lo que se le pide."""

	def __init__(self, said: dict):
		self.said, self.asked = said, []

	def __call__(self, base_url, api_key, *a, **k):
		return self

	def get(self, path, timeout=None, retry=True):
		assert sum(timeout) <= 3 and not retry
		self.asked.append(path)
		got = self.said[path.rpartition("/")[2]]
		if isinstance(got, Exception):
			raise got
		return {"payment_id": path, **({"card_last_four": got} if got else {})}


class TestDeclaracionTarjeta(CasoDeCorreos):
	def setUp(self):
		super().setUp()
		frappe.db.set_value("Property", PROP, "city", "Ciudad UT")
		self.entra()
		self.http("kamra.cashier.open_session", property=PROP, opening_float=0)

	def entra(self, *papeles: str, hotel: str | None = None):
		papeles = papeles or ("Front Desk",)
		correo = f"ut-203-{'-'.join(papeles).lower().replace(' ', '')}-{'otro' if hotel else 'este'}@example.com"
		frappe.set_user("Administrator")
		ensure_user(correo, list(papeles))
		if hotel and not frappe.db.exists("User Permission", {"user": correo, "allow": "Property"}):
			frappe.get_doc({"doctype": "User Permission", "user": correo, "allow": "Property", "for_value": hotel,
			                "apply_to_all_doctypes": 1}).insert(ignore_permissions=True)
		frappe.set_user(correo)  # nosemgrep: frappe-setuser -- el papel que se prueba

	# --- ayudas ---

	def nueva(self, collect: str = "", **fields) -> str:
		frappe.set_user("Administrator")
		res = self.plataforma(collect, **fields) if collect else self.reserva(status="Confirmed")
		self.entra()
		return res.name

	def cobra(self, res: str, modo: str, monto: float = 100, **k) -> str:
		"""«Añadir pago» del folio, como recepción; la fila que deja."""
		folio = open_folio(frappe.get_doc("Reservation", res))
		clave = k.pop("idempotency_key", None) or f"ut-{uuid.uuid4().hex}"
		self.http("kamra.api.add_folio_payment", folio=folio, mode=modo, amount=monto, idempotency_key=clave, **k)
		return frappe.db.get_value("Folio Payment", {"parent": folio, "idempotency_key": clave})

	def mercado_pago(self, res: str, pago: str, modo: str = "Tarjeta local", monto: float = 100) -> str:
		"""El aviso de core de un pago por enlace; el folio."""
		folio = open_folio(frappe.get_doc("Reservation", res))
		link = f"ut-link-{pago}"
		doc = frappe.get_doc("Folio", folio)
		doc.db_set({"payment_link_id": link}) if doc.meta.has_field("payment_link_id") else None
		self.assertTrue(payments.settle_payment_link(folio, link, monto, mode=modo, reference=pago))
		return folio

	def core(self, **said) -> Core:
		double = Core(said)
		for p in (patch("kamra_uy.payments.mercadopago.CoreClient", double),
		          patch.dict(frappe.conf, {"hr_core_base_url": "http://core.test"})):
			p.start()
			self.addCleanup(p.stop)
		return double

	def en_caja(self, res: str, medio: str = "Tarjeta", virtual: str | None = None, monto: str = "100.00",
	            moneda: str = "USD") -> str:
		return self.http("kamra_uy.caja.api.save_movement", data=json.dumps({
			"reservation": res, "amount": monto, "currency": moneda, "payment_method": medio, "resident": "No",
			**({"virtual_card": virtual} if virtual else {})}))

	def hoja(self, res: str) -> dict | None:
		return self.http("kamra.api.registration_card", reservation=res)["guest_card"]

	def dice(self, res: str, *numeros: str):
		"""La hoja y el paso del check-in declaran justo esas tarjetas; sin números, nada en ninguno de los dos."""
		paso = self.http("kamra.guest_card.find_guest_card", reservation=res)["grc"]["card"]
		hoja = self.hoja(res)
		if not numeros:
			self.assertIsNone(hoja)
			self.assertIsNone(paso)
			return
		for card in (paso, hoja):
			self.assertEqual((card["cards"], card["ask"]), (list(numeros), False))

	def pide(self, res: str):
		for card in (self.http("kamra.guest_card.find_guest_card", reservation=res)["grc"]["card"], self.hoja(res)):
			self.assertEqual({k: card[k] for k in FALTAN}, FALTAN)

	def escribe(self, res: str, *numeros: str) -> dict:
		return self.http("kamra.guest_card.save_guest_card", reservation=res, last4=json.dumps(numeros))

	# --- Mercado Pago ---

	def test_la_tarjeta_de_mercado_pago_llega_sola_y_se_pide_a_core_una_vez(self):
		res = self.nueva()
		folio = self.mercado_pago(res, "pago-uno")
		antes = frappe.db.get_value("Folio Payment", {"parent": folio, "reference": "pago-uno"}, "*", as_dict=True)
		core = self.core(**{"pago-uno": "1111"})
		self.dice(res, "1111")
		self.dice(res, "1111")
		self.assertEqual(core.asked, ["/v1/payments/pago-uno"])
		fila = frappe.db.get_value("Folio Payment", antes.name, "*", as_dict=True)
		self.assertEqual({k: v for k, v in fila.items() if v != antes[k]}, {"card_last4": "1111"})  # nada más de la fila
		hoja = self.hoja(res)
		self.assertEqual((hoja["city"], hoja["can_save"]), ("Ciudad UT", True))

	def test_el_saldo_de_mercado_pago_no_es_una_tarjeta(self):
		res = self.nueva()
		self.mercado_pago(res, "pago-saldo", modo="Payment Link")
		core = self.core(**{"pago-saldo": None})
		self.dice(res)
		self.dice(res)
		self.assertEqual(len(core.asked), 1)

	def test_con_core_caido_se_piden_a_mano_y_el_check_in_sigue(self):
		res = self.nueva()
		for pago in ("pago-dos", "pago-tres"):  # como en producción: core no sabe el país de la tarjeta
			self.mercado_pago(res, pago, modo="Payment Link")
		core = self.core(**{"pago-dos": CoreError(None, "upstream_unavailable", retryable=True), "pago-tres": "3333"})
		self.pide(res)
		self.assertEqual(len(core.asked), 1)  # no contesta: no se le espera otra vez por el otro pago ni al volver a abrir
		self.escribe(res, "2222")
		self.dice(res, "2222")
		self.http("kamra.checkin.sign_registration_card", reservation=res, on_paper=1)

	def test_cuando_core_vuelve_y_dice_que_fue_con_saldo_deja_de_pedirse(self):
		res = self.nueva()
		self.mercado_pago(res, "pago-duda", modo="Payment Link")
		core = self.core(**{"pago-duda": CoreError(None, "upstream_unavailable", retryable=True)})
		self.pide(res)
		core.said["pago-duda"] = None
		fila = frappe.db.get_value("Folio Payment", {"reference": "pago-duda"})
		frappe.cache.delete_value(f"kamra_guest_card:wait:{fila}")  # pasó el minuto sin preguntarle
		self.dice(res)

	# --- a mano ---

	def test_la_tarjeta_cobrada_a_mano_se_pide_una_vez_y_se_puede_cambiar(self):
		res = self.nueva()
		self.cobra(res, "Tarjeta local", 60)
		self.cobra(res, "Tarjeta extranjera", 40)
		self.pide(res)
		with self.assertRaises(frappe.ValidationError):  # sin los números, lo que firma no diría su tarjeta
			self.http("kamra.checkin.sign_registration_card", reservation=res, on_paper=1)
		for mal in (["123"], ["12345"], ["12a4"], [""], ["١٢٣٤"], ["1111", "2222", "3333"], []):
			with self.assertRaises(frappe.ValidationError):
				self.escribe(res, *mal)
		self.escribe(res, "4444")
		self.dice(res, "4444")
		self.escribe(res, "5555", "6666")  # pagó con otra tarjeta más
		self.dice(res, "5555", "6666")

	def test_efectivo_transferencia_y_deposito_de_garantia_no_la_llevan(self):
		res = self.nueva()
		self.cobra(res, "Cash")
		self.cobra(res, "Bank Transfer")
		self.cobra(res, "Tarjeta local", kind="Security Deposit")
		self.dice(res)

	def test_devuelto_entero_no_la_lleva_y_en_parte_si(self):
		res = self.nueva()
		fila = self.cobra(res, "Tarjeta local", 100)
		self.escribe(res, "4444")
		folio = frappe.db.get_value("Folio Payment", fila, "parent")
		for falta, numeros in ((40, ("4444",)), (60, ())):
			self.http("kamra.api.refund_folio_payment", folio=folio, amount=falta, mode="Tarjeta local", reason="UT",
			          refund_of=fila)
			self.dice(res, *numeros)
		self.mercado_pago(res, "pago-vuelto")
		self.core(**{"pago-vuelto": "1111"})
		self.dice(res, "1111")
		payments.record_gateway_refund(folio, "refund:pago-vuelto:r1", 100, "Tarjeta local", "UT")
		self.dice(res)

	# --- las plataformas ---

	def test_la_tarjeta_virtual_nunca_y_la_del_huesped_en_la_misma_reserva_si(self):
		res = self.nueva(VIRTUAL_CARD)
		self.cobra(res, "Tarjeta extranjera", 500, idempotency_key=f"virtual-card:{uuid.uuid4().hex}")
		self.dice(res)
		fila = self.cobra(res, "Tarjeta extranjera", 50)  # sin decir de quién es: puede ser la virtual
		self.dice(res)
		frappe.db.set_value("Folio Payment", fila, "guest_card", 1)
		self.pide(res)
		self.escribe(res, "7777")
		self.dice(res, "7777")

	def test_lo_que_cobra_la_plataforma_no_la_lleva(self):
		res = self.nueva("OTA", channel="Airbnb")
		self.cobra(res, "OTA Prepaid", 300)
		self.dice(res)

	def test_la_de_booking_que_cobra_el_hotel_la_pide(self):
		res = self.nueva("Hotel")
		self.cobra(res, "Tarjeta extranjera", 300)
		self.pide(res)

	# --- Caja Mayor ---

	def test_caja_mayor(self):
		for collect, medio, virtual, lleva in (("", "Tarjeta", None, True), ("", "Efectivo", None, False),
		                                       ("", "Transferencia", None, False), ("", "Otro", None, False),
		                                       ("", "Saldo MP", None, False), (VIRTUAL_CARD, "Tarjeta", "Sí", False),
		                                       (VIRTUAL_CARD, "Tarjeta", "No", True)):
			with self.subTest(collect=collect, medio=medio, virtual=virtual):
				res = self.nueva(collect)
				self.en_caja(res, medio, virtual)
				self.pide(res) if lleva else self.dice(res)
		frappe.db.set_value("UY Cash Movement", {"reservation": res}, "given_back", 100)
		self.dice(res)

	def test_apuntar_en_caja_lo_que_ya_cobro_mercado_pago_no_es_otra_tarjeta(self):
		"""1650 en total; en pesos, a 40 por dólar. Suelta, Caja no pregunta si el importe incluye lo cobrado."""
		self.core(**{"pago-todo": "1111", "pago-parte": "1111"})
		with patch("kamra_uy.fiscal.fx.stored_rate", return_value=40.0):
			for pago, cobrado, monto, moneda, incluye, otra in (
					("pago-todo", 1650, "1650.00", "USD", None, False), ("pago-todo", 1650, "66000.00", "UYU", None, False),
					("pago-parte", 500, "1150.00", "USD", None, True), ("pago-parte", 500, "46000.00", "UYU", None, True),
					# cabe en lo cobrado, pero es justo lo que faltaba: la segunda tarjeta
					("pago-parte", 1000, "650.00", "USD", None, True), ("pago-parte", 500, "500.00", "USD", None, False),
					("pago-parte", 500, "400.00", "USD", "No", True)):
				with self.subTest(cobrado=cobrado, monto=monto, moneda=moneda, incluye=incluye):
					res = self.nueva()
					self.mercado_pago(res, pago, modo="Payment Link", monto=cobrado)
					self.en_caja(res, monto=monto, moneda=moneda)
					if incluye:
						frappe.db.set_value("UY Cash Movement", {"reservation": res}, "includes_paid", incluye)
					self.http("kamra.guest_card.find_guest_card", reservation=res)
					hoja = self.hoja(res)
					self.assertEqual((hoja["cards"], hoja["ask"]), (["1111"], otra))

	# --- dos tarjetas, grupo, firma y permisos ---

	def test_dos_tarjetas_una_sola_y_la_otra_a_mano_sin_repetir(self):
		res = self.nueva()
		self.mercado_pago(res, "pago-web")
		self.core(**{"pago-web": "1111"})
		self.cobra(res, "Tarjeta local")
		self.http("kamra.guest_card.find_guest_card", reservation=res)
		self.assertEqual((self.hoja(res)["cards"], self.hoja(res)["ask"]), (["1111"], True))
		self.escribe(res, "8888")
		self.dice(res, "1111", "8888")
		self.escribe(res, "1111")  # las dos veces, la misma
		self.dice(res, "1111")

	def test_en_un_grupo_va_en_la_habitacion_que_tiene_el_pago(self):
		una, otra = self.nueva(), self.nueva()
		frappe.set_user("Administrator")
		grupo = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 203", "check_in_date": d(40), "check_out_date": d(60),
		                        "status": "Confirmed"}).insert(ignore_permissions=True).name
		for r in (una, otra):
			frappe.db.set_value("Reservation", r, "group_booking", grupo)
		self.entra()
		self.cobra(una, "Tarjeta local")
		self.pide(una)
		self.dice(otra)
		self.escribe(una, "9999")
		self.dice(una, "9999")
		self.dice(otra)

	def test_la_firma_hecha_en_linea_no_vale_para_la_declaracion(self):
		res = self.nueva()
		frappe.db.set_value("Reservation", res, {"precheckin_signature": FIRMA, "precheckin_status": "Submitted"})
		self.assertEqual(self.http("kamra.api.registration_card", reservation=res)["signature"], FIRMA)
		self.cobra(res, "Tarjeta local")
		self.escribe(res, "4444")

		def esta() -> tuple:
			hoja = self.http("kamra.api.registration_card", reservation=res)
			paso = self.http("kamra.checkin.checkin_flow", reservation=res)
			estado = next(s["state"] for s in paso["steps"] if s["step_key"] == "registration_card")
			return hoja["signature"], paso["grc"]["signed"], estado

		self.assertEqual(esta(), (None, False, "todo"))
		self.http("kamra.checkin.sign_registration_card", reservation=res, signature=FIRMA)
		self.assertEqual(esta(), (FIRMA, True, "done"))
		self.escribe(res, "4444", "5555")  # otra tarjeta: lo firmado no la decía
		self.assertEqual(esta(), (None, False, "todo"))
		self.http("kamra.checkin.sign_registration_card", reservation=res, on_paper=1)
		self.assertEqual(esta(), (None, False, "done"))

	def test_quien_no_es_de_ese_hotel_o_no_hace_el_check_in_no_los_guarda(self):
		res = self.nueva()
		self.cobra(res, "Tarjeta local")
		for papeles, hotel in ((("Front Desk",), OTHER), (("Finance",), None), (("Housekeeping",), None)):
			self.entra(*papeles, hotel=hotel)
			for cmd, k in (("save_guest_card", {"last4": "4444"}), ("find_guest_card", {})):
				with self.assertRaises(frappe.PermissionError):
					self.http(f"kamra.guest_card.{cmd}", reservation=res, **k)
		self.assertFalse(frappe.db.get_value("Reservation", res, "guest_card_last4"))
