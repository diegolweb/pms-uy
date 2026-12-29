"""70A: dos habitaciones del mismo huésped (web de varias, grupo, mismo nombre y teléfono, plataforma) comparten ficha, y el
documento se guarda en ella: el de una valía para las dos y cambiaba su IVA (528 -> 480, o al revés) con solo guardar el
teléfono. Ahora cada documento va a la ficha de su persona (kamra.guest_documents.own_profile). Datos de personas y dinero:
una prueba por comportamiento, por las llamadas de las pantallas. 3 noches de 160 en temporada: 480 al extranjero (con su
foto, una vez en casa) y 528 al residente; sin cargos aparte (D-HR-186)."""

from __future__ import annotations

import base64
import io
import json
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, checkin, guest_documents, public_api
from kamra import channel_manager as cm
from kamra.tests.audit_fixtures import TODAY, AuditTestCase, d, make_property, make_room, make_room_type

from kamra_uy.booking import residence
from kamra_uy.caja import api as caja
from kamra_uy.caja import factura
from kamra_uy.caja.tests.test_factura import KeyedCore
from kamra_uy.fiscal import connector, events
from kamra_uy.fiscal.tests.test_connector import CORE
from kamra_uy.payments.tests.fixtures import CODE, SECRET, gateway_settings

PROP = "UT Huesped Compartido"
NAME = "UT Compartida Prueba"
MAIL = "compartida-ut@example.com"
HOME, ABROAD = 528.0, 480.0
DOCS = {
	"AR": {"id_type": "Passport", "id_number": "UTAR70001", "nationality": "Argentine", "residence_country": "Argentina"},
	"UY": {"id_type": "National ID", "id_number": "70000702", "nationality": "Uruguayan", "residence_country": "Uruguay"},
}
WANT = {"AR": ABROAD, "UY": HOME}


def photo(shade: int = 200) -> str:
	from PIL import Image

	out = io.BytesIO()
	Image.new("RGB", (60, 40), (shade, 90, 40)).save(out, "PNG")
	return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


