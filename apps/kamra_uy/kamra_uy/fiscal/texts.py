"""Textos del conector fiscal (HR-28). Los que ve un huésped o recepción están aprobados: el fundador aprobó todos los
textos el 22-11 (D-HR-48, HR-282; README.md, «Textos aprobados»). Los de las notas de crédito salen en el CFE."""

from kamra_uy.pure.contact import language


def desk_text(texts: dict) -> str:
	"""El aviso en el idioma del panel de quien lo lee (frappe.local.lang, el que usa Kamra para los suyos)."""
	import frappe

	return texts[language(frappe.local.lang)]


# líneas del CFE (las ve el huésped en el comprobante)
NIGHT = "Alojamiento {date} · {room_type}"
EXTRA_GUESTS = "Huéspedes adicionales {date}"
MEAL_PLAN = "Plan de comidas {date}"
DISCOUNT = "Descuento de la reserva"
ADJUSTED_NIGHT = "Ajuste de la noche del {date}"
WITH_DATE = "{what} {date}"
# lo que Kamra carga con su nombre en inglés; las mismas palabras que el panel (es.json)
CHARGES = {
	"Food & Beverage": "Alimentos y bebidas", "Minibar": "Minibar", "Laundry": "Lavandería", "Spa": "Spa", "Taxi": "Taxi",
	"Early Check-in": "Check-in anticipado", "Late Checkout": "Check-out tardío", "Early Departure": "Salida anticipada",
	"Cleaning Fee": "Cargo de limpieza", "Pet Charge": "Cargo por mascota", "Room Levy": "Tasa de alojamiento",
	"Stolen / Damaged Items": "Artículos robados / dañados", "Misc": "Varios", "Allowance": "Bonificación",
	"Discount": "Descuento", "Rate Adjustment": "Ajuste de la estancia",
}

# motivos de las notas de crédito (salen en el CFE)
REASON_CLOSE = "Ajuste de la estancia al cerrar la cuenta"
REASON_DOCUMENT = "Documento del huésped corregido"
REASON_COMPANY = "Cambio de la empresa a la que se factura"
REASON_STAY = "Cambio de la estancia"
REASON_CHECK_IN_UNDONE = "Check-in anulado"
REASON_VOID = "Factura anulada: {reason}"

# recepción y Finanzas
NOT_CONFIGURED = ("La facturación electrónica no está configurada para esta propiedad (credenciales del servicio de "
                  "facturación en Payment Gateway Settings).")
# HR-346: la factura toma la cotización del BCU (fiscal.fx, HR-348) y nadie la teclea; el mismo texto que fx.FX_PENDING
FX_PENDING = ("Todavía no está la cotización del dólar del BCU del día anterior. No hace falta cargarla: el comprobante "
              "fiscal sale solo en cuanto llegue.")
BAD_CURRENCY = "La moneda {currency} no se puede facturar con CFE (solo UYU o USD)."
# HR-304 y HR-346: sin el país del documento no se factura (nunca se supone); el comprobante espera y sale solo en
# cuanto se indica
RESIDENCE_MISSING = ("Falta el país del documento del huésped: indique en el check-in si el documento es uruguayo y, si "
                     "no, de qué país es. El comprobante fiscal sale en cuanto esté.")
# HR-447: core no emite la exportación sin el número del documento; la factura espera y sale sola al escribirlo
NUMBER_MISSING = ("Falta el número del documento del huésped: escríbalo en el check-in o en la ficha del huésped y el "
                  "comprobante fiscal sale solo.")
# lo que el check-in espera de recepción: el comprobante sale en cuanto esté
WAITING_FOR_THE_DESK = (RESIDENCE_MISSING, NUMBER_MISSING)
REDONE = "Se volvió a hacer con los datos corregidos."
# HR-460: la ficha de la empresa no guarda un RUT mal escrito (antes la factura salía a nombre del huésped, sin aviso)
BAD_RUT = {
	"es": "El RUT {rut} no es válido: revise los 12 números. Si la empresa no es uruguaya, deje el RUT vacío.",
	"pt": "O RUT {rut} não é válido: confira os 12 números. Se a empresa não for uruguaia, deixe o RUT vazio.",
	"en": "The RUT {rut} is not valid: check its 12 digits. If the company is not Uruguayan, leave the RUT empty.",
}
COPY_MISSING = ("Falta la copia del documento del huésped: sin ella no corresponde el IVA 0 de no residente.")
POSTED_AT_OTHER_RATE = "El folio tiene {count} cargos con otro IVA que el del CFE: revíselos con Finanzas."

# /facturas (HR-304)
NOT_IN_CORE_YET = ("Este comprobante todavía no llegó al servicio de facturación: se podrá registrar cuando llegue (se "
                   "reintenta solo).")
# 71G: lo que sale solo no se hace también en el portal (serían dos ante la DGI); y lo que no se sabe si salió
RETRIES_ALONE = "Todavía no salió: Kamra la vuelve a intentar sola. No la haga en el portal, porque saldría dos veces."
NOT_ALONE = "Todavía no salió y puede que no salga sola. No la haga en el portal: llame al Gerente."
# recepción no va nunca al portal: espera o llama al Gerente (manual, hoja 18)
WAITING_DESK = {
	"retry": f"{RETRIES_ALONE} Si en 30 minutos no salió, llame al Gerente.", "call": NOT_ALONE, "portal": NOT_ALONE,
	"search": "No se sabe si llegó a emitirse. No haga otra: llame al Gerente."}
WAITING_ADMIN = {
	"retry": RETRIES_ALONE,
	"call": ("Todavía no salió y puede que no se arregle sola: mire el motivo. Kamra la sigue intentando: no la haga en el "
	         "portal, porque saldría dos veces."),
	"portal": "Aún no se emitió: hágala en el portal de Factura Express y apunte aquí su número.",
	"search": ("No se sabe si llegó a emitirse: búsquela en Factura Express. Si está, apunte aquí su número; si no está, "
	           "hágala allí y apúntelo.")}
BY_ADMIN = "El número de una factura lo apunta solo quien administra: llame al Gerente."
# HR-460: qué factura corrige cada nota de crédito
CORRECTS = "Corrige: {title} {number}"
CORRECTS_OF = "Corrige: {title} {number} del {date}"
CORRECTS_PENDING = "Corrige: {title} {reference}, todavía sin registrar: haga y registre primero esa factura."
CORRECTION_REASON = "Escriba por qué se corrige el número."
NOT_BY_HAND = "El número de este comprobante no se registró a mano: no se puede cambiar aquí."
TYPE_PENDING = "Comprobante (tipo por decidir)"
# HR-346: core pidió partir el CFE (422 split_required): la fila queda así y salen sus partes, cada una con su número
SPLIT_INTO = "Partido en {count} comprobantes: {types}."

# /factura (72C): la hoja impresa
PRINT_TITLE = "Factura"
PRINT_ONLY_STAFF = "Solo el personal del hotel puede ver las facturas."
PRINT_NOT_FOUND = "No encontramos esa factura."
PRINT_NOT_OURS = "Esta factura no se puede imprimir desde aquí: todavía no se emitió o se hizo en el portal de Factura Express."
PRINT_LATER = "Ahora no se puede preparar la factura para imprimirla. Pruebe otra vez en unos minutos; si sigue igual, llame al Gerente."
