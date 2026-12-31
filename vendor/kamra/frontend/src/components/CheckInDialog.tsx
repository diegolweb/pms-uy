import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  BedDouble,
  Check,
  CircleCheck,
  KeyRound,
  Loader2,
  TriangleAlert,
  MessageCircle,
  Printer,
  Star,
  Wifi,
} from "lucide-react"
import { call, earlyArrivalPreview, type EarlyArrivalPreview, type InvoiceCurrency, type PlatformCollection, type StayDocument, type TaxResidence } from "../lib/api"
import { useEscapeLayer, useTouched } from "../lib/escapeLayer"
import { serverError } from "../lib/resource"
import { toFullPath } from "../lib/routing"
import { hotelToday } from "../lib/stay"
import { fmtMoney, sellsAlcohol, useLocale } from "../lib/money"
import { HomeMoneyNote, ShownMoney } from "./ShownMoney"
import { useT, t as translateUI, useUILanguage } from "../lib/i18n"
import { momentParts, stayDates } from "../lib/localDates"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"
import { Badge } from "./ui/badge"
import { Sheet } from "./ui/sheet"
import { IdDocumentField } from "./IdDocumentField"
import { StoredDocument } from "./DocumentImage"
import { deskPointer, useDeskScanner } from "../lib/deskScanner"
import CheckInGuests, { type ShownScan, type GuestOccupant, type GuestsDraft } from "./CheckInGuests"
import CountryInput from "./CountryInput"
import NationalityInput from "./NationalityInput"
import NationalityList from "./NationalityList"
import { findCountry, useCountries } from "../lib/countries"
import { nationalityOf, nationalityOfCode, normalizeNationality } from "../lib/nationalities"
import { shownDate, shownStamp } from "../lib/shownDates"
import type { IdRead } from "./IdScan"
import { SignaturePad } from "./SignaturePad"
import GuestCardDigits, { type GuestCard } from "./GuestCardDigits"
import DepositPanel, { type DepositState } from "./DepositPanel"
import SecurityDepositPanel, { type SecurityDepositState } from "./SecurityDepositPanel"
import RoomChangeDialog from "./RoomChangeDialog"
import StayShareLines, { type StayShares } from "./GroupMoney"
import { RefundSaid } from "./RefundSaid"
import TillCard, { type TillState } from "./TillCard"
import {
  StepFlowFooter,
  StepFlowHeader,
  useStepFlow,
  type FlowStep,
} from "./StepFlow"


/* Guided check-in: one decision per screen, in the property's order
   (Settings > Front desk > Check-in steps). Only the room hard-blocks
   check-in; other "required" steps are soft — Skip / check in anyway and
   finish later. Optional niceties (keys, Wi-Fi, requests) stay off the
   main stepper so the desk can finish in a few taps. */

type StepState = "done" | "skipped" | "todo" | "blocked"

interface Step {
  step_key: string
  step_type: string
  title: string
  instruction: string
  prompt_to_guest: string
  is_blocking: 0 | 1
  relevant: 0 | 1
  state: StepState
  done_by?: string | null
  done_at?: string | null
}

interface Room {
  name: string
  room_number: string
  housekeeping_status: string
}

interface Flow {
  reservation: {
    name: string
    status: string
    guest: string | null
    guest_name: string
    room_type: string
    check_in_date: string
    check_out_date: string
    nights: number
    adults: number
    children: number
    vip: 0 | 1
    source: string
    special_requests: string
  }
  guest: {
    name: string | null
    full_name: string
    phone: string | null
    email: string | null
    nationality: string | null
    gender?: string | null
    date_of_birth?: string | null
    id_type: string | null
    id_number: string | null
    id_on_file: boolean
    /** another stay is on this profile: any other number is another person's */
    shared?: boolean
    /** the photo itself, not only the number: a foreign document needs it */
    id_photo_on_file: boolean
    /** what the profile already holds: warnings for the desk, never a block */
    id_status: "none" | "valid" | "expiring" | "expired"
    id_expiry_date: string | null
    id_used_count: number
    address: string
    has_photo: boolean
    /** nationality is not the property country's own: record the visa / entry doc */
    foreign: boolean
    home_nationality: string[]
    visa_type: string | null
    visa_number: string | null
    visa_expiry_date: string | null
    visa_status: "none" | "valid" | "expiring" | "expired"
    visa_on_file: boolean
    /** false under Verify & Discard — profile uploads of ID/visa photos are refused */
    keeps_id_images: boolean
  }
  /** the pictures already on file, the occupants' too */
  documents?: StayDocument[]
  vocabulary: {
    id_types: string[]
    visa_types: string[]
    visa_section: string
    visa_hint: string
    visa_number_label: string
    visa_photo_label: string
  }
  steps: Step[]
  /** Hard blockers only (room). */
  missing_required: string[]
  /** where the guest lives, where the country taxes by it; "residence" in
   *  missing_required while check-in cannot go on without it */
  residence?: TaxResidence | null
  /** the currency the tax invoice goes out in, where the desk picks it; the
   *  pick goes with kamra.api.check_in */
  invoice_currency?: InvoiceCurrency | null
  /** Soft-required steps still open — warn, allow check-in, backfill later. */
  pending_backfill: { step: string; title: string; tip: string }[]
  rooms: Room[]
  /** booked to arrive after today: check-in moves the arrival to this date */
  early_arrival_to: string | null
  request_presets: { key: string; label: string; priced?: boolean }[]
  ids: {
    ok: boolean
    missing: string[]
    online: boolean
    precheckin_status: string
    precheckin_on: string | null
    occupants: GuestOccupant[]
  }
  billing: StayShares & {
    payer: string
    /** who pays, in words; with a virtual card still to charge, how much of it goes to that card */
    payer_label: string
    source: string
    channel: string | null
    ota_ref: string | null
    pay_at_hotel: 0 | 1
    company: string | null
    company_name: string | null
    billing_rules: { charge_type: string; pay_by: string }[]
    group_booking: string | null
    group_name: string | null
    stay_total: number
    advance_paid: number
    balance_due: number
    /** the part of balance_due charged to the platform's virtual card, not to the guest */
    card_due?: number
    options: string[]
    /** who collects a channel booking (HR-380): the hotel, the platform's virtual card, or the platform */
    collector?: "Hotel" | "Virtual card" | "OTA" | null
    /** the first day the hotel can charge it (YYYY-MM-DD) */
    charge_from?: string | null
    free_cancel_until?: string | null
    /** the booking's page's money notice, when it says something goes back (kamra.channel_payments.collection) */
    collection?: PlatformCollection | null
    /** and what is left in Caja Mayor beyond what the stay costs, as its page says it */
    left_outside?: { amount: number; by: string | null } | null
  }
  room: {
    room: string | null
    room_number: string | null
    housekeeping_status: string | null
    entire_place: string[] | null
    room_type_name: string | null
    assigned_by: string | null
    assigned_at: string | null
  }
  deposit: {
    applies: boolean
    satisfied: boolean
    security: SecurityDepositState
    advance: DepositState
    security_due: number
    advance_due: number
  }
  grc: { signed: boolean; card?: GuestCard | null }
  keys: {
    count: number
    cards: string
    issued_by: string | null
    adapter: string
    adapter_label: string
    manual: boolean
  }
  stay_info: {
    guest_wifi_name: string
    guest_wifi_password: string
    breakfast_hours: string
    emergency_number: string
    guest_info_note: string
    checkout_time: string
    configured: boolean
  }
  room_charges: { allowed: boolean; recommend_block: boolean }
  /** the operator's till: the deposit step takes money */
  till: TillState
  records: Record<string, { state: string; by: string; at: string; note?: string }>
  key_result?: { ok: boolean; manual: boolean; message: string } | null
}

/* Built-in step texts, translated here; a property that rewrote a step's
   wording in its SOP gets its own words instead. */
/** Marks a string for the i18n catalog (scripts/i18n-extract.mjs picks up
 *  translate("...")); the text is translated where it is shown, with t(). */
const translate = (s: string) => s

const BUILT_IN: Record<string, { title: string; instruction: string }> = {
  guest_ids: {
    title: translate("Guest and IDs"),
    instruction:
      translate("Check the guest's name and phone, then the ID for the guest and everyone staying. If they checked in online, review what they sent."),
  },
  billing_check: {
    title: translate("Who pays"),
    instruction:
      translate("Confirm who pays for the room and the extras: the OTA, the guest, the company or the group."),
  },
  assign_room: {
    title: translate("Room"),
    instruction:
      translate("Give a clean, empty room of the booked type, or keep the room already assigned."),
  },
  security_deposit: {
    title: translate("Deposit and advance"),
    instruction:
      translate("Take the security deposit (or waive it with a reason) and any advance the booking still owes."),
  },
  registration_card: {
    title: translate("Registration card"),
    instruction: translate("Show or print the registration card and have the guest sign it."),
  },
  keys: { title: translate("Keys"), instruction: translate("Make the room keys and note how many you gave.") },
  stay_info: {
    title: translate("Wi-Fi and stay info"),
    instruction:
      translate("Tell the guest the Wi-Fi, breakfast and check-out times. Print it or send it on WhatsApp."),
  },
  guest_requests: {
    title: translate("Anything needed?"),
    instruction: translate("Ask if they need anything: an extra bed, a wake-up call, an airport drop."),
  },
  room_charges: {
    title: translate("Charges to the room"),
    instruction:
      translate("Decide if the guest can charge the restaurant, laundry and minibar to the room."),
  },
}

/** Not the property country's own nationality ("Indian" / "IND"); blank is not foreign.
 *  An empty home list (generic pack / no country) never marks anyone foreign.
 *  Both sides are tidied first, so "india" typed at the desk is home, not foreign. */
