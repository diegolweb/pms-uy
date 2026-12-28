/*  Hotel Roosevelt (HR-560): the rooms «Booking link» offers, the SAME ones
    the hotel's website offers a party (one room, or a combination of several
    when nobody fits in one). They are worked out with the website's own pure
    rules (web/src/booking/reglas.ts: combinacionesDe, repartoDe…), copied
    word for word into ./combinaciones.ts (the image builds the panel from
    vendor/kamra alone; a check keeps the copy equal), fed with what kamra.public_api.
    search_rooms gives (kamra_uy.booking.enlace.habitaciones), as the website
    does (ofertasDe, web/src/booking/flujo.ts). */

import {
  COMBOS_A_LA_VISTA, cabeEnUna, combinacionesDe, cuantasDe, habitacionesParaReservar, plazasDe, repartoDe, vendible,
  type Cantidades, type Combinacion, type Oferta,
} from "./combinaciones"

export { COMBOS_A_LA_VISTA, cabeEnUna, combinacionesDe, cuantasDe, habitacionesParaReservar, plazasDe, repartoDe, vendible }
export type { Cantidades, Combinacion, Oferta }

/** What search_rooms gives of each room type (only what the rules read). */
export type SearchRooms = {
  /** 82B: the fewest nights these dates ask for when the stay is shorter (null when it is not), and the types it holds back. */
  minimum_nights?: number | null
  short_types?: string[]
  types?: { room_type: string; free?: number; sleeps?: number; by_guests?: Record<string, { amount: number; advance_due?: number | null }> }[]
}

/** search_rooms' types as the rules' offers, in `order` (the showcase's, as the website orders them). */
export function ofertasDe(h: SearchRooms, order: string[]): Oferta[] {
  const at = (id: string) => { const i = order.indexOf(id); return i < 0 ? order.length : i }
  return [...(h.types ?? [])].sort((a, b) => at(a.room_type) - at(b.room_type)).map((x) => ({
    id: x.room_type, libres: Number(x.free) || 0, cabe: Number(x.sleeps) || 0,
    precio: Object.fromEntries(Object.entries(x.by_guests ?? {}).map(([g, y]) => [g, Number(y.amount)])),
    sena: Object.fromEntries(Object.entries(x.by_guests ?? {}).filter(([, y]) => y.advance_due != null).map(([g, y]) => [g, Number(y.advance_due)])),
  }))
}

/** A selection as «TIPO:n,TIPO:n», the types in the offers' order of size (biggest first), as the website writes it. */
export function keyOf(q: Cantidades, ofertas: Oferta[]): string {
  const ids = [...ofertas].sort((a, b) => b.cabe - a.cabe).map((o) => o.id).filter((id) => q[id] > 0)
  return ids.map((id) => `${id}:${q[id]}`).join(",")
}

/** «TIPO:n,TIPO:n» back to how many of each. */
export function fromKey(key: string): Cantidades {
  const q: Cantidades = {}
  for (const par of key.split(",")) {
    const m = /^(.+):(\d{1,2})$/.exec(par.trim())
    if (m && Number(m[2]) > 0) q[m[1]] = (q[m[1]] ?? 0) + Number(m[2])
  }
  return q
}

/** «Apartamento + 2 × Doble»: the biggest rooms first, each type once with how many. */
export function labelOf(q: Cantidades, ofertas: Oferta[], name: (id: string) => string): string {
  return [...ofertas].sort((a, b) => b.cabe - a.cabe).filter((o) => q[o.id] > 0)
    .map((o) => (q[o.id] > 1 ? `${q[o.id]} × ${name(o.id)}` : name(o.id))).join(" + ")
}
