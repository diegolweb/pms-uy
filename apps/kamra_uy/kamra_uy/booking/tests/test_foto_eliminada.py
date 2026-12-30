"""85D: eliminar la foto del documento de un huésped que ya entró no mueve ningún importe, ni entonces ni al guardar la
reserva después; antes del check-in, la foto que falta suma el IVA como siempre. Con el banco de
test_huesped_compartido: 480 sin IVA, 528 con él."""

import itertools
import json
from unittest.mock import patch

import frappe
from frappe.utils import flt
from kamra import api, checkin, guest_documents, id_documents
from kamra.tests.audit_fixtures import TODAY, d, make_room

from kamra_uy.booking import residence
from kamra_uy.booking.tests import test_huesped_compartido as banco
from kamra_uy.booking.tests.test_huesped_compartido import ABROAD, HOME, photo
from kamra_uy.caja import api as caja
from kamra_uy.caja import factura, saldo
from kamra_uy.caja.tests import test_factura as caja_banco
from kamra_uy.fiscal import connector
from kamra_uy.payments.tests.fixtures import PROP
from kamra_uy.pure import uy_tax


class TestFotoEliminada(banco.TestHuespedCompartido):
	phones = 500

	def alojada(self, where: str) -> str:
		x = self.directa(self.phone())
		self.documento(x, "AR")
		self.sube(x, where)
		api.check_in(x, room=self.rooms[0])
		self.assertEqual(self.total(x), ABROAD)
		return x

	def sube(self, x: str, where: str, shade: int = 200) -> None:
		if where == "reserva":
			api.upload_id_document(x, photo(shade))
		else:
			guest_documents.save_guest_file(frappe.db.get_value("Reservation", x, "guest"), "id", photo(shade))

	def elimina(self, x: str, where: str) -> None:
		if where == "reserva":
			id_documents.remove_stay_document(x)
		else:
			guest_documents.remove_guest_file(frappe.db.get_value("Reservation", x, "guest"), "id")

	def dinero(self, x: str) -> tuple:
		frappe.local.document_cache = {}
		res = frappe.get_doc("Reservation", x)
		folios = frappe.get_all("Folio", {"reservation": x}, ["name", "status", "charges_total", "payments_total", "balance"],
		                        order_by="name asc")
		cargos = frappe.get_all("Folio Charge", {"parent": ("in", [f.name for f in folios])},
		                        ["name", "amount", "total"], order_by="name asc") if folios else []
		return (flt(res.amount_before_tax, 2), flt(res.tax_amount, 2), flt(res.amount_after_tax, 2),
		        [(str(n.stay_date), n.rate, n.gst_rate) for n in res.night_rates], folios, cargos,
		        residence.charged_as(res), caja._defaults(res)["resident"])

	def test_alojado_y_con_factura_los_importes_siguen_iguales(self):
		for where in ("reserva", "ficha"):
			with self.subTest(where=where):
				self.deshecho(self.sin_foto, where)

	def sin_foto(self, where: str) -> None:
		x = self.alojada(where)
		mov = caja.save_movement(json.dumps({"reservation": x, "amount": "10.00", "currency": "USD",
		                                     "payment_method": "Efectivo", "resident": "No", "virtual_card": "No"}))["name"]
		bill = factura.preview(mov)
		self.assertEqual((bill["buyer"]["doc"], bill["buyer"]["country"]), ("UTAR70001", "AR"))
		was = self.dinero(x)
		self.elimina(x, where)
		res = frappe.get_doc("Reservation", x)
		self.assertIsNone(connector.document_copy(res, frappe.db.get_value("Guest", res.guest, "id_file")))
		self.assertEqual(self.dinero(x), was)
		self.assertIsNone(residence.desk_residence(x)["photo_missing_tax"])
		self.assertEqual(factura.preview(mov), bill)
		# lo que vuelve a preguntar el IVA con el huésped en casa: corregir su documento, y una noche más
		checkin.save_guest_details(x, id_number="UTAR70009")
		self.assertEqual(self.dinero(x)[:3], was[:3])
		api.amend_stay(x, d(0), d(4), confirm_price=1)
		self.assertEqual(self.total(x), 640)
		# la buena, y todo sigue igual; quitada otra vez, también
		for step in (lambda: self.sube(x, where, 90), lambda: self.elimina(x, where)):
			step()
			self.assertEqual(self.total(x), 640)

	def test_quien_pago_el_iva_lo_sigue_pagando(self):
		"""Entró sin foto y pagó el IVA: la que se sube y se quita después no se lo devuelve dos veces ni se lo cobra otra."""
		x = self.directa(self.phone())
		self.documento(x, "AR")
		api.check_in(x, room=self.rooms[0])
		self.assertEqual(self.total(x), HOME)
		self.sube(x, "reserva")
		self.assertEqual(self.total(x), ABROAD)
		self.elimina(x, "reserva")
		self.assertEqual(self.total(x), ABROAD)

	def test_la_de_un_uruguayo_no_exime_al_que_luego_es_extranjero(self):
		"""Se elimina la foto de un documento uruguayo, o el extranjero resulta uruguayo: si al final es extranjero, su foto
		hace falta como a cualquiera."""
		x = self.directa(self.phone())
		self.documento(x, "UY")
		self.sube(x, "reserva")
		api.check_in(x, room=self.rooms[0])
		self.elimina(x, "reserva")
		self.assertEqual(self.total(x), HOME)
		for step in (lambda: None, lambda: (self.sube(x, "reserva"), self.elimina(x, "reserva"), self.documento(x, "UY"))):
			step()
			self.documento(x, "AR")
			self.assertEqual((self.total(x), residence.desk_residence(x)["photo_missing_tax"]), (HOME, HOME - ABROAD))

	def test_antes_del_check_in_la_foto_que_falta_suma_como_siempre(self):
		x = self.directa(self.phone())
		self.documento(x, "AR")
		self.sube(x, "reserva")
		was = self.dinero(x)
		self.assertIsNone(residence.desk_residence(x)["photo_missing_tax"])
		self.elimina(x, "reserva")
		self.assertEqual(self.dinero(x), was)
		self.assertEqual(residence.desk_residence(x)["photo_missing_tax"], HOME - ABROAD)
		api.check_in(x, room=self.rooms[0])
		self.assertEqual(self.total(x), HOME)

	def test_con_el_check_in_deshecho_se_pide_otra_vez(self):
		x = self.alojada("reserva")
		self.elimina(x, "reserva")
		self.assertTrue(frappe.db.get_value("Reservation", x, connector.PHOTO_DELETED))
		frappe.db.set_value("Reservation", x, "checked_in_at", f"{TODAY} 15:00:00")
		api.reverse_check_in(x, "UT")
		self.assertFalse(frappe.db.get_value("Reservation", x, connector.PHOTO_DELETED))
		self.assertEqual(residence.desk_residence(x)["photo_missing_tax"], HOME - ABROAD)
		api.check_in(x, room=self.rooms[0])
		self.assertEqual(self.total(x), HOME)


