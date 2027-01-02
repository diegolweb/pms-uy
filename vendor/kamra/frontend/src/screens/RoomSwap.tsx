/*  Swap rooms (82A): two guests who have not checked in exchange rooms, each at
    the price they had. The admin's only: the menu entry and kamra.room_swap both
    say so. Whether it can be done, and why not, is the server's to say
    (swap_preview), before the button and again when it is pressed. */

import { useCallback, useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react"
import { Link } from "react-router-dom"
import { Button } from "../components/ui/button"
import { call, getCurrentProperty } from "../lib/api"
import { useT } from "../lib/i18n"
import { listDate, stayDates } from "../lib/localDates"
import { fmtMoney, useLocale } from "../lib/money"
import { serverError } from "../lib/resource"
import { reservationPath } from "../lib/routing"
import { useChangedHere } from "../lib/realtime"
import { cn } from "../lib/utils"

type Booking = {
  reservation: string; guest_name: string; check_in_date: string; check_out_date: string; nights: number
  adults: number; children: number; room: string | null; room_number: string | null; room_type_name: string
  sold_type_name: string | null; channel: string; amount_after_tax: number
}
type Check = { problems: string[]; notices: string[] }

const plain = (s: string) => s.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase()

/** One of the two menus: a list that is searched by name, reference, date or room. */
function BookingMenu({ label, rows, value, disabled, onPick }: {
  label: string; rows: Booking[]; value: Booking | null; disabled: boolean; onPick: (r: Booking) => void
}) {
  const { t, lang } = useT()
  const id = useId()
  const list = useRef<HTMLUListElement>(null)
  const [open, setOpen] = useState(false)
  const [text, setText] = useState("")
  const [at, setAt] = useState(0)

  const room = (r: Booking) => r.room_number ? t("Room {n}", { n: r.room_number }) : t("no room assigned")
  const line = (r: Booking) => `${stayDates(r.check_in_date, r.check_out_date, lang)} · ${r.reservation}`
  const found = useMemo(() => {
    const words = plain(text).split(/\s+/).filter(Boolean)
    return rows.filter((r) => {
      const days = [r.check_in_date, r.check_out_date].flatMap((d) => {
        const shown = listDate(d, lang)
        return [d, shown, shown.replaceAll("/", "-")]
      })
      const all = plain([r.guest_name, r.reservation, r.room_number ?? t("no room assigned"), r.room_type_name, ...days].join(" "))
      return words.every((w) => all.includes(w))
    })
  }, [rows, text, lang, t])

  useEffect(() => {
    if (open) list.current?.children[at]?.scrollIntoView({ block: "nearest" })
  }, [open, at])

  const show = () => { setText(""); setAt(0); setOpen(true) }
  const pick = (r: Booking) => { onPick(r); setOpen(false) }
  const onKey = (e: KeyboardEvent) => {
    if (e.key === "Escape") return setOpen(false)
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault()
      if (!open) return show()
      setAt((n) => Math.max(0, Math.min(found.length - 1, n + (e.key === "ArrowDown" ? 1 : -1))))
    } else if (e.key === "Enter" && open && found[at]) {
      e.preventDefault()
      pick(found[at])
    }
  }

  return (
    <div className="relative min-w-0">
      <label htmlFor={id} className="mb-1 block text-sm font-medium text-zinc-600">{label}</label>
      <input id={id} role="combobox" aria-expanded={open} aria-controls={`${id}-list`} aria-autocomplete="list"
        aria-activedescendant={open && found[at] ? `${id}-${at}` : undefined} autoComplete="off" disabled={disabled}
        className="w-full truncate rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm placeholder:tracking-tight focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 disabled:opacity-60"
        placeholder={t("Search by name, reference, date or room")}
        value={open ? text : value ? `${value.guest_name} · ${room(value)}` : ""}
        onFocus={show} onClick={() => { if (!open) show() }} onBlur={() => setOpen(false)} onKeyDown={onKey}
        onChange={(e) => { setText(e.target.value); setAt(0); setOpen(true) }} />
      {open && (
        <ul ref={list} id={`${id}-list`} role="listbox" aria-label={label} onMouseDown={(e) => e.preventDefault()}
          className="absolute inset-x-0 z-20 mt-1 max-h-72 overflow-y-auto rounded-lg border border-zinc-200 bg-white py-1 shadow-lg">
          {found.map((r, i) => (
            <li key={r.reservation} id={`${id}-${i}`} role="option" aria-selected={i === at} onClick={() => pick(r)}
              onMouseEnter={() => setAt(i)} className={cn("cursor-pointer px-3 py-2 text-sm", i === at && "bg-zinc-100")}>
              <span className="flex justify-between gap-3">
                <span className="min-w-0 break-words font-medium text-zinc-900">{r.guest_name}</span>
                <span className={cn("shrink-0", r.room_number ? "text-zinc-700" : "text-amber-700")}>{room(r)}</span>
              </span>
              <span className="mt-0.5 block text-xs text-zinc-500">{line(r)}</span>
            </li>
          ))}
          {!found.length && <li className="px-3 py-2 text-sm text-zinc-500">{t("No bookings match.")}</li>}
        </ul>
      )}
    </div>
  )
}

