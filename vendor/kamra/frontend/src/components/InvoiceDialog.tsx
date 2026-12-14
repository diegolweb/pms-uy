/*  The invoice of a cash movement (HR-487; D-SC-4, D-SC-7, D-HR-153):
    - "generate": the one-screen confirmation from caja.factura.preview - the
      document, whose name it goes in, amount and currency, VAT included and
      its rate, that an issued invoice is never deleted - asking first for
      any buyer detail the law wants (`needs`). Nothing is issued until
      "Issue invoice".
    - "view": the invoice as it stands (type, serie-number, date, CAE, DGI
      state, the DGI's QR link, the credit notes) and, while it waits for
      Factura Express (no Gsoft yet), "Record the Factura Express number" for
      the invoice and for each pending credit note.
    - "credit": the credit note, its amount preset to what the invoice still
      holds (total less credited), and its reason.
    Every action returns the Movement, which the caller takes as the new state. */

import { useEffect, useRef, useState } from "react"
import { ExternalLink, Printer, X } from "lucide-react"
import { Button } from "./ui/button"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount } from "../lib/money"
import { listDate } from "../lib/localDates"
import { countryName, useCountries } from "../lib/countries"
import { useEscapeLayer } from "../lib/escapeLayer"
import {
  BUYER_DOC_TYPES,
  cfeLabel,
  creditNote,
  generateInvoice,
  invoiceLive,
  invoiceNumber,
  invoicePreview,
  liveAmount,
  needsBuyer,
  recordManual,
  type Buyer,
  type BuyerField,
  type CashCreditNote,
  type InvoicePreview,
  type Movement,
} from "../lib/caja"

export type InvoiceMode = "generate" | "view" | "credit"

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

const DOC_LABELS: Record<string, string> = {
  ci: "Uruguayan ID card", passport: "Passport", dni: "DNI (Argentina, Brazil, Chile or Paraguay)",
  nife: "Foreign tax ID (NIFE)", nie: "NIE", other: "Other document",
}

