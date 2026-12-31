app_name = "kamra_uy"
app_title = "Kamra UY"
app_publisher = "Hotel Roosevelt"
app_description = "Localización uruguaya de Kamra PMS para el Hotel Roosevelt"
app_email = "kamra-uy@hotel-roosevelt.test"
app_license = "agpl-3.0"

# kamra_uy extiende Kamra: se instala después de kamra en el mismo sitio.
required_apps = ["kamra"]

# Paquete de país de Kamra (kamra.localization.pack_for_country): toma el ÚLTIMO valor del hook, y kamra_uy se instala
# después de kamra, así que este reclama «Uruguay» (vendor/kamra/kamra/hooks.py, kamra_localization).
kamra_localization = {"Uruguay": "kamra_uy.localization.uruguay"}
# HR-558: los convertidores de recepción dicen el día del BCU de la cotización, no el de la fecha de negocio
kamra_rate_origin = ["kamra_uy.fiscal.fx.rate_origin"]
# HR-448d: lo que se carga en la cuenta de una estancia lleva el IVA con el que saldrá en su CFE (el minibar de un alojado
# es hospedaje), no el 22 % de la comida de la localización: la cuenta cobra lo que se factura (kamra.api._resolve_charge_gst)
kamra_charge_tax_rate = ["kamra_uy.fiscal.connector.charge_rate"]

# HR-444: la reserva que se suelta con el pago del huésped sin aprobar: su correo (kamra.reservation_state)
kamra_hold_released_in_review = ["kamra_uy.notifications.soltada.on_released"]

# R2-4 (HR-490) y 91B: el movimiento de Caja Mayor salda el folio antes de un check-out sin diálogo (el automático, varias
# a la vez, el fin de día, un grupo), como en el diálogo (kamra.checkout.settle_and_check_out, saldo.before_auto_check_out)
kamra_before_auto_check_out = ["kamra_uy.caja.saldo.before_auto_check_out"]
# HR-511: y, en cualquier check-out antes del día previsto, las noches que ese check-out publica; la hoja lo dice antes
kamra_before_check_out = ["kamra_uy.caja.saldo.before_check_out"]
# HR-548: el movimiento de Caja Mayor, que no apunta nada en el folio antes de la llegada, cuenta como dinero: una reserva
# que espera su pago no se cancela al vencer el plazo, una llegada cuenta como garantizada, y el No Show de la auditoría
# salda su penalidad con él (la cancelación, en on_reservation_update)
kamra_paid_outside_bills = ["kamra_uy.caja.saldo.paid_outside"]
# HR-553 (D-HR-172): lo mismo de muchas a la vez, para «Hoy» y la ficha: lo pagado en Caja Mayor cuenta como cobrado
kamra_paid_outside_bills_of = ["kamra_uy.caja.saldo.paid_outside_of"]
# HR-553b: las de tarjeta virtual con dinero del huésped por devolver, para «Hoy» aunque su cuenta esté en cero
kamra_paid_outside_to_give_back = ["kamra_uy.caja.saldo.to_give_back"]
# D-HR-203: el huésped que pagó en Caja Mayor con su tarjeta lo declara en la hoja del check-in (kamra.guest_card)
kamra_guest_card_outside = ["kamra_uy.caja.saldo.guests_card"]
kamra_after_no_show = ["kamra_uy.caja.saldo.after_no_show"]

