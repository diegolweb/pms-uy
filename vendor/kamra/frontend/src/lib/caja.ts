/*  Caja Mayor (HR-487): the client of kamra_uy's cash book, typed exactly as
    the pinned contract (KICKOFF-caja §4 and its 13-12 addendum):
    kamra_uy.caja.api (HR-484) and kamra_uy.caja.factura (HR-485).

    Every call goes out as POST with a JSON body (`data` and `buyer` as JSON
    text), the reads too: with the browser's session kamra_uy's door
    (puerta.py) answers 405 to a GET outside its READS, and caja.api and
    caja.factura take their reads by POST (READ_METHODS). Nothing here is
    cached for offline use: money screens read the server or nothing. */

import { frappeFetch, postRaw, serverError } from "./api"

export type CashCurrency = "UYU" | "USD"
export type PaymentMethod = "Tarjeta" | "MO-TO MP" | "Efectivo" | "Transferencia" | "Saldo MP" | "Otro"
export type Resident = "Sí" | "No"

export const CASH_CURRENCIES: CashCurrency[] = ["UYU", "USD"]
export const PAYMENT_METHODS: PaymentMethod[] = ["Tarjeta", "MO-TO MP", "Efectivo", "Transferencia", "Saldo MP", "Otro"]

/** What a method is called in the panel's language, for t(): the cash book keeps its own word. */
const METHOD_NAMES: Record<PaymentMethod, string> = {
  Tarjeta: "Card",
  "MO-TO MP": "MO-TO MP", // a card typed into Mercado Pago (by phone or mail): the same name in every language
  Efectivo: "Cash",
  Transferencia: "Bank Transfer",
  "Saldo MP": "MP balance",
  Otro: "Other",
}
export const methodName = (method: string) => METHOD_NAMES[method as PaymentMethod] ?? method

/** Whether a method may have been the platform's virtual card, and is asked about it (D-HR-169): every one but the
 *  guest's own money, as the server tells them (rules.GUESTS_OWN). */
export const maybeVirtualCard = (method: string) => ["Tarjeta", "MO-TO MP", "Otro"].includes(method)

/** What «Changes» calls each field, for t(): the form's own names. A field that is not here keeps the server's. */
const FIELD_NAMES: Record<string, string> = {
  property: "Hotel",
  reservation: "Booking",
  guest_name: "Customer",
  movement_date: "Movement date",
  amount: "Movement amount",
  currency: "Currency",
  platform_part: "Paid by the platform",
  includes_paid: "The amount includes what was already collected in Kamra",
  paid_before: "Collected in Kamra",
  description: "Description",
  payment_method: "Payment method",
  virtual_card: "Virtual card",
  reference: "Reference",
  collection_date: "Collection date",
  resident: "Uruguayan resident",
  invoice_cfe: "Invoice",
  invoice_date: "Invoicing date",
  invoice_serie: "Series",
  invoice_number: "Invoice number",
  invoice_mismatch: "The invoice does not match",
}
export const fieldName = (field: string) => FIELD_NAMES[field] ?? field

/** What is done with a document not issued yet: "retry", it goes out on its
 *  own (making it in the portal would issue it twice); "call", the same, but it
 *  may never do; "portal", it does not: an admin makes it there and records its
 *  number; "search", nobody knows whether it went out. `recordable`: a number
 *  can still be recorded for it by hand. `lacks`: the buyer details it stopped
 *  for. `reason`: why it did not go out, only for an admin. */
export interface CashWaiting {
  way?: "retry" | "call" | "portal" | "search" | null
  recordable?: boolean
  lacks?: BuyerField[]
  reason?: string | null
}

/** An invoice's email: who it goes to and how far it got ("none", nobody asked
 *  for it; "waiting", it goes out on its own once issued; "sent", at `at`). */
export interface InvoiceMail {
  to: string | null
  state: "none" | "waiting" | "sending" | "sent" | "failed"
  at: string | null
  /** only in the reply to "send": the other address the previous email had already gone out to */
  earlier?: string
}

export interface CashInvoice extends CashWaiting {
  state: "pending" | "issued" | "needs_attention"
  uy_cfe: string
  cfe_type: string
  serie: string | null
  number: string | null
  invoice_date: string | null
  pdf_url: string | null
  qr_url: string | null
  credited: string
  by_hand: boolean
  total: string
  currency: CashCurrency
  cae: string | null
  dgi_status: string | null
  /** null when it cannot be emailed (made by hand, or never issued), and on a sale of several invoices: each has its own */
  mail?: InvoiceMail | null
  /** only when the sale went out in several invoices (a stay across the VAT
   *  change, HR-500): each one; the fields above are the whole sale's */
  parts?: CashInvoicePart[]
}

