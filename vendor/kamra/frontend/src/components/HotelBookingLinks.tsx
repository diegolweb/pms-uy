/*  Hotel Roosevelt (HR-474): booking links to the HOTEL'S website, mounted in
    place of BookingLinks (#560) in Booking Engine → Links. Kamra's /book
    is not where the hotel's guests book: its website is (/reservar,
    /pt/reservar, /en/book, from site config booking_return_origins, read by
    kamra_uy.booking.enlace.contexto). The link carries the dates, guests,
    room type, an optional voucher (`cupon`) and source tag (`src`); the
    website applies the voucher the same way as its own voucher box and Kamra
    validates and prices it. The style, the switched-off notice and the
    bookings-by-tag table are BookingLinks' (copied, not imported: upstream
    stays untouched, D-HR-114). */

import { useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { callGuest, call, frappeFetch } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney } from "../lib/money"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"
import { avisosCupon, enlaceReserva, mensajeReserva, type Cupon, type Idioma } from "../lib/hotelBookingLink"
import { Button } from "./ui/button"

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 disabled:bg-zinc-50 disabled:text-zinc-400"
const labelCls = "mb-1 block text-sm font-medium text-zinc-600"
const amberCls = "rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900"

type Contexto = { paginas: Record<Idioma, string> | null; cupones: Cupon[] }
type Showcase = { room_types: { name: string; room_type_name: string; adults_capacity?: number }[] }
type Sources = {
  enabled: boolean
  rows: { tag: string; bookings: number; room_nights: number; amount: number }[]
}

// the website's languages, named in their own language
const IDIOMAS: { id: Idioma; label: string }[] = [
  { id: "es", label: "Español" }, { id: "pt", label: "Português" }, { id: "en", label: "English" },
]
const GUESTS = Array.from({ length: 10 }, (_, i) => i + 1)

