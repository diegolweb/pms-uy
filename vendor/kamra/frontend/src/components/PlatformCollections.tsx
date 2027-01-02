import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useLocation, useNavigationType } from "react-router-dom"
import { Wallet } from "lucide-react"
import {
  call,
  getCurrentProperty,
  markCardDeclined,
  serverError,
  type PlatformCollectionRow,
  type PlatformCollections as Data,
  type PlatformCollectionState,
} from "../lib/api"
import { reservationPath } from "../lib/routing"
import { Card, CardContent, CardHeader, CardTitle } from "./ui/card"
import { fmtAmount, withCur } from "../lib/money"
import { momentParts } from "../lib/localDates"
import { useT } from "../lib/i18n"
import { useAuth } from "../lib/auth"
import { cn } from "../lib/utils"


// kamra.channel_payments.to_collect: Reservation handle_stays, like the requests inbox
const LIST_ROLES = ["Front Desk", "Hotel Admin", "System Manager", "Administrator", "Kamra Agent"]
const SHOWN = 8

// money owed or owed back, to the cent, as the booking, the folio and check-out say it
const money = (n: number) => withCur(fmtAmount(n || 0))

const PILL: Record<Exclude<PlatformCollectionState, "unknown">, string> = {
  // a refund is owed to someone, not a debt: the information blue
  refund: "bg-sky-50 text-sky-800 ring-sky-200",
  no_show: "bg-rose-50 text-rose-700 ring-rose-200",
  cancelled: "bg-rose-50 text-rose-700 ring-rose-200",
  in_house: "bg-rose-50 text-rose-700 ring-rose-200",
  // the guest left having paid what the virtual card had to: it is still to charge (D-HR-170)
  left: "bg-rose-50 text-rose-700 ring-rose-200",
  arrival: "bg-rose-50 text-rose-700 ring-rose-200",
  now: "bg-amber-50 text-amber-800 ring-amber-200",
  upcoming: "bg-zinc-50 text-zinc-600 ring-zinc-200",
  // whose a card payment was is asked on the booking's page first (D-HR-169)
  ask: "bg-amber-50 text-amber-800 ring-amber-200",
}

/** Where Today was when a booking was opened by its name here, for the browser's Back: this list loads after the
 *  page, and until then there is nothing for the browser to scroll to. Used once. */
let left: { entry: string; row: string; top: number; y: number; all: boolean } | null = null

/** Today: the channel bookings the hotel collects that still owe money, until
 * the guest leaves, and every booking with money to give back (HR-380). The hotel charges
 * as soon as a booking comes in; urgent ones first, then by arrival. */