export interface CashInvoicePart extends Omit<CashInvoice, "parts"> {
  /** the VAT rates it carries */
  rates: string[]
  /** it never went out: "Generate invoice" asks for this one alone */
  missing: boolean
}

export interface CashCreditNote extends CashWaiting {
  pdf_url?: string | null
  uy_cfe: string
  state: string
  serie: string | null
  number: string | null
  amount: string
  date: string | null
  /** the invoice it corrects, when the sale has several */
  references_cfe?: string | null
}

export interface ReferenceAmounts {
  total: string
  paid: string
  currency: string
  /** What the bill of its group still lacks: in none of the two above. */
  group_owes?: string
}

export interface Movement {
  name: string
  property: string
  reservation: string | null
  guest_name: string | null
  movement_date: string
  amount: string
  currency: CashCurrency
  description: string
  payment_method: PaymentMethod
  reference: string | null
  collection_date: string | null
  resident: Resident | null
  includes_paid?: Resident | null
  /** A card or «Otro» on a stay whose virtual card is to charge: whether it was that card (HR-559); null: not asked */
  virtual_card?: Resident | null
  /** what the form said Kamra had collected when that was answered; null: not kept */
  paid_before?: string | null
  /** how much of the amount the platform paid, in its currency (D-HR-231); null: not answered */
  platform_part?: string | null
  /** the one its stay was charged as; null: nothing to warn about, or a row of the list */
  resident_charged?: Resident | null
  invoice: CashInvoice | null
  invoice_mismatch: boolean
  credit_notes: CashCreditNote[]
  had_invoice: boolean
  can_edit_fiscal: boolean
  can_delete: boolean
  can_invoice: boolean
  reference_amounts: ReferenceAmounts | null
  settled: { folio: string; amount: string; currency: string; at: string }[]
  created_by: string
  created_at: string
  modified_by: string
  modified_at: string
}

/** What a reservation without a movement starts from (addendum 2). */
export interface MovementDefaults {
  property: string
  reservation: string
  guest_name: string | null
  movement_date: string
  description: string
  resident: Resident | null
  resident_charged?: Resident | null
  reference_amounts: ReferenceAmounts | null
  /** the channel whose virtual card is to charge: a card or «Otro» is asked whether it was it (HR-559) */
  virtual_card_channel?: string | null
}

/** The fields save_movement takes; `name` only when editing. */
export interface MovementInput {
  name?: string
  reservation?: string | null
  /** a manual movement's hotel; sent when the admin sees more than one (L39-1) */
  property?: string
  movement_date: string
  amount: string
  currency: CashCurrency
  description: string
  payment_method: PaymentMethod
  reference: string | null
  collection_date: string | null
  resident: Resident | null
  /** whether the amount holds what Kamra had collected before; null: the server works it out */
  includes_paid: Resident | null
  /** the figure that answer is about: the one the form showed */
  paid_before: string | null
  /** whether a card or «Otro» was the platform's virtual card (HR-559); left out: not asked */
  virtual_card?: Resident | null
  /** how much of the amount the platform paid (D-HR-231); null: not answered; left out: not asked */
  platform_part?: string | null
}

/** Whether a movement's amount holds what Kamra had collected: all of it, none,
 *  or only what it held before its amount was changed (PaidBefore.earlier). */
export type IncludesPaid = Resident | "earlier"

/** what Kamra had collected from a group's room before this movement, and
 *  whether its amount seems to hold it (null while there is no amount); with
 *  nothing collected, `paid` is zero and it holds nothing */
export interface PaidBefore {
  paid: string
  currency: string
  includes: IncludesPaid | null
  earlier?: string | null
  /** who collects for a room of the group, and what was answered it paid of this movement (D-HR-231); null: not asked */
  platform?: { name: string; part: string | null } | null
}

/** A hotel a manual movement may go to: the Uruguayan properties the user sees. */
export interface CashProperty {
  name: string
  property_name: string
}

export interface CashFilters {
  date_from?: string
  date_to?: string
  q?: string
  payment_method?: PaymentMethod | ""
  currency?: CashCurrency | ""
}

export interface MovementList {
  rows: Movement[]
  count: number
  totals: { UYU: string; USD: string }
  date_from: string
  date_to: string
}

export interface HistoryEntry {
  at: string
  by: string
  changes: { field: string; from: unknown; to: unknown }[]
}

/** `address`, `city`, `state` and `address_country` are where the buyer is: a
 *  company's tax address, or where a foreign guest lives (export invoice). */