const STATE_LABELS: Record<string, string> = {
  pending: "Invoice pending", issued: "Issued", needs_attention: "Needs attention",
}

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
  const [pre, setPre] = useState<InvoicePreview | null>(null)
  const [buyer, setBuyer] = useState<Buyer>({ name: null, doc_type: null, doc: null, country: null, rut: null })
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
  const needs = new Set<BuyerField>([...(pre?.needs ?? []), ...(company ? (["rut", "name"] as BuyerField[]) : [])])
  const countries = useCountries(mode === "generate" && (needs.has("country") || needs.has("doc_type")))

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

  const missing = [...needs].filter((f) => !(buyer[f] ?? "").trim())
  const setB = (f: BuyerField, v: string) => setBuyer((b) => ({ ...b, [f]: v || null }))
  const exportDoc = pre?.cfe_type === "e-factura-exportacion"
  const creditCents = typedCents(amount)
  const overLive = creditCents !== null && Number(creditCents) > Number(liveAmount(inv))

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
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
                <dt className="text-zinc-500">{t("Document")}</dt>
                <dd className="font-medium">{cfeLabel(pre.cfe_type)}</dd>
                <dt className="text-zinc-500">{t("In the name of")}</dt>
                <dd>{buyer.name || t("Final consumer")}</dd>
                <dt className="text-zinc-500">{t("Amount")}</dt>
                <dd className="whitespace-nowrap font-medium">{m.currency} {fmtAmount(m.amount, m.currency)}</dd>
                <dt className="text-zinc-500">{t("VAT")}</dt>
                <dd>
                  {pre.lines.map((l, i) => (
                    <span key={i} className="block">
                      {t("Included, {rate} %", { rate: String(l.rate) })}
                      {pre.lines.length > 1 && (
                        <span className="text-zinc-500"> · {m.currency} {fmtAmount(l.amount, m.currency)}</span>
                      )}
                    </span>
                  ))}
                </dd>
              </dl>

              {(manual || needs.size > 0) && (
                <div className="space-y-2 rounded-lg border border-zinc-200 p-3">
                  {needs.size > 0 && (
                    <p className="text-xs text-zinc-500">{t("The law asks for these buyer details on this invoice.")}</p>
                  )}
                  {manual && (
                    <label className="flex items-center gap-2">
                      <input type="checkbox" className="size-4 accent-brand-600" checked={company}
                        onChange={(e) => setCompany(e.target.checked)} />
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
                      <select className={inputCls} value={buyer.country ?? ""} onChange={(e) => setB("country", e.target.value)}>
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
              {exportDoc && <p className="text-zinc-700">{t("Keep the copy of the document with the invoice.")}</p>}
            </>
          )}

          {mode === "view" && inv && (
            <>
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
                <dt className="text-zinc-500">{t("Document")}</dt>
                <dd className="font-medium">{cfeLabel(inv.cfe_type)}</dd>
                <dt className="text-zinc-500">{t("State")}</dt>
                <dd>
                  {t(STATE_LABELS[inv.state] ?? inv.state)}
                  {inv.by_hand && <span className="text-zinc-500"> · {t("recorded by hand")}</span>}
                </dd>
                <dt className="text-zinc-500">{t("Series")} · {t("Invoice number")}</dt>
                <dd className="whitespace-nowrap">{invoiceNumber(inv) || "—"}</dd>
                <dt className="text-zinc-500">{t("Invoice date")}</dt>
                <dd>{inv.invoice_date ? listDate(inv.invoice_date, lang) : "—"}</dd>
                <dt className="text-zinc-500">{t("Amount")}</dt>
                <dd className="whitespace-nowrap">{inv.currency} {fmtAmount(inv.total, inv.currency)}</dd>
                {Number(inv.credited) > 0 && (
                  <>
                    <dt className="text-zinc-500">{t("Credited")}</dt>
                    <dd className="whitespace-nowrap">{inv.currency} {fmtAmount(inv.credited, inv.currency)}</dd>
                  </>
                )}
                <dt className="text-zinc-500">CAE</dt>
                <dd>{inv.cae || "—"}</dd>
                <dt className="text-zinc-500">{t("DGI state")}</dt>
                <dd>{inv.dgi_status || "—"}</dd>
              </dl>
              {inv.qr_url && (
                <a href={inv.qr_url} target="_blank" rel="noreferrer"
                  className="inline-flex items-center gap-1.5 text-brand-700 hover:underline">
                  <ExternalLink className="size-4" aria-hidden />{t("Check it at the DGI")}
                </a>
              )}
              {inv.state !== "issued" && (
                <p className="text-zinc-600">
                  {inv.state === "pending"
                    ? t("Not issued yet: make it in the Factura Express portal and record its number here.")
                    : t("Gsoft could not issue it. Check it in Factura Express before recording anything.")}
                </p>
              )}
              {inv.state !== "issued" && mayRecord && (
                recording === inv.uy_cfe ? (
                  <RecordManual uyCfe={inv.uy_cfe} onDone={(next) => { setRecording(null); changed(next) }} />
                ) : (
                  <Button variant="outline" onClick={() => setRecording(inv.uy_cfe)}>
                    {t("Record the Factura Express number")}
                  </Button>
                )
              )}

              {m.credit_notes.length > 0 && (
                <section className="space-y-2 border-t border-zinc-100 pt-3">
                  <h3 className="font-medium text-zinc-900">{t("Credit notes")}</h3>
                  {m.credit_notes.map((n: CashCreditNote) => (
                    <div key={n.uy_cfe} className="space-y-2 rounded-lg border border-zinc-200 px-3 py-2">
                      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                        <span className="whitespace-nowrap">{invoiceNumber(n) || t(STATE_LABELS[n.state] ?? n.state)}</span>
                        <span className="whitespace-nowrap font-medium">{inv.currency} {fmtAmount(n.amount, inv.currency)}</span>
                      </div>
                      <p className="text-xs text-zinc-500">
                        {n.date ? listDate(n.date, lang) : t(STATE_LABELS[n.state] ?? n.state)}
                      </p>
                      {n.state !== "issued" && props.admin && (
                        recording === n.uy_cfe ? (
                          <RecordManual uyCfe={n.uy_cfe} onDone={(next) => { setRecording(null); changed(next) }} />
                        ) : (
                          <Button variant="outline" onClick={() => setRecording(n.uy_cfe)}>
                            {t("Record the Factura Express number")}
                          </Button>
                        )
                      )}
                    </div>
                  ))}
                </section>
              )}
            </>
          )}

          {mode === "credit" && inv && (
            <>
              <p className="text-zinc-700">
                {t("Invoice {number}: {amount} still to credit.", {
                  number: invoiceNumber(inv) || inv.uy_cfe,
                  amount: `${inv.currency} ${fmtAmount(liveAmount(inv), inv.currency)}`,
                })}
              </p>
              <label className="block">
                <span className="mb-1 block text-zinc-500">{t("Amount to credit ({currency})", { currency: inv.currency })}</span>
                <input className={inputCls} inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} />
              </label>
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
              {inv.pdf_url && (
                <a href={inv.pdf_url} target="_blank" rel="noreferrer"
                  className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
                  <Printer className="size-4" aria-hidden />{t("Print the invoice")}
                </a>
              )}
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
