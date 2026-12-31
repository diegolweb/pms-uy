import { Fragment, useCallback, useEffect, useRef, useState } from "react"
import { Link, useLocation, useNavigate, useNavigationType, useOutletContext, useSearchParams } from "react-router-dom"
import { ChevronLeft, ChevronRight, FileDown, LogIn, LogOut, Receipt, Search, Users, UsersRound } from "lucide-react"

import { call, getCurrentProperty, getPeopleInHouse, getSnapshot, reservationDetail, type HousePeople, type HousePerson, type ReservationRow, type Snapshot } from "../lib/api"
import { GroupOwes, OnCredit } from "../components/GroupMoney"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { Avatar } from "../components/ui/avatar"
import CheckInDialog from "../components/CheckInDialog"
import CheckOutDialog from "../components/CheckOutDialog"
import type { ShellContext } from "../AppShell"
import { cn } from "../lib/utils"
import { reservationPath } from "../lib/routing"
import { hotelToday, isUnpaid, shiftDate } from "../lib/stay"
import { fmtAmount, useLocale, withCur } from "../lib/money"
import { serverError } from "../lib/resource"
import { useT, t as translate, uiDateLocale } from "../lib/i18n"
import { plain } from "../lib/nationalities"

/** Everyone at the property on a day, in one place: who is due in, who is
 *  in house and who is due out, each with the desk's actions; and every
 *  person in house, one by one, for the breakfasts. */

type Tab = "arrivals" | "in-house" | "people" | "departures"
const TABS: { id: Tab; label: string; icon: typeof LogIn }[] = [
  { id: "arrivals", label: "Arrivals", icon: LogIn },
  { id: "in-house", label: "In house", icon: Users },
  { id: "people", label: "Total guests staying", icon: UsersRound },
  { id: "departures", label: "Departures", icon: LogOut },
]

// "" for a bad ?date= in the URL rather than an Invalid Date crash
const shift = shiftDate
const money = (n: number) =>
  withCur(fmtAmount(n || 0))
const short = (d: string) =>
  new Date(d + "T00:00:00").toLocaleDateString(uiDateLocale(undefined), {
    day: "numeric",
    month: "short",
  })

/** "RES-2026-00031" by a number of it, as the server's search reads it: "31" is that booking, not every one with a 31. */
const ofNumber = (name: string, word: string) => {
  if (!/^\d+$/.test(word)) return plain(name).includes(word)
  const number = name.split("-").pop() ?? ""
  return word.length < 4 ? Number(number) === Number(word) : number.includes(word)
}
/** Every word typed is somewhere in what the line says. */
const says = (query: string, name: string, texts: (string | null | undefined)[]) => {
  const all = plain(texts.filter(Boolean).join("\n"))
  return plain(query).split(/\s+/).every((word) => all.includes(word) || ofNumber(name, word))
}
const roomOf = (row: ReservationRow) => (row.room ? row.room.split("-").pop() : undefined)
const DIRECT = "direct"
const channelOf = (row: ReservationRow) => (row.source === "OTA" ? row.channel || "OTA" : DIRECT)
const owes = (row: ReservationRow) => Number(row.balance_due ?? 0) > 0 || Number(row.group_owes ?? 0) > 0
// neither: what is owed back to the guest, and a bill that could not be worked out
const settled = (row: ReservationRow) => row.balance_due != null && !owes(row) && !(Number(row.to_give_back ?? 0) > 0)

const onCredit = (row: ReservationRow) => Number(row.covered ?? 0) > 0 && !!row.covered_by?.company

