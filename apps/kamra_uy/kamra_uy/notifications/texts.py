"""Los textos del correo de confirmación de la reserva en línea (HR-227), en es, pt y en.

Todos están aprobados (HR-282: el fundador aprobó todos los textos el 22-11, D-HR-48), y cada uno lleva su fuente en
FUENTES:
- DE_LA_WEB: los que el correo repite, literales de web/content/{es,pt,en}/reservar.md: el título y el resumen de la
  página de confirmada (fuente «HR-175») y el aviso del IVA a quien ya reservó sin él, el `estado.iva` de reservar.md
  (el fundador, 28-12: lo que falta se cobra en el check-in; el `iva.aviso` de antes de reservar sigue diciendo «al
  momento de la reserva», D-HR-47). Si cambian allí, cambian aquí (la guarda es
  kamra_uy/tests/test_confirmation_mail.py).
- Los nuevos del correo (asunto, saludo, entrada, horario, ayuda, despedida, y pagado_total y factura, que pidió el
  fundador el 23-11: el correo es el aviso del pago y no una factura, que desde el 31-12 llega por correo (101B); y
  recibo, HR-349: el enlace al recibo del hotel de ese pago, D-HR-74): fuente «D-HR-48». Lo que no le guste al fundador
  se cambia después.

Aquí no va ningún dato del hotel (kamra_uy se publica como AGPL): el nombre, la dirección y el contacto salen de la
Property. Español neutro, portugués de Brasil con «você», inglés internacional; «check-in» y «check-out» se quedan así.
"""

from __future__ import annotations

DE_LA_WEB = ("confirmada", "referencia", "llegada", "salida", "noches", "habitacion", "huespedes", "total", "pagado",
             "direccion", "contacto", "iva")

TEXTOS = {
	"es": {
		# de la web (HR-175): estado.confirmada, estado.referencia, resumen.*, estado.pagado, estado.direccion,
		# estado.contacto, estado.iva
		"confirmada": "Reserva confirmada",
		"referencia": "Referencia",
		"llegada": "Llegada",
		"salida": "Salida",
		"noches": "Noches",
		"habitacion": "Habitación",
		"huespedes": "Huéspedes",
		"total": "Total",
		"pagado": "Pagado",
		"direccion": "Dirección",
		"contacto": "Contacto",
		"iva": "Los huéspedes con documento uruguayo deberán abonar el 10% de IVA adicional al momento del check-in, "
		       "por las noches entre el 16 de noviembre y Semana de Turismo. Ese 10% no está incluido en el precio de la "
		       "reserva.",
		# los nuevos del correo (aprobados con D-HR-48)
		"asunto": "Tu reserva en {hotel} está confirmada",
		"saludo": "Hola, {nombre}:",
		"intro": "Recibimos tu pago y tu reserva está confirmada. Estos son los datos de tu estadía.",
		"horario": "Check-in desde las {entrada} · Check-out hasta las {salida}",
		"ayuda": "Si necesitas cambiar algo de tu reserva, escríbenos.",
		"despedida": "Te esperamos en {hotel}.",
		# el aviso del pago no es un comprobante fiscal (23-11, el fundador): «pagado_total» solo si se pagó todo
		"pagado_total": "Pagaste el total de tu estadía.",
		"factura": "La factura te llega por correo.",
		"recibo": "El recibo de tu pago es el {numero}.",
	},
	"pt": {
		"confirmada": "Reserva confirmada",
		"referencia": "Referência",
		"llegada": "Chegada",
		"salida": "Saída",
		"noches": "Noites",
		"habitacion": "Quarto",
		"huespedes": "Hóspedes",
		"total": "Total",
		"pagado": "Pago",
		"direccion": "Endereço",
		"contacto": "Contato",
		"iva": "Os hóspedes com documento uruguaio deverão pagar 10% de IVA adicional no momento do check-in, "
		       "pelas noites entre 16 de novembro e a Semana de Turismo (Semana Santa). Esses 10% não estão incluídos no "
		       "preço da reserva.",
		"asunto": "Sua reserva no {hotel} está confirmada",
		"saludo": "Olá, {nombre},",
		"intro": "Recebemos o seu pagamento e a sua reserva está confirmada. Estes são os dados da sua estadia.",
		"horario": "Check-in a partir das {entrada} · Check-out até as {salida}",
		"ayuda": "Se você precisar alterar algo na sua reserva, fale com a gente.",
		"despedida": "Esperamos você no {hotel}.",
		"pagado_total": "Você pagou o total da sua estadia.",
		"factura": "A fatura chega por e-mail.",
		"recibo": "O recibo do seu pagamento é o {numero}.",
	},
	"en": {
		"confirmada": "Booking confirmed",
		"referencia": "Reference",
		"llegada": "Arrival",
		"salida": "Departure",
		"noches": "Nights",
		"habitacion": "Room",
		"huespedes": "Guests",
		"total": "Total",
		"pagado": "Paid",
		"direccion": "Address",
		"contacto": "Contact",
		"iva": "Guests with a Uruguayan ID or passport must pay an additional 10% VAT at check-in for nights between "
		       "November 16 and Tourism Week (Holy Week). This 10% is not included in the booking price.",
		"asunto": "Your booking at {hotel} is confirmed",
		"saludo": "Hello {nombre},",
		"intro": "We have received your payment and your booking is confirmed. Here are the details of your stay.",
		"horario": "Check-in from {entrada} · Check-out by {salida}",
		"ayuda": "If you need to change anything in your booking, get in touch.",
		"despedida": "We look forward to welcoming you at {hotel}.",
		"pagado_total": "You have paid the full amount of your stay.",
		"factura": "Your invoice will arrive by email.",
		"recibo": "Your payment receipt is {numero}.",
	},
}

# De dónde sale el OK de cada texto: «HR-175», los literales de la web de HR-175; «D-HR-48», el aviso del IVA de D-HR-47
# y los nuevos del correo, que el fundador aprobó en bloque el 22-11.
FUENTES = {k: "HR-175" if k in DE_LA_WEB and k != "iva" else "D-HR-48" for k in TEXTOS["es"]}
APROBADOS = tuple(FUENTES)  # todos: con D-HR-48 ya no hay lista de los que esperan al fundador

