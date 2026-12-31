import { useCallback, useEffect, useState } from "react"
import {
  BedDouble,
  Check,
  ChevronRight,
  LogIn,
  LogOut,
  Users,
  Wallet,
  ListChecks,
  Lock,
  PieChart,
  SlidersHorizontal,
  X,
} from "lucide-react"
import { Link, useNavigate, useLocation, useOutletContext } from "react-router-dom"
import {
  call,
  getCurrentProperty,
  getSnapshot,
  setHousekeepingStatus,
  type ReservationRow,
  type RoomRow,
  type Snapshot,
} from "../lib/api"
import { reservationPath } from "../lib/routing"
import { GroupOwes, OnCredit } from "../components/GroupMoney"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../components/ui/card"
import { StatCard } from "../components/ui/stat-card"
import { Avatar } from "../components/ui/avatar"
import { RoomMediaButton } from "../components/HkMedia"
import { cn } from "../lib/utils"
import type { ShellContext } from "../AppShell"
import CheckInDialog from "../components/CheckInDialog"
import NoShowDialog from "../components/NoShowDialog"
import BookingRequests from "../components/BookingRequests"
import PlatformCollections from "../components/PlatformCollections"
import { serverError } from "../lib/resource"
import { fmtAmount, locale, withCur } from "../lib/money"
import { useAuth } from "../lib/auth"
import { APPS, usePathShown, withDeskPages } from "../lib/apps"
import { panelHome } from "../lib/deskPanel"
import { useT, t as translate, uiDateLocale } from "../lib/i18n"
import { listDate } from "../lib/localDates"
import { dayAhead, dayOf, hotelToday, isUnpaid } from "../lib/stay"
import CheckOutDialog from "../components/CheckOutDialog"
import RoomDrawer, { type RoomTab } from "../components/RoomDrawer"
import RoomChangeDialog from "../components/RoomChangeDialog"
import CustomizeToday from "../components/CustomizeToday"
import OpenTasksCard from "../components/OpenTasksCard"
import {
  cachedLayout,
  DEFAULT_TODAY_LAYOUT,
  getTodayLayout,
  type TodayLayout,
  type TodayLayoutInfo,
  type WidgetId,
} from "../lib/rooms"

// the menu's status buttons, in the board's colours and workflow order
const HK_CHOICES: { status: RoomRow["housekeeping_status"]; label: string; tone: string }[] = [
  { status: "Dirty", label: "Dirty", tone: "border-amber-300 bg-amber-50 text-amber-900 hover:bg-amber-100" },
  { status: "Clean", label: "Clean", tone: "border-emerald-300 bg-emerald-50 text-emerald-900 hover:bg-emerald-100" },
  { status: "Inspected", label: "Inspected", tone: "border-sky-300 bg-sky-50 text-sky-900 hover:bg-sky-100" },
  { status: "Out of Order", label: "Out of order", tone: "border-rose-300 bg-rose-50 text-rose-900 hover:bg-rose-100" },
]

const hkTone: Record<RoomRow["housekeeping_status"], string> = {
  Clean: "border-emerald-300 bg-emerald-50 text-emerald-900",
  Inspected: "border-sky-300 bg-sky-50 text-sky-900",
  Dirty: "border-amber-300 bg-amber-50 text-amber-900",
  "Out of Order": "border-rose-300 bg-rose-50 text-rose-900",
}

const inr0 = (n: number) =>
  fmtAmount(n)

/** Group rooms held but not picked up: a lighter step of the brand ramp. */
const HELD_SHADE = "color-mix(in oklab, var(--color-brand-600) 35%, var(--color-brand-50))"

/** One night on the books: kamra.dashboards.occupancy_forecast. */
interface ForecastDay {
  date: string
  booked: number
  /** group block rooms not yet picked up (released blocks left out) */
  held: number
  available: number
  occupancy_pct: number
  occupancy_with_holds_pct: number
}

/** The next 90 nights as a heat strip (one cell a night, darker = fuller),
 * with 30/60/90 day averages and a weekly table for screen readers. Rooms
 * only: the desk sees it, so no money. */
function OccupancyForecast({ days }: { days: ForecastDay[] }) {
  const { t } = useT()
  const fmt = (d: string, o: Intl.DateTimeFormatOptions) =>
    new Date(d + "T00:00:00").toLocaleDateString(uiDateLocale(undefined), o)
  const avg = (xs: ForecastDay[]) => {
    const rooms = xs.reduce((a, x) => a + x.booked + x.held + x.available, 0)
    return rooms ? Math.round((100 * xs.reduce((a, x) => a + x.booked, 0)) / rooms) : 0
  }
  const spans = [30, 60, 90].map((n) => ({ n, pct: avg(days.slice(0, n)) }))
  const weeks = Array.from({ length: Math.ceil(days.length / 7) }, (_, i) =>
    days.slice(i * 7, i * 7 + 7),
  )
  // sequential, one hue: the brand ramp from its light end to its dark end
  // (both flip with the theme, so the fuller night always has more contrast)
  const fill = (pct: number) =>
    `color-mix(in oklab, var(--color-brand-700) ${Math.max(6, Math.min(100, pct))}%, var(--color-brand-50))`
  // booked fills from the bottom; group holds sit on top in a lighter shade
  const stack = (d: ForecastDay) => {
    const b = d.occupancy_pct
    const h = d.occupancy_with_holds_pct
    return `linear-gradient(to top, ${fill(b)} ${b}%, ${HELD_SHADE} ${b}% ${h}%, var(--color-brand-50) ${h}%)`
  }
  const cols = { gridTemplateColumns: `repeat(${days.length}, minmax(0, 1fr))` }
  const summary = spans.map((s) => t("{n} days {pct}%", s)).join(", ")
  return (
    <div className="rounded-lg border border-zinc-200 bg-white px-3 py-2.5">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <div className="text-xs font-medium text-zinc-700">
          {t("Occupancy on the books, next 90 days")}
        </div>
        <div className="flex gap-3 text-[11px] text-zinc-500">
          {spans.map((s) => (
            <span key={s.n}>
              {t("{n} days", { n: s.n })}{" "}
              <span className="font-semibold tabular-nums text-zinc-900">{s.pct}%</span>
            </span>
          ))}
        </div>
      </div>
      <div
        role="img"
        aria-label={t("Occupancy on the books: {summary}", { summary })}
        className="grid gap-px"
        style={cols}
      >
        {days.map((d) => (
          <div
            key={d.date}
            className="h-6 rounded-[2px]"
            style={{ background: stack(d) }}
            title={t(
              "{date}: {booked} booked, {held} held for groups, of {total} rooms ({pct}%, {pctHolds}% with holds)",
              {
                date: fmt(d.date, { weekday: "short", day: "numeric", month: "short" }),
                booked: d.booked,
                held: d.held,
                total: d.booked + d.held + d.available,
                pct: Math.round(d.occupancy_pct),
                pctHolds: Math.round(d.occupancy_with_holds_pct),
              },
            )}
          />
        ))}
      </div>
      <div aria-hidden className="mt-1 grid text-[10px] text-zinc-400" style={cols}>
        {days.map((d, i) => (
          <div key={d.date} className="whitespace-nowrap">
            {i === 0 || d.date.endsWith("-01") ? fmt(d.date, { month: "short" }) : ""}
          </div>
        ))}
      </div>
      <div className="mt-1 flex gap-3 text-[10px] text-zinc-500">
        <span className="flex items-center gap-1">
          <span aria-hidden className="size-2 rounded-[2px] bg-brand-700" />
          {t("Booked")}
        </span>
        <span className="flex items-center gap-1">
          <span aria-hidden className="size-2 rounded-[2px]" style={{ background: HELD_SHADE }} />
          {t("Held for groups")}
        </span>
      </div>
      <details className="mt-1 text-[11px] text-zinc-500">
        <summary className="cursor-pointer select-none">{t("By week")}</summary>
        <table className="mt-1 w-full tabular-nums">
          <thead>
            <tr className="text-zinc-400">
              <th className="py-0.5 text-start font-medium">{t("Week of")}</th>
              <th className="py-0.5 text-end font-medium">{t("Room nights booked")}</th>
              <th className="py-0.5 text-end font-medium">{t("Held for groups")}</th>
              <th className="py-0.5 text-end font-medium">{t("Occ %")}</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w) => (
              <tr key={w[0].date} className="text-zinc-700">
                <td className="py-0.5">{fmt(w[0].date, { day: "numeric", month: "short" })}</td>
                <td className="py-0.5 text-end">{w.reduce((a, x) => a + x.booked, 0)}</td>
                <td className="py-0.5 text-end">{w.reduce((a, x) => a + x.held, 0)}</td>
                <td className="py-0.5 text-end">{avg(w)}%</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  )
}