function Balance({ row }: { row: ReservationRow }) {
  const { t } = useT()
  const due = Number(row.balance_due ?? 0)
  const paid = Number(row.paid_total ?? 0)
  // it costs less than was paid: what goes back, as its page says it
  if (due <= 0 && Number(row.to_give_back ?? 0) > 0)
    return <><span className="block whitespace-nowrap font-medium tabular-nums text-zinc-700">{money(row.to_give_back ?? 0)}</span><span className="block whitespace-nowrap text-xs font-medium text-amber-700">{t("To refund")}</span><GroupOwes amount={row.group_owes} className="block whitespace-nowrap text-xs font-medium tabular-nums text-amber-700" /></>
  // `covered`: the main room of its group, or a company on credit, still pays part of it; `group_owes`: its group's bill is not paid yet
  if (due <= 0 && paid > 0 && !(Number(row.covered ?? 0) > 0) && !(Number(row.group_owes ?? 0) > 0)) return <Badge tone="green">{t("Paid")}</Badge>
  const group = <GroupOwes amount={row.group_owes} className="block whitespace-nowrap text-xs font-medium tabular-nums text-amber-700" />
  // on a phone the credit line has its own row under the guest (below): in this column it would be cut
  const credit = <OnCredit m={row} className="hidden text-xs tabular-nums text-zinc-500 sm:block" />
  // the virtual card did not go through and the guest is owed theirs: both
  const back = Number(row.to_give_back ?? 0) > 0 && <span className="block whitespace-nowrap text-xs font-medium tabular-nums text-amber-700">{t("To refund")} {money(row.to_give_back ?? 0)}</span>
  if (due > 0) return <><span className="font-medium tabular-nums text-amber-700">{money(due)}</span>{back}{group}{credit}</>
  if (onCredit(row)) return <>{group}{!(Number(row.group_owes ?? 0) > 0) && <span className="text-zinc-400 sm:hidden">-</span>}{credit}</>
  return Number(row.group_owes ?? 0) > 0 ? group : <span className="text-zinc-400">-</span>
}

/** `people`: the lines to show, all of them or the ones searched for. The totals on top are always everybody's: the kitchen
 *  counts its breakfasts with them. */