# La cancelación (HR-291): la arma kamra_uy.notifications.cancelacion con los campos de la Property
# (`free_cancel_days`, `cancellation_fee`, `no_show_charge`), sin cifras fijas: `{dias}` es «5 días» o «1 día» (`dias` o `dia`, el singular). Los de
# CANCELACION_DE_LA_WEB, con 7 días y «Full Stay», son literales de la Sección 1 de web/content/{es,pt,en}/condiciones.md
# (el titular h2 «Cancelación» y sus dos textos; la guarda es kamra_uy/tests/unit/test_correo_cancelacion.py); los
# demás son los otros valores de Kamra, nuevos del correo. Todos aprobados con D-HR-48; `fuera_de_plazo`, con D-HR-133 (HR-468): es el
# `resumen.fuera-de-plazo` de web/content/{es,pt,en}/reservar.md.
CANCELACION_DE_LA_WEB = ("titulo", "gratis_hasta", "despues_full_stay", "no_show_full_stay")

CANCELACION = {
	"es": {
		"titulo": "Cancelación",
		"dia": "{n} día",
		"dias": "{n} días",
		"gratis_hasta": "Puedes cancelar sin costo hasta {dias} antes de la llegada: te devolvemos el total.",
		"gratis_hasta_la_llegada": "Puedes cancelar sin costo hasta el día de la llegada: te devolvemos el total.",
		"despues_full_stay": "Si cancelas después, se cobra el 100% de la estadía y no hay devolución.",
		"despues_first_night": "Si cancelas después, se cobra la primera noche.",
		"fuera_de_plazo": "Faltan menos de {dias} para tu llegada: si cancelas, se cobra el 100% de la estadía y no hay "
		                  "devolución.",
		"no_reembolsable": "Esta reserva no es reembolsable: si cancelas, se cobra el 100% de la estadía y no hay "
		                   "devolución.",
		"no_show_full_stay": "Si no llegas y no nos avisas, se cobra el 100% de la estadía y no hay devolución.",
		"no_show_first_night": "Si no llegas y no nos avisas, se cobra la primera noche.",
		"no_show_none": "Si no llegas y no nos avisas, no se cobra nada.",
		# los tramos de Property.cancellation_tiers (HR-301): {dias} = «7 días», {cobro} = uno de los cobro_*
		"tramos_intro": "Lo que se cobra si cancelas depende de cuántos días antes de la llegada lo hagas:",
		"tramo_desde": "{dias} o más antes: {cobro}.",
		"tramo_entre": "De {desde} a {hasta} antes: {cobro}.",
		"tramo_exacto": "{dias} antes: {cobro}.",
		"tramo_menos": "Menos de {dias} antes: {cobro}.",
		"tramo_llegada": "El día de la llegada: {cobro}.",
		"tramo_siempre": "Si cancelas, en cualquier momento, {cobro}.",
		"cobro_nada": "no se cobra nada y te devolvemos el total",
		"cobro_parte": "se cobra el {pct} de la estadía",
		"cobro_total": "se cobra el {pct} de la estadía y no hay devolución",
	},
	"pt": {
		"titulo": "Cancelamento",
		"dia": "{n} dia",
		"dias": "{n} dias",
		"gratis_hasta": "Você pode cancelar sem custo até {dias} antes da chegada: devolvemos o valor total.",
		"gratis_hasta_la_llegada": "Você pode cancelar sem custo até o dia da chegada: devolvemos o valor total.",
		"despues_full_stay": "Se cancelar depois, é cobrado 100% da estadia e não há devolução.",
		"despues_first_night": "Se cancelar depois, é cobrada a primeira noite.",
		"fuera_de_plazo": "Faltam menos de {dias} para a sua chegada: se cancelar, é cobrado 100% da estadia e não há "
		                  "devolução.",
		"no_reembolsable": "Esta reserva não é reembolsável: se cancelar, é cobrado 100% da estadia e não há "
		                   "devolução.",
		"no_show_full_stay": "Se você não chegar e não nos avisar, é cobrado 100% da estadia e não há devolução.",
		"no_show_first_night": "Se você não chegar e não nos avisar, é cobrada a primeira noite.",
		"no_show_none": "Se você não chegar e não nos avisar, nada é cobrado.",
		"tramos_intro": "O valor cobrado se você cancelar depende de quantos dias antes da chegada você cancelar:",
		"tramo_desde": "{dias} ou mais antes: {cobro}.",
		"tramo_entre": "De {desde} a {hasta} antes: {cobro}.",
		"tramo_exacto": "{dias} antes: {cobro}.",
		"tramo_menos": "Menos de {dias} antes: {cobro}.",
		"tramo_llegada": "No dia da chegada: {cobro}.",
		"tramo_siempre": "Se você cancelar, a qualquer momento, {cobro}.",
		"cobro_nada": "nada é cobrado e devolvemos o valor total",
		"cobro_parte": "é cobrado {pct} da estadia",
		"cobro_total": "é cobrado {pct} da estadia e não há devolução",
	},
	"en": {
		"titulo": "Cancellation",
		"dia": "{n} day",
		"dias": "{n} days",
		"gratis_hasta": "You can cancel free of charge up to {dias} before arrival: we refund the full amount.",
		"gratis_hasta_la_llegada": "You can cancel free of charge until the day of arrival: we refund the full amount.",
		"despues_full_stay": "If you cancel later, 100% of the stay is charged and there is no refund.",
		"despues_first_night": "If you cancel later, the first night is charged.",
		"fuera_de_plazo": "Your arrival is less than {dias} away: if you cancel, 100% of the stay is charged and there is "
		                  "no refund.",
		"no_reembolsable": "This booking is non-refundable: if you cancel, 100% of the stay is charged and there is "
		                   "no refund.",
		"no_show_full_stay": "If you do not arrive and do not let us know, 100% of the stay is charged and there is no "
		                     "refund.",
		"no_show_first_night": "If you do not arrive and do not let us know, the first night is charged.",
		"no_show_none": "If you do not arrive and do not let us know, nothing is charged.",
		"tramos_intro": "What you are charged if you cancel depends on how many days before arrival you do it:",
		"tramo_desde": "{dias} or more before: {cobro}.",
		"tramo_entre": "{desde} to {hasta} before: {cobro}.",
		"tramo_exacto": "{dias} before: {cobro}.",
		"tramo_menos": "Less than {dias} before: {cobro}.",
		"tramo_llegada": "On the day of arrival: {cobro}.",
		"tramo_siempre": "If you cancel, at any time, {cobro}.",
		"cobro_nada": "nothing is charged and we refund the full amount",
		"cobro_parte": "{pct} of the stay is charged",
		"cobro_total": "{pct} of the stay is charged and there is no refund",
	},
}

# Los días (de domingo a sábado) y los meses de las fechas, los mismos que `fechas.dias` y `fechas.meses` de
# web/content/*/reservar.md y DIAS/MESES de web/src/booking/reglas.ts (aprobados con D-HR-48): «Vie 8 ene 2027».
DIAS = {
	"es": ("Dom", "Lun", "Mar", "Mié", "Jue", "Vie", "Sáb"),
	"pt": ("Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb"),
	"en": ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"),
}
MESES = {
	"es": ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"),
	"pt": ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"),
	"en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
}

