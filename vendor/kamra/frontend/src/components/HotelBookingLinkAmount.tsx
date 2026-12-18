/*  Hotel Roosevelt (HR-529): under the «Booking link», what the guest who opens
    it will pay, asked of the server each time a field changes
    (kamra_uy.booking.enlace.importe: the website's own search, with the tax by
    document it adds when booking). Nothing is worked out here. */

import { useEffect, useState } from "react"
import { frappeFetch } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney, moneyLocale, withCur } from "../lib/money"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"

type Amount = { due: number; pesos: number | null }
type Room = { room_type: string; room_type_name: string; foreign: Amount; resident: Amount | null }
type Why = { code: "past" | "far" | "capacity" | "party" | "nights" | "closed" | "full"; n?: number; text?: string }
type Answer = {
  rooms: Room[]
  reason: Why | null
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

export default function HotelBookingLinkAmount(props: {
  property: string; checkIn: string; checkOut: string; guests: number; room: string; voucher: string
}) {
  useUILanguage()
  const { property, checkIn, checkOut, guests, room, voucher } = props
  const [answer, setAnswer] = useState<Answer | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let live = true // an answer to what is no longer on screen is dropped
    setAnswer(null)
    setErr(null)
    const timer = setTimeout(() => {
      const q = new URLSearchParams({
        property, check_in_date: checkIn, check_out_date: checkOut, adults: String(guests), room_type: room, voucher_code: voucher,
      })
      frappeFetch<{ message: Answer }>(`/api/method/kamra_uy.booking.enlace.importe?${q}`)
        .then((r) => { if (live) setAnswer(r.message) })
        .catch((e) => { if (live) setErr(serverError(e)) })
    }, WAIT)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [property, checkIn, checkOut, guests, room, voucher])

  const rooms = answer?.rooms ?? []
  const two = rooms.some((r) => r.resident)
  return (
    <div className="rounded-lg border border-zinc-200 px-3 py-2 text-sm" aria-live="polite" aria-busy={!answer && !err} data-guest-pays>
      <p className="font-medium text-zinc-700">
        {translate("The guest will have to pay:")}{" "}
        {room && rooms.length === 1 && !two ? <Money a={rooms[0].foreign} /> : null}
      </p>
      {!answer && !err ? <p className="text-zinc-500">{translate("Calculating…")}</p> : null}
      {err ? <p className="text-rose-600">{translate(err)}</p> : null}
      {answer?.reason ? <p className="text-amber-800">{whyNot(answer.reason, Boolean(room))}</p> : null}
      {rooms.length && (two || !room) ? (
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
            {rooms.map((r) => (
              <tr key={r.room_type} className="border-t border-zinc-100 align-top first:border-t-0">
                <td className="py-1.5 pr-2 text-zinc-700">{r.room_type_name}</td>
                <td className="py-1.5 pr-3 text-right last:pr-0"><Money a={r.foreign} /></td>
                {two ? <td className="py-1.5 text-right"><Money a={r.resident ?? r.foreign} /></td> : null}
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {rooms.length && answer?.voucher ? <p className="mt-1 text-amber-800">{voucherNote(answer.voucher)}</p> : null}
      {rooms.length ? (
        <p className="mt-1 text-xs text-zinc-500">{translate("It is the price right now: if it changes before the guest books, they pay the new one.")}</p>
      ) : null}
    </div>
  )
}
