import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { photoMissingNotice } from "../lib/groupCheckIn"
import GroupDocumentCountries, { type GroupCheckInOut, type NeedsCountry } from "../components/GroupDocumentCountries"
import { useRealtime } from "../lib/realtime"
import {
  BedDouble,
  CalendarDays,
  Check,
  CircleCheck,
  Clock,
  CreditCard,
  Fingerprint,
  FileText,
  Landmark,
  LogIn,
  LogOut,
  Mail,
  Receipt,
  RotateCcw,
  ShieldCheck,
  Star,
  TriangleAlert,
  User,
  UserX,
} from "lucide-react"

import {
  acceptBookingRequest,
  confirmPendingReservation,
  deleteReservation,
  amendStayConfirmed,
  bookingSummaryRecipient,
  call,
  declineBookingRequest,
  emailBookingSummary,
  idDocumentImage,
  markCardDeclined,
  promoteWaitlist,
  reservationDetail,
  setLateArrival,
  verifyPrecheckin,
  type ReservationDetail as Detail,
} from "../lib/api"
import { IdDocumentField } from "../components/IdDocumentField"
import DocumentImage, { StoredDocument } from "../components/DocumentImage"
import { useDeskScanner } from "../lib/deskScanner"
import { serverError, type Row } from "../lib/resource"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import CancelPanel, { CANCELLABLE } from "../components/CancelPanel"
import NoShowDialog from "../components/NoShowDialog"
import ReinstatePanel from "../components/ReinstatePanel"
import ReverseCheckInPanel from "../components/ReverseCheckInPanel"
import LinkedRecords from "../components/LinkedRecords"
import DepositPanel from "../components/DepositPanel"
import StayShareLines from "../components/GroupMoney"
import SecurityDepositPanel from "../components/SecurityDepositPanel"
import RoomChangeDialog from "../components/RoomChangeDialog"
import CheckOutDialog from "../components/CheckOutDialog"
import CheckInDialog from "../components/CheckInDialog"
import StayInstructions from "../components/StayInstructions"
import OtaMessagesCard from "../components/OtaMessagesCard"
import StayRates from "../components/StayRates"
import HotelLinkPrice from "../components/HotelLinkPrice" // HR-561
import { ThankYouLine } from "../components/ThankYouMail" // 85B
import ChangeGuestDialog from "../components/ChangeGuestDialog"
import PartyDialog from "../components/PartyDialog"
import { useAuth } from "../lib/auth"
import CashMovementDialog from "../components/CashMovementDialog"
import { givenBack, invoiceLive, isCashAdmin, isCashDesk, movementForReservation, type Movement } from "../lib/caja"
import { moneyIn } from "../lib/secondCurrency"
import { ShownMoney, useShowIn, useShownMoney } from "../components/ShownMoney"
import { CardAsks } from "../components/VirtualCardCheck"
import { BesideTitle } from "../components/ui/sheet"
import { t as translate, tn, useUILanguage } from "../lib/i18n"
import { countryName, findCountry, useCountries } from "../lib/countries"
import { listDate, momentParts } from "../lib/localDates"
import { isoDate, LAST_DAY, MOST_NIGHTS, stayTooLong } from "../lib/stay"
import { cn } from "../lib/utils"
import type { OutsideBack, PlatformCollection } from "../lib/api"
import { shownDate, shownStamp } from "../lib/shownDates"

/** Who collects a channel booking and what is left to take or give back (HR-380): the notice under the money. */
/** «Tarifa confirmada / noche». Nights less than one unit apart are the
    total split over the nights, rounded: one price, the one most nights
    have. Further apart they are prices of their own: the range, spaced. */
function nightRateLabel(rates: number[], inr: (n: number) => string): string {
  const lo = Math.min(...rates)
  const hi = Math.max(...rates)
  if (Math.round((hi - lo) * 100) >= 100) return `${inr(lo)} – ${inr(hi)}`
  const nights = new Map<number, number>()
  for (const r of rates) nights.set(r, (nights.get(r) ?? 0) + 1)
  let most = rates[0]
  for (const r of rates) if ((nights.get(r) ?? 0) > (nights.get(most) ?? 0)) most = r
  return inr(most)
}

/** That rate and, when the booking has a voucher, what it takes off it: without it, the nights did not add up to the
    stay's total and nothing said why (89A). */
function confirmedRate(rates: number[], voucher: Detail["voucher"], inr: (n: number) => string): string {
  const rate = nightRateLabel(rates, inr)
  if (!voucher) return rate
  if (voucher.percent === null)
    return translate("{rate} less {amount} of voucher {code} on the whole stay", { rate, amount: inr(voucher.amount), code: voucher.code })
  return translate("{rate} less {percent}% of {code} = {net}", {
    rate, percent: String(voucher.percent), code: voucher.code, net: nightRateLabel(rates.map((r) => r * (1 - voucher.share)), inr) })
}

/* HR-553b (D-HR-170): the virtual card was charged and the guest's own money paid outside Kamra's bills (Caja Mayor)
   goes back to them. Nothing gives it back by itself: it is said here until the desk records it was given back. */