class TestFotoConFacturaEmitida(caja_banco.TestFactura):
	"""85F: con la factura ya emitida (y su nota de crédito), en casa o ya fuera, en temporada o no: 200 sin IVA."""

	TOTAL = "200.00"

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Property", PROP, "id_retention", "Store")
		frappe.clear_document_cache("Property", PROP)

	def test_ni_la_factura_ni_el_saldo_ni_los_importes_cambian(self):
		cases = itertools.product(("reserva", "ficha"), (False, True), (True, False), (None, "50.00", self.TOTAL))
		for n, (where, left, season, note) in enumerate(cases):
			with self.subTest(where=where, left=left, season=season, note=note):
				self.core = caja_banco.KeyedCore()
				if not season:
					self.core.season = set()
				frappe.db.savepoint("ut_85f")
				try:
					with patch.object(connector, "_session", return_value=self.core), \
							patch.object(uy_tax.turismo, "en_alta_temporada", return_value=season):
						self.emitida(f"UYF-85{n}", where, left, note)
				finally:
					frappe.db.rollback(save_point="ut_85f")
					frappe.local.document_cache = {}

	def emitida(self, room: str, where: str, left: bool, note: str | None) -> None:
		x = self.booking(uy_document_country="Argentina", id_type="Passport", id_number="AB123456")
		guest = frappe.db.get_value("Reservation", x, "guest")
		frappe.db.set_value("Reservation", x, residence.FIELD, uy_tax.NON_RESIDENT)
		if where == "reserva":
			api.upload_id_document(x, photo())
		else:
			guest_documents.save_guest_file(guest, "id", photo())
		api.check_in(x, room=make_room(PROP, self.rt, room))
		mov = self.movement(x, self.TOTAL, self.proposed(x))["name"]
		inv = self.generate(mov, buyer=caja_banco.HOME)["invoice"]
		self.assertEqual((inv["state"], inv["cfe_type"], inv["total"]), ("issued", factura.EXPORT_CONSUMER_TYPE, self.TOTAL))
		first = self.sent()[-1][0]
		if left:
			frappe.db.set_value("Property", PROP, "business_date", d(2))
			frappe.clear_document_cache("Property", PROP)
			saldo.settle_for_checkout(x)  # como el diálogo de check-out: el día previsto, Caja salda antes de la salida
			api.check_out(x)
		if note:
			self.as_user(caja_banco.ADMIN_USER, factura.credit_note, mov, note, "UT", "0")
		was, calls = self.todo(x, mov), len(self.core.calls)
		self.assertEqual([len(f) for f in was["copias"]], [1] + [0] * bool(note))  # la factura, con su copia unida
		self.assertEqual(was["residente"], "No")

		if where == "reserva":
			id_documents.remove_stay_document(x)
		else:
			guest_documents.remove_guest_file(guest, "id")
		self.assertIsNone(frappe.db.get_value("Reservation", x, "id_document") or frappe.db.get_value("Guest", guest, "id_file"))
		self.assertEqual(self.todo(x, mov), was)
		frappe.get_doc("Reservation", x).save(ignore_permissions=True)
		frappe.get_doc("Guest", guest).save(ignore_permissions=True)
		self.assertEqual(self.todo(x, mov), was)
		self.assertEqual([c for c in self.core.calls[calls:] if "/cfe" in c[1]], [])  # nada nuevo a core

		# lo que se haga después: acreditarla entera y facturar otra vez sale igual que la primera
		if note != self.TOTAL:
			rest = f"{float(self.TOTAL) - float(note or 0):.2f}"
			self.as_user(caja_banco.ADMIN_USER, factura.credit_note, mov, rest, "UT", "0")
		again = self.generate(mov, buyer=caja_banco.HOME)["invoice"]
		self.assertEqual((again["state"], again["cfe_type"], again["total"]), (inv["state"], inv["cfe_type"], inv["total"]))
		same = ("lines", "buyer", "currency", "fx_rate")
		self.assertEqual({k: self.sent()[-1][0].get(k) for k in same}, {k: first.get(k) for k in same})
		now = self.todo(x, mov)
		self.assertEqual(now["copias"][0], was["copias"][0])  # y la primera sigue con su copia
		self.assertEqual({k: v for k, v in now.items() if k in ("reserva", "noches", "cuenta", "residente")},
		                 {k: v for k, v in was.items() if k in ("reserva", "noches", "cuenta", "residente")})

	def todo(self, x: str, mov: str) -> dict:
		frappe.local.document_cache = {}
		res = frappe.get_doc("Reservation", x)
		rows = self.rows(mov)
		for r in rows:
			r.pop("modified")
		folios = frappe.get_all("Folio", {"reservation": x}, ["name", "status", "charges_total", "payments_total", "balance"],
		                        order_by="name asc")
		lines = [frappe.get_all(t, {"parent": ("in", [f.name for f in folios])}, ["*"], order_by="name asc")
		         for t in ("Folio Charge", "Folio Payment")]
		copies = [[(f.file_url, frappe.get_doc("File", f.name).get_content()) for f in frappe.get_all(
			"File", {"attached_to_doctype": "UY CFE", "attached_to_name": r.name}, ["name", "file_url"])] for r in rows]
		return {"reserva": (res.amount_before_tax, res.tax_amount, res.amount_after_tax, res.advance_paid),
		        "noches": [(str(n.stay_date), n.rate, n.gst_rate) for n in res.night_rates], "cuenta": (folios, lines),
		        "residente": self.proposed(x), "cobrado": residence.charged_as(res), "cfe": rows, "copias": copies,
		        "movimiento": self.seen(mov), "falta": residence.desk_residence(x)["photo_missing_tax"]}


# de las clases de al lado, su sitio y lo que hacen las pantallas; sus pruebas corren en su módulo
for _c, _base in ((TestFotoEliminada, banco.TestHuespedCompartido), (TestFotoConFacturaEmitida, caja_banco.TestFactura)):
	for _n in [n for n in dir(_base) if n.startswith("test_")]:
		setattr(_c, _n, None)
del _c, _base  # o el cargador las corre aquí otra vez