# HR-332: la reserva que toma recepción sin pagar queda en «Pago pendiente» y vence sola como la de la web
# (kamra.api._desk_booking_waits_for_payment, kamra.reservation_state.expire_holds). HR-437 (el fundador, 07-12, en vez de
# los 120 minutos de H3 de D-HR-65): la hecha a mano espera el pago 24 horas (desk_hold_minutes, 1440); la de la web sigue
# con la retención de la propiedad (hold_minutes, 120). HR-456 (D-HR-122): esas 24 horas son lo que vale TODO enlace que
# manda el hotel y cuentan desde que se manda (kamra.payments.link_sent); sin enlace mandado no vence. HR-456 (D-HR-123):
# a quien pagó toda la estadía y no llega la primera noche se le guarda un día más (hold_paid_arrivals). Son los valores por defecto de las propiedades del sitio; lo que
# una guarde en Ajustes manda (vendor/kamra/kamra/settings.py, kamra_setting_defaults).
# HR-426 (D-426-3): Kamra 2.8.6 aplica por primera vez el tope de devolución en efectivo por cajero (max_cash_refund,
# 5000 por defecto; 0 = sin tope) y recepción no es supervisora: el hotel sigue sin tope, como hasta la 2.8.2. Los
# Cashier y Property Setting que ya guardaban el 5000 de antes (sin efecto) los pone a 0 el parche sin_tope_efectivo.
# HR-452 (N-9): el cierre avisa de un alojado que debe más de 50 dólares; el 50000 de Kamra son rupias y no avisaba nunca.
# HR-448 (H14 de D-HR-65): a quien se va antes se le devuelven las noches que no usa; Kamra cobra todas si nadie lo cambia.
# HR-466 (D-HR-127): el cambio de dólares a pesos es el mismo en todas partes: la caja, sin el 2 % de margen de Kamra.
kamra_setting_defaults = {"hold_unpaid_desk_bookings": 1, "desk_hold_minutes": 1440, "hold_paid_arrivals": 1,
                          "max_cash_refund": 0, "na_high_balance_threshold": 50, "early_departure_fee": "None",
                          "fx_margin_pct": 0}

# Campos propios (tasas de IVA de la propiedad, país de residencia del huésped) y las opciones de modo de pago que
# añaden «Tarjeta local» y «Tarjeta extranjera». Solo lo del módulo Kamra UY: nunca lo de otra app.
fixtures = [
	{"dt": "Custom Field", "filters": [["module", "=", "Kamra UY"]]},
	{"dt": "Property Setter", "filters": [["module", "=", "Kamra UY"]]},
]

# Alcance por propiedad (HR-152): los doctypes de kamra_uy con Link `property` a Property siguen la regla de los de
# Kamra (_PROPERTY_SCOPED en vendor/kamra/kamra/hooks.py, kamra.authz). Con kamra_strict_property_scope, quien no tiene
# User Permission de Property (salvo Administrator y System Manager) no los lista ni los lee, y una fila sin propiedad
# solo la ve quien ve toda la cadena; sin la bandera no añaden nada y filtra el User Permission de Frappe por el Link.
# Frappe suma los hooks de todas las apps. Quien escribe con ignore_permissions (el receptor de core, sin sesión; el
# botón de /contingencia) y lee con get_all no pasa por aquí. Van como literales: los tests unitarios leen este fichero
# con ast.literal_eval, sin importar frappe.
permission_query_conditions = {
	"UY Contingency Settings": "kamra.authz.property_query_conditions",
	"UY Contingency Snapshot": "kamra.authz.property_query_conditions",
	"UY Core Event": "kamra.authz.property_query_conditions",
	"UY Receipt": "kamra.authz.property_query_conditions",
	# HR-386: los ajustes y los envíos del conserje, por propiedad como los demás
	"UY Conserje Settings": "kamra.authz.property_query_conditions",
	"UY Conserje Delivery": "kamra.authz.property_query_conditions",
	"UY Conserje Knowledge Review": "kamra.authz.property_query_conditions",  # HR-397
	"UY Booking Link Price": "kamra.authz.property_query_conditions",  # HR-561
	"UY Thanks Settings": "kamra.authz.property_query_conditions",  # 85B
	"UY Guest Register File": "kamra.authz.property_query_conditions",  # 86C
	"UY Guest Register Entry": "kamra.authz.property_query_conditions",  # 86C
}
has_permission = {
	"UY Contingency Settings": "kamra.authz.property_has_permission",
	"UY Contingency Snapshot": "kamra.authz.property_has_permission",
	"UY Core Event": "kamra.authz.property_has_permission",
	"UY Receipt": "kamra.authz.property_has_permission",
	"UY Conserje Settings": "kamra.authz.property_has_permission",
	"UY Conserje Delivery": "kamra.authz.property_has_permission",
	"UY Conserje Knowledge Review": "kamra.authz.property_has_permission",  # HR-397
	"UY Booking Link Price": "kamra.authz.property_has_permission",  # HR-561
	"UY Thanks Settings": "kamra.authz.property_has_permission",  # 85B
	"UY Guest Register File": "kamra.authz.property_has_permission",  # 86C
	"UY Guest Register Entry": "kamra.authz.property_has_permission",  # 86C
}