class TestHuespedCompartido(AuditTestCase):
	properties = (PROP,)
	phones = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		residence.ensure_fields()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Uruguay", currency="USD", uy_iva_room_pct=10, uy_iva_standard_pct=22,
		              booking_engine_enabled=1, booking_mode="Instant", booking_payment_mode="Pay at hotel",
		              advance_percent=0, registration_fee=0, cleaning_fee=0, booking_language="", minimum_nights=1,
		              maximum_nights=0, id_retention="Store")
		frappe.db.set_value("Property", PROP, "business_date", TODAY)
		frappe.clear_document_cache("Property", PROP)
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.api", "kamra.ledger", "kamra.checkin")
		self.rt = make_room_type(PROP, "HCO", base_price=160, base_occupancy=2, adults_capacity=2, max_total_occupants=2)
		self.rooms = [make_room(PROP, self.rt, f"HC{n}") for n in range(1, 5)]
		# core, por las reglas de Kamra: el extranjero sin su foto paga como el residente
		self._stack.enter_context(patch.object(connector, "adjust_iva",
		                                       side_effect=lambda doc, timeout=None: events._iva_without_core(doc)))
		gateway_settings(PROP, CODE, SECRET)
		self._stack.enter_context(patch.object(connector, "_session", return_value=KeyedCore()))
		self._stack.enter_context(patch.object(connector, "core_base_url", return_value=CORE))
		# la cotización, fija: la del BCU de verdad no está hasta que la publica, y la factura se quedaba esperándola
		self._stack.enter_context(patch("kamra_uy.fiscal.fx.quote", return_value=("40.0000", None)))
		form = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", form)
		frappe.local.form_dict = frappe._dict()

	# --- cómo nacen las dos habitaciones ---

	def phone(self) -> str:
		type(self).phones += 1
		return f"+5989970{type(self).phones:04d}"

	def web(self) -> list[str]:
		types = {t["room_type"]: t for t in public_api.search_rooms(PROP, d(0), d(3), 4)["types"]}
		out = residence.book_rooms(
			property=PROP, uy_resident="1", rooms=json.dumps([{"room_type": self.rt, "guests": 2}] * 2),
			check_in_date=d(0), check_out_date=d(3), guest_name=NAME, phone=self.phone(), email=MAIL,
			seen_total=2 * types[self.rt]["by_guests"]["2"]["amount"])
		return frappe.get_all("Reservation", {"group_booking": out["group_booking"]}, pluck="name", order_by="name asc")

	def grupo(self, resident: str | None = "1", rooms: int = 2) -> list[str]:
		return api.create_group_booking(
			property=PROP, group_name=NAME, check_in_date=d(0), check_out_date=d(3),
			rooms=[{"room_type": self.rt, "count": rooms, "adults": 2, "children": 0}], guest_name=NAME,
			phone=self.phone(), tax_resident=resident)["created"]

	def directa(self, phone: str, start: int = 0, nights: int = 3) -> str:
		return api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(start), check_out_date=d(start + nights),
		                          guest_name=NAME, phone=phone, adults=2, tax_resident="1")["reservation"]

	def directas(self) -> list[str]:
		phone = self.phone()
		first = self.directa(phone)
		frappe.db.set_value("Reservation", first, "creation", "2031-03-01 10:00:00")  # otro día: no es un doble clic
		return [first, self.directa(phone)]

	def plataforma(self) -> list[str]:
		conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
		                       "active": 1, "external_property_id": "ut70a"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": conn.name, "room_type": self.rt,
		                "external_room_id": "std"}).insert(ignore_permissions=True)
		ref = f"UT70A-{frappe.generate_hash(length=8)}"
		first, last = NAME.split(" ", 1)
		cm.process_webhook_events(conn.name, {
			"action": "book", "hotelCode": "ut70a", "channel": "Booking.com", "bookingId": ref, "checkin": d(0),
			"checkout": d(3), "guest": {"firstName": first, "lastName": last, "phone": self.phone(), "email": MAIL},
			"amount": {"amountAfterTax": 960, "currency": "USD"},
			"rooms": [{"roomCode": "std", "occupancy": {"adults": 2, "children": 0},
			           "prices": [{"date": d(n), "sellRate": 160} for n in range(3)]} for _ in range(2)]})
		return frappe.get_all("Reservation", {"property": PROP, "ota_ref": ("like", f"{ref}%")}, pluck="name",
		                      order_by="name asc")

	# --- lo que hacen las pantallas ---

	def documento(self, x: str, doc: str, **kw) -> None:
		checkin.save_guest_details(x, **{**DOCS[doc], **kw})

	def telefono(self, x: str) -> None:
		"""Solo el teléfono, con lo demás como lo manda el diálogo: lo que ya enseña."""
		g = checkin.checkin_flow(x)["guest"]
		checkin.save_guest_details(x, phone=self.phone(), email=g["email"] or "", nationality=g["nationality"] or "",
		                           id_type=g["id_type"] or None, visa_type="", visa_number="")

	def total(self, x: str) -> float:
		frappe.local.document_cache = {}
		return round(flt(frappe.db.get_value("Reservation", x, "amount_after_tax")), 2)

	def ficha(self, x: str) -> str:
		return frappe.db.get_value("Reservation", x, "guest")

	def fichas(self) -> int:
		return frappe.db.count("Guest", {"full_name": NAME})

	def factura(self, x: str) -> tuple:
		mov = caja.save_movement(json.dumps({"reservation": x, "amount": "10.00", "currency": "USD",
		                                     "payment_method": "Efectivo", "resident": "Sí", "virtual_card": "No"}))
		buyer = factura.preview(mov["name"])["buyer"]
		return buyer["doc"], buyer["country"]

	def deshecho(self, fn, *args) -> None:
		frappe.db.savepoint("ut_70a")
		try:
			fn(*args)
		finally:
			frappe.db.rollback(save_point="ut_70a")
			frappe.local.document_cache = {}

	# --- las pruebas ---

	def test_cada_habitacion_lleva_el_iva_y_la_factura_de_su_documento(self):
		for born in (self.web, self.grupo, self.directas, self.plataforma):
			for order in (("AR", "UY"), ("UY", "AR")):
				with self.subTest(born=born.__name__, order=order):
					self.deshecho(self.dos_documentos, born, order)

	def dos_documentos(self, born, order) -> None:
		one, two = born()
		self.assertEqual(self.ficha(one), self.ficha(two))  # comparten ficha: el caso
		was = self.total(two)
		self.documento(one, order[0])
		self.telefono(two)
		print("70A", born.__name__, order, "tras el 1.o:", self.total(one), self.total(two))
		self.assertEqual((self.total(one), self.total(two)), (WANT[order[0]], was))
		self.documento(two, order[1])
		self.telefono(one)
		print("70A", born.__name__, order, "tras el 2.o:", self.total(one), self.total(two))
		self.assertEqual((self.total(one), self.total(two)), (WANT[order[0]], WANT[order[1]]))
		self.assertEqual(self.fichas(), 2)
		for x, doc in ((one, order[0]), (two, order[1])):
			self.assertEqual(self.factura(x), (DOCS[doc]["id_number"], doc))

	def test_la_entrada_del_grupo_de_una_vez(self):
		"""Un país por habitación (GroupDocumentCountries): ganaba el último. Con tres, las dos extranjeras y la uruguaya."""
		for order in (("UY", "AR", "AR"), ("AR", "AR", "UY")):
			with self.subTest(order=order):
				self.deshecho(self.entrada_del_grupo, order)

	def entrada_del_grupo(self, order) -> None:
		names = self.grupo(None, rooms=3)
		for x, doc in zip(names, order, strict=True):
			if doc == "AR":
				api.upload_id_document(x, photo())
		group = frappe.db.get_value("Reservation", names[0], "group_booking")
		asked = api.group_check_in(group, json.dumps(names))["needs_document_country"]
		self.assertEqual([r["reservation"] for r in asked], names)
		for x, doc in zip(names, order, strict=True):
			checkin.save_guest_details(x, residence_country=DOCS[doc]["residence_country"])
		out = api.group_check_in(group, json.dumps(names))
		self.assertEqual(len(out["checked_in"]), 3, out["skipped"])
		print("70A entrada del grupo", order, [self.total(x) for x in names])
		self.assertEqual([self.total(x) for x in names], [WANT[doc] for doc in order])
		self.assertEqual([residence.desk_residence(x)["country"] for x in names],
		                 [DOCS[doc]["residence_country"] for doc in order])
		# ya en casa, el número de cada extranjera es el suyo
		foreign = [n for n, doc in zip(names, order, strict=True) if doc == "AR"]
		for x, number in zip(foreign, ("UTAR1", "UTAR2"), strict=True):
			checkin.save_guest_details(x, id_type="Passport", id_number=number)
			self.assertEqual(self.factura(x), (number, "AR"))
		self.assertEqual([self.total(x) for x in names], [WANT[doc] for doc in order])

	def test_la_ya_alojada_no_se_mueve_ni_pierde_su_foto(self):
		"""El extranjero en casa con su foto (la del check-in, o la que mandó en línea a su ficha), y llega el
		documento de la otra: el suyo, su foto, su firma y su IVA no cambian."""
		for where in ("reserva", "en línea"):
			with self.subTest(where=where):
				self.deshecho(self.ya_alojada, where)

	def ya_alojada(self, where: str) -> None:
		one, two = self.grupo()
		if where == "reserva":
			self.documento(one, "AR")
			api.upload_id_document(one, photo())
			checkin.sign_registration_card(one, signature=photo())
		else:
			self.en_linea(one, "AR", 200)
			self.documento(one, "AR")
		api.check_in(one, room=self.rooms[0])
		kept = ["guest", "id_document", "precheckin_signature", "amount_after_tax", "tax_amount"]
		was = frappe.db.get_value("Reservation", one, kept)
		self.assertEqual(self.total(one), ABROAD)
		if where == "reserva":
			self.documento(two, "UY")
			api.upload_id_document(two, photo(90))
		else:  # la otra rellena la suya en línea, aunque recepción ya verificó la primera
			frappe.db.set_value("Reservation", one, "precheckin_status", "Verified")
			self.en_linea(two, "UY", 90)
			self.documento(two, "UY")
		print("70A ya alojada", where, self.total(one), self.total(two))
		self.assertEqual((self.total(one), self.total(two)), (ABROAD, HOME))
		self.assertEqual(frappe.db.get_value("Reservation", one, kept), was)
		self.assertTrue(connector.document_copy(frappe.get_doc("Reservation", one),
		                                        frappe.db.get_value("Guest", self.ficha(one), "id_file")))
		self.assertEqual((self.factura(one), self.factura(two)), (("UTAR70001", "AR"), ("70000702", "UY")))

	def en_linea(self, x: str, doc: str, shade: int) -> None:
		token = frappe.db.get_value("Reservation", x, "precheckin_token")
		if not token:
			token = frappe.generate_hash(length=32)
			frappe.db.set_value("Reservation", x, "precheckin_token", token)
		given = DOCS[doc]
		frappe.set_user("Guest")  # sin sesión, como el enlace
		try:
			public_api.precheckin_submit(token, id_type=given["id_type"], id_number=given["id_number"], email=MAIL,
			                             nationality=given["nationality"], signature=photo(), consent=1,
			                             id_image=photo(shade))
		finally:
			frappe.set_user("Administrator")

	def test_la_foto_subida_antes_que_el_documento_va_con_quien_lo_escribe(self):
		"""La de la hoja de registro va a la ficha, aún sin documento: el extranjero no la pierde al escribir el suyo."""
		one, two = self.grupo()
		api.upload_guest_document(self.ficha(two), "id", photo())
		self.documento(two, "AR")
		api.check_in(two, room=self.rooms[1])
		self.assertEqual((self.total(one), self.total(two)), (HOME, ABROAD))
		for x in (one, two):
			self.assertTrue(frappe.db.get_value("Guest", self.ficha(x), "id_file"))

	def test_el_mismo_documento_en_las_dos_es_una_persona(self):
		for doc in ("AR", "UY"):
			with self.subTest(doc=doc):
				self.deshecho(self.mismo_documento, doc)

	def mismo_documento(self, doc: str) -> None:
		one, two = self.grupo()
		self.documento(one, doc)
		self.documento(two, doc)
		self.telefono(two)
		self.assertEqual((self.fichas(), self.ficha(one)), (1, self.ficha(two)))
		self.assertEqual((self.total(one), self.total(two)), (WANT[doc], WANT[doc]))
		self.documento(one, doc, id_number=f"  {DOCS[doc]['id_number']} ")  # otra vez, en la ficha ya con documento
		self.assertEqual((self.fichas(), self.ficha(one)), (1, self.ficha(two)))

	# (REVISION-70-1) la foto que va a la ficha (hoja de registro, check-in en línea) no se queda en la que se deja

	def foto(self, x: str, field: str = "id_file") -> bytes | None:
		url = frappe.db.get_value("Guest", self.ficha(x), field)
		name = url and frappe.db.get_value("File", {"attached_to_doctype": "Guest", "attached_to_name": self.ficha(x),
		                                            "file_url": url})
		return frappe.get_doc("File", name).get_content(encodings=[]) if name else None

	def entran(self, names: list[str]) -> list[float]:
		for x, room in zip(names, self.rooms, strict=False):
			api.check_in(x, room=room)
		return [self.total(x) for x in names]

	def test_la_foto_de_la_ficha_que_se_deja_va_con_la_reserva(self):
		"""Una persona en las dos: su documento (o solo su país) en la 1.ª, la foto en la hoja de la 2.ª,
		y lo mismo en la 2.ª."""
		for doc in (DOCS["AR"], {"residence_country": "Argentina"}):
			with self.subTest(doc=doc):
				self.deshecho(self.foto_en_la_segunda, doc)

	def foto_en_la_segunda(self, doc: dict) -> None:
		one, two = self.grupo()
		checkin.save_guest_details(one, **doc)
		api.upload_guest_document(self.ficha(two), "id", photo())
		checkin.save_guest_details(two, **doc)
		totals = self.entran([one, two])
		print("70A foto en la 2.a", len(doc), totals, self.fichas())
		self.assertEqual((totals, self.fichas()), ([ABROAD, ABROAD], 1))
		self.assertEqual(self.foto(two), base64.b64decode(photo().split(",")[1]))

	def test_corregir_el_numero_de_una_persona_solo_le_quita_el_nacimiento(self):
		"""Con lo suyo en la ficha (foto, visa, retrato, notas, VIP), que se lleva; el nacimiento no, porque con otro número
		puede ser otra persona y saldría con el de la primera en el registro de huéspedes (86G): antes de entrar, en casa y tras el check-in
		en línea; en una (480 las dos) y luego en la otra (una sola ficha, ninguna huérfana)."""
		for when in ("antes", "en casa", "en línea"):
			with self.subTest(when=when):
				self.deshecho(self.corregida, when)

	def corregida(self, when: str) -> None:
		names = self.grupo("0" if when == "en línea" else "1")  # en línea no se cambia lo declarado
		for x in names:
			if when == "en línea":
				self.en_linea(x, "AR", 200)
			else:
				self.documento(x, "AR", date_of_birth="1980-05-06", visa_number="UTV1", address_line="UT Calle 1")
		guest = self.ficha(names[0])
		guest_documents.save_guest_profile(guest, {"vip": 1, "guest_notes": "UT alergia"})
		for kind in ("id", "visa", "photo"):
			guest_documents.save_guest_file(guest, kind, photo())
		kept = ["vip", "guest_notes", "visa_number", "nationality", "address_line"]
		had = frappe.db.get_value("Guest", guest, kept)
		files = [self.foto(names[0], f) for f in ("id_file", "visa_file", "photo")]
		self.assertTrue(all(files))
		if when == "en casa":
			self.entran(names)
		for i, x in enumerate(names):
			self.documento(x, "AR", id_number="UTAR70009")
			births = [str(frappe.db.get_value("Guest", self.ficha(n), "date_of_birth") or "") for n in names]
			self.assertEqual(births, ["", "" if i else "1980-05-06"] if when != "en línea" else ["", ""])
			self.assertEqual([self.total(n) for n in names], [ABROAD, ABROAD])
			for n in names:
				self.assertEqual(frappe.db.get_value("Guest", self.ficha(n), kept), had)
				self.assertEqual([self.foto(n, f) for f in ("id_file", "visa_file", "photo")], files)
		if when != "en casa":
			self.assertEqual(self.entran(names), [ABROAD, ABROAD])
		print("70A corregida", when, [self.total(n) for n in names], self.fichas())
		self.assertEqual((self.fichas(), self.ficha(names[0])), (1, self.ficha(names[1])))

	def test_la_ficha_que_algo_enlaza_se_queda_sin_documento_ni_fotos(self):
		one, two = self.grupo()
		left = self.ficha(one)
		self.documento(one, "AR")
		frappe.get_doc({"doctype": "Lost And Found Item", "property": PROP, "guest": left, "item_name": "UT paraguas",
		                "item_description": "UT paraguas", "found_on": TODAY, "found_date": TODAY}).insert(
			ignore_permissions=True, ignore_mandatory=True)
		api.upload_guest_document(left, "id", photo())
		self.documento(two, "AR")
		self.assertNotEqual(self.ficha(two), left)
		self.assertTrue(frappe.db.exists("Guest", left))
		cleared = ["id_file", "id_number", "nationality", "uy_document_country"]
		self.assertFalse(any(frappe.db.get_value("Guest", left, cleared)))
		self.assertFalse(frappe.db.exists("File", {"attached_to_doctype": "Guest", "attached_to_name": left}))
		self.assertTrue(self.foto(two))

	def test_la_ficha_con_un_comentario_del_hotel_se_queda_sin_documento_ni_fotos(self):
		"""70F: lo que alguien escribió en la cronología de la ficha vieja se borraba con ella."""
		one, two = self.grupo()
		left = self.ficha(one)
		self.documento(one, "AR")
		note = frappe.get_doc("Guest", left).add_comment("Comment", "UT llega tarde").name
		api.upload_guest_document(left, "id", photo())
		self.documento(two, "AR")
		self.assertNotEqual(self.ficha(two), left)
		self.assertTrue(frappe.db.exists("Guest", left))
		self.assertTrue(frappe.db.exists("Comment", note))
		self.assertFalse(any(frappe.db.get_value("Guest", left, ["id_file", "id_number", "nationality", "uy_document_country"])))
		self.assertFalse(frappe.db.exists("File", {"attached_to_doctype": "Guest", "attached_to_name": left}))
		self.assertTrue(self.foto(two))

	def test_otra_persona_no_se_lleva_la_visa_el_retrato_ni_el_nacimiento(self):
		"""Con otro país, lo que es de la persona se queda; las notas y el VIP del hotel van con las dos."""
		one, two = self.grupo()
		for x in (one, two):
			self.documento(x, "AR", date_of_birth="1980-05-06", visa_number="UTV1")
		guest_documents.save_guest_profile(self.ficha(one), {"vip": 1, "guest_notes": "UT alergia"})
		guest_documents.save_guest_file(self.ficha(one), "photo", photo())
		self.documento(two, "UY")
		seen = ["vip", "guest_notes", "date_of_birth", "visa_number", "photo"]
		self.assertEqual(frappe.db.get_value("Guest", self.ficha(two), seen), (1, "UT alergia", None, None, None))
		self.assertEqual((self.total(one), self.total(two)), (ABROAD, HOME))

	def test_el_enlace_de_la_segunda_responde_por_la_principal_con_otro_telefono(self):
		one, two = self.web()
		group = frappe.db.get_value("Reservation", one, "group_booking")
		main = frappe.db.get_value("Group Booking", group, "master_reservation")
		other = two if main == one else one
		self.documento(main, "AR")
		self.telefono(other)
		self.assertNotEqual(self.ficha(one), self.ficha(two))
		self.assertEqual(public_api._standing_main(frappe.get_doc("Reservation", other)).name, main)

	def test_corregir_el_numero_en_casa_no_cambia_el_iva_de_ninguna(self):
		"""Una persona en dos habitaciones, ya en casa: se corrige su número en una y luego en la otra."""
		names = self.grupo()
		for x, room in zip(names, self.rooms, strict=False):
			self.documento(x, "AR")
			api.upload_id_document(x, photo())
			api.check_in(x, room=room)
		for x in names:
			checkin.save_guest_details(x, id_type="Passport", id_number="UTAR70009", nationality="Argentine")
			self.assertEqual([self.total(n) for n in names], [ABROAD, ABROAD])
			self.assertEqual(self.factura(x), ("UTAR70009", "AR"))
		self.assertEqual(self.ficha(names[0]), self.ficha(names[1]))

	def test_quien_vuelve_otro_dia_es_la_misma_ficha(self):
		phone = self.phone()
		one, two = self.directa(phone), self.directa(phone, start=3)  # sale y vuelve a entrar ese día: no coinciden
		self.documento(one, "AR")
		self.documento(two, "AR")
		self.assertEqual((self.fichas(), self.ficha(one)), (1, self.ficha(two)))
		self.telefono(two)
		self.assertEqual((self.fichas(), self.total(one), self.total(two)), (1, ABROAD, ABROAD))

	# --- (87B) la otra estadía ya salió, o quien reservó no se aloja ---

	OTRO = {"AR": {**DOCS["AR"], "id_number": "UTAR55432"}, "letra": {**DOCS["AR"], "id_number": "UTAR70007"}, "UY": DOCS["UY"]}
	MINE = ["id_type", "id_number", "gender", "date_of_birth", "nationality", "uy_document_country", "id_file"]

	def suyo(self, x: str) -> tuple:
		return self.ficha(x), frappe.db.get_value("Guest", self.ficha(x), self.MINE)

	def con_su_foto(self, names: list[str]) -> None:
		"""Todas con el documento del mismo extranjero, su sexo, su nacimiento y su foto en la ficha."""
		for x in names:
			self.documento(x, "AR", gender="Male", date_of_birth="1971-07-07")
		guest_documents.save_guest_file(self.ficha(names[0]), "id", photo())
		self.assertEqual(len({self.ficha(x) for x in names}), 1)

	def sale(self, x: str) -> None:
		frappe.db.set_value("Reservation", x, "status", "Checked Out")

	def cobrada_como(self, x: str) -> str:
		return residence.charged_as(frappe.get_doc("Reservation", x))

	def test_la_que_ya_salio_conserva_su_documento_su_iva_y_su_factura(self):
		for born in (self.grupo, self.directas):
			for doc in self.OTRO:
				for inside in (False, True):
					with self.subTest(born=born.__name__, doc=doc, inside=inside):
						self.deshecho(self.ya_salio, born, doc, inside)

	def ya_salio(self, born, doc: str, inside: bool) -> None:
		one, two = born()
		self.con_su_foto([one, two])
		self.entran([one, two] if inside else [one])
		self.sale(one)
		was = self.suyo(one)
		given = self.OTRO[doc]
		checkin.save_guest_details(two, **given)
		if not inside:
			api.check_in(two, room=self.rooms[1])
		self.assertEqual(self.suyo(one), was)
		self.assertEqual((self.total(one), self.total(two)), (ABROAD, HOME if doc == "UY" else ABROAD))
		self.assertEqual((self.factura(one), self.cobrada_como(one)), (("UTAR70001", "AR"), "No reside en Uruguay"))
		self.assertEqual(self.factura(two), (given["id_number"], "UY" if doc == "UY" else "AR"))
		self.assertNotEqual(self.ficha(two), was[0])
		self.assertFalse(any(frappe.db.get_value("Guest", self.ficha(two), ["gender", "date_of_birth"])))

	def test_la_que_salio_sin_numero_no_se_queda_con_el_de_la_otra(self):
		for where in ("check-in", "en línea"):
			with self.subTest(where=where):
				self.deshecho(self.salio_sin_numero, where)

	def salio_sin_numero(self, where: str) -> None:
		one, two = self.grupo()
		shared = {"id_type": "Passport", "nationality": "Argentine", "uy_document_country": "Argentina", "gender": "Male"}
		frappe.db.set_value("Guest", self.ficha(one), shared)
		self.entran([one])
		self.sale(one)
		if where == "check-in":
			self.documento(two, "AR")
		else:
			self.en_linea(two, "AR", 90)
		self.assertNotEqual(self.ficha(one), self.ficha(two))
		self.assertEqual([frappe.db.get_value("Guest", self.ficha(x), "id_number") for x in (one, two)], [None, "UTAR70001"])
		self.assertFalse(any(frappe.db.get_value("Guest", self.ficha(x), "gender") for x in (one, two)))
		self.assertEqual((self.total(one), self.total(two)), (HOME, ABROAD if where == "check-in" else HOME))

	def test_con_la_factura_de_la_que_salio_ya_emitida_no_se_mueve_nada(self):
		"""Ni la factura ni su importe; su nota de crédito va contra ella, y la que se haga después sigue a su nombre."""
		for doc in self.OTRO:
			with self.subTest(doc=doc):
				self.deshecho(self.ya_facturada, doc)

	def ya_facturada(self, doc: str) -> None:
		one, two = self.grupo()
		self.con_su_foto([one, two])
		self.entran([one, two])
		mov = caja.save_movement(json.dumps({"reservation": one, "amount": "480.00", "currency": "USD", "resident": "No",
		                                     "payment_method": "Efectivo", "virtual_card": "No"}))["name"]
		factura.generate(mov, json.dumps({"address": "UT Calle 1", "city": "UT", "state": "UT", "address_country": "AR"}))
		self.sale(one)

		def issued():
			return frappe.get_all("UY CFE", {"movement": mov}, ["name", "core_cfe_id", "status", "total", "lines_json", "request_json",
			                                                    "document_copy"], order_by="creation asc")
		was = issued(), self.suyo(one), self.total(one), frappe.db.get_value("UY Cash Movement", mov, ["amount", "invoice_state"])
		self.assertIn("UTAR70001", was[0][0].request_json)
		checkin.save_guest_details(two, **self.OTRO[doc])
		self.assertEqual((issued(), self.suyo(one), self.total(one),
		                  frappe.db.get_value("UY Cash Movement", mov, ["amount", "invoice_state"])), was)
		self.assertEqual(self.total(two), HOME if doc == "UY" else ABROAD)
		out = factura.credit_note(mov, "480.00", "UT anulada", "0")
		self.assertEqual([n["amount"] for n in out["credit_notes"]], ["480.00"])
		self.assertEqual(frappe.db.get_value("UY CFE", {"movement": mov, "kind": "Credit note"}, "references_cfe"), was[0][0].name)
		buyer = factura.preview(mov)["buyer"]
		self.assertEqual((buyer["doc"], buyer["country"]), ("UTAR70001", "AR"))

	def test_quien_se_va_antes_y_vuelve_dentro_de_aquellas_noches(self):
		"""La reserva que dejó conserva su salida, así que comparten noche: con su número, la misma ficha con todo; con una letra
		corregida u otro pasaporte, una suya, y ninguna de las dos estadías cambia de IVA ni de factura."""
		for doc, given in (("mismo", DOCS["AR"]), ("letra", self.OTRO["letra"]), ("otro", self.OTRO["AR"])):
			with self.subTest(doc=doc):
				self.deshecho(self.vuelve_antes, doc, given)

	def vuelve_antes(self, doc: str, given: dict) -> None:
		phone = self.phone()
		one = self.directa(phone)
		self.con_su_foto([one])
		self.entran([one])
		self.sale(one)
		was = self.suyo(one)
		two = self.directa(phone, start=1, nights=2)
		self.assertEqual(self.ficha(two), was[0])
		checkin.save_guest_details(two, **given)
		self.at(d(1), "kamra.folio", "kamra.business_date", "kamra.api", "kamra.ledger", "kamra.checkin")
		frappe.db.set_value("Property", PROP, "business_date", d(1))
		api.check_in(two, room=self.rooms[1])
		self.assertEqual(self.suyo(one), was)
		self.assertEqual((self.total(one), self.total(two)), (ABROAD, 320.0))
		self.assertEqual((self.factura(one), self.factura(two)), (("UTAR70001", "AR"), (given["id_number"], "AR")))
		self.assertEqual(self.ficha(two) == was[0], doc == "mismo")

	def test_el_cambio_de_habitacion_con_otra_reserva_no_separa(self):
		"""Una acaba el día en que empieza la otra: no comparten noche. Una sola ficha, y el IVA de las dos, el mismo."""
		for doc, given in (("mismo", DOCS["AR"]), ("letra", self.OTRO["letra"]), ("otro", self.OTRO["AR"])):
			with self.subTest(doc=doc):
				self.deshecho(self.cambia_de_habitacion, doc, given)

	def cambia_de_habitacion(self, doc: str, given: dict) -> None:
		phone = self.phone()
		one, two = self.directa(phone, nights=1), self.directa(phone, start=1, nights=2)
		self.con_su_foto([one, two])
		self.entran([one])
		self.sale(one)
		checkin.save_guest_details(two, **given)
		self.assertEqual((self.fichas(), self.ficha(one)), (1, self.ficha(two)))
		self.assertEqual((self.total(one), self.total(two)), (160.0, 320.0))
		self.assertEqual(frappe.db.get_value("Guest", self.ficha(two), "gender"), None if doc == "otro" else "Male")
		self.assertEqual((self.factura(two), self.cobrada_como(one)), ((given["id_number"], "AR"), "No reside en Uruguay"))

	def test_quien_reservo_y_no_se_aloja_no_deja_su_sexo_ni_su_nacimiento(self):
		for doc in ("AR", "UY"):
			for left in (False, True):
				with self.subTest(doc=doc, left=left):
					self.deshecho(self.no_se_aloja, doc, left)

	def no_se_aloja(self, doc: str, left: bool) -> None:
		one, two = self.grupo()
		self.con_su_foto([one, two])
		checkin.save_guest_details(one, **{**DOCS["AR"], "id_number": "UTRITA900"}, gender="Female", date_of_birth="1990-02-03")
		self.entran([one])
		if left:
			self.sale(one)
		was = self.suyo(one)
		checkin.save_guest_details(two, **self.OTRO[doc])
		self.assertEqual(self.suyo(one), was)
		self.assertEqual(frappe.db.get_value("Guest", self.ficha(two), ["id_number", "gender", "date_of_birth"]),
		                 (self.OTRO[doc]["id_number"], None, None))
		self.assertTrue(self.foto(two))
		self.assertEqual((self.total(one), self.total(two)), (ABROAD, WANT[doc]))

	def test_por_el_enlace_otro_documento_no_hereda_el_pais_del_anterior(self):
		"""(88E) El enlace no pregunta el país: con el pasaporte argentino en la ficha, una cédula uruguaya entraba a 480 en vez
		de 528, y al revés. El de antes solo vale para su documento; con otro, el check-in lo pide si el tipo no lo dice."""
		ar, uy, nobody = DOCS["AR"], DOCS["UY"], {**DOCS["AR"], "id_number": None}
		other = {**ar, "id_number": "UTAR55432"}
		# lo que hay en la ficha, lo que escribe, el país de verdad, y si el check-in lo pide (sola, compartida)
		for case, had, given, country, asked in (
			("cédula uruguaya", ar, uy, "UY", (False, False)),
			("cédula uruguaya, con la nacionalidad de antes", ar, {**uy, "nationality": "Argentine"}, "UY", (True, True)),
			("pasaporte uruguayo, con la nacionalidad de antes", ar, {**other, "id_number": "UTUY31415"}, "UY", (True, True)),
			("otro pasaporte argentino", ar, other, "AR", (True, True)),
			("pasaporte argentino por la cédula uruguaya", uy, ar, "AR", (True, True)),
			("el primer número de la ficha", nobody, uy, "UY", (False, False)),
			("una letra corregida", ar, {**ar, "id_number": "UTAR70007"}, "AR", (False, True)),
			("el mismo", ar, ar, "AR", (False, False)),
		):
			for shared in (False, True):
				with self.subTest(case=case, shared=shared):
					self.deshecho(self.por_el_enlace, had, given, country, asked[shared], shared)

	def por_el_enlace(self, had: dict, given: dict, country: str, asked: bool, shared: bool) -> None:
		one, two = self.grupo() if shared else (None, self.directa(self.phone()))
		frappe.db.set_value("Guest", self.ficha(two), {**had, "uy_document_country": had["residence_country"]})
		was = self.suyo(one) if shared else None
		with patch.dict(DOCS, X=given):
			self.en_linea(two, "X", 90)
		self.assertEqual(self.total(two), HOME)  # lo reservado: el enlace no cambia el importe
		self.assertEqual(residence.desk_residence(two)["missing"], asked)
		if asked:
			with self.assertRaises(residence.ResidenceRequiredError):
				api.check_in(two, room=self.rooms[1])
			checkin.save_guest_details(two, residence_country={"AR": "Argentina", "UY": "Uruguay"}[country])
		api.check_in(two, room=self.rooms[1])
		self.assertEqual(self.total(two), WANT[country])
		self.assertEqual(self.factura(two), (given["id_number"], country))
		if shared:
			self.assertEqual((self.total(one), frappe.db.get_value("Guest", self.ficha(one), "uy_document_country")), (HOME, was[1][5]))

	def test_quien_vuelve_sin_reserva_con_otro_documento_no_hereda_el_pais(self):
		"""(88E) La llegada sin reserva tampoco pregunta el país: con la cédula, el check-in que la sigue cobraba 480."""
		phone = self.phone()
		one = self.directa(phone)
		self.con_su_foto([one])
		frappe.db.set_value("Reservation", one, {"check_in_date": d(-300), "check_out_date": d(-297), "status": "Checked Out"})
		two = api.walk_in(property=PROP, room_type=self.rt, room=self.rooms[2], check_out_date=d(3), guest_name=NAME, phone=phone,
		                  guest=self.ficha(one), adults=2, id_type="National ID", id_number="70000702", nationality="Uruguayan",
		                  tax_resident="1", defer_check_in=1)["reservation"]
		self.assertEqual(self.ficha(two), self.ficha(one))
		checkin.price_by_document(two)
		api.check_in(two, room=self.rooms[2])
		self.assertEqual((self.total(two), self.factura(two)), (HOME, ("70000702", "UY")))

	def test_solo_el_contacto_no_separa_a_nadie(self):
		one, two = self.grupo()
		self.telefono(one)
		checkin.save_guest_details(two, email="otra-ut@example.com", address_line="UT Calle 1", city="UT")
		self.assertEqual((self.fichas(), self.ficha(one)), (1, self.ficha(two)))

	def test_la_de_mostrador_no_pisa_el_documento_de_la_que_ya_estaba(self):
		phone = self.phone()
		one = self.directa(phone)
		self.documento(one, "AR")
		frappe.db.set_value("Guest", self.ficha(one), {"blacklisted": 0, "guest_notes": "UT nota"})
		frappe.db.set_value("Reservation", one, "creation", "2031-03-01 10:00:00")
		out = api.walk_in(property=PROP, room_type=self.rt, room=self.rooms[2], check_out_date=d(3), guest_name=NAME,
		                  phone=phone, adults=2, id_type="National ID", id_number="70000702", nationality="Uruguayan",
		                  tax_resident="1")
		self.telefono(one)
		self.assertEqual((self.total(one), self.total(out["reservation"])), (ABROAD, HOME))
		self.assertEqual((self.factura(one)[0], self.factura(out["reservation"])[0]), ("UTAR70001", "70000702"))
