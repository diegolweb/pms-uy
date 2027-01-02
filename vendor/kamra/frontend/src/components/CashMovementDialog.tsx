/*  «Movimiento de Caja» (HR-487; D-SC-3, D-SC-4, D-SC-8, D-SC-10): the form
    of one cash movement, with the owner's fields in the owner's order. One
    per reservation: opened from the booking it loads that one or starts it
    from the server's defaults (caja.api.movement_for_reservation); opened
    from Caja Mayor it starts from the list's row (the full Movement), or
    empty for a manual one.

    Who edits what is the server's (save_movement): the front desk edits until
    the movement has an invoice and then only reads it; the admin edits every
    field at any time. When the admin changes the amount, the currency or the
    residence of an invoiced movement the form warns before saving, sends the
    confirmation, and then marks it «La factura no coincide» with the credit
    note and the new invoice on offer - nothing is issued on its own.

    «Fecha de facturación», «Serie» and «Número de factura» come from the
    invoice (Gsoft or the portal) and are never typed here.

    A manual movement's hotel (L39-1): when the admin sees more than one
    Uruguayan property (caja.api.movement_properties), «Hotel» comes first,
    required, starting from the property chosen in the header; with one, the
    server puts it and nothing is shown.

    A manual movement is money received or paid out («Entrada», «Salida»): the amount is written without its sign and
    saved below zero when paid out. Money paid out is invoiced to nobody: it has no residence, no invoice and no receipt.

    A group's room with money already collected in Kamra: the form says how much
    and asks whether the amount holds it, starting from what the server works
    out of the amount (caja.api.paid_before). Saved, the answer rules, with the
    figure it was given for, until the amount changes: then it proposes again, and
    the amount may hold only what it held before. The method that documents what Kamra collected always holds it: nothing is asked.

    A group with a room whose money the platform collects (Airbnb, Despegar): before that, the form asks how much of
    the amount the platform paid (D-HR-231), unmarked, and what it answers rules. A movement from before the question
    keeps being read without it until its amount or its currency changes. */

import { useCallback, useEffect, useRef, useState } from "react"
import { Printer, Receipt, Save, Trash2, TriangleAlert, X } from "lucide-react"
import { Button } from "./ui/button"
import { GroupOwes } from "./GroupMoney"
import ResidentChargedNote from "./ResidentChargedNote"
import InvoiceDialog, { type InvoiceMode } from "./InvoiceDialog"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount, moneyLocale, withCur } from "../lib/money"
import { listDate, momentParts } from "../lib/localDates"
import { hotelToday } from "../lib/stay"
import { getCurrentProperty } from "../lib/api"
import { typedAmount } from "../lib/typedAmount"
import { useEscapeLayer } from "../lib/escapeLayer"
import { VirtualCardAsk } from "./VirtualCardCheck"
import {
  CASH_CURRENCIES,
  PAYMENT_METHODS,
  maybeVirtualCard,
  methodName,
  deleteMovement,
  fieldName,
  invoiceLive,
  isInvoiceMismatch,
  isVirtualCardAsk,
  movementForReservation,
  movementHistory,
  movementProperties,
  paidBefore,
  receiptUrl,
  saveMovement,
  type CashCurrency,
  type CashProperty,
  type HistoryEntry,
  type Movement,
  type MovementInput,
  type PaidBefore,
  type PaymentMethod,
  type ReferenceAmounts,
  type IncludesPaid,
  type Resident,
} from "../lib/caja"

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 disabled:bg-zinc-50 disabled:text-zinc-600"

interface Form {
  /** a manual movement paid out of the cash: saved below zero, written without the sign */
  out: boolean
  property: string
  movement_date: string
  amount: string
  currency: CashCurrency | ""
  description: string
  payment_method: PaymentMethod | ""
  reference: string
  collection_date: string
  resident: Resident | ""
  /** chosen here, seeing `seen_paid`; "": the saved one or the server's proposal */
  includes_paid: IncludesPaid | ""
  seen_paid: string
  /** how much of the amount the platform paid (D-HR-231); "": not answered */
  platform: PlatformShare | ""
  platform_text: string
}

type PlatformShare = "all" | "part" | "none"

const EMPTY: Form = {
  out: false, property: "", movement_date: "", amount: "", currency: "", description: "", payment_method: "", reference: "",
  collection_date: "", resident: "", includes_paid: "", seen_paid: "",
  platform: "", platform_text: "",
}

const isOut = (m: Movement) => !m.reservation && Number(m.amount) < 0
const shownAmount = (m: Movement) => fmtAmount(isOut(m) ? m.amount.replace("-", "") : m.amount, m.currency)