# HR-374: el nombre de cada habitación en portugués y en inglés, el titular h2 de su sección en
# web/content/{pt,en}/habitaciones.md (aprobados con la web, D-HR-30), por el código del tipo en Kamra (room_type_code, el
# que casa la web con Kamra: CODIGOS_TIPO de web/src/booking/reglas.ts, HR-273). En español va el nombre de Kamra, como
# hasta ahora; un tipo que no está aquí, también. La guarda contra la web es tests/unit/test_textos_aprobados.py.
HABITACIONES_DE_LA_WEB = {
	"pt": {"doble-camas-separadas": "Quarto Duplo Solteiro", "doble-matrimonial": "Quarto Duplo Superior",
	       "triple": "Quarto Triplo", "apartamento": "Apartamento para 5 pessoas"},
	"en": {"doble-camas-separadas": "Twin Room", "doble-matrimonial": "Superior Double Room",
	       "triple": "Triple Room", "apartamento": "Apartment for 5 people"},
}
CODIGOS_TIPO = {"doble-camas-separadas": ("DOBLE", "TWN"), "doble-matrimonial": ("DOBLESUPERIOR", "DBL"),
                "triple": ("TRIPLE",), "apartamento": ("APARTAMENTO",)}

# HR-374, los textos NUEVOS de los correos al huésped (el fundador, 26-11, pidió la confirmación de las reservas que carga
# recepción y el aviso de cancelación; y el texto del enlace de WhatsApp del pie en su idioma, el mismo
# que en la web: D-HR-130). Fueron BORRADORES para su tanda de OK (D-HR-44): con BORRADORES_OK en False no sale ninguno (ni
# esos dos correos, ni el texto de WhatsApp en pt y en: el enlace queda en español). Con su OK, el hub lo puso en True.
BORRADORES_OK = True
BORRADORES = {
	"es": {
		"whatsapp": "¡Hola! Me gustaría hacer una reserva:",  # los tres, los de la web (el pie), aprobados: D-HR-130
		"intro_recepcion": "Tu reserva está confirmada. Estos son los datos de tu estadía.",
		"asunto_cancelada": "Tu reserva en {hotel} está cancelada",
		"cancelada": "Reserva cancelada",
		"intro_cancelada": "Cancelamos tu reserva. Estos eran sus datos.",
		"numero_cancelacion": "Número de cancelación",
		"cargo_cancelacion": "Cargo por la cancelación",
		"ayuda_cancelada": "Si tienes una duda sobre la cancelación, escríbenos.",
		"despedida_cancelada": "Esperamos verte pronto en {hotel}.",
	},
	"pt": {
		"whatsapp": "Olá! Gostaria de fazer uma reserva:",
		"intro_recepcion": "A sua reserva está confirmada. Estes são os dados da sua estadia.",
		"asunto_cancelada": "Sua reserva no {hotel} está cancelada",
		"cancelada": "Reserva cancelada",
		"intro_cancelada": "Cancelamos a sua reserva. Estes eram os dados dela.",
		"numero_cancelacion": "Número do cancelamento",
		"cargo_cancelacion": "Valor cobrado pelo cancelamento",
		"ayuda_cancelada": "Se você tiver alguma dúvida sobre o cancelamento, fale com a gente.",
		"despedida_cancelada": "Esperamos ver você em breve no {hotel}.",
	},
	"en": {
		"whatsapp": "Hello! I'd like to make a booking:",
		"intro_recepcion": "Your booking is confirmed. Here are the details of your stay.",
		"asunto_cancelada": "Your booking at {hotel} has been cancelled",
		"cancelada": "Booking cancelled",
		"intro_cancelada": "We have cancelled your booking. These were its details.",
		"numero_cancelacion": "Cancellation number",
		"cargo_cancelacion": "Cancellation charge",
		"ayuda_cancelada": "If you have any question about the cancellation, get in touch.",
		"despedida_cancelada": "We hope to see you soon at {hotel}.",
	},
}


