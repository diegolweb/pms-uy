/*  Hotel Roosevelt (HR-529): under the «Booking link», what the guest who opens
    it will pay, asked of the server each time a field changes
    (kamra_uy.booking.enlace.importe: the website's own search, with the tax by
    document it adds when booking). Nothing is worked out here. HR-560: with a
    combination of several rooms, its amount (what book_rooms charges); with
    «Any room» and a party no room sleeps, the combinations the website shows
    first, each with its amount, in one call. HR-561: with one option chosen,
    the foreign guest's total is a field: another price there makes the link
    go at that price (HotelBookingLinks creates it); with «Any room», a row
    picked chooses its option. 82B: on dates that ask for more nights, the
    warning and, under it, «Allow anyway»: the amounts of a stay below the
    minimum, at the price the link fixes. */

import { useEffect, useState } from "react"
import { frappeFetch } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney, moneyLocale, withCur } from "../lib/money"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"
import {
  COMBOS_A_LA_VISTA, cabeEnUna, combinacionesDe, cuantasDe, habitacionesParaReservar, keyOf, labelOf,
  type Cantidades, type Oferta,
} from "../lib/hotelBookingRooms"

type Amount = { due: number; total: number; pesos: number | null }
type Room = { room_type: string; room_type_name: string; foreign: Amount; resident: Amount | null }
type Selection = { key: string; foreign: Amount | null; resident: Amount | null; error: string | null }
/** One line of what the guest pays: a room type, or a combination of rooms. */
type Row = { id: string; name: string; foreign: Amount | null; resident: Amount | null; error?: string | null }
type Why = { code: "past" | "far" | "capacity" | "party" | "nights" | "closed" | "full"; n?: number; text?: string }
type Answer = {
  rooms?: Room[]
  selections?: Selection[]
  reason?: Why | null
  voucher: { reason: string; min_nights?: number; date?: string } | null
}

const WAIT = 350 // ms after the last change

function whyNot(w: Why, oneRoom: boolean): string {
  switch (w.code) {
    case "past": return translate("The arrival date has already passed.")
    case "far": return translate("The website takes arrivals up to two years ahead.")
    case "capacity": return translate("This room type sleeps {n} adults at most.", { n: w.n ?? 0 })
    case "party": return translate("No room sleeps that many people: {n} at most.", { n: w.n ?? 0 })
    case "nights": return translate("These dates need a stay of at least {n} nights.", { n: w.n ?? 0 })
    case "closed": return w.text ?? ""
    default: return oneRoom
      ? translate("This room is not available on those dates.")
      : translate("No rooms are available on those dates.")
  }
}

function voucherNote(v: NonNullable<Answer["voucher"]>): string {
  if (v.reason === "noches") return translate("The voucher needs at least {n} nights: this is the price without it.", { n: v.min_nights ?? 0 })
  if (v.reason === "aun-no" && v.date) {
    const date = new Date(`${v.date}T00:00:00`).toLocaleDateString(uiDateLocale(), { day: "numeric", month: "long", year: "numeric" })
    return translate("The voucher cannot be used before {date}: this is the price without it.", { date })
  }
  if (v.reason === "agotado") return translate("The voucher has no uses left: this is the price without it.")
  return translate("The voucher is not valid: this is the price without it.")
}

function Money({ a }: { a: Amount }) {
  return (
    <>
      <span className="font-semibold tabular-nums text-zinc-900">{fmtMoney(a.due)}</span>
      {a.pesos !== null ? (
        <span className="block text-xs tabular-nums text-zinc-500">
          {translate("about {amount}", { amount: withCur(a.pesos.toLocaleString(moneyLocale(), { maximumFractionDigits: 0 }), "$") })}
        </span>
      ) : null}
    </>
  )
}

type Line = { room_type: string; guests: number }

/** What is asked of the server: one room type (`room`), all of them, or combinations of several rooms (`rooms`). */
function askOf(selection: Cantidades | null, ofertas: Oferta[] | null, guests: number, name: (id: string) => string):
  { room: string; rooms: { key: string; name: string; lines: Line[] }[]; more: number; lines?: Line[] } | null {
  const combo = (q: Cantidades) => ({ key: keyOf(q, ofertas ?? []), name: labelOf(q, ofertas ?? [], name),
    lines: habitacionesParaReservar(q, ofertas ?? [], guests) })
  if (selection && cuantasDe(selection) === 1) {
    const one = Object.keys(selection).find((id) => selection[id] > 0)!
    return { room: one, rooms: [], more: 0, lines: [{ room_type: one, guests }] }
  }
  if (!ofertas) return null // the combinations need the rooms free: wait for them
  if (selection) { const c = combo(selection); return { room: "", rooms: [c], more: 0, lines: c.lines } }
  const combos = cabeEnUna(ofertas, guests) ? [] : combinacionesDe(ofertas, guests)
  return { room: "", rooms: combos.slice(0, COMBOS_A_LA_VISTA).map((c) => combo(c.q)), more: Math.max(0, combos.length - COMBOS_A_LA_VISTA) }
}

