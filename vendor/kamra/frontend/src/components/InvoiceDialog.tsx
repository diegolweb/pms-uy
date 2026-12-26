/*  The invoice of a cash movement (HR-487; D-SC-4, D-SC-7, D-HR-153):
    - "generate": the one-screen confirmation from caja.factura.preview - the
      document, whose name it goes in, amount and currency, VAT included and
      its rate, that an issued invoice is never deleted - asking first for
      any buyer detail the law wants and we do not have (`needs`): a company's
      tax address only the first time, as the server keeps it. Nothing is issued until
      "Issue invoice".
    - "view": the invoice as it stands (type, serie-number, date, CAE, DGI
      state, the DGI's QR link, the credit notes) and, while it waits for
      Factura Express (no Gsoft yet), "Record the Factura Express number" for
      the invoice and for each pending credit note.
      A stay across the VAT change goes out in two invoices (HR-500): the
      confirmation says so with each amount, and the view shows each one with
      its own number, state and credit notes.
    - "credit": the credit note, its amount preset to what the invoice still
      holds (total less credited), and its reason.
    Every action returns the Movement, which the caller takes as the new state. */

import { useEffect, useRef, useState } from "react"
import { ExternalLink, Printer, X } from "lucide-react"
import InvoiceVatNote from "./InvoiceVatNote"
import { Button } from "./ui/button"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount } from "../lib/money"
import { listDate } from "../lib/localDates"
import { countryName, useCountries } from "../lib/countries"
import { useEscapeLayer } from "../lib/escapeLayer"
import {
  BUYER_DOC_TYPES,
  EMPTY_BUYER,
  cents,
  cfeLabel,
  creditNote,
  generateInvoice,
  invoiceLive,
  invoiceNumber,
  invoiceParts,
  invoicePreview,
  liveAmount,
  methodName,
  needsBuyer,
  recordManual,
  type Buyer,
  type BuyerField,
  type CashCreditNote,
  type CashInvoice,
  type CashInvoicePart,
  type InvoicePreview,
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

/** A credit note waiting for its number is not an "invoice pending". */
const noteState = (n: CashCreditNote) => (n.state === "pending" ? "Pending" : STATE_LABELS[n.state] ?? n.state)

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
function RecordManual(props: { uyCfe: string; onDone: (m: Movement) => void }) {
  const { t } = useT()
  const [serie, setSerie] = useState("")
  const [number, setNumber] = useState("")
  const [at, setAt] = useState(nowLocal)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const sending = useRef(false)

  async function save() {
    if (sending.current) return
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      props.onDone(await recordManual(props.uyCfe, serie.trim().toUpperCase(), number.trim(), at))
    } catch (e) {
      setError((e as Error).message)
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
      <div className="flex justify-end">
        <Button disabled={busy || !serie.trim() || !number.trim() || !at} onClick={() => void save()}>
          {busy ? t("Saving…") : t("Record number")}
        </Button>
      </div>
    </div>
  )
}

function PrintInvoice(props: { url: string }) {
  const { t } = useT()
  return (
    <a href={props.url} target="_blank" rel="noreferrer"
      className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
      <Printer className="size-4" aria-hidden />{t("Print the invoice")}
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
  const [recording, setRecording] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  // Escape closes this dialog alone (not the movement or the booking under it),
  // and not while it is issuing
  useEscapeLayer(() => {
    if (!busy) props.onClose()
  })
  const [error, setError] = useState<string | null>(null)
  const sending = useRef(false)
  const inv = m.invoice
  const manual = !m.reservation
  // the invoice's numbers by hand: anyone with Reservations for a reservation's
  // invoice; a manual movement's and every credit note's, the admin
  const mayRecord = props.admin || !manual
  const needs = new Set<BuyerField>(company ? COMPANY_FIELDS : pre?.needs ?? [])
  const countries = useCountries(
    mode === "generate" && (needs.has("country") || needs.has("doc_type") || needs.has("address_country")))

  function changed(next: Movement) {
    setM(next)
    props.onChanged(next)
  }

  async function loadPreview() {
    setError(null)
    try {
      const p = await invoicePreview(m.name)
      setPre(p)
      setBuyer((b) => ({ ...p.buyer, ...Object.fromEntries(Object.entries(b).filter(([, v]) => v)) }))
    } catch (e) {
      setError((e as Error).message)
    }
  }

  useEffect(() => {
    if (mode === "generate") void loadPreview()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode])

  async function run(fn: () => Promise<Movement>, after?: (next: Movement) => void) {
    if (sending.current) return // a second click never issues twice
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      const next = await fn()
      changed(next)
      after?.(next)
    } catch (e) {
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

  const parts = invoiceParts(inv)
  // with several invoices, each credit note goes under the one it corrects
  const looseNotes = m.credit_notes.filter((n) => parts.length < 2 || !parts.some((p) => p.uy_cfe === n.references_cfe))

  const recordNumber = (uyCfe: string) =>
    recording === uyCfe ? (
      <RecordManual uyCfe={uyCfe} onDone={(next) => { setRecording(null); changed(next) }} />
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
      {n.state !== "issued" && props.admin && recordNumber(n.uy_cfe)}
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
        <dd>{i.dgi_status || "—"}</dd>
      </dl>
      {i.qr_url && (
        <a href={i.qr_url} target="_blank" rel="noreferrer"
          className="inline-flex items-center gap-1.5 text-brand-700 hover:underline">
          <ExternalLink className="size-4" aria-hidden />{t("Check it at the DGI")}
        </a>
      )}
      {i.state !== "issued" && (
        <p className="text-zinc-600">
          {i.state === "pending"
            ? t("Not issued yet: make it in the Factura Express portal and record its number here.")
            : t("Gsoft could not issue it. Check it in Factura Express before recording anything.")}
        </p>
      )}
      {"error" in i && i.error && <p className="text-xs text-rose-700">{i.error}</p>}
      {i.state !== "issued" && mayRecord && recordNumber(i.uy_cfe)}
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
          {mode === "generate" && !pre && !error && <p className="text-zinc-500">{t("Loading…")}</p>}

          {mode === "generate" && pre && (
            <>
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

              <p className="rounded-lg bg-amber-50 px-3 py-2 text-amber-900">
                {t("An issued invoice is never deleted or changed; it can only be cancelled with a credit note.")}
              </p>
              {pre.export && <p className="text-zinc-700">{t("Keep the copy of the document with the invoice.")}</p>}
            </>
          )}

          {mode === "view" && inv && (
            <>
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
                <input className={inputCls} inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} />
              </label>
              {parts.length > 1 && (
                <p className="text-zinc-600">{t("Each invoice gets its own credit note, according to what each night paid.")}</p>
              )}
              {overLive && <p className="text-rose-700">{t("It cannot be more than what is left to credit.")}</p>}
              <label className="block">
                <span className="mb-1 block text-zinc-500">{t("Reason (goes on the credit note)")}</span>
                <input className={inputCls} value={reason} onChange={(e) => setReason(e.target.value)} />
              </label>
            </>
          )}

          {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-rose-700">{t(error)}</p>}
        </div>

        <footer className="flex flex-wrap justify-end gap-2 border-t border-zinc-100 px-5 py-3">
          {mode === "generate" && (
            <>
              <Button variant="outline" disabled={busy} onClick={props.onClose}>{t("Cancel")}</Button>
              <Button
                disabled={busy || !pre || missing.length > 0 || (company && !/^\d{12}$/.test(buyer.rut ?? ""))}
                onClick={() =>
                  void run(
                    () => generateInvoice(m.name, needs.size || company ? buyer : undefined),
                    () => setMode("view"),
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
              <Button variant="outline" disabled={busy} onClick={() => setMode("view")}>{t("Back")}</Button>
              <Button
                disabled={busy || !creditCents || Number(creditCents) <= 0 || overLive || !reason.trim()}
                onClick={() => void run(() => creditNote(m.name, creditCents!, reason.trim()), () => setMode("view"))}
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