# HR-400, los textos NUEVOS de las gestiones de la IA (fase 3; el fundador las pidió el 01-12, D-HR-102): el correo con el
# enlace para confirmar un cambio de fechas o una cancelación, el mismo enlace por WhatsApp (C-1 = b, solo fechas) y el
# correo «Cambio aplicado». Son BORRADORES para su tanda de textos antes de producción: no frenan el trabajo, y en
# producción no sale ninguno mientras las gestiones sigan en «Off» en los ajustes del asistente (lo enciende su sí); en
# dev sí salen. Los declara cambio.py, exento por eso en la guarda tests/unit/test_textos_aprobados.py: cuando él los
# apruebe, pasan a los aprobados (TEXTOS, con su fuente) y cambio.py sale de esa exención.
# «{enlace}» es el enlace de un solo uso: solo va en el WhatsApp; en el correo va en el botón y nunca en el texto.
CAMBIO = {
	"es": {
		"asunto_enlace_dates": "Confirma el cambio de fechas de tu reserva en {hotel}",
		"asunto_enlace_cancel": "Confirma la cancelación de tu reserva en {hotel}",
		"titulo_enlace_dates": "Confirma el cambio de fechas",
		"titulo_enlace_cancel": "Confirma la cancelación",
		"intro_enlace_dates": "Nos pediste cambiar las fechas de tu reserva. En este enlace ves el precio y las "
		                      "condiciones, y nada cambia hasta que lo confirmes.",
		"intro_enlace_cancel": "Nos pediste cancelar tu reserva. En este enlace ves si tiene algún cargo, y nada "
		                       "cambia hasta que lo confirmes.",
		"fechas_ahora": "Fechas de ahora",
		"fechas_nuevas": "Fechas nuevas",
		"boton_enlace": "Ver y confirmar",
		"vigencia": "El enlace vale 24 horas y una sola vez.",
		"no_lo_pediste": "Si no lo pediste tú, no hagas nada: tu reserva sigue igual. Y si quieres, escríbenos.",
		"whatsapp_dates": "Para confirmar el cambio de fechas de tu reserva {referencia}, abre este enlace (vale 24 horas "
		                  "y una sola vez):\n\n{enlace}",
		"asunto_aplicado": "Cambio aplicado en tu reserva en {hotel}",
		"titulo_aplicado": "Cambio aplicado",
		"intro_aplicado_dates": "Cambiamos las fechas de tu reserva, como confirmaste.",
		"intro_aplicado_cancel": "Cancelamos tu reserva, como confirmaste.",
		"intro_aplicado_arrival": "Anotamos tu hora de llegada.",
		"intro_aplicado_note": "Anotamos tu pedido para el hotel.",
		"antes": "Antes",
		"ahora": "Ahora",
		"total_nuevo": "Total nuevo",
		"pagaste_diferencia": "Pagaste la diferencia",
		"te_devolvemos": "Te devolvemos",
		"devolucion_medio": "La devolución vuelve por el mismo medio de pago.",
		"sin_cargo": "Sin cargo",
		"hora_llegada": "Hora de llegada",
		"tu_pedido": "Tu pedido",
		"no_fuiste_tu": "Si no fuiste tú, escríbenos.",
	},
	"pt": {
		"asunto_enlace_dates": "Confirme a troca de datas da sua reserva no {hotel}",
		"asunto_enlace_cancel": "Confirme o cancelamento da sua reserva no {hotel}",
		"titulo_enlace_dates": "Confirme a troca de datas",
		"titulo_enlace_cancel": "Confirme o cancelamento",
		"intro_enlace_dates": "Você pediu para trocar as datas da sua reserva. Neste link você vê o preço e as "
		                      "condições, e nada muda até você confirmar.",
		"intro_enlace_cancel": "Você pediu para cancelar a sua reserva. Neste link você vê se há alguma cobrança, e "
		                       "nada muda até você confirmar.",
		"fechas_ahora": "Datas atuais",
		"fechas_nuevas": "Datas novas",
		"boton_enlace": "Ver e confirmar",
		"vigencia": "O link vale por 24 horas e uma única vez.",
		"no_lo_pediste": "Se não foi você que pediu, não faça nada: a sua reserva continua igual. E, se quiser, fale "
		                 "com a gente.",
		"whatsapp_dates": "Para confirmar a troca de datas da sua reserva {referencia}, abra este link (vale por 24 horas "
		                  "e uma única vez):\n\n{enlace}",
		"asunto_aplicado": "Alteração feita na sua reserva no {hotel}",
		"titulo_aplicado": "Alteração feita",
		"intro_aplicado_dates": "Trocamos as datas da sua reserva, como você confirmou.",
		"intro_aplicado_cancel": "Cancelamos a sua reserva, como você confirmou.",
		"intro_aplicado_arrival": "Anotamos o seu horário de chegada.",
		"intro_aplicado_note": "Anotamos o seu pedido para o hotel.",
		"antes": "Antes",
		"ahora": "Agora",
		"total_nuevo": "Novo total",
		"pagaste_diferencia": "Você pagou a diferença",
		"te_devolvemos": "Vamos devolver",
		"devolucion_medio": "O reembolso volta pelo mesmo meio de pagamento.",
		"sin_cargo": "Sem custo",
		"hora_llegada": "Horário de chegada",
		"tu_pedido": "Seu pedido",
		"no_fuiste_tu": "Se não foi você, fale com a gente.",
	},
	"en": {
		"asunto_enlace_dates": "Confirm the new dates of your booking at {hotel}",
		"asunto_enlace_cancel": "Confirm the cancellation of your booking at {hotel}",
		"titulo_enlace_dates": "Confirm your new dates",
		"titulo_enlace_cancel": "Confirm your cancellation",
		"intro_enlace_dates": "You asked us to change the dates of your booking. This link shows you the price and "
		                      "the terms, and nothing changes until you confirm.",
		"intro_enlace_cancel": "You asked us to cancel your booking. This link shows you whether there is a charge, "
		                       "and nothing changes until you confirm.",
		"fechas_ahora": "Current dates",
		"fechas_nuevas": "New dates",
		"boton_enlace": "Review and confirm",
		"vigencia": "The link works for 24 hours and only once.",
		"no_lo_pediste": "If you did not ask for this, do nothing: your booking stays as it is. And if you like, get "
		                 "in touch.",
		"whatsapp_dates": "To confirm the new dates of your booking {referencia}, open this link (it works for 24 hours "
		                  "and only once):\n\n{enlace}",
		"asunto_aplicado": "Change made to your booking at {hotel}",
		"titulo_aplicado": "Change made",
		"intro_aplicado_dates": "We changed the dates of your booking, as you confirmed.",
		"intro_aplicado_cancel": "We cancelled your booking, as you confirmed.",
		"intro_aplicado_arrival": "We noted your arrival time.",
		"intro_aplicado_note": "We noted your request for the hotel.",
		"antes": "Before",
		"ahora": "Now",
		"total_nuevo": "New total",
		"pagaste_diferencia": "You paid the difference",
		"te_devolvemos": "We refund you",
		"devolucion_medio": "The refund goes back by the same means of payment.",
		"sin_cargo": "No charge",
		"hora_llegada": "Arrival time",
		"tu_pedido": "Your request",
		"no_fuiste_tu": "If this wasn't you, get in touch.",
	},
}


# HR-413 (el fundador, 03-12: «Si marco un pago a mano, quiero que se le envie un email al cliente»), los textos NUEVOS
# del correo del pago (kamra_uy.notifications.pago): el asunto y la entrada del correo que sale cuando la reserva ya
# tenía su confirmación, y la fila «lo que falta» de todos los correos de confirmación con un pago parcial. Como CAMBIO,
# van aparte de los aprobados (TEXTOS): fuente «HR-413», D-HR-48 (no esperan su OK; se listan para su tanda de textos).
# «{importe}» es lo que se recibió en ese pago (con otra moneda, «$ 20.000 (US$ 490)»); «{hotel}», el nombre de la Property.
PAGO_FUENTE = "HR-413"
PAGO = {
	"es": {
		"asunto_pago": "Recibimos tu pago: tu reserva en {hotel}",
		"intro_pago": "Recibimos tu pago de {importe} y tu reserva está confirmada. Estos son los datos de tu estadía.",
		"pendiente": "Pendiente de pago",
	},
	"pt": {
		"asunto_pago": "Recebemos o seu pagamento: sua reserva no {hotel}",
		"intro_pago": "Recebemos o seu pagamento de {importe} e a sua reserva está confirmada. Estes são os dados da sua "
		              "estadia.",
		"pendiente": "Saldo a pagar",
	},
	"en": {
		"asunto_pago": "We have received your payment: your booking at {hotel}",
		"intro_pago": "We have received your payment of {importe} and your booking is confirmed. Here are the details of "
		              "your stay.",
		"pendiente": "Balance due",
	},
}