export default function HotelBookingLinkAmount(props: {
  property: string; checkIn: string; checkOut: string; guests: number; voucher: string
  /** null: any room. One type, or a combination of several (HR-560). */
  selection: Cantidades | null
  /** search_rooms' offers, null until they come (HR-560). */
  ofertas: Oferta[] | null
  name: (roomType: string) => string
  /** HR-561: the price written in place of the usual one (null: the usual), whether it differs and is a price. */
  price: string | null; custom: boolean; priceOk: boolean
  /** 82B: the nights these dates ask for when the stay is shorter (null: it is not), whether the desk ticked «Allow
   *  anyway», and whether that holds for what is chosen. */
  minimum: number | null; allow: boolean; short: boolean
  onAllow: (allow: boolean) => void
  onPrice: (price: string | null) => void
  /** the usual total of the option chosen (null without one), to tell the price written from it */
  onUsual: (total: number | null) => void
  /** «Any room»: a row picked, as the «Room» it chooses («TIPO:n,…») */
  onChoose: (key: string) => void
}) {
  useUILanguage()
  const { property, checkIn, checkOut, guests, voucher, selection, ofertas, name, price, custom, priceOk, minimum, allow, short, onAllow, onPrice, onUsual, onChoose } = props
  const [answer, setAnswer] = useState<Answer | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const ask = askOf(selection, ofertas, guests, name)
  const askKey = ask ? JSON.stringify({ room: ask.room, rooms: ask.rooms.map((r) => r.lines) }) : ""
  const room = ask?.room ?? ""

  useEffect(() => {
    let live = true // an answer to what is no longer on screen is dropped
    setAnswer(null)
    setErr(null)
    if (!askKey) return
    const { room: oneRoom, rooms: several } = JSON.parse(askKey) as { room: string; rooms: unknown[] }
    const timer = setTimeout(() => {
      const q = new URLSearchParams({
        property, check_in_date: checkIn, check_out_date: checkOut, adults: String(guests), room_type: oneRoom, voucher_code: voucher,
        short_stay: short ? "1" : "0",
        ...(several.length ? { rooms: JSON.stringify(several) } : {}),
      })
      frappeFetch<{ message: Answer }>(`/api/method/kamra_uy.booking.enlace.importe?${q}`)
        .then((r) => { if (live) setAnswer(r.message) })
        .catch((e) => { if (live) setErr(serverError(e)) })
    }, WAIT)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [property, checkIn, checkOut, guests, voucher, askKey, short])

  const rows: Row[] = answer?.selections
    ? answer.selections.map((s, i) => ({ id: ask?.rooms[i]?.key ?? s.key, name: ask?.rooms[i]?.name ?? s.key, foreign: s.foreign, resident: s.resident, error: s.error }))
    : (answer?.rooms ?? []).map((r) => ({ id: `${r.room_type}:1`, name: r.room_type_name, foreign: r.foreign, resident: r.resident }))
  const rooms = rows.filter((r) => r.foreign)
  const two = rooms.some((r) => r.resident)
  const chosen = Boolean(selection) // one room type or one combination: one line, without its name
  const one = chosen && rows.length === 1 && rooms.length === 1 ? rooms[0] : null
  const more = answer?.selections && !selection ? ask?.more ?? 0 : 0
  const usualTotal = one?.foreign?.total ?? null
  useEffect(() => { onUsual(usualTotal) }, [usualTotal, onUsual])

  // HR-561: with another price, what the guest pays with it (the resident adds their VAT, C2), asked of the server
  const [atPrice, setAtPrice] = useState<Selection | null>(null)
  const priceKey = custom && priceOk && one && ask ? JSON.stringify({ lines: ask.lines, price }) : ""
  useEffect(() => {
    let live = true
    setAtPrice(null)
    if (!priceKey) return
    const { lines, price: total } = JSON.parse(priceKey) as { lines: unknown; price: string }
    const timer = setTimeout(() => {
      const q = new URLSearchParams({
        property, check_in_date: checkIn, check_out_date: checkOut, adults: String(guests), rooms: JSON.stringify([lines]), price: total,
        short_stay: short ? "1" : "0",
      })
      frappeFetch<{ message: Answer }>(`/api/method/kamra_uy.booking.enlace.importe?${q}`)
        .then((r) => { if (live) setAtPrice(r.message.selections?.[0] ?? null) })
        .catch(() => { if (live) setAtPrice(null) })
    }, WAIT)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [priceKey, property, checkIn, checkOut, guests, short])

  const shown = custom ? atPrice : one
  // 82B: the minimum is said once, above «Allow anyway»; until it is ticked, «no room sleeps that many» would only be
  // the combinations held back by it
  const reason = answer?.reason
  const why = reason && !(minimum !== null && (reason.code === "nights" || (reason.code === "party" && !allow))) ? reason : null
  const pesosOf = (a: Amount | null | undefined) => (a && a.pesos !== null ? (
    <span className="block text-xs tabular-nums text-zinc-500">
      {translate("about {amount}", { amount: withCur(a.pesos.toLocaleString(moneyLocale(), { maximumFractionDigits: 0 }), "$") })}
    </span>
  ) : null)
  return (
    <div className="rounded-lg border border-zinc-200 px-3 py-2 text-sm" aria-live="polite" aria-busy={!answer && !err} data-guest-pays>
      <p className="font-medium text-zinc-700">{translate("The guest will have to pay:")}</p>
      {minimum !== null ? (
        <div className="mt-1 space-y-1.5" data-below-minimum>
          <p className="text-amber-800">{translate("These dates need a stay of at least {n} nights.", { n: minimum })}</p>
          <label className="flex w-fit items-center gap-2 text-zinc-700">
            <input type="checkbox" className="size-4 accent-brand-600" checked={allow} onChange={(e) => onAllow(e.target.checked)} />
            {translate("Allow anyway")}
          </label>
        </div>
      ) : null}
      {!answer && !err ? <p className="text-zinc-500">{translate("Calculating…")}</p> : null}
      {err ? <p className="text-rose-600">{translate(err)}</p> : null}
      {why ? <p className="text-amber-800">{whyNot(why, Boolean(room))}</p> : null}
      {chosen && rows.length === 1 && rows[0].error ? <p className="text-amber-800">{rows[0].error}</p> : null}
      {one?.foreign ? (
        <div className="mt-1 flex flex-wrap items-start gap-x-6 gap-y-2">
          <label className="block">
            {two ? <span className="mb-0.5 block text-xs text-zinc-500">{translate("Foreign document")}</span> : null}
            <input type="number" step="0.01" min="0.01" inputMode="decimal" aria-label={translate("Price of the stay")}
              className="w-36 rounded-lg border border-zinc-300 bg-white px-2 py-1 text-right font-semibold tabular-nums text-zinc-900 focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
              value={price ?? one.foreign.total.toFixed(2)} onChange={(e) => onPrice(e.target.value)} />
            {pesosOf(shown?.foreign)}
          </label>
          {two ? (
            <div>
              <span className="mb-0.5 block text-xs text-zinc-500">{translate("Uruguayan document (with 10% VAT)")}</span>
              {shown?.foreign ? <Money a={shown.resident ?? shown.foreign} /> : <span className="text-zinc-400">…</span>}
            </div>
          ) : null}
        </div>
      ) : null}
      {custom ? (
        <div className="mt-2 space-y-1">
          {!priceOk ? <p className="text-amber-800">{translate("Write a price above zero, with two decimals at most.")}</p> : null}
          {atPrice?.error ? <p className="text-amber-800">{translate(atPrice.error)}</p> : null}
          <p className="text-zinc-600">{translate("Custom price: the guest will pay this even if prices change.")}</p>
          <p className="flex flex-wrap items-center gap-x-3 text-zinc-600">
            <span>{translate("Usual price: {amount}", { amount: fmtMoney(one?.foreign?.total ?? 0) })}</span>
            <button type="button" className="text-brand-700 underline" onClick={() => onPrice(null)}>{translate("Back to the usual price")}</button>
          </p>
        </div>
      ) : null}
      {rows.length && !chosen ? (
        <table className="mt-1 w-full text-left">
          {two ? (
            <thead className="align-bottom text-xs text-zinc-500">
              <tr>
                <th className="py-1 pr-2 font-medium">{translate("Room")}</th>
                <th className="w-24 py-1 pr-3 text-right font-medium">{translate("Foreign document")}</th>
                <th className="w-32 py-1 text-right font-medium">{translate("Uruguayan document (with 10% VAT)")}</th>
              </tr>
            </thead>
          ) : null}
          <tbody>
            {rows.map((r) => (
              <tr key={r.id} className="border-t border-zinc-100 align-top first:border-t-0">
                <td className="py-1.5 pr-2 text-zinc-700">
                  {r.foreign ? (
                    <button type="button" className="text-left text-brand-700 hover:underline" onClick={() => onChoose(r.id)}>{r.name}</button>
                  ) : r.name}
                </td>
                {r.foreign ? (
                  <>
                    <td className="py-1.5 pr-3 text-right last:pr-0"><Money a={r.foreign} /></td>
                    {two ? <td className="py-1.5 text-right"><Money a={r.resident ?? r.foreign} /></td> : null}
                  </>
                ) : (
                  <td className="py-1.5 text-right text-amber-800" colSpan={two ? 2 : 1}>{r.error}</td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {more ? (
        <p className="mt-1 text-zinc-600">{translate("and {n} more combinations in «Room»", { n: more })}</p>
      ) : null}
      {rooms.length && !chosen ? (
        <p className="mt-1 text-zinc-600">{translate("To set another price, choose the room or the combination.")}</p>
      ) : null}
      {rooms.length && answer?.voucher && !custom && !short ? <p className="mt-1 text-amber-800">{voucherNote(answer.voucher)}</p> : null}
      {rooms.length && !custom ? (
        <p className="mt-1 text-xs text-zinc-500">
          {short
            ? translate("The guest will pay this even if prices change.")
            : translate("It is the price right now: if it changes before the guest books, they pay the new one.")}
        </p>
      ) : null}
    </div>
  )
}