export type BuyerField =
  | "name" | "doc_type" | "doc" | "country" | "rut"
  | "address" | "city" | "state" | "address_country"

export type Buyer = Record<BuyerField, string | null>

export const EMPTY_BUYER: Buyer = {
  name: null, doc_type: null, doc: null, country: null, rut: null,
  address: null, city: null, state: null, address_country: null,
}

/** Who the invoice is offered to be emailed to; `platform`: the booking's own
 *  address is that platform's, so there is none to offer. */
export interface MailOffer {
  to: string
  platform: string | null
}

/** The date the invoice will carry and the days it can be changed to (the server has the last word). In dollars, `fx`:
 *  the Central Bank's rate for that date and the day it is of; null while it is not in yet. */
export interface IssueDate {
  date: string
  min: string
  max: string
  fx?: { rate: string; day: string | null } | null
}

export interface InvoicePreview {
  cfe_type: string
  issue?: IssueDate
  mail?: MailOffer
  /** some line is an export one (a foreign guest): the copy of the document is
   *  kept with the invoice, whatever its type */
  export: boolean
  lines: { rate: number | string; reason_code: string | null; amount: string }[]
  buyer: Buyer
  needs: BuyerField[]
  /** what the invoice is for: all that was collected for the stay, once, less what goes back */
  amount?: string
  /** where each part of it was collected, by its method; they add up to `amount` */
  payments?: { where: "caja" | "kamra"; mode: string; amount: string }[]
  /** what the stay still has to be collected (its card's part and the guest's, the page's figure), not on
   *  this invoice; in the booking's currency, null when nothing is left */
  still_due?: { amount: string; currency: string } | null
  /** the platform that collects a stay still to come: its part goes on the bill at check-in, not on an invoice made before */
  platform_later?: string | null
  /** only when several invoices go out, or one of them is missing (`missing`) */
  parts?: { cfe_type: string; amount: string; lines: InvoicePreview["lines"] }[]
  missing?: boolean
  /** as Movement.resident_charged */
  resident_charged?: Resident | null
  /** only when that differs from what the movement says: its note names the booking's total */
  reference_amounts?: ReferenceAmounts | null
  /** the invoice does not carry the VAT the stay's nights were charged, in any
   *  state of the booking: charged with VAT (`vat`, in the booking's currency)
   *  and it goes out without, or the other way round; null when they agree */
  vat_differs?: { charged: true; vat: string; currency: string } | { charged: false } | null
}

/** The papers the desk can pick for core's buyer (CfeBuyer.doc_type); a RUT goes on its own. */
export const BUYER_DOC_TYPES = ["ci", "passport", "dni", "nife", "nie", "other"] as const

/** Who uses the reservation's buttons (D-SC-9, D-HR-154): everyone with
 *  Reservations; Caja Mayor and editing at any time, the admin only. The AI
 *  concierge's account never. The server checks the same (require_roles). */
export const CASH_ADMIN = ["System Manager", "Administrator", "Hotel Admin"]
export const CASH_DESK = ["Front Desk", "Night Auditor", ...CASH_ADMIN]
// the concierge's account is kept out, but not Administrator, who in Frappe
// holds every role, Kamra Agent too: as the server's _deny_agent (caja/api.py).
// Only he has the Administrator role.
const isAgent = (roles: string[]) => roles.includes("Kamra Agent") && !roles.includes("Administrator")
export const isCashAdmin = (roles: string[]) =>
  !isAgent(roles) && roles.some((r) => CASH_ADMIN.includes(r))
export const isCashDesk = (roles: string[]) =>
  !isAgent(roles) && roles.some((r) => CASH_DESK.includes(r))

const API = "kamra_uy.caja.api"
const FACTURA = "kamra_uy.caja.factura"

/** The parameters that say something: an empty filter is left out. */
function given(params: Record<string, unknown>) {
  return Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ""))
}

/** A read: POST like every other call (see the header), never cached. */
const get = <T>(method: string, params: Record<string, unknown> = {}) => post<T>(method, given(params))

/** `once`: twice is not the same as once, so a cut half way does not send it again by itself (lib/api). */
async function post<T>(method: string, params: Record<string, unknown> = {}, once = false): Promise<T> {
  const r = await frappeFetch<{ message: T }>(`/api/method/${method}`, {
    method: "POST",
    body: JSON.stringify(params),
    once,
  })
  return r.message
}

export const movementForReservation = (reservation: string) =>
  get<{ movement: Movement | null; defaults: MovementDefaults }>(`${API}.movement_for_reservation`, { reservation })