# HR-524 (varias habitaciones en una reserva web), los textos del correo de la reserva de varias: la fila «Habitaciones»
# con una línea por tipo (`linea`: cuántas, el nombre y quiénes van), con las palabras de la web (resumen.habitaciones, reparto.una,
# reparto.varias de web/content/{es,pt,en}/reservar.md). Como PAGO, aparte de los aprobados (TEXTOS): fuente «HR-524»,
# D-HR-48 (los aprueba el hub). «{n}», cuántas de ese tipo; «{habitacion}», su nombre en el idioma del correo
# (`habitacion`); «{personas}», quiénes van en ellas (`van`, con reparto.cada y reparto.lista de la web).
GRUPO_FUENTE = "HR-524"
# 90A: la reserva hecha de madrugada para entrar en ese momento (kamra.business_date.booked_to_arrive_now), aprobados por el hub
# (KICKOFF-90 §4). Con la fecha del calendario, nunca «hoy»: se leen después. LLEGA_AHORA, solo en el asunto de la copia al hotel.
AHORA = {
	"es": {"entrada": "Entrada", "al_llegar": "Al llegar, en la madrugada del {fecha}", "salida": "{fecha}, a las {hora}"},
	"pt": {"entrada": "Entrada", "al_llegar": "Ao chegar, na madrugada de {fecha}", "salida": "{fecha}, às {hora}"},
	"en": {"entrada": "Check-in", "al_llegar": "On arrival, in the early hours of {fecha}", "salida": "{fecha}, by {hora}"},
}
LLEGA_AHORA = "LLEGA AHORA"

GRUPO = {
	"es": {"habitaciones": "Habitaciones", "linea": "{n} × {habitacion}, {personas}", "una": "1 persona",  # noqa: RUF001 (el signo de multiplicar es el del texto)
	       "varias": "{n} personas", "cada": "{personas} en cada una", "lista": "{lista} y {personas}"},
	"pt": {"habitaciones": "Quartos", "linea": "{n} × {habitacion}, {personas}", "una": "1 pessoa",  # noqa: RUF001 (el signo de multiplicar es el del texto)
	       "varias": "{n} pessoas", "cada": "{personas} em cada um", "lista": "{lista} e {personas}"},
	"en": {"habitaciones": "Rooms", "linea": "{n} × {habitacion}, {personas}", "una": "1 person",  # noqa: RUF001 (el signo de multiplicar es el del texto)
	       "varias": "{n} people", "cada": "{personas} in each", "lista": "{lista} and {personas}"},
}


# HR-524D: el correo de la principal cuando recepción cancela o cambia alguna de las habitaciones y otras siguen
# (notifications/grupo_cambio.py). Lo demás, con las palabras de TEXTOS, BORRADORES, CAMBIO, RESUMEN y GRUPO.
GRUPO_CAMBIO_FUENTE = "HR-524"
GRUPO_CAMBIO = {
	"es": {"asunto": "Cambios en tu reserva en {hotel}", "titulo": "Cambios en tu reserva",
	       "intro": "Hicimos estos cambios en tu reserva. Lo demás sigue igual.", "cancelada": "Cancelada",
	       "queda": "Así queda tu reserva"},
	"pt": {"asunto": "Alterações na sua reserva no {hotel}", "titulo": "Alterações na sua reserva",
	       "intro": "Fizemos estas alterações na sua reserva. O resto continua igual.", "cancelada": "Cancelado",
	       "queda": "Assim fica a sua reserva"},
	"en": {"asunto": "Changes to your booking at {hotel}", "titulo": "Changes to your booking",
	       "intro": "We made these changes to your booking. Everything else stays the same.", "cancelada": "Cancelled",
	       "queda": "Your booking now"},
}


def van(gente: list[int], idioma: str) -> str:
	"""HR-524: quiénes van en las habitaciones de un tipo, como lo dice la web (`van` de web/src/booking/flujo.ts): «5
	personas», «2 personas en cada una» o «3, 2 y 2 personas»."""
	g = GRUPO[idioma]
	lista = sorted(gente, reverse=True)

	def personas(n: int) -> str:
		return g["una"] if n == 1 else g["varias"].format(n=n)

	if len(lista) == 1:
		return personas(lista[0])
	if len(set(lista)) == 1:
		return g["cada"].format(personas=personas(lista[0]))
	return g["lista"].format(lista=", ".join(str(n) for n in lista[:-1]), personas=personas(lista[-1]))


# HR-427 (D-HR-112, el fundador, 05-12: «Opcion 1»), los textos NUEVOS del correo «pago» al huésped ya alojado que paga
# el enlace de recepción en «Pagar tu reserva»: el título y la entrada, sin «tu reserva está confirmada». Como PAGO,
# aparte de los aprobados (TEXTOS): fuente «HR-427», D-HR-48 (no esperan su OK; se listan para su tanda de textos).
# «{importe}», como en PAGO.
ALOJADO_FUENTE = "HR-427"
ALOJADO = {
	"es": {
		"titulo_alojado": "Pago recibido",
		"intro_alojado": "Recibimos tu pago de {importe}. Estos son los datos de tu estadía.",
	},
	"pt": {
		"titulo_alojado": "Pagamento recebido",
		"intro_alojado": "Recebemos o seu pagamento de {importe}. Estes são os dados da sua estadia.",
	},
	"en": {
		"titulo_alojado": "Payment received",
		"intro_alojado": "We have received your payment of {importe}. Here are the details of your stay.",
	},
}


# HR-419 (el fundador, 04-12: «2 sí, el botón»), los textos NUEVOS del correo del enlace de pago (el botón «Enviar por
# correo» del panel de la reserva y del folio: kamra_uy.notifications.enlace). Como PAGO, aparte de los aprobados
# (TEXTOS): fuente «HR-419», D-HR-48 (no esperan su OK; se listan para su tanda de textos). «{hotel}», el nombre de la
# Property. El resto del correo (referencia, llegada, salida, habitación, contacto, ayuda, despedida) es el de TEXTOS.
ENLACE_FUENTE = "HR-419"
ENLACE = {
	"es": {
		"asunto": "Pago de tu reserva en {hotel}",
		"titulo": "Pago de tu reserva",
		"intro": "Te enviamos el enlace para pagar tu reserva. Estos son los datos de tu estadía.",
		"a_pagar": "Importe a pagar",
		"vence": "Este enlace vale hasta el {fecha} a las {hora}.",
		"sin_pagar": "Si no pagas antes, la reserva se cancela.",
		"boton": "Pagar",
		"enlace": "Si el botón no funciona, copia y pega este enlace en tu navegador:",
	},
	"pt": {
		"asunto": "Pagamento da sua reserva no {hotel}",
		"titulo": "Pagamento da sua reserva",
		"intro": "Enviamos o link para você pagar a sua reserva. Estes são os dados da sua estadia.",
		"a_pagar": "Valor a pagar",
		"vence": "Este link vale até {fecha} às {hora}.",
		"sin_pagar": "Se você não pagar antes, a reserva é cancelada.",
		"boton": "Pagar",
		"enlace": "Se o botão não funcionar, copie e cole este link no seu navegador:",
	},
	"en": {
		"asunto": "Payment for your booking at {hotel}",
		"titulo": "Payment for your booking",
		"intro": "Here is the link to pay for your booking. These are the details of your stay.",
		"a_pagar": "Amount to pay",
		"vence": "This link is valid until {fecha} at {hora}.",
		"sin_pagar": "If it is not paid by then, the booking is cancelled.",
		"boton": "Pay",
		"enlace": "If the button does not work, copy and paste this link into your browser:",
	},
}