# Modo contingencia sin sincronización (HR-34). El informe diario sale a las 07:00 de la propiedad: Frappe evalúa los
# cron en la zona del SISTEMA, así que el trabajo corre cada hora y kamra_uy.pure.contingency.is_daily_report_hour
# decide. Cada cambio de reserva recalcula sus fechas y avisa solo de lo nuevo (kamra_uy/contingency/alerts.py).
# Conector fiscal (HR-28): el barrido reintenta los CFE pendientes y pone al día los que esperan su aviso.
# Monitoreo (HR-21): el latido del programador, en cada tick (Frappe 16 encola los cron cada 4 min); si envejece, la
# señal «programador» de /api/method/kamra_uy.health.status se pone roja y el vigía de deploy/monitoring avisa.
scheduler_events = {
	"cron": {
		# HR-386: los envíos al conserje que tocan reintentar (kamra_uy/conserje/outbox.py)
		"* * * * *": ["kamra_uy.health.beat.heartbeat", "kamra_uy.conserje.outbox.retry_due"],
		# HR-454: otro intento para los correos que Frappe dejó en «Error» (kamra_uy/notifications/cola.py)
		"*/30 * * * *": ["kamra_uy.notifications.cola.reintenta"],
		"0 * * * *": ["kamra_uy.contingency.alerts.daily_report"],
		# HR-359: también el recibo del cobro que no se pudo emitir al cobrar (kamra_uy/receipts/issue.py)
		# HR-558: la cotización del BCU del día, guardada antes de que la pida un convertidor (kamra_uy/fiscal/fx.py, warm)
		"*/5 * * * *": ["kamra_uy.fiscal.sync.sweep", "kamra_uy.fiscal.forfeit.sweep", "kamra_uy.receipts.issue.sweep",
		                "kamra_uy.fiscal.fx.warm",
		                # 85B: el agradecimiento, una hora después de la salida (kamra_uy/notifications/gracias.py)
		                "kamra_uy.notifications.gracias.sweep",
		                # 101B: la factura, por correo, unos minutos después de emitirse (kamra_uy/fiscal/envio.py)
		                "kamra_uy.fiscal.envio.sweep"],
	},
	# HR-314: las consultas del formulario de contacto de la web, fuera de la cola de correo en cuanto salen
	# (kamra_uy/contact/form.py)
	"hourly": ["kamra_uy.contact.form.purge"],
	# HR-386: fuera los envíos al conserje ya entregados o caídos de más de 7 días (kamra_uy/conserje/outbox.py)
	"daily": ["kamra_uy.conserje.outbox.prune"],
}