export function OutsideBackNotice({ back, left, card, onChanged }: {
  back: OutsideBack; left?: boolean; /** the channel whose virtual card it goes back to */ card?: string; onChanged: () => void }) {
  const { roles } = useAuth()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const mark = async () => {
    if (!back.movement || !window.confirm(card
      ? translate("Mark that {amount} was given back to the virtual card?", { amount: back.text })
      : translate("Mark that {amount} was given back to the guest?", { amount: back.text })))
      return
    setBusy(true)
    setError(null)
    try {
      await givenBack(back.movement)
      onChanged()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="mt-3 flex items-start gap-2.5 rounded-lg border border-sky-200 bg-sky-50 px-3 py-2.5 text-sky-900"
      data-testid="outside-back">
      <RotateCcw className="mt-0.5 size-4 shrink-0" aria-hidden />
      <div>
        <p className="text-sm font-semibold">{card
          ? translate("To give back to the virtual card: {amount}", { amount: back.text })
          : translate("To give back to the guest: {amount}", { amount: back.text })}</p>
        <p className="mt-0.5 text-xs text-sky-800">
          {card
            ? translate(
                "{amount} of what the virtual card paid in {by} is more than its part of this stay: it goes back to the virtual card of {channel}, not to the guest. It is not given back automatically.",
                { amount: back.text, by: back.by ?? "", channel: card })
            : left // of a stay cancelled, or that did not come: what is left there beyond what the hotel keeps
            ? translate("{amount} more than this stay costs was paid in {by}. It is not given back automatically.",
                { amount: back.text, by: back.by ?? "" })
            : translate("Paid in {by}. The virtual card is charged already: it is not given back automatically.",
                { by: back.by ?? "" })}
        </p>
        {back.movement && isCashDesk(roles) && (
          <Button variant="outline" className="mt-2 min-h-11" disabled={busy} onClick={() => void mark()}>
            {translate("Given back")}
          </Button>
        )}
        {error && <p role="alert" className="mt-1 text-xs text-rose-700">{error}</p>}
      </div>
    </div>
  )
}

export function CollectionNotice(props: Parameters<typeof MoneyNotice>[0]) {
  const back = props.c.outside_back
  return (
    <>
      <MoneyNotice {...props} />
      {back && <OutsideBackNotice back={back} onChanged={props.onChanged} />}
    </>
  )
}

function MoneyNotice({ c, lang, cancelled, reservation, ended, gone, canBill, onChanged }: {
  c: PlatformCollection
  lang: string
  cancelled: boolean
  reservation: string
  /** a no-show, a late cancel or a stay in house: its virtual card may be said not to have gone through (HR-557, 557b) */
  ended: boolean
  /** checked out, its card may still be said not to have gone through, but the mark is not taken back, what the card owes stays to be claimed (the server refuses it too) */
  gone?: boolean
  canBill: boolean
  onChanged: () => void
}) {
  const inr = useShownMoney()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const channel = c.channel || translate("The OTA")
  const day = (v: string | null) => (v ? momentParts(v, lang)?.date ?? v : "")
  // the channel's free cancellation, while it lasts: a cancel by then gets the money back
  const freeCancel = c.free_cancel_until && c.free_cancel_until >= isoDate(new Date())
    ? translate("If the guest cancels by {date}, it is refunded.", { date: day(c.free_cancel_until) })
    : null
  let tone = "", icon: React.ReactNode = null, title: React.ReactNode = "", line: string | null = null
  let action: React.ReactNode = null
  // «The card did not go through» (D-HR-171): to be claimed from the platform; nothing is charged to the guest, and what
  // they paid with money of their own still goes back once the card is charged or the platform pays (D-HR-170)
  const declare = async (declined: boolean) => {
    if (declined && !window.confirm(translate(
      "Mark that {channel}'s virtual card did not go through? The booking leaves Today, to be claimed from {channel}.", { channel })))
      return
    setBusy(true)
    setError(null)
    try {
      await markCardDeclined(reservation, declined)
      onChanged()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }
  if (c.state === "ota_paid") {
    tone = "border-emerald-200 bg-emerald-50 text-emerald-900"
    icon = <CircleCheck className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = translate("Paid by {channel}", { channel })
    line = translate("The guest paid {channel}; {channel} pays the hotel.", { channel })
  } else if (c.state === "to_collect" && c.collector === "Virtual card" && c.card_declined) {
    tone = "border-rose-200 bg-rose-50 text-rose-900"
    icon = <CreditCard className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = translate("To claim from {channel}: {amount}", { channel, amount: inr(c.due) })
    // what the guest owes of their own is said apart: paid at check-out, never claimed of the platform (HR-557c)
    line = (c.guest_owes ?? 0) > 0
      ? translate("The virtual card did not go through: none of this is charged to the guest. At check-out the guest pays only their own part: {amount}.",
        { amount: inr(c.guest_owes ?? 0) })
      : translate("Its virtual card did not go through: nothing is charged to the guest.")
    // what they paid for a person who does not come goes back now, and is told as loud as the claim
    const now = c.refund_now ?? 0
    if (now > 0)
      title = <>{title} · <span className="whitespace-nowrap">{translate("To refund: {amount} to the guest", { amount: inr(now) })}</span></>
    const after = Math.round(((c.guest_refund ?? 0) - now) * 100) / 100
    if (after > 0)
      line += " " + translate("Once the card is charged or {channel} pays, {amount} goes back to the guest.",
        { channel, amount: inr(after) })
    line += " " + translate("If the card goes through or {channel} pays, record it as usual.", { channel })
    if (c.card_declined.by)
      line += " " + translate("Marked by {name}, {date}.", { name: c.card_declined.by, date: shownStamp(c.card_declined.on) })
    if (canBill && !gone)
      action = (
        <Button variant="outline" className="mt-2 min-h-11" disabled={busy} onClick={() => void declare(false)}>
          {translate("Undo")}
        </Button>
      )
  } else if (c.state === "to_collect" && c.collector === "Virtual card") {
    tone = "border-amber-200 bg-amber-50 text-amber-900"
    icon = <Clock className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = translate("To collect: {channel}'s virtual card, from {date}", { channel, date: day(c.charge_from) })
    line = translate("The guest paid {channel}. Charge the virtual card, not the guest.", { channel })
    if ((c.card_fee ?? 0) > 0)
      line += " " + translate("The card brings {amount}: {channel} already kept its commission ({fee}).",
        { amount: inr(c.card_holds ?? 0), channel, fee: inr(c.card_fee ?? 0) })
    // what the guest paid by their own card goes back once the card is charged (L59-1)
    if ((c.guest_refund ?? 0) > 0)
      line += " " + translate("Charge {card} to it; then {amount} goes back to the guest.",
        { card: inr(c.due), amount: inr(c.guest_refund ?? 0) })
    // and what the guest owes of their own, apart from the card's part, as the check-out splits it (68-K1)
    else if ((c.guest_owes ?? 0) > 0)
      line += " " + translate("Charge {card} to it; the guest pays only their own part: {amount}.",
        { card: inr(c.due), amount: inr(c.guest_owes ?? 0) })
    if ((ended || gone) && canBill)
      action = (
        <Button variant="outline" className="mt-2 min-h-11" disabled={busy} onClick={() => void declare(true)}
          data-testid="card-declined">
          {translate("The card did not go through")}
        </Button>
      )
  } else if (c.state === "to_collect") {
    tone = "border-amber-200 bg-amber-50 text-amber-900"
    icon = <Clock className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = translate("To collect: the hotel collects it")
    const kept = c.collector === "Hotel" && (c.card_fee ?? 0) > 0
      ? translate("The guest already paid {fee} to {channel}: {amount} is collected at the hotel.",
        { fee: inr(c.card_fee ?? 0), channel, amount: inr(c.due) })
      : null
    line = [translate("Collect it now."), kept, freeCancel].filter(Boolean).join(" ")
  } else if (c.state === "collected") {
    tone = "border-emerald-200 bg-emerald-50 text-emerald-900"
    icon = <CircleCheck className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = translate("Collected by the hotel")
    line = freeCancel
  } else if (c.state === "refund_due") {
    tone = "border-sky-200 bg-sky-50 text-sky-900"
    icon = <RotateCcw className="mt-0.5 size-4 shrink-0" aria-hidden />
    title = c.refund_parts?.card
      ? <>
          {translate("To refund")}: {translate("{amount} to {channel}'s card", { amount: inr(c.refund_parts.card), channel })} ·{" "}
          <span className="whitespace-nowrap">{translate("{amount} to the guest", { amount: inr(c.refund_parts.guest) })}</span>
        </>
      : c.collector === "Virtual card" && !c.refund_parts
      ? translate("To refund: {amount} to {channel}", { amount: inr(c.refund), channel })
      : translate("To refund: {amount} to the guest", { amount: inr(c.refund) })
    line = cancelled
      ? translate("Cancelled with credit. Refund it from the folio, by the same means it was charged.")
      : translate("The stay costs less than was charged. Refund it from the folio, by the same means it was charged.")
  } else {
    return null
  }
  const lineTone = tone.includes("emerald") ? "text-emerald-800" : tone.includes("amber") ? "text-amber-800"
    : tone.includes("rose") ? "text-rose-800" : "text-sky-800"
  return (
    <div className={"mt-3 flex items-start gap-2.5 rounded-lg border px-3 py-2.5 " + tone}>
      {icon}
      <div>
        <p className="text-sm font-semibold">{title}</p>
        {line && <p className={"mt-0.5 text-xs " + lineTone}>{line}</p>}
        {action}
        {error && <p role="alert" className="mt-1 text-xs text-rose-700">{error}</p>}
      </div>
    </div>
  )
}

const STATUS_TONE: Record<string, string> = {
  Waitlist: "bg-amber-100 text-amber-800",
  Confirmed: "bg-sky-100 text-sky-800",
  "Checked In": "bg-emerald-100 text-emerald-800",
  "Checked Out": "bg-zinc-200 text-zinc-700",
  Cancelled: "bg-rose-100 text-rose-800",
  "No Show": "bg-amber-100 text-amber-800",
}

function Card(props: {
  icon: React.ReactNode
  title: string
  action?: React.ReactNode
  children: React.ReactNode
}) {
  useUILanguage()
  return (
    <div className="rounded-xl border border-zinc-200 bg-white p-4">
      {/* on a phone the actions go under the title when they don't fit beside it, instead of breaking in two */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <div className="flex items-center gap-2 text-sm font-semibold text-zinc-700">
          <span className="text-zinc-400">{props.icon}</span>
          {translate(props.title)}
        </div>
        {props.action}
      </div>
      {props.children}
    </div>
  )
}

function Field(props: { label: string; value: React.ReactNode }) {
  useUILanguage()
  return (
    <div>
      <dt className="text-xs text-zinc-400">{translate(props.label)}</dt>
      <dd className="mt-0.5 text-sm text-zinc-800">{props.value || "-"}</dd>
    </div>
  )
}

/* The guest's ID for this stay: the photo, and whether a human has checked it
   against the person. The image is fetched through a role-gated endpoint, not
   linked by its /private/files/ URL - Frappe authorises that URL through the
   Reservation's doctype permissions, which this site's Custom DocPerm rows
   deny to Front Desk. Linking it would show the GM a photo and the desk a
   broken image. */
function IdentityCard({ d, reload }: { d: Detail; reload: () => void }) {
  useUILanguage()
  const [img, setImg] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  const docs = d.documents ?? []
  // the ID handed in for this stay is the one in large; the rest go under it
  const own = docs.find((x) => !x.row && !x.guest)
  const others = docs.filter((x) => x !== own)

  useEffect(() => {
    if (!d.id_document) { setImg(null); return }
    let live = true
    idDocumentImage(d.name).then((r) => { if (live) setImg(r.data) }).catch(() => { if (live) setImg(null) })
    return () => { live = false }
  }, [d.id_document, d.name, own?.file]) // the same address can hold another picture

  const verify = async () => {
    setBusy(true)
    setErr(null)
    try {
      await verifyPrecheckin(d.name)
      reload()
    } catch (e) {
      setErr(e instanceof Error ? translate(e.message) : String(e))
    } finally {
      setBusy(false)
    }
  }

  const open = d.status === "Confirmed" || d.status === "Checked In"
  // with the scanner at hand, one already on file can be scanned again
  const scanner = useDeskScanner()
  const again = scanner.available && !!d.id_document
  // the same link, for the same people and stays, as on Today; the server only
  // sends the token to who may send it
  const canCopyLink = d.status === "Confirmed" && d.precheckin_status !== "Submitted" && !!d.precheckin_token

  return (
    <Card
      icon={<Fingerprint className="size-4" />}
      title={translate("Identity")}
      action={
        d.warnings.id_unverified ? (
          <Button variant="outline" disabled={busy} onClick={verify}>
            <ShieldCheck className="size-4" />{translate(" Verify identity")}</Button>
        ) : d.precheckin_verified_by ? (
          <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-700">
            <ShieldCheck className="size-3.5" />{translate("Verified by ")}{d.precheckin_verified_by.split("@")[0]}
          </span>
        ) : undefined
      }
    >
      {/* half the card is narrower than the status and its link: with the link, a row each */}
      <dl className={cn("mb-3 grid gap-3", canCopyLink ? "grid-cols-1" : "grid-cols-2")}>
        <Field
          label={translate("Pre-check-in")}
          value={
            <span className="flex flex-wrap gap-x-2">
              <span>{(d.precheckin_status && translate(d.precheckin_status)) || "-"}</span>
              {canCopyLink && (
                <button
                  type="button"
                  className="whitespace-nowrap font-medium text-brand-700 hover:underline"
                  onClick={() => {
                    navigator.clipboard
                      .writeText(`${window.location.origin}/checkin/${d.precheckin_token}`)
                      .then(() => {
                        setCopied(true)
                        setTimeout(() => setCopied(false), 2500)
                      })
                      .catch(() => {})
                  }}
                  title={
                    d.booker?.contact_preference === "Booker" && d.booker.name
                      ? translate("Copy the self check-in link - send to the booker, {name}{phone}", {
                          name: d.booker.name,
                          phone: d.booker.phone ? ` (${d.booker.phone})` : "",
                        })
                      : d.booker?.contact_preference === "Both" && d.booker.name
                        ? translate("Copy the self check-in link - send to the guest and the booker ({name})", {
                            name: d.booker.name,
                          })
                        : translate("Copy the self check-in link - send to the guest")
                  }
                >
                  {copied ? translate("Copied") : translate("copy check-in link")}
                </button>
              )}
            </span>
          }
        />
        <Field label={translate("ID captured by")} value={translate(d.id_document_source)} />
      </dl>

      {img ? (
        <DocumentImage src={img} alt={translate("Guest ID document")}
          className="max-h-56 w-auto rounded-lg border border-zinc-200"
          kept={{ kind: "id", person: d.guest?.full_name ?? "", reservation: d.name, file: own?.file }}
          onDeleted={() => { setImg(null); reload() }} />
      ) : d.id_document ? (
        <p className="text-sm text-zinc-400">{translate("Loading the document…")}</p>
      ) : d.id_document_discarded ? (
        <p className="rounded-lg border border-zinc-200 bg-zinc-50 px-3 py-2 text-xs text-zinc-500">{translate("ID document discarded at checkout, per this property's retention policy.")}</p>
      ) : null}
      {open && (again || (!d.id_document && !d.id_document_discarded)) && (
        <div className={cn("space-y-2", img && "mt-2")}>
          {/* A warning, never a gate. The guest is standing here with a
              physical card; check-in works with or without this. */}
          {!again && !img && !others.some((x) => x.kind === "id" && !x.row) && <div className="flex items-start gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-800">
            <TriangleAlert className="mt-px size-3.5 shrink-0" />{translate("No ID document on file - capture it at the counter.")}</div>}
          <IdDocumentField
            method="kamra.api.upload_id_document"
            params={{ reservation: d.name }}
            uploaded={again || !!img}
            onUploaded={(data) => { setImg(data); reload() }}
            label={scanner.desk ? translate("Guest ID") : translate("Photograph the guest's ID")}
            scan={{ nombre: d.guest?.full_name ?? "", tipo: "documento" }}
            preview={false}
          />
        </div>
      )}
      {others.length > 0 && (
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          {others.map((x) => <StoredDocument key={`${x.kind} ${x.row ?? ""}`} reservation={d.name} doc={x} onDeleted={reload} />)}
        </div>
      )}

      {err && (
        <p className="mt-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {translate(err)}
        </p>
      )}
    </Card>
  )
}

function todayLocal() {
  const d = new Date()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, "0")
  const day = String(d.getDate()).padStart(2, "0")
  return `${y}-${m}-${day}`
}

/*  "Send booking details" (HR-473): one email to the guest on the booking with
    its state, dates and money as this drawer shows them now
    (kamra.api.email_booking_summary). Never sent on opening the booking: only
    on a click. Enabled only when the booking can be sent - its state and the
    guest's email (kamra.api.booking_summary_recipient) - with the reason in
    view when not; once sent it says where. `version` re-asks when the state
    or the guest changes. Its note takes a line of its own at the row's end. */
export function SendBookingDetails(props: { reservation: string; version: string }) {
  const [to, setTo] = useState<string | null | undefined>(undefined)
  const [reason, setReason] = useState<string | null>(null)
  const [sentTo, setSentTo] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const sending = useRef(false)
  // a role that cannot bill (a Revenue Manager) gets no button and no call (HR-479)
  const canBill = useAuth().allowed("Folio", "bill", ["Finance", "Front Desk", "Hotel Admin", "Kamra Agent"])

  useEffect(() => {
    if (!canBill) return
    let live = true
    setSentTo(null)
    setError(null)
    bookingSummaryRecipient(props.reservation).then(
      (r) => {
        if (!live) return
        setTo(r.email || null)
        setReason(r.reason || null)
      },
      (e) => {
        if (!live) return
        setTo(null)
        setReason(null)
        setError(serverError(e))
      },
    )
    return () => {
      live = false
    }
  }, [props.reservation, props.version, canBill])

  async function send() {
    if (sending.current) return // a second click while it sends never sends it twice
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      const r = await emailBookingSummary(props.reservation)
      setSentTo(r.sent_to)
    } catch (e) {
      setError(serverError(e))
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  const note = error
    ? translate(error)
    : sentTo
      ? translate("Sent to {email}", { email: sentTo })
      : reason
        ? translate(reason)
        : null
  if (!canBill) return null
  return (
    <>
      <Button
        variant="outline"
        data-testid="send-booking-details"
        disabled={busy || !to}
        title={to ? translate("Send to {email}", { email: to }) : (note ?? undefined)}
        onClick={send}
      >
        {sentTo ? <Check className="size-4" aria-hidden /> : <Mail className="size-4" aria-hidden />}
        {busy ? translate("Sending…") : translate("Send booking details")}
      </Button>
      {note && (
        <p
          role={error ? "alert" : "status"}
          className={
            "order-last basis-full text-xs " + (error ? "text-rose-700" : sentTo ? "text-emerald-700" : "text-zinc-500")
          }
        >
          {note}
        </p>
      )}
    </>
  )
}

/*  Caja Mayor on the booking (HR-487; D-SC-4, D-HR-154): «Movimiento de
    Caja» and «Generar factura» (or «Ver factura» once it has one), for
    everyone with Reservations, whatever the booking's state. The first opens
    the booking's one movement (or starts it); the second goes to its invoice
    or, without a movement yet, to the form that saves and then invoices. The
    admin sees «La factura no coincide» here too. Once the dialog closes after
    a change, `onChanged` reloads the booking: saving a movement can settle its
    folio (a No Show's penalty, say), and the money card must say so. Not while
    it is open: the reload can move these buttons to the other card, and the
    dialog with them. */
export function CashMovementButtons(props: { reservation: string; onChanged?: () => void }) {
  const { roles } = useAuth()
  const desk = isCashDesk(roles)
  const admin = isCashAdmin(roles)
  const [m, setM] = useState<Movement | null | undefined>(undefined)
  const [open, setOpen] = useState<"form" | "invoice" | null>(null)
  const changed = useRef(false)

  useEffect(() => {
    if (!desk) return
    let live = true
    movementForReservation(props.reservation).then(
      (r) => live && setM(r.movement),
      () => live && setM(null), // the form itself says what went wrong
    )
    return () => {
      live = false
    }
  }, [props.reservation, desk])

  if (!desk) return null
  const invoiced = invoiceLive(m?.invoice ?? null)
  return (
    <>
      <Button variant="outline" data-testid="cash-movement" onClick={() => setOpen("form")}>
        <Landmark className="size-4" aria-hidden />{translate("Cash movement")}
      </Button>
      <Button variant="outline" data-testid="cash-invoice" disabled={m === undefined} onClick={() => setOpen("invoice")}>
        <Receipt className="size-4" aria-hidden />{invoiced ? translate("View invoice") : translate("Generate invoice")}
      </Button>
      {m?.invoice_mismatch && (
        <span className="inline-flex items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-xs font-medium text-amber-800">
          <TriangleAlert className="size-3.5" aria-hidden />{translate("The invoice does not match")}
        </span>
      )}
      {open && (
        <CashMovementDialog
          reservation={props.reservation}
          admin={admin}
          intent={open === "invoice" ? "invoice" : undefined}
          onClose={() => {
            setOpen(null)
            if (!changed.current) return
            changed.current = false
            props.onChanged?.()
          }}
          onChanged={(next) => {
            setM(next)
            changed.current = true
          }}
        />
      )}
    </>
  )
}

/** What the server refused, in sight wherever it is said: it scrolls to it if it is not. */
function Refused({ text }: { text: string }) {
  const box = useRef<HTMLParagraphElement>(null)
  useEffect(() => box.current?.scrollIntoView({ block: "nearest" }), [])
  return (
    <p ref={box} role="alert" className="my-2 scroll-my-4 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
      {translate(text)}
    </p>
  )
}

export default function ReservationDetail({
  row,
  reload,
  onClose,
}: {
  row: Row
  reload: () => void
  onClose: () => void
}) {
  const uiLang = useUILanguage()
  const name = String(row.name)
  const [d, setD] = useState<Detail | null>(null)
  // what was refused, and by which button (`at`): said under it, for the page is long and on a phone its top is out of
  // sight. Without one, the page could not be read: said on top
  const [error, setError] = useState<{ at?: string; text: string } | null>(null)
  const [deleteError, setDeleteError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [reinstated, setReinstated] = useState<string[]>([])
  const [reverseKeys, setReverseKeys] = useState<string | null>(null)
  const [changingRoom, setChangingRoom] = useState(false)
  const [changingGuest, setChangingGuest] = useState(false)
  const [changingParty, setChangingParty] = useState(false)
  // the nights have other prices once the party changed: their box reads them again
  const [partySaves, setPartySaves] = useState(0)
  // each total set by hand starts the deposit panel again: the amount it was
  // about to ask for and the link it had sent are no longer valid
  const [totalSaves, setTotalSaves] = useState(0)
  const { allowed, roles } = useAuth()
  // who may charge the virtual card may say it did not go through (HR-557)
  const canBill = allowed("Folio", "bill", ["Finance", "Front Desk", "Hotel Admin", "Kamra Agent"])
  // «Show in»: the second currency is only read; what is typed or charged stays in the hotel's
  const { shown, control: showIn } = useShowIn()
  const inr = moneyIn(shown)
  const [declineReason, setDeclineReason] = useState("")
  // the scan under way is of this guest's document
  const { scanning } = useDeskScanner()
  // the country of the guest's document (or home), in the desk's language
  const kept = d?.residence?.country ?? ""
  const countries = useCountries(!!kept && !uiLang.startsWith("en"))
  const known = findCountry(countries, kept, "en")
  const guestCountry = known ? countryName(known, uiLang) : kept

  const refresh = useCallback(() => {
    reservationDetail(name)
      .then(setD)
      .catch((e) => setError({ text: serverError(e) }))
  }, [name])

  useEffect(() => refresh(), [refresh])

  // A payment through the gateway lands server-side (webhook → folio save →
  // "kamra_changed"); re-fetch this booking when the property changes.
  useRealtime(refresh)

  // While a payment link is out and money is still due, also poll gently
  // (the socket may be down, e.g. behind the dev proxy) and re-check when
  // the tab regains focus - the guest often pays while staff wait.
  const linkPending =
    !!d?.deposit?.link_url && (d?.deposit?.due ?? 0) > 0.009
  useEffect(() => {
    if (!linkPending) return
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") refresh()
    }, 8000)
    const onVis = () => {
      if (document.visibilityState === "visible") refresh()
    }
    document.addEventListener("visibilitychange", onVis)
    return () => {
      clearInterval(timer)
      document.removeEventListener("visibilitychange", onVis)
    }
  }, [linkPending, refresh])

  // stay-date amend - re-seeded only when the stored dates change, so a
  // background refresh never wipes what staff are typing
  const [ci, setCi] = useState("")
  const [co, setCo] = useState("")
  const savedCi = d?.check_in_date
  const savedCo = d?.check_out_date
  useEffect(() => {
    if (savedCi) setCi(savedCi)
    if (savedCo) setCo(savedCo)
  }, [savedCi, savedCo])

  // editable special requests
  const [req, setReq] = useState<string>("")
  const [reqDirty, setReqDirty] = useState(false)
  const savedReq = d ? d.special_requests ?? "" : null
  useEffect(() => {
    if (savedReq !== null) {
      setReq(savedReq)
      setReqDirty(false)
    }
  }, [savedReq])
  const navigate = useNavigate()
  const [checkingOut, setCheckingOut] = useState(false)
  const [checkingIn, setCheckingIn] = useState(false)
  const [markingNoShow, setMarkingNoShow] = useState(false)
  const [groupNotice, setGroupNotice] = useState<string | null>(null)
  const [askCountries, setAskCountries] = useState<{ group: string; rows: NeedsCountry[] } | null>(null)

  function checkInGroup(group: NonNullable<Detail["group"]>) {
    if (!confirm(translate("Check in all {v0} waiting rooms of {v1}? Rooms with no room number get a free room of their type.", {
      v0: String(group.to_check_in), v1: group.group_name,
    }))) return
    act("actions", async () => {
      const out = await call<GroupCheckInOut>("kamra.api.group_check_in", { group_booking: group.name })
      showGroupCheckIn(group.name, out)
    })
  }

  function showGroupCheckIn(group: string, out: GroupCheckInOut) {
    const done = out.results.filter((r) => r.checked_in).length
    const failed = out.results.filter((r) => r.skipped || r.error)
    setGroupNotice([
      translate("{v0} checked in", { v0: String(done) }),
      failed.length
        ? translate("{v0} skipped: {v1}", {
            v0: String(failed.length),
            v1: [...new Set(failed.map((r) => translate(r.skipped ?? r.error ?? "")))].join("; "),
          })
        : "",
    ].filter(Boolean).join(", ") + (out.photo_missing?.length ? `. ${photoMissingNotice(out.photo_missing)}` : ""))
    // the stays left out for the country of the ID document: ask it, then try those again
    setAskCountries(out.needs_document_country?.length ? { group, rows: out.needs_document_country } : null)
  }

  // delete for real (api.delete_reservation): his sentence, with the booking's code
  async function deleteThis() {
    if (!window.confirm(translate("Are you sure you want to delete {code}?", { code: name }))) return
    setBusy(true)
    setDeleteError(null)
    try {
      await deleteReservation(name)
      reload()
      onClose()
    } catch (e) {
      setDeleteError(serverError(e))
      refresh()
    } finally {
      setBusy(false)
    }
  }

  async function act(at: string, fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
      refresh()
      reload()
    } catch (e) {
      setError({ at, text: serverError(e) })
    } finally {
      setBusy(false)
    }
  }

  async function openFolio() {
    setBusy(true)
    setError(null)
    try {
      const folio = await call<string>("kamra.api.open_booking_folio", { reservation: name })
      onClose()
      navigate(`/billing/${encodeURIComponent(folio)}`)
    } catch (e) {
      setError({ at: "folio", text: serverError(e) })
      setBusy(false)
    }
  }

  if (!d)
    return (
      <p className="py-10 text-center text-sm text-zinc-400">
        {translate(error?.text) ?? translate("Loading…")}
      </p>
    )

  const refused = (at: string) => (error?.at === at ? <Refused key={error.text} text={error.text} /> : null)
  const datesChanged = ci !== d.check_in_date || co !== d.check_out_date
  // the sibling of "Cancel this stay…", in its style: only when the server says it can go
  const deleteButton = d.actions.can_delete ? (
    <Button variant="outline" disabled={busy} onClick={deleteThis}>
      {translate("Delete reservation")}
    </Button>
  ) : null
  const money = d.money
  // what the virtual card brought in Caja Mayor beyond its part of the stay (paid_outside_shown, `card_back`)
  const cardBack = Number(money.outside?.card_back ?? 0)
  // and that in the currency the card was charged in, when not the hotel's, as the check-out writes it (review 68d)
  const cardText = money.outside?.card_text
  // the money that keeps an unpaid hold from lapsing, as the job that releases it counts it: on
  // any of its bills, and with the group's bill's (Waiting for payment)
  const heldBy = Number(d.paid_on_bills ?? 0)
  const lang = uiLang
  // the booking's payment card («Pago de la reserva»): on every stay with something to pay, with the same figures. Its
  // forms and links, not on one the platform collected, nor on one that takes no advance and has none (89A)
  const takesHere = (d.deposit?.can_take || (d.deposit?.paid ?? 0) > 0) && d.collection?.state !== "ota_paid"
  const payDeposit = d.deposit && (takesHere || (d.deposit.guest_pays?.total ?? 0) > 0) ? d.deposit : null
  // the cash buttons always go on that card: where it has nothing to show, the card carries them alone
  const cashDesk = isCashDesk(roles)

  return (
    <ShownMoney.Provider value={shown}>
    <BesideTitle>{showIn}</BesideTitle>
    <div className="space-y-4">
            <LinkedRecords doctype="Reservation" name={String(row.name)} refresh={d} />
      {/* status + provenance */}
      <div className="flex flex-wrap items-center gap-2">
        <span
          className={
            "rounded-full px-2.5 py-1 text-xs font-semibold " +
            (STATUS_TONE[d.status] ?? "bg-zinc-100 text-zinc-700")
          }
        >
          {translate(d.status)}
        </span>
        {d.booking_type && d.booking_type !== "Individual" && (
          <Badge>{translate(d.booking_type)}</Badge>
        )}
        {d.source && <Badge>{translate(d.source)}</Badge>}
        {d.channel && <Badge>{translate(d.channel)}</Badge>}
        {d.guest?.vip === 1 && (
          <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800">
            <Star className="size-3" /> VIP
          </span>
        )}
        {d.guest?.blacklisted === 1 && <Badge tone="rose">{translate("Blacklisted")}</Badge>}
      </div>

      {error && !error.at && <Refused text={error.text} />}

      {/* money - the question everyone asks first */}
      <Card
        icon={<CreditCard className="size-4" />}
        title={translate("Billing")}
        action={
          d.folio_name ? (
            <Link
              to={`/billing/${encodeURIComponent(d.folio_name)}`}
              onClick={onClose}
              className="text-xs font-medium text-brand-700 hover:underline"
            >{translate("Open folio →")}</Link>
          ) : d.status === "Confirmed" && canBill ? (
            // before check-in, to put an extra on it
            <button
              type="button"
              disabled={busy}
              onClick={() => void openFolio()}
              className="text-xs font-medium text-brand-700 hover:underline disabled:opacity-50"
            >{translate("Open folio")}</button>
          ) : undefined
        }
      >
        {refused("folio")}
        <div className="grid grid-cols-3 gap-3">
          <div>
            <div className="text-xs text-zinc-400">{translate("Total")}</div>
            <div className="text-lg font-semibold text-zinc-900">
              {money.unknown ? "—" : inr(money.total)}
            </div>
          </div>
          <div>
            <div className="text-xs text-zinc-400">{translate("Paid")}</div>
            <div className="text-lg font-semibold text-emerald-700">
              {money.unknown ? "—" : inr(money.paid)}
            </div>
          </div>
          <div>
            <div className="text-xs text-zinc-400">{translate("Balance due")}</div>
            <div
              className={
                "text-lg font-semibold " +
                (money.due > 0 ? "text-rose-600" : "text-zinc-400")
              }
            >
              {money.unknown ? "—" : inr(money.due)}
            </div>
          </div>
        </div>
        {money.unknown && (
          <p className="mt-2 text-sm text-amber-800">
            {translate("The bill of this booking is being updated: try again in a minute.")}
          </p>
        )}
        <StayShareLines m={money} />
        {/* whose a card payment was is asked first, not the virtual card again (D-HR-169) */}
        {d.collection?.ask?.length
          ? <CardAsks asks={d.collection.ask} channel={d.collection.channel || translate("The OTA")} money={inr}
              day={(v) => (v ? momentParts(v, lang)?.date ?? v : "")} onAnswered={refresh} />
          : d.collection && <CollectionNotice c={d.collection} lang={lang} cancelled={d.status === "Cancelled"}
              reservation={d.name} ended={d.status === "Cancelled" || d.status === "No Show" || d.status === "Checked In"}
              gone={d.status === "Checked Out"} canBill={canBill}
              onChanged={refresh} />}
        {money.outside?.card_movement && (
          <OutsideBackNotice card={d.collection?.channel || d.channel || translate("The OTA")} onChanged={refresh} back={{
            amount: cardBack, text: cardText || inr(cardBack), by: money.outside.by, movement: money.outside.card_movement }} />
        )}
        {money.outside?.over?.movement && (
          <OutsideBackNotice left onChanged={refresh} back={{
            amount: money.outside.over.amount, text: money.outside.over.text || inr(money.outside.over.amount),
            by: money.outside.over.by ?? money.outside.by, movement: money.outside.over.movement }} />
        )}
        {Number(money.refund_due ?? 0) > 0 && (
          <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">{translate("Refund due: ")}<span className="font-semibold">{inr(money.refund_due ?? 0)}</span>{" "}{translate("- the advance taken at booking, with no folio or fee against it.")}</div>
        )}
        {/* a room someone else pays: the line above says who, not "no payment yet" */}
        {(d.status === "Waitlist" || !(Number(money.covered ?? 0) > 0)) && (
        <p className="mt-2 text-xs text-zinc-400">
          {d.collection?.state === "ota_paid"
            ? translate("The room is not charged to the guest; extras are. At check-in, Kamra records {channel}'s payment on the folio.", {
                channel: d.collection.channel || translate("The OTA"),
              })
            : d.status === "Waitlist"
            ? translate("On the waitlist: nothing is charged until a room is free and the booking is confirmed.")
            : money.outside
            ? [(money.outside.written || Number(money.outside.amount) > 0) &&
                // its amount, as written on it (68N: what it settles now said 156,67 or 220 of a movement of 200)
                translate("Paid in {by}: {amount}.", { by: money.outside.by ?? "", amount: money.outside.written || inr(money.outside.amount) }),
                // and what it settles beyond that amount, said apart with what it is (68N)
                Number(money.outside.beyond?.amount ?? 0) > 0 && (money.outside.beyond?.card
                  ? translate("As it is the virtual card, it also covers {amount}: what the platform sold, with the guest's tax.", { amount: inr(money.outside.beyond?.amount ?? 0) })
                  : translate("It also covers {amount}: a Caja Mayor movement settles the whole stay.", { amount: inr(money.outside.beyond?.amount ?? 0) })),
                // what is left there beyond what the stay owes, as the check-out says it (68J-K)
                money.outside.over && !money.outside.over.movement && translate(
                  "{amount} more than this stay costs was paid in {by}. It is not given back automatically.",
                  { amount: inr(money.outside.over.amount), by: money.outside.over.by ?? money.outside.by ?? "" }),
                // what the virtual card brought there beyond its part goes back to it, as the check-out says (68-K1)
                cardBack > 0 && !money.outside.card_movement && translate(
                  "{amount} of what the virtual card paid in {by} is more than its part of this stay: it goes back to the virtual card of {channel}, not to the guest. It is not given back automatically.",
                  { amount: cardText || inr(cardBack), by: money.outside.by ?? "", channel: d.collection?.channel || translate("The OTA") }),
              ].filter(Boolean).join(" ")
            : money.source === "folio"
            ? d.status === "Checked In"
              ? translate("As the guest folio will stand at check-out, every night included.")
              : translate("Live from the guest folio.")
            : money.source === "none"
              ? translate("The booking ended without a stay - nothing is owed.")
              : money.has_folio
                ? translate("Booking total; deposits sit on the guest folio and count at check-in.")
                : money.paid > 0
                  ? translate("Advance taken at booking; the rest is due at check-in.")
                  : translate("No payment yet - take a deposit below to secure the booking.")}
        </p>
        )}
      </Card>

      {payDeposit && (
        <DepositPanel
          key={totalSaves}
          reservation={d.name}
          deposit={payDeposit}
          guestPhone={d.guest?.phone}
          virtualCard={d.collection?.collector === "Virtual card" ? d.collection.channel || translate("The OTA") : null}
          settled={["Checked Out", "Cancelled", "No Show"].includes(d.status) && payDeposit.paid > 0 && Number(money.due ?? 0) <= 0
            && !(Number(money.group_owes ?? 0) > 0) && !money.covered_by?.reservation}
          figuresOnly={!takesHere}
          paymentReceipt
          actions={cashDesk ? <CashMovementButtons reservation={name} onChanged={() => { refresh(); reload() }} /> : undefined}
          onChanged={() => {
            refresh()
            reload()
          }}
        />
      )}

      {!payDeposit && cashDesk && (
        <div className="rounded-xl border border-zinc-200 bg-white p-4">
          <h3 className="text-sm font-semibold text-zinc-800">{translate("Deposit")}</h3>
          <div className="mt-3 flex flex-wrap gap-2">
            <CashMovementButtons reservation={name} onChanged={() => { refresh(); reload() }} />
          </div>
        </div>
      )}

      {d.security_deposit && (
        <SecurityDepositPanel
          reservation={d.name}
          deposit={d.security_deposit}
          canStart={["Confirmed", "Checked In"].includes(d.status)}
          onChanged={() => {
            refresh()
            reload()
          }}
        />
      )}

      <div className="grid gap-4 sm:grid-cols-2">
        {/* stay + dates (editable) */}
        <Card icon={<CalendarDays className="size-4" />} title={translate("Stay")}>
          <div className="grid grid-cols-2 gap-3">
            <label className="block">
              <span className="text-xs text-zinc-400">{translate("Check-in")}</span>
              <input
                type="date"
                value={ci}
                min={
                  // keep existing past check-in visible for in-house stays,
                  // but do not allow amending into an earlier past date
                  d.check_in_date && d.check_in_date < todayLocal()
                    ? d.check_in_date
                    : todayLocal()
                }
                max={LAST_DAY}
                disabled={!d.actions.can_amend}
                onChange={(e) => setCi(e.target.value)}
                className="mt-0.5 w-full rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm disabled:bg-zinc-50 disabled:text-zinc-400"
              />
            </label>
            <label className="block">
              <span className="text-xs text-zinc-400">{translate("Check-out")}</span>
              <input
                type="date"
                value={co}
                max={LAST_DAY}
                disabled={!d.actions.can_amend}
                onChange={(e) => setCo(e.target.value)}
                className="mt-0.5 w-full rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm disabled:bg-zinc-50 disabled:text-zinc-400"
              />
            </label>
          </div>
          {stayTooLong(ci, co) && (
            <p className="mt-1.5 text-xs text-rose-600">
              {translate("The stay cannot be longer than {n} nights. Check the dates.", { n: MOST_NIGHTS })}
            </p>
          )}
          {datesChanged && d.actions.can_amend && (
            <Button
              className="mt-3"
              disabled={busy || stayTooLong(ci, co)}
              onClick={() =>
                act("dates", () =>
                  amendStayConfirmed(name, ci, co, (p) =>
                    window.confirm(
                      translate("New dates re-price this stay: {v0} → {v1}", { v0: String(inr(p.current_amount)), v1: String(inr(p.new_amount)) }) +
                        ` (${p.difference >= 0 ? "+" : "−"}${inr(Math.abs(p.difference))}).` +
                        translate(" Confirm the new price with the guest?"),
                    ),
                  ),
                )
              }
            >
              {busy ? translate("Updating…") : translate("Update dates & re-price")}
            </Button>
          )}
          {refused("dates")}
          {d.status === "Confirmed" && (
            <label className="mt-3 flex items-start gap-2 text-sm text-zinc-700">
              <input
                type="checkbox"
                className="mt-0.5"
                checked={Boolean(d.late_arrival)}
                disabled={busy}
                onChange={(e) => act("late", () => setLateArrival(name, e.target.checked))}
              />
              <span>{translate("Late arrival")}<span className="block text-xs text-zinc-400">{translate("The night audit holds this arrival as Due In instead of marking a no-show; the next audit decides.")}</span>
              </span>
            </label>
          )}
          {refused("late")}
          <dl className="mt-3 grid grid-cols-2 gap-3">
            <Field label={translate("Nights")} value={d.nights} />
            <Field
              label={translate("Guests")}
              value={
                <span className="flex flex-wrap items-baseline gap-x-2">
                  <span>
                    {tn(d.adults, "{n} adult", "{n} adults")}
                    {d.children ? ` · ${tn(d.children, "{n} child", "{n} children")}` : ""}
                  </span>
                  {/* before check-in only, by who may price a booking: it moves the total */}
                  {d.status === "Confirmed" && allowed("Reservation", "plan_stays", ["Front Desk", "Revenue Manager", "Hotel Admin"]) && (
                    <button
                      type="button"
                      aria-label={translate("Change guests")}
                      onClick={() => setChangingParty(true)}
                      className="text-xs font-medium text-brand-700 hover:underline"
                    >
                      {translate("Change")}
                    </button>
                  )}
                </span>
              }
            />
            {d.eta && <Field label={translate("ETA")} value={d.eta} />}
            {d.night_rates && d.night_rates.length > 0 && (
              <div className={d.voucher ? "col-span-2" : undefined}>
                <Field
                  label={translate("Confirmed rate / night")}
                  value={confirmedRate(d.night_rates.map((n) => n.rate), d.voucher, inr)}
                />
              </div>
            )}
            {d.precheckin_status && d.precheckin_status !== "Not Started" && (
              <Field label={translate("Pre-check-in")} value={d.precheckin_status && translate(d.precheckin_status)} />
            )}
          </dl>
          <StayRates
            key={partySaves}
            reservation={name}
            onSaved={() => { refresh(); reload() }}
            onTotalSaved={() => { setTotalSaves((n) => n + 1); refresh(); reload() }}
          />
          {d.booked_check_out_date && (
            <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
              {translate("Left early: booked to {date}.", { date: shownDate(d.booked_check_out_date) })}
              {d.early_departure_reason ? ` ${d.early_departure_reason}` : ""}
            </p>
          )}
          {(d.occupants ?? []).length > 0 && (
            <div className="mt-3">
              <span className="text-xs text-zinc-400">{translate("In the room")}</span>
              <ul className="mt-1 space-y-0.5 text-sm">
                {(d.occupants ?? []).map((o, i) => (
                  <li key={i} className="flex flex-wrap justify-between gap-x-2">
                    <span className={o.left_at ? "text-zinc-400 line-through" : ""}>{o.full_name}</span>
                    <span className="text-xs tabular-nums text-zinc-500">
                      {o.arrived_at ? translate("Arrived {time}", { time: shownStamp(o.arrived_at) }) : ""}
                      {o.left_at ? ` · ${translate("Left {time}", { time: shownStamp(o.left_at) })}` : ""}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </Card>

        <IdentityCard key={d.name} d={d} reload={refresh} />

        {/* room */}
        <Card
          icon={<BedDouble className="size-4" />}
          title={translate("Room")}
          action={
            d.status === "Confirmed" || d.status === "Checked In" ? (
              <button
                type="button"
                onClick={() => setChangingRoom(true)}
                className="text-xs font-medium text-brand-700 hover:underline"
              >
                {d.room ? translate("Change room") : translate("Assign room")}
              </button>
            ) : undefined
          }
        >
          <dl className="grid grid-cols-2 gap-3">
            <Field label={translate("Room type")} value={d.room_type_name ?? d.room_type} />
            <Field label={translate("Room")} value={d.room_number ?? d.room ?? translate("Unassigned")} />
            {d.meal_plan && <Field label={translate("Meal plan")} value={d.meal_plan_name || d.meal_plan} />}
            {d.rate_plan && <Field label={translate("Rate plan")} value={d.rate_plan} />}
            <HotelLinkPrice reservation={d.name} />
          </dl>
          {!d.room && d.status === "Confirmed" && (
            <p className="mt-2 text-xs text-amber-600">{translate("No room assigned yet - use Assign room above before check-in.")}</p>
          )}
        </Card>

        {/* guest - connected to the journey */}
        <Card
          icon={<User className="size-4" />}
          title={translate("Guest")}
          action={
            <span className="flex items-center gap-3">
              {/* before check-in only: a different person arrived for the booking */}
              {!["Checked In", "Checked Out", "Cancelled", "No Show"].includes(d.status) &&
                allowed("Reservation", "handle_stays", ["Front Desk", "Hotel Admin"]) && (
                  <button
                    type="button"
                    className="whitespace-nowrap text-xs font-medium text-brand-700 enabled:hover:underline disabled:opacity-50"
                    disabled={scanning}
                    onClick={() => setChangingGuest(true)}
                  >{translate("Change guest")}</button>
                )}
              {d.guest && (
                <Link
                  to={`/guests/${encodeURIComponent(d.guest.name)}`}
                  onClick={onClose}
                  className="whitespace-nowrap text-xs font-medium text-brand-700 hover:underline"
                >{translate("Guest journey →")}</Link>
              )}
            </span>
          }
        >
          {d.guest ? (
            <dl className="grid grid-cols-2 gap-3">
              <Field label={translate("Name")} value={d.guest.full_name} />
              <Field label={translate("Phone")} value={d.guest.phone} />
              {d.guest.email && <Field label={translate("Email")} value={d.guest.email} />}
              <Field
                label={translate("History")}
                value={
                  d.guest.stays > 0
                    ? `${tn(d.guest.stays, "{n} stay", "{n} stays")}${
                        d.guest.last_stay ? ` · ${translate("Last stay")}: ${listDate(d.guest.last_stay, lang)}` : ""
                      }`
                    : translate("First stay")
                }
              />
            </dl>
          ) : (
            <p className="text-sm text-zinc-400">{translate("No linked guest profile.")}</p>
          )}
          {d.status === "Checked Out" && <ThankYouLine reservation={d.name} />}
        </Card>

        {/* booker / company, when someone booked on the guest's behalf */}
        {(d.booker || d.company || d.travel_agent) && (
          <Card icon={<User className="size-4" />} title={translate("Booked by")}>
            <dl className="grid grid-cols-2 gap-3">
              {d.booker && (
                <>
                  <Field label={translate("Booker")} value={d.booker.name} />
                  <Field label={translate("Phone")} value={d.booker.phone} />
                  {d.booker.relation && (
                    <Field label={translate("Relation")} value={d.booker.relation} />
                  )}
                  {d.booker.contact_preference && (
                    <Field
                      label={translate("Send updates to")}
                      value={d.booker.contact_preference}
                    />
                  )}
                </>
              )}
              {d.company && <Field label={translate("Company")} value={d.company} />}
              {d.travel_agent && (
                <Field label={translate("Travel agent")} value={d.travel_agent} />
              )}
            </dl>
          </Card>
        )}
      </div>

      {/* special requests - editable */}
      <Card icon={<FileText className="size-4" />} title={translate("Special requests")}>
        <textarea
          value={req}
          onChange={(e) => {
            setReq(e.target.value)
            setReqDirty(true)
          }}
          placeholder={translate("Late check-in, high floor, allergies…")}
          className="w-full rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
          rows={2}
        />
        {reqDirty && (
          <Button
            variant="outline"
            className="mt-2"
            disabled={busy}
            onClick={() =>
              act("requests", () =>
                call("kamra.api.save_special_requests", {
                  reservation: name, special_requests: req,
                }),
              )
            }
          >{translate("Save note")}</Button>
        )}
        {refused("requests")}
        {Boolean(d.open_requests?.length) && (
          <div className="mt-3 text-sm">
            <p className="text-xs font-semibold text-zinc-500">{translate("Open requests")}</p>
            <ul className="mt-1 list-disc space-y-0.5 pl-5 text-zinc-800">
              {d.open_requests!.map((r) => (
                <li key={r.name}>{r.subject}</li>
              ))}
            </ul>
          </div>
        )}
      </Card>

      {/* where the guest lives, or the country of the guest's ID document
          (residence.basis "document"), where the country taxes by it */}
      {d.residence && (
        <div className="rounded-xl border border-zinc-200 bg-white p-4" data-testid="tax-residence">
          <h3 className="text-sm font-semibold text-zinc-800">
            {d.residence.basis === "document" ? translate("Guest's ID document") : translate("Residence")}
          </h3>
          <p className="mt-1 text-sm text-zinc-700">
            {d.residence.basis === "document"
              ? d.residence.country
                ? translate("Document from {country}", { country: guestCountry })
                : d.residence.declared === "resident"
                  ? translate("Said at booking: document from {country}", { country: d.residence.home_country })
                  : d.residence.declared === "non_resident"
                    ? translate("Said at booking: foreign document")
                    : translate("Not asked yet")
              : d.residence.country
                ? translate("Lives in {country}", { country: guestCountry })
                : d.residence.declared === "resident"
                  ? translate("Said at booking: lives in {country}", { country: d.residence.home_country })
                  : d.residence.declared === "non_resident"
                    ? translate("Said at booking: lives abroad")
                    : translate("Not asked yet")}
          </p>
          {d.residence.missing && (
            <p className="mt-1 text-xs text-amber-800">
              {translate("Check-in asks for it: the tax on the bill depends on it.")}
            </p>
          )}
          {!!d.residence.photo_missing_tax && (
            <p className="mt-2 text-sm font-medium text-amber-800" role="alert" data-testid="id-photo-missing">
              {translate("The photo of the ID document is missing: without it the stay adds {amount} of tax. Upload it and it is not charged.", {
                amount: inr(d.residence.photo_missing_tax),
              })}
            </p>
          )}
          {d.residence.can_declare && (
            <div className="mt-2 flex flex-wrap gap-2">
              {(
                [
                  ["1", d.residence.basis === "document"
                    ? translate("Document from {country}", { country: d.residence.home_country })
                    : translate("Lives in {country}", { country: d.residence.home_country }), "resident"],
                  ["0", d.residence.basis === "document" ? translate("Foreign document") : translate("Lives abroad"),
                    "non_resident"],
                ] as const
              ).map(([value, label, declared]) => (
                <Button
                  key={value}
                  variant={d.residence?.declared === declared ? "primary" : "outline"}
                  disabled={busy}
                  onClick={() =>
                    act("residence", () => call("kamra.api.declare_residence", { reservation: name, tax_resident: value }))
                  }
                >
                  {label}
                </Button>
              ))}
            </div>
          )}
          {refused("residence")}
        </div>
      )}

      {/* per-department instructions (Stay Instruction rows) */}
      <StayInstructions
        reservation={name}
        canAdd={!["Cancelled", "Checked Out", "No Show"].includes(d.status)}
      />

      {/* cancellation record, if any */}
      {d.cancellation && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
          <p className="font-semibold">{translate("Cancelled - ")}{d.cancellation.number}
          </p>
          <p className="mt-0.5">
            {/* the reason is one of the cancel form's choices; the moment, as every date of the desk */}
            {d.cancellation.reason ? translate(d.cancellation.reason) : ""}
            {d.cancellation.fee > 0
              ? translate(" · fee {v0}", { v0: String(inr(d.cancellation.fee)) })
              : translate(" · no fee")}
            {(() => {
              const at = momentParts(d.cancellation.cancelled_on, lang)
              return at ? ` · ${translate("{date} at {time}", at)}` : ""
            })()}
          </p>
          <Link
            to={`/cancelled/${encodeURIComponent(name)}`}
            onClick={onClose}
            className="mt-1 inline-block font-medium text-rose-900 underline"
          >{translate("Cancellation letter")}</Link>
        </div>
      )}

      {d.actions.can_confirm && (
        <div className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
          <p className="font-semibold">{translate("Waiting for payment")}</p>
          <p className="mt-0.5 text-xs">
            {/* what keeps it (reservation_state._keep_paid_hold): in a group, the money on its own bills, not what its main room holds */}
            {heldBy + (d.group_paid ?? 0) > 0
              ? translate("{amount} is already paid, so it is not cancelled on its own. Collect the rest or confirm it.", { amount: inr(heldBy || (d.group_paid ?? 0)) })
              : d.hold_expires_on
              ? translate("If it is not paid or confirmed by {time}, it is cancelled on its own and the room goes back on sale.", { time: shownStamp(d.hold_expires_on) })
              : translate("The guest has not been sent a payment link. Their time to pay starts when you send it; until then the booking is not cancelled on its own.")}
          </p>
          <div className="mt-2">
            <Button disabled={busy} onClick={() => act("confirm", () => confirmPendingReservation(name))}>
              {translate("Confirm without payment")}
            </Button>
          </div>
          {refused("confirm")}
        </div>
      )}

      {d.status === "Requested" && (
        <div className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
          <p className="font-semibold">{translate("Booking request - waiting for your answer")}</p>
          <p className="mt-0.5 text-xs">{d.source === "OTA"
            ? translate("A request holds no room. Accepting checks availability again and takes a room; declining cancels it only here. Kamra does not tell the guest: cancel it on {channel} too, or the guest will come.", { channel: d.channel || translate("The OTA") })
            : translate("A request holds no room. Accepting checks availability again and takes a room; declining cancels it with no fee and tells the guest.")}</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <Button disabled={busy} onClick={() => act("answer", () => acceptBookingRequest(name))}>{translate("Accept")}</Button>
            <input
              value={declineReason}
              onChange={(e) => setDeclineReason(e.target.value)}
              placeholder={translate("Reason for declining")}
              className="min-w-0 flex-1 rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
            />
            <Button
              variant="outline"
              disabled={busy || !declineReason.trim()}
              onClick={() =>
                act("answer", () => declineBookingRequest(name, declineReason.trim()))
              }
            >{translate("Decline")}</Button>
          </div>
          {refused("answer")}
        </div>
      )}

      {/* primary actions */}
      <div className="flex flex-wrap items-center gap-2 border-t border-zinc-200 pt-4">
        {d.status === "Waitlist" && (
          <Button
            disabled={busy}
            onClick={() =>
              act("actions", async () => {
                await promoteWaitlist(name)
              })
            }
          >
            <LogIn className="size-4" />{translate(" Promote to a room")}</Button>
        )}
        {/* Adjacent to the button, never wired into it: can_check_in stays
            `status === "Confirmed" && room`. A stale or missing upload must
            not turn a real guest away at the counter. */}
        {d.actions.can_check_in && d.warnings.id_document_missing && (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-xs font-medium text-amber-800">
            <TriangleAlert className="size-3.5" />{translate(" No ID document on file")}</span>
        )}
        {d.actions.can_check_in && (
          <Button disabled={busy} onClick={() => setCheckingIn(true)}>
            <LogIn className="size-4" />{translate(" Check in")}</Button>
        )}
        {d.group && d.group.to_check_in > 1 && (
          <Button variant="outline" disabled={busy} onClick={() => checkInGroup(d.group!)}>
            <LogIn className="size-4" />
            {translate("Check in whole group ({v0})", { v0: String(d.group.to_check_in) })}
          </Button>
        )}
        {groupNotice && (
          <span className="rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-xs font-medium text-emerald-800">
            {d.group?.group_name}: {groupNotice}
          </span>
        )}
        {d.status === "Checked In" && (d.checkin_backfill?.length ?? 0) > 0 && (
          <Button variant="outline" disabled={busy} onClick={() => setCheckingIn(true)}>
            <TriangleAlert className="size-4 text-amber-600" />
            {translate("Finish check-in")} ({d.checkin_backfill.length})
          </Button>
        )}
        {d.actions.can_no_show && (
          <Button variant="outline" className="text-rose-700" disabled={busy} onClick={() => setMarkingNoShow(true)}>
            <UserX className="size-4" />{translate("Mark no-show")}</Button>
        )}
        {d.actions.can_check_out && d.security_deposit?.blocks_checkout && (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-xs font-medium text-amber-800">
            <ShieldCheck className="size-3.5" />{translate(" Security deposit still held - withhold or refund it")}</span>
        )}
        {d.actions.can_check_out && (
          <Button disabled={busy} onClick={() => setCheckingOut(true)}>
            <LogOut className="size-4" />{translate(" Check out")}</Button>
        )}
        {d.actions.can_reinstate && (
          <ReinstatePanel reservation={name} onDone={(w) => { setReinstated(w); refresh(); reload() }} />
        )}
        {d.actions.can_reverse_check_in && (
          <ReverseCheckInPanel reservation={name} onDone={(k) => { setReverseKeys(k); refresh(); reload() }} />
        )}
        {reverseKeys && (
          <div className="w-full rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
            <p>{translate(reverseKeys)}</p>
          </div>
        )}
        {reinstated.length > 0 && (
          <div className="w-full space-y-1 rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
            {reinstated.map((w) => <p key={w}>{w}</p>)}
          </div>
        )}
        <SendBookingDetails
          reservation={name}
          version={`${d.status}|${d.guest?.name ?? ""}|${d.guest?.email ?? ""}`}
        />
        {/* «Start a conversation» and the guest's conversations on Booking.com /
            Expedia (Channex), when there are any: buttons of this row, not a card */}
        <OtaMessagesCard reservation={name} />
        <Link
          to={`/grc/${encodeURIComponent(name)}`}
          onClick={onClose}
          className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-1.5 text-sm font-medium text-zinc-600 hover:border-brand-600 hover:text-brand-700"
        >
          <FileText className="size-4" />{translate(" Registration card")}</Link>
      </div>
      {refused("actions")}

      {/* cancel flow (self-guards to Confirmed); "Delete reservation" sits
          beside it, or in its place once the booking is cancelled */}
      {d.actions.can_cancel && CANCELLABLE.includes(d.status) ? (
        <CancelPanel
          row={row}
          status={d.status}
          reload={() => {
            refresh()
            reload()
          }}
          beside={deleteButton}
        />
      ) : deleteButton && (
        <div className="border-t border-zinc-200 pt-4">{deleteButton}</div>
      )}
      {deleteError && <p className="text-xs text-rose-600">{translate(deleteError)}</p>}
      {markingNoShow && (
        <NoShowDialog
          reservation={name}
          onClose={() => setMarkingNoShow(false)}
          onDone={() => {
            setMarkingNoShow(false)
            refresh()
            reload()
          }}
        />
      )}
      {askCountries && (
        <GroupDocumentCountries
          group={askCountries.group}
          rows={askCountries.rows}
          onClose={() => setAskCountries(null)}
          onDone={(out) => {
            showGroupCheckIn(askCountries.group, out)
            refresh()
            reload()
          }}
        />
      )}
      {checkingIn && (
        <CheckInDialog
          reservation={name}
          onClose={() => {
            setCheckingIn(false)
            refresh()
          }}
          onDone={() => {
            setCheckingIn(false)
            refresh()
            reload()
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          reservation={name}
          onClose={() => setCheckingOut(false)}
          onDone={() => {
            setCheckingOut(false)
            refresh()
            reload()
          }}
          onOpenReservation={(resName) => {
            setCheckingOut(false)
            onClose()
            navigate("/", { state: { checkout: resName } })
          }}
        />
      )}
      {changingGuest && (
        <ChangeGuestDialog
          reservation={d.name}
          guestName={d.guest?.full_name ?? ""}
          guestPhone={d.guest?.phone}
          onlineCheckIn={["Submitted", "Verified"].includes(d.precheckin_status ?? "")}
          onClose={() => setChangingGuest(false)}
          onDone={() => {
            setChangingGuest(false)
            refresh()
            reload()
          }}
        />
      )}
      {changingParty && (
        <PartyDialog
          reservation={d.name}
          guestName={d.guest?.full_name ?? ""}
          room={d.room_number ?? d.room}
          roomType={d.room_type_name ?? d.room_type}
          nights={d.nights}
          adults={d.adults}
          childCount={d.children ?? 0}
          onClose={() => setChangingParty(false)}
          onDone={() => {
            setChangingParty(false)
            setPartySaves((n) => n + 1)
            setTotalSaves((n) => n + 1)
            refresh()
            reload()
          }}
        />
      )}
      {changingRoom && (
        <RoomChangeDialog
          reservation={d.name}
          currentRoomNumber={d.room_number}
          onClose={() => setChangingRoom(false)}
          onMoved={() => {
            refresh()
            reload()
          }}
        />
      )}
    </div>
    </ShownMoney.Provider>
  )
}