export const paidBefore = (reservation: string, f: {
  amount: string | null; currency: string; movement_date: string; collection_date: string; platform_part: string | null
}) => get<PaidBefore | null>(`${API}.paid_before`, { reservation, ...f, amount: f.amount ?? "", platform_part: f.platform_part ?? "" })

export const saveMovement = (data: MovementInput, confirmMismatch = false) =>
  post<Movement>(`${API}.save_movement`, { data: JSON.stringify(data), confirm_mismatch: confirmMismatch ? 1 : 0 }, !data.name && !data.reservation)

/** HR-559: whether a saved «Tarjeta» or «Otro» movement was the platform's virtual card, answered on the booking. */
export const answerMovementCard = (movement: string, card: boolean) =>
  post<Movement>(`${API}.answer_virtual_card`, { movement, card: card ? 1 : 0 })

/** HR-553b: the desk gave the guest back what the booking said goes back of this movement, the virtual card charged. */
export const givenBack = (movement: string, undo = false) =>
  post<Movement>(`${API}.given_back`, { movement, undo: undo ? 1 : 0 })

export const movementProperties = () => get<CashProperty[]>(`${API}.movement_properties`)

export const deleteMovement = (name: string) => post<{ ok: true }>(`${API}.delete_movement`, { name })

export const listMovements = (f: CashFilters, start = 0, pageLength = 100) =>
  get<MovementList>(`${API}.list_movements`, { ...f, start, page_length: pageLength })

/** A movement as it is now; null if it is not there. One without a booking is only in the list, which is an admin's. */
export const readMovement = async (m: Movement): Promise<Movement | null> =>
  (m.reservation
    ? [(await movementForReservation(m.reservation)).movement]
    : (await listMovements({ date_from: m.movement_date, date_to: m.movement_date, q: m.name })).rows
  ).find((r) => r?.name === m.name) ?? null

export const movementHistory = (name: string) => get<HistoryEntry[]>(`${API}.history`, { name })

/** Without `issueDate`, the one the server proposes. */
export const invoicePreview = (name: string, issueDate?: string) =>
  get<InvoicePreview>(`${FACTURA}.preview`, { name, ...(issueDate && { issue_date: issueDate }) })

export const generateInvoice = (name: string, buyer?: Buyer, mailTo?: string, issueDate?: string) =>
  post<Movement>(`${FACTURA}.generate`, {
    name, ...(buyer && { buyer: JSON.stringify(buyer) }), ...(mailTo && { mail_to: mailTo }),
    ...(issueDate && { issue_date: issueDate }),
  }, true)

/** Emails an issued invoice now; one still waiting to go out only changes its address. */
export const sendInvoiceMail = (uyCfe: string, email: string) =>
  post<Movement>(`${FACTURA}.send_mail`, { uy_cfe: uyCfe, email }, true)

/** The serie and number of a document made by hand in Factura Express's
 *  portal: the invoice or one of its credit notes (`issued_at` as the desk
 *  types it, Montevideo time, YYYY-MM-DDTHH:MM). */
/** `already_issued`: the provider had already issued it; the movement comes with that one, and nothing was recorded. */
export const recordManual = (uy_cfe: string, serie: string, number: string, issued_at: string, unverifiedOk = false) =>
  post<Movement & { already_issued?: boolean }>(`${FACTURA}.record_manual`,
    { uy_cfe, serie, number, issued_at, ...(unverifiedOk && { unverified_ok: 1 }) })

/** `guestInHand`: how much of it was given back to the guest by hand, only when the server asks (`creditAsk`).
 *  With a credit note that `m` does not show, the server refuses (409): the one before may have lost its answer. */
export const creditNote = (m: Movement, amount: string, reason: string, guestInHand?: string) =>
  post<Movement>(`${FACTURA}.credit_note`, {
    name: m.name, amount, reason, notes_seen: JSON.stringify(m.credit_notes.map((n) => n.uy_cfe)),
    ...(guestInHand !== undefined && { guest_in_hand: guestInHand }),
  }, true)

/** What credit_note needs answered before it issues: of `amount`, how much was given back to the guest by hand
 *  (`guess`, what it would read by itself; `top`, the most it can be); with `recorded`, what is already marked as given
 *  back and has no note yet, how much besides that. Of a booking to come or in house, also `spare`: past it, the
 *  check-out asks for it again unless the booking's price (`price`, in `price_currency`) comes down too. Null when
 *  that was not why it refused. */
