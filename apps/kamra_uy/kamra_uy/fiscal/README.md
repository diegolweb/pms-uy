# Conector fiscal de Kamra (HR-28)

Kamra pide a core (`services/core`, HR-25 y HR-26) el IVA de cada línea y el CFE ante la DGI. Este paquete es el
módulo de Frappe «Fiscal» de kamra_uy (sus doctypes viven en `doctype/`).

## Cuándo pasa qué (D-HR-153: la factura sale de CAJA MAYOR, cuando el dueño pulsa «Generar factura»)

Desde D-HR-153 (13-12-2026, cambia D-HR-32) **ningún CFE sale solo**. La factura y su nota de crédito salen del
movimiento de Caja Mayor (`kamra_uy.caja.factura`, HR-485), con el importe puesto a mano y en la moneda del movimiento.
El camino de la reserva sigue entero en el código, tras un interruptor único: `model.AUTO_CFE = False`. Volver atrás
es ponerlo a `True`, y entonces vale la columna de la derecha (D-HR-32: la factura en el check-in, por la estancia).

| Momento en Kamra | Gancho (hooks.py) | Qué hace (`AUTO_CFE = False`, D-HR-153) | Con `AUTO_CFE = True` (D-HR-32) |
|---|---|---|---|
| Cobro antes del check-in: la seña o el total (`Folio.on_update`, línea `Advance`) | ninguno de este paquete (el recibo: `kamra_uy.receipts`) | **Ningún CFE** (HR-125, abajo). | Igual. |
| Check-in (`Reservation.validate`, con el huésped en casa) | `events.on_reservation_validate` | `determineIva` de cada noche con el país de residencia, el documento y si su copia está archivada; deja la tasa en `night_rates` (lo que Kamra cobra, D-HR-47). Core caído: el de las reglas de Kamra (HR-458), sin parar el check-in. **No cambia con D-HR-153.** | Igual, y la tarea «Check-in» lo vuelve a preguntar. |
| La moneda de la factura en el check-in (HR-316) | `api.invoice_currency` (kamra.localization) | `None`: Kamra no enseña el paso; la moneda es la del movimiento. | Dólares o pesos, a elegir. |
| Check-in (`on_update`, el estado pasa a Checked In) | `events.on_reservation_update` | **Ningún CFE ni tarea.** Lo cargado antes de llegar (noches y extras) a otra tasa se corrige en el momento (`connector.correct_stay_tax`): la cuenta cobra el IVA del check-in. Lo que core no contestó en el check-in no se le vuelve a preguntar (queda la regla de Kamra). | Tarea «Check-in» en UY CFE + cola tras el commit → CFE de la estancia, línea a línea. |
| Cierre de la cuenta (`Folio.on_update` → Closed) | `events.on_folio_update` | **Nada** (`connector.queue_task` no deja tarea). | Tarea «Close»: lo de todas las cuentas cerradas de la reserva contra lo ya facturado → CFE de ajuste o nota de crédito. |
| Anular la factura de Kamra (`Cancelled Invoice.after_insert`) | `events.on_invoice_cancelled` | **Nada.** | Tarea «Void»: nota de crédito de lo que deja de estar facturado. |
| Deshacer el check-in (Checked In → Confirmed, Cancelled o No Show) | `events.on_reservation_update` | **Nada.** | Tarea «Void»: nota de crédito. |
| La seña perdida (cancelada fuera de plazo o no-show) | `forfeit.on_*` y `forfeit.sweep` | **Nada**: `forfeit.queue` no deja tarea, y `process` y `sweep` no emiten (lo que quedara «Queued», queda). | e-Ticket de lo retenido (HR-347, abajo). |
| Se corrige la residencia o el documento del huésped en casa | `events.on_guest_update` | El IVA de las noches y de los extras ya cargados (lo que Kamra cobra; `correct_stay_tax`), sin tarea. | Y el CFE se corrige (tarea «Document»). |
| «Generar factura» y «Nota de crédito» en Caja Mayor | `kamra_uy.caja.factura` (HR-485) | El CFE del movimiento, en el momento. | Igual. |
| Cada 5 minutos | `sync.sweep` (scheduler_events) | Reintenta lo pendiente de Caja Mayor (filas con `movement`) y pregunta a core (`getCfe`) por los CFE en cola o en contingencia sin aviso en 10 minutos. | Y lo pendiente de las reservas. |
| Core avisa `cfe.updated` | `webhook.core_event` | Serie, número, CAE, QR, estado en la DGI o contingencia en UY CFE. | Igual. |

