"""El panel de Kamra de este hotel: qué entradas ve cada papel (HR-477). ES LA LISTA QUE SE EDITA.

Kamra trae 10 apps y 114 entradas; el hotel usa una parte. Esta lista dice cuál, por perfil. Llega a Kamra por el canal
del paquete (`uruguay.DESK_PANEL` → `kamra.localization.desk_panel` → `kamra.api.property_locale["desk_panel"]`) y el
panel la aplica en un solo punto (`frontend/src/lib/deskPanel.ts`): menú lateral, selector de apps y /apps, Ctrl+K,
informes, botones sueltos y, por dirección, el aviso «Esta pantalla no está en el menú de este hotel.».

Reglas:
- **Solo quita, nunca da.** Una entrada sale solo si Kamra ya se la daba a ese usuario (su papel y sus permisos). Poner
  aquí una ruta no abre nada a quien no la tenía. Ocultar no borra datos ni cambia reglas.
- **Perfiles, en orden; vale el primero que encaja.** `roles`: los papeles que lo eligen. `only: True`: además, TODOS los
  papeles de Kamra del usuario tienen que estar en `roles` (alguien de recepción que además es de Finanzas no es
  «recepción»).
- **Quien no encaja en ningún perfil** (Limpieza, Finanzas, Ingresos, mezclas) ve el menú de Kamra de siempre, sin las
  entradas que no estén en NINGUNA lista de aquí (ni bajo un `also`).
- `apps`: las apps del perfil, en orden; cada una con sus grupos (`title` = el rótulo del grupo en inglés, como en
  Kamra; "" sin rótulo) y sus rutas en el orden del menú. Una ruta puede venir de otra app de Kamra (Mi caja está en
  Finanzas, WhatsApp en Operaciones): se trae por su ruta. Una app que se queda sin entradas no sale.
- `also`: prefijos de ruta que siguen abiertos por dirección sin estar en el menú (las secciones de Configuración).
- `home`: el «Hoy» fijo del perfil (widgets arriba, izquierda, derecha y ocultos), sin «Personalizar». None = el «Hoy» de
  siempre.
- `charge_types`: los cargos a mano del folio, en orden; el primero es el que viene puesto.
- Las rutas de detalle (una reserva, un folio, una tarjeta de registro) pasan siempre: solo se ocultan las páginas del
  menú.

Para DEVOLVER una entrada: añade su ruta al grupo que toque (la tabla de rutas está abajo) y despliega. Para QUITARLA:
bórrala. Si una subida de Kamra trae entradas nuevas, nacen ocultas: decide aquí si se añaden.

Rutas de Kamra (2.8.6) y su nombre en el panel:
  /  Hoy · /assistant  Agente Kamra · /reservations  Reservas · /in-house  Alojados · /tape  Calendario de ocupación ·
  /room-board  Panel de habitaciones · /ota-messages  Mensajes de las plataformas · /whatsapp  WhatsApp ·
  /guests  Historial de huéspedes · /companies  Empresas · /groups  Reserva de grupo ·
  /room-swap  Intercambiar Habitaciones (82A, solo administración) · /billing  Facturación ·
  /facturas  Facturas pendientes (del paquete; fuera del menú desde Caja Mayor, D-HR-153) · /caja-mayor  Caja Mayor
  (HR-487) · /extra-payments  Enlace de Pagos Extra (HR-525) · /cashier  Mi caja · /end-of-day  Auditoría nocturna ·
  /reports  Informes · /calendar  Calendario · /crs  Central de reservas · /room-blocks  Bloqueos de habitaciones ·
  /recreation  Recreación · /housekeeping-board  Panel de limpieza · /housekeeping  Tareas · /laundry  Lavandería ·
  /lost-found  Objetos perdidos · /kamra/hk  Aplicación para celular · /tickets  Solicitudes de huéspedes ·
  /channels  Canales · /dashboard  Panel de ingresos · /owner  Vista del propietario · /channel-manager  Gestor de
  canales · /ota-mappings  Correspondencia de tipos de habitación · /rate-calendar  Calendario de tarifas ·
  /rate-plans  Planes tarifarios · /seasons  Temporadas · /channel-restrictions  Restricciones · /packages  Paquetes ·
  /guardrails  Límites de tarifas · /vouchers  Vales · /long-stay  Descuentos por estadía larga · /meal-plans  Planes
  de comidas · /experiences  Experiencias · /travel-agents  Agencias de viajes · /cashier/board  Todas las cajas ·
  /cashier/sessions  Sesiones · /cashier/petty-cash  Caja chica · /shifts  Entrega de turno · /cashier/fx  Cambio de
  moneda · /folio-history  Historial del folio · /allowances  Ajustes por aprobar · /receivables  Cuentas por cobrar ·
  /ledgers  Cuadre contable · /payables  Cuentas por pagar · /cash-forecast  Previsión de caja · /profit-and-loss
  Pérdidas y ganancias · /transaction-codes  Códigos de transacción · /reason-codes  Códigos de motivo ·
  /accounting-export  Exportación contable · /booking-settings/links  Enlaces de reserva · /booking-settings/profile,
  amenities, photos, policies, payments, faq, seo  la página de reservas de Kamra · /settings/general  Configuración ·
  /settings/staff  Personal y acceso · /health  Estado del sistema · /floors  Pisos · /room-types  Tipos de
  habitación · /rooms  Habitaciones · /unit-owners  Propietarios de unidades · /activity  Registro de actividad ·
  /marketplace  Catálogo de integraciones · /developers  Desarrolladores · /go-live  Importación inicial · /setup
  Nuevo alojamiento · /finish-setup  Completar configuración · /app  Escritorio de Frappe.

Cargos a mano de Kamra: Food & Beverage, Minibar, Laundry, Spa, Taxi, Early Check-in, Late Checkout, Pet Charge,
Stolen / Damaged Items, Misc. El hotel solo cobra el alojamiento (D-HR-32, D-HR-54).

Decidido con el fundador el 10-12-2026 (maquetas de HR-477): la lista de la maqueta tal cual; lo configurado una vez
(la página de reservas salvo «Enlaces de reserva», Pisos, Importación inicial, Completar configuración) fuera también
del menú de administración; los cuatro cargos a mano de abajo.
"""