# HR-423 (el fundador, 04-12: «Entiendo lo de booking, aprobado»), los textos NUEVOS de la «Cancelación» de la copia al
# hotel de una reserva de plataforma (confirmation.compose_for_the_hotel): la de esa reserva, como la manda la
# plataforma, no la del hotel. Solo en español, como toda la copia. Fuente «HR-423», D-HR-48 (copia interna del hotel:
# no esperan su OK; se listan para su tanda de textos). Fechas dd/mm/aaaa y hora de Uruguay; «{importe}», con su moneda;
# «{canal}», la plataforma como la tiene Kamra (el «Origen» del asunto).
CANCELACION_PLATAFORMA_FUENTE = "HR-423"
CANCELACION_PLATAFORMA = {
	"gratis_hasta": "Cancelación gratuita hasta el {fecha} a las {hora} (hora de Uruguay).",
	"no_reembolsable": "No reembolsable: si se cancela, la penalidad es de {importe}.",
	"desde": "Desde el {fecha} a las {hora} (hora de Uruguay), la penalidad es de {importe}.",
	"desde_sin_penalidad": "Desde el {fecha} a las {hora} (hora de Uruguay), sin penalidad.",
	"sin_penalidad": "Cancelación gratuita, sin penalidad.",
	"canal": "Es la política de {canal} para esta reserva.",
}


def habitacion(nombre_kamra: str, codigo: str | None, idioma: str) -> str:
	"""El nombre de la habitación en el idioma del correo: en pt y en, el de la web por su código; si no, el de Kamra."""
	codigo = (codigo or "").upper()
	for clave, codigos in CODIGOS_TIPO.items():
		if codigo in codigos:
			return HABITACIONES_DE_LA_WEB.get(idioma, {}).get(clave) or nombre_kamra
	return nombre_kamra


# HR-430 (el fundador, 07-12: «Poder iniciar conversaciones desde el panel de Kamra»), los textos NUEVOS del correo con
# que recepción inicia una conversación con el huésped (kamra_uy.notifications.contacto). Fuente «HR-430», D-HR-48 (no
# esperan su OK; se listan para su tanda de textos). «{hotel}», el nombre de la Property; «{ref}», la referencia de la
# reserva; «{nombre}», el nombre del huésped. El resto del correo es el texto de recepción y el pie de la marca.
CONTACTO_FUENTE = "HR-430"
CONTACTO = {
	"es": {
		"asunto": "{hotel} · tu reserva {ref}",
		"asunto_sin_reserva": "Mensaje de {hotel}",
		"saludo": "Hola {nombre},",
		"saludo_sin_nombre": "Hola,",
	},
	"pt": {
		"asunto": "{hotel} · a sua reserva {ref}",
		"asunto_sin_reserva": "Mensagem de {hotel}",
		"saludo": "Olá {nombre},",
		"saludo_sin_nombre": "Olá,",
	},
	"en": {
		"asunto": "{hotel} · your booking {ref}",
		"asunto_sin_reserva": "Message from {hotel}",
		"saludo": "Hi {nombre},",
		"saludo_sin_nombre": "Hi,",
	},
}

# HR-444: la reserva que se soltó con el pago sin aprobar (kamra_uy.notifications.soltada). Textos nuevos: esperan el OK del
# fundador en su tanda. El asunto, el saludo y el pie son los del correo de contacto.
SOLTADA_FUENTE = "HR-444"
SOLTADA = {
	"es": "Mercado Pago no aprobó tu pago a tiempo y tu reserva se canceló. Ese pago quedó anulado.\n\n"
	      "Si todavía quieres venir, haz una reserva nueva en nuestra web o responde a este correo.",
	"pt": "O Mercado Pago não aprovou o seu pagamento a tempo e a sua reserva foi cancelada. Esse pagamento foi anulado.\n\n"
	      "Se ainda quiser vir, faça uma nova reserva no nosso site ou responda a este e-mail.",
	"en": "Mercado Pago did not approve your payment in time and your booking was cancelled. That payment was voided.\n\n"
	      "If you still want to come, make a new booking on our website or reply to this email.",
}


# --- HR-454: la campana y la copia al hotel (solo en español: los lee recepción) ------------------------------------------
BELL_CORREO_NO_VALIDO = "El correo de {huesped} no vale y no le llegó el de su reserva: corrígelo en su ficha y avísale."
RETENIDA = {
	"asunto": "Nueva Reserva sin confirmar",
	"titulo": "Reserva sin confirmar",
	"sin_habitacion": "No hay habitación para esta reserva. Búscale una en «Solicitudes de reserva», o arréglalo con la "
	                  "plataforma.",
	"por_revisar": "Revísala en «Solicitudes de reserva» antes de confirmarla.",
}

# --- HR-466: la «Reserva Modificada» del hotel, cuando la cambia una plataforma (solo en español: la lee recepción) ----------
MODIFICADA = {
	"asunto": "Reserva Modificada",
	"titulo": "Reserva modificada",
	"frase": "{canal} la cambió el {fecha} a las {hora} (hora de Uruguay).",
	"antes": "Antes",
	"ahora": "Ahora",
	"queda": "Cómo queda",
}