**El domicilio del comprador** (HR-495): la e-Factura lleva el domicilio fiscal de la empresa, que «Generar factura» pide
la primera vez y guarda en su ficha (`agency.fiscal_address`); la e-Factura de Exportación, dónde vive el huésped. El
comprobante del extranjero sin RUT es `EXPORT_CONSUMER_TYPE` (`caja/factura.py`): con `e-ticket` no se le pide nada más.
Es copia de `export_consumer` (`services/core/config/cfe.uy.yaml`): los dos cambian en el mismo commit.

**Lo que el camino viejo dejó preparado y nunca emitió** (C1 de D-HR-153: se retira): `retiro.listar()` lo enseña
(filas de reserva «Pending», o «Sent» con core en `queued`/`contingency`) y `retiro.retirar(names, reason)` lo retira en
core (`discard`, HR-488) y lo deja «Not needed» con el motivo. Nunca una emitida ni una registrada a mano. Lo corre el
hub con `bench execute` en el despliegue, tras enseñarle la lista al fundador (docstring de `retiro.py`).

La conciliación (`model.reconcile`) es la misma para todo: lo que debería estar facturado (la estancia o las cuentas
cerradas) contra lo que cubren los CFE menos sus notas de crédito, tasa a tasa. Las notas de crédito salen antes que el
CFE nuevo. Las filas de una reserva se procesan en orden y se para en la primera que no sale.

## La seña cobrada antes de la llegada: recibo, nunca CFE (HR-125, D-HR-74)

El estudio contable (D-HR-74, respuesta 4; la pregunta 11 de la lista vieja de HR-125): «con la reserva corresponde
recibo siempre. Incluso no corresponde factura hasta que se presta el servicio».

- **Cobrar la seña (o el total) antes del check-in no emite ningún CFE.** El cobro (el aviso `payment.approved` de core
  con `purpose` `deposit`, el enlace de pago o recepción) es una línea `Advance` del folio Guest. Su comprobante es el
  recibo del hotel `R-<n>` (`kamra_uy.receipts`, HR-349) y el de Mercado Pago. Ningún gancho de este paquete factura
  un cobro: `events.on_folio_update` solo actúa con la cuenta cerrada, y `forfeit.on_folio_update` solo con la
  reserva cancelada o no presentada.
- **El CFE del check-in factura la estancia entera, una sola vez, y descuenta la seña como lo ya cobrado.** Sus líneas
  son las noches de `connector.stay_lines`: la seña no se facturó antes, así que no se resta del importe facturado. La
  seña va en los `payments` del CFE (`connector._payments` del folio Guest, el mismo que Kamra reutiliza en el check-in,
  `kamra.folio.open_folio`). Al huésped le queda por pagar la estancia menos la seña, y al cerrar no sale otro CFE.
- **La seña perdida** (cancelación fuera de plazo o no-show) sí lleva CFE: e-Ticket con el 22 % dentro de lo retenido,
  o e-Factura si hay RUT, y su nota de crédito si después se devuelve algo (`forfeit.py`, HR-347).
- Lo fija `tests/test_connector.py` (`TestTheDepositBeforeArrival`): pagar la seña deja su recibo y ninguna fila en
  UY CFE; el check-in, un CFE por la estancia con la seña en `payments`; la salida cobra el resto, sin otro CFE.

## Estados de UY CFE

- `Pending`: falta mandarla (core caído, sin credenciales, en cola). Se ve en el folio como pendiente.
- `Sent`: core la aceptó; `core_status` sigue a core (`queued`, `issued`, `rejected`, `contingency`).
- `Done` / `Not needed`: una tarea que pidió CFE o notas de crédito, o que no hizo falta.
- `Needs attention`: core la rechazó (4xx) o falta algo que no se arregla solo (moneda que no es UYU ni USD, sin tipo
  de cambio del peso). Finanzas la revisa y la reintenta (`api.retry`) o registra lo emitido a mano (`api.record_manual`).

## Lo que lee de Kamra

- Huésped: `Guest.residence_country` (campo de HR-23), `id_type`, `id_number`; copia del documento =
  `Reservation.id_document` (sin descartar) o `Guest.id_file`; si Kamra la descartó a la salida, la que ya llevó una factura
  de la reserva. `id_retention` queda en «Store» en cada migrate (`retention.py`, HR-447). Si cambia el documento o su foto
  con el huésped en casa, `events.on_document_changed` corrige las noches, la cuenta y la factura. Sin país de residencia se factura como residente y queda
  marcado (`residence_assumed`).
- País del documento (HR-447): manda el que escribe recepción (`Guest.uy_document_country`), se llame como se llame el
  documento. Sin él, la cédula («National ID») es de Uruguay y el RG de Brasil solo si no lo contradicen la nacionalidad o
  lo declarado al reservar; si no, el check-in lo pide. La cédula de AR, BR, CL o PY va como DNI y la de otro país, como
  «otro».