function isForeign(nationality: string, home: string[]): boolean {
  const n = normalizeNationality(nationality).toLowerCase()
  if (!n || home.length === 0) return false
  return !home.some((h) => normalizeNationality(h).toLowerCase() === n)
}

const PAYER_LABEL: Record<string, string> = {
  "OTA prepaid": translate("OTA has paid the room"),
  "OTA, guest pays here": translate("OTA booking, guest pays here"),
  Guest: translate("Guest pays"),
  Company: translate("Company pays"),
  Group: translate("Group account pays"),
}

/** Kept off the main stepper so check-in stays short (confirm / detail later). */
const EXPRESS_HIDE = new Set(["keys", "stay_info", "guest_requests"])
const HARD_STEP = "assign_room"

const REQUEST_LABEL: Record<string, string> = {
  extra_bed: translate("Extra bed"),
  wake_up_call: translate("Wake-up call"),
  airport_drop: translate("Airport drop"),
  dietary: translate("Dietary needs"),
  special_occasion: translate("Special occasion"),
}

const hkTone: Record<string, string> = {
  Clean: "border-emerald-200 bg-emerald-50 text-emerald-800",
  Inspected: "border-sky-200 bg-sky-50 text-sky-800",
  Dirty: "border-amber-200 bg-amber-50 text-amber-800",
  "Out of Order": "border-rose-200 bg-rose-50 text-rose-700",
}

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-2.5 text-base sm:text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

const who = (u?: string | null) => (u ?? "").split("@")[0]
const when = (d?: string | null) => shownStamp(d)

function Choice(props: {
  selected: boolean
  onClick: () => void
  title: string
  hint?: string
  disabled?: boolean
}) {
  useUILanguage()
  return (
    <button
      type="button"
      disabled={props.disabled}
      onClick={props.onClick}
      aria-pressed={props.selected}
      className={cn(
        "flex w-full items-start gap-3 rounded-xl border p-4 text-start transition",
        "disabled:cursor-not-allowed disabled:opacity-50",
        props.selected
          ? "border-brand-500 bg-brand-50 ring-2 ring-brand-100"
          : "border-zinc-200 bg-white hover:border-brand-300",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border",
          props.selected ? "border-brand-600 bg-brand-600 text-white" : "border-zinc-300",
        )}
      >
        {props.selected && <Check className="size-3.5" />}
      </span>
      <span>
        <span className="block text-base font-semibold text-zinc-900">{translateUI(props.title)}</span>
        {props.hint && <span className="mt-0.5 block text-sm text-zinc-500">{translateUI(props.hint)}</span>}
      </span>
    </button>
  )
}

function Row(props: { label: string; value: React.ReactNode; strong?: boolean }) {
  useUILanguage()
  return (
    <div className="flex items-baseline justify-between gap-3 py-1.5">
      <dt className="text-sm text-zinc-500">{translateUI(props.label)}</dt>
      <dd className={cn("text-end text-sm tabular-nums", props.strong && "font-semibold text-zinc-900")}>
        {props.value}
      </dd>
    </div>
  )
}

/** The fields the desk can edit, as the server has them. */
function serverDrafts(f: Flow) {
  const r = f.residence
  const home = !!r?.country && r.country === r.home_country
  return {
    details: {
      phone: f.guest.phone ?? "",
      email: f.guest.email ?? "",
      nationality: f.guest.nationality ?? "",
      id_type: f.guest.id_type ?? "",
      id_number: "",
      gender: f.guest.gender ?? "",
      date_of_birth: f.guest.date_of_birth ?? "",
      visa_type: f.guest.visa_type ?? "",
      visa_number: f.guest.visa_number ?? "",
      visa_expiry_date: f.guest.visa_expiry_date ?? "",
    },
    residence: {
      where: (r?.country
        ? home ? "home" : "abroad"
        : r?.declared === "resident" ? "home" : r?.declared === "non_resident" ? "abroad" : "") as Residence["where"],
      country: r?.country && !home ? r.country : "",
    },
    payer: (f.records.billing_check as { payer?: string } | undefined)?.payer ?? f.billing.payer,
    keyCount: f.keys.count || Math.max(1, Math.min(f.reservation.adults || 1, 4)),
    keyCards: f.keys.cards || "",
    allowCharges: f.records.room_charges ? f.room_charges.allowed : !f.room_charges.recommend_block,
  }
}

/** A field after a reload: what the desk typed stays, the rest follows the server. */
const keepTyped = <T,>(shown: T, before: T | undefined, now: T): T =>
  before !== undefined && shown !== before ? shown : now

/** The booking's price goes by what was said when booking, and the document
 *  the hotel has says another thing (or nobody was asked). */
function pricedByAnotherDocument(f: Flow) {
  const r = f.residence
  return f.reservation.status === "Confirmed" && r?.basis === "document" && !!r.country
    && r.declared !== (r.country === r.home_country ? "resident" : "non_resident")
}

/** Whether one is the other with one character corrected, added or dropped, or
 *  two neighbours swapped (_one_character in guest_documents.py). */
function oneCharacter(a: string, b: string) {
  let i = 0
  while (i < Math.min(a.length, b.length) && a[i] === b[i]) i++
  return a.slice(i + 1) === b.slice(i + 1) || a.slice(i + 1) === b.slice(i) || a.slice(i) === b.slice(i + 1)
    || (a[i] === b[i + 1] && a[i + 1] === b[i] && a.slice(i + 2) === b.slice(i + 2))
}

/** Another number than the one on file, which comes masked to its last
 *  characters: it may be somebody else's document. On a profile nobody shares,
 *  one character corrected is still the same person's. */
function anotherNumber(typed: string, onFile: string | null, shared: boolean) {
  const plain = (v: string) => v.replace(/[^\p{L}\p{N}]/gu, "").toLowerCase()
  const now = plain(typed)
  const last = plain(onFile ?? "")
  if (!now || !last || now.endsWith(last)) return false
  return shared || ![-1, 0, 1].some((n) => oneCharacter(now.slice(-Math.max(last.length + n, 1)), last))
}

type Residence = { where: "" | "home" | "abroad"; country: string }

