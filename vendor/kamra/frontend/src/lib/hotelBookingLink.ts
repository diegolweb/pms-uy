/*  Hotel Roosevelt (HR-474): a booking link to the HOTEL'S website, not to
    Kamra's /book. The website reads `llegada`, `salida`, `huespedes` and
    `tipo` (web/src/booking/reglas.ts) and, since HR-474, `cupon` and `src`
    (`delEnlace`): it applies the voucher the same way as its own «Cupón de
    descuento» box, and Kamra validates and prices it (check_voucher,
    search_stay, book). Pure, with no imports: the website's unit tests import
    it too (web/tests/unit/enlace-reserva.test.ts). HR-560: several rooms go as
    `habitaciones=TIPO:n,TIPO:n` (the website's seleccionEnLaUrl), up to the
    website's 20 people (MAX_HUESPEDES). */

export type Idioma = 'es' | 'pt' | 'en'
export interface EnlaceReserva {
  pagina: string; llegada?: string; salida?: string; huespedes?: number; tipo?: string
  /** HR-560: how many rooms of each type (two or more in all: one is `tipo`). */
  habitaciones?: Record<string, number>
  cupon?: string; src?: string
}
export interface Cupon { code: string; discount_type: 'Percent' | 'Amount'; value: number; valid_from: string | null; valid_to: string | null; min_nights: number; max_uses: number; times_used: number }
export type AvisoCupon = 'sin-limite' | 'noches'

const FECHA = /^\d{4}-\d{2}-\d{2}$/
/** The website's MAX_HUESPEDES (web/src/booking/reglas.ts). */
export const MAX_PERSONAS = 20

/** The website's `cupon`: trimmed and upper-cased, as Kamra looks it up. */
export const limpiaCupon = (cupon?: string) => (cupon ?? '').trim().toUpperCase()

/** The website's `src`, as Kamra keeps it (public_api.clean_source_tag). */
export const limpiaSrc = (src?: string) =>
  (src ?? '').trim().replace(/[^A-Za-z0-9_.-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60)

/** `pagina` + `?` y, en este orden y solo si vienen: llegada, salida y huespedes (los tres o ninguno, y solo si
 *  salida > llegada y huespedes es entero de 1 a MAX_PERSONAS), la habitación (solo con los tres): `tipo` con una,
 *  `habitaciones` («TIPO:n,TIPO:n», las de más de 0) con dos o más, nunca los dos; cupon (trim + mayúsculas; vacío =
 *  ausente) y src (`[^A-Za-z0-9_.-]+` → «-», sin «-» en los bordes, máx. 60; vacío = ausente). Sin nada, `pagina`. */
export function enlaceReserva(e: EnlaceReserva): string {
  const q = new URLSearchParams()
  const { llegada = '', salida = '', huespedes } = e
  const conFechas = FECHA.test(llegada) && FECHA.test(salida) && salida > llegada &&
    Number.isInteger(huespedes) && huespedes! >= 1 && huespedes! <= MAX_PERSONAS
  if (conFechas) {
    q.set('llegada', llegada)
    q.set('salida', salida)
    q.set('huespedes', String(huespedes))
    const varias = Object.entries(e.habitaciones ?? {}).filter(([, n]) => Number.isInteger(n) && n > 0)
    const cuantas = varias.reduce((a, [, n]) => a + n, 0)
    if (cuantas > 1) q.set('habitaciones', varias.map(([id, n]) => `${id}:${n}`).join(','))
    else if (cuantas === 1) q.set('tipo', varias[0][0])
    else if (e.tipo) q.set('tipo', e.tipo)
  }
  const cupon = limpiaCupon(e.cupon)
  if (cupon) q.set('cupon', cupon)
  const src = limpiaSrc(e.src)
  if (src) q.set('src', src)
  const s = q.toString()
  return s ? `${e.pagina}?${s}` : e.pagina
}

/** Los avisos del cupón elegido: «sin-limite» si max_uses == 0; «noches» si hay `noches` y son menos que min_nights. */
export function avisosCupon(c: Cupon, noches?: number): AvisoCupon[] {
  const avisos: AvisoCupon[] = []
  if (!c.max_uses) avisos.push('sin-limite')
  if (noches !== undefined && noches < c.min_nights) avisos.push('noches')
  return avisos
}

const MENSAJES: Record<Idioma, string> = {
  es: 'Hola, te paso el enlace para reservar en el Hotel Roosevelt:\n\n{enlace}',
  pt: 'Olá, segue o link para reservar no Hotel Roosevelt:\n\n{enlace}',
  en: 'Hello, here is the link to book at Hotel Roosevelt:\n\n{enlace}',
}

/** 82B: el de un enlace que caduca (menos noches que el mínimo), con el día y la hora. */
const MENSAJES_HASTA: Record<Idioma, string> = {
  es: 'Hola, te paso el enlace para reservar en el Hotel Roosevelt. Vale hasta el {fecha} a las {hora} (hora de Uruguay):\n\n{enlace}',
  pt: 'Olá, segue o link para reservar no Hotel Roosevelt. Vale até {fecha} às {hora} (horário do Uruguai):\n\n{enlace}',
  en: 'Hello, here is the link to book at Hotel Roosevelt. It is valid until {fecha} at {hora} (Uruguay time):\n\n{enlace}',
}

/** El mensaje para copiar o mandar por WhatsApp, en el idioma elegido para el mensaje (HR-482):
 *  el enlace, solo en su línea tras una en blanco, para poder copiarlo (HR-528). `hasta` (82B): hasta cuándo vale, ya
 *  escrito en ese idioma (momentParts). */
export function mensajeReserva(idioma: Idioma, enlace: string, hasta?: { date: string; time: string } | null): string {
  return (hasta ? MENSAJES_HASTA : MENSAJES)[idioma]
    .replace('{fecha}', () => hasta?.date ?? '').replace('{hora}', () => hasta?.time ?? '').replace('{enlace}', () => enlace)
}