/** Paid / due / unpaid at a glance - the folio is the source of truth,
 * this chip just saves the trip to Billing. */
function PaymentChip({ row }: { row: ReservationRow }) {
  const { t } = useT()
  const paid = Number(row.paid_total ?? 0)
  const due = Number(row.balance_due ?? 0)
  // it costs less than was paid: what goes back, as its page says it
  if (due <= 0 && Number(row.to_give_back ?? 0) > 0)
    return <Badge tone="amber">{t("To refund")} · {withCur(inr0(row.to_give_back ?? 0))}</Badge>
  // the main room of its group, or a company on credit, still pays part of it: nothing to ask here, but not paid
  if (due <= 0 && Number(row.group_owes ?? 0) > 0) return <Badge tone="amber"><GroupOwes amount={row.group_owes} /></Badge>
  if (due <= 0 && Number(row.covered ?? 0) > 0) return null
  if (due <= 0 && paid > 0) return <Badge tone="green">{t("Paid")}</Badge>
  if (paid > 0)
    return (
      <Badge tone="amber">
        {withCur(inr0(due))} {t("due")}
      </Badge>
    )
  if (due > 0)
    return (
      <Badge tone="zinc">
        {t("Unpaid")} · {withCur(inr0(due))}
      </Badge>
    )
  return null
}

function SourceBadge({ row }: { row: ReservationRow }) {
  const { t } = useT()
  if (row.source === "AI Agent") return <Badge tone="brand">{t("AI Agent")}</Badge>
  if (row.source === "OTA")
    return <Badge tone="indigo">{row.channel || t("OTA")}</Badge>
  return <Badge tone="zinc">{t(row.source)}</Badge>
}

/** "13 jun", as In House writes a stay. */
const shortDay = (d: string) =>
  dayOf(d).toLocaleDateString(uiDateLocale(undefined), { day: "numeric", month: "short" })

/** "lun, 28 dic": the day over each group of departures past midnight. */
const weekDay = (d: string) =>
  dayOf(d).toLocaleDateString(uiDateLocale(undefined), { weekday: "short", day: "numeric", month: "short" })

/** When "Good evening" starts, where it is later than in English. */
const EVENING_FROM: Record<string, number> = { es: 20, pt: 18 }

function ReservationList(props: {
  rows: ReservationRow[]
  /** the hotel's day: a departure before it is overdue */
  today?: string
  empty: string
  action: (row: ReservationRow) => React.ReactNode
  /** pick stays for a bulk action (BulkStays) */
  selected?: string[]
  onToggle?: (name: string) => void
}) {
  const { t, tn } = useT()
  const [copied, setCopied] = useState<string | null>(null)
  if (props.rows.length === 0) {
    return <p className="px-1 py-3 text-sm text-zinc-400">{translate(props.empty)}</p>
  }
  return (
    <ul className="divide-y divide-zinc-100">
      {props.rows.map((row) => (
        <li key={row.name} className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2.5">
          {props.onToggle && (
            <input type="checkbox" className="size-4 shrink-0 accent-brand-600"
              checked={props.selected?.includes(row.name) ?? false}
              onChange={() => props.onToggle?.(row.name)}
              aria-label={t("Select {name}", { name: row.guest_name })} />
          )}
          <div className="min-w-48 flex-1">
            {/* the name whole, on screen and on paper; the badges go under it if they don't fit */}
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="min-w-0 break-words text-sm font-medium">
                {row.guest_name}
              </span>
              {isUnpaid(row.status) && <Badge tone="amber">{t(row.status)}</Badge>}
              <SourceBadge row={row} />
              <PaymentChip row={row} />
              {/* its virtual card did not go through and the guest is owed theirs: both */}
              {Number(row.balance_due ?? 0) > 0 && Number(row.to_give_back ?? 0) > 0 && (
                <Badge tone="amber">{t("To refund")} · {withCur(inr0(row.to_give_back ?? 0))}</Badge>
              )}
              {row.precheckin_status === "Submitted" && (
                <Badge tone="green">{t("Pre-checked-in")}</Badge>
              )}
            </div>
            <div className="mt-0.5 text-xs text-zinc-500">
              {/* a figure never apart from its unit: each piece in one block, the line breaks between them (HR-564) */}
              {row.room ? (
                <span className="whitespace-nowrap">{t("Room {n}", { n: row.room.split("-").pop() ?? "" })}</span>
              ) : (
                `${row.room_type_name ?? row.room_type} · ${t("Unassigned")}`
              )}{" "}
              · <span className="whitespace-nowrap">{shortDay(row.check_in_date)}</span> -{" "}
              <span className="whitespace-nowrap">{shortDay(row.check_out_date)}</span> ·{" "}
              <span className="whitespace-nowrap">{tn(row.nights, "{n} night", "{n} nights")}</span> ·{" "}
              <span className="whitespace-nowrap">{t("{n} ad", { n: row.adults })}</span>
              {row.children ? (
                <>
                  {" "}
                  <span className="whitespace-nowrap">
                    {translate(" + {v0} ch", { v0: String(row.children) }).trimStart()}
                  </span>
                </>
              ) : (
                ""
              )}
              {row.eta && translate(" · ETA {v0}", { v0: String(row.eta) })}
              {row.status === "Checked In" && props.today && row.check_out_date < props.today && (
                <>
                  {" "}
                  {/* in one piece where it fits: the line breaks before it, never inside (HR-563) */}
                  <span className="whitespace-nowrap font-medium text-rose-700">
                    · {t("Overdue since {date}", { date: shortDay(row.check_out_date) })}
                  </span>
                </>
              )}
              {row.booked_by_name && (
                <span
                  title={
                    ((row.booked_by_phone
                      ? `${row.booked_by_phone} · `
                      : "") +
                    t("send links & updates to: {pref}", {
                      pref: translate(row.contact_preference ?? "Booker"),
                    }))
                  }
                >
                  {" "}
                  · {t("via {name}", { name: row.booked_by_name })}
                  {row.booker_relation ? ` (${translate(row.booker_relation)})` : ""}
                </span>
              )}
              {row.status === "Confirmed" && (
                <Link
                  to={`/grc/${encodeURIComponent(row.name)}`}
                  state={{ from: "/" }}
                  className="ml-2 whitespace-nowrap font-medium text-brand-700 hover:underline"
                  onClick={(e) => e.stopPropagation()}
                >
                  {t("GRC")}
                </Link>
              )}
              {row.status === "Confirmed" &&
                row.precheckin_status !== "Submitted" &&
                row.precheckin_token && (
                  <button
                    className="ml-2 whitespace-nowrap font-medium text-brand-700 hover:underline"
                    onClick={(e) => {
                      e.stopPropagation()
                      navigator.clipboard
                        .writeText(`${window.location.origin}/checkin/${row.precheckin_token}`)
                        .then(() => {
                          setCopied(row.name)
                          setTimeout(() => setCopied((c) => (c === row.name ? null : c)), 2500)
                        })
                        .catch(() => {})
                    }}
                    title={
                      (row.contact_preference === "Booker" && row.booked_by_name
                        ? t("Copy the self check-in link - send to the booker, {name}{phone}", {
                            name: row.booked_by_name,
                            phone: row.booked_by_phone ? ` (${row.booked_by_phone})` : "",
                          })
                        : row.contact_preference === "Both" && row.booked_by_name
                          ? t("Copy the self check-in link - send to the guest and the booker ({name})", {
                              name: row.booked_by_name,
                            })
                          : t("Copy the self check-in link - send to the guest"))
                    }
                  >
                    {copied === row.name ? t("Copied") : t("copy check-in link")}
                  </button>
                )}
            </div>
          </div>
          {/* under the stay when both don't fit on the line */}
          <div className="ms-auto shrink-0">{props.action(row)}</div>
        </li>
      ))}
    </ul>
  )
}