# Conector fiscal (HR-28, D-HR-32): el IVA de la estancia y su CFE en el check-in, el ajuste al cerrar la cuenta y la
# nota de crédito al anularla o al deshacer el check-in (kamra_uy/fiscal/events.py; nunca paran a recepción). HR-347: la
# seña que retiene una reserva cancelada o un no-show, en e-Ticket al 22 % con el IVA dentro, y su nota de crédito si
# se devuelve (kamra_uy/fiscal/forfeit.py: al cancelar, al cambiar su cuenta, al cargar el documento y en el barrido).
# Correo de confirmación de la reserva en línea (HR-227): la reserva web guarda al crearse el idioma de la página
# (before_insert) y, cuando un pago la confirma, encola un solo correo al huésped en ese idioma; nunca frena la
# confirmación (kamra_uy/notifications/confirmation.py).
# El IVA del residente al reservar (HR-266, D-HR-47): la reserva web guarda la residencia declarada (before_insert) y
# lleva desde que se crea el IVA de cada noche que facturará core (validate, antes que el de fiscal, que manda en el
# check-in); al entrar en casa, si el documento no coincide, la cuenta apunta la diferencia (on_update)
# (kamra_uy/booking/residence.py). HR-304: en Uruguay el check-in no se hace sin la residencia del huésped
# (require_at_check_in, el primero del validate): la factura sale en el check-in y nunca la supone.
# El recibo del hotel al cobrar la reserva antes del check-in (HR-349, D-HR-74): cada cobro nuevo del folio de una
# reserva que todavía no llegó deja su recibo, y la devolución de ese pago, su constancia (kamra_uy/receipts/issue.py).
# El vale de la reserva web (HR-377): si la reserva caduca sin pagar, devuelve el uso del vale (on_update), y el código
# del vale se guarda en mayúsculas (kamra_uy/booking/voucher.py).
doc_events = {
	# D-HR-200: solo `Administrator` toca las cuentas; nadie se cambia la contraseña (kamra_uy/cuentas.py)
	"User": {"before_validate": "kamra_uy.cuentas.guard_user", "before_rename": "kamra_uy.cuentas.guard_user",
	         "on_trash": "kamra_uy.cuentas.guard_user"},
	# y nadie saca del OAuth de Frappe un permiso que siga valiendo tras cambiar la contraseña
	"OAuth Client": {"before_validate": "kamra_uy.cuentas.no_oauth"},
	"OAuth Authorization Code": {"before_validate": "kamra_uy.cuentas.no_oauth"},
	"OAuth Bearer Token": {"before_validate": "kamra_uy.cuentas.no_oauth"},
	"Reservation": {
		"before_insert": [
			"kamra_uy.notifications.confirmation.remember_language",
			"kamra_uy.booking.residence.remember_declaration",
			"kamra_uy.booking.enlace.apunta_oferta",  # HR-561: la reserva con el precio de un enlace
		],
		"after_insert": "kamra_uy.contingency.alerts.on_reservation_change",
		"validate": [
			"kamra_uy.booking.residence.require_at_check_in",
			"kamra_uy.booking.residence.on_reservation_validate",
			"kamra_uy.fiscal.events.on_reservation_validate",
			"kamra_uy.notifications.grupo_cambio.on_reservation_validate",  # HR-524D: cómo estaba la reserva de varias
		],
		"on_update": [
			"kamra_uy.contingency.alerts.on_reservation_change",
			"kamra_uy.fiscal.events.on_reservation_update",
			"kamra_uy.fiscal.forfeit.on_reservation_update",
			"kamra_uy.notifications.confirmation.on_reservation_update",
			"kamra_uy.notifications.cancelada.on_reservation_update",
			"kamra_uy.notifications.modificada.on_reservation_update",
			"kamra_uy.booking.voucher.on_reservation_update",
			"kamra_uy.booking.residence.on_reservation_update",
			"kamra_uy.caja.saldo.on_reservation_update",  # HR-508 y HR-548, el último: con la cuenta del grupo ya repartida
		],
		"on_cancel": "kamra_uy.contingency.alerts.on_reservation_change",
		"on_trash": "kamra_uy.contingency.alerts.on_reservation_change",
	},
	"Folio": {"on_update": ["kamra_uy.fiscal.events.on_folio_update", "kamra_uy.fiscal.forfeit.on_folio_update",
	                      "kamra_uy.receipts.issue.on_folio_update",
	                      "kamra_uy.caja.saldo.on_folio_update"]},  # 69H: devolver en Kamra tras la nota de crédito
	"Cancelled Invoice": {"after_insert": "kamra_uy.fiscal.events.on_invoice_cancelled"},
	"Guest": {"on_update": ["kamra_uy.fiscal.events.on_guest_update", "kamra_uy.fiscal.forfeit.on_guest_update"]},
	# HR-460: un RUT mal escrito no se guarda, y corregido rehace las facturas de quien está en casa
	"Corporate Account": {"validate": "kamra_uy.fiscal.events.on_company_validate",
	                      "on_update": "kamra_uy.fiscal.events.on_company_update"},
	# HR-377: el código del vale, en mayúsculas al guardarlo (Kamra lo busca así; kamra_uy/booking/voucher.py)
	"Discount Voucher": {"validate": "kamra_uy.booking.voucher.normalize"},
	# Monitoreo (HR-21): cada Error Log a Sentry, sin datos personales (kamra_uy/health/sentry.py)
	"Error Log": {"after_insert": "kamra_uy.health.sentry.on_error_log"},
	# HR-454: el registro de los diarios, sin los datos del huésped que lleve el error (kamra_uy/health/trabajos.py)
	"Scheduled Job Log": {"on_change": "kamra_uy.health.trabajos.sin_datos_personales"},
	# El conserje (HR-386, kamra_uy/conserje): sus ajustes se validan y se le envían al guardarlos, y otra vez si cambia
	# la retención de mensajes de la propiedad; Booking.com no pasa a Automático sin verificar su autoservicio (R-SIA-7);
	# la supresión de un huésped (privacy.erase_guest) se le reenvía por reserva. Frappe suma los de vendor/kamra.
	"UY Conserje Settings": {"validate": "kamra_uy.conserje.settings.validate",
	                         "on_update": "kamra_uy.conserje.outbox.on_settings_update"},
	"Messaging Assistant Settings": {"validate": "kamra_uy.conserje.settings.guard_booking_auto"},
	"Agent Action Log": {"before_insert": "kamra_uy.conserje.outbox.before_action_log",
	                     "after_insert": "kamra_uy.conserje.outbox.on_action_log"},
	"Property": {"on_update": "kamra_uy.conserje.outbox.on_property_update"},
	# HR-393: aprobar, editar lo aprobado o quitarlo en «Lo que sabe la IA» (la lista de Kamra) le reenvía los ajustes;
	# HR-397: antes de aprobar, la revisión automática (enlaces, emails y teléfonos ajenos, órdenes a la IA, datos)
	"Assistant Knowledge Entry": {"validate": "kamra_uy.conserje.knowledge.on_entry_validate",
	                              "on_update": "kamra_uy.conserje.knowledge.on_entry_change",
	                              "on_trash": "kamra_uy.conserje.knowledge.on_entry_change"},
}

