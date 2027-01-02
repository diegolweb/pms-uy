import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router-dom"
import { Ban, CalendarRange, Clock, History, ShieldCheck, StickyNote, Undo2 } from "lucide-react"
import {
  approveChange,
  call,
  changeDetail,
  conversationChanges,
  getCurrentProperty,
  serverError,
  undoChange,
  type ChangeDetail,
  type ChangeEvent,
  type ChangeKind,
  type ChangeRow,
  type ChangeState,
  type ChangeStay,
} from "../lib/api"
import { reservationPath } from "../lib/routing"
import { useChangedHere } from "../lib/realtime"
import { useAuth } from "../lib/auth"
import { useCashierAuth } from "../lib/cashierAuth"
import { fmtMoney } from "../lib/money"
import { momentParts } from "../lib/localDates"
import { useT, t as translate } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"

/* The changes the messaging assistant proposes (kamra.assistant_changes), as
   the desk sees them in the conversation, under the AI strip of the inboxes:
   what (arrival time, note, new dates, cancellation), from what to what, the
   money, where it stands, how the guest was verified and its history. The
   desk sends the one the draft carries (AssistantPanel), applies the ones
   with money back or a fee (approve_change: the refund goes through
   refund_folio_payment with its permission and PIN) and undoes an applied
   arrival, note or dates (undo_change). Seeing needs reply_messages; applying
   and undoing, handle_stays (the server checks both again). */

const OPEN: ChangeState[] = ["proposed", "awaiting_holder", "awaiting_payment", "needs_staff"]
/** States a request only reaches once its reply went out. */
const WENT_OUT: ChangeState[] = ["awaiting_holder", "awaiting_payment", "needs_staff", "applied", "failed", "undone"]
/** A closed change stays on the conversation this long. */
const RECENT_DAYS = 7
const MAX_CARDS = 4

function parseEvents(raw: string | null | undefined): ChangeEvent[] {
  try {
    const list = JSON.parse(raw || "[]")
    return Array.isArray(list) ? list : []
  } catch {
    return []
  }
}

/** Whether the desk follows this request in the conversation: the reply that
 *  carried it went out (a link, a confirmation, applied, undone…). A proposal
 *  no reply carried, or a draft discarded, is not shown. */
function sentOut(row: ChangeRow): boolean {
  if (WENT_OUT.includes(row.state)) return true
  return parseEvents(row.events).some((e) => /^(reply sent|link sent)/.test(String(e?.what ?? "")))
}

/** A naive server stamp ("YYYY-MM-DD HH:MM:SS", the property's clock) as a
 *  local Date: good enough for "in the last days". */
function stampDate(value: string): Date {
  const [d, h = "00:00:00"] = value.split(/[ T]/)
  const [y, m, day] = d.split("-").map(Number)
  const [hh, mm] = h.split(":").map(Number)
  return new Date(y, (m || 1) - 1, day || 1, hh || 0, mm || 0)
}

function recent(row: ChangeRow, now = Date.now()): boolean {
  return now - stampDate(row.modified).getTime() < RECENT_DAYS * 86_400_000
}

/** The conversation's changes: `attached` is the one the current draft
 *  carries (sent with it), `cards` the ones that went out - open first, then
 *  the closed ones of the last days. Reloads when `refresh` changes (the
 *  panel's detail, every 15 s and after each action); a card is asked again
 *  (change_detail) only when it changed. */