type BulkAction = "check_in" | "check_out" | "cancel"
type BulkResult = { reservation: string; done?: number; error?: string
  /** what of the money paid outside Kamra is to be given back, as the check-out sheet says it (kamra.api.check_out) */
  give_back?: string[] }

/** A ReservationList whose stays can be picked and checked in, checked out
 *  or cancelled together. Each stay goes through the same server call as
 *  one at a time (kamra.api.bulk_stays); one that fails is listed with why
 *  and the rest still go through. */
function BulkStays(props: Omit<React.ComponentProps<typeof ReservationList>, "selected" | "onToggle"> & {
  actions: { key: BulkAction; label: string; confirm?: string; offer?: (row: ReservationRow) => boolean
    /** the question names the cancellation penalty first (kamra.api.cancellation_preview) */
    penalty?: boolean }[]
  onDone: () => void
}) {
  const { t } = useT()
  const [picked, setPicked] = useState<string[]>([])
  const [confirming, setConfirming] = useState<BulkAction | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [results, setResults] = useState<(BulkResult & { guest: string })[] | null>(null)
  // the question with the penalty these bookings would pay, asked to the server before it is put
  const [question, setQuestion] = useState<string | null>(null)
  const live = picked.filter((n) => props.rows.some((r) => r.name === n))
  const toggle = (n: string) =>
    setPicked((cur) => (cur.includes(n) ? cur.filter((x) => x !== n) : [...cur, n]))

  async function ask(action: BulkAction, penalty?: boolean) {
    if (!penalty) {
      setQuestion(null)
      setConfirming(action)
      return
    }
    const guests = Object.fromEntries(props.rows.map((r) => [r.name, r.guest_name]))
    setBusy(true)
    setError(null)
    try {
      const fees = await Promise.all(live.map((n) =>
        call<{ estimated_fee: number }>("kamra.api.cancellation_preview", { reservation: n })))
      const owing = live.filter((_n, i) => Number(fees[i].estimated_fee) > 0)
      const total = fees.reduce((sum, f) => sum + Number(f.estimated_fee || 0), 0)
      setQuestion(owing.length
        ? t("Cancel these {n} bookings under the cancellation policy? Penalty: {money} in total ({names}).", {
            n: live.length, money: withCur(fmtAmount(total)), names: owing.map((n) => guests[n] ?? n).join(", "),
          })
        : t("Cancel these {n} bookings under the cancellation policy? None of them has a penalty.", { n: live.length }))
      setConfirming(action)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  async function run(action: BulkAction) {
    const guests = Object.fromEntries(props.rows.map((r) => [r.name, r.guest_name]))
    setBusy(true)
    setError(null)
    try {
      const out = await call<{ results: BulkResult[] }>("kamra.api.bulk_stays", {
        action, reservations: live,
      })
      setResults(out.results.map((r) => ({ ...r, guest: guests[r.reservation] ?? r.reservation })))
      setPicked([])
      props.onDone()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
      setConfirming(null)
    }
  }

  return (
    <>
      {props.rows.length > 1 && (
        <label className="mb-1 flex items-center gap-2 text-xs text-zinc-500">
          <input type="checkbox" className="size-4 accent-brand-600"
            checked={live.length === props.rows.length}
            onChange={() => setPicked(live.length === props.rows.length ? [] : props.rows.map((r) => r.name))} />
          {t("Select all")}
        </label>
      )}
      {live.length > 0 && (
        <div className="mb-2 flex flex-wrap items-center gap-2 rounded-lg bg-zinc-50 px-2 py-1.5 text-sm">
          <span className="font-medium">{t("{n} selected", { n: live.length })}</span>
          {props.actions.filter((a) => props.rows.every((r) =>
            !live.includes(r.name) || !a.offer || a.offer(r))).map((a) => confirming === a.key ? (
            <span key={a.key} className="flex items-center gap-1.5">
              <span>{(a.penalty && question) || a.confirm}</span>
              <Button disabled={busy} onClick={() => void run(a.key)}>{busy ? t("Working…") : t("Yes")}</Button>
              <Button variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>{t("No")}</Button>
            </span>
          ) : (
            <Button key={a.key} variant="outline" disabled={busy}
              onClick={() => (a.confirm ? void ask(a.key, a.penalty) : void run(a.key))}>
              {busy ? t("Working…") : a.label}
            </Button>
          ))}
          <Button variant="ghost" disabled={busy} onClick={() => setPicked([])}>{t("Clear selection")}</Button>
        </div>
      )}
      {error && <p className="mb-2 text-sm text-rose-600">{translate(error)}</p>}
      {results && (
        <div className="mb-2 rounded-lg border border-zinc-200 px-3 py-2 text-sm">
          <ul className="space-y-0.5">
            {results.map((r) => (
              <li key={r.reservation} className="flex gap-2">
                <span className="font-medium">{r.guest}</span>
                {r.error
                  ? <span className="text-rose-700">{translate(r.error)}</span>
                  : (
                    <span className="min-w-0">
                      <span className="text-emerald-700">{t("Done")}</span>
                      {r.give_back?.map((m) => <span key={m} className="block text-sky-900">{translate(m)}</span>)}
                    </span>
                  )}
              </li>
            ))}
          </ul>
          <button className="mt-1 text-xs font-medium text-brand-700 hover:underline" onClick={() => setResults(null)}>
            {t("Dismiss")}
          </button>
        </div>
      )}
      <ReservationList {...props} selected={live} onToggle={toggle} />
    </>
  )
}

// Rooms saved without a floor still need a row on the board, or they
// silently vanish from Today. They group under this key.
const NO_FLOOR = "__none__"

function ordinalFloor(
  f: string,
  t: (s: string, vars?: Record<string, string | number>) => string,
  lang: string,
) {
  if (f === NO_FLOOR) return t("Unassigned floor")
  const n = Number(f)
  // a named floor ("Garden wing", "Mezzanine") shows as the hotel wrote it
  if (Number.isNaN(n)) return f
  // English ordinals ("1st") only read right in English
  if (!lang.startsWith("en")) return t("{n} Floor", { n })
  const s = ["th", "st", "nd", "rd"]
  const v = n % 100
  return t("{n}{ord} Floor", { n, ord: s[(v - 20) % 10] || s[v] || s[0] })
}

function relDay(
  dateStr: string,
  t: (s: string, vars?: Record<string, string | number>) => string,
  today?: string,
  /** past midnight, the calendar's day (dayAhead): who leaves after the hotel's day is told from it */
  ahead?: string | null,
) {
  const day = today ?? hotelToday()
  const base = new Date((ahead && dateStr > day ? ahead : day) + "T00:00:00")
  const d = Math.round(
    (new Date(dateStr + "T00:00:00").getTime() - base.getTime()) / 86_400_000,
  )
  if (d < 0) return t("Overdue since {date}", { date: shortDay(dateStr) })
  if (d === 0) return t("Today")
  if (d === 1) return t("Tomorrow")
  return t("In {n} days", { n: d })
}

function InHouseTable({
  rows,
  today,
  ahead,
}: {
  rows: ReservationRow[]
  today?: string
  ahead?: string | null
}) {
  const { t, tn, lang } = useT()
  const navigate = useNavigate()
  if (!rows.length) {
    return (
      <p className="px-1 py-3 text-sm text-zinc-400">
        {t("Nobody is checked in right now.")}
      </p>
    )
  }
  return (
    // the table or the list by the width of ITS box, not the screen's: at 768 the box is 470 and at 1024 403,
    // and the table needs 531 in Spanish (HUÉSPED 99 · HABITACIÓN 71 · ORIGEN 75 · SALDO 97 · ESTADÍA 61 ·
    // CHECK-OUT 128), so there the list, as on phones; from 34rem (544) the table: 556 at 1280 (HR-564c).
    // Up to 48rem (768) the table is compact: the room under the name, the stay in two whole lines and no initials;
    // with every column on one line it needs some 750, and at 1280 it broke names and stays in three (70E)
    <div className="@container">
    {/* phones and narrow boxes: one card per guest, nothing to scroll sideways */}
    <ul className="divide-y divide-zinc-100 @min-[34rem]:hidden">
      {rows.map((row) => {
        const due = Number(row.balance_due ?? 0)
        const back = Number(row.to_give_back ?? 0)
        const groupOwes = Number(row.group_owes ?? 0) > 0
        const onCredit = Number(row.covered ?? 0) > 0 && !!row.covered_by?.company
        return (
          <li key={row.name}>
            <button
              type="button"
              onClick={() => navigate(`/grc/${row.name}`, { state: { from: "/" } })}
              className="flex w-full items-center gap-3 py-3 text-start"
            >
              <Avatar name={row.guest_name} />
              {/* the name has the line to itself; what is owed and who else pays, each on its own under the stay */}
              <span className="min-w-0 flex-1">
                <span className="block break-words font-medium text-zinc-800">{row.guest_name}</span>
                <span className="flex items-start justify-between gap-3">
                  <span className="min-w-0 text-xs leading-5 text-zinc-500">
                    <span className="whitespace-nowrap">
                      {row.room ? t("Room {room}", { room: row.room.split("-").pop() ?? "" }) : t("No room yet")}
                    </span>{" "}
                    {/* in one piece where it fits: the line breaks before it, never inside, as in Departures (HR-563) */}
                    <span className="whitespace-nowrap">
                      ·{" "}
                      {today && row.check_out_date < today
                        ? relDay(row.check_out_date, t, today, ahead)
                        : t("Leaves {when}", { when: relDay(row.check_out_date, t, today, ahead) })}
                    </span>
                  </span>
                  {row.balance_due == null ? (
                    <span className="shrink-0 text-sm text-zinc-400">—</span>
                  ) : due > 0 || back > 0 || groupOwes || onCredit ? null : (
                    <span className="shrink-0 tabular-nums text-sm text-zinc-400">{withCur(inr0(0))}</span>
                  )}
                </span>
                {due > 0 && (
                  <span className="block tabular-nums text-sm text-amber-700">{withCur(inr0(due))} {t("Due")}</span>
                )}
                {back > 0 && (
                  <span className="block tabular-nums text-sm text-amber-700">{withCur(inr0(back))} {t("To refund")}</span>
                )}
                {row.balance_due != null && due <= 0 && groupOwes && (
                  <GroupOwes amount={row.group_owes} className="block tabular-nums text-sm text-amber-700" />
                )}
                {row.balance_due != null && onCredit && (due > 0 || !groupOwes) && (
                  <OnCredit m={row} className="block tabular-nums text-xs text-zinc-500" />
                )}
              </span>
            </button>
          </li>
        )
      })}
    </ul>
    <div className="hidden overflow-x-auto @min-[34rem]:block">
      {/* no floor wider than its box: at 1280 the box is 556 px, and the table's own content sets how narrow it goes (HR-564b) */}
      <table className="w-full text-sm">
        <thead>
          <tr className="text-start text-[11px] font-medium uppercase tracking-wider text-zinc-400">
            <th className="pb-2 ps-1 font-medium">{t("Guest")}</th>
            <th className="hidden pb-2 pe-3 font-medium @min-[48rem]:table-cell">{t("Room")}</th>
            <th className="pb-2 pe-2 font-medium">{t("Source")}</th>
            <th className="pb-2 font-medium">{t("Balance")}</th>
            <th className="pb-2 font-medium">{t("Stay")}</th>
            <th className="pb-2 pe-1 text-end font-medium">{t("Check-out")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-zinc-100">
          {rows.map((row) => {
            const due = Number(row.balance_due ?? 0)
            const back = Number(row.to_give_back ?? 0)
            return (
              <tr
                key={row.name}
                onClick={() => navigate(`/grc/${row.name}`, { state: { from: "/" } })}
                className="cursor-pointer hover:bg-zinc-50/70"
              >
                <td className="py-2.5 pe-3 ps-1">
                  <div className="flex items-center gap-2.5">
                    <Avatar name={row.guest_name} className="hidden @min-[48rem]:grid" />
                    <span className="font-medium text-zinc-800">
                      {row.guest_name}
                      <span className="block whitespace-nowrap text-xs font-normal tabular-nums text-zinc-500 @min-[48rem]:hidden">
                        {row.room ? t("Room {room}", { room: row.room.split("-").pop() ?? "" }) : t("No room yet")}
                      </span>
                    </span>
                  </div>
                </td>
                <td className="hidden py-2.5 pe-3 tabular-nums text-zinc-600 @min-[48rem]:table-cell">
                  {row.room ? row.room.split("-").pop() : t("No room yet")}
                </td>
                <td className="whitespace-nowrap py-2.5 pe-2">
                  <SourceBadge row={row} />
                </td>
                <td className="py-2.5 pe-3">
                  {row.balance_due == null ? (
                    <span className="text-zinc-400">—</span>
                  ) : due > 0 ? (
                    <>
                      {/* the amount, and «Pendiente de pago» under it in one line, as Check-out writes «Vencida desde el …»:
                          side by side, with the badge, they pushed Check-out out of its box at 1280 (HR-564b) */}
                      <span className="flex flex-col items-start tabular-nums text-zinc-700">
                        <span className="whitespace-nowrap">{withCur(inr0(due))}</span>
                        <span className="whitespace-nowrap text-[11px] font-medium text-amber-700">{t("Due")}</span>
                        {back > 0 && <span className="whitespace-nowrap text-[11px] font-medium text-amber-700">{t("To refund")} {withCur(inr0(back))}</span>}
                      </span>
                      <OnCredit m={row} className="block tabular-nums text-xs text-zinc-500" />
                    </>
                  ) : back > 0 ? ( // it costs less than was paid: what goes back, as its page says it
                    <span className="flex flex-col items-start tabular-nums text-zinc-700">
                      <span className="whitespace-nowrap">{withCur(inr0(back))}</span>
                      <span className="whitespace-nowrap text-[11px] font-medium text-amber-700">{t("To refund")}</span>
                      <GroupOwes amount={row.group_owes} className="whitespace-nowrap text-xs text-amber-700" />
                    </span>
                  ) : Number(row.group_owes ?? 0) > 0 ? (
                    <GroupOwes amount={row.group_owes} className="whitespace-nowrap tabular-nums text-amber-700" />
                  ) : Number(row.covered ?? 0) > 0 && row.covered_by?.company ? (
                    <OnCredit m={row} className="tabular-nums text-xs text-zinc-500" />
                  ) : (
                    <span className="tabular-nums text-zinc-400">{withCur(inr0(0))}</span>
                  )}
                </td>
                <td className="py-2.5 pe-3 text-zinc-500">
                  <span className="block whitespace-nowrap @min-[48rem]:inline">{tn(row.nights, "{n} night", "{n} nights")}</span>
                  <span className="hidden @min-[48rem]:inline"> · </span>
                  <span className="block whitespace-nowrap @min-[48rem]:inline">{tn(row.adults, "{n} adult", "{n} adults")}</span>
                </td>
                <td className="py-2.5 pe-1 text-end">
                  <div className="tabular-nums text-zinc-600">
                    {listDate(row.check_out_date, lang)}
                  </div>
                  {/* «Overdue since 7 Dec» in one line: the guest and stay columns give way (HR-564) */}
                  <div className={cn("whitespace-nowrap text-[11px]", today && row.check_out_date < today ? "text-rose-700" : "text-zinc-400")}>
                    {relDay(row.check_out_date, t, today, ahead)}
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
    </div>
  )
}

export default function Today() {
  const { t, lang } = useT()
  const { refreshKey } = useOutletContext<ShellContext>()
  const { roles } = useAuth()
  const pathShown = usePathShown()
  // the property's desk panel may give this user a fixed Today (no Customize)
  const fixed = panelHome(roles, withDeskPages(APPS, locale().desk_pages))
  const navigate = useNavigate()
  const [snap, setSnap] = useState<Snapshot | null>(null)
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const [kpi, setKpi] = useState<any>(null)
  // revenue and occupancy only when the server sent them (it leaves them
  // out for the front desk: kamra.dashboards.FIGURE_ROLES)
  const figures = !!kpi && !kpi.figures_hidden
  const [busy, setBusy] = useState<string | null>(null)
  const [checkingIn, setCheckingIn] = useState<string | null>(null)
  const [markingNoShow, setMarkingNoShow] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [floor, setFloor] = useState("All")
  // the widget layout: last one seen paints first, the server copy wins
  const [layout, setLayout] = useState<TodayLayout>(
    () => cachedLayout() ?? DEFAULT_TODAY_LAYOUT,
  )
  const [layoutInfo, setLayoutInfo] = useState<TodayLayoutInfo | null>(null)
  const [customizing, setCustomizing] = useState(false)
  useEffect(() => {
    getTodayLayout()
      .then((info) => {
        if (info && info.layout) {
          setLayoutInfo(info)
          setLayout(info.layout)
        }
      })
      .catch(() => {
        /* keep the cached / built-in layout */
      })
  }, [])

  const refresh = useCallback(async () => {
    try {
      const [s, k] = await Promise.all([
        getSnapshot(),
        call("kamra.dashboards.property_dashboard", {
          property: getCurrentProperty(),
        }).catch(() => null),
      ])
      setSnap(s)
      setKpi(k)
      setError(null)
    } catch (e) {
      setError(serverError(e))
    }
  }, [])

  useEffect(() => {
    refresh()
    // 60s when the tab is visible; pause entirely when hidden so hotel
    // Wi‑Fi is not burned by background polls (was 30s always-on).
    let id: ReturnType<typeof setInterval> | null = null
    const arm = () => {
      if (id) clearInterval(id)
      id = null
      if (document.visibilityState === "hidden") return
      id = setInterval(refresh, 60_000)
    }
    const onVis = () => {
      arm()
      if (document.visibilityState === "visible") void refresh()
    }
    arm()
    document.addEventListener("visibilitychange", onVis)
    return () => {
      if (id) clearInterval(id)
      document.removeEventListener("visibilitychange", onVis)
    }
  }, [refresh, refreshKey])

  // other screens (tape chart, command palette, a group companion) open
  // the check-out sheet here with navigate("/", { state: { checkout } })
  const location = useLocation()
  const [checkingOut, setCheckingOut] = useState<string | null>(null)
  const [roomMenu, setRoomMenu] = useState<string | null>(null)
  // Out of order takes a room off sale: the first tap asks, the second sets it
  const [confirmOoo, setConfirmOoo] = useState(false)
  useEffect(() => {
    setConfirmOoo(false)
    if (!roomMenu) return
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setRoomMenu(null) }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [roomMenu])
  // the room panel from the Rooms screen, opened over Today
  const [roomPanel, setRoomPanel] = useState<{ room: string; tab?: RoomTab } | null>(null)
  const [moving, setMoving] = useState<{ res: string; number: string } | null>(null)
  const [panelKey, setPanelKey] = useState(0)
  useEffect(() => {
    const res = (location.state as { checkout?: string } | null)?.checkout
    if (res) {
      setCheckingOut(res)
      // a reload must not reopen it
      navigate(".", { replace: true, state: null })
    }
  }, [location.state, navigate])

  async function act(key: string, fn: () => Promise<unknown>) {
    setBusy(key)
    try {
      await fn()
      await refresh()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(null)
    }
  }

  // occupied over sellable rooms (out of order left out), from the server;
  // the room snapshot until it answers
  const occNow = kpi?.occupancy_now
  const occupied = occNow
    ? Number(occNow.occupied)
    : snap?.rooms.filter((r) => r.occupancy_status === "Occupied").length
  const sellableN = occNow ? Number(occNow.sellable) : (snap?.rooms.length ?? 0)
  const occupancyPct = sellableN ? Math.round(((occupied ?? 0) / sellableN) * 100) : 0
  const arrivalsN = snap?.arrivals.length ?? 0
  const departuresN = snap?.departures.length ?? 0
  const inhouseN = snap?.in_house.length ?? 0
  const revenue = Number(kpi?.revenue_today ?? 0)
  // Today's RevPAR (room revenue / rooms). MTD lives on statistics.revpar.
  const revpar = Number(kpi?.revpar ?? kpi?.statistics?.revpar ?? 0)
  const roomRevenueToday = Number(kpi?.room_revenue_today ?? 0)
  const tasksN = Number(kpi?.housekeeping?.open_tasks ?? 0)
  const overdueN = Number(kpi?.housekeeping?.overdue_tasks ?? 0)
  const allRooms = snap?.rooms ?? []
  const floorOf = (r: RoomRow) => (r.floor || "").trim() || NO_FLOOR
  const floors = Array.from(new Set(allRooms.map(floorOf))).sort((a, b) =>
    a === NO_FLOOR ? 1 : b === NO_FLOOR ? -1 : a.localeCompare(b, undefined, { numeric: true }),
  )
  const shownFloors = floor === "All" ? floors : [floor]
  const renderRoom = (room: RoomRow) => {
    const occupied = room.occupancy_status === "Occupied"
    const stay = occupied
      ? (snap?.in_house ?? []).find((r) => r.room === room.name)
      : undefined
    // a guest due in today who already has this room: the tile checks them in
    const arriving = !occupied
      ? (snap?.arrivals ?? []).find((r) => r.room === room.name)
      : undefined
    const unpaid = !!arriving && isUnpaid(arriving.status)
    // held out of service today (Room Blocks): shown as on the full board
    const blocked = !occupied && !!room.block
    const camera = occupied || (!blocked && room.housekeeping_status === "Clean")
    const item = "flex w-full items-center px-3 py-2.5 text-start hover:bg-zinc-50"
    const openRoom = (tab?: RoomTab) => {
      setRoomMenu(null)
      setRoomPanel({ room: room.name, tab })
    }
    return (
      <div key={room.name} className="relative">
        <button
          title={
            (stay
              ? t("{guest} · check out or open registration", { guest: stay.guest_name })
              : arriving
                ? unpaid
                  ? `${arriving.guest_name} · ${t(arriving.status)}`
                  : t("{guest} arrives today · check in", { guest: arriving.guest_name })
                : blocked
                  ? t("Out of service")
                  : t("Housekeeping: {status} · click to change", {
                    status: t(room.housekeeping_status),
                  }))
          }
          disabled={busy === room.name}
          aria-haspopup="menu"
          aria-expanded={roomMenu === room.name}
          // a click opens the menu, never changes a status by itself: one
          // stray tap used to mark a room Clean or Out of Order
          onClick={() => setRoomMenu((m) => (m === room.name ? null : room.name))}
          className={cn(
            // as tall as its row: the photo button sits on the corner of the tile also beside one that says a debt
            "flex h-full w-full cursor-pointer flex-col rounded-lg border px-2 pb-1.5 pt-2 text-start transition-transform",
            "hover:-translate-y-0.5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-600",
            occupied
              ? "border-brand-700 bg-brand-700 text-white"
              : blocked
                ? hkTone["Out of Order"]
                : hkTone[room.housekeeping_status],
          )}
        >
          <div className="flex items-center justify-between">
            <span className="text-sm font-semibold">{room.room_number}</span>
            {occupied && <BedDouble className="size-3.5" aria-hidden />}
            {arriving && <LogIn className="size-3.5" aria-hidden />}
            {blocked && !arriving && <Lock className="size-3.5" aria-hidden />}
          </div>
          {/* its type, as on the full board; a snapshot kept offline from before has none */}
          {room.room_type_name && (
            <div className="mt-1 w-full truncate text-xs opacity-80 max-sm:tracking-tight" data-room-type>{room.room_type_name}</div>
          )}
          {/* room on the end side for the photo button, so it never covers the label; a tile without the button gives
              the label its whole width: «Fuera de servicio» was cut in it (70E) */}
          <div className={cn("mt-1.5 truncate text-[9px] font-medium uppercase tracking-wide opacity-80",
            camera ? "pe-6" : "max-sm:tracking-tight")}>
            {occupied
              ? t("Occupied")
              : arriving
                ? unpaid ? t("Unpaid") : t("Arriving")
                : blocked
                  ? t("Out of service")
                  : t(room.housekeeping_status)}
          </div>
          {/* ponytail: glance balance; drawer still has full money */}
          {stay?.balance_due != null && Number(stay.balance_due) > 0 && (
            // two whole lines, the amount beside the photo button: «US$188,00 pendiente de pago» took three (70E)
            <div className="mt-0.5 whitespace-nowrap text-[9px] font-semibold leading-tight tabular-nums">
              <div className="tracking-tight">{t("Due")}</div>
              <div>{withCur(inr0(stay.balance_due))}</div>
            </div>
          )}
        </button>
        {camera && (
          <RoomMediaButton room={room.name} />
        )}
        {roomMenu === room.name && (
          <>
            {/* a click anywhere outside closes it; dimmed on a phone */}
            <div className="fixed inset-0 z-30 bg-zinc-900/30 sm:z-10 sm:bg-transparent"
              aria-hidden onClick={() => setRoomMenu(null)} />
            <div
              role="menu"
              aria-label={t("Room {n}", { n: room.room_number })}
              className="fixed inset-x-4 bottom-4 z-40 overflow-hidden rounded-xl border border-zinc-200 bg-white text-base shadow-2xl sm:absolute sm:inset-x-auto sm:bottom-auto sm:start-0 sm:top-full sm:z-20 sm:mt-1 sm:w-64 sm:rounded-lg sm:text-sm sm:shadow-lg"
            >
              <div className="flex items-start gap-2 border-b border-zinc-100 px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-zinc-900">{t("Room {n}", { n: room.room_number })}</span>
                    <span className={cn("rounded-full border px-2 py-0.5 text-[11px] font-medium",
                      occupied ? "border-brand-700 bg-brand-700 text-white"
                        : blocked ? hkTone["Out of Order"] : hkTone[room.housekeeping_status])}>
                      {occupied ? t("Occupied") : blocked ? t("Out of service") : t(room.housekeeping_status)}
                    </span>
                  </div>
                  {(stay ?? arriving) && (
                    <p className="mt-0.5 truncate text-xs text-zinc-500">{(stay ?? arriving)!.guest_name}</p>
                  )}
                </div>
                <button className="-me-1 rounded p-1 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
                  aria-label={t("Close")} onClick={() => setRoomMenu(null)}>
                  <X className="size-4" aria-hidden />
                </button>
              </div>
              {stay && (
                <div className="py-1">
                  <button role="menuitem" className={cn(item, "font-medium text-zinc-800")}
                    onClick={() => { setRoomMenu(null); setCheckingOut(stay.name) }}>
                    {t("Check out")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-zinc-700")}
                    onClick={() => { setRoomMenu(null); navigate(reservationPath(stay.name)) }}>
                    {t("Extend stay")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-zinc-700")} onClick={() => openRoom("billing")}>
                    {t("Folio and billing")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-zinc-700")} onClick={() => openRoom("requests")}>
                    {t("Guest requests")}
                  </button>
                  <button role="menuitem" className={cn(item, "text-zinc-700")} onClick={() => navigate(`/grc/${stay.name}`, { state: { from: "/" } })}>
                    {t("Registration card")}
                  </button>
                </div>
              )}
              {arriving && (
                <div className="py-1">
                  <button role="menuitem" className={cn(item, "font-medium text-zinc-800")}
                    onClick={() => {
                      setRoomMenu(null)
                      if (unpaid) navigate(reservationPath(arriving.name))
                      else setCheckingIn(arriving.name)
                    }}>
                    {unpaid ? t("Open reservation") : t("Check in")}
                  </button>
                </div>
              )}
              {!occupied && (
                <div className={cn("px-3 pb-3 pt-2", arriving && "border-t border-zinc-100")}>
                  <p className="mb-2 text-[11px] font-medium uppercase tracking-wider text-zinc-400">
                    {t("Housekeeping status")}
                  </p>
                  <div className="grid grid-cols-2 gap-1.5">
                    {HK_CHOICES.map((c) => {
                      const current = c.status === room.housekeeping_status
                      const asking = c.status === "Out of Order" && confirmOoo
                      return (
                        <button key={c.status} role="menuitemradio" aria-checked={current}
                          disabled={current}
                          className={cn("flex min-h-10 items-center justify-center gap-1 rounded-lg border px-2 text-sm font-medium",
                            c.tone, current && "cursor-default ring-2 ring-zinc-900/70 ring-offset-1",
                            asking && "bg-rose-600 text-white hover:bg-rose-700")}
                          onClick={() => {
                            if (c.status === "Out of Order" && !confirmOoo) {
                              setConfirmOoo(true)
                              return
                            }
                            setRoomMenu(null)
                            void act(room.name, () => setHousekeepingStatus(room.name, c.status))
                          }}>
                          {current && <Check className="size-3.5" aria-hidden />}
                          {asking ? t("Tap again to confirm") : t(c.label)}
                        </button>
                      )
                    })}
                  </div>
                </div>
              )}
              <button role="menuitem" className={cn(item, "justify-between border-t border-zinc-100 text-zinc-700")}
                onClick={() => openRoom()}>
                {t("Room details")}
                <ChevronRight className="size-4 text-zinc-400 rtl:rotate-180" aria-hidden />
              </button>
            </div>
          </>
        )}
      </div>
    )
  }
  // the old Front Desk dashboard's money row, folded into Today
  const outstanding = Number(kpi?.finance?.outstanding ?? 0)
  // a figure whose screen is off this hotel's menu shows without a link
  const shownTo = (to: string) => (pathShown(to) ? to : undefined)
  const moneyTiles: { label: string; value: string; to?: string; tone?: string }[] = [
    { label: t("Collected today"), value: withCur(inr0(Number(kpi?.collections_today ?? 0))), to: shownTo("/cashier/board") },
    { label: t("Outstanding"), value: withCur(inr0(outstanding)), to: shownTo("/ledgers"), tone: outstanding ? "text-amber-700" : undefined },
    { label: t("Open folios"), value: String(kpi?.finance?.open_folios ?? 0), to: shownTo("/billing") },
    { label: t("ADR, month to date"), value: withCur(inr0(Number(kpi?.statistics?.adr ?? 0))), to: shownTo("/dashboard") },
    { label: t("RevPAR, month to date"), value: withCur(inr0(Number(kpi?.statistics?.revpar ?? 0))), to: shownTo("/dashboard") },
    { label: t("Occupancy, month to date"), value: `${kpi?.statistics?.mtd_occupancy_pct ?? 0}%`, to: shownTo("/reports/flash") },
  ]
  const hkRoom = kpi?.housekeeping?.room_status ?? {}
  const hkStats = [
    { label: t("Clean"), value: hkRoom.Clean ?? 0, dot: "bg-emerald-500" },
    { label: t("Dirty"), value: hkRoom.Dirty ?? 0, dot: "bg-amber-500" },
    { label: t("Inspected"), value: hkRoom.Inspected ?? 0, dot: "bg-sky-500" },
    {
      label: t("Out of Order"),
      value: hkRoom["Out of Order"] ?? 0,
      dot: "bg-rose-500",
    },
  ]
  const hh = new Date().getHours()
  const greeting =
    hh < 12 ? t("Good morning") : hh < (EVENING_FROM[lang] ?? 17) ? t("Good afternoon") : t("Good evening")
  // past midnight and until the close, Today is still on the day before: who
  // leaves on the calendar's day is leaving already (an early flight), in a group
  // of their own. The tile and "View all" keep counting the hotel's day (91D)
  const calendarDay = dayAhead(snap)
  const departuresOf = (rows: ReservationRow[], empty: string) => (
    <BulkStays
      rows={rows}
      today={snap?.today}
      empty={empty}
      onDone={() => void refresh()}
      actions={[{ key: "check_out", label: t("Check out") }]}
      action={(row) => (
        <Button
          variant="outline"
          disabled={busy === row.name}
          onClick={() => setCheckingOut(row.name)}
        >
          {t("Check out")}
        </Button>
      )}
    />
  )
  const prettyDate = snap?.date
    ? new Date(snap.date + "T00:00:00").toLocaleDateString(uiDateLocale(undefined), {
        weekday: "short",
        day: "numeric",
        month: "short",
        year: "numeric",
      })
    : ""

  // Today is a set of widgets; each person picks which show and in what
  // order (Customize). The built-in layout is the classic Today.
  const widgets: Record<WidgetId, React.ReactNode> = {
    kpis: (
      <div className="mb-6 space-y-3">
      <div className={cn("grid grid-cols-2 gap-3 md:grid-cols-3", figures ? "xl:grid-cols-6" : "xl:grid-cols-5")}>
        <StatCard
          icon={<LogIn className="size-4" />}
          label={t("Arrivals")}
          value={arrivalsN}
          to="/in-house?tab=arrivals"
        />
        <StatCard
          icon={<LogOut className="size-4" />}
          label={t("Departures")}
          value={departuresN}
          to="/in-house?tab=departures"
        />
        <StatCard
          icon={<Users className="size-4" />}
          label={t("In-house")}
          value={inhouseN}
          to="/in-house?tab=in-house"
        />
        <StatCard
          icon={<PieChart className="size-4" />}
          label={t("Occupancy")}
          to="/room-board"
          value={`${occupancyPct}%`}
          progress={occupancyPct}
          progressLabel={t("{occupied} of {total} rooms", {
            occupied: occupied ?? 0,
            total: sellableN,
          })}
        />
        {figures && <StatCard
          icon={<Wallet className="size-4" />}
          label={t("Revenue")}
          value={withCur(inr0(revenue))}
          sub={
            (roomRevenueToday > 0 || revpar > 0
              ? t("RevPAR {amount} · room {room}", {
                  amount: withCur(inr0(revpar)),
                  room: withCur(inr0(roomRevenueToday)),
                  // keep "room ₹18,480" together if the line has to wrap
                }).replace(/ (\S+)$/, "\u00a0$1")
              : t("RevPAR {amount} · no room charges posted today", {
                  amount: withCur(inr0(revpar)),
                }))
          }
          to={shownTo("/dashboard")}
        />}
        <StatCard
          icon={<ListChecks className="size-4" />}
          label={t("Open tasks")}
          value={tasksN}
          sub={
            (overdueN
              ? t("{n} overdue · Housekeeping", { n: overdueN })
              : t("Housekeeping"))
          }
          to={pathShown("/housekeeping") ? "/housekeeping" : undefined}
        />
      </div>
      {kpi && figures && (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6">
          {moneyTiles.map((m) => {
            const body = (
              <>
                <div className="text-[11px] font-medium text-zinc-500">{m.label}</div>
                <div className={cn("text-sm font-semibold tabular-nums", m.tone ?? "text-zinc-900")}>{m.value}</div>
              </>
            )
            return m.to ? (
              <Link
                key={m.label}
                to={m.to}
                className="rounded-lg border border-zinc-200 bg-white px-3 py-2 transition-colors hover:border-brand-300"
              >
                {body}
              </Link>
            ) : (
              <div key={m.label} className="rounded-lg border border-zinc-200 bg-white px-3 py-2">
                {body}
              </div>
            )
          })}
        </div>
      )}
      {kpi?.forecast?.length > 0 && <OccupancyForecast days={kpi.forecast} />}
      </div>
    ),
    booking_requests: <BookingRequests refreshKey={refreshKey} onChanged={refresh} />,
    platform_collections: <PlatformCollections refreshKey={refreshKey} />,
    arrivals: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Arrivals")}</CardTitle>
          <Link to="/in-house?tab=arrivals" className="text-xs font-medium text-brand-700 hover:underline">{t("View all")}</Link>
        </CardHeader>
        <CardContent className="pt-1">
          <BulkStays
            rows={snap?.arrivals ?? []}
            today={snap?.today}
            empty={t("No arrivals expected today.")}
            onDone={() => void refresh()}
            actions={[
              { key: "check_in", label: t("Check in"), offer: (r) => r.status === "Confirmed" },
              { key: "cancel", label: t("Cancel"), confirm: t("Cancel these bookings under the cancellation policy?"), penalty: true },
            ]}
            action={(row) => isUnpaid(row.status) ? (
              <Button variant="outline" onClick={() => navigate(reservationPath(row.name))}>
                {t("Open reservation")}
              </Button>
            ) : (
              <span className="flex items-center gap-1">
                {snap?.business_date && row.check_in_date <= snap.business_date && (
                  <Button
                    variant="ghost"
                    className="text-rose-700"
                    disabled={busy === row.name}
                    onClick={() => setMarkingNoShow(row.name)}
                  >
                    {t("No-show")}
                  </Button>
                )}
                <Button
                  disabled={busy === row.name}
                  onClick={() => setCheckingIn(row.name)}
                >
                  {t("Check in")}
                </Button>
              </span>
            )}
          />
        </CardContent>
      </Card>
    ),
    departures: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Departures")}</CardTitle>
          <Link to="/in-house?tab=departures" className="text-xs font-medium text-brand-700 hover:underline">{t("View all")}</Link>
        </CardHeader>
        <CardContent className="pt-1">
          {calendarDay && <h3 className="mb-1 text-xs font-semibold text-zinc-600">{weekDay(snap!.today!)}</h3>}
          {departuresOf(snap?.departures ?? [], calendarDay ? t("No departures on this day.") : t("No departures due today."))}
          {calendarDay && (
            <section className="mt-3 border-t border-zinc-200 pt-3" aria-label={`${t("Departures")} · ${weekDay(calendarDay)}`}>
              <div className="mb-1 flex items-center justify-between gap-2">
                <h3 className="text-xs font-semibold text-zinc-600">{weekDay(calendarDay)}</h3>
                <Link to={`/in-house?tab=departures&date=${calendarDay}`} className="text-xs font-medium text-brand-700 hover:underline">{t("View all")}</Link>
              </div>
              {departuresOf((snap?.in_house ?? []).filter((r) => r.check_out_date === calendarDay), t("No departures on this day."))}
            </section>
          )}
        </CardContent>
      </Card>
    ),
    room_board: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Room board")}</CardTitle>
          <Link
            to="/room-board"
            className="ms-3 shrink-0 text-sm font-medium text-brand-700 hover:underline"
          >
            {t("Open full view")}
          </Link>
        </CardHeader>
        <CardContent>
          {/* the hint on its own line, whole: beside the title it was cut (es 132 px at 768, 182 at 1024) and broke
              «Panel de habitaciones» in two lines that fit in one (HR-564c) */}
          <p className="mb-2 hidden text-xs text-zinc-400 sm:block">
            {t("Click a room to change its status or open it")}
          </p>
          <div className="mb-3 flex flex-wrap gap-1 border-b border-zinc-100">
            {["All", ...floors].map((f) => (
              <button
                key={f}
                onClick={() => setFloor(f)}
                className={cn(
                  "relative whitespace-nowrap px-3 py-1.5 text-sm font-medium",
                  floor === f
                    ? "text-brand-700"
                    : "text-zinc-500 hover:text-zinc-700",
                )}
              >
                {f === "All" ? t("All Floors") : ordinalFloor(f, t, lang)}
                {floor === f && (
                  <span className="absolute inset-x-2 -bottom-px h-0.5 rounded-full bg-brand-600" />
                )}
              </button>
            ))}
          </div>
          <div className="space-y-3">
            {shownFloors.map((fl) => (
              <div key={fl} className="flex items-start gap-3">
                <div className="w-16 shrink-0 pt-2 text-xs font-medium text-zinc-500">
                  {ordinalFloor(fl, t, lang)}
                </div>
                {/* wide enough for «Doble Superior» whole; a small phone keeps its two columns */}
                <div className="grid flex-1 grid-cols-[repeat(auto-fill,minmax(clamp(6.25rem,calc(50%-0.25rem),7rem),1fr))] gap-2">
                  {allRooms
                    .filter((r) => floorOf(r) === fl)
                    .map((room) => renderRoom(room))}
                </div>
              </div>
            ))}
          </div>
          <div className="mt-3 flex flex-wrap gap-2 text-xs text-zinc-500">
            <Badge tone="green">{t("Clean")}</Badge>
            <Badge tone="sky">{t("Inspected")}</Badge>
            <Badge tone="amber">{t("Dirty")}</Badge>
            <Badge tone="rose">{t("Out of Order")}</Badge>
            <span className="inline-flex items-center gap-1">
              <BedDouble className="size-3.5" aria-hidden /> {t("occupied")}
            </span>
          </div>
        </CardContent>
      </Card>
    ),
    in_house: (
      <Card>
        <CardHeader>
          <CardTitle>{t("In-house guests")}</CardTitle>
          <Link to="/in-house?tab=in-house" className="text-xs font-medium text-brand-700 hover:underline">
            {t("{n} staying", { n: inhouseN })}
          </Link>
        </CardHeader>
        <CardContent className="pt-1">
          <InHouseTable rows={snap?.in_house ?? []} today={snap?.today} ahead={calendarDay} />
        </CardContent>
      </Card>
    ),
    housekeeping: (
      <Card>
        <CardHeader>
          <CardTitle>{t("Housekeeping")}</CardTitle>
          <span className="text-xs text-zinc-400">
            {t("{pct}% occupied · {occupied} of {total}", {
              pct: occupancyPct,
              occupied: occupied ?? 0,
              total: sellableN,
            })}
          </span>
        </CardHeader>
        <CardContent>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-[repeat(4,auto)] md:grid-cols-2 xl:grid-cols-[repeat(4,auto)]">
            {hkStats.map((s) => {
              const body = (
                <>
                  <span className={cn("size-2 rounded-full", s.dot)} />
                  <span className="text-lg font-semibold tabular-nums">
                    {s.value}
                  </span>
                  <span className="text-xs text-zinc-500">{translate(s.label)}</span>
                </>
              )
              const cls = "flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-2"
              // the board's link only where the property's desk panel shows it
              return pathShown("/housekeeping-board") ? (
                <Link to="/housekeeping-board" key={s.label} className={`${cls} hover:border-brand-300`}>
                  {body}
                </Link>
              ) : (
                <div key={s.label} className={cls}>{body}</div>
              )
            })}
          </div>
        </CardContent>
      </Card>
    ),
    open_tasks: <OpenTasksCard refreshKey={refreshKey} />,
  }
  const activeLayout = fixed ?? layout ?? DEFAULT_TODAY_LAYOUT
  const visible = (ids?: WidgetId[]) => (ids ?? []).filter((id) => !activeLayout.hidden?.includes(id))
  const top = visible(activeLayout.top)
  const left = visible(activeLayout.left)
  const right = visible(activeLayout.right)

  return (
    <div>
      <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-zinc-900">
            {t("Front Desk Overview")}
          </h1>
          <p className="mt-0.5 text-sm text-zinc-500">
            {greeting}. {t("Here's what's happening today.")}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="rounded-lg border border-zinc-200 bg-white px-3 py-1.5 text-sm font-medium tabular-nums text-zinc-600">
            {prettyDate}
          </div>
          {!fixed && (
          <Button
            variant="outline"
            disabled={!layoutInfo}
            onClick={() => setCustomizing(true)}
            title={t("Choose what Today shows")}
          >
            <SlidersHorizontal className="size-4" aria-hidden />
            {t("Customize")}
          </Button>
          )}
        </div>
      </div>

      {error && (
        <div className="mb-4 rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">
          {translate(error)}
        </div>
      )}

      {top.map((id) => (
        <div key={id}>{widgets[id]}</div>
      ))}

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-5">
        {left.length > 0 && (
          <div className={cn("min-w-0 space-y-4", right.length ? "lg:col-span-2" : "lg:col-span-5")}>
            {left.map((id) => (
              <div key={id} className="min-w-0">
                {widgets[id]}
              </div>
            ))}
          </div>
        )}
        {right.length > 0 && (
          <div className={cn("min-w-0 space-y-4", left.length ? "lg:col-span-3" : "lg:col-span-5")}>
            {right.map((id) => (
              <div key={id} className="min-w-0">
                {widgets[id]}
              </div>
            ))}
          </div>
        )}
      </div>
      {customizing && layoutInfo && !fixed && (
        <CustomizeToday
          info={layoutInfo}
          current={layout}
          onClose={() => setCustomizing(false)}
          onSaved={(info) => {
            setLayoutInfo(info)
            setLayout(info.layout)
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          reservation={checkingOut}
          onClose={() => setCheckingOut(null)}
          onDone={() => {
            setCheckingOut(null)
            setPanelKey((k) => k + 1)
            void refresh()
          }}
          onOpenReservation={(name) => setCheckingOut(name)}
        />
      )}
      {roomPanel && !checkingOut && !checkingIn && !moving && (
        <RoomDrawer
          room={roomPanel.room}
          initialTab={roomPanel.tab}
          reloadKey={panelKey}
          onClose={() => setRoomPanel(null)}
          onChanged={() => void refresh()}
          onCheckOut={setCheckingOut}
          onCheckIn={setCheckingIn}
          onMove={(res, number) => setMoving({ res, number })}
        />
      )}
      {moving && (
        <RoomChangeDialog
          reservation={moving.res}
          currentRoomNumber={moving.number}
          onClose={() => setMoving(null)}
          onMoved={() => {
            setMoving(null)
            setPanelKey((k) => k + 1)
            void refresh()
          }}
        />
      )}
      {checkingIn && (
        <CheckInDialog
          reservation={checkingIn}
          onClose={() => setCheckingIn(null)}
          onDone={() => {
            setCheckingIn(null)
            setPanelKey((k) => k + 1)
            refresh()
          }}
        />
      )}
      {markingNoShow && (
        <NoShowDialog
          reservation={markingNoShow}
          onClose={() => setMarkingNoShow(null)}
          onDone={() => {
            setMarkingNoShow(null)
            setPanelKey((k) => k + 1)
            refresh()
          }}
        />
      )}
    </div>
  )
}
