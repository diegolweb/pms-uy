import { Fragment, useCallback, useEffect, useRef, useState } from "react"
import { ArrowLeft, ArrowRightLeft, Check, Copy, Download, Link2, Printer, Trash2, X } from "lucide-react"
import { invoiceFileName, printAs, usePrinting } from "../lib/invoiceFile"
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom"
import { call, CHARGED_BEFORE, forget, forgetShown, getCurrentProperty, landedMeanwhile, newIdempotencyKey, OTHER_PAID_BEFORE, PAID_BEFORE, postOnce, REFUNDED_BEFORE } from "../lib/api"
import { useToldInSight } from "../lib/toldInSight"
import { subscribeRealtime, useChangedHere } from "../lib/realtime"
import EditableNationality from "../components/EditableNationality"
import LinkedRecords from "../components/LinkedRecords"
import AllowanceRequests from "../components/AllowanceRequests"
import FolioDiscount from "../components/FolioDiscount"
import { pickedRate } from "../lib/pickedRate"
import { loadTillRates, rateText, rateUnbroken, type TillRate } from "../lib/secondCurrency"
import { RateUsed } from "../components/ShownMoney"
import ChangeCompany from "../components/ChangeCompany"
import FiscalDocuments, { type FiscalDocumentsData } from "../components/FiscalDocuments"
import { EmailPaymentLink } from "../components/DepositPanel"
import PaymentLinks, { markLinkSent, openLink, type PaymentLinkRow } from "../components/PaymentLinks"
import { loadLocale, sellsAlcohol, taxRates, fmtAmount, withCur } from "../lib/money"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { useAuth } from "../lib/auth"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { cur, locale, taxLabel, useLocale } from "../lib/money"
import { chargeTypes } from "../lib/deskPanel"
import { useT, useTIn, t as translate } from "../lib/i18n"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../components/ui/card"
import { CardNetworkPicker } from "../components/CardNetworkPicker"
import { cardArgs, cardProblem, isCard } from "../lib/cardNetwork"
import { listDate, listStamp } from "../lib/localDates"
import { shownDate } from "../lib/shownDates"
import VirtualCardCheck, { VirtualCardAsk, asksWhose, isCardMode, VIRTUAL_CARD_KEY, virtualCardMode } from "../components/VirtualCardCheck"
import { chargeText as lineText } from "../lib/chargeText"


const inr = (n: unknown) =>
  fmtAmount(n ?? 0)

interface InvoiceData {
  /** the bill is printed in: the booking's, else the hotel's */
  language?: string
  /** the open bill of a guest in house, as it will stand at check-out; null for any other */
  at_checkout?: { due: number; credit: number } | null
  /** the payments money can still go back against */
  refundable?: { row: string; reference: string | null; mode: string; posting_date: string; left: number
    /** paid in another currency: which, and the rate it came in at */
    currency?: string | null; rate?: number | null
    /** what goes back to the platform's virtual card: it was charged more than it pays for */
    over?: number
    /** the platform's virtual card's, not the guest's: never proposed, but the desk may choose it */
    card?: boolean }[]
  folio: {
    name: string
    property?: string
    status: "Open" | "Closed"
    folio_type?: string
    invoice_number: string | null
    guest_name: string
    charges: {
      name: string
      posting_date: string
      charge_type: string
      description: string
      allowance_serial?: string | null
      /** on a void's reversal line: the line it reverses (both stay on the bill) */
      reversal_of?: string | null
      void_reason?: string | null
      voided_by?: string | null
      amount: number
      gst_rate: number
      gst_amount: number
      total: number
    }[]
    payments: {
      payment_kind?: string | null
      posting_date: string
      mode: string
      amount: number
      reference: string | null
      card_network?: string | null
      card_last4?: string | null
      currency?: string | null
      fx_amount?: number | null
      exchange_rate?: number | null
    }[]
    charges_total: number
    tax_total: number
    grand_total: number
    payments_total: number
    balance: number
  }
  property: {
    name: string
    legal_name: string | null
    logo_url: string | null
    address: string
    state: string | null
    gstin: string | null
    phone: string | null
    email: string | null
    sac: string | null
    place_of_supply: string | null
    tax_id_label?: string
    /** the pack's line on how tax is shown (India: GST inclusive) */
    tax_note?: string
  }
  /** an Account folio (raised on a company's AR account) has no stay:
   *  only reservation (null) and company come back */
  stay: {
    reservation: string | null
    status?: string
    check_in: string
    check_out: string
    arrival: string | null
    departure: string | null
    nights: number
    adults: number
    children: number
    pax: number
    meal_plan: string | null
    room_type: string | null
    room: string | null
    company: string | null
    group_booking: string | null
    booked_by_name: string | null
    booked_by_phone: string | null
    contact_preference: string | null
    /** the channel, when its virtual card pays this stay (HR-461g): a payment here may be charged to it */
    virtual_card?: string | null
    /** what may be charged to that card now */
    virtual_card_due?: number
    /** the guest left with that card not charged and paid it themselves: it is charged on this bill, invoiced or not */
    card_left?: boolean
    /** what goes back to the guest before that card, which did not go through */
    refund_now?: number
    /** what is left for the guest to pay without it; null on any other stay, and on a bill that is not the one it is charged on */
    guest_due?: number | null
  }
  gst_summary: {
    rate: number
    taxable: number
    cgst: number
    sgst: number
    total_tax: number
  }[]
  bill_to: { name: string; gstin: string | null } | null
  /** The document's own identity: a bill before settlement is provisional
   *  and says so; only a closed folio carries an invoice number. */
  /** What the tax authority requires on the bill - ZATCA's QR code and
   *  bilingual title in Saudi Arabia; null elsewhere. */
  statutory?: {
    title_ar: string
    qr_image: string
    uuid: string
    icv: number
    status: string
  } | null
  /** The tax receipt someone else issues (Uruguay's CFE), open or settled:
   *  the desk's card, never the printed block above. null elsewhere. */
  fiscal_documents?: FiscalDocumentsData | null
  document: {
    title: string
    title_local?: string | null
    is_final: boolean
    number: string
    date: string
    amount_in_words: string
    footer: string | null
    /** the same three in the desk's language; the ones above, in the guest's */
    screen?: { title: string; amount_in_words: string; footer: string | null }
    invoice_footer?: string | null
    /** null when the country has no per-line service code */
    service_code_label: string | null
  }
  /** Charges with the service code the tax authority expects per LINE -
   *  a room night, a restaurant cover and a laundry bag are three
   *  different supplies and can't share one code. */
  lines: {
    row: string
    posting_date: string
    charge_type: string
    description: string | null
    qty: number
    rate: number
    amount: number
    gst_rate: number
    gst_amount: number
    total: number
    service_code: string | null
  }[]
  /** {row: what the line says on the bill}: the lines add up to the bill's total (folio.shown_line_totals) */
  shown_totals?: Record<string, number>
  guest: {
    guest_id?: string
    name: string
    phone: string | null
    email: string | null
    nationality: string | null
    address: string
    id_type: string | null
  }
  summary_by_head: {
    head: string
    amount: number
    tax: number
    total: number
    lines: number
    service_code: string | null
  }[]
  tax_summary: {
    rate: number
    taxable: number
    total_tax: number
    parts: { label: string; rate: number; amount: number }[]
  }[]
}

const CHARGE_TYPES = [
  "Food & Beverage", "Minibar", "Laundry", "Spa", "Taxi",
  "Early Check-in", "Late Checkout", "Pet Charge", "Stolen / Damaged Items", "Misc",
]

const inputCls =
  "rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

interface SiblingFolio {
  name: string
  folio_type: string
  status: string
  invoice_number?: string | null
  balance: number
  grand_total: number
  payments_total: number
  /** a guest's own bill in a shared room, made out to them */
  bill_to_name?: string | null
  /** the company a Company or Group bill goes to */
  company?: string | null
  /** a Group bill of no company and no main room: what is paid on it pays every room */
  pays_rooms?: boolean
}

/** kamra.payments.gateway_refunds: the payments of a folio its property's
 *  gateway posted and can still give (part of) back, with what is left of
 *  each. Empty when the gateway gives nothing back. */
interface GatewayRefundable {
  gateway: string | null
  payments: { reference: string; amount: number; left: number }[]
}

/** How many refunds of one gateway payment a folio carries - the rows the
 *  gateway posts as "refund:<payment>:<id>" or "chargeback:<payment>", read
 *  as kamra.payments.refunded_for_payment reads them. */
function gatewayRefundsOf(payments: InvoiceData["folio"]["payments"], reference: string) {
  return payments.filter((p) => {
    const ref = p.payment_kind === "Refund" ? p.reference ?? "" : ""
    const rest = ref.includes(":") ? ref.slice(ref.indexOf(":") + 1) : ""
    return rest === reference || rest.startsWith(`${reference}:`)
  }).length
}

/** A distinct label per folio. Extras get numbered when there's more than
 *  one. Any other type that repeats (Settle & continue stay closes the Guest
 *  folio and opens a fresh one) names the settled one by its invoice number,
 *  and numbers open ones that still share a type. */
function folioLabel(siblings: SiblingFolio[], s: SiblingFolio, tr: (s: string, v?: Record<string, string | number>) => string) {
  if (s.bill_to_name) return s.bill_to_name
  const same = siblings.filter((x) => x.folio_type === s.folio_type)
  if (s.folio_type === "Extra") {
    if (same.length <= 1) return tr("Extra")
    return tr("Extra {n}", { n: same.findIndex((x) => x.name === s.name) + 1 })
  }
  // a company bill names its company: a group member can carry its own
  // company's bill next to the group's
  const type = s.company ? `${tr(s.folio_type)} · ${s.company}` : tr(s.folio_type)
  if (same.length <= 1) return type
  if (s.status === "Closed")
    return s.invoice_number ? `${type} · ${s.invoice_number}` : tr("{type} · settled", { type })
  const open = same.filter((x) => x.status !== "Closed")
  if (open.length <= 1) return type
  return `${type} ${open.findIndex((x) => x.name === s.name) + 1}`
}
const isEmptyFolio = (s: SiblingFolio) =>
  !s.grand_total && !s.payments_total

/** One labelled fact on the printed bill - label and value stay on the
 *  same line so the header block reads as a form, not a paragraph. */
function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex gap-2">
      <dt className="w-24 shrink-0 text-zinc-500">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  )
}

/** Kamra Verify: check the bill-to tax ID before the invoice goes out.
 *  Offered where the country pack has it (India: GSTIN); paid per check
 *  from the Kamra Connect wallet. */
function VerifyTaxId({ taxId, name }: { taxId: string; name: string }) {
  const { t } = useT()
  const [busy, setBusy] = useState(false)
  const [res, setRes] = useState<{ ok: boolean; text: string } | null>(null)
  return (
    <span className="print:hidden">
      {" "}
      <button type="button" disabled={busy}
        className="text-xs font-medium text-brand-700 hover:underline disabled:opacity-50"
        title={t("Kamra Verify checks this tax ID with the tax network. Charged per check to your Kamra Connect wallet.")}
        onClick={async () => {
          setBusy(true); setRes(null)
          try {
            const r = await call<{ valid: boolean; legal_name: string; status: string; charged: number }>(
              "kamra.api.verify_tax_id",
              { property: getCurrentProperty(), tax_id: taxId, business_name: name })
            setRes({
              ok: r.valid && (r.status || "").toLowerCase() === "active",
              text: `${r.valid ? r.legal_name || t("Valid") : t("Not a valid tax ID")}${r.status ? ` · ${r.status}` : ""} · ${withCur(r.charged)}`,
            })
          } catch (e) {
            setRes({ ok: false, text: serverError(e) })
          } finally {
            setBusy(false)
          }
        }}>
        {busy ? t("Checking…") : t("Verify")}
      </button>
      {res && <span className={`ml-1 text-xs ${res.ok ? "text-emerald-700" : "text-red-700"}`}>{translate(res.text)}</span>}
    </span>
  )
}

