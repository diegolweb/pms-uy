/*  The invoice of a cash movement (HR-487; D-SC-4, D-SC-7, D-HR-153):
    - "generate": the one-screen confirmation from caja.factura.preview - the
      document, whose name it goes in, amount and currency, VAT included and
      its rate, that an issued invoice is never deleted - asking first with
      which date it goes (today's, or one back to the first of last month; in
      dollars, with that date's rate) and then for
      any buyer detail the law wants and we do not have (`needs`): a company's
      tax address only the first time, as the server keeps it. Nothing is issued until
      "Issue invoice".
    - "view": the invoice as it stands (type, serie-number, date, CAE, DGI
      state, the DGI's QR link, the credit notes) and, while it waits for
      Factura Express (no Gsoft yet), "Record the Factura Express number" for
      the invoice and for each pending credit note, only for an admin: the desk
      never goes to the portal, it is told to wait or to call the manager.
      A stay across the VAT change goes out in two invoices (HR-500): the
      confirmation says so with each amount, and the view shows each one with
      its own number, state and credit notes.
    - "credit": the credit note, its amount preset to what the invoice still
      holds (total less credited), and its reason. When what was refunded in
      Kamra does not say whose money the note is, the server asks how much was
      given back to the guest by hand, and the note is issued with the answer.
    The invoice is emailed on its own, as a PDF, once issued: "generate" offers
    the box ticked with the guest's own address (never a platform's), and "view"
    says how it went and sends it again (101B).
    Every action returns the Movement, which the caller takes as the new state. */

import { useEffect, useRef, useState } from "react"
import { ExternalLink, Printer, X } from "lucide-react"
import InvoiceVatNote from "./InvoiceVatNote"
import { Button } from "./ui/button"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount, moneyLocale } from "../lib/money"
import { listDate, listStamp } from "../lib/localDates"
import { isEmailComplete } from "../lib/email"
import { countryName, useCountries } from "../lib/countries"
import { isNetworkError } from "../lib/api"
import { useEscapeLayer } from "../lib/escapeLayer"
import {
  BUYER_DOC_TYPES,
  EMPTY_BUYER,
  cents,
  cfeLabel,
  creditAsk,
  creditNote,
  generateInvoice,
  invoiceLive,
  invoiceNumber,
  invoiceParts,
  invoicePreview,
  liveAmount,
  methodName,
  needsBuyer,
  readMovement,
  recordManual,
  sendInvoiceMail,
  serviceDown,
  unverified,
  type Buyer,
  type BuyerField,
  type CashCreditNote,
  type CashInvoice,
  type CashInvoicePart,
  type CashWaiting,
  type InvoiceMail,
  type InvoicePreview,
  type IssueDate,
  type MailOffer,
  type Movement,
} from "../lib/caja"

export type InvoiceMode = "generate" | "view" | "credit"

/** `main_apart`: another room of the group is invoiced, and the main one, with no movement of its own, has this collected
 *  in Kamra: it goes on no invoice. It only warns. */
type Preview = InvoicePreview & { main_apart?: { amount: string; currency: string } | null }

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

const DOC_LABELS: Record<string, string> = {
  ci: "Uruguayan ID card", passport: "Passport", dni: "DNI (Argentina, Brazil, Chile or Paraguay)",
  nife: "Foreign tax ID (NIFE)", nie: "NIE", other: "Other document",
}

const STATE_LABELS: Record<string, string> = {
  pending: "Invoice pending", issued: "Issued", needs_attention: "Needs attention",
}

/** What the DGI answered of an invoice. */
const DGI_LABELS: Record<string, string> = {
  accepted: "Accepted by the DGI", pending: "Pending", rejected: "Rejected by the DGI",
}

const isEmail = (email: string) => !!email.trim() && isEmailComplete(email)

/** A credit note waiting for its number is not an "invoice pending". */
const noteState = (n: CashCreditNote) => (n.state === "pending" ? "Pending" : STATE_LABELS[n.state] ?? n.state)

/** What is said of a document not issued yet, by what is done with it. */
const ADMIN_TEXTS = {
  retry: "Not issued yet: Kamra keeps trying on its own. Don't make it in the portal, or it would go out twice.",
  call: "Not issued yet, and it may not sort itself out: check the reason. Kamra keeps trying: don't make it in the portal, or it would go out twice.",
  portal: "Not issued yet: make it in the Factura Express portal and record its number here.",
  search: "It is not known whether it was issued: look for it in Factura Express. If it is there, record its number here; if it is not, make it there and record it.",
  stopped: "Gsoft could not issue it. Check it in Factura Express before recording anything.",
}
/** The desk never goes to the portal: it waits, or calls the manager. */
const DESK_TEXTS = {
  retry: "Not issued yet: Kamra keeps trying on its own. Don't make it in the portal, or it would go out twice. If it has not gone out in 30 minutes, call the manager.",
  call: "Not issued yet, and it may not go out on its own. Don't make it in the portal: call the manager.",
  portal: "Not issued yet, and it may not go out on its own. Don't make it in the portal: call the manager.",
  search: "It is not known whether it was issued. Don't make another one: call the manager.",
  stopped: "It could not be issued. Don't make it in the portal: call the manager.",
}