# HR-473 (la dirección, 10-12: «1: los totales · 2: También a las OTAs»), los textos NUEVOS del correo «Información de tu
# reserva» (el botón «Enviar información de la reserva» del panel: kamra_uy.notifications.resumen). Como PAGO, aparte de
# los aprobados (TEXTOS): fuente «HR-473», D-HR-48 (no esperan su OK; se listan para su tanda de textos). «{hotel}», el
# nombre de la Property; «{canal}», la plataforma de la reserva (o «plataforma»). El hotel solo ofrece desayuno, gratis en
# todas las habitaciones: «desayuno» se dice siempre y nunca otro régimen. El resto (referencia, llegada, salida, noches,
# habitación, huéspedes, total, pagado, pendiente, horario, cancelación, contacto, ayuda, despedida), el de TEXTOS y PAGO.
RESUMEN_FUENTE = "HR-473"
RESUMEN = {
	"es": {
		"asunto": "Información de tu reserva en {hotel}",
		"titulo": "Información de tu reserva",
		"intro": "Te enviamos la información actualizada de tu reserva. Estos son los datos de tu estadía.",
		"estado": "Estado",
		"estados": {"Pending Payment": "Pendiente de pago", "Confirmed": "Confirmada", "Checked In": "En curso",
		            "Checked Out": "Finalizada", "Cancelled": "Cancelada", "No Show": "No presentada"},
		"guardada": "Guardada hasta",
		"guardada_hasta": "{fecha} a las {hora}",
		"comidas": "Comidas",
		"desayuno": "Desayuno incluido",
		"llegada_estimada": "Hora estimada de llegada",
		"pendiente_hotel": "Pendiente en el hotel",
		"a_favor": "A tu favor",
		"nota_grupo": "La estadía se factura a la cuenta del grupo.",
		"nota_plataforma": "La estadía la cobró {canal}.",
		"plataforma": "la plataforma",
		"pedir_enlace": "Si quieres pagarlo ahora, pídenos el enlace.",
	},
	"pt": {
		"asunto": "Informações da sua reserva no {hotel}",
		"titulo": "Informações da sua reserva",
		"intro": "Enviamos as informações atualizadas da sua reserva. Estes são os dados da sua estadia.",
		"estado": "Situação",
		"estados": {"Pending Payment": "Pagamento pendente", "Confirmed": "Confirmada", "Checked In": "Em andamento",
		            "Checked Out": "Concluída", "Cancelled": "Cancelada", "No Show": "Não comparecimento"},
		"guardada": "Reservada até",
		"guardada_hasta": "{fecha} às {hora}",
		"comidas": "Refeições",
		"desayuno": "Café da manhã incluído",
		"llegada_estimada": "Horário previsto de chegada",
		"pendiente_hotel": "A pagar no hotel",
		"a_favor": "A seu favor",
		"nota_grupo": "A estadia é faturada na conta do grupo.",
		"nota_plataforma": "Quem cobrou a estadia foi {canal}.",
		"plataforma": "a plataforma",
		"pedir_enlace": "Se quiser pagar agora, é só pedir o link para nós.",
	},
	"en": {
		"asunto": "Your booking details at {hotel}",
		"titulo": "Your booking details",
		"intro": "Here is the latest information about your booking. These are the details of your stay.",
		"estado": "Status",
		"estados": {"Pending Payment": "Awaiting payment", "Confirmed": "Confirmed", "Checked In": "In progress",
		            "Checked Out": "Completed", "Cancelled": "Cancelled", "No Show": "No-show"},
		"guardada": "Held until",
		"guardada_hasta": "{fecha} at {hora}",
		"comidas": "Meals",
		"desayuno": "Breakfast included",
		"llegada_estimada": "Estimated arrival time",
		"pendiente_hotel": "To pay at the hotel",
		"a_favor": "In your favour",
		"nota_grupo": "The stay is billed to the group's account.",
		"nota_plataforma": "The stay was charged by {canal}.",
		"plataforma": "the platform",
		"pedir_enlace": "If you would like to pay it now, ask us for the link.",
	},
}