function formOf(m: Movement): Form {
  const part = m.platform_part ?? null
  const platform = part === null ? "" : sameCents(part, m.amount) ? "all" : Number(part) === 0 ? "none" : "part"
  return {
    out: isOut(m),
    property: m.property,
    movement_date: m.movement_date,
    amount: shownAmount(m),
    currency: m.currency,
    description: m.description,
    payment_method: m.payment_method,
    reference: m.reference ?? "",
    collection_date: m.collection_date ?? "",
    resident: m.resident ?? "",
    includes_paid: "",
    seen_paid: "",
    platform,
    platform_text: platform === "part" ? fmtAmount(part, m.currency) : "",
  }
}

/** The amount as typed, in the property's way of writing it. Null when unclear or zero: never guessed. */
function parsedAmount(text: string): string | null {
  const s = text.trim()
  const negative = s.startsWith("-")
  const n = typedAmount(negative ? s.slice(1).trim() : s, moneyLocale(), 2)
  if (n === null || n === 0) return null
  return (negative ? -n : n).toFixed(2)
}

const sameCents = (a: string | null, b: string) => a !== null && Math.round(Number(a) * 100) === Math.round(Number(b) * 100)

export default function CashMovementDialog(props: {
  /** the booking it belongs to; absent for a manual movement */
  reservation?: string
  /** a movement from Caja Mayor's list (the full Movement) */
  movement?: Movement | null
  /** the admin edits everything; Caja Mayor's actions are theirs */
  admin: boolean
  /** opened from «Generar factura»: saving goes on to the invoice */
  intent?: "invoice"
  onClose: () => void
  /** the saved movement, or null once deleted */
  onChanged?: (m: Movement | null) => void
}) {
  const { t } = useT()
  const lang = useUILanguage()
  const reservation = props.reservation ?? props.movement?.reservation ?? null
  const [m, setM] = useState<Movement | null>(props.movement ?? null)
  const [form, setForm] = useState<Form>(props.movement ? formOf(props.movement) : EMPTY)
  const [base, setBase] = useState<Form>(form)
  const [refs, setRefs] = useState<ReferenceAmounts | null>(props.movement?.reference_amounts ?? null)
  const [charged, setCharged] = useState<Resident | null>(null)
  const [guest, setGuest] = useState<string | null>(props.movement?.guest_name ?? null)
  const [loaded, setLoaded] = useState(!reservation)
  const [confirming, setConfirming] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [invoice, setInvoice] = useState<InvoiceMode | null>(null)
  // `of`: what it was asked for, so a proposal for another amount is never saved
  const [asked, setAsked] = useState<(PaidBefore & { of: string; part: string | null }) | null | undefined>()
  // who collects in this group (D-HR-231): kept when a later look-up fails, so an answer is never lost with it
  const [payer, setPayer] = useState<PaidBefore["platform"]>(null)
  // what that answer was asked for; "any": this booking has nothing to ask, whatever the amount
  const [checkedFor, setCheckedFor] = useState("")
  const [history, setHistory] = useState<HistoryEntry[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // HR-559 (D-HR-169): the channel whose virtual card is to charge, and the save that waits for whether it was it
  const [cardChannel, setCardChannel] = useState<string | null>(null)
  const [cardAsk, setCardAsk] = useState<{ confirm: boolean; invoice: boolean } | null>(null)
  // a manual movement's hotels (null until the server answers; [] if it could not)
  const [hotels, setHotels] = useState<CashProperty[] | null>(reservation ? [] : null)
  const sending = useRef(false)

  const adopt = useCallback((next: Movement) => {
    setM(next)
    const f = formOf(next)
    setForm(f)
    setBase(f)
    if (next.reference_amounts) setRefs(next.reference_amounts)
    setGuest(next.guest_name)
    setHistory(null)
  }, [])

  // a reservation's movement: the server's, or its defaults to start one
  useEffect(() => {
    if (!reservation) {
      if (!props.movement) {
        const f = { ...EMPTY, movement_date: hotelToday() }
        setForm(f)
        setBase(f)
      }
      return
    }
    let live = true
    movementForReservation(reservation).then(
      (r) => {
        if (!live) return
        if (r.movement) adopt(r.movement)
        else {
          const d = r.defaults
          const f = { ...EMPTY, movement_date: d.movement_date, description: d.description, resident: (d.resident ?? "") as Form["resident"] }
          setForm(f)
          setBase(f)
          setGuest(d.guest_name)
        }
        setRefs(r.movement?.reference_amounts ?? r.defaults.reference_amounts)
        setCharged((r.movement ? r.movement : r.defaults).resident_charged ?? null)
        setCardChannel(r.defaults.virtual_card_channel ?? null)
        setLoaded(true)
      },
      (e) => {
        if (!live) return
        setError((e as Error).message)
        setLoaded(true)
      },
    )
    return () => {
      live = false
    }
  }, [reservation, props.movement, adopt])

  // a manual movement: the hotels it may go to; a new one starts from the
  // header's property when that is one of them
  useEffect(() => {
    if (reservation) return
    let live = true
    movementProperties().then(
      (list) => {
        if (!live) return
        setHotels(list)
        const chosen = getCurrentProperty()
        if (!props.movement && list.length > 1 && list.some((h) => h.name === chosen)) {
          setForm((f) => ({ ...f, property: chosen }))
          setBase((b) => ({ ...b, property: chosen }))
        }
      },
      (e) => {
        if (!live) return
        setHotels([])
        setError((e as Error).message)
      },
    )
    return () => {
      live = false
    }
  }, [reservation, props.movement])

  // «Generar factura» / «Ver factura» from the booking: straight to the invoice
  // once the movement is there (without one, the form saves and goes on)
  const opened = useRef(false)
  useEffect(() => {
    if (opened.current || !loaded || props.intent !== "invoice" || !m) return
    opened.current = true
    if (invoiceLive(m.invoice)) setInvoice("view")
    else if (m.can_invoice) setInvoice("generate")
    else if (m.invoice) setInvoice("view")
  }, [loaded, m, props.intent])

  function changed(next: Movement | null) {
    if (next) adopt(next)
    props.onChanged?.(next)
  }

  const inv = m?.invoice ?? null
  // the front desk reads an invoiced movement; the admin edits it all
  const readOnly = !!m && !props.admin && !!inv
  const fiscalLocked = readOnly || (!!m && !m.can_edit_fiscal)
  const dirty = (Object.keys(form) as (keyof Form)[]).some((k) => form[k] !== base[k])
  // Escape closes this dialog alone, never the booking under it, and (like a
  // click outside) not while it holds unsaved changes or is saving
  useEscapeLayer(() => {
    if (!dirty && !busy) props.onClose()
  })
  const typedMoney = parsedAmount(form.amount)
  const out = form.out && !reservation
  const amount = out && typedMoney ? `-${typedMoney}` : typedMoney
  const amountOk = amount !== null && (!reservation || Number(amount) > 0)
  // what the platform paid of it, as answered; null: not answered, or not an amount that fits
  const typed = parsedAmount(form.platform_text)
  const tooMuch = amountOk && typed !== null && Number(typed) > Number(amount)
  const part = !amountOk || !form.platform ? null : form.platform === "all" ? amount : form.platform === "none" ? "0.00"
    : typed !== null && Number(typed) > 0 && !tooMuch ? typed : null
  const about = JSON.stringify([amountOk ? amount : null, form.currency, form.movement_date, form.collection_date, part])
  useEffect(() => {
    if (!reservation || !loaded) return
    let live = true
    const [amount, currency, movement_date, collection_date, platform_part] = JSON.parse(about)
    let timer: ReturnType<typeof setTimeout>
    const ask = (again: number[]) => {
      const answered = (r: typeof asked, of: string) => {
        if (!live) return
        setAsked(r)
        setCheckedFor(of)
      }
      paidBefore(reservation, { amount, currency, movement_date, collection_date, platform_part }).then(
        (r) => {
          answered(r && { ...r, of: about, part: platform_part }, r ? about : "any") // null: nothing to ask of this booking
          if (live) setPayer(r?.platform ?? null)
        },
        () => {
          answered(null, about) // unanswered, the server works it out
          if (live && again.length) timer = setTimeout(() => ask(again.slice(1)), again[0])
        },
      )
    }
    timer = setTimeout(() => ask([1000, 3000]), 250)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [reservation, loaded, about, m])
  const told = asked && form.payment_method !== "Saldo MP" ? asked : null
  // with nothing collected nothing is asked, and what the server answers for it is saved:
  // a link paid with the form open is not inside the amount
  const paidInKamra = told && Number(told.paid) > 0 ? told : null
  // a card or «Otro» keeps the answer it had while it stays the same way to pay
  const byCard = maybeVirtualCard(form.payment_method)
  const keptCard = m && m.payment_method === form.payment_method ? m.virtual_card ?? null : null
  // D-HR-231: not of what documents Kamra's own money nor of the virtual card's
  const platform = payer && amountOk && form.currency && form.payment_method !== "Saldo MP" && !(byCard && keptCard === "Sí") ? payer : null
  const sameMoney = !!m && sameCents(amount, m.amount) && form.currency === m.currency
  // one from before the question may stay without its answer while its amount and its currency do
  // (not one that was never asked: Kamra's own money, or the virtual card's, that is now another way to pay)
  const wasAsked = m?.payment_method !== "Saldo MP" && m?.virtual_card !== "Sí"
  const needsPart = !!platform && !fiscalLocked && part === null && (!!form.platform || !sameMoney || !wasAsked)
  // the other question is about the guest's money: it waits for this answer, and for what the server says with it;
  // with no amount yet, too: it would come and go
  const asks = payer && !fiscalLocked && !(byCard && keptCard === "Sí") && (part === null || asked?.part === null) ? null : paidInKamra
  // a click answers for the figure it was made on; the saved answer, for the amount
  // it was saved with; otherwise the server proposes again, and the form shows it
  const clicked = (asks?.paid === form.seen_paid && form.includes_paid) || null
  // (and for the guest's money it was saved with: another part of the platform's is another question, and the first
  // answer too, «None of it» as well: what was said before it counted the platform's money)
  const samePart = part === null || m?.platform_part == null ? part === (m?.platform_part ?? null) : sameCents(part, m.platform_part)
  const kept = m && sameMoney && (!platform || samePart) ? m.includes_paid : null
  // a question that is not on the form is not answered for the front desk
  const proposed = told?.of === about && (asks || !paidInKamra) ? told.includes : null
  const includes: IncludesPaid | null = clicked || kept || proposed || null
  // an amount that matches nothing comes with no answer: the front desk gives it before saving, and what
  // is still being looked up is waited for (D-HR-167, D-HR-169)
  const looking = !!reservation && !fiscalLocked && form.payment_method !== "Saldo MP" && checkedFor !== "any" && checkedFor !== about
  const unanswered = !!asks && !fiscalLocked && !looking && amountOk && !!form.currency && !includes
  const pickHotel = !reservation && (hotels?.length ?? 0) > 1
  const valid =
    !looking && !needsPart && !unanswered &&
    hotels !== null && (!pickHotel || !!form.property) &&
    !!form.movement_date && amountOk && !!form.currency && !!form.payment_method && !!form.description.trim()
  const resident = out ? null : form.resident || null
  // what the invoice says no longer matches: warn before saving (D-SC-8)
  const breaksInvoice =
    !!m && props.admin && invoiceLive(inv) &&
    (!sameCents(amount, m.amount) || form.currency !== m.currency || resident !== m.resident)

  const set = <K extends keyof Form>(k: K, v: Form[K]) => setForm((f) => ({ ...f, [k]: v }))
  // another platform's answer is another question about the guest's money
  const setPlatform = (v: Partial<Pick<Form, "platform" | "platform_text">>) =>
    setForm((f) => ({ ...f, ...v, includes_paid: "", seen_paid: "" }))

  async function save(confirm: boolean, card?: Resident, invoice = false): Promise<Movement | null> {
    if (sending.current) return null // a second click never saves twice
    if (!valid || !amount) return null
    if (breaksInvoice && !confirm) {
      setConfirming(true)
      return null
    }
    if (cardChannel && byCard && !card && !keptCard) {
      setCardAsk({ confirm, invoice }) // was it the platform's virtual card? No way round it (D-HR-169)
      return null
    }
    sending.current = true
    setBusy(true)
    setError(null)
    const data: MovementInput = {
      ...(m ? { name: m.name } : {}),
      reservation,
      ...(pickHotel ? { property: form.property } : {}),
      movement_date: form.movement_date,
      amount,
      currency: form.currency as CashCurrency,
      description: form.description.trim(),
      payment_method: form.payment_method as PaymentMethod,
      reference: form.reference.trim() || null,
      collection_date: form.collection_date || null,
      resident,
      includes_paid: includes === "earlier" ? "Sí" : includes,
      paid_before: (!clicked && kept ? m?.paid_before : includes === "earlier" ? asks?.earlier : includes && asks?.paid) || null,
      ...(byCard && (card || keptCard) ? { virtual_card: card || keptCard } : {}),
      ...(platform && !fiscalLocked && !(byCard && card === "Sí") ? { platform_part: part } : {}), // left out: not asked
    }
    try {
      const saved = await saveMovement(data, confirm)
      setConfirming(false)
      changed(saved)
      return saved
    } catch (e) {
      if (isInvoiceMismatch(e)) setConfirming(true)
      else if (isVirtualCardAsk(e) && !card) {
        setCardChannel((c) => c ?? "OTA")
        setCardAsk({ confirm, invoice })
      } else setError((e as Error).message)
      return null
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  async function saveThenInvoice(confirm = false, card?: Resident) {
    const saved = dirty || !m ? await save(confirm, card, true) : m
    if (saved?.can_invoice) setInvoice("generate")
  }

  const answerCard = (card: boolean) => {
    const wait = cardAsk
    setCardAsk(null)
    if (!wait) return
    const answer: Resident = card ? "Sí" : "No"
    void (wait.invoice ? saveThenInvoice(wait.confirm, answer) : save(wait.confirm, answer))
  }

  async function remove() {
    if (!m || sending.current) return
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      await deleteMovement(m.name)
      props.onChanged?.(null)
      props.onClose()
    } catch (e) {
      setError((e as Error).message)
      setDeleting(false)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  function loadHistory() {
    if (!m || history) return
    movementHistory(m.name).then(setHistory, (e) => setError((e as Error).message))
  }

  const stamp = (v: string) => {
    const p = momentParts(v, lang)
    return p ? `${p.date} ${p.time}` : v
  }
  const sign: Record<string, string> = { USD: "US$", UYU: "$" }
  const money = (v: string, c: string) => withCur(fmtAmount(v, c), sign[c] ?? `${c} `)
  // a value of «Changes», as the form shows it
  const shown = (field: string, v: unknown) => {
    if (field === "invoice_mismatch") return Number(v) ? t("Yes") : t("No")
    if (v === null || v === undefined || v === "") return field === "platform_part" || field === "includes_paid" ? t("No answer") : "—"
    if (["amount", "platform_part", "paid_before"].includes(field) && Number.isFinite(Number(v))) return fmtAmount(String(v), m?.currency ?? "")
    if (field.endsWith("_date")) return listDate(String(v), lang)
    if (field === "payment_method") return t(methodName(String(v)))
    if (["resident", "includes_paid", "virtual_card"].includes(field)) return v === "Sí" ? t("Yes") : t("No")
    return String(v)
  }
  const settled = (m?.settled ?? []).reduce<Record<string, number>>((acc, s) => {
    acc[s.currency] = (acc[s.currency] ?? 0) + Number(s.amount)
    return acc
  }, {})
  const payers = (platform?.name ?? "").split(" y ") // «Airbnb y Despegar»: said in the reader's language
  const noInvoice = out && !inv // (one that had its invoice before it was made an outflow still shows it)
  const goesOn = props.intent === "invoice" && !inv
  const title = reservation ? t("Cash movement") : m ? t("Manual movement") : t("Add manual movement")
  const sub = [m?.name, reservation, guest].filter(Boolean).join(" · ")

  return (
    <>
      <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center" role="dialog" aria-modal="true" aria-label={title}>
        <div className="absolute inset-0 bg-black/40" onClick={() => !dirty && props.onClose()} aria-hidden />
        <div className="relative flex max-h-[94vh] w-full max-w-lg flex-col rounded-t-2xl bg-white shadow-2xl sm:rounded-2xl">
          <header className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4">
            <div className="min-w-0">
              <h2 className="text-lg font-semibold text-zinc-900">{title}</h2>
              {sub && <p className="truncate text-sm text-zinc-500">{sub}</p>}
            </div>
            <Button variant="ghost" onClick={props.onClose} aria-label={t("Close")}>
              <X className="size-5" />
            </Button>
          </header>

          <div className="space-y-3 overflow-y-auto px-5 py-4 text-sm" data-testid="cash-movement-form">
            {!loaded && !error && <p className="text-zinc-500">{t("Loading…")}</p>}
            {loaded && (
              <>
                {m?.invoice_mismatch && (
                  <div role="status" className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                    <p className="flex items-center gap-1.5 font-medium">
                      <TriangleAlert className="size-4" aria-hidden />{t("The invoice does not match")}
                    </p>
                    {props.admin && (
                      <p>{t("Make the credit note and then the new invoice.")}</p>
                    )}
                  </div>
                )}
                {readOnly && (
                  <p className="rounded-lg bg-zinc-50 px-3 py-2 text-zinc-600">
                    {t("It has an invoice: only the administrator can change it.")}
                  </p>
                )}

                {pickHotel && (
                  <label className="block">
                    <span className="mb-1 block text-zinc-500">{t("Hotel")}</span>
                    <select className={inputCls} required disabled={fiscalLocked || !!inv} value={form.property}
                      aria-invalid={!form.property}
                      onChange={(e) => set("property", e.target.value)}>
                      <option value="">—</option>
                      {(hotels ?? []).map((h) => <option key={h.name} value={h.name}>{h.property_name}</option>)}
                    </select>
                  </label>
                )}

                {!reservation && (
                  <div role="group" aria-label={t("Type")} className="grid grid-cols-2 gap-2">
                    {[false, true].map((o) => (
                      <button key={String(o)} type="button" aria-pressed={out === o} disabled={fiscalLocked}
                        onClick={() => set("out", o)}
                        className={"min-h-11 rounded-lg border px-3 py-1.5 text-sm font-medium focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-brand-600 sm:min-h-9 " +
                          (out !== o ? "border-zinc-300 bg-white text-zinc-600 hover:bg-zinc-50"
                            : o ? "border-rose-600 bg-rose-50 text-rose-800" : "border-brand-600 bg-brand-50 text-brand-800")}>
                        {o ? t("Money paid out") : t("Money received")}
                      </button>
                    ))}
                  </div>
                )}

                <label className="block">
                  <span className="mb-1 block text-zinc-500">{t("Movement date")}</span>
                  <input type="date" className={inputCls} disabled={readOnly} value={form.movement_date}
                    onChange={(e) => set("movement_date", e.target.value)} />
                </label>

                <div className="grid grid-cols-[1fr_7rem] gap-2">
                  <label className="block">
                    <span className="mb-1 block text-zinc-500">{t("Movement amount")}</span>
                    <input className={inputCls} inputMode="decimal" disabled={fiscalLocked} value={form.amount}
                      aria-invalid={!!form.amount && !amountOk}
                      onChange={(e) => {
                        // «-500» typed in a manual one is money paid out: the button takes the sign
                        const bare = reservation ? null : e.target.value.match(/^\s*[-−][-−\s]*(.*)$/)
                        setForm((f) => bare ? { ...f, amount: bare[1], out: true } : { ...f, amount: e.target.value })
                      }} />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-zinc-500">{t("Currency")}</span>
                    <select className={inputCls} disabled={fiscalLocked} value={form.currency}
                      onChange={(e) => {
                        const currency = e.target.value as CashCurrency
                        // the part was written in the other currency
                        setForm((f) => ({ ...f, currency, platform_text: currency === f.currency ? f.platform_text : "" }))
                      }}>
                      <option value="">—</option>
                      {CASH_CURRENCIES.map((c) => <option key={c} value={c}>{c}</option>)}
                    </select>
                  </label>
                </div>
                {!!form.amount && !amountOk && (
                  <p className="text-xs text-rose-700">
                    {reservation ? t("Write an amount above zero.") : t("Write an amount other than zero.")}
                  </p>
                )}
                {platform && (
                  <fieldset>
                    <legend className="mb-1 text-zinc-700">
                      {payers.length > 1
                        ? t("How much of this amount did {a} and {b} pay?", { a: payers[0], b: payers[1] })
                        : t("How much of this amount did {platform} pay?", { platform: platform.name })}
                    </legend>
                    <div className="flex flex-wrap gap-x-4 gap-y-1">
                      {(["all", "none", "part"] as PlatformShare[]).map((r) => (
                        <label key={r} className="flex items-center gap-2">
                          <input type="radio" name="platform_part" className="size-4 accent-brand-600" disabled={fiscalLocked}
                            checked={form.platform === r} onChange={() => setPlatform({ platform: r })} />
                          {r === "all" ? t("All of it") : r === "none" ? t("None of it") : t("Part of it")}
                        </label>
                      ))}
                    </div>
                    {form.platform === "part" && (
                      <label className="mt-2 flex items-center gap-2">
                        <input className={`${inputCls} max-w-40`} inputMode="decimal" disabled={fiscalLocked} value={form.platform_text}
                          aria-label={t("Part of it")} aria-invalid={needsPart}
                          onChange={(e) => setPlatform({ platform_text: e.target.value })} />
                        <span className="text-zinc-500">{form.currency}</span>
                      </label>
                    )}
                    {needsPart ? (
                      <p role="status" className="mt-1 text-xs text-amber-700">
                        {!form.platform ? t("Choose one: it cannot be saved without an answer.")
                          : tooMuch ? t("That part cannot be more than the amount of the movement.")
                            : t("Write how much. If it was zero, choose «None of it».")}
                      </p>
                    ) : part !== null && form.platform !== "none" && (
                      <p role="status" className="mt-1 text-xs text-zinc-600">
                        {sameCents(part, amount ?? "") ? t("The guest paid none of this amount.")
                          : t("The rest, {amount}, was paid by the guest.",
                            { amount: money((Number(amount) - Number(part)).toFixed(2), form.currency) })}
                      </p>
                    )}
                  </fieldset>
                )}
                {asks && (
                  <fieldset>
                    <legend className="mb-1 text-zinc-700">
                      {t("{amount} had already been collected in Kamra before this movement. Does the amount include it?",
                        { amount: money(asks.paid, asks.currency) })}
                    </legend>
                    <div className="flex flex-wrap gap-x-4 gap-y-1">
                      {((asks.earlier ? ["Sí", "earlier", "No"] : ["Sí", "No"]) as IncludesPaid[]).map((r) => (
                        <label key={r} className="flex items-center gap-2">
                          <input type="radio" name="includes_paid" className="size-4 accent-brand-600" disabled={fiscalLocked}
                            checked={includes === r} onChange={() => setForm((f) => ({ ...f, includes_paid: r, seen_paid: asks.paid }))} />
                          {r === "Sí" ? t("Yes, it is the total") : r === "No" ? t("No, it is separate")
                            : t("Only the {amount} from before", { amount: money(asks.earlier ?? "", asks.currency) })}
                        </label>
                      ))}
                    </div>
                    {unanswered && (
                      <p role="status" className="mt-1 text-xs text-amber-700">{t("Choose one: with this amount, Kamra cannot tell.")}</p>
                    )}
                  </fieldset>
                )}
                {(refs || Object.keys(settled).length > 0) && (
                  <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 rounded-lg bg-zinc-50 px-3 py-2 text-xs text-zinc-600">
                    {refs && (
                      <>
                        <dt>{t("Booking total")}</dt>
                        <dd className="whitespace-nowrap text-zinc-900">{money(refs.total, refs.currency)}</dd>
                        {!asks && asked !== undefined && !(platform && asked && asked.part !== null) && (  /* the question says it already; the same figure with nothing to ask; with the platform's part answered it is only what the guest's part may hold */
                          <>
                            <dt>{t("Collected in Kamra")}</dt>
                            <dd className="whitespace-nowrap text-zinc-900">{asked ? money(asked.paid, asked.currency) : money(refs.paid, refs.currency)}</dd>
                          </>
                        )}
                        {refs.group_owes && (
                          <dd className="col-span-2"><GroupOwes amount={Number(refs.group_owes)} className="font-medium text-amber-700" /></dd>
                        )}
                      </>
                    )}
                    {Object.entries(settled).map(([c, n]) => (
                      <div key={c} className="contents">
                        <dt>{t("Settled by Caja Mayor")}</dt>
                        <dd className="whitespace-nowrap text-zinc-900">{money(n.toFixed(2), c)}</dd>
                      </div>
                    ))}
                  </dl>
                )}

                <label className="block">
                  <span className="mb-1 block text-zinc-500">{t("Description")}</span>
                  <input className={inputCls} disabled={readOnly} value={form.description}
                    onChange={(e) => set("description", e.target.value)} />
                </label>

                <label className="block">
                  <span className="mb-1 block text-zinc-500">{t("Payment method")}</span>
                  <select className={inputCls} disabled={readOnly} value={form.payment_method}
                    onChange={(e) => set("payment_method", e.target.value as PaymentMethod)}>
                    <option value="">—</option>
                    {PAYMENT_METHODS.map((p) => <option key={p} value={p}>{t(methodName(p))}</option>)}
                  </select>
                </label>

                <label className="block">
                  <span className="mb-1 block text-zinc-500">{t("Reference")}</span>
                  <input className={inputCls} disabled={readOnly} value={form.reference}
                    onChange={(e) => set("reference", e.target.value)} />
                </label>

                <div className={noInvoice ? "" : "grid grid-cols-2 gap-2"}>
                  {!noInvoice && (
                    <label className="block">
                      <span className="mb-1 block text-zinc-500">{t("Invoicing date")}</span>
                      <input className={inputCls} disabled readOnly
                        value={inv?.invoice_date ? listDate(inv.invoice_date, lang) : ""} />
                    </label>
                  )}
                  <label className="block">
                    <span className="mb-1 block text-zinc-500">{t("Collection date")}</span>
                    <input type="date" className={inputCls} disabled={readOnly} value={form.collection_date}
                      onChange={(e) => set("collection_date", e.target.value)} />
                  </label>
                </div>

                {!noInvoice && (
                  <div className="grid grid-cols-[5rem_1fr] gap-2">
                    <label className="block">
                      <span className="mb-1 block text-zinc-500">{t("Series")}</span>
                      <input className={inputCls} disabled readOnly value={inv?.serie ?? ""} />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-zinc-500">{t("Invoice number")}</span>
                      <input className={inputCls} disabled readOnly value={inv?.number ?? ""} />
                    </label>
                  </div>
                )}

                {!out && (
                  <fieldset>
                    <legend className="mb-1 text-zinc-500">{t("Uruguayan resident")}</legend>
                    <div className="flex gap-4">
                      {(["Sí", "No"] as Resident[]).map((r) => (
                        <label key={r} className="flex items-center gap-2">
                          <input type="radio" name="resident" className="size-4 accent-brand-600" disabled={fiscalLocked}
                            checked={form.resident === r} onChange={() => set("resident", r)} />
                          {r === "Sí" ? t("Yes") : t("No")}
                        </label>
                      ))}
                    </div>
                  </fieldset>
                )}
                {!fiscalLocked && !m?.invoice && (
                  <ResidentChargedNote chosen={form.resident} charged={charged}
                    amount={amount} currency={form.currency} booking={refs} />
                )}

                {confirming && (
                  <div role="alert" className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
                    <p className="font-medium">{t("The invoice no longer matches the movement")}</p>
                    <p>
                      {t("The issued invoice does not change. Saved, the movement is marked and you can make the credit note and the new invoice.")}
                    </p>
                    <div className="flex flex-wrap justify-end gap-2">
                      <Button variant="outline" disabled={busy} onClick={() => setConfirming(false)}>{t("Back")}</Button>
                      <Button disabled={busy} onClick={() => void (goesOn ? saveThenInvoice(true) : save(true))}>
                        {t("Save anyway")}
                      </Button>
                    </div>
                  </div>
                )}

                {deleting && (
                  <div role="alert" className="space-y-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800">
                    <p>{t("Delete this manual movement? It cannot be undone.")}</p>
                    <div className="flex justify-end gap-2">
                      <Button variant="outline" disabled={busy} onClick={() => setDeleting(false)}>{t("Back")}</Button>
                      <Button className="bg-rose-600 hover:bg-rose-700" disabled={busy} onClick={() => void remove()}>
                        {t("Delete")}
                      </Button>
                    </div>
                  </div>
                )}

                {m && (
                  <section className="space-y-1 border-t border-zinc-100 pt-3 text-xs text-zinc-500">
                    <p>{t("Created by {who} on {when}", { who: m.created_by, when: stamp(m.created_at) })}</p>
                    <details onToggle={(e) => (e.currentTarget as HTMLDetailsElement).open && loadHistory()}>
                      <summary className="cursor-pointer select-none text-zinc-700">{t("Changes")}</summary>
                      {!history && <p className="mt-1">{t("Loading…")}</p>}
                      {history && history.length === 0 && <p className="mt-1">{t("No changes since it was created.")}</p>}
                      {history && history.length > 0 && (
                        <ul className="mt-1 space-y-1.5">
                          {history.map((h, i) => (
                            <li key={i}>
                              <span className="text-zinc-700">{h.by}</span> · {stamp(h.at)}
                              <ul className="ms-3">
                                {h.changes.map((c, j) => (
                                  <li key={j}>
                                    {t(fieldName(c.field))}: {shown(c.field, c.from)} → {shown(c.field, c.to)}
                                  </li>
                                ))}
                              </ul>
                            </li>
                          ))}
                        </ul>
                      )}
                    </details>
                  </section>
                )}
              </>
            )}
            {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-rose-700">{t(error)}</p>}
          </div>

          <footer className="flex flex-wrap items-center justify-end gap-2 border-t border-zinc-100 px-5 py-3">
            {m && !m.reservation && m.can_delete && props.admin && !deleting && (
              <Button variant="ghost" className="me-auto text-rose-700" disabled={busy} onClick={() => setDeleting(true)}>
                <Trash2 className="size-4" aria-hidden />{t("Delete")}
              </Button>
            )}
            {m && !out && !isOut(m) && (
              <a href={receiptUrl(m.name)} target="_blank" rel="noreferrer"
                className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
                <Printer className="size-4" aria-hidden />{t("Print the receipt")}
              </a>
            )}
            {inv && (
              <Button variant="outline" onClick={() => setInvoice("view")}>
                <Receipt className="size-4" aria-hidden />{t("View invoice")}
              </Button>
            )}
            {m?.invoice_mismatch && props.admin && invoiceLive(inv) && (
              <Button variant="outline" onClick={() => setInvoice("credit")}>{t("Generate credit note")}</Button>
            )}
            {m && m.can_invoice && !out && !goesOn && (
              <Button variant="outline" disabled={busy || (dirty && (!valid || readOnly))} onClick={() => void saveThenInvoice()}>
                <Receipt className="size-4" aria-hidden />{t("Generate invoice")}
              </Button>
            )}
            {!readOnly && loaded && (goesOn ? (
              <Button disabled={busy || !valid || (!!m && !dirty && !m.can_invoice)} onClick={() => void saveThenInvoice()}>
                <Save className="size-4" aria-hidden />{busy ? t("Saving…") : t("Save and generate invoice")}
              </Button>
            ) : (
              <Button disabled={busy || !valid || (!!m && !dirty)} onClick={() => void save(false)}>
                <Save className="size-4" aria-hidden />{busy ? t("Saving…") : t("Save")}
              </Button>
            ))}
          </footer>
        </div>
      </div>
      {cardAsk && cardChannel && (
        <VirtualCardAsk channel={cardChannel} busy={busy} onAnswer={answerCard} onClose={() => setCardAsk(null)} />
      )}
      {invoice && m && (
        <InvoiceDialog
          movement={m}
          mode={invoice}
          admin={props.admin}
          onClose={() => setInvoice(null)}
          onChanged={(next) => changed(next)}
        />
      )}
    </>
  )
}