const FIELD_LABELS: Record<BuyerField, string> = {
  name: "Name", rut: "RUT (12 digits)", doc_type: "Document type", doc: "Document number",
  country: "Country of the document", address: "Address", city: "City", state: "Province, department or state",
  address_country: "Country where they live",
}

/** What a company's invoice needs; a manual movement has no company on file. */
const COMPANY_FIELDS: BuyerField[] = ["rut", "name", "address", "city"]

/** "Now" as the desk types it in a datetime-local field. */
function nowLocal() {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}

/** A two-decimal amount from what the desk typed ("1500,50" or "1500.50"). */
function typedCents(text: string): string | null {
  const s = text.trim().replace(",", ".")
  return /^\d+(\.\d{1,2})?$/.test(s) ? Number(s).toFixed(2) : null
}

const sumOf = (lines: { amount: string }[]) => lines.reduce((s, l) => s + Number(l.amount), 0).toFixed(2)

/** Serie, number and date of a document made by hand in the portal. */
function RecordManual(props: { uyCfe: string; onDone: (m: Movement, alreadyIssued: boolean) => void }) {
  const { t } = useT()
  const [serie, setSerie] = useState("")
  const [number, setNumber] = useState("")
  const [at, setAt] = useState(nowLocal)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // the provider could not tell whether it had already issued it: only a second yes records it
  const [doubt, setDoubt] = useState(false)
  const sending = useRef(false)

  async function save(anyway = false) {
    if (sending.current) return
    sending.current = true
    setBusy(true)
    setError(null)
    setDoubt(false)
    try {
      const next = await recordManual(props.uyCfe, serie.trim().toUpperCase(), number.trim(), at, anyway)
      props.onDone(next, !!next.already_issued)
    } catch (e) {
      const unsure = unverified(e)
      setDoubt(unsure)
      setError(unsure
        ? "Gsoft could not be asked whether this invoice already went out. If it did and you record another one, the DGI will have it twice: look for it in Factura Express first."
        : (e as Error).message)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2 rounded-lg border border-zinc-200 bg-zinc-50 p-3">
      <p className="text-xs text-zinc-500">
        {t("Copy the serie, the number and the date from the Factura Express portal.")}
      </p>
      <div className="grid grid-cols-[5rem_1fr] gap-2">
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Series")}</span>
          <input className={inputCls} value={serie} maxLength={2} onChange={(e) => setSerie(e.target.value)} />
        </label>
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Invoice number")}</span>
          <input className={inputCls} inputMode="numeric" value={number} onChange={(e) => setNumber(e.target.value)} />
        </label>
      </div>
      <label className="block">
        <span className="mb-1 block text-xs text-zinc-500">{t("Date and time it was issued")}</span>
        <input type="datetime-local" className={inputCls} value={at} onChange={(e) => setAt(e.target.value)} />
      </label>
      {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{t(error)}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        {doubt && (
          <Button variant="outline" disabled={busy} onClick={() => void save(true)}>{t("Record it anyway")}</Button>
        )}
        <Button disabled={busy || !serie.trim() || !number.trim() || !at} onClick={() => void save()}>
          {busy ? t("Saving…") : t("Record number")}
        </Button>
      </div>
    </div>
  )
}

/** How an invoice's email went; it can be sent again, or to another address. */
function MailLine(props: { mail: InvoiceMail; busy: boolean; onSend: (email: string, done: () => void) => void }) {
  const { t } = useT()
  const lang = useUILanguage()
  const [email, setEmail] = useState<string | null>(null)
  const { to, state, at, earlier } = props.mail // no `to`: the guest's data were erased
  if (email !== null) {
    return (
      <div data-testid="invoice-mail" className="space-y-2 rounded-lg border border-zinc-200 p-3">
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Email")}</span>
          <input type="email" autoFocus autoComplete="off" className={inputCls} value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="outline" disabled={props.busy} onClick={() => setEmail(null)}>{t("Cancel")}</Button>
          <Button disabled={props.busy || !isEmail(email)} onClick={() => props.onSend(email.trim(), () => setEmail(null))}>
            {props.busy ? t("Sending…") : t("Send by email")}
          </Button>
        </div>
      </div>
    )
  }
  const says = {
    none: t("Not sent by email."),
    waiting: t("It will be sent to {email} a few minutes after it is issued.", { email: to ?? "" }),
    sending: to ? t("Being sent to {email}", { email: to }) : t("Sending…"),
    sent: to
      ? t("Invoice sent to {email} on {date}", { email: to, date: listStamp(at, lang) })
      : t("Invoice sent on {date}", { date: listStamp(at, lang) }),
    failed: t("It could not be sent to {email}. Check the address and resend it.", { email: to ?? "" }),
  }[state]
  const color = state === "sent" ? "text-emerald-700" : state === "failed" ? "text-rose-700" : "text-zinc-600"
  return (
    <div data-testid="invoice-mail" className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-200 p-3">
      <div className="min-w-0 flex-[1_1_12rem] [overflow-wrap:anywhere]">
        <p className={color}>{says}</p>
        {earlier && <p className="text-amber-700">{t("The previous email had already gone out to {email}.", { email: earlier })}</p>}
      </div>
      <Button variant="outline" disabled={props.busy} onClick={() => setEmail(to ?? "")}>
        {t(state === "none" ? "Send by email" : state === "waiting" ? "Change the email" : "Resend")}
      </Button>
    </div>
  )
}

function PrintInvoice(props: { url: string; label?: string }) {
  const { t } = useT()
  return (
    <a href={props.url} target="_blank" rel="noreferrer"
      className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
      <Printer className="size-4" aria-hidden />{props.label ?? t("Print the invoice")}
    </a>
  )
}

export default function InvoiceDialog(props: {
  movement: Movement
  mode: InvoiceMode
  /** an admin (Caja Mayor): credit notes and the numbers of a manual movement */
  admin: boolean
  onClose: () => void
  onChanged: (m: Movement) => void
}) {
  const { t } = useT()
  const lang = useUILanguage()
  const [m, setM] = useState(props.movement)
  const [mode, setMode] = useState<InvoiceMode>(props.mode)
  const [pre, setPre] = useState<Preview | null>(null)
  const [buyer, setBuyer] = useState<Buyer>(EMPTY_BUYER)
  const [company, setCompany] = useState(false)
  const [amount, setAmount] = useState(liveAmount(props.movement.invoice).replace(".", ","))
  const [reason, setReason] = useState("")
  // what the server asked before issuing this note, for the amount typed then; and what was answered
  const [ask, setAsk] = useState<ReturnType<typeof creditAsk>>(null)
  const [inHand, setInHand] = useState("")
  const [recording, setRecording] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  // Escape closes this dialog alone (not the movement or the booking under it),
  // and not while it is issuing
  useEscapeLayer(() => {
    if (!busy) props.onClose()
  })
  const [error, setError] = useState<string | null>(null)
  // no preview because the invoicing service is down: it can be issued anyway
  const [down, setDown] = useState<{ needs?: BuyerField[] } | null>(null)
  const [found, setFound] = useState(false)
  // the invoice's email: the box, ticked, and the address, the one offered until it is typed over
  const [mail, setMail] = useState<(MailOffer & { on: boolean }) | null>(null)
  const offerMail = (offer?: MailOffer) => offer && setMail((now) => now ?? { ...offer, on: true })
  // the invoice's date: what is in its box, and what the server said of the last one it was asked for
  const [issue, setIssue] = useState<IssueDate | null>(null)
  const [issueDate, setIssueDate] = useState("")
  const [loading, setLoading] = useState(false)
  const asked = useRef(0)
  const sending = useRef(false)
  const cut = useRef(false)
  const inv = m.invoice
  const manual = !m.reservation
  const needs = new Set<BuyerField>(company ? COMPANY_FIELDS : pre?.needs ?? down?.needs ?? [])
  const countries = useCountries(
    mode === "generate" && (needs.has("country") || needs.has("doc_type") || needs.has("address_country")))

  function changed(next: Movement) {
    setM(next)
    props.onChanged(next)
  }

  const took = (given?: IssueDate) => {
    setIssue(given ?? null)
    setIssueDate(given?.date ?? "")
  }

  /** `on`: the invoice's date; without it, the one the server proposes. */
  async function loadPreview(on = issueDate) {
    const turn = ++asked.current // only the last date asked for is shown
    setError(null)
    setDown(null)
    setLoading(true)
    try {
      const p = await invoicePreview(m.name, on)
      if (turn !== asked.current) return
      setPre(p)
      took(p.issue)
      offerMail(p.mail)
      setBuyer((b) => ({ ...p.buyer, ...Object.fromEntries(Object.entries(b).filter(([, v]) => v)) }))
    } catch (e) {
      if (turn !== asked.current) return
      setPre(null)
      const known = serviceDown(e)
      if (!known) return setError((e as Error).message)
      setDown(known)
      took(known.issue)
      offerMail(known.mail)
      if (known.buyer) setBuyer((b) => ({ ...known.buyer!, ...Object.fromEntries(Object.entries(b).filter(([, v]) => v)) }))
    } finally {
      if (turn === asked.current) setLoading(false)
    }
  }

  const goodDate = (on: string) => !issue || (!!on && on >= issue.min && on <= issue.max)
  /** Another date: the preview is made again with it. One half typed, or that can't be, asks nothing and issues nothing. */
  function dateIt(on: string) {
    setIssueDate(on)
    if (goodDate(on)) return void loadPreview(on)
    asked.current++
    setLoading(false)
  }

  useEffect(() => {
    if (mode === "generate") void loadPreview("")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode])

  /** Reads the movement again: what was asked is there and shown (true), not there (false), or it could not be read (null). */
  async function isThere(landed: (now: Movement) => boolean, after?: (next: Movement) => void) {
    const now = await readMovement(m).catch(() => null)
    if (!now || !landed(now)) return now && false
    cut.current = false
    changed(now)
    after?.(now)
    return true
  }

  /** `landed`: whether what was asked is already in the movement read again. */
  async function run(fn: () => Promise<Movement>, after?: (next: Movement) => void, landed?: (now: Movement) => boolean) {
    if (sending.current) return // a second click never issues twice
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      // the last answer was lost and it may have got there since: a second credit note would go out
      if (landed && cut.current && await isThere(landed, after)) return
      const next = await fn()
      cut.current = false
      changed(next)
      after?.(next)
    } catch (e) {
      const asked = mode === "credit" ? creditAsk(e) : null
      if (asked) {
        setAsk(asked)
        setInHand("") // never filled in: accepted unread, a guess gave the money back twice or never
        return
      }
      // the answer was lost, or another one had it: the movement says whether it is there
      if (landed && (isNetworkError(e) || (e as { status?: number }).status === 409)) {
        cut.current ||= isNetworkError(e)
        const there = await isThere(landed, after)
        if (there) {
          // it may be this one, its answer lost, or somebody else's: it is shown, and none was made now
          if (mode === "credit" && !isNetworkError(e))
            setError("Another credit note for this invoice was made a moment ago. Check it before making another one.")
          return
        }
        // the server never issues a second invoice; a credit note still on its way, it would
        if (there === false && isNetworkError(e) && mode === "generate")
          return setError("That didn't go through. Please try again.")
      }
      if (mode === "generate" && needsBuyer(e)) await loadPreview()
      setError((e as Error).message)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  // not just the movement's own amount: part was collected in Kamra, or goes back
  const apart = !!pre?.payments && (pre.payments.length > 1 || cents(pre.payments[0]?.amount) !== cents(m.amount))
  const missing = [...needs].filter((f) => !(buyer[f] ?? "").trim())
  const setB = (f: BuyerField, v: string) => setBuyer((b) => ({ ...b, [f]: v || null }))
  // a company and a person share only the name: what was typed for one, and its
  // box no longer shows, never goes with the invoice of the other
  const toggleCompany = (on: boolean) => {
    setCompany(on)
    setBuyer((b) => ({ ...EMPTY_BUYER, name: b.name }))
  }
  // a RUT: the address is the one on its certificate; a foreign guest: where they live
  const taxAddress = company || pre?.cfe_type === "e-factura" || needs.has("rut")
  const creditCents = typedCents(amount)
  const overLive = creditCents !== null && Number(creditCents) > Number(liveAmount(inv))
  const handCents = typedCents(inHand)
  const badHand = !!ask && (handCents === null || Number(handCents) > Number(ask.top))
  // more than is over: with the booking's price as it is, the check-out asks for it again
  const askedAgain = !!ask?.price && !badHand && Number(handCents) > Number(ask.spare)

  const parts = invoiceParts(inv)
  // with several invoices, each credit note goes under the one it corrects
  const looseNotes = m.credit_notes.filter((n) => parts.length < 2 || !parts.some((p) => p.uy_cfe === n.references_cfe))

  /** The numbers by hand: only an admin goes to the portal. */
  const canRecord = (d: CashWaiting) => !!d.recordable && props.admin

  /** Why a document has not gone out, and what is done about it. */
  const waiting = (d: CashWaiting) => (
    <>
      <p className="text-zinc-600">
        {d.lacks?.length
          ? t("It did not go out: buyer details the law asks for are missing: {fields}. Complete them here; if you don't have them, call the manager.",
              { fields: d.lacks.map((f) => t(FIELD_LABELS[f])).join(", ") })
          : t((props.admin ? ADMIN_TEXTS : DESK_TEXTS)[d.way ?? "stopped"])}
      </p>
      {!!d.lacks?.length && m.can_invoice && (
        <Button variant="outline" onClick={() => { setPre(null); setMode("generate") }}>{t("Complete the details")}</Button>
      )}
      {d.reason && <p className="break-words text-xs text-rose-700">{d.reason}</p>}
    </>
  )

  const recordNumber = (uyCfe: string) =>
    recording === uyCfe ? (
      <RecordManual uyCfe={uyCfe} onDone={(next, already) => { setRecording(null); setFound(already); changed(next) }} />
    ) : (
      <Button variant="outline" onClick={() => setRecording(uyCfe)}>
        {t("Record the Factura Express number")}
      </Button>
    )

  const note = (n: CashCreditNote) => (
    <div key={n.uy_cfe} className="space-y-2 rounded-lg border border-zinc-200 px-3 py-2">
      <p className="text-xs text-zinc-500">{t("Credit note")}</p>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <span className="whitespace-nowrap">{invoiceNumber(n) || t(noteState(n))}</span>
        <span className="whitespace-nowrap font-medium">{inv?.currency} {fmtAmount(n.amount, inv?.currency)}</span>
      </div>
      {(n.date || invoiceNumber(n)) && (
        <p className="text-xs text-zinc-500">{n.date ? listDate(n.date, lang) : t(noteState(n))}</p>
      )}
      {n.state !== "issued" && waiting(n)}
      {n.state !== "issued" && canRecord(n) && recordNumber(n.uy_cfe)}
      {n.pdf_url && <PrintInvoice url={n.pdf_url} label={t("Print the credit note")} />}
    </div>
  )

  /** One invoice as it stands. */
  const details = (i: CashInvoice | CashInvoicePart) => (
    <>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
        <dt className="text-zinc-500">{t("Document")}</dt>
        <dd className="font-medium">{cfeLabel(i.cfe_type)}</dd>
        <dt className="text-zinc-500">{t("State")}</dt>
        <dd>
          {t(STATE_LABELS[i.state] ?? i.state)}
          {i.by_hand && <span className="text-zinc-500"> · {t("recorded by hand")}</span>}
        </dd>
        <dt className="text-zinc-500">{t("Series")} · {t("Invoice number")}</dt>
        <dd className="whitespace-nowrap">{invoiceNumber(i) || "—"}</dd>
        <dt className="text-zinc-500">{t("Invoice date")}</dt>
        <dd>{i.invoice_date ? listDate(i.invoice_date, lang) : "—"}</dd>
        <dt className="text-zinc-500">{t("Amount")}</dt>
        <dd className="whitespace-nowrap">{i.currency} {fmtAmount(i.total, i.currency)}</dd>
        {"rates" in i && (
          <>
            <dt className="text-zinc-500">{t("VAT")}</dt>
            <dd>{i.rates.map((rate) => t("Included, {rate} %", { rate })).join(" · ")}</dd>
          </>
        )}
        {Number(i.credited) > 0 && (
          <>
            <dt className="text-zinc-500">{t("Credited")}</dt>
            <dd className="whitespace-nowrap">{i.currency} {fmtAmount(i.credited, i.currency)}</dd>
          </>
        )}
        <dt className="text-zinc-500">CAE</dt>
        <dd>{i.cae || "—"}</dd>
        <dt className="text-zinc-500">{t("DGI state")}</dt>
        <dd>{i.dgi_status ? t(DGI_LABELS[i.dgi_status] ?? i.dgi_status) : "—"}</dd>
      </dl>
      {i.qr_url && (
        <a href={i.qr_url} target="_blank" rel="noreferrer"
          className="inline-flex items-center gap-1.5 text-brand-700 hover:underline">
          <ExternalLink className="size-4" aria-hidden />{t("Check it at the DGI")}
        </a>
      )}
      {i.state !== "issued" && waiting(i)}
      {i.mail && (
        <MailLine mail={i.mail} busy={busy} onSend={(email, done) => void run(() => sendInvoiceMail(i.uy_cfe, email), done)} />
      )}
      {i.state !== "issued" && canRecord(i) && recordNumber(i.uy_cfe)}
      {"rates" in i && i.pdf_url && <PrintInvoice url={i.pdf_url} />}
    </>
  )

  const title =
    mode === "generate" ? t("Generate invoice") : mode === "credit" ? t("Generate credit note") : t("Invoice")

  return (
    <div className="fixed inset-0 z-[70] flex items-end justify-center sm:items-center" role="dialog" aria-modal="true" aria-label={title}>
      <div className="absolute inset-0 bg-black/40" onClick={props.onClose} aria-hidden />
      <div className="relative flex max-h-[92vh] w-full max-w-md flex-col rounded-t-2xl bg-white shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4">
          <div>
            <h2 className="text-lg font-semibold text-zinc-900">{title}</h2>
            <p className="text-sm text-zinc-500">{m.name} · {m.description}</p>
          </div>
          <Button variant="ghost" onClick={props.onClose} aria-label={t("Close")}>
            <X className="size-5" />
          </Button>
        </header>

        <div className="space-y-3 overflow-y-auto px-5 py-4 text-sm">
          {mode === "generate" && issue && (
            <div data-testid="invoice-date">
              <label className="block">
                <span className="mb-1 block text-zinc-500">{t("Date of the invoice")}</span>
                <input type="date" className={inputCls} required disabled={busy} value={issueDate} min={issue.min} max={issue.max}
                  onChange={(e) => dateIt(e.target.value)} />
              </label>
              {!goodDate(issueDate) ? (
                <p role="alert" className="mt-1 text-rose-700">
                  {t("Choose a date from {min} to {max}.", { min: listDate(issue.min, lang), max: listDate(issue.max, lang) })}
                </p>
              ) : issue.fx ? (
                <p className={`mt-1 text-zinc-600 ${loading ? "opacity-50" : ""}`}>
                  {t("Central Bank rate of {date}: {rate}", {
                    rate: Number(issue.fx.rate).toLocaleString(moneyLocale(), { maximumFractionDigits: 4 }),
                    date: listDate(issue.fx.day, lang),
                  })}
                </p>
              ) : issue.fx === null && (
                <p role="status" className="mt-1 text-amber-800">
                  {t("The Central Bank's rate for this date is not in yet. The invoice goes out on its own when it arrives, with this same date.")}
                </p>
              )}
            </div>
          )}

          {mode === "generate" && !pre && !error && !down && <p className="text-zinc-500">{t("Loading…")}</p>}

          {mode === "generate" && pre && (
            <div className={`space-y-3 ${loading || !goodDate(issueDate) ? "opacity-50" : ""}`} aria-busy={loading}>
              <InvoiceVatNote differs={pre.vat_differs}
                amount={m.amount} currency={m.currency} booking={pre.reference_amounts} />
              {/* what is collected after this goes on no invoice: it only warns (69C2) */}
              {pre.still_due && (
                <p role="status" data-testid="invoice-still-due"
                  className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  {t("{amount} of this stay is still to be collected: it is not on this invoice.", {
                    amount: `${pre.still_due.currency} ${fmtAmount(pre.still_due.amount, pre.still_due.currency)}`,
                  })}
                </p>
              )}
              {/* what the platform collects goes on the bill at check-in: before it, the invoice is of the hotel's alone (89B) */}
              {pre.platform_later && (
                <p role="status" data-testid="invoice-platform-later"
                  className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  {t("Now the invoice is only for what the hotel collected. What {channel} collects goes on the bill at check-in: make the invoice after it.", {
                    channel: pre.platform_later,
                  })}
                </p>
              )}
              {/* another room of the group is invoiced: what the main one paid in Kamra goes on no invoice (70D) */}
              {pre.main_apart && (
                <p role="status" data-testid="invoice-main-apart"
                  className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  {t("The group's main room has {amount} collected in Kamra that is not on this invoice.", {
                    amount: `${pre.main_apart.currency} ${fmtAmount(pre.main_apart.amount, pre.main_apart.currency)}`,
                  })}
                </p>
              )}
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
                <dt className="text-zinc-500">{t("Document")}</dt>
                <dd className="font-medium">{cfeLabel(pre.cfe_type)}</dd>
                <dt className="text-zinc-500">{t("In the name of")}</dt>
                <dd>{buyer.name || t("Final consumer")}</dd>
                <dt className="text-zinc-500">{t("Amount")}</dt>
                <dd className="whitespace-nowrap font-medium">
                  {m.currency} {fmtAmount(pre.missing ? sumOf(pre.lines) : pre.amount ?? m.amount, m.currency)}
                  {/* the invoice is of the whole sale: where each part of it was collected */}
                  {apart && (
                    <span data-testid="invoice-payments" className="block whitespace-normal font-normal text-zinc-500">
                      {pre.payments!.map((p, i) => (
                        <span key={i} className="block">
                          {t(p.where === "kamra" ? "Collected in Kamra" : "Cash Ledger")} · {t(p.where === "kamra" ? p.mode : methodName(p.mode))}{" · "}
                          <span className="whitespace-nowrap">{m.currency} {fmtAmount(p.amount, m.currency)}</span>
                        </span>
                      ))}
                    </span>
                  )}
                </dd>
                {!pre.parts && <dt className="text-zinc-500">{t("VAT")}</dt>}
                {!pre.parts && <dd>
                  {pre.lines.map((l, i) => (
                    <span key={i} className="block">
                      {t("Included, {rate} %", { rate: String(l.rate) })}
                      {pre.lines.length > 1 && (
                        <span className="text-zinc-500"> · {m.currency} {fmtAmount(l.amount, m.currency)}</span>
                      )}
                    </span>
                  ))}
                </dd>}
              </dl>

              {pre.parts && (
                <div data-testid="invoice-parts" className="space-y-2 rounded-lg border border-zinc-200 p-3">
                  <p className="text-zinc-700">
                    {pre.missing
                      ? t("One of this sale's invoices was not issued. Only the missing one is requested.")
                      : t("{n} invoices will be issued, because the stay crosses the VAT change. Together they add up to the amount.", { n: String(pre.parts.length) })}
                  </p>
                  {pre.parts.map((p, i) => (
                    <div key={i} className="flex flex-wrap items-baseline justify-between gap-x-3">
                      <span>
                        {!pre.missing && <>{t("Invoice {n} of {count}", { n: String(i + 1), count: String(pre.parts!.length) })} · </>}
                        <span className="text-zinc-500">
                          {t("VAT")}: {p.lines.map((l) => t("Included, {rate} %", { rate: String(l.rate) })).join(" · ")}
                        </span>
                      </span>
                      <span className="whitespace-nowrap font-medium">{m.currency} {fmtAmount(p.amount, m.currency)}</span>
                    </div>
                  ))}
                </div>
              )}

            </div>
          )}

          {mode === "generate" && (pre || down) && (
            <>
              {down && (
                <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  {t("The invoicing service does not answer: the VAT cannot be worked out now. The invoice can be issued anyway and goes out when it is back; if a buyer detail is missing then, it will say so here.")}
                </p>
              )}
              {(manual || needs.size > 0) && (
                <div className="space-y-2 rounded-lg border border-zinc-200 p-3">
                  {needs.size > 0 && (
                    <p className="text-xs text-zinc-500">{t("The law asks for these buyer details on this invoice.")}</p>
                  )}
                  {manual && (
                    <label className="flex items-center gap-2">
                      <input type="checkbox" className="size-4 accent-brand-600" checked={company}
                        onChange={(e) => toggleCompany(e.target.checked)} />
                      {t("Company with RUT")}
                    </label>
                  )}
                  {needs.has("name") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{company ? t("Company name") : t("Name")}</span>
                      <input className={inputCls} value={buyer.name ?? ""} onChange={(e) => setB("name", e.target.value)} />
                    </label>
                  )}
                  {needs.has("rut") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("RUT (12 digits)")}</span>
                      <input className={inputCls} inputMode="numeric" maxLength={12} value={buyer.rut ?? ""}
                        onChange={(e) => setB("rut", e.target.value.replace(/\D/g, ""))} />
                    </label>
                  )}
                  {needs.has("doc_type") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("Document type")}</span>
                      <select className={inputCls} value={buyer.doc_type ?? ""} onChange={(e) => setB("doc_type", e.target.value)}>
                        <option value="">—</option>
                        {BUYER_DOC_TYPES.map((d) => <option key={d} value={d}>{t(DOC_LABELS[d])}</option>)}
                        {/* A type not offered here that the guest or the movement already carries:
                            shown as it is, so the select never reads "—" while it sends it. */}
                        {buyer.doc_type && !(BUYER_DOC_TYPES as readonly string[]).includes(buyer.doc_type) && (
                          <option value={buyer.doc_type}>{buyer.doc_type}</option>
                        )}
                      </select>
                    </label>
                  )}
                  {needs.has("doc") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("Document number")}</span>
                      <input className={inputCls} maxLength={40} value={buyer.doc ?? ""} onChange={(e) => setB("doc", e.target.value)} />
                    </label>
                  )}
                  {needs.has("country") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("Country of the document")}</span>
                      <select className={inputCls} value={buyer.country ?? ""} 
                        onChange={(e) => {
                          // where they live: proposed from the document, to be corrected below
                          if (needs.has("address_country") && (buyer.address_country ?? "") === (buyer.country ?? "")) {
                            setB("address_country", e.target.value)
                          }
                          setB("country", e.target.value)
                        }}>
                        <option value="">—</option>
                        {countries.map((c) => <option key={c.code} value={c.code}>{countryName(c, lang)}</option>)}
                      </select>
                    </label>
                  )}
                  {needs.has("address") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">
                        {taxAddress ? t("Tax address (it is on the RUT certificate)") : t("Address")}
                      </span>
                      <input className={inputCls} maxLength={70} value={buyer.address ?? ""} onChange={(e) => setB("address", e.target.value)} />
                    </label>
                  )}
                  {needs.has("city") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("City")}</span>
                      <input className={inputCls} maxLength={30} value={buyer.city ?? ""} onChange={(e) => setB("city", e.target.value)} />
                    </label>
                  )}
                  {needs.has("state") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("Province, department or state")}</span>
                      <input className={inputCls} maxLength={30} value={buyer.state ?? ""} onChange={(e) => setB("state", e.target.value)} />
                    </label>
                  )}
                  {needs.has("address_country") && (
                    <label className="block">
                      <span className="mb-1 block text-xs text-zinc-500">{t("Country where they live")}</span>
                      <select className={inputCls} value={buyer.address_country ?? ""} onChange={(e) => setB("address_country", e.target.value)}>
                        <option value="">—</option>
                        {countries.map((c) => <option key={c.code} value={c.code}>{countryName(c, lang)}</option>)}
                      </select>
                    </label>
                  )}
                </div>
              )}

              {mail && (
                <div data-testid="invoice-mail" className="space-y-2 rounded-lg border border-zinc-200 p-3">
                  <label className="flex items-center gap-2">
                    <input type="checkbox" className="size-4 accent-brand-600" checked={mail.on}
                      onChange={(e) => setMail({ ...mail, on: e.target.checked })} />
                    {t("Email the invoice")}
                  </label>
                  {mail.on && mail.platform && (
                    <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                      {t("This booking is from {channel}: its email is the platform's and the invoice can't go there. Type the guest's own email or untick the box.", {
                        channel: mail.platform,
                      })}
                    </p>
                  )}
                  {mail.on && (
                    <>
                      <label className="block">
                        <span className="mb-1 block text-xs text-zinc-500">{t("Email")}</span>
                        <input type="email" autoComplete="off" className={inputCls} value={mail.to}
                          onChange={(e) => setMail({ ...mail, to: e.target.value })} />
                      </label>
                      <p className="text-xs text-zinc-500">
                        {t((mail.platform && !mail.to.trim()) || isEmail(mail.to)
                          ? "It goes out on its own, as a PDF, a few minutes after it is issued."
                          : "Type an email or untick the box.")}
                      </p>
                    </>
                  )}
                </div>
              )}

              <p className="rounded-lg bg-amber-50 px-3 py-2 text-amber-900">
                {t("An issued invoice is never deleted or changed; it can only be cancelled with a credit note.")}
              </p>
              {pre?.export && <p className="text-zinc-700">{t("Keep the copy of the document with the invoice.")}</p>}
            </>
          )}

          {mode === "view" && inv && (
            <>
              {found && (
                <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  {t("Gsoft had already issued it: it is this one. The number you typed was not recorded; if you made another one in the portal, cancel it there with a credit note.")}
                </p>
              )}
              {parts.map((p, i) => (
                <section key={p.uy_cfe} data-testid="invoice-part"
                  className={parts.length > 1 ? "space-y-3 rounded-lg border border-zinc-200 p-3" : "space-y-3"}>
                  {parts.length > 1 && (
                    <h3 className="font-medium text-zinc-900">{t("Invoice {n} of {count}", { n: String(i + 1), count: String(parts.length) })}</h3>
                  )}
                  {details(p)}
                  {parts.length > 1 && m.credit_notes.filter((n) => n.references_cfe === p.uy_cfe).map(note)}
                </section>
              ))}
              {looseNotes.length > 0 && (
                <section className="space-y-2 border-t border-zinc-100 pt-3">
                  <h3 className="font-medium text-zinc-900">{t("Credit notes")}</h3>
                  {looseNotes.map(note)}
                </section>
              )}
            </>
          )}

          {mode === "credit" && inv && (
            <>
              <p className="text-zinc-700">
                {t("Invoice {number}: {amount} still to credit.", {
                  number: parts.map((p) => invoiceNumber(p)).filter(Boolean).join(", ") || inv.uy_cfe,
                  amount: `${inv.currency} ${fmtAmount(liveAmount(inv), inv.currency)}`,
                })}
              </p>
              <label className="block">
                <span className="mb-1 block text-zinc-500">{t("Amount to credit ({currency})", { currency: inv.currency })}</span>
                <input className={inputCls} inputMode="decimal" value={amount}
                  onChange={(e) => { setAmount(e.target.value); setAsk(null) }} />
              </label>
              {parts.length > 1 && (
                <p className="text-zinc-600">{t("Each invoice gets its own credit note, according to what each night paid.")}</p>
              )}
              {overLive && <p className="text-rose-700">{t("It cannot be more than what is left to credit.")}</p>}
              <label className="block">
                <span className="mb-1 block text-zinc-500">{t("Reason (goes on the credit note)")}</span>
                <input className={inputCls} value={reason} onChange={(e) => setReason(e.target.value)} />
              </label>
              {ask && (
                <div role="status" data-testid="credit-in-hand"
                  className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                  <label className="block">
                    <span className="mb-1 block">
                      {ask.recorded
                        ? t("{recorded} is already marked as given back to the guest. Of these {amount}, how much was given back besides that?", {
                            recorded: `${inv.currency} ${fmtAmount(ask.recorded, inv.currency)}`,
                            amount: `${inv.currency} ${fmtAmount(ask.amount, inv.currency)}`,
                          })
                        : t("Of these {amount}, how much was given back to the guest by hand?", {
                            amount: `${inv.currency} ${fmtAmount(ask.amount, inv.currency)}`,
                          })}
                    </span>
                    <input className={inputCls} inputMode="decimal" autoFocus value={inHand} onChange={(e) => setInHand(e.target.value)} />
                  </label>
                  <p className="text-xs">
                    {t("Leave out what was refunded from Kamra (to the card, by the payment platform or in cash). If you are only correcting the invoice, enter 0.")}
                  </p>
                  {badHand && inHand.trim() !== "" && (
                    <p className="text-rose-700">
                      {t("It must be between 0 and {amount}.", { amount: `${inv.currency} ${fmtAmount(ask.top, inv.currency)}` })}
                    </p>
                  )}
                  {askedAgain && (
                    <p data-testid="credit-asked-again" className="font-medium">
                      {t("The booking still costs {amount}. Unless you lower its price too, the check-out will ask again for what you give back beyond that.", {
                        amount: `${ask.price_currency} ${fmtAmount(ask.price!, ask.price_currency!)}`,
                      })}
                    </p>
                  )}
                </div>
              )}
            </>
          )}

          {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-rose-700">{t(error)}</p>}
        </div>

        <footer className="flex flex-wrap justify-end gap-2 border-t border-zinc-100 px-5 py-3">
          {mode === "generate" && (
            <>
              <Button variant="outline" disabled={busy} onClick={props.onClose}>{t("Cancel")}</Button>
              <Button
                disabled={busy || loading || !(pre || down) || !goodDate(issueDate) || missing.length > 0 || (company && !/^\d{12}$/.test(buyer.rut ?? ""))
                  || (!!mail?.on && !isEmail(mail.to))}
                onClick={() =>
                  void run(
                    () => generateInvoice(m.name, needs.size || company ? buyer : undefined, mail?.on ? mail.to.trim() : undefined, issueDate),
                    () => setMode("view"),
                    (now) => !!now.invoice && (!now.can_invoice || now.invoice.uy_cfe !== inv?.uy_cfe),
                  )
                }
              >
                {busy ? t("Issuing…") : t("Issue invoice")}
              </Button>
            </>
          )}
          {mode === "view" && inv && (
            <>
              {inv.pdf_url && <PrintInvoice url={inv.pdf_url} />}
              {props.admin && invoiceLive(inv) && (
                <Button variant="outline" onClick={() => { setAmount(liveAmount(inv).replace(".", ",")); setMode("credit") }}>
                  {t("Generate credit note")}
                </Button>
              )}
              {m.can_invoice && (
                <Button variant="outline" onClick={() => { setPre(null); setMode("generate") }}>{t("Generate invoice")}</Button>
              )}
              <Button onClick={props.onClose}>{t("Close")}</Button>
            </>
          )}
          {mode === "credit" && (
            <>
              <Button variant="outline" disabled={busy} onClick={() => { setAsk(null); setMode("view") }}>{t("Back")}</Button>
              <Button
                disabled={busy || !creditCents || Number(creditCents) <= 0 || overLive || !reason.trim() || badHand}
                onClick={() => void run(
                  () => creditNote(m, creditCents!, reason.trim(), ask ? handCents! : undefined),
                  () => { setAsk(null); setMode("view") },
                  (now) => now.credit_notes.some((n) => !m.credit_notes.some((had) => had.uy_cfe === n.uy_cfe)),
                )}
              >
                {busy ? t("Saving…") : t("Issue credit note")}
              </Button>
            </>
          )}
        </footer>
      </div>
    </div>
  )
}