export function creditAsk(e: unknown): {
  amount: string; guess: string; top: string; recorded?: string
  spare?: string; price?: string; price_currency?: string
} | null {
  try {
    return JSON.parse((e as { body?: string }).body ?? "").credit_ask ?? null
  } catch {
    return null
  }
}

/** Download the filtered movements (every row, not just the page shown). */
export async function exportMovements(fmt: "xlsx" | "csv", f: CashFilters): Promise<void> {
  const res = await postRaw(`/api/method/${API}.export_movements`, given({ ...f, fmt }))
  if (!res.ok) {
    const err = Object.assign(new Error(), { status: res.status, body: await res.text() })
    err.message = serverError(err)
    throw err
  }
  const blob = await res.blob()
  const named = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(res.headers.get("Content-Disposition") ?? "")
  const a = document.createElement("a")
  a.href = URL.createObjectURL(blob)
  a.download = named ? decodeURIComponent(named[1]) : `caja-mayor-${f.date_from ?? ""}-${f.date_to ?? ""}.${fmt}`
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(a.href), 1000)
}

/** The 409 save_movement answers when an admin changes the amount, the
 *  currency or the residence of an invoiced movement without confirming. */
export function isInvoiceMismatch(e: unknown): boolean {
  const { status, body } = e as { status?: number; body?: string }
  return status === 409 && !!body && body.includes("invoice_mismatch")
}

/** save_movement refused «Tarjeta» or «Otro» without saying whether it was the platform's virtual card (HR-559). */
export function isVirtualCardAsk(e: unknown): boolean {
  const { body } = e as { body?: string }
  return !!body && body.includes("virtual_card_ask")
}

/** The 422 generate answers when the law asks for a buyer detail. */
export const needsBuyer = (e: unknown) => (e as { status?: number }).status === 422

/** The invoicing service does not answer: there is no preview, but the invoice
 *  can be issued and goes out on its own when it is back. What is already known
 *  of its buyer, and what the law asks of them and is missing. */
export function serviceDown(e: unknown): { buyer?: Buyer; needs?: BuyerField[]; mail?: MailOffer; issue?: IssueDate } | null {
  const body = errorBody(e)
  return body.exc_type === "CoreDown" ? body : null
}

/** The provider could not tell whether it had already issued the invoice whose
 *  number is being recorded: only a second, explicit yes records it. */
export const unverified = (e: unknown) => !!errorBody(e).unverified

function errorBody(e: unknown) {
  try {
    return JSON.parse((e as { body?: string }).body ?? "") ?? {}
  } catch {
    return {}
  }
}

/** The movement's receipt to print (HR-489). */
export const receiptUrl = (name: string) => `/recibo-caja?n=${encodeURIComponent(name)}`

export const cents = (s: string | null | undefined) => Math.round(Number(s ?? 0) * 100)

/** What a credit note can still take: the invoice's total less what earlier
 *  notes credited (never the movement's amount, which a mismatch changes). */
export function liveAmount(inv: CashInvoice | null): string {
  // of several invoices, only those that went out
  const out = inv?.parts ? inv.parts.filter((p) => !p.missing) : inv ? [inv] : []
  return (out.reduce((s, i) => s + Math.max(0, cents(i.total) - cents(i.credited)), 0) / 100).toFixed(2)
}

/** The invoices of a sale: one, or one per VAT period. */
export const invoiceParts = (inv: CashInvoice | null): (CashInvoice | CashInvoicePart)[] => inv?.parts ?? (inv ? [inv] : [])

/** One of the sale's invoices went out and another did not. */
export const invoiceMissing = (inv: CashInvoice | null) => !!inv?.parts?.some((p) => p.missing)

/** An invoice not yet credited in full: it stands, so it is never issued again. */
export const invoiceLive = (inv: CashInvoice | null) => !!inv && cents(liveAmount(inv)) > 0

export const invoiceNumber = (inv: { serie: string | null; number: string | null } | null) =>
  inv && (inv.serie || inv.number) ? [inv.serie, inv.number].filter(Boolean).join("-") : ""

const CFE_LABELS: Record<string, string> = {
  "e-ticket": "e-Ticket",
  "e-factura": "e-Factura",
  "e-factura-exportacion": "e-Factura de Exportación",
  "nc-e-ticket": "Nota de crédito de e-Ticket",
  "nc-e-factura": "Nota de crédito de e-Factura",
  "nc-e-factura-exportacion": "Nota de crédito de e-Factura de Exportación",
}

/** The document's name as the DGI calls it (a name, not a phrase). */
export const cfeLabel = (cfeType: string | null | undefined) => (cfeType ? CFE_LABELS[cfeType] ?? cfeType : "")