# HR-465: el hotel lleva su propio Kamra y lo actualiza con cada lote: sin la franja «Kamra X está disponible»
kamra_updates_managed = True

# El conserje (HR-386): cada mensaje nuevo de un huésped que el asistente de Kamra tiene que ver (HR-384) se le avisa por
# la cola firmada (kamra_uy/conserje/outbox.py), tras el commit de Kamra.
kamra_on_guest_message = ["kamra_uy.conserje.outbox.on_guest_message"]

# HR-393: cuando recepción contesta lo que el conserje no sabía (retención «falta información», HR-391), lo que contestó
# queda como propuesta Pendiente en «Lo que sabe la IA» (kamra_uy/conserje/knowledge.py), con la campana.
kamra_on_staff_answer = ["kamra_uy.conserje.knowledge.on_staff_answer"]

# HR-400: las gestiones de la IA (fase 3). Kamra, tras su commit, pide mandar al titular el enlace de un solo uso para
# confirmar un cambio de fechas o una cancelación (al correo de la confirmación de la reserva y, con C-1, a su WhatsApp)
# y, aplicado el cambio, el correo «Cambio aplicado» (kamra_uy/notifications/cambio.py).
kamra_on_change_link = ["kamra_uy.notifications.cambio.on_change_link"]
kamra_on_change_applied = ["kamra_uy.notifications.cambio.on_change_applied"]
# HR-398b: a qué correo salió la confirmación de una reserva, para siempre (la cola de correo de Frappe se borra a los 30
# días): Kamra le pregunta a kamra_uy si el correo del huésped es ese (kamra_uy/notifications/confirmation.py, went_to).
kamra_holder_email = ["kamra_uy.notifications.confirmation.went_to"]
# HR-426: la reserva de la web con el teléfono y el nombre de un perfil que tiene OTRO correo va a un perfil nuevo con el
# escrito (Kamra 2.8.6 ya no cambia el correo del perfil hallado: los correos de esta reserva irían al viejo)
kamra_public_booking_guest = ["kamra_uy.booking.perfil.guest_for_web_booking"]

# Monitoreo (HR-21): el cliente de Sentry de cada proceso, con el filtro de datos personales, también si lo creó Frappe
# (FRAPPE_SENTRY_DSN); y el escritorio sin el DSN, para que ningún error del navegador salga sin filtro.
before_request = ["kamra_uy.health.sentry.setup"]
# Una lista o un objeto donde una función espera un texto (un filtro en lugar de un nombre) se rechaza también en las
# de este paquete: la guarda es de Kamra (kamra/text_args.py)
kamra_text_argument_apps = ["kamra_uy"]
before_job = ["kamra_uy.health.sentry.setup"]
extend_bootinfo = ["kamra_uy.health.sentry.extend_bootinfo"]

# La puerta de entrada (HR-469, kamra_uy/puerta.py): el `cmd` solo si es el de su dirección, nada de Kamra por GET con la
# sesión abierta y ningún texto que cuelgue el saneado. La entrada ocurre antes que los auth_hooks: por eso va aparte.
auth_hooks = ["kamra_uy.puerta.guard"]
before_login = ["kamra_uy.puerta.login"]
on_login = ["kamra_uy.puerta.take_turn"]