export function useConversationChanges(
  channel: "ota" | "whatsapp",
  conversation: string,
  draftId: string | null,
  refresh: unknown,
): { cards: ChangeDetail[]; attached: ChangeDetail | null } {
  const { allowed } = useAuth()
  const can = allowed("Assistant Conversation", "reply_messages")
  const property = getCurrentProperty()
  const key = `${channel}|${conversation}`
  const current = useRef(key)
  current.current = key
  const cache = useRef(new Map<string, { modified: string; detail: ChangeDetail }>())
  const [shown, setShown] = useState<{ key: string; cards: ChangeDetail[]; attached: ChangeDetail | null }>({
    key,
    cards: [],
    attached: null,
  })

  const load = useCallback(async () => {
    if (!can || !property || !conversation) return
    const asked = key
    let rows: ChangeRow[]
    try {
      rows = await conversationChanges(property, channel, conversation)
    } catch {
      return // the cards stay as they were: the inbox works without them
    }
    const attachedRow =
      (draftId && rows.find((r) => r.draft_id === draftId && (r.state === "proposed" || r.state === "rejected"))) ||
      null
    const picked = rows
      .filter((r) => r !== attachedRow && sentOut(r) && (OPEN.includes(r.state) || recent(r)))
      .sort((a, b) => Number(OPEN.includes(b.state)) - Number(OPEN.includes(a.state)))
      .slice(0, MAX_CARDS)
    const want = attachedRow ? [attachedRow, ...picked] : picked
    const details = await Promise.all(
      want.map(async (r) => {
        const hit = cache.current.get(r.name)
        if (hit && hit.modified === r.modified) return hit.detail
        try {
          const detail = await changeDetail(r.name)
          cache.current.set(r.name, { modified: r.modified, detail })
          return detail
        } catch {
          return hit?.detail ?? null
        }
      }),
    )
    if (current.current !== asked) return
    const byName = new Map(details.filter((d): d is ChangeDetail => !!d).map((d) => [d.request, d]))
    setShown({
      key: asked,
      attached: attachedRow ? (byName.get(attachedRow.name) ?? null) : null,
      cards: picked.map((r) => byName.get(r.name)).filter((d): d is ChangeDetail => !!d),
    })
  }, [can, property, channel, conversation, key, draftId])

  useEffect(() => {
    void load()
  }, [load, refresh])
  useChangedHere(load)

  // never one conversation's changes on another
  return shown.key === key ? shown : { cards: [], attached: null }
}

const KIND_ICON: Record<ChangeKind, typeof Clock> = {
  arrival: Clock,
  note: StickyNote,
  dates: CalendarRange,
  cancel: Ban,
}

function kindLabel(kind: ChangeKind): string {
  switch (kind) {
    case "arrival":
      return translate("Arrival time")
    case "note":
      return translate("Note on the booking")
    case "dates":
      return translate("New dates")
    case "cancel":
      return translate("Cancellation")
  }
}

function stateLabel(state: ChangeState): string {
  switch (state) {
    case "proposed":
      return translate("Goes with the draft")
    case "awaiting_holder":
      return translate("Waiting for the holder")
    case "awaiting_payment":
      return translate("Waiting for the payment")
    case "needs_staff":
      return translate("For the desk")
    case "applied":
      return translate("Applied")
    case "rejected":
      return translate("Turned down")
    case "expired":
      return translate("Link expired")
    case "failed":
      return translate("Not applied")
    case "undone":
      return translate("Undone")
  }
}

const STATE_TONE: Record<ChangeState, string> = {
  proposed: "bg-brand-50 text-brand-700",
  awaiting_holder: "bg-sky-50 text-sky-800",
  awaiting_payment: "bg-sky-50 text-sky-800",
  needs_staff: "bg-amber-100 text-amber-900",
  applied: "bg-emerald-50 text-emerald-800",
  rejected: "bg-zinc-100 text-zinc-600",
  expired: "bg-zinc-100 text-zinc-600",
  failed: "bg-rose-50 text-rose-700",
  undone: "bg-zinc-100 text-zinc-600",
}

/** Why a change was refused or failed, in the desk's words; an unknown code as it is. */
export function changeCodeLabel(code: string | null | undefined): string {
  switch (code) {
    case "not_linked":
      return translate("the conversation is not tied to one booking")
    case "several_reservations":
      return translate("the guest has more than one booking")
    case "ota":
      return translate("the booking came through a booking site")
    case "not_web":
      return translate("only bookings made on the website")
    case "special_price":
      return translate("the booking has a special price")
    case "inside_window":
      return translate("too close to the arrival")
    case "status":
      return translate("the booking's status does not allow it")
    case "unavailable":
      return translate("no rooms for those dates")
    case "same_dates":
      return translate("they are the same dates")
    case "no_confirmation_email":
      return translate("the booking has no confirmation email")
    case "mode_off":
      return translate("this change is off")
    case "limit":
      return translate("too many links for this booking today")
    case "stale":
      return translate("the booking changed in the meantime")
    case "short_payment":
      return translate("the guest paid less than the difference")
    case "error":
      return translate("an error applying it")
    default:
      return code ?? ""
  }
}

