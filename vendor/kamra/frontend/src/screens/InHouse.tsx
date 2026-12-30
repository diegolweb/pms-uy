import { Fragment, useCallback, useEffect, useRef, useState } from "react"
import { Link, useNavigate, useOutletContext, useSearchParams } from "react-router-dom"
import { ChevronLeft, ChevronRight, FileDown, LogIn, LogOut, Receipt, Users, UsersRound } from "lucide-react"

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

function People({ house, onOpen }: { house: HousePeople; onOpen: (reservation: string) => void }) {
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
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-zinc-100 text-left text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            <th className="px-4 py-2.5">{t("Guest")}</th>
            <th className="px-3 py-2.5">{t("Room")}</th>
            <th className="px-4 py-2.5">{t("Until")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-zinc-100">
          {house.people.map((p, i) => (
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

  const setQuery = (next: { tab?: Tab; date?: string; until?: string }) => {
    const p = new URLSearchParams(params)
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
  const shown = tab === "people" ? [] : rows[tab]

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
            <span className="text-lg font-semibold tabular-nums">{x.id === "people" ? people?.people.length ?? (houseError ? "-" : "…") : rows[x.id].length}</span>
          </button>
        ))}
      </div>

      {(error || houseError) && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
          {translate((error || houseError)!)}
        </div>
      )}

      <div className="overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-sm">
        {tab === "people" && people?.people.length ? (
          <People house={people} onOpen={(name) => navigate(`/grc/${encodeURIComponent(name)}`)} />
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
                    onClick={() => navigate(`/grc/${encodeURIComponent(row.name)}`)}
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
                    <tr className="cursor-pointer sm:hidden" onClick={() => navigate(`/grc/${encodeURIComponent(row.name)}`)}>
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
