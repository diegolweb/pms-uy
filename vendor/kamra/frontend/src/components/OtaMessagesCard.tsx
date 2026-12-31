import { useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { MessageSquarePlus } from "lucide-react"
import { call, getCurrentProperty } from "../lib/api"
import { useAuth } from "../lib/auth"
import { cn } from "../lib/utils"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"
import StartConversationDialog from "./StartConversationDialog"
import { Button } from "./ui/button"

/* The OTA guest messages (Booking.com, Expedia, Airbnb through Channex):
   the buttons on a reservation, and the helpers the inbox screen shares. */

export interface OtaThread {
  thread: string
  provider: string
  platform: string
  reservation: string | null
  guest_name: string
  /** HR-409: an Airbnb inquiry, no booking yet (absent outside the inbox list) */
  inquiry?: boolean
  check_in: string | null
  check_out: string | null
  nights: number | null
  room_type: string | null
  /** an inquiry's guests, as picked on Airbnb; null when unknown or booked */
  adults?: number | null
  children?: number | null
  infants?: number | null
  last_at: string | null
  last_sender: "guest" | "property" | "system" | null
  unanswered: boolean
  no_reply_needed: boolean
  is_closed: boolean
  preview: string
}

const parse = (d: string) => new Date(d.replace(" ", "T"))
const dayStart = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()

/** "hace 20 min", "ayer 22:40", "lun 10:15", "12 nov": a message's time. */
export function whenLabel(d: string | null): string {
  if (!d) return ""
  const at = parse(d)
  if (Number.isNaN(at.getTime())) return ""
  const now = new Date()
  const lang = uiDateLocale(undefined)
  const rtf = new Intl.RelativeTimeFormat(lang, { numeric: "auto", style: "short" })
  const secs = (now.getTime() - at.getTime()) / 1000
  if (secs < 60) return rtf.format(0, "second")
  if (secs < 3600) return rtf.format(-Math.round(secs / 60), "minute")
  const time = at.toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" })
  const days = Math.round((dayStart(now) - dayStart(at)) / 86_400_000)
  if (days <= 0) return secs < 6 * 3600 ? rtf.format(-Math.round(secs / 3600), "hour") : time
  if (days === 1) return `${rtf.format(-1, "day")} ${time}`
  if (days < 7) return `${at.toLocaleDateString(lang, { weekday: "short" })} ${time}`
  return at.toLocaleDateString(lang, { day: "numeric", month: "short" })
}

/** "12 dic" from 2026-12-12. */
export function shortDate(d: string): string {
  const [y, m, day] = d.split("-").map(Number)
  return new Date(y, m - 1, day).toLocaleDateString(uiDateLocale(undefined), {
    day: "numeric",
    month: "short",
  })
}

/** "12 al 15 dic" (the day alone when both fall in the same month). */
export function stayRange(start: string, end: string): string {
  const sameMonth = start.slice(0, 7) === end.slice(0, 7)
  return translate("{start} to {end}", {
    start: sameMonth ? String(Number(start.slice(8, 10))) : shortDate(start),
    end: shortDate(end),
  })
}

export function PlatformPill({ provider, platform }: { provider: string; platform: string }) {
  return (
    <span
      className={cn(
        "mr-1 inline-block rounded-md px-1.5 py-px text-[10px] font-semibold",
        provider === "BookingCom" && "bg-blue-50 text-blue-700",
        provider === "Expedia" && "bg-amber-50 text-amber-800",
        provider === "WhatsApp" && "bg-green-50 text-green-800",
        !["BookingCom", "Expedia", "WhatsApp"].includes(provider) && "bg-rose-50 text-rose-700",
      )}
    >
      {platform}
    </span>
  )
}

export function UnansweredDot() {
  return <span className="mr-1.5 inline-block size-[7px] shrink-0 rounded-full bg-red-600" aria-hidden />
}

interface ReservationThread {
  thread: string
  provider: string
  platform: string
  unanswered: boolean
  last_at: string | null
}

/** On a reservation, in its bottom row of actions (not a card of its own):
    «Start a conversation» (HR-430) for whoever may answer the platform's
    messages or WhatsApp's, then one «Messages from {platform}» per OTA
    conversation it has, if any (only for whoever may answer them), with the
    red dot while it waits for an answer and its state as the button's title. */
export default function OtaMessagesCard({ reservation }: { reservation: string }) {
  useUILanguage()
  const property = getCurrentProperty()
  const { allowed } = useAuth()
  const mayAnswer = allowed("Channel Message Thread", "reply_messages")
  const mayStart = mayAnswer || allowed("WhatsApp Message", "reply_messages")
  const [rows, setRows] = useState<ReservationThread[]>([])
  const [starting, setStarting] = useState(false)

  useEffect(() => {
    if (!mayAnswer) return
    let live = true
    call<ReservationThread[]>("kamra.channel_messages.for_reservation", { property, reservation })
      .then((r) => live && setRows(r ?? []))
      .catch(() => live && setRows([]))
    return () => {
      live = false
    }
  }, [property, reservation, mayAnswer])

  if (!mayStart) return null
  return (
    <>
      <Button
        variant="outline"
        className="whitespace-nowrap"
        onClick={() => setStarting(true)}
        data-testid="start-conversation-open"
      >
        <MessageSquarePlus className="size-4" aria-hidden />
        {translate("Start a conversation")}
      </Button>
      {mayAnswer &&
        rows.map((r) => {
          const heading = translate("Messages from {platform}", { platform: r.platform })
          const state = r.unanswered
            ? translate("Unanswered · the latest, {ago}", { ago: whenLabel(r.last_at) })
            : translate("Answered · the latest, {ago}", { ago: whenLabel(r.last_at) })
          return (
            <Link
              key={r.thread}
              to={`/messages?thread=${encodeURIComponent(r.thread)}`}
              title={state}
              aria-label={`${heading} · ${state}`}
              className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm font-medium text-zinc-800 transition-colors hover:bg-zinc-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-zinc-400"
              data-testid="ota-thread-open"
            >
              {r.unanswered && <UnansweredDot />}
              {heading}
            </Link>
          )
        })}
      <StartConversationDialog reservation={reservation} open={starting} onClose={() => setStarting(false)} />
    </>
  )
}