/** How the guest was tied to the booking. */
function verification(change: ChangeDetail): string {
  if (change.link_level >= 2) return translate("The holder confirmed with their link")
  if (change.link_level === 1)
    return change.channel === "whatsapp"
      ? translate("Writes from the booking's phone number")
      : translate("The booking's own conversation on the booking site")
  return translate("Gave a booking reference: the link goes only to the booking's email")
}

/** The history's lines, longest prefix first: what Kamra writes in English,
 *  in the desk's words; the rest of the line (an amount, a code) follows. */
const EVENTS: [string, string][] = [
  ["proposed with a reference", "Proposed with a booking reference"],
  ["proposed", "Proposed by the AI"],
  ["rejected: the desk discarded the draft", "Dropped: the desk discarded the draft"],
  ["rejected: the desk sent the draft without it", "Dropped: the desk sent the draft without it"],
  ["rejected: the draft it was attached to was replaced", "Dropped: the AI wrote another draft"],
  ["refused when sent", "Not sent: it no longer held"],
  ["reply sent", "Reply sent"],
  ["link sent to the holder (email and WhatsApp)", "Link sent to the holder by email and WhatsApp"],
  ["link sent to the holder (email)", "Link sent to the holder by email"],
  ["confirmed by the holder", "Confirmed by the holder"],
  ["the holder says it was not them", "The holder says they did not ask for it"],
  ["price changed before the holder confirmed", "The price changed before the holder confirmed"],
  ["failed at the holder's confirmation", "Could not be applied when the holder confirmed"],
  ["a cancellation with a fee: a person decides", "Cancellation with a fee: the desk decides"],
  ["the total goes down: a person applies it and refunds", "The total goes down: the desk applies it and refunds"],
  ["payment link for", "Payment link for"],
  ["paid", "Paid"],
  ["applied", "Applied"],
  ["refund task", "Refund task"],
  ["refunded", "Refunded"],
  ["failed", "Not applied"],
  ["expired", "Link expired"],
  ["undone", "Undone"],
]

function eventLabel(what: string): string {
  const text = String(what ?? "")
  for (const [prefix, label] of EVENTS) {
    if (!text.startsWith(prefix)) continue
    const rest = text.slice(prefix.length).replace(/^[:\s]+/, "").trim()
    if (!rest) return translate(label)
    const code = changeCodeLabel(rest)
    return `${translate(label)}: ${code}`
  }
  return text
}

function whoLabel(who: string | null | undefined): string {
  switch (who) {
    case "assistant":
      return translate("AI")
    case "holder":
      return translate("Holder")
    case "system":
    case "Guest":
      return "Kamra"
    default:
      return String(who ?? "").split("@")[0]
  }
}

