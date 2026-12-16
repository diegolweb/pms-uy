"""Los campos propios del hotel en la ficha de la empresa: la constancia del MINTUR y el domicilio fiscal (HR-495).

El domicilio fiscal (dirección y ciudad) lo pide la ley en toda e-Factura. Se escribe la primera vez en «Generar factura»
(`caja.factura`) o en «Empresas»; `fiscal_address` es la única que lo lee.

La agencia de viajes inscripta en el MINTUR con su constancia vigente (HR-236, D-HR-74 pregunta 11).

El estudio (24-11): una agencia que «presenta su constancia vigente» no paga IVA por las noches fuera de la alta
temporada (services/core/config/iva-rules.uy.yaml, `hospedaje_fuera_temporada`, comprador `mintur_agency`); dentro de
ella, el 10 %, como cualquier residente. Cualquier otro RUT, el 10 % todo el año.

Recepción lo guarda en la ficha de la empresa (`Corporate Account`, de Kamra) con dos campos de este módulo: la
constancia adjunta y hasta cuándo vale. La empresa cuenta como agencia solo con los dos y un RUT válido (D-S236-1); la
vigencia se mide noche a noche, la noche del vencimiento incluida (D-S236-2), igual en core (`buyerOf` de
services/core/src/fiscal/iva/engine.ts) que al reservar (`uy_tax.booking_room_rate`).

`constancia_until` es la única que lee esos campos: la usan la factura (`connector.guest_inputs`, que la manda a core
en `buyer.mintur_agency.constancia_valid_until`) y el IVA de cada noche al reservar (`booking.residence`).
"""

from __future__ import annotations

import frappe
from frappe.utils import getdate

from kamra_uy.fiscal import model

MODULE = "Kamra UY"
DOCTYPE = "Corporate Account"
CONSTANCIA = "uy_mintur_constancia"
VALID_UNTIL = "uy_mintur_valid_until"
ADDRESS = "uy_fiscal_address"
CITY = "uy_fiscal_city"

_DESCRIPTION = ("Solo para una agencia de viajes inscripta en el MINTUR. Con la constancia adjunta y la fecha hasta la "
                "que vale, la agencia no paga IVA por las noches fuera de la temporada alta hasta esa fecha (dentro de "
                "ella, el 10 %). Sin las dos, paga como cualquier empresa.")

FIELDS = {
	DOCTYPE: [
		# lo que admite el CFE: 70 y 30 caracteres (A-C64 y A-C65)
		{"fieldname": ADDRESS, "label": "Domicilio fiscal (está en la constancia de RUT)", "fieldtype": "Data",
		 "length": 70, "insert_after": "gstin", "module": MODULE},
		{"fieldname": CITY, "label": "Ciudad", "fieldtype": "Data", "length": 30, "insert_after": ADDRESS,
		 "module": MODULE},
		{"fieldname": CONSTANCIA, "label": "Constancia del MINTUR (agencia de viajes)", "fieldtype": "Attach",
		 "insert_after": CITY, "module": MODULE, "no_copy": 1, "print_hide": 1, "description": _DESCRIPTION},
		{"fieldname": VALID_UNTIL, "label": "Constancia del MINTUR vigente hasta", "fieldtype": "Date",
		 "insert_after": CONSTANCIA, "module": MODULE, "no_copy": 1, "print_hide": 1, "description": _DESCRIPTION},
	],
}


# HR-465: los mismos, en la ficha de «Empresas» de Kamra (`uruguay.company_fields`), que no pinta los campos propios
FORM = [
	{"field": ADDRESS, "type": "data",
	 "labels": {"es": "Domicilio fiscal (está en la constancia de RUT)",
	            "pt": "Domicílio fiscal (está no certificado de RUT)",
	            "en": "Tax address (it is on the RUT certificate)"}},
	{"field": CITY, "type": "data", "labels": {"es": "Ciudad", "pt": "Cidade", "en": "City"}},
	{"field": CONSTANCIA, "type": "file",
	 "labels": {"es": "Constancia del MINTUR (agencia de viajes)", "pt": "Certificado do MINTUR (agência de viagens)",
	            "en": "MINTUR certificate (travel agency)"},
	 "hints": {"es": "Solo para una agencia de viajes inscripta en el MINTUR. Con la constancia y su fecha no paga IVA "
	                 "fuera de la temporada alta; sin las dos, paga como cualquier empresa.",
	           "pt": "Só para uma agência de viagens inscrita no MINTUR. Com o certificado e a data dele, não paga IVA "
	                 "fora da alta temporada; sem os dois, paga como qualquer empresa.",
	           "en": "Only for a travel agency registered with MINTUR. With the certificate and its date it pays no VAT "
	                 "outside the high season; without both it pays as any company."}},
	{"field": VALID_UNTIL, "type": "date",
	 "labels": {"es": "Constancia del MINTUR vigente hasta", "pt": "Certificado do MINTUR válido até",
	            "en": "MINTUR certificate valid until"}},
]


def ensure_fields() -> None:
	"""Crea o pone al día los campos de la Corporate Account (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


def _has_fields() -> bool:
	meta = frappe.get_meta(DOCTYPE)
	return meta.has_field(CONSTANCIA) and meta.has_field(VALID_UNTIL)


def _has_address_fields() -> bool:
	meta = frappe.get_meta(DOCTYPE)
	return meta.has_field(ADDRESS) and meta.has_field(CITY)


def fiscal_address(company: str | None) -> dict:
	"""El domicilio fiscal de la ficha, como lo lleva el comprador de `caja.factura`: {address, city}, o vacío."""
	if not company or not _has_address_fields():
		return {}
	row = frappe.db.get_value(DOCTYPE, company, [ADDRESS, CITY], as_dict=True)
	return {"address": row[ADDRESS], "city": row[CITY]} if row else {}


def save_fiscal_address(company: str, address: str, city: str) -> None:
	if _has_address_fields():
		frappe.db.set_value(DOCTYPE, company, {ADDRESS: address, CITY: city})


def constancia_until(company: str | None) -> str | None:
	"""La fecha (AAAA-MM-DD) hasta la que vale la constancia del MINTUR de la empresa, si tiene RUT válido, la
	constancia adjunta y la fecha. Si le falta cualquiera de las tres (o no existe), None: paga como cualquier empresa."""
	if not company or not _has_fields():
		return None
	row = frappe.db.get_value(DOCTYPE, company, ["gstin", CONSTANCIA, VALID_UNTIL], as_dict=True)
	if not row or not (row.get(CONSTANCIA) or "").strip() or not row.get(VALID_UNTIL):
		return None
	if not model.valid_rut("".join(ch for ch in (row.get("gstin") or "") if ch.isdigit())):
		return None
	return getdate(row.get(VALID_UNTIL)).isoformat()