- Comprador: e-Factura si la reserva es de una empresa (`Corporate Account.gstin`) con un RUT válido; si no, e-Ticket.
- Tipo de cambio: la cotización del BCU que carga Kamra (`Exchange Rate`, `market_rate`; `connector.fx_quote`): pesos
  por dólar. El CFE en pesos manda `1`.

## La moneda de la factura (HR-316, D-HR-57 y D-HR-60)

Los precios van siempre en la moneda de la propiedad (dólares): la tarifa, la web, la reserva, lo que cotiza recepción,
el folio y el IVA que decide `determineIva`. Solo el CFE puede ir en la otra moneda:
- Recepción la elige en la última pantalla del check-in de Kamra (kamra.localization, «the currency a stay is invoiced
  in»: `api.invoice_currency` da las dos monedas, la propuesta y la cotización de cada una; `kamra.api.check_in` pasa la
  elegida a `api.set_invoice_currency`, que la deja en `res.flags`). Por defecto, dólares si el check-in cae del 16 de
  noviembre al domingo de Turismo (`model.proposed_currency`, con `kamra_uy.pure.turismo`) y pesos el resto del año.
- La tarea «Check-in» de UY CFE guarda la moneda (`currency`); las de cierre y anulación siguen con esa
  (`connector.invoice_currency`). Se elige antes de emitir: después del check-in el CFE ya está pedido.
- En otra moneda que la de la reserva, `model.convert_lines` convierte línea a línea con la cotización del BCU
  (`model.conversion`, con los tipos de cambio a 6 decimales que lleva el CFE) y cada línea guarda en `source_amount` lo
  que era en la de la reserva: la conciliación (`model.coverage`, `model.reconcile`) cuenta en la de la reserva y la nota
  de crédito devuelve en la de su CFE (`invoice_amount`), a la proporción de cada línea. El CFE guarda
  `source_currency` y `source_fx_rate`; /facturas enseña el tipo de cambio que hay que copiar en el portal
  (`model.fx_note`). El CFE en pesos no lleva tipo de cambio (la DGI lo pide solo en moneda extranjera).
- Qué cotización pide la DGI (de qué día y de qué tipo) lo confirma el contador: HUECO H16 de
  `docs/operacion/huecos.md`.
- Credenciales: el Payment Gateway Settings de la propiedad (HR-30): `key_id` (la propiedad en core), `key_secret`
  (clave con `fiscal:write`) y `webhook_secret`. `hr_core_base_url` en site_config.

## Para recepción y Finanzas (`api.py`)

`folio_cfe` (bloque CFE del folio o su contingencia), `preview` (el IVA que llevará cada noche y qué falta),
`process_now`, `retry` y `record_manual`. `api.invoice_print_block` tiene la firma de `invoice_print_block` de los
paquetes de Kamra: el paquete de Uruguay la puede exponer tal cual cuando la factura impresa pinte el bloque.

**La hoja impresa** (72C): `/factura?n=<UY CFE>` (`www/factura.py`, que pinta `hoja.py` con lo que manda la DGI). Los datos los da core
(`getCfePrint`): los del comprobante emitido. El enlace (`model.print_url`) lo tiene todo lo que emitió Gsoft; lo apuntado a mano, no.

En la pantalla de recepción (HR-307), el paquete de Uruguay expone `api.folio_fiscal_documents` (la tarjeta del CFE en
el folio: `model.desk_block`, con los estados de Kamra «pending», «contingency», «issued» y «attention», la serie y el
número, el PDF y el aviso de la residencia) y `api.desk_pages` («Facturas pendientes» en el menú de recepción). La
factura impresa de Kamra no cambia: sigue siendo el «Detalle de cuenta», que no es el comprobante fiscal.

## Textos aprobados

Los de `texts.py` y los de `model.py` (`CONSUMER_NAME`, `ADJUSTMENT_TEXT`, `VERIFY_TEXT`, `TYPE_TITLES`,
`STATUS_TEXTS`, y los de la moneda de HR-316: `CURRENCY_TITLE`, `CURRENCY_LABELS`, `PROPOSED_USD`, `PROPOSED_UYU`,
`FX_NOTE`, `CONVERTED_NOTE`, `FX_LINE`, `CONVERTED_LINE`). Salen en el CFE (líneas y motivos de nota de crédito) o en el folio. Fuente: D-HR-48 (22-11), con la
que el fundador aprobó todos los textos (HR-282); lo que no le guste se cambia después.