export function ChangeCard({
  change,
  onChanged,
  attached = false,
}: {
  change: ChangeDetail
  onChanged: () => void
  /** the one the current draft carries: what sending it does, no actions */
  attached?: boolean
}) {
  const { t, tn, lang } = useT()
  const { allowed } = useAuth()
  const canStays = allowed("Reservation", "handle_stays")
  const { ensureUnlocked } = useCashierAuth()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [asking, setAsking] = useState<"undo" | "cancel" | null>(null)
  const [waive, setWaive] = useState(false)
  const [canWaive, setCanWaive] = useState(false)

  const { kind, state, preview } = change
  const Icon = KIND_ICON[kind] ?? CalendarRange
  const day = (value: string | null | undefined) => momentParts(value, lang)?.date ?? ""
  const moment = (value: string | null | undefined) => {
    const parts = momentParts(value, lang)
    return parts ? `${parts.date} ${parts.time}` : ""
  }
  const stay = (s: ChangeStay) =>
    `${day(s.check_in)} → ${day(s.check_out)} · ${tn(s.nights, "{n} night", "{n} nights")} · ${fmtMoney(s.total)}`
  const needsStaff = state === "needs_staff" && !attached
  const refund = Math.max(0, Number(change.refund_due) || 0)
  const fee = Math.max(0, Number(preview?.fee) || 0)
  // what the card says goes back: in needs_staff (and after it) the request's
  // refund_due, the very figure "Apply and refund" returns; before, the
  // preview's refund. Never the difference: with nothing paid, nothing goes back
  const back = state === "needs_staff" || refund > 0.005 ? refund : Math.max(0, Number(preview?.refund) || 0)
  const undoable =
    !attached && change.can_undo && state === "applied" && (kind === "arrival" || kind === "note" || kind === "dates")

  // the manager may waive a cancellation's fee (authz.can_waive_fee, as CancelPanel asks it)
  useEffect(() => {
    if (!(needsStaff && kind === "cancel" && canStays && change.reservation)) return
    let live = true
    call<{ can_waive?: boolean }>("kamra.api.cancellation_preview", { reservation: change.reservation })
      .then((p) => live && setCanWaive(!!p?.can_waive))
      .catch(() => undefined)
    return () => {
      live = false
    }
  }, [needsStaff, kind, canStays, change.reservation])

  async function act(fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
      setAsking(null)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
      onChanged()
    }
  }

  // new dates with money back: the refund is the folio's of always - its
  // permission, the cashier PIN (unlocked first) and the supervisor's limits
  const applyDates = () =>
    act(async () => {
      if (refund > 0) await ensureUnlocked()
      await approveChange(change.request)
    })
  const cancelWithFee = () => act(() => approveChange(change.request, waive))
  const undo = () => act(() => undoChange(change.request))

  const difference = Number(preview?.difference) || 0
  const events = change.events ?? []

  return (
    <div className={cn("rounded-xl border bg-white px-3 py-2 text-xs text-zinc-700", needsStaff ? "border-amber-300" : "border-zinc-200")}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <Icon className="size-3.5 shrink-0 text-brand-700" aria-hidden />
        <span className="font-semibold text-zinc-900">{kindLabel(kind)}</span>
        {change.reservation && (
          <Link
            to={reservationPath(change.reservation)}
            className="text-brand-700 hover:underline"
          >
            {change.reservation}
          </Link>
        )}
        <span className={cn("ml-auto whitespace-nowrap rounded-md px-1.5 py-px text-[10px] font-semibold", STATE_TONE[state])}>
          {stateLabel(state)}
        </span>
      </div>

      <div className="mt-1.5 space-y-0.5">
        {kind === "arrival" && (
          <p>
            <span className="text-zinc-500">{t("Arrives at")}</span> {change.payload.eta}
          </p>
        )}
        {kind === "note" && (
          <p className="whitespace-pre-wrap break-words">«{change.payload.text}»</p>
        )}
        {kind === "dates" &&
          (preview?.current && preview.new ? (
            <>
              <p>
                <span className="text-zinc-500">{t("Now")}</span> {stay(preview.current)}
              </p>
              <p>
                <span className="text-zinc-500">{t("New")}</span> {stay(preview.new)}
              </p>
            </>
          ) : (
            <p>
              <span className="text-zinc-500">{t("New")}</span> {day(change.payload.check_in)} →{" "}
              {day(change.payload.check_out)}
            </p>
          ))}
        {kind === "cancel" && preview?.current && (
          <p>
            <span className="text-zinc-500">{t("Now")}</span> {stay(preview.current)}
          </p>
        )}
        {kind === "dates" && preview && (
          <p className="font-medium text-zinc-900">
            {difference > 0.005
              ? t("The holder pays {amount} before the change", { amount: fmtMoney(difference) })
              : difference < -0.005
                ? back > 0.005
                  ? t("{amount} back to the holder", { amount: fmtMoney(back) })
                  : t("Lower total, nothing to refund")
                : t("Same total")}
          </p>
        )}
        {kind === "cancel" && preview && (
          <p className="font-medium text-zinc-900">
            {fee > 0.005 ? t("Cancellation fee {amount}", { amount: fmtMoney(fee) }) : t("No cancellation fee")}
          </p>
        )}
        {kind === "cancel" && preview && back > 0.005 && (
          <p className="font-medium text-zinc-900">{t("{amount} back to the holder", { amount: fmtMoney(back) })}</p>
        )}
        {(state === "awaiting_holder" || state === "awaiting_payment") && change.expires_at && (
          <p className="text-zinc-500">{t("The link expires on {when}", { when: moment(change.expires_at) })}</p>
        )}
        {(state === "failed" || state === "rejected") && change.code && (
          <p className="text-rose-700">{changeCodeLabel(change.code)}</p>
        )}
        {attached && (
          <p className="text-brand-700">
            {kind === "arrival" || kind === "note"
              ? t("Sending the draft applies it to the booking.")
              : t("Sending the draft sends the holder the link to confirm it.")}
          </p>
        )}
      </div>

      <p className="mt-1 flex items-start gap-1 text-zinc-500">
        <ShieldCheck className="mt-px size-3.5 shrink-0" aria-hidden />
        <span>{verification(change)}</span>
      </p>

      {needsStaff &&
        (canStays ? (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {kind === "dates" && (
              <Button className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={applyDates}>
                {refund > 0.005
                  ? t("Apply and refund {amount}", { amount: fmtMoney(refund) })
                  : t("Apply the new dates")}
              </Button>
            )}
            {kind === "cancel" &&
              (asking === "cancel" ? (
                <>
                  {canWaive && fee > 0.005 && (
                    <label className="flex w-full items-center gap-1.5">
                      <input type="checkbox" checked={waive} onChange={(e) => setWaive(e.target.checked)} />
                      {t("Waive the fee")}
                    </label>
                  )}
                  <Button className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={cancelWithFee}>
                    {waive || fee <= 0.005
                      ? t("Yes, cancel at no cost")
                      : t("Yes, cancel with the fee")}
                  </Button>
                  <Button variant="ghost" className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={() => setAsking(null)}>
                    {t("No")}
                  </Button>
                </>
              ) : (
                <Button className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={() => setAsking("cancel")}>
                  {t("Cancel the booking")}
                </Button>
              ))}
          </div>
        ) : (
          <p className="mt-1.5 text-amber-900">{t("Someone who handles stays applies it.")}</p>
        ))}

      {undoable && canStays && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {asking === "undo" ? (
            <>
              <span className="text-zinc-900">{t("Put the booking back as it was?")}</span>
              <Button variant="outline" className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={undo}>
                {t("Yes, undo")}
              </Button>
              <Button variant="ghost" className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={() => setAsking(null)}>
                {t("No")}
              </Button>
            </>
          ) : (
            <Button variant="outline" className="whitespace-nowrap px-2.5 py-1 text-xs" disabled={busy} onClick={() => setAsking("undo")}>
              <Undo2 className="size-3.5" aria-hidden />
              {t("Undo")}
            </Button>
          )}
        </div>
      )}

      {error && <p role="alert" className="mt-1.5 text-rose-600">{translate(error)}</p>}

      {events.length > 0 && (
        <details className="mt-1.5">
          <summary className="flex cursor-pointer items-center gap-1 text-zinc-500">
            <History className="size-3.5 shrink-0" aria-hidden />
            {t("History ({n})", { n: events.length })}
          </summary>
          <ol className="mt-1 space-y-0.5 border-l border-zinc-200 pl-2.5">
            {events.map((e, i) => (
              <li key={i}>
                <span className="tabular-nums text-zinc-500">{moment(e.at)}</span> · {eventLabel(e.what)} ·{" "}
                <span className="text-zinc-500">{whoLabel(e.who)}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </div>
  )
}

/** The conversation's changes the desk follows, newest open first. */
export function ChangeList({ cards, onChanged }: { cards: ChangeDetail[]; onChanged: () => void }) {
  if (!cards.length) return null
  return (
    <div className="max-h-[45vh] space-y-2 overflow-y-auto border-t border-zinc-100 bg-zinc-50/60 p-3">
      {cards.map((c) => (
        <ChangeCard key={c.request} change={c} onChanged={onChanged} />
      ))}
    </div>
  )
}