# 85B (el fundador, 28-12): el agradecimiento, una hora después de la salida. GRACIAS, el correo de las reservas directas:
# el cupón va aparte y sin condición (Google prohíbe dar algo a cambio de una reseña) y la opinión se le pide a todos por
# igual. GRACIAS_CHAT, el mensaje por el chat de Booking.com, Expedia y Airbnb: sin cupón, web, correo ni teléfono, que sus
# normas no los dejan. «{en_ciudad}» es la pieza de ese nombre con la ciudad de la Property, o nada si no la tiene.
GRACIAS_FUENTE = "85B"
GRACIAS = {
	"es": {
		"asunto": "Gracias por tu estadía en {hotel}",
		"en_ciudad": " en {ciudad}",
		"saludo": "Hola, {nombre}:",
		"saludo_sin_nombre": "Hola:",
		"gracias": "Gracias por elegir {hotel} para tu estadía{en_ciudad}. Ojalá hayas disfrutado de estos días y te hayas "
		           "sentido como en casa.",
		"resena_titulo": "¿Nos cuentas cómo te fue?",
		"resena": "Tu opinión ayuda a otros viajeros a elegir, y a nosotros, a mejorar. Te llevará solo un par de minutos.",
		"resena_boton": "Dejar mi reseña en Google",
		"resena_sin_enlace": "Puedes dejarla en Google.",
		"sugerencias": "Y si además tienes una sugerencia, o hubo algo que podríamos haber hecho mejor, escríbenos a "
		               "{correo}. Leemos todos los mensajes.",
		"porcentaje": "{n}\u00a0%",
		"cupon_titulo": "Un {descuento} para tu próxima estadía",
		"cupon": "En agradecimiento, te dejamos un {descuento} de descuento para cuando vuelvas. Úsalo al reservar en nuestra "
		         "web con el código {codigo}. Es tuyo, dejes o no una reseña.",
		"cupon_boton": "Reservar con mi descuento",
		"despedida": "¡Te esperamos pronto{en_ciudad}!",
		"firma": "El equipo de {hotel}",
	},
	"pt": {
		"asunto": "Obrigado pela sua estadia no {hotel}",
		"en_ciudad": " em {ciudad}",
		"saludo": "Olá, {nombre}!",
		"saludo_sin_nombre": "Olá!",
		"gracias": "Obrigado por escolher o {hotel} para a sua estadia{en_ciudad}. Esperamos que você tenha aproveitado "
		           "esses dias e se sentido em casa.",
		"resena_titulo": "Como foi a sua experiência?",
		"resena": "Sua opinião ajuda outros viajantes a escolher e nos ajuda a melhorar. Vai levar só alguns minutos.",
		"resena_boton": "Avaliar no Google",
		"resena_sin_enlace": "Você pode deixar sua avaliação no Google.",
		"sugerencias": "E se tiver alguma sugestão, ou se algo poderia ter sido melhor, escreva para {correo}. Lemos todas "
		               "as mensagens.",
		"porcentaje": "{n}%",
		"cupon_titulo": "{descuento} de desconto na sua próxima estadia",
		"cupon": "Para agradecer, deixamos {descuento} de desconto para quando você voltar. É só usar o código {codigo} ao "
		         "reservar no nosso site. O desconto é seu, com ou sem avaliação.",
		"cupon_boton": "Reservar com meu desconto",
		"despedida": "Esperamos ver você de novo em breve{en_ciudad}!",
		"firma": "Equipe do {hotel}",
	},
	"en": {
		"asunto": "Thank you for staying at {hotel}",
		"en_ciudad": " in {ciudad}",
		"saludo": "Hi {nombre},",
		"saludo_sin_nombre": "Hi there,",
		"gracias": "Thank you for choosing {hotel} for your stay{en_ciudad}. We hope you enjoyed your time here and felt "
		           "right at home.",
		"resena_titulo": "How was your stay?",
		"resena": "Your review helps other travellers decide where to stay, and it helps us get better. It will "
		          "only take a couple of minutes.",
		"resena_boton": "Leave a Google review",
		"resena_sin_enlace": "You can leave it on Google.",
		"sugerencias": "And if you have a suggestion, or there was something we could have done better, write to us at "
		               "{correo}. We read every message.",
		"porcentaje": "{n}%",
		"cupon_titulo": "{descuento} off your next stay",
		"cupon": "As a thank-you, here is {descuento} off for when you come back. Just enter the code {codigo} when you book "
		         "on our website. It is yours whether or not you leave a review.",
		"cupon_boton": "Book with my discount",
		"despedida": "We hope to see you again soon{en_ciudad}!",
		"firma": "The {hotel} team",
	},
}
GRACIAS_CHAT = {
	"es": {
		"saludo": "Hola, {nombre}: gracias",
		"saludo_sin_nombre": "Hola: gracias",
		"gracias": "{saludo} por elegir {hotel} para tu estadía{en_ciudad}. Ojalá la hayas disfrutado y te hayas sentido como "
		           "en casa.",
		"pide": "¿Nos dejas tu opinión en {plataforma}? Ayuda a otros viajeros a elegir, y a nosotros, a mejorar.",
		"con_enlace": "Puedes hacerlo aquí: {enlace}",
		"con_enlace_viajes": "Puedes hacerlo aquí, en tus viajes: {enlace}",
		"sin_enlace": "Puedes hacerlo en tus viajes de {plataforma}.",
		"notas": {"Booking.com": "Booking.com también te escribirá en un par de días para pedírtela."},
		"sugerencias": "Si además tienes una sugerencia, responde a este mensaje: lo leemos todo.",
		"despedida": "¡Te esperamos pronto! El equipo de {hotel}",
	},
	"pt": {
		"saludo": "Olá, {nombre}! Obrigado",
		"saludo_sin_nombre": "Olá! Obrigado",
		"gracias": "{saludo} por escolher o {hotel} para a sua estadia{en_ciudad}. Esperamos que você tenha aproveitado e se "
		           "sentido em casa.",
		"pide": "Você pode deixar sua avaliação no {plataforma}? Ela ajuda outros viajantes a escolher e nos ajuda a melhorar.",
		"con_enlace": "É só clicar aqui: {enlace}",
		"con_enlace_viajes": "É só clicar aqui e entrar nas suas viagens: {enlace}",
		"sin_enlace": "É só entrar nas suas viagens no {plataforma}.",
		"notas": {"Booking.com": "O Booking.com também vai escrever para você em um ou dois dias pedindo a avaliação."},
		"sugerencias": "Se tiver alguma sugestão, é só responder a esta mensagem: lemos tudo.",
		"despedida": "Até breve! Equipe do {hotel}",
	},
	"en": {
		"saludo": "Hi {nombre}, thank you",
		"saludo_sin_nombre": "Hi there, thank you",
		"gracias": "{saludo} for choosing {hotel} for your stay{en_ciudad}. We hope you enjoyed it and felt right at home.",
		"pide": "Would you leave us a review on {plataforma}? It helps other travellers decide where to stay, and it helps us "
		        "get better.",
		"con_enlace": "You can do it here: {enlace}",
		"con_enlace_viajes": "You can do it here, under your trips: {enlace}",
		"sin_enlace": "You will find it under your trips on {plataforma}.",
		"notas": {"Booking.com": "Booking.com will also write to you in a couple of days to ask for it."},
		"sugerencias": "If you have a suggestion too, just reply to this message: we read everything.",
		"despedida": "We hope to see you again soon! The {hotel} team",
	},
}

# 101B (el fundador, 31-12): la factura, por correo y en PDF, unos minutos después de emitirse (kamra_uy/fiscal/envio.py).
# Al huésped, de tú y en el idioma de su reserva; a una empresa con RUT (`empresa`), de usted y en español: es uruguaya.
# El nombre del comprobante (e-Ticket, e-Factura…) es el oficial de la DGI y no se traduce.
FACTURA_FUENTE = "101B"
FACTURA = {
	"es": {
		"asunto": "Tu factura de {hotel}: {numero}",
		"saludo": "Hola, {nombre}:",
		"saludo_sin_nombre": "Hola:",
		"entrada": "Te enviamos tu factura. Está adjunta a este correo, en PDF.",
		"comprobante": "Comprobante",
		"numero": "Número",
		"fecha": "Fecha",
		"total": "Total",
		"duda": "Si ves algún error o tienes alguna duda, responde a este correo.",
		"firma": "El equipo de {hotel}",
		"adjunto": "Factura {numero}.pdf",
	},
	"empresa": {
		"asunto": "Factura de {hotel}: {numero}",
		"saludo_sin_nombre": "Estimado cliente:",
		"entrada": "Le enviamos la factura a nombre de {empresa}. Está adjunta a este correo, en PDF.",
		"comprobante": "Comprobante",
		"numero": "Número",
		"fecha": "Fecha",
		"total": "Total",
		"duda": "Si ve algún error o tiene alguna duda, responda a este correo.",
		"firma": "El equipo de {hotel}",
		"adjunto": "Factura {numero}.pdf",
	},
	"pt": {
		"asunto": "Sua fatura do {hotel}: {numero}",
		"saludo": "Olá, {nombre}!",
		"saludo_sin_nombre": "Olá!",
		"entrada": "Enviamos a sua fatura em anexo, em PDF.",
		"comprobante": "Documento",
		"numero": "Número",
		"fecha": "Data",
		"total": "Total",
		"duda": "Se encontrar algum erro ou tiver alguma dúvida, é só responder a este e-mail.",
		"firma": "Equipe do {hotel}",
		"adjunto": "Fatura {numero}.pdf",
	},
	"en": {
		"asunto": "Your invoice from {hotel}: {numero}",
		"saludo": "Hi {nombre},",
		"saludo_sin_nombre": "Hi there,",
		"entrada": "Your invoice is attached to this email as a PDF.",
		"comprobante": "Document",
		"numero": "Number",
		"fecha": "Date",
		"total": "Total",
		"duda": "If you spot a mistake or have any questions, just reply to this email.",
		"firma": "The {hotel} team",
		"adjunto": "Invoice {numero}.pdf",
	},
}