const isoToday = () => {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`
}
const nightsBetween = (a: string, b: string) =>
  Math.round((Date.parse(`${b}T00:00:00Z`) - Date.parse(`${a}T00:00:00Z`)) / 86_400_000)
const fmtDay = (iso: string) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString(uiDateLocale(), { day: "numeric", month: "long", year: "numeric" })
const discountOf = (c: Cupon) => (c.discount_type === "Percent" ? `${c.value} %` : fmtMoney(c.value))

/** The voucher's limits in one line: uses, booking window, minimum nights. */
function limitsOf(c: Cupon): string {
  const parts = [
    c.max_uses === 0
      ? translate("no limit on uses")
      : c.max_uses === 1
        ? translate("1 use")
        : translate("{n} uses, {left} left", { n: c.max_uses, left: Math.max(c.max_uses - c.times_used, 0) }),
  ]
  if (c.valid_from && c.valid_from > isoToday()) parts.push(translate("booking from {date}", { date: fmtDay(c.valid_from) }))
  if (c.valid_to) parts.push(translate("booking until {date}", { date: fmtDay(c.valid_to) }))
  if (c.min_nights > 1) parts.push(translate("minimum {n} nights", { n: c.min_nights }))
  return parts.join(" · ")
}

/** `sources={false}`: without the bookings-by-tag table (the header's «Booking link» dialog, HR-480). */
export default function HotelBookingLinks({ property, sources: withSources = true }: { property: string; sources?: boolean }) {
  useUILanguage()
  const [ctx, setCtx] = useState<Contexto | null>(null)
  const [ctxErr, setCtxErr] = useState<string | null>(null)
  const [show, setShow] = useState<Showcase | null>(null)
  const [sources, setSources] = useState<Sources | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [checkIn, setCheckIn] = useState("")
  const [checkOut, setCheckOut] = useState("")
  const [guests, setGuests] = useState(2)
  const [room, setRoom] = useState("")
  const [code, setCode] = useState("")
  const [tag, setTag] = useState("")
  const [copied, setCopied] = useState<"link" | "message" | null>(null)
  // HR-482: the link has no language (the website opens in the guest's); the message's is asked only when sending it
  const [preguntando, setPreguntando] = useState<"message" | "whatsapp" | null>(null)

  useEffect(() => {
    setCtx(null)
    setCtxErr(null)
    // a GET: the method is read-only and whitelisted for GET alone (call() always POSTs)
    frappeFetch<{ message: Contexto }>(`/api/method/kamra_uy.booking.enlace.contexto?${new URLSearchParams({ property })}`)
      .then((r) => setCtx(r.message))
      .catch((e) => setCtxErr(serverError(e)))
    callGuest<Showcase>("kamra.public_api.showcase", { property }).then(setShow).catch(() => setShow(null))
    call<Sources>("kamra.reports.booking_link_sources", { property })
      .then(setSources)
      .catch((e) => setErr(serverError(e)))
  }, [property])

  const datesOk = Boolean(checkIn && checkOut && checkOut > checkIn)
  const nights = datesOk ? nightsBetween(checkIn, checkOut) : undefined
  const roomType = datesOk ? show?.room_types.find((r) => r.name === room) : undefined
  const capacity = Number(roomType?.adults_capacity) || 0
  const cupon = ctx?.cupones.find((c) => c.code === code)
  // the address without a language prefix: the website opens it in the guest's browser language (HR-482)
  const pagina = ctx?.paginas?.es

  const link = useMemo(() => pagina
    ? enlaceReserva({
        pagina,
        ...(datesOk ? { llegada: checkIn, salida: checkOut, huespedes: guests, tipo: room || undefined } : {}),
        cupon: code || undefined,
        src: tag,
      })
    : null, [pagina, datesOk, checkIn, checkOut, guests, room, code, tag])

  useEffect(() => {
    if (!preguntando) return
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setPreguntando(null) }
    document.addEventListener("keydown", onKey)
    return () => document.removeEventListener("keydown", onKey)
  }, [preguntando])
  const pregunta = (what: "message" | "whatsapp") => setPreguntando((p) => (p === what ? null : what))

  const copy = async (what: "link" | "message", text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(what)
      setTimeout(() => setCopied(null), 1500)
    } catch {
      setCopied(null)
    }
  }

  return (
    <div className="space-y-5">
      {sources && !sources.enabled ? (
        <p className={amberCls}>
          {translate("Booking links are switched off: the page opens, but bookings don't keep the tag. Turn them on in Settings, Booking Engine.")}
        </p>
      ) : null}
      {err ? <p className="text-sm text-rose-600">{translate(err)}</p> : null}
      {ctxErr ? <p className="text-sm text-rose-600">{translate(ctxErr)}</p> : null}
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="block">
          <span className={labelCls}>{translate("Arrival")}</span>
          <input type="date" className={inputCls} value={checkIn} onChange={(e) => setCheckIn(e.target.value)} />
        </label>
        <label className="block">
          <span className={labelCls}>{translate("Departure")}</span>
          <input type="date" className={inputCls} value={checkOut} min={checkIn || undefined}
            onChange={(e) => setCheckOut(e.target.value)} />
        </label>
        {(checkIn || checkOut) && !datesOk ? (
          <p className="text-sm text-amber-800 sm:col-span-2">
            {translate("Pick both dates, with departure after arrival: until then the link goes without dates.")}
          </p>
        ) : null}
        <label className="block">
          <span className={labelCls}>{translate("People")}</span>
          <select className={inputCls} value={guests} disabled={!datesOk} onChange={(e) => setGuests(Number(e.target.value))}>
            {GUESTS.map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </label>
        <label className="block">
          <span className={labelCls}>{translate("Room")}</span>
          <select className={inputCls} value={room} disabled={!datesOk} onChange={(e) => setRoom(e.target.value)}>
            <option value="">{translate("Any room")}</option>
            {(show?.room_types ?? []).map((r) => <option key={r.name} value={r.name}>{r.room_type_name}</option>)}
          </select>
        </label>
        {capacity > 0 && guests > capacity ? (
          <p className="text-sm text-amber-800 sm:col-span-2">
            {translate("This room type sleeps {n} adults at most.", { n: capacity })}
          </p>
        ) : null}
        <div className="block sm:col-span-2">
          <label className="block">
            <span className={labelCls}>{translate("Voucher")}</span>
            <select className={inputCls} value={code} onChange={(e) => setCode(e.target.value)}
              disabled={!ctx?.cupones.length}>
              <option value="">{translate("No voucher")}</option>
              {(ctx?.cupones ?? []).map((c) => <option key={c.code} value={c.code}>{`${c.code} · ${discountOf(c)}`}</option>)}
            </select>
          </label>
          {ctx && !ctx.cupones.length ? (
            <p className="mt-1 text-sm text-zinc-500">
              {translate("No vouchers in force.")}{" "}
              <Link to="/vouchers" className="text-brand-700 underline">{translate("Vouchers")}</Link>
            </p>
          ) : null}
          {cupon ? <p className="mt-1 text-sm text-zinc-500">{limitsOf(cupon)}</p> : null}
          {cupon ? avisosCupon(cupon, nights).map((a) => (
            <p key={a} className={`mt-2 ${amberCls}`}>
              {a === "sin-limite"
                ? translate("This voucher has no limit on uses: anyone who gets the link can use it.")
                : translate("The link's dates fall short of this voucher's minimum nights.")}
            </p>
          )) : null}
        </div>
        <label className="block sm:col-span-2">
          <span className={labelCls}>{translate("Source tag (optional)")}</span>
          <input className={inputCls} maxLength={60} placeholder={translate("e.g. instagram-bio, newsletter-nov")}
            value={tag} onChange={(e) => setTag(e.target.value)} />
        </label>
      </div>
      {ctx && !ctx.paginas ? (
        <p className={amberCls}>
          {translate("The website's address is missing from the site configuration (booking_return_origins).")}
        </p>
      ) : null}
      {link ? (
        <div className="flex flex-wrap items-center gap-2">
          <code className="min-w-0 basis-full break-all rounded-lg bg-zinc-100 px-3 py-2 text-xs">{link}</code>
          <Button variant="outline" onClick={() => void copy("link", link)}>
            {copied === "link" ? translate("Copied") : translate("Copy link")}
          </Button>
          <Button variant="outline" aria-expanded={preguntando === "message"} onClick={() => pregunta("message")}>
            {copied === "message" ? translate("Copied") : translate("Copy message")}
          </Button>
          <Button variant="outline" aria-expanded={preguntando === "whatsapp"} onClick={() => pregunta("whatsapp")}>
            {translate("WhatsApp")}
          </Button>
          {preguntando ? (
            <div className="flex basis-full flex-wrap items-center gap-2" role="group" aria-label={translate("Which language is the message in?")}>
              <span className="text-sm text-zinc-600">{translate("Which language is the message in?")}</span>
              {IDIOMAS.map((l) => preguntando === "message" ? (
                <Button key={l.id} variant="outline" lang={l.id}
                  onClick={() => { setPreguntando(null); void copy("message", mensajeReserva(l.id, link)) }}>
                  {l.label}
                </Button>
              ) : (
                <a key={l.id} lang={l.id} onClick={() => setPreguntando(null)}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
                  href={"https://wa.me/?text=" + encodeURIComponent(mensajeReserva(l.id, link))} target="_blank" rel="noreferrer"
                >
                  {l.label}
                </a>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {withSources ? <div>
        <p className="mb-1 text-xs font-medium uppercase tracking-wider text-zinc-400">
          {translate("Bookings by source tag, last 90 days")}
        </p>
        {sources?.rows.length ? (
          <table className="w-full text-left text-sm">
            <thead className="text-xs text-zinc-400">
              <tr>
                <th className="py-1.5 pr-3">{translate("Tag")}</th>
                <th className="py-1.5 pr-3 text-right">{translate("Bookings")}</th>
                <th className="py-1.5 pr-3 text-right">{translate("Room nights")}</th>
                <th className="py-1.5 text-right">{translate("Booked value")}</th>
              </tr>
            </thead>
            <tbody>
              {sources.rows.map((r) => (
                <tr key={r.tag} className="border-t border-zinc-100">
                  <td className="py-1.5 pr-3 font-mono text-xs">{r.tag}</td>
                  <td className="py-1.5 pr-3 text-right tabular-nums">{r.bookings}</td>
                  <td className="py-1.5 pr-3 text-right tabular-nums">{r.room_nights}</td>
                  <td className="py-1.5 text-right tabular-nums">{fmtMoney(r.amount)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="text-sm text-zinc-400">{translate("No bookings from tagged links yet.")}</p>
        )}
      </div> : null}
    </div>
  )
}
