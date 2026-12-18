"""Los textos de cobros que ve el personal (HR-30), en español neutro. Aprobados con D-HR-48 (22-11).

Sin frappe: los usan también los módulos que se prueban sin él.
"""

NOT_CONFIGURED = "Falta configurar la dirección del servicio de cobros (hr_core_base_url)."
SETTINGS_INCOMPLETE = (
    "Faltan el código de la propiedad o la clave del servicio de cobros en los ajustes de la pasarela Mercado Pago."
)
UNAVAILABLE = "Mercado Pago no responde. Prueba de nuevo en unos minutos."
# HR-454 (K-3): el mismo, a quien reserva en la web en portugués o en inglés
UNAVAILABLE_WEB = {
    "pt": "O Mercado Pago não responde. Tente novamente em alguns minutos.",
    "en": "Mercado Pago is not responding. Please try again in a few minutes.",
}
LINK_FAILED = "No se pudo crear el enlace: {reason}."
CURRENCY = "Solo se puede cobrar en pesos o en dólares."
REFUND_REJECTED = "Mercado Pago rechazó la devolución: {reason}."
# B-12: Mercado Pago no devuelve pasados 180 días de aprobado el pago
REFUND_TOO_OLD = (
	"Pasaron más de 180 días desde el cobro y Mercado Pago ya no lo devuelve. Devuélvelo por transferencia y apúntalo "
	"en el folio con «Reembolsar dinero»."
)
REFUND_REQUESTED = "Devolución pedida a Mercado Pago. Aparecerá en el folio cuando la confirme."
# HR-444: Mercado Pago no contestó o la deja en proceso; core la termina solo, una vez
REFUND_PENDING = "Se está devolviendo: aparecerá en el folio cuando Mercado Pago la confirme. No la repitas."
# HR-444: no contestó el servicio de cobros; repetir la misma usa la misma clave
REFUND_UNANSWERED = (
    "No hubo respuesta y la devolución puede estar en camino. Vuelve a pedirla por el mismo importe: no sale dos veces."
)
# HR-429: anular un enlace que el huésped ya pagó (o crear otro encima)
LINK_ALREADY_PAID = "Este enlace ya se pagó: el pago aparecerá en el folio en unos segundos."

REFUND_REASON = "Devolución por Mercado Pago"
CHARGEBACK_REASON = "Contracargo de Mercado Pago"

# el correo a Finanzas cuando un movimiento de Mercado Pago no se puede asentar solo
REVIEW_SUBJECT = "Mercado Pago: un movimiento para revisar en {property}"
REVIEW_BODY = (
    "<p>Llegó {kind} de Mercado Pago que hay que revisar.</p>"
    "<p>Folio: {folio}<br>Importe: {amount}</p>"
    "<p>Qué hacer: {action}</p>"
)
KIND_PAYMENT = "un cobro"
KIND_REFUND = "una devolución"
KIND_CHARGEBACK = "un contracargo"
KIND_REFUND_REJECTED = "una devolución que no se hizo"
ACTION_FOLIO_CLOSED = "el folio está cerrado: regístralo con una nota de crédito en un folio nuevo."
ACTION_CHARGEBACK = "revisa el contracargo en el panel de Mercado Pago."
ACTION_CURRENCY = "la moneda del movimiento no es la de la propiedad: asiéntalo a mano con su tipo de cambio."
ACTION_NO_FOLIO = "el folio no existe en Kamra: búscalo por la referencia del pago en el panel de Mercado Pago."
# HR-429 (C1 = A): el cobro de un enlace anulado se asienta igual y lo revisa Finanzas
ACTION_ANNULLED_LINK = (
    "el cobro llegó por un enlace que recepción había anulado: está asentado en el folio. Si el huésped pagó también "
    "el enlace nuevo, devuelve uno de los dos desde el folio."
)
ACTION_LATE_PAYMENT = (
    "la reserva ya estaba cancelada y no se puede reactivar: devuelve el pago desde el folio y, si hay lugar, haz una "
    "reserva nueva."
)
# HR-444
ACTION_SECOND_PAYMENT = (
    "el huésped pagó dos veces el mismo enlace: los dos cobros están en el folio. Devuelve uno de los dos desde el folio."
)
ACTION_REFUND_REJECTED = "el dinero no salió: vuelve a pedir la devolución desde el folio."
# HR-525: un enlace de pago extra cobrado dos veces, con el segundo pago sin devolver a las 24 horas (idioma de recepción)
EXTRA_SUBJECT = {
    "es": "Mercado Pago: un enlace de pago extra se cobró dos veces en {property}",
    "pt": "Mercado Pago: um link de pagamento extra foi cobrado duas vezes em {property}",
    "en": "Mercado Pago: an extra payment link was charged twice at {property}",
}
EXTRA_BODY = {
    "es": (
        "<p>Un enlace de pago extra se pagó dos veces y el segundo pago sigue sin devolverse.</p>"
        "<p>Importe: {amount}<br>Número del pago en Mercado Pago: {payment}</p>"
        "<p>Qué hacer: devuelva ese pago desde Mercado Pago.</p>"
    ),
    "pt": (
        "<p>Um link de pagamento extra foi pago duas vezes e o segundo pagamento ainda não foi devolvido.</p>"
        "<p>Valor: {amount}<br>Número do pagamento no Mercado Pago: {payment}</p>"
        "<p>O que fazer: devolva esse pagamento pelo Mercado Pago.</p>"
    ),
    "en": (
        "<p>An extra payment link was paid twice and the second payment has still not been refunded.</p>"
        "<p>Amount: {amount}<br>Payment number in Mercado Pago: {payment}</p>"
        "<p>What to do: refund that payment from Mercado Pago.</p>"
    ),
}
BELL = "{reservation}: {kind} de Mercado Pago para revisar ({amount}): {action}"