# Los campos de la Reservation del correo de confirmación (HR-227): el idioma de la reserva web y cuándo salió el correo.
# Y la residencia declarada al reservar (HR-266, `uy_declared_residence`). Van por código y no en
# fixtures/custom_field.json, y se ponen al día al instalar y en cada migrate (idempotente).
# HR-314: el destinatario de las consultas de la web, un ajuste de la Property (kamra_uy/contact/form.py)
# HR-360: el documento de quien pagó por Mercado Pago, en la Reservation (kamra_uy/payments/payer.py)
# HR-236: la constancia del MINTUR de la agencia de viajes, en la Corporate Account (kamra_uy/fiscal/agency.py)
# HR-374: cuándo salió el aviso de cancelación al huésped, en la Reservation (kamra_uy/notifications/cancelada.py)
# HR-427: el correo de quien paga «Pagar tu reserva» sin correo del huésped, en el Folio (kamra_uy/payments/link_page.py)
# HR-447: la copia del documento se guarda con la factura, en cada despliegue (kamra_uy/fiscal/retention.py)
# HR-454: el registro de los trabajos diarios, que lee la señal «trabajos» del vigía (kamra_uy/health/trabajos.py)
after_install = ["kamra_uy.notifications.confirmation.ensure_fields", "kamra_uy.booking.residence.ensure_fields",
                 "kamra_uy.contact.form.ensure_fields", "kamra_uy.payments.payer.ensure_fields",
                 "kamra_uy.payments.link_page.ensure_fields", "kamra_uy.fiscal.agency.ensure_fields",
                 "kamra_uy.notifications.cancelada.ensure_fields", "kamra_uy.booking.enlace.ensure_fields",
                 "kamra_uy.notifications.gracias.ensure_fields",
                 "kamra_uy.health.trabajos.ensure_logs"]
after_migrate = ["kamra_uy.notifications.confirmation.ensure_fields", "kamra_uy.booking.residence.ensure_fields",
                 "kamra_uy.contact.form.ensure_fields", "kamra_uy.payments.payer.ensure_fields",
                 "kamra_uy.payments.link_page.ensure_fields", "kamra_uy.fiscal.agency.ensure_fields",
                 "kamra_uy.notifications.cancelada.ensure_fields", "kamra_uy.booking.enlace.ensure_fields",
                 "kamra_uy.notifications.gracias.ensure_fields",
                 "kamra_uy.fiscal.retention.keep_documents", "kamra_uy.health.trabajos.ensure_logs"]