export default function PlatformCollections({ refreshKey }: { refreshKey?: unknown }) {
  const { t, tn, lang } = useT()
  const { allowed } = useAuth()
  const canSee = allowed("Reservation", "handle_stays", LIST_ROLES)
  const [data, setData] = useState<Data | null>(null)
  const { key: entry } = useLocation()
  const how = useNavigationType()
  const [back] = useState(() => (how === "POP" && left?.entry === entry ? left : null))
  const [all, setAll] = useState(back?.all ?? false)
  const list = useRef<HTMLUListElement>(null)
  // «The card did not go through» (HR-557): whoever may charge the virtual card (Folio bill), as on the page
  const canBill = allowed("Folio", "bill", ["Finance", "Front Desk", "Hotel Admin", "Kamra Agent"])
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<{ name: string; text: string } | null>(null)

  const load = useCallback(async () => {
    try {
      setData(await call<Data>("kamra.channel_payments.to_collect", { property: getCurrentProperty() }))
    } catch {
      setData(null) // a role without the list just doesn't see the card
    }
  }, [])

  useEffect(() => {
    if (!canSee) return
    load()
    const id = setInterval(load, 60_000)
    return () => clearInterval(id)
  }, [load, refreshKey, canSee])

  // back from a booking: its row where it was, or the page's height if it is no longer owed
  const loaded = !!data
  useEffect(() => {
    left = null
    if (!loaded || !back) return
    const put = () => {
      const row = [...(list.current?.children ?? [])].find((li) => (li as HTMLElement).dataset.row === back.row)
      if (row) window.scrollBy(0, row.getBoundingClientRect().top - back.top)
      else window.scrollTo(0, back.y)
    }
    put()
    // what is above fills in after this list: hold the row until it has, or until the desk moves the page
    const grows = new ResizeObserver(put)
    grows.observe(document.body)
    const moves = ["wheel", "touchstart", "pointerdown", "keydown"]
    const stop = () => {
      grows.disconnect()
      clearTimeout(timer)
      moves.forEach((m) => window.removeEventListener(m, stop))
    }
    const timer = setTimeout(stop, 4000)
    moves.forEach((m) => window.addEventListener(m, stop, { passive: true }))
    return stop
  }, [loaded, back])

  // a no-show or a late cancel whose virtual card did not go through: it leaves the list, to be claimed from the
  // platform on its page; nothing is charged to the guest (D-HR-171)
  const declined = async (r: PlatformCollectionRow) => {
    const channel = r.channel || t("The OTA")
    if (!window.confirm(t(
      "Mark that {channel}'s virtual card did not go through? The booking leaves Today, to be claimed from {channel}.", { channel })))
      return
    setBusy(r.name)
    setError(null)
    try {
      await markCardDeclined(r.name, true)
      await load()
    } catch (e) {
      setError({ name: r.name, text: serverError(e) })
    } finally {
      setBusy(null)
    }
  }

  if (!data || data.rows.length === 0) return null

  const day = (d: string | null) => (d ? momentParts(d, lang)?.date ?? d : "")
  const pill = (r: PlatformCollectionRow, state: keyof typeof PILL) =>
    ({
      refund: t("To refund"),
      no_show: t("Did not show"),
      cancelled: t("Cancelled late"),
      in_house: t("In house, unpaid"),
      left: t("Checked out"),
      arrival: t("Arrives unpaid"),
      now: t("Charge now"),
      upcoming: t("From {date}", { date: day(r.charge_from) }),
      ask: t("To answer"),
    })[state]
  const detail = (r: PlatformCollectionRow) =>
    r.state === "unknown"
      ? t("Its bill could not be read. Reload the page.")
      : r.state === "ask"
      ? t("card payment: was it the virtual card?")
      : r.state === "refund" && r.outside?.card
      ? t("{amount} of what the virtual card paid in {by} is more than its part of this stay: it goes back to the virtual card of {channel}, not to the guest. It is not given back automatically.",
          { amount: money(r.amount ?? 0), by: r.outside.by ?? "", channel: r.channel ?? t("The OTA") })
      : r.state === "refund" && r.outside?.left // as the booking's page says it
      ? t("{amount} more than this stay costs was paid in {by}. It is not given back automatically.", { amount: money(r.amount ?? 0), by: r.outside.by ?? "" })
      : r.state === "refund" && r.outside
      ? t("paid in {by}: the virtual card is charged already", { by: r.outside.by ?? "" })
      : r.state === "refund"
      ? r.status === "Cancelled" ? t("cancelled with credit") : t("costs less than was charged")
      : r.state === "no_show" || r.state === "cancelled"
        ? t("policy fee")
        : r.collector === "Virtual card"
          ? t("virtual card")
          : r.state === "in_house"
            ? r.group ? t("The group owes {amount}", { amount: money(r.amount ?? 0) }) : t("to collect before check-out")
          : tn(r.nights, "arrives {date} · {n} night", "arrives {date} · {n} nights", { date: day(r.check_in_date) })
  const rows = all ? data.rows : data.rows.slice(0, SHOWN)
  const more = data.rows.length - SHOWN

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("To collect and to refund")}</CardTitle>
        <Wallet className="size-4 text-zinc-400" aria-hidden />
      </CardHeader>
      <CardContent className="pt-1">
        {data.count > 0 && (
          <p className="text-xs text-zinc-500">
            {t("{n} to collect: {amount}. The hotel collects them.", { n: data.count, amount: money(data.total) })}
          </p>
        )}
        {data.refunds.count > 0 && (
          <p className="text-xs text-zinc-500">
            {t("{n} to refund: {amount}.", { n: data.refunds.count, amount: money(data.refunds.total) })}
          </p>
        )}
        <ul ref={list} className="mt-1 divide-y divide-zinc-100">
          {rows.map((r) => {
            const toFolio = (r.state === "refund" || r.state === "no_show" || r.state === "cancelled" || r.state === "in_house" || r.state === "left") && r.folio
            const row = `${r.name} ${r.folio} ${r.state}${r.outside ? " outside" : ""}${r.group ? " group" : ""}`
            return (
              <li key={row} data-row={row} className="py-2.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex min-w-0 items-center gap-2">
                    {/* each booking by its guest's name, a group's too: as from Reservations */}
                    <Link
                      to={reservationPath(r.name)}
                      onClick={(e) => {
                        const li = e.currentTarget.closest("li")
                        if (li && !e.ctrlKey && !e.metaKey && !e.shiftKey)
                          left = { entry, row, top: li.getBoundingClientRect().top, y: window.scrollY, all }
                      }}
                      className="-my-1 truncate rounded py-1 text-sm font-medium text-zinc-900 underline decoration-zinc-400 underline-offset-2 hover:text-brand-700 hover:decoration-brand-700 focus-visible:outline-2 focus-visible:outline-brand-600"
                    >
                      {r.guest_name}
                    </Link>
                    {r.state !== "unknown" && (
                      <span
                        className={cn(
                          "inline-block whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-semibold ring-1 ring-inset",
                          PILL[r.state],
                        )}
                      >
                        {pill(r, r.state)}
                      </span>
                    )}
                  </div>
                  {r.amount != null && (
                    <span className="shrink-0 text-sm font-semibold tabular-nums text-zinc-900">{r.outside?.text ?? money(r.amount)}</span>
                  )}
                </div>
                <div className="mt-0.5 flex items-center justify-between gap-3">
                  <span className="min-w-0 text-xs text-zinc-500">
                    {[r.channel, detail(r)].filter(Boolean).join(" · ")}
                  </span>
                  <Link
                    to={toFolio
                      ? `/billing/${encodeURIComponent(r.folio ?? "")}${r.collector === "Virtual card" && r.state !== "refund" ? "?virtual_card=1" : ""}`
                      : reservationPath(r.name)}
                    className="shrink-0 text-xs font-medium text-brand-700 hover:underline"
                  >
                    {r.state === "unknown" || r.state === "ask" || r.outside || r.group ? t("Open reservation") : r.state === "refund" ? t("Refund it") : t("Record payment")}
                  </Link>
                </div>
                {canBill && r.collector === "Virtual card" && (r.state === "no_show" || r.state === "cancelled" || r.state === "in_house" || r.state === "left") && (
                  <div className="mt-0.5 flex justify-end">
                    <button type="button" className="text-xs font-medium text-zinc-600 hover:underline disabled:opacity-50"
                      disabled={busy === r.name} onClick={() => void declined(r)} data-testid="card-declined">
                      {t("The card did not go through")}
                    </button>
                  </div>
                )}
                {error?.name === r.name && <p role="alert" className="mt-0.5 text-xs text-rose-700">{error.text}</p>}
                {r.parts && (
                  <p className="mt-0.5 flex flex-wrap gap-x-1 text-xs tabular-nums text-zinc-700" data-testid="refund-parts">
                    {r.parts.card > 0 && (
                      <span className="whitespace-nowrap">
                        {t("{amount} to {channel}'s card", { amount: money(r.parts.card), channel: r.channel || t("The OTA") })} ·
                      </span>
                    )}
                    <span className="whitespace-nowrap">{t("{amount} to the guest", { amount: money(r.parts.guest) })}</span>
                  </p>
                )}
              </li>
            )
          })}
        </ul>
        {more > 0 && !all && (
          <div className="mt-1 flex items-center justify-between gap-3 border-t border-zinc-100 pt-2.5 text-xs">
            <span className="text-zinc-400">{t("{n} more.", { n: more })}</span>
            <button type="button" className="font-medium text-brand-700 hover:underline" onClick={() => setAll(true)}>
              {t("Show all")}
            </button>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