export default function FolioView() {
  const desk = useT()
  const { t, tn } = desk
  const { name } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState<InvoiceData | null>(null)
  // the bill: the desk works on it in its own language, the guest reads the paper in theirs
  const paper = useTIn(data?.language)
  const printing = usePrinting()
  const { t: g, tn: gn, lang } = printing ? paper : desk
  // what Kamra wrote on a line, with its night and amount in the bill's language (lib/chargeText)
  const paperLine = { date: (d: string) => listDate(d, lang), money: (n: number) => withCur(inr(n)) }
  const [siblings, setSiblings] = useState<SiblingFolio[]>([])
  const [error, setError] = useState<string | null>(null)
  const told = useToldInSight(error)
  // the bill itself would not load (another property's folio, a lost connection): said, never "Loading…" for ever
  const [loadError, setLoadError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  // the hand-posted charge types: the property's desk panel may keep fewer (Uruguay: no food, minibar,
  // laundry...); its first is the preset, never a type the list leaves out
  const [charge, setCharge] = useState({
    charge_type: chargeTypes(CHARGE_TYPES)[0], description: "", amount: "", gst_rate: "",
    is_alcohol: false,
  })
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [voidFor, setVoidFor] = useState<string | null>(null)
  const [voidReason, setVoidReason] = useState("")
  const [partVal, setPartVal] = useState("")
  // ways to pay follow the country pack; Payment Link is the gateway, anywhere
  const loc = useLocale()
  const types = chargeTypes(CHARGE_TYPES, loc.desk_panel)
  // a type the list does not offer (the locale came after the first render) goes as its first
  const chargeType = types.includes(charge.charge_type) ? charge.charge_type : types[0]
  const PAY_MODES = [...loc.payment_modes, "Payment Link"]
  const [payment, setPayment] = useState({
    mode: locale().payment_modes[0] ?? "Cash",
    amount: "",
    reference: "",
    network: "",
    last4: "",
    kind: "Payment",
    currency: "",
  })
  // one key per Record press; reused on retry (#550)
  // foreign currencies the server converts a payment in today; "" = the hotel's own currency
  const [fxRates, setFxRates] = useState<TillRate[]>([])
  const [showIn, setShowIn] = useState("")
  const [shown, setShown] = useState<{
    currency: string; rate: number; rate_date: string; home_currency: string
    rate_source: string | null; source_date: string | null; symbol: string
    last_kept: boolean; grand_total: number; balance: number
  } | null>(null)
  useEffect(() => {
    loadTillRates().then(setFxRates, () => setFxRates([]))
  }, [])
  const fx = fxRates.find((r) => r.currency === payment.currency)
  const fxRate = fx?.buy_rate
  const payModes = fxRate ? PAY_MODES.filter((m) => m === "Cash" || m === "Bank Transfer") : PAY_MODES
  // a card payment charged to the platform's virtual card carries its mark (HR-461g); «Record payment»
  // of a virtual-card row in Today opens the bill with it ticked
  const [searchParams] = useSearchParams()
  const fromCardRow = searchParams.get("virtual_card") === "1"
  const [toCard, setToCard] = useState(fromCardRow)
  const cardProposed = useRef<string | null>(null)  // the bill it was proposed on
  const cardChannel = payment.kind === "Security Deposit" || fxRate ? null : data?.stay?.virtual_card
  const toVirtualCard = !!cardChannel && toCard && isCardMode(payment.mode, loc)
  // a card payment of just the card's part, unticked: whose card it was is asked first (D-HR-169)
  const [askWhose, setAskWhose] = useState(false)
  const asCard = useRef(false)  // the form as it stands, for the next time the bill is read
  asCard.current = toVirtualCard
  // the keys of the charge, payment or refund asked for and not answered yet (keyFor)
  const unanswered = useRef<Record<string, string>>({})
  // what reading the bill again leaves in the payment's form instead of proposing what is owed: what the desk typed, or
  // nothing (it was already recorded). Until a payment is recorded, another currency is picked or another bill is opened
  const formKeeps = useRef<{ bill: string; amount: "typed" | "empty" } | null>(null)
  const [refund, setRefund] = useState<{ amount: string; mode: string; reason: string; row: string; currency: string } | null>(null)
  const [showCancel, setShowCancel] = useState(false)
  const [cancelReason, setCancelReason] = useState("")
  const [allowance, setAllowance] = useState({ amount: "", reason: "", gst_rate: "0", reason_code: "" })
  const [adjustCodes, setAdjustCodes] = useState<{ name: string; description: string }[]>([])
  const [allowanceNote, setAllowanceNote] = useState<string | null>(null)
  const [allowanceKey, setAllowanceKey] = useState(0)
  // a manager's own allowance is signed with their PIN, asked when needed
  const [allowancePin, setAllowancePin] = useState<string | null>(null)
  const [panel, setPanel] = useState<"company" | "share" | null>(null)
  const [shares, setShares] = useState<Record<string, string>>({})
  const { ensureUnlocked, status: pinStatus } = useCashierAuth()
  // Correct charged nights: Finance / Hotel Admin, when the property's
  // rate-change policy allows it (the dry run refuses otherwise)
  const { roles } = useAuth()
  const canCorrect = roles.some((r) =>
    ["Finance", "Hotel Admin", "System Manager", "Administrator"].includes(r))
  const [toCorrect, setToCorrect] = useState<
    { date: string; charged: number; new: number }[]>([])
  const [correction, setCorrection] = useState({ reason: "", pin: "" })
  // Refund through the gateway (kamra.payments.refund_via_gateway): Front
  // Desk / Finance, on a payment the gateway posted. It posts nothing: the
  // Refund row arrives when the gateway reports the refund.
  const canGatewayRefund = roles.some((r) =>
    ["Finance", "Front Desk", "Hotel Admin", "System Manager", "Administrator"].includes(r))
  const [refundable, setRefundable] = useState<GatewayRefundable | null>(null)
  // the form open on one payment; its key makes a retry of the same refund
  // a replay on the server, never a second refund
  const [gwRefund, setGwRefund] = useState<{
    reference: string; amount: string; reason: string; key: string; error: string | null
  } | null>(null)
  const [gwAsking, setGwAsking] = useState(false)
  // HR-419: the payment link just created here, with "Send by email" next to it
  const [payLink, setPayLink] = useState<{ folio: string; url: string; link_id: string } | null>(null)
  const [linkCopied, setLinkCopied] = useState(false)
  // HR-429: the amount for a new link (the balance by default) and the folio's links
  const [linkForm, setLinkForm] = useState<{ folio: string; amount: string } | null>(null)
  const [folioLinks, setFolioLinks] = useState<PaymentLinkRow[]>([])
  const [linksKey, setLinksKey] = useState(0)
  // the key of each payment's refund not answered yet, kept if its form is closed and opened again, and how many
  // refunds of each amount asked with it the bill had, counting those answered and still on their way (gwDue):
  // with one more, it arrived, and the next one is another
  const gwUnanswered = useRef<Record<string, { key: string; had: Record<string, number> }>>({})
  const gwDue = useRef<Record<string, number>>({})  // "reference amount" -> the refunds of it the bill has or will have
  const gwAskingNow = useRef(false)  // two presses before a re-render ask once
  // refunds asked and not on the folio yet: payment reference -> how many
  // refund rows of it the folio will have once the gateway reports them
  const [gwWaiting, setGwWaiting] = useState<Record<string, number>>({})
  const [gwNote, setGwNote] = useState<string | null>(null)
  const gwTold = useToldInSight(gwNote)

  const load = useCallback(() => {
    let got = false
    if (name)
      call<InvoiceData>("kamra.api.folio_invoice", { folio: name })
        .then((d) => {
          got = true
          setLoadError(null)
          setData(d)
          forgetShown(unanswered, [...d.folio.charges, ...d.folio.payments])
          const siblingsOf = () => d.stay.reservation
            ? call<SiblingFolio[]>("kamra.api.reservation_folios", { reservation: d.stay.reservation })
            : []
          const keeps = formKeeps.current?.bill === name ? formKeeps.current.amount : null
          if (keeps === "typed") return siblingsOf()
          // the virtual card's part is asked first, on its own: it opens with a card, not with cash, and marked as charged
          // to it, or check-out would ask for it again (once a payment: then it is the desk's pick). The rest is the guest's
          const card = d.stay.virtual_card_due ?? 0
          const cardAsked = card > 0 && (fromCardRow || d.stay.guest_due != null)
          const first = cardAsked && cardProposed.current !== name
          const guest = d.stay.guest_due ?? d.folio.balance
          // the balance prefill is home money; a foreign amount is typed in. Money in the
          // guest's favour is not a payment: the amount is left for the desk to type
          const due = cardAsked && (first || asCard.current || !(guest > 0)) ? card : guest
          setPayment((p) => {
            const currency = first ? "" : p.currency  // a card is charged in the hotel's
            return { ...p, currency, amount: currency || keeps === "empty" || !(due > 0) ? "" : String(due) }
          })
          if (first) {
            cardProposed.current = name
            setToCard(true)
            void loadLocale().then((l) => setPayment((p) => ({ ...p, mode: virtualCardMode(l) ?? p.mode })))
          } else if (!cardAsked) {
            setToCard(false)
            if (cardProposed.current && asCard.current)  // the card paid its part
              setPayment((p) => ({ ...p, mode: locale().payment_modes[0] ?? p.mode }))
            cardProposed.current = null
          }
          return siblingsOf()
        })
        .then((s) => s && setSiblings(s))
        .catch((e) => {
          setError(serverError(e))
          if (!got) setLoadError(serverError(e))
        })
  }, [name, fromCardRow])

  useEffect(() => {
    formKeeps.current = null
    load()
  }, [load])
  useChangedHere(load)  // paid or changed on its booking, open over the bill: never the old balance to charge again
  useEffect(() => {
    call<{ name: string; description: string }[]>("kamra.ledger.list_reason_codes", { category: "Adjust" })
      .then(setAdjustCodes).catch(() => {})
  }, [])

  // what the gateway can give back, again after every reload of the folio
  const folioStatus = data?.folio.status
  useEffect(() => {
    if (!name || !canGatewayRefund || folioStatus !== "Open") return setRefundable(null)
    call<GatewayRefundable>("kamra.payments.gateway_refunds", { folio: name })
      .then(setRefundable)
      .catch(() => setRefundable(null))
  }, [name, canGatewayRefund, folioStatus, data])

  // a refund asked: re-fetch on this folio's live pings (polling when the
  // socket is down) until the gateway's Refund row is in, for a while at most
  const gwListening = Object.keys(gwWaiting).length > 0
  useEffect(() => {
    if (!gwListening || !name) return
    const stop = subscribeRealtime(load, {
      filter: (e) => e.doctype === "Folio" && e.name === name,
      fallbackMs: 5000,
    })
    const giveUp = setTimeout(stop, 15 * 60_000)
    return () => {
      clearTimeout(giveUp)
      stop()
    }
  }, [gwListening, load, name])
  const shownPayments = data?.folio.payments
  useEffect(() => {
    if (!shownPayments || !gwListening) return
    const still = Object.fromEntries(Object.entries(gwWaiting).filter(
      ([reference, rows]) => gatewayRefundsOf(shownPayments, reference) < rows))
    if (Object.keys(still).length === Object.keys(gwWaiting).length) return
    setGwWaiting(still)
    if (!Object.keys(still).length) setGwNote(null)
  }, [shownPayments, gwWaiting, gwListening])

  const balanceNow = data?.folio.balance
  useEffect(() => {
    if (!showIn || !name) return setShown(null)
    call<NonNullable<typeof shown>>("kamra.ledger.folio_in_currency", { folio: name, currency: showIn })
      .then(setShown)
      .catch((e) => { setShown(null); setError(serverError(e)) })
  }, [showIn, name, balanceNow])

  const stayRes = data?.stay.reservation
  const grand = data?.folio.grand_total
  useEffect(() => {
    if (!canCorrect || !stayRes) return
    call<{ nights: { date: string; charged: number; new: number }[] }>(
      "kamra.api.correct_charged_nights", { reservation: stayRes, dry_run: 1 })
      .then((r) => setToCorrect(r.nights))
      .catch(() => setToCorrect([]))  // policy off or nothing charged
  }, [canCorrect, stayRes, grand])

  const [rates, setRates] = useState<number[]>(taxRates())
  useEffect(() => {
    loadLocale().then((l) => {
      setRates(l.tax_rates)
      // start on a rate this country allows: its F&B rate if listed, else its first
      const listed = l.tax_rates.map(String)
      const start = l.fnb_tax_rate != null && listed.includes(String(l.fnb_tax_rate))
        ? String(l.fnb_tax_rate)
        : listed[0] ?? ""
      setCharge((c) => (listed.includes(c.gst_rate) ? c : { ...c, gst_rate: start }))
    })
  }, [])
  // a hotel that charges no tax (its only rate is 0%) gets no tax pickers
  const noTax = rates.length === 1 && Number(rates[0]) === 0
  // the rate the server will put on this charge when it is food & beverage
  // (same words and rate as kamra.api._resolve_charge_gst); null = the
  // picked rate applies
  const fnbWords = loc.fnb_charge_words ?? []
  const chargeText = `${chargeType} ${charge.description}`.toLowerCase()
  const fixedRate: number | null =
    !charge.is_alcohol && loc.fnb_tax_rate != null && fnbWords.some((w) => chargeText.includes(w))
      ? Number(loc.fnb_tax_rate)
      : null
  // the rate the list shows ("" until picked) is the rate that is sent
  const shownRate = pickedRate(charge.gst_rate, rates)

  /** Params helper kept for call sites; unlock happens in act(). */
  const withPin = (params: Record<string, unknown>) => params

  async function act(fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      if (pinStatus?.required) await ensureUnlocked()
      await fn()
      load()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  function removeFolio(target: SiblingFolio) {
    act(async () => {
      await call("kamra.api.delete_folio", { folio: target.name })
      if (target.name === name) {
        const guest = siblings.find((s) => s.folio_type === "Guest")
        navigate(
          guest ? `/billing/${encodeURIComponent(guest.name)}` : "/billing",
        )
      }
    })
  }

  // what a refund in another currency hands back, worked out by the server with the
  // refund's own split and rates (kamra.api.refund_fx_preview): what it reads is what is recorded
  const [refundFx, setRefundFx] = useState<{ fx_amount: number; last_kept: boolean } | null>(null)
  const refundAsk = refund && refund.currency && Number(refund.amount) > 0 && ["Cash", "Bank Transfer"].includes(refund.mode)
    ? { folio: data?.folio.name ?? name, amount: Number(refund.amount), currency: refund.currency, mode: refund.mode,
        ...(refund.row ? { payment_row: refund.row } : {}) }
    : null
  const refundAskKey = refundAsk ? JSON.stringify(refundAsk) : ""
  useEffect(() => {
    setRefundFx(null)
    if (!refundAskKey) return
    let live = true
    const timer = setTimeout(() => {
      call<{ currency: string; fx_amount: number; last_kept: boolean }>("kamra.api.refund_fx_preview", JSON.parse(refundAskKey))
        .then((r) => { if (live) setRefundFx(r) })
        .catch(() => { if (live) setRefundFx(null) })
    }, 300)
    return () => { live = false; clearTimeout(timer) }
  }, [refundAskKey])

  if (!data && loadError)
    return (
      <p role="alert" className="mx-auto my-10 max-w-xl rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-center text-sm text-rose-700">
        {translate(loadError)}
      </p>
    )
  if (!data || !paper.ready)
    return <p className="py-10 text-center text-sm text-zinc-400">{t("Loading…")}</p>

  const { folio, property, stay, gst_summary } = data

  /** Record the payment in the form: `card`, the desk's answer to whose card it was (VirtualCardAsk). */
  const recordPayment = (card?: boolean) => {
    const marked = toVirtualCard || card === true
    void act(async () => {
      const asked = withPin({
        folio: folio.name,
        mode: payment.mode,
        kind: payment.kind,
        amount: Number(payment.amount),
        reference: payment.reference || undefined,
        currency: payment.currency || undefined,
        ...cardArgs(payment.mode, payment.network, payment.last4),
        ...(card === false ? { guest_card: 1 } : {}),
      })
      const mark = marked ? VIRTUAL_CARD_KEY : ""
      if (await landedMeanwhile(unanswered, asked, mark, async () =>
        (await call<InvoiceData>("kamra.api.folio_invoice", { folio: folio.name })).folio.payments)) {
        formKeeps.current = { bill: folio.name, amount: "typed" }
        return setError(OTHER_PAID_BEFORE)
      }
      const { before } = await postOnce(unanswered, "kamra.api.add_folio_payment", asked, mark)
      forget(unanswered, asked, mark)
      formKeeps.current = before ? { bill: folio.name, amount: "empty" } : null
      if (before) {
        setError(PAID_BEFORE)
        setPayment((p) => ({ ...p, amount: "", reference: "" }))
      }
      // the card details belong to that payment: the next one starts blank
      setPayment((p) => ({ ...p, network: "", last4: "" }))
      if (!marked) cardProposed.current = null  // the card's part, while it is left, is proposed again
    })
  }
  const doc = printing ? data.document : data.document && { ...data.document, ...data.document.screen }
  // a saved PDF is named after who the bill is made out to and its date
  const fileName = invoiceFileName(data.bill_to?.name ?? data.guest?.name ?? folio.guest_name, doc?.date)
  const printCopy = () => {
    void call("kamra.ledger.record_folio_reprint", {
      folio: folio.name,
      document: folio.invoice_number ? "Guest Folio" : "Proforma",
    }).finally(() => printAs(fileName))
  }
  // the server sends charges enriched with their service code; fall back
  // to the raw folio rows so a cached older payload still renders
  const lines = data.lines ?? folio.charges.map((c) => ({ ...c, row: c.name, qty: 1, rate: c.amount, service_code: null }))
  const taxRows = data.tax_summary ?? []
  // a bill with no tax on any line prints no tax columns or totals
  const taxed = Number(folio.tax_total) !== 0 ||
    folio.charges.some((c) => Number(c.gst_rate) !== 0 || Number(c.gst_amount) !== 0)
  const open = folio.status === "Open"
  // the guest left with the platform's virtual card to charge: its payment is recorded though the bill is invoiced
  const takesCard = Boolean(data.stay.card_left) && (data.stay.virtual_card_due ?? 0) > 0
  // a guest in house: the nights come one by one, so what counts is the bill at check-out
  const toPay = data.at_checkout ? data.at_checkout.due : Math.max(0, folio.balance)
  // `refund_now`: the bill owes the virtual card's part, which did not go through, and the guest is owed theirs
  const credit = Math.max(data.stay?.refund_now ?? 0, data.at_checkout ? data.at_checkout.credit : -folio.balance, 0)
  // a link is the guest's: while the platform's virtual card has its part to pay, never that part, nor what their own
  // money in Caja Mayor paid of theirs (guest_due), or the server refuses it
  const toLink = data.stay.virtual_card && data.stay.guest_due != null ? Math.min(toPay, data.stay.guest_due) : toPay
  // the gateway's own payments have their button on the line: here they go last
  const byGateway = (p: { reference: string | null }) =>
    Boolean(p.reference && refundable?.payments.some((r) => r.reference === p.reference))
  const toRefund = [...(data.refundable ?? [])].sort((a, b) => Number(byGateway(b)) - Number(byGateway(a)))
  // what is over on the platform's virtual card goes back to it whole, whatever the guest still owes
  const cardOver = toRefund.find((p) => (p.over ?? 0) > 0)
  // else the guest's newest payment, as the check-out sheet: set against the card's, it was asked for again
  const proposed = cardOver ?? toRefund.filter((p) => !p.card).at(-1) ?? toRefund.at(-1)
  const against = (p: (typeof toRefund)[number]) => ({
    row: p.row,
    amount: String(p.over || Math.min(p.left, credit)),
    mode: byGateway(p) ? "Bank Transfer" : p.mode === "Foreign Cash" ? "Cash" : p.mode,
    currency: (!byGateway(p) && p.currency) || "",
  })
  // the currencies a refund can go back in: the payment's own, at the rate it came in at, and today's
  const refundCurrencies = refund && ["Cash", "Bank Transfer"].includes(refund.mode)
    ? [...new Set([toRefund.find((p) => p.row === refund.row)?.currency, ...fxRates.map((r) => r.currency)])]
        .filter((c): c is string => Boolean(c))
    : []
  const refundIn = refund && refundCurrencies.includes(refund.currency) ? refund.currency : ""
  const refundRate = refundFx?.last_kept ? fxRates.find((r) => r.currency === refundIn) : undefined

  const gwBackOf = (reference: string, amount: number) => gatewayRefundsOf(
    folio.payments.filter((p) => Math.abs(Math.abs(Number(p.amount)) - amount) < 0.005), reference)
  function gwKey(reference: string) {
    const kept = gwUnanswered.current[reference]
    if (kept && Object.entries(kept.had).some(([amount, had]) => gwBackOf(reference, Number(amount)) > had)) {
      delete gwUnanswered.current[reference]
    }
    return gwUnanswered.current[reference]?.key ?? newIdempotencyKey()
  }

  /** Ask the gateway to give back (part of) one of its payments. One press,
   *  one request; a retry after a failure keeps the form's key, whatever the
   *  amount: real money leaves and the bill does not show it until the gateway
   *  reports it, so the server says what was asked before another one goes. */
  async function askGatewayRefund() {
    const ask = gwRefund
    if (!ask || gwAskingNow.current) return
    gwAskingNow.current = true
    setGwAsking(true)
    const kept = gwUnanswered.current[ask.reference]
    const pressedBefore = kept?.key === ask.key
    const amount = Number(ask.amount)
    const due = `${ask.reference} ${amount}`
    const had = (pressedBefore ? kept.had[amount] : undefined)
      ?? Math.max(gwBackOf(ask.reference, amount), gwDue.current[due] ?? 0)
    // the same form, as the desk left it while waiting
    const failed = (error: string, key = ask.key) =>
      setGwRefund((now) => (now && now.key === ask.key ? { ...now, error, key } : now))
    try {
      const out = await call<{ status: string; message?: string; idempotent_replay?: number }>(
        "kamra.payments.refund_via_gateway", {
          folio: folio.name, reference: ask.reference, amount,
          reason: ask.reason.trim(), idempotency_key: ask.key,
        })
      delete gwUnanswered.current[ask.reference]
      if (out?.status === "rejected") {
        // an earlier one had gone through and is told: asked again, this is another
        failed(out.message || t("That didn't go through. Please try again."), out.idempotent_replay ? newIdempotencyKey() : ask.key)
        if (out.idempotent_replay) load()
      } else {
        gwDue.current[due] = had + 1
        setGwRefund(null)
        setGwNote(pressedBefore && out?.idempotent_replay ? REFUNDED_BEFORE : out?.message || t("Requested"))
        setGwWaiting((w) => ({
          ...w,
          [ask.reference]: (w[ask.reference] ?? gatewayRefundsOf(folio.payments, ask.reference)) + 1,
        }))
        load()
      }
    } catch (e) {
      gwUnanswered.current[ask.reference] = { key: ask.key, had: { ...(pressedBefore ? kept.had : {}), [amount]: had } }
      failed(serverError(e))
    } finally {
      gwAskingNow.current = false
      setGwAsking(false)
    }
  }

  return (
    <div>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2 print:hidden">
        <Link
          to="/billing"
          className="inline-flex items-center gap-1 text-sm text-zinc-500 hover:text-zinc-800"
        >
          <ArrowLeft className="size-4" aria-hidden />
          {t("Billing")}
        </Link>
        <div className="flex flex-wrap gap-2">
          {siblings.length > 1 && (
            <div className="flex flex-wrap items-center gap-1 rounded-lg bg-zinc-100 p-1">
              {siblings.map((s) => {
                const active = s.name === folio.name
                const empty = isEmptyFolio(s)
                const canDelete =
                  empty && s.folio_type !== "Guest" && s.folio_type !== "Group"
                return (
                  <div
                    key={s.name}
                    className={
                      "group flex items-center rounded-md " +
                      (active ? "bg-white shadow-sm" : "")
                    }
                  >
                    <Link
                      to={`/billing/${encodeURIComponent(s.name)}`}
                      className={
                        "flex items-center gap-1.5 px-2.5 py-1 text-xs " +
                        (active
                          ? "font-medium text-zinc-800"
                          : "text-zinc-500 hover:text-zinc-800")
                      }
                    >
                      {folioLabel(siblings, s, t)}
                      <span
                        className={
                          "tabular-nums " +
                          (s.balance > 0 ? "text-amber-600" : "text-zinc-400")
                        }
                      >
                        {s.balance < 0 ? `${t("Advance")} ` : ""}{withCur(inr(Math.abs(s.balance)))}
                      </span>
                    </Link>
                    {canDelete && (
                      <button
                        aria-label={t("Delete empty {label} folio", { label: folioLabel(siblings, s, t) })}
                        title={t("Delete this empty folio")}
                        disabled={busy}
                        onClick={() => removeFolio(s)}
                        className="pr-1.5 text-zinc-300 hover:text-rose-500"
                      >
                        <X className="size-3.5" />
                      </button>
                    )}
                  </div>
                )
              })}
            </div>
          )}
          {open && toLink > 0 && loc.integrations.payment_gateways.length > 0 && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => setLinkForm({ folio: folio.name, amount: String(toLink) })}
              title={data.stay.contact_preference === "Booker" && data.stay.booked_by_name
                ? t("Creates a payment link for the balance and copies it: send it to who booked, {name}", {
                    name: data.stay.booked_by_name + (data.stay.booked_by_phone ? ` (${data.stay.booked_by_phone})` : "") })
                : data.stay.contact_preference === "Both" && data.stay.booked_by_name
                  ? t("Creates a payment link for the balance and copies it: send it to the guest and to who booked, {name}", {
                      name: data.stay.booked_by_name })
                  : t("Creates a payment link for the balance and copies it: send it to the guest")}
            >
              {t("Payment link")}
            </Button>
          )}
          {open && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() =>
                act(() =>
                  call("kamra.api.split_folio", {
                    reservation: data.stay.reservation,
                    folio_type: siblings.some((s) => s.folio_type === "Company")
                      ? "Extra"
                      : "Company",
                  }),
                )
              }
            >
              {t("Split folio")}
            </Button>
          )}
          {open && siblings.find((s) => s.folio_type === "Guest" && s.status === "Open")?.name === folio.name && (
            <Button
              variant="outline"
              disabled={busy}
              title={t("A separate bill for each guest sharing the room, in their own name")}
              onClick={() =>
                act(async () => {
                  await call("kamra.api.open_guest_bills", { reservation: data.stay.reservation })
                  setPanel("share")
                })
              }
            >
              {t("Bill each guest")}
            </Button>
          )}
          {open && data.stay.reservation && (
            <Button variant="outline" disabled={busy}
              onClick={() => setPanel(panel === "company" ? null : "company")}>
              {t("Change company")}
            </Button>
          )}
          {open &&
            data.stay.group_booking &&
            !siblings.some((s) => s.folio_type === "Group") && (
              <Button
                variant="outline"
                disabled={busy}
                title={t("One consolidated company bill across every room of the group")}
                onClick={() =>
                  act(() =>
                    call("kamra.api.group_master_folio", {
                      group_booking: data.stay.group_booking,
                    }),
                  )
                }
              >
                {t("Group folio")}
              </Button>
            )}
          <Button variant="outline" disabled={busy} onClick={() =>
              act(async () => {
                await call("kamra.ledger.generate_proforma", { folio: folio.name })
                printAs(fileName)
              })
            }>
            {t("Proforma")}
          </Button>
          {open && stay?.reservation ? (
            <Button variant="outline" disabled={busy}
              title={t("Post future room & tax ahead of night audit")}
              onClick={() =>
                act(() => call("kamra.ledger.force_advance_bill",
                  withPin({ reservation: stay.reservation, nights: "entire" })))
              }>
              {t("Advance bill")}
            </Button>
          ) : null}
          {!open && folio.invoice_number ? (
            <Button variant="outline" disabled={busy} onClick={() => {
              const amt = window.prompt(t("Credit note amount"))
              const reason = window.prompt(t("Reason"))
              if (!amt || !reason) return
              act(() => call("kamra.ledger.issue_credit_note",
                withPin({ folio: folio.name, amount: Number(amt), reason })))
            }}>
              {t("Credit note")}
            </Button>
          ) : null}
          <Button variant="outline" onClick={printCopy}>
            <Printer className="size-4" aria-hidden />
            {folio.invoice_number ? t("Print invoice") : t("Print folio")}
          </Button>
          {folio.invoice_number && (
            <Button
              variant="outline"
              title={`${t("Choose Save as PDF in the print dialog")} · ${fileName}.pdf`}
              onClick={printCopy}
            >
              <Download className="size-4" aria-hidden />
              {t("Download PDF")}
            </Button>
          )}
          {open &&
            folio.balance === 0 &&
            folio.charges.length > 0 && (
              <Button
                variant="outline"
                disabled={busy}
                title={translate("Interim invoice: freeze this paid folio and keep the stay running on a fresh one - for long stays settled every few days")}
                onClick={() =>
                  act(async () => {
                    const r = await call<{ new_folio: string }>(
                      "kamra.api.part_settle_folio",
                      withPin({ folio: folio.name }),
                    )
                    navigate(`/billing/${encodeURIComponent(r.new_folio)}`)
                  })
                }
              >
                {t("Settle & continue stay")}
              </Button>
            )}
          {!open && folio.invoice_number && folio.folio_type !== "Account" && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => setShowCancel((s) => !s)}
            >
              {t("Cancel invoice")}
            </Button>
          )}
          {open && (
            <Button
              disabled={busy}
              onClick={() =>
                act(() => call("kamra.api.close_folio", withPin({ folio: folio.name })))
              }
            >
              {t("Close & generate invoice")}
            </Button>
          )}
        </div>
      </div>

      {linkForm && linkForm.folio === folio.name && open && (
        <div className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-zinc-200 bg-white px-4 py-2.5 text-sm print:hidden">
          <label className="flex items-center gap-2">
            <span className="text-xs font-medium text-zinc-600">{t("Amount")}</span>
            <input
              className={`${inputCls} w-32`}
              type="number"
              min={0}
              step="0.01"
              inputMode="decimal"
              value={linkForm.amount}
              onChange={(e) => setLinkForm({ ...linkForm, amount: e.target.value })}
            />
          </label>
          <Button
            disabled={busy || !(Number(linkForm.amount) > 0)}
            onClick={() => {
              const prev = openLink(folioLinks)
              if (prev && !window.confirm(t("The previous link of {amt} will be annulled.", { amt: withCur(fmtAmount(prev.amount)) }))) return
              act(async () => {
                const r = await call<{ url: string; link_id: string }>("kamra.api.folio_payment_link", {
                  folio: folio.name,
                  amount: Number(linkForm.amount),
                })
                setPayLink({ folio: folio.name, url: r.url, link_id: r.link_id })
                setLinkForm(null)
                setLinksKey((k) => k + 1)
                // clipboard blocked: the link is in view below
                const copied = await navigator.clipboard.writeText(r.url).then(() => true, () => false)
                if (copied) await markLinkSent(r.link_id)
              })
            }}
          >
            {busy ? t("Creating…") : t("Create link for {amt}", { amt: withCur(fmtAmount(Number(linkForm.amount) || 0)) })}
          </Button>
          <Button variant="ghost" onClick={() => setLinkForm(null)}>
            {t("Cancel")}
          </Button>
        </div>
      )}

      <PaymentLinks
        className="mb-4 print:hidden"
        folio={folio.name}
        refreshKey={linksKey}
        onRows={setFolioLinks}
        onDeposit={() => load()}
        onAnnulled={(id) => setPayLink((p) => (p?.link_id === id ? null : p))}
      />

      {payLink && payLink.folio === folio.name && (
        <div
          data-testid="folio-payment-link"
          className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-zinc-200 bg-white px-4 py-2.5 text-sm print:hidden"
        >
          <Link2 className="size-4 shrink-0 text-zinc-400" aria-hidden />
          <a
            href={payLink.url}
            target="_blank"
            rel="noreferrer"
            className="min-w-0 flex-1 truncate text-brand-700 hover:underline"
          >
            {payLink.url}
          </a>
          <Button
            variant="outline"
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(payLink.url)
                setLinkCopied(true)
                setTimeout(() => setLinkCopied(false), 1500)
              } catch {
                return // clipboard blocked - the link is selectable
              }
              await markLinkSent(payLink.link_id).catch((e) => setError(serverError(e)))
              setLinksKey((k) => k + 1)
            }}
          >
            {linkCopied ? <Check className="size-4" aria-hidden /> : <Copy className="size-4" aria-hidden />}
            {linkCopied ? t("Copied") : t("Copy link")}
          </Button>
          <EmailPaymentLink key={payLink.link_id} linkId={payLink.link_id} folio={payLink.folio} onSent={() => setLinksKey((k) => k + 1)} />
          <Button variant="ghost" aria-label={t("Close")} title={t("Close")} onClick={() => setPayLink(null)}>
            <X className="size-4" aria-hidden />
          </Button>
        </div>
      )}

      {showCancel && !open && (
        <div className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-4 py-2.5 text-sm print:hidden">
          <span className="text-amber-800">
            {t("Cancel {invoice}? The number goes on the cancelled register and the folio reopens for correction.", {
              invoice: folio.invoice_number ?? "",
            })}
          </span>
          <input
            className="min-w-56 flex-1 rounded-lg border border-amber-300 bg-white px-3 py-1.5 text-sm"
            placeholder={t("Reason (required - goes on the record)")}
            value={cancelReason}
            onChange={(e) => setCancelReason(e.target.value)}
          />
          <Button
            variant="outline"
            disabled={busy || !cancelReason.trim()}
            onClick={() =>
              act(async () => {
                await call("kamra.api.cancel_invoice", withPin({
                  folio: folio.name,
                  reason: cancelReason.trim(),
                }))
                setShowCancel(false)
                setCancelReason("")
              })
            }
          >
            {t("Confirm cancel")}
          </Button>
        </div>
      )}

      {stay.reservation && (
        <div className="mb-4 print:hidden">
          <LinkedRecords doctype="Reservation" name={stay.reservation} refresh={data} />
        </div>
      )}

      {data.fiscal_documents && <FiscalDocuments data={data.fiscal_documents} />}

      {pinStatus?.required ? (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-200 bg-zinc-50 px-4 py-2 text-sm print:hidden">
          <span className="text-zinc-600">
            {pinStatus.unlocked
              ? t("Cashier unlocked - money actions are open for {n} minutes.", { n: pinStatus.unlock_minutes ?? 15 })
              : pinStatus.must_reset || !pinStatus.has_pin
                ? t("Set your cashier PIN to post payments and settle folios.")
                : t("Cashier PIN required for money actions.")}
          </span>
          {!pinStatus.unlocked ? (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => void ensureUnlocked().catch((e) => setError(serverError(e)))}
            >
              {pinStatus.must_reset || !pinStatus.has_pin ? t("Set PIN") : t("Unlock")}
            </Button>
          ) : null}
        </div>
      ) : null}
      {error && (
        <div ref={told} className="mb-4 scroll-my-20 rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700 print:hidden">
          {translate(error)}
        </div>
      )}
      {panel === "company" && data.stay.reservation && (
        <div className="mb-4 print:hidden">
          <ChangeCompany reservation={data.stay.reservation} current={data.stay.company}
            onCancel={() => setPanel(null)}
            onDone={() => { setPanel(null); load() }} />
        </div>
      )}
      {panel === "share" && open && (() => {
        const bills = siblings.filter((s) => s.bill_to_name && s.status === "Open" && s.name !== folio.name)
        const rows = selected.size
          ? folio.charges.filter((c) => selected.has(c.name))
          : folio.charges.filter((c) => ["Room", "Meal Plan", "Room Levy"].includes(c.charge_type) && c.amount > 0)
        const even = (100 / (bills.length + 1)).toFixed(2)
        const pct = (f: string) => shares[f] ?? even
        const total = bills.reduce((n, b) => n + Number(pct(b.name) || 0), 0)
        return (
          <div className="mb-4 space-y-2 rounded-lg border border-zinc-200 bg-white p-3 text-sm print:hidden">
            <p className="font-medium text-zinc-800">{t("Share charges with the other guests' bills")}</p>
            {bills.length === 0 ? (
              <p className="text-zinc-500">{t("Add the other guests' names to the stay, then press Bill each guest.")}</p>
            ) : (
              <>
                <p className="text-xs text-zinc-500">
                  {selected.size
                    ? t("{n} ticked line(s) are shared.", { n: rows.length })
                    : t("{n} room line(s) are shared. Tick lines on the bill to share others.", { n: rows.length })}
                </p>
                {bills.map((b) => (
                  <label key={b.name} className="flex items-center gap-2">
                    <span className="w-40 truncate">{b.bill_to_name}</span>
                    <input className={`${inputCls} w-20`} type="number" min={0} max={100}
                      value={pct(b.name)} onChange={(e) => setShares({ ...shares, [b.name]: e.target.value })} />
                    <span className="text-zinc-500">%</span>
                  </label>
                ))}
                <p className="text-xs text-zinc-500">
                  {t("This bill keeps {pct}%.", { pct: (100 - total).toFixed(2) })}
                </p>
                <div className="flex gap-2">
                  <Button variant="outline" disabled={busy || !rows.length || total >= 100}
                    onClick={() =>
                      act(async () => {
                        await call("kamra.api.share_folio_charges", {
                          from_folio: folio.name,
                          charge_rows: rows.map((c) => c.name),
                          to_folios: bills.map((b) => b.name),
                          shares: bills.map((b) => Number(pct(b.name))),
                        })
                        setSelected(new Set())
                        setPanel(null)
                      })
                    }>
                    {t("Share these charges")}
                  </Button>
                  <Button variant="ghost" onClick={() => setPanel(null)}>{t("Cancel")}</Button>
                </div>
              </>
            )}
          </div>
        )
      })()}

      {/* printable document */}
      <Card lang={lang} className="print:border-0 print:shadow-none">
        <CardContent className="py-6">
          <div className="mb-4 flex items-center justify-center gap-3">
            <span
              className={
                "rounded-full px-3 py-1 text-[11px] font-semibold uppercase tracking-[0.18em] " +
                (doc?.is_final
                  ? "bg-zinc-900 text-white"
                  : "border border-dashed border-amber-400 bg-amber-50 text-amber-700")
              }
            >
              {doc?.title ? g(doc.title) : (folio.invoice_number ? g("Invoice") : g("Provisional Bill"))}
              {doc?.title_local && (
                <>
                  <span aria-hidden className="mx-2 opacity-50">·</span>
                  <span dir="rtl" lang="ar" className="normal-case tracking-normal">
                    {doc.title_local}
                  </span>
                </>
              )}
            </span>
          </div>
          <div className="mb-6 flex flex-wrap items-start justify-between gap-4 border-b border-zinc-200 pb-5">
            <div className="flex items-start gap-3">
              {property.logo_url && (
                <img
                  src={property.logo_url}
                  alt=""
                  className="h-12 w-12 shrink-0 rounded object-contain"
                  onError={(e) => {
                    ;(e.target as HTMLImageElement).style.display = "none"
                  }}
                />
              )}
              <div>
                <h1 className="text-xl font-semibold">
                  {property.legal_name || property.name}
                </h1>
                {property.legal_name &&
                  property.legal_name !== property.name && (
                    <p className="text-sm text-zinc-500">{property.name}</p>
                  )}
                <p className="text-sm text-zinc-500">{property.address}</p>
                <p className="text-sm text-zinc-500">
                  {property.gstin && (
                    <>
                      {g(property.tax_id_label ?? "Tax ID")}:{" "}
                      <span className="font-medium">{property.gstin}</span>{" "}
                      ·{" "}
                    </>
                  )}
                  {property.phone}
                </p>
              </div>
            </div>
            <div className="text-right">
              <p className="font-mono text-lg font-semibold">
                {doc?.number ?? folio.invoice_number ?? folio.name}
              </p>
              <p className="text-sm text-zinc-500">
                {listDate(doc?.date, lang)}
              </p>
              {property.place_of_supply && (
                <p className="mt-1 text-xs text-zinc-500">
                  {g("Place of supply")}: {property.place_of_supply}
                </p>
              )}
              {!doc?.is_final && (
                <p className="mt-1 max-w-52 text-xs text-amber-700">
                  {g("Not a tax invoice yet - the number is issued when the folio is settled.")}
                </p>
              )}
              <Badge tone={open ? "amber" : "green"}>{g(folio.status)}</Badge>
            </div>
          </div>

          {data.bill_to && (
            <div className="mb-4 rounded-lg bg-zinc-50 px-4 py-2.5 text-sm">
              <span className="text-zinc-500">{g("Bill to")}: </span>
              <span className="font-medium">{data.bill_to.name}</span>
              {data.bill_to.gstin && (
                <span className="text-zinc-500">{" · "}{g(property.tax_id_label ?? "Tax ID")}{" "}{data.bill_to.gstin}</span>
              )}
              {data.bill_to.gstin && loc.integrations.verify_tax_id && (
                <VerifyTaxId taxId={data.bill_to.gstin} name={data.bill_to.name} />
              )}
            </div>
          )}
          {/* The facts a bill is expected to state - who, which room, how
              many people, on what plan, and for a foreign guest their
              nationality (the same field the police report needs). */}
          <dl className="mb-6 grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
            <Fact label={g("Guest")}>
              <span className="font-medium">
                {data.guest?.name ?? folio.guest_name}
              </span>
              {stay.company && (
                <span className="text-zinc-500"> · {stay.company}</span>
              )}
            </Fact>
            {stay.reservation && (<>
            <Fact label={g("Room")}>
              {stay.room ? stay.room.split("-").pop() : "-"}
              {stay.room_type && (
                <span className="text-zinc-500">
                  {" "}
                  · {stay.room_type.split("-").pop()}
                </span>
              )}
            </Fact>
            <Fact label={g("Stay")}>
              {listDate(stay.check_in, lang)} → {listDate(stay.check_out, lang)} · {gn(stay.nights, "{n} night", "{n} nights")}
            </Fact>
            <Fact label={g("Pax / plan")}>
              {stay.pax || stay.adults || "-"}
              {stay.children ? ` (${stay.adults}+${stay.children})` : ""}
              {stay.meal_plan && (
                <span className="text-zinc-500">
                  {" "}
                  · {stay.meal_plan.split("-").pop()}
                </span>
              )}
            </Fact>
            {(stay.arrival || stay.departure) && (
              <Fact label={g("In / out")}>
                {listStamp(stay.arrival, lang) || "-"}
                {" → "}
                {listStamp(stay.departure, lang) || "-"}
              </Fact>
            )}
            </>)}
            {data.guest?.guest_id && (
              <Fact label={g("Nationality")}>
                <EditableNationality
                  guestId={data.guest.guest_id}
                  lang={lang}
                  value={data.guest.nationality}
                  onSaved={(nationality) =>
                    setData((d) =>
                      d
                        ? {
                            ...d,
                            guest: { ...d.guest, nationality },
                          }
                        : d,
                    )
                  }
                />
              </Fact>
            )}
            {data.guest?.address && (
              <Fact label={g("Address")}>{data.guest.address}</Fact>
            )}
          </dl>

          {(() => {
            const targets = siblings.filter(
              (s) => s.status === "Open" && s.name !== folio.name,
            )
            // moving is always possible on an open folio - the Move panel
            // can mint a fresh Extra/Company folio as the destination
            const editable = open // charges can be voided on any open folio
            return (
              <>
                {open && selected.size > 0 && (() => {
                  const sel = folio.charges.filter((c) => selected.has(c.name))
                  const selTotal = sel.reduce((s, c) => s + (c.total || 0), 0)
                  const one = sel.length === 1 ? sel[0] : null
                  const v = partVal.trim()
                  const isPct = v.endsWith("%")
                  const num = Number(v.replace("%", ""))
                  const partOk =
                    !!one && !!v && num > 0 &&
                    (isPct ? num < 100 : num < (one.amount || 0))
                  const partBad = !!one && !!v && !partOk
                  const movedTotal = !one || !partOk
                    ? selTotal
                    : isPct
                      ? ((one.total || 0) * num) / 100
                      : num * (1 + (one.gst_rate || 0) / 100)
                  const moveTo = (to: string) =>
                    act(async () => {
                      if (one && partOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: to,
                          percent: isPct ? num : null,
                          amount: isPct ? null : num,
                        })
                      } else {
                        await call("kamra.api.transfer_folio_charges", {
                          from_folio: folio.name,
                          charge_rows: [...selected],
                          to_folio: to,
                        })
                      }
                      setSelected(new Set())
                      setPartVal("")
                    })
                  const moveToNew = (type: "Extra" | "Company") =>
                    act(async () => {
                      const r = await call<{ folio: string }>(
                        "kamra.api.split_folio",
                        { reservation: data.stay.reservation, folio_type: type },
                      )
                      if (one && partOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: r.folio,
                          percent: isPct ? num : null,
                          amount: isPct ? null : num,
                        })
                      } else {
                        await call("kamra.api.transfer_folio_charges", {
                          from_folio: folio.name,
                          charge_rows: [...selected],
                          to_folio: r.folio,
                        })
                      }
                      setSelected(new Set())
                      setPartVal("")
                    })
                  return (
                    <div className="mb-3 rounded-xl border border-brand-200 bg-brand-50/40 p-3 text-sm print:hidden">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">
                          {tn(sel.length, "{n} line · {cur}{amount} selected", "{n} lines · {cur}{amount} selected", {
                            cur: cur(),
                            amount: inr(selTotal),
                          })}
                        </span>
                        {one && (
                          <span className="inline-flex items-center gap-1.5 text-xs text-zinc-600">
                            <span>· {t("move only")}</span>
                            <input
                              className="w-24 rounded-md border border-zinc-300 bg-white px-2 py-1 text-xs"
                              aria-label={t("Part to move (percent, or {cur} before {tax})", { cur: cur(), tax: taxLabel() })}
                              placeholder={t("30% or 1500")}
                              value={partVal}
                              onChange={(e) => setPartVal(e.target.value)}
                            />
                            <span className="text-zinc-400">
                              ({cur()} = {t("before {tax}", { tax: taxLabel() })})
                            </span>
                          </span>
                        )}
                        <button
                          className="ml-auto text-xs text-zinc-400 hover:text-zinc-700"
                          onClick={() => {
                            setSelected(new Set())
                            setPartVal("")
                          }}
                        >
                          {t("Clear")}
                        </button>
                      </div>
                      {partBad && (
                        <p className="mt-1.5 text-xs text-rose-600">
                          {t("Enter 1-99%, or a {cur} amount under the line's {cur}{amount} (before {tax}).", {
                            cur: cur(),
                            amount: inr(one!.amount),
                            tax: taxLabel(),
                          })}
                        </p>
                      )}
                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
                        <span className="text-xs text-zinc-500">
                          {t("Send {cur}{amount} to", { cur: cur(), amount: inr(movedTotal) })}
                        </span>
                        {targets.map((s) => (
                          <button
                            key={s.name}
                            className="rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs hover:border-brand-400 disabled:opacity-50"
                            disabled={busy || partBad}
                            onClick={() => moveTo(s.name)}
                          >
                            <span className="font-medium">
                              {folioLabel(siblings, s, t)}
                            </span>
                            <span
                              className={
                                s.balance > 0
                                  ? "ml-1.5 text-amber-600"
                                  : "ml-1.5 text-zinc-400"
                              }
                            >
                              {t("owes {cur}{amount}", { cur: cur(), amount: inr(s.balance) })}
                            </span>
                          </button>
                        ))}
                        <button
                          className="rounded-lg border border-dashed border-zinc-300 bg-white px-2.5 py-1.5 text-xs text-zinc-600 hover:border-brand-400 disabled:opacity-50"
                          disabled={busy || partBad}
                          onClick={() => moveToNew("Company")}
                        >
                          {t("+ New Company folio")}
                        </button>
                        <button
                          className="rounded-lg border border-dashed border-zinc-300 bg-white px-2.5 py-1.5 text-xs text-zinc-600 hover:border-brand-400 disabled:opacity-50"
                          disabled={busy || partBad}
                          onClick={() => moveToNew("Extra")}
                        >
                          {t("+ New Extra folio")}
                        </button>
                      </div>
                    </div>
                  )
                })()}
                {/* narrow screens scroll the lines sideways under their Void and Move, which stay in view */}
                <div className="mb-5 overflow-x-auto print:overflow-visible">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-zinc-200 text-left text-xs font-medium uppercase tracking-wider text-zinc-500">
                      {open && (
                        <th className="w-6 py-2 pr-2 print:hidden" aria-label={t("Select")} />
                      )}
                      <th className="py-2 pr-3">{g("Date")}</th>
                      <th className="py-2 pr-3">{g("Item")}</th>
                      {doc?.service_code_label && (
                        <th className="hidden py-2 pr-3 print:table-cell">
                          {doc.service_code_label}
                        </th>
                      )}
                      <th className="py-2 pr-3 text-right">{g("Amount {cur}", { cur: cur() })}</th>
                      {taxed && <th className="py-2 pr-3 text-right">{taxLabel()} %</th>}
                      {taxed && <th className="py-2 pr-3 text-right">{taxLabel()} {cur()}</th>}
                      <th className="py-2 text-right">{g("Total {cur}", { cur: cur() })}</th>
                      {editable && (
                        <th className="sticky right-0 bg-white py-2 pl-3 print:hidden" aria-label={t("Actions")} />
                      )}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-100">
                    {folio.charges.map((c, i) => {
                      // a voided line and its reversal stay on the bill; neither is voided or moved again
                      const voided = !!c.reversal_of || folio.charges.some((r) => r.reversal_of === c.name)
                      // the line as the bill's total rounds it: its nights add up to what is charged
                      const shown = data.shown_totals?.[c.name] ?? c.total
                      return (
                      <Fragment key={c.name ?? i}>
                        <tr className={voided ? "text-zinc-400" : undefined}>
                          {open && (
                            <td className="py-2 pr-2 print:hidden">
                              {!voided && <input
                                type="checkbox"
                                className="size-3.5 accent-brand-600"
                                aria-label={t("Select charge")}
                                checked={selected.has(c.name)}
                                onChange={(e) =>
                                  setSelected((prev) => {
                                    const next = new Set(prev)
                                    if (e.target.checked) next.add(c.name)
                                    else next.delete(c.name)
                                    return next
                                  })
                                }
                              />}
                            </td>
                          )}
                          <td className="py-2 pr-3 text-zinc-500">{listDate(c.posting_date, lang)}</td>
                          <td className="py-2 pr-3">
                            {/* on the guest's bill an allowance reads as a discount */}
                            <span className="font-medium">{g(c.charge_type === "Allowance" ? "Discount" : c.charge_type)}</span>
                            {lineText(c.charge_type, c.description, g, paperLine) && (
                              <span className="text-zinc-500"> - {lineText(c.charge_type, c.description, g, paperLine)}</span>
                            )}
                            {voided && (
                              <span className="ml-1 rounded bg-zinc-100 px-1 text-xs text-zinc-500">{g("Voided")}</span>
                            )}
                            {c.allowance_serial && (
                              <Link to={`/allowance-voucher/${encodeURIComponent(c.allowance_serial)}`}
                                className="ml-1 font-mono text-xs text-brand-700 hover:underline print:text-zinc-500 print:no-underline"
                                title={t("Print voucher")}>
                                {c.allowance_serial}
                              </Link>
                            )}
                          </td>
                          {doc?.service_code_label && (
                            <td className="hidden py-2 pr-3 font-mono text-xs text-zinc-400 print:table-cell">
                              {lines.find((l) => l.row === c.name)?.service_code ?? ""}
                            </td>
                          )}
                          <td className="py-2 pr-3 text-right">{inr(c.amount)}</td>
                          {taxed && <td className="py-2 pr-3 text-right">{c.gst_rate}%</td>}
                          {taxed && <td className="py-2 pr-3 text-right">{inr(shown - c.amount)}</td>}
                          <td className="py-2 text-right font-medium">{inr(shown)}</td>
                          {editable && (
                            <td className="sticky right-0 bg-white py-2 pl-3 text-right print:hidden sm:whitespace-nowrap">
                              {c.charge_type !== "Allowance" && !voided &&
                                (voidFor === c.name ? (
                                  <span className="mr-1.5 inline-flex items-center gap-1">
                                    <input
                                      className={`${inputCls} w-52`}
                                      placeholder={t("Reason (required - goes on the record)")}
                                      value={voidReason}
                                      onChange={(e) => setVoidReason(e.target.value)}
                                    />
                                    <button
                                      className="rounded-md border border-rose-300 bg-rose-50 px-2 py-1 text-xs font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-50"
                                      disabled={busy || !voidReason.trim()}
                                      onClick={() =>
                                        act(async () => {
                                          await call("kamra.api.void_folio_charge",
                                            withPin({
                                              folio: folio.name,
                                              charge_row: c.name,
                                              reason: voidReason.trim(),
                                            }))
                                          setVoidFor(null)
                                          setVoidReason("")
                                        })
                                      }
                                    >
                                      {t("Confirm void")}
                                    </button>
                                    <button
                                      className="text-xs text-zinc-400 hover:text-zinc-700"
                                      onClick={() => {
                                        setVoidFor(null)
                                        setVoidReason("")
                                      }}
                                    >
                                      {t("Cancel")}
                                    </button>
                                  </span>
                                ) : (
                                  <button
                                    aria-label={t("Void this charge")}
                                    className="mr-1.5 inline-flex items-center gap-1 rounded-md border border-zinc-200 px-2 py-1 text-xs text-zinc-500 hover:border-rose-400 hover:text-rose-700"
                                    onClick={() => {
                                      setVoidFor(c.name)
                                      setVoidReason("")
                                    }}
                                  >
                                    <Trash2 className="size-3" aria-hidden />
                                    {t("Void")}
                                  </button>
                                ))}
                              {open && !voided && !selected.has(c.name) && (
                                <button
                                  aria-label={t("Move or split this charge")}
                                  className="inline-flex items-center gap-1 rounded-md border border-zinc-200 px-2 py-1 text-xs text-zinc-500 hover:border-brand-400 hover:text-zinc-800"
                                  onClick={() =>
                                    setSelected((prev) => new Set(prev).add(c.name))
                                  }
                                >
                                  <ArrowRightLeft className="size-3" aria-hidden />
                                  {t("Move")}
                                </button>
                              )}
                            </td>
                          )}
                        </tr>
                      </Fragment>
                      )
                    })}
                  </tbody>
                </table>
                </div>
              </>
            )
          })()}

          {/* What the guest actually bought, before they read forty lines. */}
          {(data.summary_by_head?.length ?? 0) > 1 && (
            <div className="mb-6 break-inside-avoid rounded-xl bg-zinc-50 px-4 py-3">
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-zinc-500">
                {g("Summary")}
              </h3>
              <table className="w-full text-sm">
                <tbody>
                  {data.summary_by_head.map((h) => (
                    <tr key={h.head}>
                      <td className="py-1">
                        {g(h.head)}
                        <span className="ml-1.5 text-xs text-zinc-400">
                          {gn(h.lines, "{n} line", "{n} lines")}
                        </span>
                      </td>
                      <td className="py-1 text-right text-zinc-500">
                        {withCur(inr(h.amount))}
                      </td>
                      {taxed && (
                        <td className="py-1 text-right text-zinc-400">
                          + {withCur(inr(h.tax))} {taxLabel().toLowerCase()}
                        </td>
                      )}
                      <td className="py-1 text-right font-medium">
                        {withCur(inr(h.total))}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <div className="mb-6 grid gap-6 sm:grid-cols-2">
            {taxed ? <div>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-zinc-500">
                {g("{tax} summary", { tax: taxLabel() })}
              </h3>
              <table className="w-full text-sm">
                <tbody className="divide-y divide-zinc-100">
                  {(taxRows.length ? taxRows : gst_summary.map((g) => ({
                    rate: g.rate, taxable: g.taxable, total_tax: g.total_tax,
                    parts: [
                      { label: "CGST", rate: g.rate / 2, amount: g.cgst },
                      { label: "SGST", rate: g.rate / 2, amount: g.sgst },
                    ],
                  }))).map((r) => (
                    <tr key={r.rate}>
                      <td className="py-1.5 pr-3">{r.rate}%</td>
                      <td className="py-1.5 pr-3 text-right text-zinc-500">
                        {g("taxable {cur}{amount}", { cur: "", amount: withCur(inr(r.taxable)) })}
                      </td>
                      <td className="py-1.5 text-right">
                        {r.parts
                          .map((x) => `${x.label} @ ${x.rate}% ${withCur(inr(x.amount))}`)
                          .join(" · ")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div> : <div />}
            <div className="space-y-1.5 text-sm sm:text-right">
              <p className="text-zinc-500">
                {g("Charges")}: <span className="text-zinc-900">{withCur(inr(folio.charges_total))}</span>
              </p>
              {taxed && (
                <p className="text-zinc-500">
                  {taxLabel()}: <span className="text-zinc-900">{withCur(inr(folio.tax_total))}</span>
                </p>
              )}
              <p className="text-lg font-semibold">
                {g("Grand total")}: {withCur(inr(folio.grand_total))}
              </p>
              {doc?.amount_in_words && (
                <p className="text-xs italic text-zinc-500">
                  {doc.amount_in_words}
                </p>
              )}
              {fxRates.length > 0 && (
                <label className="flex items-center justify-end gap-2 text-xs text-zinc-500 print:hidden">
                  {t("Show in")}
                  <select className="rounded border border-zinc-200 px-1.5 py-0.5"
                    value={showIn} onChange={(e) => setShowIn(e.target.value)}>
                    <option value="">{t("Hotel currency only")}</option>
                    {fxRates.map((r) => <option key={r.currency}>{r.currency}</option>)}
                  </select>
                </label>
              )}
              {shown && (
                <p className="text-xs text-zinc-600">
                  {shown.last_kept
                    ? g("Approx. {cur} {total} (balance {cur} {balance}). Last rate kept, of {date}: {rate}. Tax invoice amounts are in {home}.", {
                      cur: shown.currency, total: inr(shown.grand_total), balance: inr(shown.balance),
                      rate: rateUnbroken(shown), date: listDate(shown.source_date ?? shown.rate_date, lang), home: shown.home_currency,
                    })
                    : shown.rate_source && shown.source_date
                    ? g("Approx. {cur} {total} (balance {cur} {balance}) at {rate}, {source} rate of {date}. Tax invoice amounts are in {home}.", {
                      cur: shown.currency, total: inr(shown.grand_total), balance: inr(shown.balance),
                      rate: rateText(shown), source: shown.rate_source, date: listDate(shown.source_date, lang), home: shown.home_currency,
                    })
                    : g("Approx. {cur} {total} (balance {cur} {balance}) at {rate}, rate of {date}. Tax invoice amounts are in {home}.", {
                      cur: shown.currency, total: inr(shown.grand_total), balance: inr(shown.balance),
                      rate: rateText(shown), date: listDate(shown.rate_date, lang), home: shown.home_currency,
                    })}
                </p>
              )}
              {data.statutory && (
                <div className="flex items-center justify-end gap-3 pt-2">
                  <div className="text-right text-[10px] leading-tight text-zinc-400">
                    <p>{g("ZATCA · ICV ")}{data.statutory.icv}</p>
                    <p className="font-mono">{data.statutory.uuid}</p>
                  </div>
                  <img
                    src={data.statutory.qr_image}
                    alt={g("E-invoice QR code")}
                    className="size-28 shrink-0"
                  />
                </div>
              )}
              <p className="text-zinc-500">
                {g("Paid")}: {withCur(inr(folio.payments_total))} ·{" "}
                {/* paid more than charged so far: that money is the guest's advance */}
                {folio.balance < 0 ? g("Advance") : g("Balance")}:{" "}
                <span
                  className={
                    folio.balance > 0
                      ? "font-medium text-amber-600"
                      : "font-medium text-emerald-600"
                  }
                >
                  {withCur(inr(Math.abs(folio.balance)))}
                </span>
              </p>
              {data.at_checkout && toPay > 0 && (
                <p className="text-zinc-500 print:hidden">
                  {t("Left to pay at check-out")}: <span className="font-medium text-amber-600">{withCur(inr(toPay))}</span>
                </p>
              )}
            </div>
          </div>

          {folio.payments.length > 0 && (
            <div className="text-sm">
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-zinc-500">
                {g("Payments")}
              </h3>
              <ul className="divide-y divide-zinc-100">
                {folio.payments.map((p, i) => {
                  // only a payment the gateway posted, with something left
                  const gw = open && p.payment_kind !== "Refund" && p.reference
                    ? refundable?.payments.find((r) => r.reference === p.reference && r.left > 0.005)
                    : undefined
                  const asking = gw && gwRefund?.reference === gw.reference ? gwRefund : null
                  const askAmount = Number(asking?.amount)
                  const tooMuch = Boolean(gw && askAmount > gw.left + 0.005)
                  return (
                  <Fragment key={i}>
                  <li className="flex justify-between py-1.5">
                    <span>
                      {listDate(p.posting_date, lang)} · {g(p.mode)}
                      {p.payment_kind && p.payment_kind !== "Payment" && (
                        <span className={"ml-1.5 rounded px-1.5 py-0.5 text-[10px] font-semibold " +
                          (p.payment_kind === "Refund" ? "bg-rose-50 text-rose-600"
                            : p.payment_kind === "Security Deposit" ? "bg-violet-50 text-violet-700"
                              : "bg-sky-50 text-sky-700")}>
                          {g(p.payment_kind)}
                        </span>
                      )}
                      {p.reference && (
                        <span className="text-zinc-400"> · {p.reference}</span>
                      )}
                      {Number(p.fx_amount) !== 0 && p.fx_amount != null && (
                        <span className="text-zinc-400"> · {p.currency} {inr(p.fx_amount)} @ {p.exchange_rate}</span>
                      )}
                    </span>
                    <span className="flex items-center gap-3">
                      {gw && !asking && (
                        <button type="button"
                          className="text-xs font-medium text-rose-600 hover:underline print:hidden"
                          title={refundable?.gateway ? `${t("Gateway")}: ${refundable.gateway}` : undefined}
                          onClick={() => setGwRefund({
                            reference: gw.reference, amount: String(gw.left), reason: "",
                            key: gwKey(gw.reference), error: null,
                          })}>
                          {t("Refund")}
                        </button>
                      )}
                      <span className={Number(p.amount) < 0 ? "font-medium text-rose-600" : ""}>{withCur(inr(p.amount))}</span>
                    </span>
                  </li>
                  {gw && asking && (
                    <li className="py-1.5 print:hidden">
                      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 p-2">
                        <input className={`${inputCls} w-28`} type="number" min="0" step="0.01"
                          aria-label={t("Amount")} aria-invalid={tooMuch} placeholder={translate(cur())}
                          value={asking.amount}
                          onChange={(e) => setGwRefund({ ...asking, amount: e.target.value, error: null })} />
                        <span className={tooMuch ? "text-xs font-medium text-rose-600" : "text-xs text-zinc-500"}>
                          {withCur(inr(gw.left))} {t("left")}
                        </span>
                        <input className={`${inputCls} min-w-40 flex-1`}
                          aria-label={t("Refund reason")} placeholder={t("Refund reason")}
                          value={asking.reason}
                          onChange={(e) => setGwRefund({ ...asking, reason: e.target.value, error: null })} />
                        <Button variant="outline" className="text-rose-600"
                          disabled={gwAsking || !(askAmount > 0) || tooMuch || !asking.reason.trim()}
                          onClick={askGatewayRefund}>
                          {t("Refund {amount}", { amount: withCur(inr(askAmount > 0 ? askAmount : 0)) })}
                        </Button>
                        <Button variant="ghost" aria-label={t("Cancel")} disabled={gwAsking}
                          onClick={() => setGwRefund(null)}>✕</Button>
                        {asking.error && (
                          <p role="alert" className="w-full text-xs text-rose-600">{asking.error}</p>
                        )}
                      </div>
                    </li>
                  )}
                  </Fragment>
                  )
                })}
              </ul>
              {gwNote && (
                <p ref={gwTold} role="status" className="mt-1 scroll-my-20 text-xs text-emerald-700 print:hidden">{gwNote === REFUNDED_BEFORE ? t(gwNote) : gwNote}</p>
              )}
              {refund ? (
                <div className="mt-2 flex flex-wrap items-end gap-2 rounded-lg border border-rose-200 bg-rose-50 p-2 print:hidden">
                  <input className={`${inputCls} w-24`} type="number" placeholder={translate(cur())}
                    value={refund.amount} onChange={(e) => setRefund({ ...refund, amount: e.target.value })} />
                  {(toRefund.length > 1 || refund.row) && (
                    <select className={inputCls} aria-label={t("Payment to refund")} value={refund.row}
                      onChange={(e) => {
                        const p = toRefund.find((x) => x.row === e.target.value)
                        if (p) setRefund({ ...refund, ...against(p) })
                      }}>
                      {toRefund.map((p) => (
                        <option key={p.row} value={p.row}>
                          {shownDate(p.posting_date)} · {t(p.mode)} · {withCur(inr(p.left))}
                        </option>
                      ))}
                    </select>
                  )}
                  <select className={inputCls} value={refund.mode}
                    onChange={(e) => setRefund({ ...refund, mode: e.target.value })}>
                    {PAY_MODES.map((m) => <option key={m} value={m}>{t(m)}</option>)}
                  </select>
                  {refundCurrencies.length > 0 && (
                    <select className={inputCls} value={refundIn} aria-label={t("Currency you give back")}
                      onChange={(e) => setRefund({ ...refund, currency: e.target.value })}>
                      <option value="">{loc.currency}</option>
                      {refundCurrencies.map((c) => <option key={c}>{c}</option>)}
                    </select>
                  )}
                  {refundIn && Number(refund.amount) > 0 && refundFx != null && (
                    <span className="self-center text-sm font-medium text-rose-700" data-testid="refund-foreign">
                      {t("Give back {money}", { money: `${refundIn} ${inr(refundFx.fx_amount)}` })}
                      {refundRate && <><br /><RateUsed c={refundRate} /></>}
                    </span>
                  )}
                  <input className={`${inputCls} flex-1`} placeholder={t("Reason (required - e.g. deposit returned)")}
                    value={refund.reason} onChange={(e) => setRefund({ ...refund, reason: e.target.value })} />
                  <Button variant="outline" className="text-rose-600" disabled={busy || !refund.amount || !refund.reason.trim()}
                    onClick={() => act(async () => {
                      const asked = {
                        folio: folio.name, amount: Number(refund.amount),
                        mode: refund.mode, reason: refund.reason,
                        ...(refund.row ? { payment_row: refund.row } : {}),
                        ...(refundIn ? { currency: refundIn } : {}),
                      }
                      const { before } = await postOnce(unanswered, "kamra.api.refund_folio_payment", withPin(asked))
                      forget(unanswered, asked)
                      if (before) setError(REFUNDED_BEFORE)
                      setRefund(null)
                    })}>
                    {t("Refund")}
                  </Button>
                  <Button variant="ghost" onClick={() => setRefund(null)}>✕</Button>
                </div>
              ) : (credit > 0 || cardOver) && (
                /* only money the guest is owed goes back; a guest who still
                   owes settles first (the server refuses it too) */
                <button className="mt-1 text-xs font-medium text-rose-600 hover:underline print:hidden"
                  onClick={() => setRefund({
                    amount: String(credit), mode: "Cash", reason: "", row: "", currency: "",
                    ...(proposed ? against(proposed) : {}),
                  })}>
                  {t("Refund money (deposit return / over-collection)")}
                </button>
              )}
            </div>
          )}

          {folio.invoice_number && (
            <div className="mt-8 flex items-end justify-between border-t border-zinc-200 pt-4 text-xs text-zinc-500">
              <p className="max-w-md">
                {/* the pack words the footer for its country (GST Act in
                    India, ZATCA simplified invoice in Saudi Arabia…) */}
                {doc?.footer
                  ? g(doc.footer)
                  : g("This is a computer-generated invoice.")}
                {property.gstin && property.tax_note
                  ? ` ${g(property.tax_note)}`
                  : ""}
                {/* the hotel's own lines - CIN, bank details - as typed */}
                {doc?.invoice_footer && (
                  <span className="mt-2 block whitespace-pre-line">
                    {doc.invoice_footer}
                  </span>
                )}
              </p>
              <div className="text-center">
                <div className="mb-1 h-8 w-40 border-b border-zinc-300" />
                {g("For {name}", { name: property.legal_name || property.name })}
                <br />
                {g("Authorised signatory")}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {(open || takesCard) && (
        <div className="mt-4 grid gap-4 md:grid-cols-2 print:hidden">
          {open && <Card>
            <CardHeader>
              <CardTitle>{t("Post a charge")}</CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap items-end gap-2">
              <select
                className={inputCls}
                value={chargeType}
                onChange={(e) =>
                  setCharge({ ...charge, charge_type: e.target.value })
                }
              >
                {types.map((ct) => (
                  <option key={ct} value={ct}>{t(ct)}</option>
                ))}
              </select>
              <input
                className={`${inputCls} flex-1`}
                placeholder={t("Description")}
                value={charge.description}
                onChange={(e) =>
                  setCharge({ ...charge, description: e.target.value })
                }
              />
              <input
                className={`${inputCls} w-24`}
                type="number"
                placeholder={translate(`${cur()}`)}
                value={charge.amount}
                onChange={(e) => setCharge({ ...charge, amount: e.target.value })}
              />
              {noTax ? null : fixedRate !== null ? (
                /* the server taxes food & beverage at the pack's F&B rate
                   whatever is picked (_resolve_charge_gst) - show that rate
                   rather than offer a choice that would be ignored */
                <span
                  className="rounded-lg border border-zinc-200 bg-zinc-50 px-3 py-1.5 text-sm text-zinc-600"
                  title={t("Food & beverage is taxed at the property's F&B rate.")}
                >
                  {t("{tax} {rate}%", { tax: taxLabel(), rate: fixedRate })}
                  <span className="ml-1 text-xs text-zinc-400">{t("(F&B rate)")}</span>
                </span>
              ) : (
                <select
                  className={inputCls}
                  aria-label={t("{tax} rate", { tax: taxLabel() })}
                  value={shownRate}
                  onChange={(e) =>
                    setCharge({ ...charge, gst_rate: e.target.value })
                  }
                >
                  {shownRate === "" && (
                    <option value="" disabled>{t("Pick {tax} rate", { tax: taxLabel() })}</option>
                  )}
                  {rates.map((n) => String(n)).map((r) => (
                    <option key={r} value={r}>
                      {t("{tax} {rate}%", { tax: taxLabel(), rate: r })}
                    </option>
                  ))}
                </select>
              )}
              {sellsAlcohol() && (
              <label className="flex items-center gap-1.5 text-sm text-zinc-600">
                <input
                  type="checkbox"
                  className="size-4 accent-brand-600"
                  checked={charge.is_alcohol}
                  onChange={(e) =>
                    setCharge({ ...charge, is_alcohol: e.target.checked })
                  }
                />
                {t("Alcohol")}
              </label>)}
              <Button
                disabled={busy || !charge.amount || (fixedRate === null && shownRate === "")}
                onClick={() =>
                  act(async () => {
                    const asked = {
                      folio: folio.name,
                      ...charge,
                      charge_type: chargeType,
                      amount: Number(charge.amount),
                      // a food rate that is not in the list is the server's to set
                      gst_rate: fixedRate !== null && rates.includes(fixedRate)
                        ? fixedRate
                        : Number(shownRate || (rates[0] ?? 0)),
                      is_alcohol: charge.is_alcohol ? 1 : 0,
                    }
                    const { before } = await postOnce(unanswered, "kamra.api.add_folio_charge", asked)
                    forget(unanswered, asked)
                    if (before) setError(CHARGED_BEFORE)
                    // pressed again it would post the same one twice; one written meanwhile is another, and stays
                    setCharge((c) => c.amount === charge.amount && c.description === charge.description
                      ? { ...c, description: "", amount: "", is_alcohol: false } : c)
                  })
                }
              >
                {t("Post")}
              </Button>
              <FolioDiscount folio={folio.name} adjustCodes={adjustCodes} act={act}
                onPosted={(pending) => {
                  setAllowanceNote(pending
                    ? t("Sent to a manager. It goes on the bill once approved.")
                    : null)
                  setAllowanceKey((k) => k + 1)
                }} />
              <div className="mt-1 w-full border-t border-zinc-100 pt-3">
                <div className="mb-2 text-xs font-medium uppercase tracking-wider text-zinc-400">
                  {t("Pass an allowance")}
                  <span className="ml-1.5 normal-case tracking-normal">
                    {t("- write off part of the bill, with a reason")}
                  </span>
                </div>
                <div className="flex flex-wrap items-end gap-2">
                  <input
                    className={`${inputCls} w-24`}
                    type="number"
                    placeholder={translate(`${cur()}`)}
                    value={allowance.amount}
                    onChange={(e) =>
                      setAllowance({ ...allowance, amount: e.target.value })
                    }
                  />
                  {!noTax && (
                  <select
                    className={inputCls}
                    value={allowance.gst_rate}
                    onChange={(e) =>
                      setAllowance({ ...allowance, gst_rate: e.target.value })
                    }
                  >
                    {rates.map((n) => String(n)).map((r) => (
                      <option key={r} value={r}>
                        {t("{tax} {rate}%", { tax: taxLabel(), rate: r })}
                      </option>
                    ))}
                  </select>
                  )}
                  {adjustCodes.length > 0 && (
                    <select
                      className={inputCls}
                      aria-label={t("Allowance reason")}
                      value={allowance.reason_code}
                      onChange={(e) => setAllowance({ ...allowance, reason_code: e.target.value })}
                    >
                      <option value="">{t("Reason…")}</option>
                      {adjustCodes.map((c) => (
                        <option key={c.name} value={c.name}>{translate(c.description)}</option>
                      ))}
                    </select>
                  )}
                  <input
                    className={`${inputCls} min-w-40 flex-1`}
                    placeholder={allowance.reason_code ? t("Details (optional)") : t("Reason (required)")}
                    value={allowance.reason}
                    onChange={(e) =>
                      setAllowance({ ...allowance, reason: e.target.value })
                    }
                  />
                  {allowancePin !== null && (
                    <input
                      className={`${inputCls} w-24`}
                      type="password" inputMode="numeric" autoComplete="off" autoFocus
                      value={allowancePin}
                      onChange={(e) => setAllowancePin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                      placeholder={t("Your PIN")} aria-label={t("Your PIN")}
                    />
                  )}
                  <Button
                    variant="outline"
                    disabled={busy || !allowance.amount || !(allowance.reason.trim() || allowance.reason_code)
                      || allowancePin === ""}
                    onClick={() =>
                      act(async () => {
                        const r = await call<{ pending?: boolean }>("kamra.api.post_allowance", withPin({
                          folio: folio.name,
                          amount: Number(allowance.amount),
                          reason: allowance.reason.trim(),
                          gst_rate: Number(allowance.gst_rate),
                          reason_code: allowance.reason_code || undefined,
                          pin: allowancePin || undefined,
                        })).catch((e) => {
                          // the manager approves their own allowance: ask for their PIN
                          if (serverError(e).includes("SUPERVISOR_PIN_REQUIRED")) {
                            setAllowancePin("")
                            return null
                          }
                          throw e
                        })
                        if (!r) return
                        setAllowancePin(null)
                        setAllowance({ amount: "", reason: "", gst_rate: "0", reason_code: "" })
                        setAllowanceNote(r?.pending
                          ? t("Sent to a manager. It goes on the bill once approved.")
                          : null)
                        setAllowanceKey((k) => k + 1)
                      })
                    }
                  >
                    {t("Allow")}
                  </Button>
                </div>
                {allowancePin !== null && (
                  <p className="mt-2 text-xs text-zinc-600">{t("Your PIN signs this allowance, like the paper voucher.")}</p>
                )}
                {allowanceNote && <p className="mt-2 text-xs text-amber-700">{allowanceNote}</p>}
                <div className="mt-2">
                  <AllowanceRequests property={folio.property ?? getCurrentProperty()} folio={folio.name}
                    refreshKey={allowanceKey} onChanged={load} />
                </div>
              </div>
              {toCorrect.length > 0 && folio.status !== "Closed" && (
                <div className="mt-1 w-full border-t border-zinc-100 pt-3">
                  <div className="mb-1 text-xs font-medium uppercase tracking-wider text-zinc-400">
                    {t("Correct charged nights")}
                  </div>
                  <p className="mb-2 text-xs text-zinc-500">
                    {t("Each night is reversed and posted again at the current rate, dated today.")}
                  </p>
                  <ul className="mb-2 space-y-0.5 text-xs text-zinc-600">
                    {toCorrect.map((n) => (
                      <li key={n.date}>
                        {t("Night of {date}: {from} to {to}", {
                          date: shownDate(n.date), from: inr(n.charged), to: inr(n.new),
                        })}
                      </li>
                    ))}
                  </ul>
                  <div className="flex flex-wrap items-end gap-2">
                    <input
                      className={`${inputCls} min-w-40 flex-1`}
                      placeholder={t("Reason (required)")}
                      value={correction.reason}
                      onChange={(e) => setCorrection({ ...correction, reason: e.target.value })}
                    />
                    <input
                      className={`${inputCls} w-28`}
                      type="password"
                      inputMode="numeric"
                      autoComplete="off"
                      placeholder={t("Your PIN")}
                      value={correction.pin}
                      onChange={(e) => setCorrection({ ...correction, pin: e.target.value })}
                    />
                    <Button
                      variant="outline"
                      disabled={busy || !correction.reason.trim() || !correction.pin.trim()}
                      onClick={() =>
                        act(async () => {
                          await call("kamra.api.correct_charged_nights", {
                            reservation: stay.reservation,
                            reason: correction.reason.trim(),
                            pin: correction.pin.trim(),
                          })
                          setCorrection({ reason: "", pin: "" })
                        })
                      }
                    >
                      {t("Correct")}
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>}

          <Card>
            <CardHeader>
              <CardTitle>{t("Record a payment")}</CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap items-end gap-2">
              {siblings.some((s) => s.name === name && s.pays_rooms) && (
                <p className="basis-full text-sm text-zinc-600">
                  {t("What is paid on the group's bill pays the nights of every room. Each guest pays their own extras.")}
                </p>
              )}
              <select
                className={inputCls}
                value={payment.kind}
                title={t("What this money is: against the bill, an advance, or a refundable deposit")}
                onChange={(e) => setPayment({ ...payment, kind: e.target.value })}
              >
                {["Payment", "Advance", ...(fxRate ? [] : ["Security Deposit"])].map((k) => (
                  <option key={k} value={k}>{t(k)}</option>
                ))}
              </select>
              <select
                className={inputCls}
                value={payment.mode}
                onChange={(e) => setPayment({ ...payment, mode: e.target.value })}
              >
                {payModes.map((m) => (
                  <option key={m} value={m}>{t(m)}</option>
                ))}
              </select>
              {isCard(payment.mode) && (
                <div className="basis-full">
                  <CardNetworkPicker network={payment.network} last4={payment.last4} onChange={(patch) => setPayment({ ...payment, ...patch })} />
                </div>
              )}
              <VirtualCardCheck className="basis-full" channel={cardChannel} mode={payment.mode} checked={toCard} onChange={setToCard} />
              {fxRates.length > 0 && (
                <select
                  className={inputCls}
                  value={payment.currency}
                  title={t("Currency the guest pays in")}
                  onChange={(e) => {
                    const currency = e.target.value
                    // foreign money is notes or a wire; a card terminal charges home currency
                    const mode = currency && !["Cash", "Bank Transfer"].includes(payment.mode) ? "Cash" : payment.mode
                    formKeeps.current = null
                    setPayment({ ...payment, currency, mode, amount: "",
                      kind: currency && payment.kind === "Security Deposit" ? "Payment" : payment.kind })
                  }}
                >
                  <option value="">{locale().currency}</option>
                  {fxRates.map((r) => <option key={r.currency}>{r.currency}</option>)}
                </select>
              )}
              <input
                className={`${inputCls} w-28`}
                type="number"
                placeholder={fxRate ? payment.currency : translate(`${cur()}`)}
                value={payment.amount}
                onChange={(e) => {
                  formKeeps.current = { bill: folio.name, amount: "typed" }
                  setPayment({ ...payment, amount: e.target.value })
                }}
              />
              <input
                className={`${inputCls} flex-1`}
                placeholder={t("Reference (optional)")}
                value={payment.reference}
                onChange={(e) =>
                  setPayment({ ...payment, reference: e.target.value })
                }
              />
              {fxRate && Number(payment.amount) > 0 && (
                <span className="text-xs text-zinc-500">
                  {t("About {cur}{amount} at {rate}", {
                    cur: cur(), amount: inr(Number(payment.amount) * fxRate), rate: fxRate,
                  })}
                  {fx.last_kept && <><br /><RateUsed c={fx} /></>}
                </span>
              )}
              <Button
                disabled={busy || !payment.amount || !!cardProblem(payment.mode, payment.network, payment.last4)}
                onClick={() =>
                  asksWhose(cardChannel, payment.mode, toCard, Number(payment.amount), data?.stay?.virtual_card_due, loc)
                    ? setAskWhose(true)
                    : recordPayment()
                }
              >
                {t("Record")}
              </Button>
              {askWhose && cardChannel && (
                <VirtualCardAsk channel={cardChannel} busy={busy} onClose={() => setAskWhose(false)}
                  onAnswer={(card) => { setAskWhose(false); recordPayment(card) }} />
              )}
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  )
}