function Detail({ r }: { r: Booking }) {
  const { t, tn, lang } = useT()
  const facts: [string, string][] = [
    [t("Reference"), r.reservation],
    [t("Room"), `${r.room_number ?? t("no room assigned")} · ${r.room_type_name}`],
    [t("Dates"), stayDates(r.check_in_date, r.check_out_date, lang)],
    [t("Nights"), String(r.nights)],
    [t("People"), [tn(r.adults, "{n} adult", "{n} adults"), r.children > 0 && tn(r.children, "{n} child", "{n} children")]
      .filter(Boolean).join(", ")],
    [t("Total"), fmtMoney(r.amount_after_tax)],
    [t("Source"), t(r.channel)],
  ]
  if (r.sold_type_name) facts.push([t("Type they booked"), r.sold_type_name])
  return (
    <section aria-label={r.guest_name} className="h-full rounded-xl border border-zinc-200 bg-white p-4">
      <div className="flex items-start justify-between gap-3">
        <h2 className="min-w-0 break-words font-semibold text-zinc-900">{r.guest_name}</h2>
        <Link to={reservationPath(r.reservation)} className="shrink-0 text-sm font-medium text-brand-700 hover:underline">
          {t("Open reservation")}
        </Link>
      </div>
      <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-sm">
        {facts.map(([name, what]) => (
          <div key={name} className="contents">
            <dt className="text-zinc-500">{name}</dt>
            <dd className={cn("min-w-0 break-words text-right text-zinc-900", name === t("Room") && "font-semibold")}>{what}</dd>
          </div>
        ))}
      </dl>
    </section>
  )
}

export default function RoomSwap() {
  const { t } = useT()
  useLocale()
  const [rows, setRows] = useState<Booking[] | null>(null)
  const [picked, setPicked] = useState<[string, string]>(["", ""])
  const [check, setCheck] = useState<Check | null>(null)
  const [turn, setTurn] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState<string | null>(null)

  const load = useCallback(async () => {
    setRows(await call<Booking[]>("kamra.room_swap.swap_candidates", { property: getCurrentProperty() }))
    setTurn((n) => n + 1)
  }, [])
  const reload = useCallback(() => void load().catch((e) => setError(serverError(e))), [load])
  useEffect(reload, [reload])
  useChangedHere(reload)

  const [a, b] = picked.map((name) => rows?.find((r) => r.reservation === name) ?? null)
  const [one, two] = [a?.reservation, b?.reservation]

  useEffect(() => {
    setCheck(null)
    if (!one || !two) return
    let live = true
    call<Check>("kamra.room_swap.swap_preview", { reservation: one, other: two }).then(
      (c) => { if (live) setCheck(c) }, (e) => { if (live) setError(serverError(e)) })
    return () => { live = false }
  }, [one, two, turn])

  const pick = (i: 0 | 1) => (r: Booking) => {
    setError(null)
    setDone(null)
    setPicked((p) => i ? [p[0], r.reservation] : [r.reservation, p[1]])
  }

  async function swap() {
    if (!a || !b || busy) return
    const same = plain(a.guest_name.trim()) === plain(b.guest_name.trim())
    const who = (r: Booking) => same ? `${r.guest_name} (${r.reservation})` : r.guest_name
    // the room each one gets
    const names = { x: b.room_number ?? "", a: who(a), y: a.room_number ?? "", b: who(b) }
    if (!window.confirm(t("Are you sure you want to assign room {x} to {a}, and room {y} to {b}?", names))) return
    setBusy(true)
    setError(null)
    setDone(null)
    try {
      const out = await call<{ a: Booking; b: Booking }>("kamra.room_swap.swap_rooms",
        { reservation: a.reservation, other: b.reservation, room_a: a.room, room_b: b.room })
      const now = new Map([out.a, out.b].map((r) => [r.reservation, r]))
      setRows((all) => (all ?? []).map((r) => now.get(r.reservation) ?? r))
      setTurn((n) => n + 1)
      setDone(t("Done: {a} has room {x} and {b} has room {y}. Prices did not change.", names))
    } catch (e) {
      setError(serverError(e))
      await load().catch(() => {}) // someone else may have moved them: show them as they are
    } finally {
      setBusy(false)
    }
  }

  const detail = "h-full min-w-0"
  return (
    <div className="max-w-5xl space-y-5">
      <h1 className="text-xl font-semibold tracking-tight">{t("Swap Rooms")}</h1>
      {/* on a phone each booking under its own menu; on a desk, two columns */}
      <div className="grid gap-4 lg:grid-cols-2">
        <div className="order-1 min-w-0">
          <BookingMenu label={t("rooms|Swap")} rows={(rows ?? []).filter((r) => r.reservation !== two)} value={a}
            disabled={!rows || busy} onPick={pick(0)} />
        </div>
        {a && <div className={cn(detail, "order-2 lg:order-4 lg:col-start-1")}><Detail r={a} /></div>}
        <div className="order-3 min-w-0 lg:order-2">
          <BookingMenu label={t("rooms|with")} rows={(rows ?? []).filter((r) => r.reservation !== one)} value={b}
            disabled={!rows || busy} onPick={pick(1)} />
        </div>
        {b && <div className={cn(detail, "order-4 lg:order-5 lg:col-start-2")}><Detail r={b} /></div>}
        <p className="order-5 text-sm text-zinc-500 lg:order-3 lg:col-span-2">
          {t("Only confirmed bookings that have not checked in yet are listed.")}
        </p>
      </div>
      {!!check?.problems.length && (
        <ul role="alert" className="space-y-1 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
          {check.problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
      {!done && !!check?.notices.length && (
        <ul className="space-y-1 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
          {check.notices.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}
      {error && <p role="alert" className="whitespace-pre-line text-sm text-rose-700">{error}</p>}
      {done && (
        <p role="status" className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{done}</p>
      )}
      <Button onClick={() => void swap()} disabled={!a || !b || busy || !check || check.problems.length > 0}>
        {t("Swap Rooms")}
      </Button>
    </div>
  )
}