export default function CheckInDialog(props: {
  reservation: string
  /** what the desk has to read first, on top of the steps */
  note?: string
  onDone: () => void
  onClose: () => void
}) {
  const { t, tn, lang } = useT()
  const [flow, setFlow] = useState<Flow | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [finished, setFinished] = useState<{
    room: string | null
    keys?: { message: string } | null
  } | null>(null)

  // per-step drafts
  const [details, setDetails] = useState({
    phone: "", email: "", nationality: "", id_type: "", id_number: "", gender: "", date_of_birth: "",
    visa_type: "", visa_number: "", visa_expiry_date: "",
  })
  const [detailsDirty, setDetailsDirty] = useState(false)
  // the sex and the date of birth written here or read off the document: with
  // another ID number, what the profile had may be another person's
  const [written, setWritten] = useState({ gender: false, date_of_birth: false })
  const newNumber = anotherNumber(details.id_number, flow?.guest.id_number ?? null, !!flow?.guest.shared)
  const gender = newNumber && !written.gender ? "" : details.gender
  const birth = newNumber && !written.date_of_birth ? "" : details.date_of_birth
  // the country's register asks for the sex and the date of birth: here the document is at hand
  const { guest_register: guestRegister, guest_register_birth: needsBirth } = useLocale()
  const guests = useRef<GuestsDraft>(null)
  // where the guest lives: "home" (the property's country) or "abroad" + country
  const [residence, setResidence] = useState<Residence>({
    where: "",
    country: "",
  })
  const [residenceDirty, setResidenceDirty] = useState(false)
  // the nationality the document gave, and whether the desk wrote its own
  const suggested = useRef("")
  const nationalityTyped = useRef(false)
  // what an ID scan read beyond the form's fields; saved with the details
  const [scanned, setScanned] = useState<IdRead | null>(null)
  const [payer, setPayer] = useState("")
  // the invoice currency the desk picked ("" = the one the pack proposes)
  const [invoiceCurrency, setInvoiceCurrency] = useState("")
  const [room, setRoom] = useState("")
  const [changeRoom, setChangeRoom] = useState(false)
  const [upgrade, setUpgrade] = useState(false)
  const [signature, setSignature] = useState("")
  const [onPaper, setOnPaper] = useState(false)
  const [keyCount, setKeyCount] = useState(1)
  const [keyCards, setKeyCards] = useState("")
  const [requests, setRequests] = useState<string[]>([])
  // price of a paid request (extra bed, airport drop), billed to the stay
  const [prices, setPrices] = useState<Record<string, string>>({})
  const [note, setNote] = useState("")
  const [allowCharges, setAllowCharges] = useState<boolean | null>(null)
  const [chargesReason, setChargesReason] = useState("")
  const [keyMessage, setKeyMessage] = useState<string | null>(null)
  // an early arrival's new price, from the server's own preview
  const [early, setEarly] = useState<EarlyArrivalPreview | null>(null)
  // Escape closes this dialog alone, never the booking under it: not while it
  // saves, nor once the desk has touched a step; once checked in, it is Done
  const { touched, touchProps } = useTouched()
  useEscapeLayer(() => {
    if (busy) return
    if (finished) props.onDone()
    else if (!touched.current) props.onClose()
  })

  // the last answer of the server: what differs from it, the desk typed
  const seen = useRef<Flow | null>(null)
  const adopt = useCallback((f: Flow) => {
    // halfway through a step (a photo, a payment, a refused check-in):
    // nothing typed and not yet saved is lost
    const before = seen.current ? serverDrafts(seen.current) : undefined
    const now = serverDrafts(f)
    // another guest was put on the booking: what was typed is the first one's
    const typed = seen.current?.guest.name === f.guest.name ? before : undefined
    if (!typed) setWritten({ gender: false, date_of_birth: false })
    setDetails((d) => {
      const out = { ...d }
      for (const k of Object.keys(out) as (keyof typeof out)[]) {
        out[k] = keepTyped(d[k], typed?.details[k], now.details[k])
      }
      return out
    })
    setResidence((r) =>
      typed && (r.where !== typed.residence.where || r.country !== typed.residence.country) ? r : now.residence)
    setPayer((v) => keepTyped(v, before?.payer, now.payer))
    setKeyCount((v) => keepTyped(v, before?.keyCount, now.keyCount))
    setKeyCards((v) => keepTyped(v, before?.keyCards, now.keyCards))
    setAllowCharges((v) => keepTyped(v, before?.allowCharges, now.allowCharges))
    seen.current = f
    setFlow(f)
    setError(null)
    if (f.key_result?.message) setKeyMessage(f.key_result.message)
  }, [])

  // the extra guests' documents scanned now, by their row: a new guest's card
  // starts again once it has one
  const [scans, setScans] = useState<Record<string, ShownScan>>({})
  // a scan is kept, or says what went wrong, in this step: the next one waits for it
  const { scanning } = useDeskScanner()

  const load = useCallback(async () => {
    try {
      let f = await call<Flow>("kamra.checkin.checkin_flow", { reservation: props.reservation })
      if (pricedByAnotherDocument(f)) {
        f = await call<Flow>("kamra.checkin.price_by_document", { reservation: props.reservation }).catch(() => f)
      }
      adopt(f)
    } catch (e) {
      setError(
        (e as { status?: number }).status === 403
          ? t("Checking a guest in is for Front Desk or a Hotel Admin. Your role can see the booking but not check the guest in.")
          : serverError(e),
      )
    }
  }, [props.reservation, adopt, t])

  useEffect(() => {
    load()
  }, [load])

  const flowSteps: FlowStep[] = useMemo(() => {
    const out: FlowStep[] = (flow?.steps ?? []).map((s) => ({
      key: s.step_key,
      label: BUILT_IN[s.step_key] && s.title === BUILT_IN[s.step_key].title
        ? t(BUILT_IN[s.step_key].title)
        : s.title,
      status: s.state === "done" ? "done" : s.state === "skipped" ? "skipped" : undefined,
      // everything except the room can be skipped / finished later
      optional: s.step_key !== HARD_STEP,
      hidden: !s.relevant || EXPRESS_HIDE.has(s.step_key),
    }))
    out.push({ key: "confirm", label: t("Check in") })
    return out
  }, [flow, t])

  const nav = useStepFlow(flowSteps)
  const step = flow?.steps.find((s) => s.step_key === nav.current) ?? null
  const roomReady = !!flow && !flow.missing_required.some((k) => k !== "residence")
  // a room not cleaned yet or out of order: check-in still goes on (HR-479, D-479-1),
  // but the summary says the guest cannot go up yet instead of "ready"
  const roomNotReady = ["Dirty", "Out of Order"].includes(flow?.room.housekeeping_status ?? "")
  const roomOutOfOrder = flow?.room.housekeeping_status === "Out of Order"
  // the country asks for the country that issued the guest's ID, not where
  // the guest lives (Uruguay): the same step, its own words
  const byDocument = flow?.residence?.basis === "document"

  // the country list for "lives abroad", once, where the country asks it
  const countries = useCountries(!!flow?.residence)
  const abroad = residence.country.trim()
  const country = findCountry(countries, abroad, lang)
  // "foreign" without its country is half an answer: asked for on the way
  // forward; "Back" and "Skip" leave it marked and not saved
  const halfAnswer = residence.where === "abroad" && (!abroad || (countries.length > 0 && !country))
  const unanswered = !!flow?.missing_required.includes("residence")
  // marked by the desk over what the server has, it is as good as missing
  const residenceMissing = unanswered || (!!flow?.residence && residenceDirty && halfAnswer)
  // what was said when booking shows marked too, and the server does not have
  // it yet: leaving the step saves what is marked, touched or not
  const answerToSave = (forward: boolean) =>
    !!flow?.residence && (residenceDirty || (unanswered && !!residence.where)) && (forward || !halfAnswer)
  // confirm goes red while something it cannot go on without is missing
  const headerSteps = useMemo(
    () => flowSteps.map((s) =>
      s.key === "confirm" && nav.current === "confirm" && (!roomReady || residenceMissing)
        ? { ...s, status: "blocked" as const } : s),
    [flowSteps, nav, roomReady, residenceMissing],
  )
  const whichCountry = byDocument
    ? t("Pick the country that issued the guest's document.")
    : t("Pick the country where the guest lives.")

  // booked to arrive after today: check-in moves the arrival and re-prices
  // the stay, so show the new price before the desk confirms, and what is owed at it
  const earlyTo = flow?.early_arrival_to
  const checkOut = flow?.reservation.check_out_date
  const saysPrice = nav.current === "confirm" || nav.current === "guest_ids"
  useEffect(() => {
    setEarly(null)
    if (!earlyTo || !checkOut || !saysPrice) return
    let live = true
    earlyArrivalPreview(props.reservation, earlyTo, checkOut)
      .then((p) => live && setEarly(p))
      .catch((e) => live && setError(serverError(e)))
    return () => {
      live = false
    }
    // again with each answer of the server: a photo, another guest or room may change it
  }, [props.reservation, earlyTo, checkOut, saysPrice, nav.current, flow])

  // open on the first visible step still to do (room first when missing)
  const started = useRef(false)
  const { goTo } = nav
  /** the main guest's document already on file, to see it again */
  const stored = (kind: StayDocument["kind"]) => {
    const doc = flow?.documents?.find((x) => !x.row && x.kind === kind)
    return doc && {
      stored: <StoredDocument reservation={props.reservation} doc={doc} named={false} onDeleted={load}
        className="max-h-44 w-auto rounded-lg border border-zinc-200" />,
      kept: { ...doc, reservation: props.reservation },
      onDeleted: load,
    }
  }
  // a foreign document without its photo: what it costs the guest, said at the
  // ID step and again before the last button
  // (of an early arrival, at its new price: nothing until it is known)
  const photoTax = earlyTo && saysPrice ? early?.owes.photo_missing_tax : flow?.residence?.photo_missing_tax
  const photoMissing = photoTax ? (
    <p
      className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-sm font-medium text-amber-900"
      role="alert"
      data-testid="id-photo-missing"
    >
      {t("The photo of the ID document is missing: without it the stay adds {amount} of tax. Upload it and it is not charged.", {
        amount: fmtMoney(photoTax),
      })}
    </p>
  ) : null

  useEffect(() => {
    if (!flow || started.current) return
    started.current = true
    // an ID on file leaves the guest step done, and its country may still be missing
    const todo = (s: Step) => s.state !== "done"
      || (s.step_key === "guest_ids" && flow.missing_required.includes("residence"))
    const first = flow.steps.find((s) => s.relevant && todo(s) && !EXPRESS_HIDE.has(s.step_key))
    goTo(first ? first.step_key : "confirm")
  }, [flow, goTo])

  async function run(method: string, args: Record<string, unknown>): Promise<Flow | null> {
    setBusy(true)
    setError(null)
    try {
      const f = await call<Flow>(method, { reservation: props.reservation, ...args })
      adopt(f)
      return f
    } catch (e) {
      setError(serverError(e))
      return null
    } finally {
      setBusy(false)
    }
  }

  // The registration card names the guest's own card: its digits come from the payment
  // gateway the first time the step opens, else the desk asks the guest for them.
  const [askedGateway, setAskedGateway] = useState(false)
  const lookingForCard = !!flow?.grc.card?.pending && !askedGateway
  const cardWaits = lookingForCard || !!flow?.grc.card?.ask
  useEffect(() => {
    if (nav.current !== "registration_card" || !lookingForCard) return
    let live = true
    call<Flow>("kamra.guest_card.find_guest_card", { reservation: props.reservation })
      .then((f) => { if (live) adopt(f) })
      .catch(() => {}) // the desk asks the guest
      .finally(() => { if (live) setAskedGateway(true) })
    return () => { live = false }
  }, [nav.current, lookingForCard, props.reservation, adopt])

  /** Whose document it is. It says the nationality too, while nobody wrote
   *  one: an answer given online or typed here stays. */
  function answerDocument(next: Residence) {
    setResidence(next)
    setResidenceDirty(true)
    setDetailsDirty(true)
    if (!byDocument || !flow) return
    const home = flow.guest.home_nationality[0] ?? ""
    const issuer = findCountry(countries, next.country, lang)
    const says = next.where === "home" ? home : issuer ? nationalityOfCode(issuer.code) : nationalityOf(next.country)
    const replaceable = ["", home, suggested.current]
    suggested.current = says
    setDetails((d) => (!nationalityTyped.current && replaceable.includes(d.nationality) ? { ...d, nationality: says } : d))
  }

  async function saveDetails(forward: boolean) {
    const answered = answerToSave(forward)
    if (!detailsDirty && !answered) return true
    // "foreign" may be there from the booking: a new kind of ID needs its country too
    const idChanged = answered || (details.id_type || "") !== (flow?.guest.id_type ?? "")
    if (forward && flow?.residence && idChanged && halfAnswer) {
      setError(whichCountry)
      return false
    }
    const f = await run("kamra.checkin.save_guest_details", {
      phone: details.phone,
      email: details.email,
      // the one that only follows from half an answer waits for the country
      nationality: residenceDirty && !answered && !nationalityTyped.current
        ? undefined : normalizeNationality(details.nationality),
      id_type: details.id_type || undefined,
      id_number: details.id_number || undefined,
      // only what was written now: a new document may be another person's, and what was there is not theirs
      date_of_birth: (written.date_of_birth && birth) || undefined,
      gender: (written.gender && gender) || undefined,
      id_expiry_date: scanned?.id_expiry_date ?? undefined,
      address_line: scanned?.address || undefined,
      city: scanned?.city || undefined,
      residence_country:
        answered
          ? residence.where === "home"
            ? flow?.residence?.home_country
            : country?.name ?? (abroad || undefined)
          : undefined,
      visa_type: details.visa_type,
      visa_number: details.visa_number,
      visa_expiry_date: details.visa_expiry_date || undefined,
    })
    if (f) {
      setDetailsDirty(false)
      if (answered) setResidenceDirty(false)
      setScanned(null)
      setWritten({ gender: false, date_of_birth: false })
      // leave the masked numbers off the form so a re-save does not send bullets
      // and take the nationality the server read off the document
      setDetails((d) => ({ ...d, id_number: "", visa_number: "", nationality: d.nationality || (f.guest.nationality ?? "") }))
    }
    return !!f
  }

  async function saveGuests() {
    if (!guests.current?.dirty) return true
    setBusy(true)
    const refused = await guests.current.save()
    setBusy(false)
    setError(refused)
    return !refused
  }

  /** The desk put something in this step that the server does not have. */
  function unsaved(key: string, forward = true): boolean {
    if (!flow) return false
    const kept = serverDrafts(flow)
    switch (key) {
      case "guest_ids":
        return detailsDirty || answerToSave(forward) || !!guests.current?.dirty
      case "billing_check":
        return payer !== kept.payer
      case "assign_room":
        return !!room && !flow.room.room && !flow.room.entire_place
      case "registration_card":
        return !cardWaits && (!!signature || onPaper)
      case "room_charges":
        return allowCharges !== kept.allowCharges || (allowCharges === false && !!chargesReason.trim())
      default:
        return false
    }
  }

  /** Saves a step; false when it could not, with the reason on the screen. */
  async function saveStep(key: string, forward = true): Promise<boolean> {
    if (!flow) return false
    const later = () => run("kamra.checkin.skip_checkin_step", { step: key, reason: "Backfill after check-in" })
    switch (key) {
      case "guest_ids":
        if (!(await saveDetails(forward)) || !(await saveGuests())) return false
        // complete when IDs are on file; otherwise soft-skip to finish later
        return !!(await run("kamra.checkin.complete_checkin_step", { step: key })) || !!(await later())
      case "billing_check":
        return !!(await run("kamra.checkin.confirm_billing", { payer }))
      case "assign_room": {
        const ok = !!(await run("kamra.checkin.assign_checkin_room", { room: room || undefined }))
        setChangeRoom(false)
        return ok
      }
      case "registration_card": {
        if (cardWaits || (!signature && !onPaper)) {
          return !!(flow.grc.signed
            ? await run("kamra.checkin.complete_checkin_step", { step: key, note: "Signed online" })
            : await later())
        }
        const ok = !!(await run("kamra.checkin.sign_registration_card", signature ? { signature } : { on_paper: 1 }))
        if (ok) {
          setSignature("")
          setOnPaper(false)
        }
        return ok
      }
      case "keys":
        return !!(await run("kamra.checkin.issue_keys", { key_count: keyCount, key_cards: keyCards || undefined }))
      case "guest_requests":
        return !!(await run("kamra.checkin.log_checkin_requests", {
          requests, note,
          prices: Object.fromEntries(Object.entries(prices).filter(([k, v]) => requests.includes(k) && Number(v) > 0)),
        }))
      case "room_charges": {
        const ok = !!(await run("kamra.checkin.set_room_charges", {
          allowed: allowCharges === false ? 0 : 1,
          reason: chargesReason || undefined,
        }))
        if (ok) setChargesReason("")
        return ok
      }
      case "security_deposit":
        return !!(flow.deposit.satisfied
          ? await run("kamra.checkin.complete_checkin_step", { step: key })
          : await later())
      case "stay_info":
        return !!(await run("kamra.checkin.complete_checkin_step", { step: key, note: "Told the guest" }))
      default:
        return !!(await run("kamra.checkin.complete_checkin_step", { step: key }))
    }
  }

  async function onContinue() {
    if (!flow) return
    const key = nav.current
    if (key === "confirm") return confirm()
    const done = flow.steps.find((x) => x.step_key === key)?.state === "done"
    if ((done && !unsaved(key)) || (await saveStep(key))) nav.next()
  }

  /** To another step by any other way: what the desk put in this one is saved
   *  as "Done, continue" does, and what cannot be saved stays in sight. */
  async function leave(go: () => void, forward = true) {
    if (busy || scanning) return
    if (!unsaved(nav.current, forward) || (await saveStep(nav.current, forward))) go()
  }

  async function onSkip() {
    if (unsaved(nav.current, false)) return leave(nav.next, false)
    if (await run("kamra.checkin.skip_checkin_step", { step: nav.current, reason: "Backfill after check-in" })) nav.next()
  }

  async function confirm() {
    setBusy(true)
    setError(null)
    try {
      const out = await call<{ room: string | null; keys?: { message: string } }>(
        "kamra.api.check_in",
        {
          reservation: props.reservation,
          invoice_currency: flow?.invoice_currency ? invoiceCurrency || flow.invoice_currency.currency : undefined,
          ...(early ? { early_arrival: 1, confirm_price: early.needs_confirmation ? 1 : 0 } : {}),
        },
      )
      setFinished({ room: flow?.room.room_number ?? out.room, keys: out.keys ?? null })
    } catch (e) {
      // reload first: adopting the new flow clears the error
      await load()
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const r = flow?.reservation
  const title = r ? t("Check in {name}", { name: r.guest_name }) : t("Check in")
  const description = r
    ? `${flow?.room.room_type_name ?? ""} · ${stayDates(r.check_in_date, r.check_out_date, lang)} · ${tn(r.adults, "{n} adult", "{n} adults")}${r.children ? ` + ${r.children}` : ""}`
    : undefined

  const securityDue = (flow?.deposit.security_due ?? 0) > 0
  const stillToCollect = (amount: number) => (
    <p
      className="rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-sm font-medium text-amber-900"
      data-testid="still-to-collect"
    >
      {t("{amount} still to collect", { amount: fmtMoney(amount) })}
    </p>
  )
  // what a company on credit or the group's main room pays is already out of it; the virtual card's part is not the guest's
  // (an early arrival owes it at its new price: nothing is said until it is known)
  const cardDue = flow?.billing.card_due ?? 0
  const owes = earlyTo ? early?.owes : flow?.billing
  const guestOwes = owes ? Math.max(0, owes.balance_due - (owes.card_due ?? 0)) : 0
  const leftAfter = guestOwes + (flow?.residence?.photo_missing_tax ?? 0)
  if (finished && flow) {
    return (
      <Sheet
        wide
        title={translateUI(title)}
        description={translateUI(description)}
        onClose={props.onDone}
        footer={
          <div className="flex w-full flex-wrap items-center gap-2">
            <a
              href={toFullPath(`/grc/${flow.reservation.name}`)}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 bg-white px-4 py-2.5 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
            >
              <Printer className="size-4" aria-hidden /> {t("Print registration card")}
            </a>
            <Button className="ms-auto px-6 py-2.5 text-base" onClick={props.onDone}>
              {t("Done")}
            </Button>
          </div>
        }
      >
        <div className="space-y-4">
          <div className="flex items-start gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-5 py-4 text-emerald-900">
            <CircleCheck className="mt-0.5 size-6 shrink-0 text-emerald-600" aria-hidden />
            <div>
              <p className="text-lg font-semibold">
                {finished.room
                  ? t("{name} is checked in to room {room}", { name: flow.reservation.guest_name, room: finished.room })
                  : t("{name} is checked in", { name: flow.reservation.guest_name })}
              </p>
              <p className="mt-1 text-sm">
                {flow.keys.count
                  ? t("{n} key(s) handed over.", { n: flow.keys.count })
                  : t("No keys recorded.")}
              </p>
            </div>
          </div>
          {/* an early arrival was priced again: its bill says it */}
          {!earlyTo && leftAfter > 0.009 && stillToCollect(leftAfter)}
          {(finished.keys?.message || keyMessage) && (
            <p className="flex items-start gap-2 rounded-xl border border-zinc-200 bg-white px-4 py-3 text-sm text-zinc-700">
              <KeyRound className="mt-0.5 size-4 shrink-0 text-zinc-500" aria-hidden />
              {translateUI(finished.keys?.message || keyMessage)}
            </p>
          )}
        </div>
      </Sheet>
    )
  }

  const isConfirm = nav.current === "confirm"
  // everything that keeps the button off, not only the room
  const missingReason = [
    flow && !roomReady && t("Assign a room before check-in."),
    residenceMissing && (byDocument
      ? t("Enter the country of the guest's ID document (guest details) before check-in.")
      : t("Ask where the guest lives (guest details) before check-in.")),
  ].filter(Boolean).join(" ")
  const hardStep = step?.step_key === HARD_STEP
  const optional = !isConfirm && step && !hardStep && step.state !== "done"
  const softPending = flow?.pending_backfill?.length ?? 0
  const builtIn = step ? BUILT_IN[step.step_key] : undefined
  const instruction = step
    ? builtIn && step.instruction === builtIn.instruction
      ? t(builtIn.instruction)
      : step.instruction
    : ""

  return (
    <Sheet
      wide
      title={translateUI(title)}
      description={translateUI(description)}
      onClose={props.onClose}
      footer={
        <StepFlowFooter
          start={
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="outline" disabled={busy} onClick={props.onClose}>
                {t("Close")}
              </Button>
              {!isConfirm && roomReady && (
                <Button variant="ghost" disabled={busy || scanning} onClick={() => leave(() => nav.goTo("confirm"))}>
                  {t("Skip to check-in")}
                </Button>
              )}
            </div>
          }
          error={error}
          busy={busy || !flow || scanning}
          onBack={nav.isFirst ? undefined : () => leave(nav.back, false)}
          onSkip={optional ? onSkip : undefined}
          onContinue={onContinue}
          continueDisabled={isConfirm && (!!missingReason || (!!earlyTo && !early))}
          disabledReason={missingReason || t("Check-in needs the new price first.")}
          continueLabel={
            busy
              ? t("Saving…")
              : isConfirm
                ? earlyTo
                  ? t("Move arrival and check in")
                  : softPending > 0
                  ? flow?.room.room_number
                    ? t("Check in to {room}, finish later", { room: flow.room.room_number })
                    : t("Check in, finish later")
                  : flow?.room.room_number
                    ? t("Check in to room {room}", { room: flow.room.room_number })
                    : t("Check in")
                : nav.current === "security_deposit" && flow && !flow.deposit.satisfied && step?.state !== "done"
                  ? securityDue ? t("Continue without deposit") : t("Continue without collecting")
                  : step?.state === "done"
                    ? t("Continue")
                    : t("Done, continue")
          }
        />
      }
    >
      <div className="contents" {...touchProps}>
      {props.note && (
        <p role="status" className="mb-4 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm font-medium text-amber-800">{props.note}</p>
      )}
      {!flow && !error && (
        <p className="flex items-center gap-2 text-sm text-zinc-500">
          <Loader2 className="size-4 animate-spin" aria-hidden />
          {t("Loading…")}
        </p>
      )}
      {flow && r && (
        <div className="space-y-5">
          <StepFlowHeader steps={headerSteps} current={nav.current}
            onSelect={(key) => key !== nav.current && leave(() => nav.goTo(key))} />
          <HomeMoneyNote />

          {r.vip ? (
            <p className="flex items-center gap-1.5 text-sm font-semibold text-amber-700">
              <Star className="size-4 fill-amber-400 text-amber-400" aria-hidden />
              {t("VIP guest")}
            </p>
          ) : null}

          {step && (
            <header className="space-y-1">
              <h3 className="flex flex-wrap items-center gap-2 text-lg font-semibold text-zinc-900">
                {translateUI(flowSteps.find((s) => s.key === step.step_key)?.label)}
                <span
                  className={cn(
                    "rounded-full border px-2 py-0.5 text-[11px] font-semibold uppercase",
                    hardStep
                      ? "border-rose-200 bg-rose-50 text-rose-700"
                      : step.is_blocking
                        ? "border-amber-200 bg-amber-50 text-amber-800"
                        : "border-zinc-200 bg-zinc-50 text-zinc-500",
                  )}
                >
                  {hardStep ? t("Must do") : step.is_blocking ? t("Do now or later") : t("Optional")}
                </span>
              </h3>
              <p className="text-sm text-zinc-600">{instruction}</p>
              {step.state !== "todo" && step.done_by && (
                <p className="text-xs text-zinc-400">
                  {step.state === "skipped"
                    ? t("Skipped by {who} at {when}", { who: who(step.done_by), when: when(step.done_at) })
                    : t("Done by {who} at {when}", { who: who(step.done_by), when: when(step.done_at) })}
                </p>
              )}
            </header>
          )}

          {nav.current === "guest_ids" && (
            <div className="space-y-4">
              {flow.ids.online && (
                <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
                  <p className="font-semibold">{t("Done online")}</p>
                  <p>
                    {t("The guest checked in online{when}. Check what they sent against the guest at the desk.", {
                      when: flow.ids.precheckin_on ? ` (${when(flow.ids.precheckin_on)})` : "",
                    })}
                  </p>
                </div>
              )}
              <dl className="divide-y divide-zinc-100 rounded-xl border border-zinc-200 bg-white px-4">
                <Row label={t("Name")} value={flow.guest.full_name} strong />
                <Row
                  label={t("ID")}
                  value={
                    <span className="flex flex-wrap items-center justify-end gap-1.5">
                      {flow.guest.id_number
                        ? `${flow.guest.id_type ? t(flow.guest.id_type) + " · " : ""}${flow.guest.id_number}`
                        : flow.guest.id_on_file
                          ? t("Photo on file")
                          : <span className="text-rose-700">{t("Missing")}</span>}
                      {flow.guest.id_status === "expired" && (
                        <Badge tone="rose">{t("Expired {date}", { date: shownDate(flow.guest.id_expiry_date) })}</Badge>
                      )}
                      {flow.guest.id_status === "expiring" && (
                        <Badge tone="amber">{t("Expires {date}", { date: shownDate(flow.guest.id_expiry_date) })}</Badge>
                      )}
                      {flow.guest.id_used_count > 0 && (
                        <Badge tone="brand">
                          {flow.guest.id_used_count === 1
                            ? t("Used on 1 earlier stay")
                            : t("Used on {n} earlier stays", { n: flow.guest.id_used_count })}
                        </Badge>
                      )}
                    </span>
                  }
                />
              </dl>
              {flow.residence && (
                <div
                  className={cn(
                    "rounded-xl border p-3",
                    residenceMissing ? "border-amber-300 bg-amber-50" : "border-zinc-200",
                  )}
                  data-testid="checkin-residence"
                >
                  <span className="mb-1 block text-xs font-medium text-zinc-500">
                    {byDocument
                      ? t("Is the guest's ID document from {country}?", { country: flow.residence.home_country })
                      : t("Does the guest live in {country}?", { country: flow.residence.home_country })}
                  </span>
                  <div className="flex flex-wrap items-center gap-2" role="radiogroup">
                    {(
                      [
                        ["home", byDocument
                          ? t("Document from {country}", { country: flow.residence.home_country })
                          : t("Lives there")],
                        ["abroad", byDocument ? t("Foreign document") : t("Lives abroad")],
                      ] as const
                    ).map(([where, label]) => (
                      <button
                        key={where}
                        type="button"
                        role="radio"
                        aria-checked={residence.where === where}
                        onClick={() => answerDocument({ ...residence, where })}
                        className={cn(
                          "rounded-lg border px-3 py-1.5 text-sm",
                          residence.where === where
                            ? "border-brand-600 bg-brand-50 font-medium text-brand-800"
                            : "border-zinc-300 bg-white text-zinc-700",
                        )}
                      >
                        {label}
                      </button>
                    ))}
                    {residence.where === "abroad" && (
                      <CountryInput
                        className={inputCls}
                        list="checkin-residence-countries"
                        aria-label={byDocument ? t("Country of the document") : t("Country of residence")}
                        placeholder={byDocument ? t("Country of the document") : t("Country of residence")}
                        countries={countries}
                        value={residence.country}
                        onChange={(country) => answerDocument({ ...residence, country })}
                        unknown={whichCountry}
                      />
                    )}
                  </div>
                  <p className="mt-1 text-xs text-zinc-500">
                    {residenceMissing
                      ? t("Check-in needs it: the tax on the bill depends on it.")
                      : t("Check it against the ID: the tax on the bill depends on it.")}
                  </p>
                </div>
              )}
              <div className="grid gap-3 sm:grid-cols-2">
                {(
                  [
                    ["phone", t("Phone"), "tel"],
                    ["email", t("Email"), "email"],
                  ] as const
                ).map(([k, label, type]) => (
                  <label key={k} className="block">
                    <span className="mb-1 block text-xs font-medium text-zinc-500">{translateUI(label)}</span>
                    <input
                      className={inputCls}
                      type={type}
                      value={details[k]}
                      onChange={(e) => {
                        setDetails((d) => ({ ...d, [k]: e.target.value }))
                        setDetailsDirty(true)
                      }}
                    />
                  </label>
                ))}
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Nationality")}</span>
                  <NationalityInput
                    className={inputCls}
                    list="checkin-nationalities"
                    value={details.nationality}
                    onChange={(nationality) => {
                      nationalityTyped.current = true
                      setDetails((d) => ({ ...d, nationality }))
                      setDetailsDirty(true)
                    }}
                  />
                </label>
                <NationalityList id="checkin-nationalities" />
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-zinc-500">{t("ID type")}</span>
                  <select
                    className={inputCls}
                    value={details.id_type}
                    onChange={(e) => {
                      setDetails((d) => ({ ...d, id_type: e.target.value }))
                      setDetailsDirty(true)
                    }}
                  >
                    <option value="">{t("Choose…")}</option>
                    {flow.vocabulary.id_types.map((x) => (
                      <option key={x} value={x}>{t(x)}</option>
                    ))}
                  </select>
                </label>
                <label className="block sm:col-span-2">
                  <span className="mb-1 block text-xs font-medium text-zinc-500">
                    {flow.guest.id_number ? t("New ID number (leave empty to keep)") : t("ID number")}
                  </span>
                  <input
                    className={inputCls}
                    value={details.id_number}
                    autoComplete="off"
                    onChange={(e) => {
                      setDetails((d) => ({ ...d, id_number: e.target.value }))
                      setDetailsDirty(true)
                    }}
                  />
                </label>
                {guestRegister && (
                  <div className="grid grid-cols-2 gap-3 sm:col-span-2">
                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Sex")}</span>
                      <select
                        className={inputCls}
                        value={gender}
                        onChange={(e) => {
                          setDetails((d) => ({ ...d, gender: e.target.value }))
                          setWritten((w) => ({ ...w, gender: true }))
                          setDetailsDirty(true)
                        }}
                      >
                        <option value="">{t("Choose…")}</option>
                        {["Female", "Male", ...(["", "Female", "Male"].includes(gender) ? [] : [gender])].map((x) => (
                          <option key={x} value={x}>{t(x)}</option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Date of birth")}</span>
                      <input
                        type="date"
                        className={inputCls}
                        value={birth}
                        max={hotelToday()}
                        onChange={(e) => {
                          setDetails((d) => ({ ...d, date_of_birth: e.target.value }))
                          setWritten((w) => ({ ...w, date_of_birth: true }))
                          setDetailsDirty(true)
                        }}
                      />
                      {needsBirth && !birth && <span className="mt-1 block text-xs text-amber-800">{t("Needed for the Ministry of the Interior.")}</span>}
                    </label>
                  </div>
                )}
              </div>
              {photoMissing}
              <IdDocumentField
                method="kamra.api.upload_id_document"
                params={{ reservation: r.name }}
                uploaded={flow.guest.id_photo_on_file}
                onUploaded={load}
                label={deskPointer() ? t("Guest ID") : t("Photograph the guest's ID")}
                scan={{ nombre: flow.guest.full_name, tipo: "documento" }}
                {...stored("id")}
              />
              {(isForeign(details.nationality, flow.guest.home_nationality) || !!flow.guest.visa_type) && (
                <div className="space-y-3 rounded-xl border border-zinc-200 bg-white p-4">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div>
                      <p className="text-sm font-semibold text-zinc-800">{t(flow.vocabulary.visa_section)}</p>
                      <p className="text-xs text-zinc-500">
                        {t(flow.vocabulary.visa_hint)}
                      </p>
                    </div>
                    <span className="flex flex-wrap items-center gap-1.5">
                      {flow.guest.visa_status === "expired" && (
                        <Badge tone="rose">{t("Expired {date}", { date: shownDate(flow.guest.visa_expiry_date) })}</Badge>
                      )}
                      {flow.guest.visa_status === "expiring" && (
                        <Badge tone="amber">{t("Expires {date}", { date: shownDate(flow.guest.visa_expiry_date) })}</Badge>
                      )}
                      {details.visa_expiry_date && flow.reservation.check_out_date
                        && details.visa_expiry_date < flow.reservation.check_out_date
                        && flow.guest.visa_status !== "expired" && (
                        <Badge tone="amber">
                          {t("Ends before check-out ({date})", { date: shownDate(details.visa_expiry_date) })}
                        </Badge>
                      )}
                    </span>
                  </div>
                  <div className="grid gap-3 sm:grid-cols-3">
                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Visa type")}</span>
                      <select
                        className={inputCls}
                        value={details.visa_type}
                        onChange={(e) => {
                          setDetails((d) => ({ ...d, visa_type: e.target.value }))
                          setDetailsDirty(true)
                        }}
                      >
                        <option value="">{t("Choose…")}</option>
                        {(flow.vocabulary.visa_types ?? []).map((v) => (
                          <option key={v} value={v}>{t(v)}</option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-500">
                        {flow.guest.visa_number
                          ? t("New visa number (leave empty to keep)")
                          : t(flow.vocabulary.visa_number_label)}
                      </span>
                      <input
                        className={inputCls}
                        value={details.visa_number}
                        autoComplete="off"
                        onChange={(e) => {
                          setDetails((d) => ({ ...d, visa_number: e.target.value }))
                          setDetailsDirty(true)
                        }}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Valid until")}</span>
                      <input
                        className={inputCls}
                        type="date"
                        value={details.visa_expiry_date}
                        onChange={(e) => {
                          setDetails((d) => ({ ...d, visa_expiry_date: e.target.value }))
                          setDetailsDirty(true)
                        }}
                      />
                    </label>
                  </div>
                  {flow.guest.name && flow.guest.keeps_id_images && (
                    <IdDocumentField
                      method="kamra.guest_documents.save_guest_file"
                      params={{ guest: flow.guest.name, kind: "visa" }}
                      uploaded={flow.guest.visa_on_file}
                      onUploaded={load}
                      label={deskPointer() ? t(flow.vocabulary.visa_section) : t(flow.vocabulary.visa_photo_label)}
                      scan={{ nombre: flow.guest.full_name, tipo: "visado" }}
                      {...stored("visa")}
                    />
                  )}
                </div>
              )}
              <CheckInGuests
                ref={guests}
                key={flow.ids.occupants.map((o) => o.row).join(",")}
                reservation={r.name}
                guest={flow.guest.name}
                guestName={flow.guest.full_name}
                guestPhone={flow.guest.phone}
                onlineCheckIn={["Submitted", "Verified"].includes(flow.ids.precheckin_status)}
                guestHasPhoto={flow.guest.has_photo}
                adults={flow.reservation.adults}
                children={flow.reservation.children}
                occupants={flow.ids.occupants}
                scans={scans}
                documents={flow.documents}
                onScan={(row, scan) => setScans(({ [row]: _, ...rest }) => (scan ? { ...rest, [row]: scan } : rest))}
                idTypes={flow.vocabulary.id_types}
                onChanged={load}
                onMainRead={(read) => {
                  setDetails((d) => ({
                    ...d,
                    id_type: read.id_type || d.id_type,
                    id_number: read.id_number || d.id_number,
                    nationality: read.nationality ?? d.nationality,
                    gender: read.gender ?? d.gender,
                    date_of_birth: read.date_of_birth ?? d.date_of_birth,
                  }))
                  setWritten((w) => ({ gender: w.gender || !!read.gender, date_of_birth: w.date_of_birth || !!read.date_of_birth }))
                  // the document says who issued it: that is the answer
                  if (byDocument && typeof read.issued_at_home === "boolean") {
                    const where = read.issued_at_home ? "home" : "abroad"
                    setResidence((r) => ({ where, country: where === "abroad" && r.where === "abroad" ? r.country : "" }))
                    setResidenceDirty(true)
                  }
                  if (read.nationality) nationalityTyped.current = true
                  setScanned(read)
                  setDetailsDirty(true)
                }}
              />
              {!flow.ids.ok && (
                <p className="text-sm font-medium text-rose-700">
                  {t("ID still needed for: {names}.", { names: flow.ids.missing.join(", ") })}
                </p>
              )}
            </div>
          )}

          {nav.current === "billing_check" && (
            <div className="space-y-4">
              <div className="grid gap-2">
                {flow.billing.options
                  .filter((p) =>
                    p === "Guest" ||
                    (p === "Company" && flow.billing.company) ||
                    (p === "Group" && flow.billing.group_booking) ||
                    (p.startsWith("OTA") && (flow.billing.source === "OTA" || flow.billing.ota_ref)),
                  )
                  .map((p) => (
                    <Choice
                      key={p}
                      selected={payer === p}
                      onClick={() => setPayer(p)}
                      title={t(PAYER_LABEL[p] ?? p)}
                      hint={
                        translateUI(p === "Company"
                          ? flow.billing.company_name ?? undefined
                          : p === "Group"
                            ? flow.billing.group_name ?? undefined
                            : p.startsWith("OTA")
                              ? [flow.billing.channel, flow.billing.ota_ref].filter(Boolean).join(" · ") || undefined
                              : undefined)
                      }
                    />
                  ))}
              </div>
              <dl className="divide-y divide-zinc-100 rounded-xl border border-zinc-200 bg-white px-4">
                <Row label={t("Stay total")} value={fmtMoney(flow.billing.stay_total)} />
                <Row label={t("Paid so far")} value={fmtMoney(flow.billing.advance_paid)} />
                {flow.deposit.security.held > 0 && (
                  <Row label={t("Security deposit held")} value={fmtMoney(flow.deposit.security.held)} />
                )}
                <Row label={t("Left to pay")} value={fmtMoney(flow.billing.balance_due)} strong />
              </dl>
              {cardDue > 0.009 && <p className="text-sm font-medium text-amber-900">{flow.billing.payer_label}</p>}
              <RefundSaid c={flow.billing.collection} left={flow.billing.left_outside} money={fmtMoney} />
              <StayShareLines m={flow.billing} />
              {payer === "Company" && flow.billing.billing_rules.length > 0 && (
                <div className="rounded-xl border border-zinc-200 bg-white p-4 text-sm">
                  <p className="mb-1 font-semibold text-zinc-800">{t("What the company pays")}</p>
                  <ul className="space-y-0.5 text-zinc-600">
                    {flow.billing.billing_rules.map((b) => (
                      <li key={b.charge_type}>
                        {t(b.charge_type)}: {t(b.pay_by)}
                      </li>
                    ))}
                  </ul>
                  {sellsAlcohol() && <p className="mt-1 text-xs text-zinc-400">{t("Alcohol is always paid by the guest.")}</p>}
                </div>
              )}
              {payer === "OTA, guest pays here" && flow.billing.balance_due > 0 && (
                <div className="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-amber-900">
                  <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
                  <div>
                    <p className="text-sm font-semibold">{t("Not charged before arrival")}</p>
                    <p className="mt-0.5 text-sm text-amber-800">
                      {t("Charge the guest for the stay by card and record it in “Record payment”.")}
                    </p>
                  </div>
                </div>
              )}
              {payer === "OTA prepaid" && (
                <div className="space-y-1">
                  <p className="text-sm text-zinc-600">
                    {t("Do not take money for the room. Extras are paid by the guest.")}
                  </p>
                  {flow.billing.collector === "Virtual card" && flow.billing.charge_from && (
                    <p className="text-sm text-zinc-600">
                      {t("{channel} collected from the guest. The hotel charges its virtual card from {date}: do not take money for the room.", {
                        channel: flow.billing.channel || t("The OTA"),
                        date: momentParts(flow.billing.charge_from, lang)?.date ?? flow.billing.charge_from,
                      })}
                    </p>
                  )}
                </div>
              )}
            </div>
          )}

          {nav.current === "assign_room" && (
            <div className="space-y-4">
              {flow.room.entire_place && !flow.room.room ? (
                <p className="rounded-xl border border-zinc-200 bg-white px-4 py-3 text-base">
                  {t("Whole place: rooms {rooms}", { rooms: flow.room.entire_place.join(", ") })}
                </p>
              ) : flow.room.room && !changeRoom ? (
                <div className="space-y-3">
                  <div className="flex flex-wrap items-center gap-3 rounded-xl border border-zinc-200 bg-white px-4 py-4">
                    <BedDouble className="size-6 text-brand-600" aria-hidden />
                    <div>
                      <p className="text-xl font-semibold">{t("Room {n}", { n: flow.room.room_number ?? "" })}</p>
                      {flow.room.assigned_by && (
                        <p className="text-xs text-zinc-400">
                          {t("Assigned by {who} at {when}", { who: who(flow.room.assigned_by), when: when(flow.room.assigned_at) })}
                        </p>
                      )}
                    </div>
                    {flow.room.housekeeping_status && (
                      <span className={cn("ms-auto rounded-full border px-2.5 py-0.5 text-xs font-semibold", hkTone[flow.room.housekeeping_status] ?? "border-zinc-200 text-zinc-600")}>
                        {t(flow.room.housekeeping_status)}
                      </span>
                    )}
                  </div>
                  {flow.room.housekeeping_status === "Dirty" && (
                    <p className="text-sm font-medium text-amber-700">
                      {t("This room is not cleaned yet. Pick a clean room, or ask housekeeping first.")}
                    </p>
                  )}
                  {r.status === "Confirmed" && (
                    <div className="flex flex-wrap gap-2">
                      <Button variant="outline" onClick={() => setUpgrade(true)}>
                        {t("Change room or upgrade")}
                      </Button>
                    </div>
                  )}
                </div>
              ) : (
                <div className="space-y-3">
                  {flow.rooms.length === 0 ? (
                    <p className="text-sm text-rose-700">
                      {t("No free room of this type for these dates. Try an upgrade to another type.")}
                    </p>
                  ) : (
                    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                      {flow.rooms.map((x) => (
                        <button
                          key={x.name}
                          type="button"
                          onClick={() => setRoom(x.name)}
                          aria-pressed={room === x.name}
                          className={cn(
                            "rounded-xl border p-3 text-start transition",
                            room === x.name
                              ? "border-brand-500 bg-brand-50 ring-2 ring-brand-100"
                              : "border-zinc-200 bg-white hover:border-brand-300",
                          )}
                        >
                          <span className="block text-lg font-semibold">{x.room_number}</span>
                          {/* these are all of the booked type (_free_rooms) */}
                          {flow.room.room_type_name && (
                            <span className="block truncate text-xs text-zinc-600" data-room-type>{flow.room.room_type_name}</span>
                          )}
                          <span className={cn("mt-1 inline-block rounded-full border px-2 py-0.5 text-[11px] font-semibold", hkTone[x.housekeeping_status] ?? "border-zinc-200 text-zinc-600")}>
                            {t(x.housekeeping_status || "Unknown")}
                          </span>
                        </button>
                      ))}
                    </div>
                  )}
                  <Button variant="outline" onClick={() => setUpgrade(true)}>
                    {t("Upgrade or another type")}
                  </Button>
                </div>
              )}
            </div>
          )}

          {nav.current === "security_deposit" && (
            <div className="space-y-4">
              {!flow.deposit.satisfied && (
                <TillCard till={flow.till} onOpened={load} purpose={securityDue ? t("to take the deposit") : t("to take the payment")} />
              )}
              {/* money changes hands here: all of it in the hotel's currency, whatever the booking window shows */}
              <ShownMoney.Provider value={null}>
              {flow.deposit.security.status !== "None" && (
                <SecurityDepositPanel
                  reservation={r.name}
                  deposit={flow.deposit.security}
                  canStart
                  onChanged={load}
                />
              )}
              {flow.deposit.advance_due > 0 && (
                <DepositPanel
                  reservation={r.name}
                  deposit={flow.deposit.advance}
                  guestPhone={flow.guest.phone}
                  virtualCard={cardDue > 0.009 ? flow.billing.channel || t("The OTA") : null}
                  onChanged={() => load()}
                />
              )}
              </ShownMoney.Provider>
              {securityDue ? (
                <p className="text-sm font-medium text-rose-700">
                  {t("Take the security deposit or waive it with a reason to continue.")}
                </p>
              ) : flow.deposit.security.status !== "None" && (
                <p className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
                  {flow.deposit.security.status === "Waived"
                    ? t("Security deposit waived. Continue.")
                    : t("Security deposit is taken. Continue.")}
                </p>
              )}
              {flow.deposit.advance_due > 0 && stillToCollect(flow.deposit.advance_due)}
            </div>
          )}

          {nav.current === "registration_card" && (
            <div className="space-y-4">
              {lookingForCard && <p className="text-sm text-zinc-500">{t("Loading…")}</p>}
              {!lookingForCard && flow.grc.card && (
                <GuestCardDigits card={flow.grc.card} busy={busy}
                  onSave={async (last4) => !!(await run("kamra.guest_card.save_guest_card", { last4 }))} />
              )}
              {cardWaits ? (
                <Button variant="outline" disabled className="gap-2 px-4 py-3 text-base">
                  <Printer className="size-5" aria-hidden /> {t("Open the card to show or print")}
                </Button>
              ) : (<>
              <a
                href={toFullPath(`/grc/${r.name}`)}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-2 rounded-xl border border-zinc-300 bg-white px-4 py-3 text-base font-medium text-zinc-800 hover:bg-zinc-50"
              >
                <Printer className="size-5" aria-hidden /> {t("Open the card to show or print")}
              </a>
              {flow.grc.signed && !signature && (
                <p className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
                  {t("The guest already signed (online or earlier). Continue, or ask them to sign again below.")}
                </p>
              )}
              <div>
                <p className="mb-1 text-sm font-medium text-zinc-700">{t("Guest signs here")}</p>
                <SignaturePad onChange={setSignature} />
              </div>
              <label className="flex items-center gap-2 text-base">
                <input
                  type="checkbox"
                  className="size-5"
                  checked={onPaper}
                  onChange={(e) => setOnPaper(e.target.checked)}
                />
                {t("The guest signed the printed card")}
              </label>
              </>)}
            </div>
          )}

          {nav.current === "keys" && (
            <div className="space-y-4">
              {!flow.keys.manual && (
                <p className="rounded-xl border border-zinc-200 bg-white px-4 py-3 text-sm text-zinc-700">
                  {t("{lock} makes the keys when you check the guest in.", { lock: flow.keys.adapter_label })}
                </p>
              )}
              <div className="flex items-center gap-3">
                <span className="text-sm font-medium text-zinc-700">{t("Keys")}</span>
                <Button variant="outline" className="size-11 text-xl" aria-label={t("Fewer keys")}
                  disabled={keyCount <= 1} onClick={() => setKeyCount((n) => Math.max(1, n - 1))}>
                  −
                </Button>
                <span className="w-8 text-center text-2xl font-semibold tabular-nums">{keyCount}</span>
                <Button variant="outline" className="size-11 text-xl" aria-label={t("More keys")}
                  disabled={keyCount >= 10} onClick={() => setKeyCount((n) => Math.min(10, n + 1))}>
                  +
                </Button>
              </div>
              {flow.keys.manual && (
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-zinc-500">
                    {t("Key card numbers (optional)")}
                  </span>
                  <input className={inputCls} value={keyCards} onChange={(e) => setKeyCards(e.target.value)} />
                </label>
              )}
              {keyMessage && (
                <p className="flex items-start gap-2 text-sm text-zinc-600">
                  <KeyRound className="mt-0.5 size-4 shrink-0" aria-hidden /> {translateUI(keyMessage)}
                </p>
              )}
            </div>
          )}

          {nav.current === "stay_info" && <StayInfoCard flow={flow} />}

          {nav.current === "guest_requests" && (
            <div className="space-y-4">
              {r.special_requests && (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                  <span className="font-semibold">{t("Booking notes")}: </span>
                  {r.special_requests}
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                {flow.request_presets.map((p) => {
                  const on = requests.includes(p.key)
                  return (
                    <button
                      key={p.key}
                      type="button"
                      aria-pressed={on}
                      onClick={() => setRequests((xs) => (on ? xs.filter((x) => x !== p.key) : [...xs, p.key]))}
                      className={cn(
                        "rounded-full border px-4 py-2 text-sm font-medium",
                        on ? "border-brand-500 bg-brand-50 text-brand-800" : "border-zinc-300 bg-white text-zinc-700",
                      )}
                    >
                      {on && <Check className="me-1 inline size-3.5" aria-hidden />}
                      {t(REQUEST_LABEL[p.key] ?? p.label)}
                    </button>
                  )
                })}
              </div>
              {flow.request_presets.filter((p) => p.priced && requests.includes(p.key)).map((p) => (
                <label key={p.key} className="flex items-center gap-2 text-sm">
                  <span className="w-40 text-zinc-600">{t("Price for {what}", { what: t(REQUEST_LABEL[p.key] ?? p.label) })}</span>
                  <input className={cn(inputCls, "w-36")} inputMode="decimal" placeholder={t("Free")}
                    value={prices[p.key] ?? ""}
                    onChange={(e) => setPrices((x) => ({ ...x, [p.key]: e.target.value.replace(/[^0-9.]/g, "") }))} />
                </label>
              ))}
              <label className="block">
                <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Anything else (optional)")}</span>
                <textarea className={inputCls} rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
              </label>
              <p className="text-xs text-zinc-400">
                {t("Each request becomes a task for the right team. A price goes on the guest's bill.")}
              </p>
            </div>
          )}

          {nav.current === "room_charges" && (
            <div className="space-y-3">
              {flow.room_charges.recommend_block && (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                  {t("The OTA paid the room and nothing is held for extras. Blocking charges to the room is safer.")}
                </p>
              )}
              <Choice
                selected={allowCharges === true}
                onClick={() => setAllowCharges(true)}
                title={t("Allow charges to the room")}
                hint={t("Restaurant, laundry and minibar go on the guest's bill.")}
              />
              <Choice
                selected={allowCharges === false}
                onClick={() => setAllowCharges(false)}
                title={t("Block charges to the room")}
                hint={t("The guest pays at the outlet. Outlets cannot post to this room.")}
              />
              {allowCharges === false && (
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-zinc-500">{t("Why (optional)")}</span>
                  <input className={inputCls} value={chargesReason} onChange={(e) => setChargesReason(e.target.value)} />
                </label>
              )}
            </div>
          )}

          {step && !BUILT_IN[step.step_key] && step.prompt_to_guest && (
            <p className="rounded-xl border border-zinc-200 bg-white px-4 py-3 text-sm text-zinc-700">
              {step.prompt_to_guest}
            </p>
          )}

          {isConfirm && (
            <div className="space-y-3">
              <h3 className="text-lg font-semibold text-zinc-900">{t("Check-in summary")}</h3>
              {earlyTo && early && (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                  {t("Booked to arrive {date}. Checking in now moves the arrival to {target}: {n} extra night(s), total {old} → {new}.", {
                    date: shownDate(r.check_in_date),
                    target: shownDate(earlyTo),
                    n: Math.round((Date.parse(r.check_in_date) - Date.parse(earlyTo)) / 86400000),
                    old: fmtMoney(early.current_amount),
                    new: fmtMoney(early.new_amount),
                  })}
                </p>
              )}
              <ul className="divide-y divide-zinc-100 rounded-xl border border-zinc-200 bg-white">
                {flow.steps
                  .filter((s) => s.relevant && (!EXPRESS_HIDE.has(s.step_key) || s.state === "done"))
                  .map((s) => {
                    const hardMissing = flow.missing_required.includes(s.step_key)
                    const soft = (flow.pending_backfill ?? []).some((p) => p.step === s.step_key)
                    const roomWarn = s.step_key === "assign_room" && s.state === "done" && roomNotReady
                    // the country of the document cannot wait until after check-in
                    const neededFirst = s.step_key === "guest_ids" && residenceMissing
                    const ok = s.state === "done" && !soft && !roomWarn && !neededFirst
                    const label = BUILT_IN[s.step_key] && s.title === BUILT_IN[s.step_key].title
                      ? t(BUILT_IN[s.step_key].title)
                      : s.title
                    return (
                      <li key={s.step_key} className="flex flex-wrap items-center gap-2 px-4 py-2.5 text-sm">
                        <span
                          aria-hidden
                          className={cn(
                            "flex size-5 items-center justify-center rounded-full text-white",
                            ok
                              ? "bg-emerald-500"
                              : hardMissing || neededFirst
                                ? "bg-rose-500"
                                : soft || roomWarn
                                  ? "bg-amber-500"
                                  : "bg-zinc-300",
                          )}
                        >
                          {ok ? <Check className="size-3" /> : "!"}
                        </span>
                        <span className="font-medium">{label}</span>
                        <span className="text-zinc-400">
                          {ok
                            ? (s.done_by || (s.step_key === "assign_room" && flow.room.assigned_by))
                              ? t("by {who}", { who: who(s.done_by || flow.room.assigned_by) })
                              : ""
                            : hardMissing
                              ? t("need a room")
                              : neededFirst
                                ? t("needed before check-in")
                              : roomWarn
                                ? roomOutOfOrder ? t("out of order") : t("not clean")
                              : soft
                                ? t("finish after check-in")
                                : t("not done")}
                        </span>
                        {!ok && !hardMissing && !EXPRESS_HIDE.has(s.step_key) && (
                          <Button variant="ghost" className="ms-auto h-8 px-2 text-xs" onClick={() => nav.goTo(s.step_key)}>
                            {t("Go to step")}
                          </Button>
                        )}
                      </li>
                    )
                  })}
              </ul>
              {flow.invoice_currency && (
                <InvoiceCurrencyChoice
                  offer={flow.invoice_currency}
                  picked={invoiceCurrency || flow.invoice_currency.currency}
                  onPick={setInvoiceCurrency}
                />
              )}
              {photoMissing}
              {guestOwes > 0.009 && stillToCollect(guestOwes)}
              {/* what is still missing is said once, next to the button */}
              {missingReason ? null : roomNotReady ? (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                  {roomOutOfOrder
                    ? t("Room {n} is out of order: the guest cannot go up. Pick another room.", { n: flow.room.room_number ?? "" })
                    : t("Room {n} is not clean yet: the guest cannot go up. Ask housekeeping or pick another room.", { n: flow.room.room_number ?? "" })}
                </p>
              ) : softPending > 0 ? (
                <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                  {tn(softPending, "{n} item left for after check-in. The guest can go to the room now.", "{n} items left for after check-in. The guest can go to the room now.")}
                </p>
              ) : (
                <p className="text-sm text-zinc-600">{t("Ready. Check the guest in.")}</p>
              )}
            </div>
          )}
        </div>
      )}

      {upgrade && flow && (
        <RoomChangeDialog
          reservation={flow.reservation.name}
          currentRoomNumber={flow.room.room_number}
          earlyArrival={!!earlyTo}
          onClose={() => setUpgrade(false)}
          onMoved={async () => {
            setUpgrade(false)
            await load()
          }}
        />
      )}
      </div>
    </Sheet>
  )
}

function StayInfoCard({ flow }: { flow: Flow }) {
  const { t } = useT()
  const info = flow.stay_info
  const lines: [string, string][] = (
    [
      [t("Wi-Fi"), info.guest_wifi_name],
      [t("Wi-Fi password"), info.guest_wifi_password],
      [t("Breakfast"), info.breakfast_hours],
      [t("Check-out time"), info.checkout_time],
      [t("Emergency number"), info.emergency_number],
      [t("Good to know"), info.guest_info_note],
    ] as [string, string][]
  ).filter(([, v]) => v)
  const text = lines.map(([k, v]) => `${k}: ${v}`).join("\n")
  const phone = (flow.guest.phone ?? "").replace(/[^\d]/g, "")

  function print() {
    const w = window.open("", "_blank", "width=420,height=600")
    if (!w) return
    const esc = (s: string) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c] ?? c)
    w.document.write(
      `<html><head><title>${esc(t("Stay info"))}</title></head><body style="font-family:system-ui;padding:24px">` +
        `<h2>${esc(flow.reservation.guest_name)}</h2>` +
        lines.map(([k, v]) => `<p><b>${esc(k)}</b><br>${esc(v).replace(/\n/g, "<br>")}</p>`).join("") +
        `</body></html>`,
    )
    w.document.close()
    w.focus()
    w.print()
  }

  return (
    <div className="space-y-4">
      <dl className="divide-y divide-zinc-100 rounded-xl border border-zinc-200 bg-white px-4">
        {lines.map(([k, v]) => (
          <div key={k} className="flex items-baseline justify-between gap-3 py-2">
            <dt className="flex items-center gap-1.5 text-sm text-zinc-500">
              {k === t("Wi-Fi") && <Wifi className="size-4" aria-hidden />}
              {translateUI(k)}
            </dt>
            <dd className="whitespace-pre-line text-end text-base font-medium text-zinc-900">{v}</dd>
          </div>
        ))}
      </dl>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" onClick={print}>
          <Printer className="size-4" aria-hidden /> {t("Print")}
        </Button>
        {phone && (
          <a
            href={`https://wa.me/${phone}?text=${encodeURIComponent(text)}`}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 bg-white px-4 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
          >
            <MessageCircle className="size-4" aria-hidden /> {t("Send on WhatsApp")}
          </a>
        )}
      </div>
    </div>
  )
}


/** The currency the tax invoice goes out in: the pack's offer, its proposal
 *  picked until the desk picks another, and the note of the one picked (the
 *  rate it goes out with). The pack writes the words. */
function InvoiceCurrencyChoice(props: {
  offer: InvoiceCurrency
  picked: string
  onPick: (code: string) => void
}) {
  const { t } = useT()
  const title = props.offer.title || t("Invoice currency")
  const note = props.offer.options.find((o) => o.code === props.picked)?.note
  return (
    <div className="rounded-xl border border-zinc-200 bg-white p-3" data-testid="checkin-invoice-currency">
      <span className="mb-1 block text-xs font-medium text-zinc-500">{title}</span>
      {props.offer.text && <p className="mb-2 text-sm text-zinc-600">{props.offer.text}</p>}
      <div className="flex flex-wrap items-center gap-2" role="radiogroup" aria-label={title}>
        {props.offer.options.map((o) => (
          <button
            key={o.code}
            type="button"
            role="radio"
            aria-checked={props.picked === o.code}
            onClick={() => props.onPick(o.code)}
            className={cn(
              "rounded-lg border px-3 py-1.5 text-sm",
              props.picked === o.code
                ? "border-brand-600 bg-brand-50 font-medium text-brand-800"
                : "border-zinc-300 bg-white text-zinc-700",
            )}
          >
            {o.label}
          </button>
        ))}
      </div>
      {note && <p className="mt-2 text-sm text-zinc-600" data-testid="checkin-invoice-currency-note">{note}</p>}
    </div>
  )
}