# El IVA del residente al reservar (HR-266, D-HR-47): book de la página pública (la de la web y la de /book de Kamra)
# pide en Uruguay la residencia declarada y cobra con ella el IVA de cada noche, y booking_status lleva su desglose
# (kamra_uy/booking/residence.py). Frappe usa el último valor del hook: kamra no los toca. La búsqueda y la vitrina son
# las de Kamra (la fecha de apertura de HR-263 se quitó con HR-275, D-HR-49: las fechas las decide el fundador); la búsqueda
# solo añade el presupuesto por coste de HR-337 (kamra_uy/booking/stay_search.py).
override_whitelisted_methods = {
	# D-HR-200: sin enlaces para poner la contraseña; la propia, solo la cambia `Administrator` (kamra_uy/cuentas.py)
	"frappe.core.doctype.user.user.reset_password": "kamra_uy.cuentas.reset_password",
	"frappe.core.doctype.user.user.update_password": "kamra_uy.cuentas.update_password",
	"kamra.public_api.book": "kamra_uy.booking.residence.book",
	"kamra.public_api.booking_status": "kamra_uy.booking.residence.booking_status",
	# HR-337: la cotización pública con presupuesto por IP y ráfaga, medidos por noches (sin tope comercial: D-HR-49; el técnico, en Kamra)
	"kamra.public_api.search_stay": "kamra_uy.booking.stay_search.search_stay",
	# HR-524: varias habitaciones de una vez (la web, con dos o más): la búsqueda con el mismo presupuesto, por lo que
	# cuesta, y la reserva con la residencia, UNA para todas, como book (kamra_uy/booking/stay_search.py y residence.py)
	"kamra.public_api.search_rooms": "kamra_uy.booking.stay_search.search_rooms",
	"kamra.public_api.book_rooms": "kamra_uy.booking.residence.book_rooms",
	# HR-374: el formulario comercial de la empresa de Kamra, cerrado (kamra_uy/closed.py: sin lista blanca, 403)
	"kamra.public_api.hosting_enquiry": "kamra_uy.closed.hosting_enquiry",
	# HR-470: la clave personal que no caduca, cerrada (kamra_uy/closed.py): el MCP no está publicado y ninguna pantalla la usa
	"kamra.api.my_connector_credentials": "kamra_uy.closed.my_connector_credentials",
	# HR-377: el código de descuento de la web, con su motivo (no una frase en inglés) y un tope por IP
	"kamra.public_api.check_voucher": "kamra_uy.booking.voucher.check_voucher",
	# HR-413: el pago que registra recepción (el panel «Pago de la reserva» y «Añadir pago») pasa por el de Kamra tal cual
	# y, con todo asentado, manda UN correo al huésped con lo pagado y su recibo (kamra_uy/notifications/pago.py)
	"kamra.api.record_advance": "kamra_uy.notifications.pago.record_advance",
	"kamra.api.add_folio_payment": "kamra_uy.notifications.pago.add_folio_payment",
	# HR-454: y quien llega sin reserva y paga en el mostrador, su correo con lo pagado y el recibo
	"kamra.api.walk_in": "kamra_uy.notifications.pago.walk_in",
	# HR-419: «Enviar por correo» del enlace de pago (el panel de la reserva y el folio), con la marca y en el idioma de
	# la reserva (kamra_uy/notifications/enlace.py); la comprobación del enlace es la de Kamra
	"kamra.api.email_payment_link": "kamra_uy.notifications.enlace.email_payment_link",
	# HR-473: «Enviar información de la reserva» (el panel de la reserva), con la marca, en el idioma de la reserva y con
	# las cifras de la cuenta (kamra_uy/notifications/resumen.py); la comprobación de la reserva es la de Kamra
	"kamra.api.email_booking_summary": "kamra_uy.notifications.resumen.email_booking_summary",
	# HR-430: el correo con que recepción inicia una conversación (el cuadro «Iniciar conversación» de la reserva y de la
	# ficha), con la marca, en el idioma de la reserva y con las respuestas a reservas@ (kamra_uy/notifications/contacto.py)
	"kamra.guest_contact.start_email": "kamra_uy.notifications.contacto.start_email",
	# HR-476: «Reenviar confirmación de pago» (el panel de la reserva): el correo «pago» de su último cobro, tal cual
	# (kamra_uy/notifications/reenvio.py); cuándo se puede, la comprobación de Kamra (kamra/payment_receipt.py)
	"kamra.payment_receipt.email_payment_receipt": "kamra_uy.notifications.reenvio.email_payment_receipt",
}

# HR-430: el idioma de una reserva para Kamra (la plantilla de WhatsApp con que se inicia una conversación): el de la
# página con que se reservó (uy_booking_language)
kamra_reservation_language = ["kamra_uy.notifications.contacto.reservation_language"]

# 88G: el recibo del huésped en una dirección sin signos, /recibo/<recibo>/<clave> (www/recibo.py); y el paso a la web de
# los enlaces de pago, de un cambio y de reserva que salen por Expedia, /pagar/<idioma>#<token>, /cambio/<idioma>#<token> y
# /reservar/<idioma>#<datos> (www/pagar.py)
website_route_rules = [
	{"from_route": "/recibo/<path:dato>", "to_route": "recibo"},
	{"from_route": "/pagar/<idioma>", "to_route": "pagar"},
	{"from_route": "/cambio/<idioma>", "to_route": "pagar"},
	{"from_route": "/reservar/<idioma>", "to_route": "pagar"},
]
# 88G: lo que sale por el chat hacia Expedia, sin los signos que Expedia estropea (kamra_uy/notifications/expedia.py)
kamra_platform_message_text = ["kamra_uy.notifications.expedia.message_text"]

# HR-349: los recibos de la reserva, en sus conexiones del escritorio (kamra_uy/receipts/issue.py)
# Al borrar los datos de un huésped: lo que guarda de él el registro del Ministerio del Interior (86C) y el correo al que
# fueron sus facturas (101C)
kamra_guest_erased = ["kamra_uy.guest_register.on_guest_erased", "kamra_uy.fiscal.envio.on_guest_erased"]

override_doctype_dashboards = {"Reservation": ["kamra_uy.receipts.issue.reservation_dashboard"]}

# L34-web-1: el silencio de 2 h de la campana de reservas sin pagar y las huellas de conexión de cada reserva
# (kamra_uy/booking/bloqueo.py) sobreviven al frappe.clear_cache() de cada despliegue, como los contadores `rl:*`
persistent_cache_keys = ["uy_bloqueo:*"]