function People({ house, people, onOpen }: { house: HousePeople; people: HousePerson[]; onOpen: (reservation: string) => void }) {
  const { t, tn } = useT()
  const kind = (p: HousePerson) =>
    p.kind === "infant" ? t("Infant")
      : p.kind === "adult" ? t("Adult")
        : p.age ? tn(p.age, "Child, {n} year old", "Child, {n} years old") : t("Child")
  return (
    <>
      <p className="border-b border-zinc-100 px-4 py-2.5 text-sm font-medium tabular-nums text-zinc-700">
        {[
          tn(house.adults, "{n} adult", "{n} adults"),
          house.children > 0 && tn(house.children, "{n} child", "{n} children"),
          house.infants > 0 && tn(house.infants, "{n} infant", "{n} infants"),
        ].filter(Boolean).join(" · ")}
      </p>
      {people.length < house.people.length && (
        <p role="status" className="border-b border-amber-200 bg-amber-50 px-4 py-2.5 text-sm font-medium text-amber-900">
          {t("Filtered list: {n} of {total} people. The totals above are for everyone.", { n: people.length, total: house.people.length })}
        </p>
      )}
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-zinc-100 text-left text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            <th className="px-4 py-2.5">{t("Guest")}</th>
            <th className="px-3 py-2.5">{t("Room")}</th>
            <th className="px-4 py-2.5">{t("Until")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-zinc-100">
          {people.map((p, i) => (
            <tr key={i} className="cursor-pointer hover:bg-zinc-50" onClick={() => onOpen(p.reservation)}>
              <td className="px-4 py-2.5">
                <div className="flex items-center gap-2.5">
                  <Avatar name={p.name ?? "?"} className="max-sm:hidden" />
                  <div className="min-w-0">
                    <div className={cn("break-words", p.name ? "font-medium text-zinc-900" : "text-zinc-500")}>
                      {p.name ?? t("No name yet")}
                    </div>
                    <div className="text-xs text-zinc-500">
                      {kind(p)}
                      {!p.main && <><span className="max-sm:hidden"> · </span><span className="max-sm:block">{t("Booking of {name}", { name: p.guest_name })}</span></>}
                    </div>
                  </div>
                </div>
              </td>
              <td className="px-3 py-2.5 tabular-nums">
                {p.room_number ?? t("Unassigned")}
                <span className="block text-xs text-zinc-500">{p.room_type_name}</span>
              </td>
              <td className="whitespace-nowrap px-4 py-2.5 tabular-nums text-zinc-600">{short(p.check_out_date)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  )
}

/** To the country's guest register, with how many people it still waits for. Only for whoever may keep it: the server's
 *  answer is what draws it. */
function RegisterLink({ refreshKey }: { refreshKey: number }) {
  const { t } = useT()
  const kept = !!useLocale().guest_register
  const [count, setCount] = useState<number | null>(null)
  useEffect(() => {
    if (!kept) return
    let live = true
    call<{ count: number }>("kamra_uy.guest_register.pending", { property: getCurrentProperty() })
      .then((r) => live && setCount(r.count))
      .catch(() => live && setCount(null))
    return () => { live = false }
  }, [kept, refreshKey])
  if (!kept || count === null) return null
  const label = t("Download CSV for the Ministry of the Interior")
  return (
    <Link to="/in-house/register" aria-label={count > 0 ? `${label} ${count}` : label} title={label}
      className="inline-flex min-h-8 items-center gap-2 whitespace-nowrap rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
      <FileDown className="size-4" aria-hidden />
      <span className="hidden sm:inline">{label}</span>
      {count > 0 && <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-semibold tabular-nums text-amber-900">{count}</span>}
    </Link>
  )
}

export default function InHouse() {
  const { t, tn } = useT()
  const navigate = useNavigate()
  const { refreshKey } = useOutletContext<ShellContext>()
  const location = useLocation()
  const moved = useNavigationType()
  const [params, setParams] = useSearchParams()
  const tab = (TABS.some((x) => x.id === params.get("tab")) ? params.get("tab") : "arrivals") as Tab
  const today = hotelToday()
  const date = params.get("date") || today
  // expected arrivals over a range: date..until (one day when not set)
  const until = tab === "arrivals" && (params.get("until") ?? "") > date ? params.get("until")! : ""
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [house, setHouse] = useState<(HousePeople & { asked: string }) | null>(null)
  const [houseError, setHouseError] = useState<string | null>(null)
  const asked = useRef("")
  const [rangeArrivals, setRangeArrivals] = useState<ReservationRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [checkingIn, setCheckingIn] = useState<string | null>(null)
  const [checkingOut, setCheckingOut] = useState<string | null>(null)

  const load = useCallback(() => {
    getSnapshot(date === today ? undefined : date)
      .then((s) => {
        setSnap(s)
        setError(null)
      })
      .catch((e) => setError(serverError(e)))
    asked.current = date
    getPeopleInHouse(date === today ? undefined : date)
      .then((h) => {
        if (asked.current !== date) return
        setHouse({ ...h, asked: date })
        setHouseError(null)
      })
      .catch((e) => { if (asked.current === date) { setHouse(null); setHouseError(serverError(e)) } })
  }, [date, today])
  useEffect(load, [load, refreshKey])

  // ponytail: one snapshot per day, capped at 14 days; add a range endpoint
  // if desks want longer lists
  useEffect(() => {
    if (!until) { setRangeArrivals(null); return }
    const days: string[] = []
    for (let d = shift(date, 1); d && d <= until && days.length < 13; d = shift(d, 1)) days.push(d)
    let live = true
    Promise.all(days.map((d) => getSnapshot(d)))
      .then((snaps) => { if (live) setRangeArrivals(snaps.flatMap((s) => s.arrivals ?? [])) })
      .catch((e) => setError(serverError(e)))
    return () => { live = false }
  }, [date, until, refreshKey])

  // what is searched for lives in the address, so it is still there on the way back from a guest's card
  const [text, setText] = useState(params.get("q") ?? "")
  useEffect(() => {
    if (moved !== "REPLACE") setText(params.get("q") ?? "")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.key])
  const query = text.trim()
  const channel = params.get("channel") ?? ""
  const type = params.get("type") ?? ""
  const pay = params.get("pay") ?? ""
  const noRoom = params.get("room") === "none"
  const filtering = !!(query || channel || type || pay || noRoom)

  type Filters = { q?: string; channel?: string; type?: string; pay?: string; room?: string }
  const setQuery = ({ q, channel, type, pay, room, ...next }: { tab?: Tab; date?: string; until?: string } & Filters) => {
    const p = new URLSearchParams(params)
    for (const [key, value] of Object.entries({ q, channel, type, pay, room })) {
      if (value) p.set(key, value)
      else if (value !== undefined) p.delete(key)
    }
    if (next.tab) p.set("tab", next.tab)
    if (next.until !== undefined) {
      if (next.until) p.set("until", next.until)
      else p.delete("until")
    }
    if (next.date !== undefined) {
      if (next.date === today) p.delete("date")
      else p.set("date", next.date)
    }
    setParams(p, { replace: true })
  }

  // the kitchen counts with it: never another day's number under this date
  const people = house?.asked === date ? house : null
  const rows: Record<Exclude<Tab, "people">, ReservationRow[]> = {
    arrivals: [...(snap?.arrivals ?? []), ...(rangeArrivals ?? [])],
    "in-house": snap?.in_house ?? [],
    departures: snap?.departures ?? [],
  }
  const everyRow = [...rows.arrivals, ...rows["in-house"], ...rows.departures]

  // what is not on the screen (a phone, the platform's number, who comes with the guest) is asked to the server, of these stays
  const [found, setFound] = useState<{ of: string; names: Set<string> } | null>(null)
  const among = Array.from(new Set([...everyRow.map((r) => r.name), ...(people?.people ?? []).map((p) => p.reservation)]))
  const onScreen = among.join("\n")
  const question = `${query}\n${onScreen}`
  useEffect(() => {
    if (!query || !onScreen) return
    let live = true
    const answer = (names: string[]) => live && setFound({ of: question, names: new Set(names) })
    const wait = setTimeout(() => {
      call<string[]>("kamra.reservation_search.search", { property: getCurrentProperty(), query, among: onScreen.split("\n") })
        .then((names) => answer(names ?? []))
        .catch(() => answer([])) // what the screen itself says is still found
    }, 300)
    return () => { live = false; clearTimeout(wait) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [question])
  const served = found?.of === question ? found.names : null
  const searching = !!query && !!onScreen && !served

  const passes = (row: ReservationRow | undefined) =>
    (!channel || (!!row && channelOf(row) === channel))
    && (!type || row?.room_type === type)
    && (!pay || (!!row && (pay === "due" ? owes(row) : settled(row))))
  const textOf = (row: ReservationRow) => says(query, row.name, [
    row.guest_name, roomOf(row), row.room_type_name ?? row.room_type, row.source === "OTA" ? row.channel || t("OTA") : t(row.source),
    row.company, row.booked_by_name,
  ])
  const kept = (list: ReservationRow[]) =>
    filtering ? list.filter((r) => passes(r) && (!query || textOf(r) || !!served?.has(r.name))) : list
  const lists = {
    arrivals: kept(rows.arrivals).filter((r) => !noRoom || !r.room),
    "in-house": kept(rows["in-house"]),
    departures: kept(rows.departures),
  }
  const keptPeople = (() => {
    const all = people?.people ?? []
    if (!query && !channel && !type && !pay) return all
    const stays = new Map(rows["in-house"].map((r) => [r.name, r]))
    const byText = all.filter((p) => !query || says(query, p.reservation, [p.name, p.guest_name, p.room_number, p.room_type_name]))
    const named = new Set(byText.map((p) => p.reservation))
    // found by what is not in their lines (a phone, the channel): everybody of that booking
    const whole = (p: HousePerson) => {
      const row = stays.get(p.reservation)
      return !named.has(p.reservation) && (!!served?.has(p.reservation) || (!!row && textOf(row)))
    }
    const text = new Set(byText)
    return all.filter((p) => (text.has(p) || whole(p)) && passes(stays.get(p.reservation)))
  })()
  const counts: Record<Tab, number> = {
    arrivals: lists.arrivals.length, "in-house": lists["in-house"].length, people: keptPeople.length, departures: lists.departures.length,
  }
  const totals: Record<Tab, number> = {
    arrivals: rows.arrivals.length, "in-house": rows["in-house"].length, people: people?.people.length ?? 0, departures: rows.departures.length,
  }
  const shown = tab === "people" ? [] : lists[tab]
  const nobody = filtering && !!snap && counts[tab] === 0
  // the people are the ones of the stays in house: one of the two is enough
  const elsewhere = TABS.filter((x) => x.id !== tab && counts[x.id] > 0 && !(x.id === "people" && counts["in-house"] > 0))

  // only what tells something apart in what there is that day, and what is already chosen
  const options = (pairs: [string, string][], chosen: string) => {
    const all = new Map(pairs)
    if (chosen && !all.has(chosen)) all.set(chosen, chosen === DIRECT ? t("Direct") : chosen)
    return all.size > 1 || chosen ? Array.from(all).sort((a, b) => a[1].localeCompare(b[1])) : []
  }
  const selects = [
    { key: "channel" as const, label: "Channel", value: channel,
      options: options(everyRow.map((r) => [channelOf(r), channelOf(r) === DIRECT ? t("Direct") : channelOf(r)]), channel) },
    { key: "type" as const, label: "Room type", value: type,
      options: options(everyRow.map((r) => [r.room_type, r.room_type_name ?? r.room_type]), type) },
    { key: "pay" as const, label: "Payment", value: pay,
      options: pay || (everyRow.some(owes) && everyRow.some((r) => !owes(r)))
        ? [["due", t("With a balance due")], ["settled", t("Up to date")]] : [] },
  ]
  const openCard = (name: string) =>
    navigate(`/grc/${encodeURIComponent(name)}`, { state: { from: location.pathname + location.search } })

  async function openFolio(name: string) {
    try {
      const d = await reservationDetail(name)
      if (d.folio_name) navigate(`/billing/${encodeURIComponent(d.folio_name)}`)
      else navigate(`/grc/${encodeURIComponent(name)}`)
    } catch (e) {
      setError(serverError(e))
    }
  }

  const prettyDate = new Date(date + "T00:00:00").toLocaleDateString(uiDateLocale(undefined), {
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
  })

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-zinc-900">{t("In House")}</h1>
          <p className="text-xs text-zinc-500">{t("Arrivals, guests in house and departures, in one list.")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
        <RegisterLink refreshKey={refreshKey} />
        <div className="flex items-center gap-1 rounded-lg border border-zinc-200 bg-white p-0.5 text-sm">
          <button
            aria-label={t("Previous day")}
            className="rounded-md p-1.5 text-zinc-500 hover:bg-zinc-100"
            onClick={() => setQuery({ date: shift(date, -1) })}
          >
            <ChevronLeft className="size-4" />
          </button>
          <button
            className={cn("rounded-md px-2.5 py-1 font-medium", date === today ? "text-brand-700" : "text-zinc-700")}
            onClick={() => setQuery({ date: today })}
            title={t("Back to today")}
          >
            {prettyDate}
          </button>
          <button
            aria-label={t("Next day")}
            className="rounded-md p-1.5 text-zinc-500 hover:bg-zinc-100"
            onClick={() => setQuery({ date: shift(date, 1) })}
          >
            <ChevronRight className="size-4" />
          </button>
          {tab === "arrivals" && (
            <label className="flex items-center gap-1 border-s border-zinc-200 ps-2 text-xs text-zinc-500">
              {t("Until")}
              <input type="date" className="rounded-md px-1 py-1 text-sm text-zinc-700" value={until}
                min={shift(date, 1)} max={shift(date, 13)}
                onChange={(e) => setQuery({ until: e.target.value })} />
            </label>
          )}
        </div>
        </div>
      </div>

      <div className="grid grid-cols-[auto_auto] gap-2 sm:flex sm:flex-wrap" role="tablist">
        {TABS.map((x) => (
          <button
            key={x.id}
            role="tab"
            aria-selected={tab === x.id}
            onClick={() => setQuery({ tab: x.id })}
            className={cn(
              "flex flex-col-reverse items-start justify-end gap-0.5 rounded-xl border px-3 py-2 text-start transition-colors sm:flex-row sm:items-center sm:min-w-44 sm:justify-between sm:gap-3 sm:py-2.5",
              tab === x.id
                ? "border-brand-600 bg-brand-50 text-brand-800"
                : "border-zinc-200 bg-white text-zinc-600 hover:border-zinc-300",
            )}
          >
            <span className="flex min-w-0 max-w-full items-center gap-1.5 text-xs font-medium sm:gap-2 sm:text-sm">
              <x.icon className="hidden size-4 shrink-0 sm:block" aria-hidden />
              <span className="whitespace-nowrap leading-tight">{t(x.label)}</span>
            </span>
            <span className="whitespace-nowrap text-lg font-semibold tabular-nums">
              {x.id === "people" && !people ? (houseError ? "-" : "…") : counts[x.id]}
              {filtering && (x.id !== "people" || people) && (
                <span className="ms-1 text-xs font-normal text-zinc-500">{t("of {total}", { total: totals[x.id] })}</span>
              )}
            </span>
          </button>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-2 print:hidden">
        <div className="relative w-full sm:w-80">
          <Search className="pointer-events-none absolute left-2.5 top-2 size-4 text-zinc-400" aria-hidden />
          <input
            value={text}
            onChange={(e) => { setText(e.target.value); setQuery({ q: e.target.value.trim() }) }}
            placeholder={t("Guest, room, booking no.…")}
            aria-label={t("Search")}
            className="w-full rounded-lg border border-zinc-300 bg-white py-1.5 pl-8 pr-3 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
          />
        </div>
        {selects.map((s) => s.options.length > 0 && (
          <select
            key={s.key}
            value={s.value}
            onChange={(e) => setQuery({ [s.key]: e.target.value })}
            aria-label={t(s.label)}
            className="max-w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
          >
            <option value="">{t("{label}: all", { label: t(s.label) })}</option>
            {s.options.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        ))}
        {tab === "arrivals" && (noRoom || rows.arrivals.some((r) => !r.room)) && (
          <label className="flex items-center gap-1.5 text-sm text-zinc-600">
            <input type="checkbox" className="size-4 accent-brand-600" checked={noRoom}
              onChange={(e) => setQuery({ room: e.target.checked ? "none" : "" })} />
            {t("No room assigned")}
          </label>
        )}
        {filtering && (
          <button className="rounded-md px-2 py-1.5 text-sm font-medium text-brand-700 hover:underline"
            onClick={() => { setText(""); setQuery({ q: "", channel: "", type: "", pay: "", room: "" }) }}>
            {t("Clear search and filters")}
          </button>
        )}
      </div>

      {(error || houseError) && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
          {translate((error || houseError)!)}
        </div>
      )}

      <div className="overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-sm">
        {nobody && (tab !== "people" || people) ? (
          <div className="flex flex-col items-center gap-3 px-4 py-10 text-center text-sm text-zinc-500">
            {searching ? <p>{t("Searching…")}</p> : (
              <>
                <p>{elsewhere.length ? t("No matches in this list.") : t("No matches on this day.")}</p>
                <div className="flex flex-wrap justify-center gap-2">
                  {elsewhere.map((x) => (
                    <Button key={x.id} variant="outline" onClick={() => setQuery({ tab: x.id })}>
                      {t("{n} in {list}", { n: counts[x.id], list: t(x.label) })}
                    </Button>
                  ))}
                  {!elsewhere.length && query && (
                    <Button variant="outline" onClick={() => navigate(`/reservations?q=${encodeURIComponent(query)}`)}>
                      {t("Search in Reservations")}
                    </Button>
                  )}
                </div>
              </>
            )}
          </div>
        ) : tab === "people" && people?.people.length ? (
          <People house={people} people={keptPeople} onOpen={openCard} />
        ) : tab === "people" && !people ? (
          <p className="px-4 py-10 text-center text-sm text-zinc-400">{houseError ? "-" : t("Loading…")}</p>
        ) : shown.length === 0 ? (
          <p className="px-4 py-10 text-center text-sm text-zinc-400">
            {tab === "arrivals"
              ? t("No arrivals on this day.")
              : tab === "departures"
                ? t("No departures on this day.")
                : t("Nobody is in house.")}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-zinc-100 text-left text-[11px] font-medium uppercase tracking-wider text-zinc-400">
                  <th className="px-4 py-2.5">{t("Guest")}</th>
                  <th className="px-3 py-2.5">{t("Room")}</th>
                  <th className="hidden px-3 py-2.5 sm:table-cell">{t("Stay")}</th>
                  <th className="hidden px-3 py-2.5 md:table-cell">{t("Source")}</th>
                  <th className="px-3 py-2.5 text-right">{t("Due")}</th>
                  <th className="px-4 py-2.5 text-right">{t("Actions")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {shown.map((row) => (
                  <Fragment key={row.name}>
                  <tr
                    className={cn("cursor-pointer hover:bg-zinc-50", onCredit(row) && "max-sm:border-b-0")}
                    onClick={() => openCard(row.name)}
                  >
                    <td className="px-4 py-2.5">
                      <div className="flex items-center gap-2.5">
                        <Avatar name={row.guest_name} />
                        <div className="min-w-0">
                          <div className="truncate font-medium text-zinc-900 print:whitespace-normal">{row.guest_name}</div>
                          <div className="text-xs text-zinc-500">
                            {t("{n} ad", { n: row.adults })}
                            {row.children ? translate(" + {v0} ch", { v0: String(row.children) }) : ""}
                            {row.eta && translate(" · ETA {v0}", { v0: String(row.eta) })}
                            {row.status === "Checked In" && row.check_out_date < today && (
                              <span className="font-medium text-rose-700">
                                {" "}
                                · {t("Overdue since {date}", { date: short(row.check_out_date) })}
                              </span>
                            )}
                          </div>
                          {isUnpaid(row.status) && <Badge tone="amber">{t(row.status)}</Badge>}
                        </div>
                      </div>
                    </td>
                    <td className="px-3 py-2.5 tabular-nums">
                      {row.room ? row.room.split("-").pop() : (
                        <>
                          {row.room_type_name ?? row.room_type}
                          <span className="block text-xs text-zinc-500">{t("Unassigned")}</span>
                        </>
                      )}
                    </td>
                    <td className="hidden px-3 py-2.5 text-zinc-600 sm:table-cell">
                      {short(row.check_in_date)} - {short(row.check_out_date)}
                      <span className="text-zinc-400"> · {tn(row.nights, "{n} night", "{n} nights")}</span>
                    </td>
                    <td className="hidden px-3 py-2.5 md:table-cell">
                      <Badge tone={row.source === "OTA" ? "indigo" : row.source === "AI Agent" ? "brand" : "zinc"}>
                        {row.source === "OTA" ? row.channel || t("OTA") : t(row.source)}
                      </Badge>
                    </td>
                    <td className="px-3 py-2.5 text-right">
                      <Balance row={row} />
                    </td>
                    <td className="px-4 py-2.5" onClick={(e) => e.stopPropagation()}>
                      <div className="flex justify-end gap-1.5">
                        {tab === "arrivals" && isUnpaid(row.status) && (
                          <Button variant="outline" className="px-2.5 py-1 text-xs"
                            onClick={() => navigate(reservationPath(row.name))}>
                            {t("Open reservation")}
                          </Button>
                        )}
                        {tab === "arrivals" && date === today && row.status === "Confirmed" && (
                          <Button className="px-2.5 py-1 text-xs" onClick={() => setCheckingIn(row.name)}>
                            {t("Check in")}
                          </Button>
                        )}
                        {tab !== "arrivals" && row.status === "Checked In" && (
                          <Button
                            variant={tab === "departures" ? "primary" : "outline"}
                            className="px-2.5 py-1 text-xs"
                            onClick={() => setCheckingOut(row.name)}
                          >
                            {t("Check out")}
                          </Button>
                        )}
                        {tab !== "arrivals" && (
                          <Button
                            variant="ghost"
                            className="px-2 py-1 text-xs"
                            title={t("Open folio")}
                            aria-label={t("Open folio")}
                            onClick={() => void openFolio(row.name)}
                          >
                            <Receipt className="size-3.5" aria-hidden />
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                  {onCredit(row) && (
                    <tr className="cursor-pointer sm:hidden" onClick={() => openCard(row.name)}>
                      <td colSpan={6} className="px-4 pb-2.5">
                        <OnCredit m={row} className="block max-w-[calc(100vw-4rem)] text-xs tabular-nums text-zinc-500" />
                      </td>
                    </tr>
                  )}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {checkingIn && (
        <CheckInDialog
          reservation={checkingIn}
          onClose={() => setCheckingIn(null)}
          onDone={() => {
            setCheckingIn(null)
            load()
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          reservation={checkingOut}
          onClose={() => setCheckingOut(null)}
          onDone={() => {
            setCheckingOut(null)
            load()
          }}
          onOpenReservation={(name) => setCheckingOut(name)}
        />
      )}
    </div>
  )
}
