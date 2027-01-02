"""Los textos del recibo de un movimiento de caja (HR-489, D-HR-153), en español. Sin frappe.

El recibo es la hoja que recepción o el administrador imprime de un movimiento de Caja Mayor (`UY Cash Movement`,
HR-484): el número del movimiento, la fecha, el emisor, el cliente, el concepto, el importe, el medio y, si la tiene, la
factura. No es un CFE: la factura sale aparte, de «Generar factura» (HR-485).

Los rótulos que ya llevan el recibo de la reserva (kamra_uy/receipts/texts.py, D-HR-48) y el «Medio de pago» (D-HR-135)
están aprobados y se repiten tal cual.
Aquí no va ningún dato del hotel (kamra_uy se publica como AGPL): el emisor y su RUT salen de la Property.
"""

from __future__ import annotations

TEXTOS = {
	"titulo": "Recibo N.º {numero}",
	"fecha": "Fecha",  # aprobado (D-HR-48)
	"emisor": "Emisor",  # aprobado (D-HR-48)
	"rut": "RUT",  # aprobado (D-HR-48)
	"cliente": "Cliente",
	"concepto": "Concepto",  # aprobado (D-HR-48)
	"importe": "Importe",  # aprobado (D-HR-48)
	"moneda": "Moneda",
	"medio": "Medio de pago",  # aprobado (D-HR-135)
	"referencia": "Referencia",
	"factura": "Factura",
	"aviso": "Este recibo no es una factura.",
	"no_encontrado": "No hay ningún movimiento de caja con ese número.",
	"salida": "Este movimiento es una salida de caja: no lleva recibo.",
	"sin_caja": "Los movimientos de caja todavía no están disponibles.",
	"sin_permiso": "Solo el personal con acceso a Reservas puede ver los recibos de caja.",
	"sin_permiso_manual": "Solo un administrador puede ver el recibo de un movimiento manual.",
}