DESK_PANEL = {
	"profiles": [
		# administración: el fundador (entra como Administrator), el Gerente (Hotel Admin) y System Manager.
		# 5 apps en lugar de 10; una sola «Configuración» (la de Administración, con todas sus secciones).
		{
			"id": "administracion",
			"roles": ["Hotel Admin", "System Manager", "Administrator"],
			"only": False,
			"apps": [
				{"app": "front-desk", "groups": [  # Recepción: lo de recepción, más Agente Kamra e Informes
					{"title": "", "paths": ["/assistant", "/", "/reservations", "/in-house", "/tape", "/room-board"]},
					{"title": "Messages", "paths": ["/ota-messages", "/whatsapp", "/tickets"]},  # Solicitudes: su campana lleva ahí
					{"title": "Guests", "paths": ["/guests", "/companies", "/groups", "/room-swap"]},  # Intercambiar Habitaciones, solo administración (82A)
					# Caja Mayor primero (HR-487) y, junto a ella, «Enlace de Pagos Extra» (HR-525); /facturas fuera del menú (D-HR-153): sigue abierta por dirección
					{"title": "Accounts", "paths": ["/caja-mayor", "/extra-payments", "/billing", "/cashier", "/end-of-day"]},
					{"title": "", "paths": ["/reports"]},
				]},
				{"app": "housekeeping", "groups": [  # Limpieza
					{"title": "", "paths": ["/housekeeping-board", "/housekeeping", "/kamra/hk"]},
				]},
				{"app": "revenue", "groups": [  # Ingresos; «Enlaces de reserva» viene del Motor de reservas (D-HR-141)
					{"title": "", "paths": [
						"/dashboard", "/rate-calendar", "/rate-plans", "/seasons", "/channel-restrictions", "/vouchers",
						"/travel-agents", "/channel-manager", "/ota-mappings", "/booking-settings/links",
					]},
				]},
				{"app": "finance", "groups": [  # Finanzas
					{"title": "Cashier", "paths": ["/cashier/board", "/cashier/sessions"]},
					{"title": "Billing", "paths": ["/folio-history", "/allowances"]},
					{"title": "Books", "paths": [
						"/receivables", "/ledgers", "/accounting-export", "/transaction-codes", "/reason-codes",
					]},
				]},
				{"app": "admin", "groups": [  # Administración; Canales viene de Operaciones
					{"title": "", "paths": [
						"/settings/general", "/settings/staff", "/rooms", "/room-types", "/channels", "/activity",
						"/health", "/app",
					]},
				]},
			],
			"also": ["/settings"],  # todas las secciones de Configuración siguen abiertas desde su menú
			"home": None,  # su «Hoy» de siempre: con las cifras de dinero y «Personalizar»
		},
		# recepción: Front Desk y Auditoría nocturna (la hace alguien de recepción). Un solo menú de 15 entradas, sin
		# selector de apps; Mi caja (de Finanzas), WhatsApp y Solicitudes (de Operaciones) se traen aquí. Solicitudes:
		# lo que el conserje de WhatsApp pasa a recepción (create_request); su campana lleva a /tickets.
		{
			"id": "recepcion",
			"roles": ["Front Desk", "Night Auditor"],
			"only": True,
			"apps": [
				{"app": "front-desk", "groups": [
					{"title": "", "paths": ["/", "/reservations", "/in-house", "/tape", "/room-board"]},
					{"title": "Messages", "paths": ["/ota-messages", "/whatsapp", "/booking-settings/links", "/tickets"]},  # los enlaces, para atender WhatsApp (87A)
					{"title": "Guests", "paths": ["/guests", "/companies", "/groups"]},
					{"title": "Accounts", "paths": ["/billing", "/cashier", "/end-of-day"]},  # /facturas, fuera (D-HR-153)
				]},
			],
			"also": [],
			# su «Hoy» fijo, sin «Personalizar» ni el cuadro de limpieza ni las tareas
			"home": {
				"top": ["kpis"],
				"left": ["booking_requests", "platform_collections", "arrivals", "departures"],
				"right": ["room_board", "in_house"],
				"hidden": ["housekeeping", "open_tasks"],
			},
		},
	],
	# los cargos a mano del folio; el primero viene puesto
	"charge_types": ["Misc", "Early Check-in", "Late Checkout", "Stolen / Damaged Items"],
}
