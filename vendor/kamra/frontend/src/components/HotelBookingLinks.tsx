/*  Hotel Roosevelt (HR-474): booking links to the HOTEL'S website, mounted in
    place of BookingLinks (#560) in Booking Engine → Links. Kamra's /book
    is not where the hotel's guests book: its website is (/reservar,
    /pt/reservar, /en/book, from site config booking_return_origins, read by
    kamra_uy.booking.enlace.contexto). The link carries the dates, guests,
    room type, an optional voucher (`cupon`) and source tag (`src`); the
    website applies the voucher the same way as its own voucher box and Kamra
    validates and prices it. The style, the switched-off notice and the
    bookings-by-tag table are BookingLinks' (copied, not imported: upstream
    stays untouched, D-HR-114). HR-560: up to 20 people, and «Room» offers
    the website's combinations of several rooms (lib/hotelBookingRooms.ts).
    82B: with «Allow anyway», a stay below the minimum of nights: a link of
    its own (as with a custom price), for one booking and 24 hours. */

import { useCallback, useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { callGuest, call, frappeFetch } from "../lib/api"
import { useInMenu } from "../lib/apps"
import { serverError } from "../lib/resource"
import { fmtMoney } from "../lib/money"
import { momentParts } from "../lib/localDates"
import { LAST_DAY, MOST_NIGHTS, stayDatesOk, stayTooLong } from "../lib/stay"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"
import { MAX_PERSONAS, avisosCupon, enlaceReserva, mensajeReserva, type Cupon, type Idioma } from "../lib/hotelBookingLink"
import {
  combinacionesDe, cuantasDe, fromKey, habitacionesParaReservar, keyOf, labelOf, ofertasDe, type Oferta, type SearchRooms,
} from "../lib/hotelBookingRooms"
import HotelBookingLinkAmount from "./HotelBookingLinkAmount"
import { Button } from "./ui/button"

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 disabled:bg-zinc-50 disabled:text-zinc-400"
const labelCls = "mb-1 block text-sm font-medium text-zinc-600"
const amberCls = "rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900"

type Contexto = { paginas: Record<Idioma, string> | null; cupones: Cupon[] }
type Showcase = { room_types: { name: string; room_type_name: string }[] }
type Sources = {
  enabled: boolean
  rows: { tag: string; bookings: number; room_nights: number; amount: number }[]
}

// the website's languages, named in their own language
const IDIOMAS: { id: Idioma; label: string }[] = [
  { id: "es", label: "Español" }, { id: "pt", label: "Português" }, { id: "en", label: "English" },
]
const GUESTS = Array.from({ length: MAX_PERSONAS }, (_, i) => i + 1)
const WAIT = 350 // ms after the last change, before asking which rooms are free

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
  const lang = useUILanguage()
  const inMenu = useInMenu()
  const [ctx, setCtx] = useState<Contexto | null>(null)
  const [ctxErr, setCtxErr] = useState<string | null>(null)
  const [show, setShow] = useState<Showcase | null>(null)
  const [sources, setSources] = useState<Sources | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [checkIn, setCheckIn] = useState("")
  const [checkOut, setCheckOut] = useState("")
  const [guests, setGuests] = useState(2)
  // "" any room; else the rooms chosen, «TIPO:n,TIPO:n» (one of a type, or a combination: HR-560)
  const [room, setRoom] = useState("")
  const [free, setFree] = useState<{ key: string; dates: string; rooms: SearchRooms | null } | null>(null)
  // 82B: the desk lets this stay go below the minimum of nights of its dates
  const [allow, setAllow] = useState(false)
  const [code, setCode] = useState("")
  const [tag, setTag] = useState("")
  const [copied, setCopied] = useState<"link" | "message" | null>(null)
  // HR-561: another price for the option chosen (null: the usual one) and the link made with it
  const [price, setPrice] = useState<string | null>(null)
  const [usual, setUsual] = useState<number | null>(null)
  const [made, setMade] = useState<{ key: string; url: string; until: string | null } | null>(null)
  const [making, setMaking] = useState(false)
  const [makeErr, setMakeErr] = useState<string | null>(null)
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

  const datesOk = stayDatesOk(checkIn, checkOut)
  const nights = datesOk ? nightsBetween(checkIn, checkOut) : undefined
  const datesKey = datesOk ? `${property}|${checkIn}|${checkOut}` : ""
  const freeKey = datesOk ? `${datesKey}|${guests}|${allow ? 1 : 0}` : ""
  useEffect(() => setAllow(false), [property, checkIn, checkOut]) // other dates: allowed again, or not

  // HR-560: what the website's search for several rooms gives, to offer its same combinations
  useEffect(() => {
    if (!freeKey) return
    let live = true
    const timer = setTimeout(() => {
      const q = new URLSearchParams({ property, check_in_date: checkIn, check_out_date: checkOut, adults: String(guests), short_stay: allow ? "1" : "0" })
      frappeFetch<{ message: SearchRooms }>(`/api/method/kamra_uy.booking.enlace.habitaciones?${q}`)
        .then((r) => { if (live) setFree({ key: freeKey, dates: datesKey, rooms: r.message }) })
        .catch(() => { if (live) setFree({ key: freeKey, dates: datesKey, rooms: null }) }) // without it: one room at a time, as before
    }, WAIT)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [freeKey, datesKey, property, checkIn, checkOut, guests, allow])

  const order = useMemo(() => (show?.room_types ?? []).map((r) => r.name), [show])
  const typeName = (id: string) => show?.room_types.find((r) => r.name === id)?.room_type_name ?? id
  const known = Boolean(free && free.key === freeKey)
  const ofertas: Oferta[] | null = known && free?.rooms ? ofertasDe(free.rooms, order) : null
  // «One room»: the types everybody fits in; «Several rooms»: the website's combinations of two or more, in its order
  const oneRoom = ofertas
    ? (show?.room_types ?? []).filter((r) => (ofertas.find((o) => o.id === r.name)?.cabe ?? 0) >= guests)
    : show?.room_types ?? []
  const combos = ofertas ? combinacionesDe(ofertas, guests).filter((c) => c.n >= 2) : []
  const chosen = room ? fromKey(room) : null
  // 82B: the minimum these dates miss (it hangs on the dates alone), and whether this link goes below it
  const rules = free && datesKey && free.dates === datesKey ? free.rooms : null
  const minimum = rules?.minimum_nights ?? null
  const short = allow && minimum !== null && (!chosen || Object.keys(chosen).some((id) => rules?.short_types?.includes(id)))
  // a choice the new dates or party no longer offer goes back to «Any room» (once the rooms free are known)
  useEffect(() => {
    if (!room || !ofertas) return
    const q = fromKey(room)
    const offered = cuantasDe(q) === 1
      ? oneRoom.some((r) => q[r.name] === 1)
      : combos.some((c) => keyOf(c.q, ofertas) === keyOf(q, ofertas))
    if (!offered) setRoom("")
  })
  // HR-561: a price written for the option chosen that is not the usual one: the link goes at it, without a voucher
  useEffect(() => { setPrice(null); setMakeErr(null) }, [property, checkIn, checkOut, guests, room, allow])
  const onUsual = useCallback((n: number | null) => setUsual(n), [])
  const priceOk = price !== null && /^\d+(\.\d{1,2})?$/.test(price.trim()) && Number(price) > 0
  const custom = Boolean(room && price !== null && usual !== null &&
    (!priceOk || Math.round(Number(price) * 100) !== Math.round(usual * 100)))
  // a link of its own, made in Kamra when it is copied or sent: another price, or fewer nights than the minimum
  const coded = custom || short
  const total = custom ? (priceOk ? price!.trim() : null) : usual?.toFixed(2) ?? null
  const ready = !coded || Boolean(room && total)
  const cupon = coded ? undefined : ctx?.cupones.find((c) => c.code === code)
  // the address without a language prefix: the website opens it in the guest's browser language (HR-482)
  const pagina = ctx?.paginas?.es

  const link = useMemo(() => pagina
    ? enlaceReserva({
        pagina,
        ...(datesOk ? { llegada: checkIn, salida: checkOut, huespedes: guests, habitaciones: room ? fromKey(room) : undefined } : {}),
        cupon: code || undefined,
        src: tag,
      })
    : null, [pagina, datesOk, checkIn, checkOut, guests, room, code, tag])
  const madeKey = JSON.stringify([property, checkIn, checkOut, guests, room, total, tag, short])
  const madeUrl = coded && made?.key === madeKey ? made.url : null
  // until when it can be booked with, the server's words (null: it does not run out)
  const until = madeUrl ? made!.until : null
  const untilSaid = momentParts(until, lang)
  // what is copied and sent: a link of its own, once it is made
  const shownLink = coded ? madeUrl : link

  /** HR-561 and 82B: the link of its own, made the first time it is copied or sent (the same one while nothing changes). */
  const linkToSend = async (): Promise<string | null> => {
    if (!coded) return link
    if (madeUrl) return madeUrl
    if (!total || making || !room) return null
    const q = fromKey(room)
    const lines = cuantasDe(q) === 1
      ? [{ room_type: Object.keys(q)[0], guests }]
      : habitacionesParaReservar(q, ofertas ?? [], guests)
    setMaking(true)
    setMakeErr(null)
    try {
      const r = await call<{ token: string; url: string | null; expires_at: string | null }>("kamra_uy.booking.enlace.fija_precio", {
        property, check_in_date: checkIn, check_out_date: checkOut, adults: guests, rooms: JSON.stringify(lines),
        total, source_tag: tag, short_stay: short ? 1 : 0,
      })
      if (!r.url) return null
      setMade({ key: madeKey, url: r.url, until: r.expires_at })
      return r.url
    } catch (e) {
      setMakeErr(serverError(e))
      return null
    } finally {
      setMaking(false)
    }
  }

  useEffect(() => {
    if (!preguntando) return
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setPreguntando(null) }
    document.addEventListener("keydown", onKey)
    return () => document.removeEventListener("keydown", onKey)
  }, [preguntando])
  useEffect(() => setPreguntando(null), [madeKey]) // another price, another link: ask again
  const pregunta = async (what: "message" | "whatsapp") => {
    if (preguntando !== what && coded && !(await linkToSend())) return
    setPreguntando((p) => (p === what ? null : what))
  }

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
          <input type="date" className={inputCls} value={checkIn} max={LAST_DAY} onChange={(e) => setCheckIn(e.target.value)} />
        </label>
        <label className="block">
          <span className={labelCls}>{translate("Departure")}</span>
          <input type="date" className={inputCls} value={checkOut} min={checkIn || undefined} max={LAST_DAY}
            onChange={(e) => setCheckOut(e.target.value)} />
        </label>
        {(checkIn || checkOut) && !datesOk ? (
          <p className="text-sm text-amber-800 sm:col-span-2">
            {stayTooLong(checkIn, checkOut)
              ? translate("The stay cannot be longer than {n} nights. Check the dates.", { n: MOST_NIGHTS })
              : translate("Pick both dates, with departure after arrival: until then the link goes without dates.")}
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
            {oneRoom.length ? (
              <optgroup label={translate("One room")}>
                {oneRoom.map((r) => <option key={r.name} value={`${r.name}:1`}>{r.room_type_name}</option>)}
              </optgroup>
            ) : null}
            {ofertas && combos.length ? (
              <optgroup label={translate("Several rooms")}>
                {combos.map((c) => (
                  <option key={keyOf(c.q, ofertas)} value={keyOf(c.q, ofertas)}>
                    {labelOf(c.q, ofertas, typeName) + (c.barata ? ` · ${translate("the cheapest")}` : "")}
                  </option>
                ))}
              </optgroup>
            ) : null}
          </select>
        </label>
        <div className="block sm:col-span-2">
          <label className="block">
            <span className={labelCls}>{translate("Voucher")}</span>
            <select className={inputCls} value={coded ? "" : code} onChange={(e) => setCode(e.target.value)}
              disabled={!ctx?.cupones.length || coded}>
              <option value="">{translate("No voucher")}</option>
              {(ctx?.cupones ?? []).map((c) => <option key={c.code} value={c.code}>{`${c.code} · ${discountOf(c)}`}</option>)}
            </select>
          </label>
          {ctx && !ctx.cupones.length ? (
            <p className="mt-1 text-sm text-zinc-500">
              {translate("No vouchers in force.")}
              {inMenu("/vouchers") ? <>{" "}<Link to="/vouchers" className="text-brand-700 underline">{translate("Vouchers")}</Link></> : null}
            </p>
          ) : null}
          {coded ? (
            <p className="mt-1 text-sm text-zinc-500">
              {short
                ? translate("Below the minimum of nights no voucher can be used. To give a discount, change the price.")
                : translate("With a custom price no voucher can be used.")}
              {code ? <> {translate("The voucher {code} is left out of this link.", { code })}</> : null}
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
          {shownLink ? (
            <code className="min-w-0 basis-full break-all rounded-lg bg-zinc-100 px-3 py-2 text-xs">{shownLink}</code>
          ) : (
            <p className="min-w-0 basis-full rounded-lg bg-zinc-100 px-3 py-2 text-sm text-zinc-600">
              {!short
                ? translate("The link with this price is made when you copy or send it.")
                : room
                  ? translate("The link is made when you copy or send it, and it is valid for 24 hours.")
                  : translate("Choose the room or the combination to make the link.")}
            </p>
          )}
          {untilSaid ? (
            <p className="basis-full text-sm text-zinc-600">
              {translate("Valid until {date} at {time}, hotel time, for one booking.", untilSaid)}
            </p>
          ) : null}
          {makeErr ? (
            <p className="basis-full text-sm text-rose-600">
              {translate("The link with this price could not be made. Try again.")} {translate(makeErr)}
            </p>
          ) : null}
          <Button variant="outline" disabled={making || !ready}
            onClick={() => void linkToSend().then((u) => { if (u) void copy("link", u) })}>
            {copied === "link" ? translate("Copied") : translate("Copy link")}
          </Button>
          <Button variant="outline" aria-expanded={preguntando === "message"} disabled={making || !ready}
            onClick={() => void pregunta("message")}>
            {copied === "message" ? translate("Copied") : translate("Copy message")}
          </Button>
          <Button variant="outline" aria-expanded={preguntando === "whatsapp"} disabled={making || !ready}
            onClick={() => void pregunta("whatsapp")}>
            {translate("WhatsApp")}
          </Button>
          {preguntando && shownLink ? (
            <div className="flex basis-full flex-wrap items-center gap-2" role="group" aria-label={translate("Which language is the message in?")}>
              <span className="text-sm text-zinc-600">{translate("Which language is the message in?")}</span>
              {IDIOMAS.map((l) => preguntando === "message" ? (
                <Button key={l.id} variant="outline" lang={l.id}
                  onClick={() => { setPreguntando(null); void copy("message", mensajeReserva(l.id, shownLink!, momentParts(until, l.id))) }}>
                  {l.label}
                </Button>
              ) : (
                <a key={l.id} lang={l.id} onClick={() => setPreguntando(null)}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
                  href={"https://wa.me/?text=" + encodeURIComponent(mensajeReserva(l.id, shownLink!, momentParts(until, l.id)))} target="_blank" rel="noreferrer"
                >
                  {l.label}
                </a>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
      {link && datesOk ? (
        <HotelBookingLinkAmount property={property} checkIn={checkIn} checkOut={checkOut} guests={guests} voucher={short ? "" : code}
          minimum={minimum} allow={allow} short={short} onAllow={setAllow}
          selection={chosen} ofertas={known ? ofertas ?? [] : null} name={typeName}
          price={price} custom={custom} priceOk={priceOk} onPrice={setPrice} onUsual={onUsual} onChoose={setRoom} />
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
