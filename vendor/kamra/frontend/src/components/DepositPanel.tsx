/*  Take a deposit on a booking before arrival (#114): record it as paid at
    the desk, or send the guest a payment link. Either way it lands on the
    guest folio as an Advance, so the balance at check-in is right. Used in
    the reservation drawer and on the booking-confirmed screen. */

import { useEffect, useRef, useState, type ReactNode } from "react"
import { Check, Copy, Link2, Mail, MessageCircle, X } from "lucide-react"
import { call, forget, getCurrentProperty, landedMeanwhile, OTHER_PAID_BEFORE, PAID_BEFORE, postOnce } from "../lib/api"
import { useToldInSight } from "../lib/toldInSight"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { cur, useLocale, fmtAmount, withCur } from "../lib/money"
import { HomeMoneyNote, useShownMoney } from "./ShownMoney"
import { useT, t as translate } from "../lib/i18n"
import VirtualCardCheck, { VirtualCardAsk, asksWhose, isCardMode, useVirtualCard, VIRTUAL_CARD_KEY, virtualCardMode } from "./VirtualCardCheck"
import { Button } from "./ui/button"
import { CardNetworkPicker } from "./CardNetworkPicker"
import PaymentLinks, { markLinkSent, openLink, type PaymentLinkRow } from "./PaymentLinks"
import PaymentReceiptButton from "./PaymentReceiptButton"
import { useAuth } from "../lib/auth"
import { cardArgs, cardProblem, isCard } from "../lib/cardNetwork"


export interface DepositState {
  pct: number
  expected: number
  paid: number
  due: number
  /** In a group: what its main room, or a company on credit, still has to pay of this room: not asked here, nor secured yet. */
  covered?: number
  /** who pays `covered`, as the booking's page says it (68N-12) */
  covered_by?: { reservation?: string; company?: string } | null
  /** in a group: the part of `due` that is this room's own, what the check-in asks; the rest is the main room's to pay */
  own_due?: number
  /** what is still to pay of the stay when it is not `due`, as its page, «Hoy» and the check-out say: `due` keeps what secures
   *  the booking and its link; in a group it counts what the main room pays of this one, and with a virtual card
   *  it is only what the advance lacks, or the guest's part (68N-12, 69B) */
  still_due?: number
  /** when the platform's virtual card pays the stay: what may be charged to it now (none before its first day), and the rest of `due`, its guest's */
  card_due?: number
  guest_due?: number
  /** what the guest pays, paid and still has to pay here: the figures shown (kamra.guest_pays). The ones above are what secures
   *  the booking: they are what the forms below offer, never shown as the guest's (89A). Null while it cannot be said */
  guest_pays?: GuestPays | null
  link_url: string | null
  link_amount: number | null
  can_take: boolean
  /** what of `paid` the desk took outside the bills (Caja Mayor, D-HR-172), and where; with nothing left to pay, `can_take` is off */
  /** `written`, the amount the desk wrote on it, in its currency (68N: the line says that, not what it settles now); `beyond`, what it settles beyond that amount (`card`: the virtual card charged there, the platform's sale and the guest's tax on it; else what the stay owed) */
  outside?: { amount: number; by: string | null; over?: { amount: number; by?: string | null }; written?: string; beyond?: { amount: number; card?: boolean } }
}

export interface GuestPays {
  total: number
  paid: number
  left: number
  /** what a company on credit, the group's main room or the group's bill still pays of it: nobody paid that yet */
  covered: number
  covered_by: { reservation?: string; company?: string; group?: boolean } | null
  /** the platform the guest paid when booking, and how much, when it said it */
  platform: { channel: string | null; amount: number | null } | null
  /** what is left to charge to the platform's virtual card, or to claim from it */
  card: { channel: string | null; amount: number; declined: boolean } | null
  /** what is still missing of what secures the booking, when it is not all that is left */
  advance: number
  /** cancelled or a no-show: `total` is its fee */
  ended: boolean
}

const fmt = (n: number) =>
  withCur(fmtAmount(n || 0))

// foreign money is notes or a wire (kamra.api.FX_PAYMENT_MODES)
const FX_MODES = ["Cash", "Bank Transfer"]

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

export default function DepositPanel(props: {
  reservation: string
  deposit: DepositState
  guestPhone?: string | null
  /** the channel, when its virtual card pays the stay (HR-461g): a card payment here is the card's unless unticked */
  virtualCard?: string | null
  /** the stay is over and its guest owes nothing: paid, unless a company took part of it on credit */
  settled?: boolean
  /** the booking's drawer: nothing to take here, its figures alone (collected by the platform; in house, with nothing paid) */
  figuresOnly?: boolean
  /** the booking's drawer: "Resend payment confirmation" next to "Send payment link" (HR-476) */
  paymentReceipt?: boolean
  /** the booking's drawer: its cash buttons, after this card's own (Caja Mayor, HR-487) */
  actions?: ReactNode
  onChanged: (d: DepositState) => void
}) {
  const { t } = useT()
  const loc = useLocale()
  const shown = useShownMoney()
  const { ensureUnlocked, status: pinStatus } = useCashierAuth()
  // what a role that cannot see or bill the folio (a Revenue Manager) is not shown, nor asked for (HR-479)
  const { allowed } = useAuth()
  const canSeeLinks = allowed("Folio", "view_folio", ["Finance", "Front Desk", "Hotel Admin", "Kamra Agent", "Night Auditor"])
  const canBill = allowed("Folio", "bill", ["Finance", "Front Desk", "Hotel Admin", "Kamra Agent"])
  const receipt = !!props.paymentReceipt && canBill && !props.figuresOnly
  const { deposit } = props
  const [mode, setMode] = useState<"record" | "link" | null>(null)
  // what the platform's virtual card is charged now goes first, on its own; the rest is asked of the guest
  const cardDue = (props.virtualCard && deposit.card_due) || 0
  // in a group, this room's own: never what the main room pays of it (69B)
  const ownDue = deposit.own_due ?? deposit.due
  const guestDue = props.virtualCard ? deposit.guest_due ?? ownDue : ownDue
  const [amount, setAmount] = useState("")
  const [firstMode] = useState(loc.payment_modes[0] ?? "Cash")
  const [picked, setPayMode] = useState<string | null>(null)
  // a virtual card's charge opens with a card, not with cash: the till would not add up
  const payMode = picked ?? ((cardDue > 0 && virtualCardMode(loc)) || firstMode)
  const [card, setCard] = useState<{ network?: string; last4?: string }>({})
  const [reference, setReference] = useState("")
  // ticked while that card has something to charge now, until the desk unticks it
  const [toCard, setToCard] = useState(cardDue > 0)
  const charged = useVirtualCard(props.virtualCard, payMode, toCard)
  // a card payment of just the card's part, unticked: whose card it was is asked first (D-HR-169)
  const [askWhose, setAskWhose] = useState(false)
  // the key of the advance asked for and not answered yet (keyFor)
  const unanswered = useRef<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const told = useToldInSight(error)
  const [link, setLink] = useState<{
    url: string
    link_id: string
    message: string
    test_mode: boolean
  } | null>(null)
  const [copied, setCopied] = useState(false)
  const [links, setLinks] = useState<PaymentLinkRow[]>([])
  const [linksKey, setLinksKey] = useState(0)
  // money of another currency, as on the folio: notes or a transfer, at TODAY's rate; "" = the hotel's own
  const [fxRates, setFxRates] = useState<{ currency: string; buy_rate: number }[]>([])
  const [currency, setCurrency] = useState("")
  useEffect(() => {
    if (mode !== "record") return
    call<{ business_date: string; rates: { currency: string; buy_rate: number; rate_date: string }[] }>(
      "kamra.ledger.list_exchange_rates", { property: getCurrentProperty() })
      .then((r) => setFxRates(r.rates.filter((x) => x.rate_date === r.business_date)))
      .catch(() => setFxRates([]))
  }, [mode])
  const fxRate = fxRates.find((r) => r.currency === currency)?.buy_rate

  if (!deposit.can_take && !deposit.paid && !props.figuresOnly) return null

  function open(m: "record" | "link") {
    setMode(m)
    setError(null)
    setCurrency("")
    const card = m === "record" && cardDue > 0  // a link is always the guest's
    setToCard(card)
    if (card) setPayMode(null)
    setAmount(String((card ? cardDue : guestDue) || ""))
  }

  // what is due, in the currency the guest pays in; by `m`, the virtual card's part when it is charged to it
  function payIn(code: string, m = payMode) {
    const rate = fxRates.find((r) => r.currency === code)?.buy_rate
    const due = !rate && cardDue > 0 && toCard && isCardMode(m, loc) ? cardDue : guestDue
    setCurrency(rate ? code : "")
    setAmount(due ? (rate ? (due / rate).toFixed(2) : String(due)) : "")
  }

  /** Record the advance: `answer`, the desk's to whose card it was (VirtualCardAsk). */
  async function record(answer?: boolean) {
    const marked = charged || answer === true
    setBusy(true)
    setError(null)
    try {
      if (pinStatus?.required) await ensureUnlocked()
      const asked = {
        reservation: props.reservation,
        amount: Number(amount),
        mode: payMode,
        reference: reference.trim() || undefined,
        currency: currency || undefined,
        ...(answer === false ? { guest_card: 1 } : {}),
        ...cardArgs(payMode, card.network, card.last4),
      }
      const mark = marked ? VIRTUAL_CARD_KEY : ""
      if (await landedMeanwhile(unanswered, asked, mark, async () =>
        (await call<{ payments: object[] } | null>("kamra.api.get_folio", { reservation: props.reservation }))?.payments ?? [])) {
        props.onChanged((await call<{ deposit: DepositState }>("kamra.api.reservation_detail", { reservation: props.reservation })).deposit)
        return setError(OTHER_PAID_BEFORE)
      }
      const { before, out: r } = await postOnce<{ deposit: DepositState }>(unanswered, "kamra.api.record_advance", asked, mark)
      forget(unanswered, asked, mark)
      if (before) setError(PAID_BEFORE)
      if (marked) setPayMode(null)  // the next one is the guest's
      props.onChanged(r.deposit)
      setMode(null)
      setReference("")
      setCard({})
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  async function sendLink() {
    const prev = openLink(links)
    if (prev && !window.confirm(t("The previous link of {amt} will be annulled.", { amt: fmt(prev.amount) }))) return
    setBusy(true)
    setError(null)
    try {
      const r = await call<{
        url: string
        link_id: string
        message: string
        test_mode: boolean
        deposit: DepositState
      }>("kamra.api.deposit_payment_link", {
        reservation: props.reservation,
        amount: Number(amount) || undefined,
      })
      setLink(r)
      props.onChanged(r.deposit)
      setLinksKey((k) => k + 1)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  // the message was copied or WhatsApp opened with it: the guest's time starts
  async function sent(linkId: string) {
    try {
      await markLinkSent(linkId)
      onLinkSent()
    } catch (e) {
      setError(serverError(e))
    }
  }

  function onLinkSent() {
    props.onChanged(deposit)
    setLinksKey((k) => k + 1)
  }

  async function simulate() {
    setBusy(true)
    setError(null)
    try {
      const r = await call<{ deposit: DepositState }>("kamra.api.simulate_payment_link", {
        reservation: props.reservation,
      })
      props.onChanged(r.deposit)
      setLink(null)
      setMode(null)
      setLinksKey((k) => k + 1)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const waPhone = (props.guestPhone || "").replace(/[^\d]/g, "")
  // what is still to pay, as the booking's page says it; `due` stays what secures it and what its link asks (68N-12)
  const still = deposit.still_due ?? deposit.due
  const canTake = deposit.can_take && !props.figuresOnly
  const g = deposit.guest_pays
  const figures = g
    ? { label: g.ended ? t("Total") : t("Stay total"), total: g.total, paid: g.paid, left: g.left }
    : { label: t("Expected"), total: deposit.expected, paid: deposit.paid, left: still }
  const covered = Number((g ? g.covered : deposit.covered) ?? 0)
  const coveredBy = g ? g.covered_by : deposit.covered_by
  // all of it is paid, to the platform or to the hotel: what a company takes on credit nobody paid yet
  const allPaid = figures.total > 0 && figures.left <= 0 && !(covered > 0)
  // all the stay owes was paid outside the bills (Caja Mayor): paid, nothing offered (D-HR-172);
  // with something still due it is not «Pagado»: the label the figures give, as without Caja (68P)
  const paidOutside = !g && !!deposit.outside && !deposit.can_take && still <= 0
  const isPaid = allPaid || (!!props.settled && !(covered > 0)) || paidOutside

  return (
    <div className="rounded-xl border border-zinc-200 bg-white p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold text-zinc-800">{t("Deposit")}</h3>
        <span
          className={
            "rounded-full px-2 py-0.5 text-xs font-medium " +
            (isPaid
              ? "bg-emerald-50 text-emerald-700"
              : figures.paid > 0
                ? "bg-amber-50 text-amber-700"
                : "bg-zinc-100 text-zinc-600")
          }
        >
          {isPaid ? t("Paid") : figures.paid > 0 ? t("Part paid") : t("Not paid")}
        </span>
      </div>
      {/* columns to their content: three equal ones split «Pendiente de pago» at 390 (HR-564b) */}
      <dl className="mt-2 grid grid-cols-[repeat(3,auto)] gap-2 text-sm">
        <div>
          <dt className="text-xs text-zinc-400">{figures.label}</dt>
          <dd className="font-semibold tabular-nums text-zinc-900">
            {figures.total > 0 ? shown(figures.total) : "-"}
          </dd>
        </div>
        <div>
          <dt className="text-xs text-zinc-400">{t("Paid")}</dt>
          <dd className="font-semibold tabular-nums text-emerald-700">{shown(figures.paid)}</dd>
        </div>
        <div>
          <dt className="text-xs text-zinc-400">{t("Still due")}</dt>
          <dd
            className={
              "font-semibold tabular-nums " +
              (figures.left > 0 ? "text-rose-600" : "text-zinc-400")
            }
          >
            {shown(figures.left)}
          </dd>
        </div>
      </dl>
      {g?.platform && (
        <p className="mt-2 text-xs text-zinc-500">
          {g.platform.amount === null
            ? t("The guest paid the stay to {channel}.", { channel: g.platform.channel || t("The OTA") })
            : t("The guest paid {amount} to {channel}.", { amount: shown(g.platform.amount), channel: g.platform.channel || t("The OTA") })}
          {g.left > 0 && ` ${t("What is still due is paid at the hotel.")}`}
        </p>
      )}
      {/* what the desk charges is not what the guest pays: apart, with its name */}
      {g?.card && (
        <p className="mt-2 text-sm font-medium text-amber-800" data-testid="card-to-charge">
          {g.card.declined
            ? t("To claim from {channel}: {amount}", { channel: g.card.channel || t("The OTA"), amount: shown(g.card.amount) })
            : t("To charge to {channel}'s card: {amount}", { channel: g.card.channel || t("The OTA"), amount: shown(g.card.amount) })}
        </p>
      )}
      {Number(g?.advance ?? 0) > 0 && (
        <p className="mt-2 text-xs text-zinc-500">{t("To secure the booking, {amount} is still to be paid.", { amount: shown(g?.advance ?? 0) })}</p>
      )}
      {/* what the group's main room or a company pays of this stay is not this guest's: said apart, as on the page (68N-12) */}
      {covered > 0 && coveredBy && (
        <p className="mt-2 text-xs text-zinc-500">
          {coveredBy.company
            ? t("On credit to {company}: {amount}", { company: coveredBy.company, amount: shown(covered) })
            : coveredBy.reservation
              ? t("Paid by the group's main booking {reservation}: {amount}", { reservation: coveredBy.reservation, amount: shown(covered) })
              : t("On the group's bill: {amount}", { amount: shown(covered) })}
        </p>
      )}
      {!props.figuresOnly && <p className="mt-2 text-xs text-zinc-400">
        {deposit.outside
          ? [(deposit.outside.written || Number(deposit.outside.amount) > 0) &&
              // its amount, as written on it, and apart what it settles beyond that, as the booking's page (68N)
              t("Paid in {by}: {amount}.", { by: deposit.outside.by ?? "", amount: deposit.outside.written || shown(deposit.outside.amount) }),
            Number(deposit.outside.beyond?.amount ?? 0) > 0 && (deposit.outside.beyond?.card
              ? t("As it is the virtual card, it also covers {amount}: what the platform sold, with the guest's tax.", { amount: shown(deposit.outside.beyond?.amount ?? 0) })
              : t("It also covers {amount}: a Caja Mayor movement settles the whole stay.", { amount: shown(deposit.outside.beyond?.amount ?? 0) })),
            // what is left in Caja beyond what the stay owes, as the check-out says it (68J-K)
            deposit.outside.over && t("{amount} more than this stay costs was paid in {by}. It is not given back automatically.",
              { amount: shown(deposit.outside.over.amount), by: deposit.outside.over.by ?? deposit.outside.by ?? "" }),
            ].filter(Boolean).join(" ")
          : t("Carried to the guest folio - at check-in it counts against the bill.")}
      </p>}

      {canSeeLinks && !props.figuresOnly && (
        <PaymentLinks
          reservation={props.reservation}
          refreshKey={linksKey}
          onRows={setLinks}
          onDeposit={props.onChanged}
          onAnnulled={(id) => setLink((l) => (l?.link_id === id ? null : l))}
          onSent={() => props.onChanged(deposit)}
        />
      )}

      {((!mode && (canTake || receipt)) || props.actions) && (
        <div className="mt-3 flex flex-wrap gap-2">
          {!mode && canTake && (
            <>
              <Button variant="outline" onClick={() => open("record")}>
                {t("Record payment")}
              </Button>
              {loc.integrations.payment_gateways.length > 0 && (
                <Button variant="outline" onClick={() => open("link")}>
                  <Link2 className="size-4" aria-hidden />
                  {t("Send payment link")}
                </Button>
              )}
            </>
          )}
          {!mode && receipt && (
            <PaymentReceiptButton reservation={props.reservation} paid={deposit.paid} due={deposit.due} />
          )}
          {/* they stay while a payment is being recorded: they are not this form's */}
          {props.actions}
        </div>
      )}

      {mode && (
        <div className="mt-3 space-y-3 rounded-lg bg-zinc-50 p-3">
          {!currency && <HomeMoneyNote />}
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-zinc-600">{t("Amount")}</span>
            <input
              type="number"
              min={0}
              step="0.01"
              inputMode="decimal"
              className={inputCls}
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
            />
          </label>

          {mode === "record" && (
            <>
              <div role="radiogroup" aria-label={t("Payment mode")} className="flex flex-wrap gap-2">
                {loc.payment_modes.map((m) => (
                  <button
                    key={m}
                    type="button"
                    role="radio"
                    aria-checked={payMode === m}
                    onClick={() => {
                      setPayMode(m)
                      // a card terminal charges the hotel's currency
                      if (currency && !FX_MODES.includes(m)) payIn("", m)
                    }}
                    className={
                      "rounded-lg border px-3 py-1.5 text-sm font-medium " +
                      (payMode === m
                        ? "border-brand-600 bg-brand-50 text-brand-800"
                        : "border-zinc-200 bg-white text-zinc-600")
                    }
                  >
                    {t(m)}
                  </button>
                ))}
              </div>
              {fxRates.length > 0 && FX_MODES.includes(payMode) && (
                <select
                  className={inputCls}
                  value={currency}
                  aria-label={t("Currency the guest pays in")}
                  title={t("Currency the guest pays in")}
                  onChange={(e) => payIn(e.target.value)}
                >
                  <option value="">{loc.currency}</option>
                  {fxRates.map((r) => <option key={r.currency}>{r.currency}</option>)}
                </select>
              )}
              {fxRate && Number(amount) > 0 && (
                <p className="text-xs text-zinc-500">
                  {t("About {cur}{amount} at {rate}", { cur: cur(), amount: fmtAmount(Number(amount) * fxRate), rate: fxRate })}
                </p>
              )}
              {isCard(payMode) && (
                <CardNetworkPicker network={card.network} last4={card.last4} onChange={(patch) => setCard((c) => ({ ...c, ...patch }))} />
              )}
              <VirtualCardCheck channel={props.virtualCard} mode={payMode} checked={toCard} onChange={setToCard} />
              {payMode !== "Cash" && (
                <input
                  className={inputCls}
                  placeholder={t("Card slip / transfer ref (optional)")}
                  value={reference}
                  onChange={(e) => setReference(e.target.value)}
                />
              )}
              <div className="flex gap-2">
                <Button disabled={busy || !(Number(amount) > 0) || !!cardProblem(payMode, card.network, card.last4)} onClick={() =>
                  !currency && asksWhose(props.virtualCard, payMode, toCard, Number(amount), cardDue, loc)
                    ? setAskWhose(true)
                    : void record()}>
                  {busy ? t("Saving…") : t("Record {amt}", {
                    amt: currency ? `${currency} ${fmtAmount(Number(amount) || 0)}` : fmt(Number(amount) || 0),
                  })}
                </Button>
                {askWhose && props.virtualCard && (
                  <VirtualCardAsk channel={props.virtualCard} busy={busy} onClose={() => setAskWhose(false)}
                    onAnswer={(c) => { setAskWhose(false); void record(c) }} />
                )}
                <Button variant="ghost" onClick={() => setMode(null)}>
                  {t("Cancel")}
                </Button>
              </div>
            </>
          )}

          {mode === "link" && !link && (
            <div className="flex flex-wrap gap-2">
              <Button className="whitespace-nowrap" disabled={busy || !(Number(amount) > 0)} onClick={sendLink}>
                {busy ? t("Creating…") : t("Create link for {amt}", { amt: fmt(Number(amount) || 0) })}
              </Button>
              <Button variant="ghost" onClick={() => setMode(null)}>
                {t("Cancel")}
              </Button>
            </div>
          )}

          {mode === "link" && link && (
            <div className="space-y-2">
              <p
                className="whitespace-pre-line break-all rounded-md border border-zinc-200 bg-white px-2.5 py-2 text-xs text-zinc-700"
                onCopy={() => sent(link.link_id)}
              >
                {translate(link.message)}
              </p>
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="outline"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(link.message)
                      setCopied(true)
                      setTimeout(() => setCopied(false), 1500)
                    } catch {
                      return // clipboard blocked - the text is selectable
                    }
                    await sent(link.link_id)
                  }}
                >
                  {copied ? <Check className="size-4" aria-hidden /> : <Copy className="size-4" aria-hidden />}
                  {copied ? t("Copied") : t("Copy message")}
                </Button>
                {waPhone && (
                  <a
                    className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
                    href={`https://wa.me/${waPhone}?text=${encodeURIComponent(link.message)}`}
                    target="_blank"
                    rel="noreferrer"
                    onClick={() => void sent(link.link_id)}
                  >
                    <MessageCircle className="size-4" aria-hidden />{translate("WhatsApp")}</a>
                )}
                <EmailPaymentLink key={link.link_id} linkId={link.link_id} reservation={props.reservation} onSent={onLinkSent} />
                {link.test_mode && (
                  <Button variant="ghost" disabled={busy} onClick={simulate}>
                    {t("Simulate payment (test mode)")}
                  </Button>
                )}
                <Button
                  variant="ghost"
                  aria-label={t("Close")}
                  title={t("Close")}
                  onClick={() => {
                    setLink(null)
                    setMode(null)
                  }}
                >
                  <X className="size-4" aria-hidden />
                </Button>
              </div>
              <p className="text-xs text-zinc-400">
                {t("When the guest pays, the deposit posts here automatically.")}
              </p>
            </div>
          )}
        </div>
      )}

      {error && (
        <div ref={told} className="mt-3 scroll-my-20 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
          {translate(error)}
        </div>
      )}
    </div>
  )
}


/*  "Send by email" for a payment link just created (HR-419), next to "Copy
    message" and "WhatsApp" - here and on the folio. The server mails the guest
    on the booking the link as its record holds it (kamra.api.email_payment_link:
    never a URL or an amount from here). Enabled only when the guest has an
    email (kamra.api.payment_link_recipient), with the reason in view when not;
    once sent it says where, and the same link is not sent again (a new link
    remounts it: key={link_id}). Rendered inside a wrapping button row: its
    note takes a line of its own at the end of the row. */
export function EmailPaymentLink(props: { linkId: string; reservation?: string; folio?: string; onSent?: () => void }) {
  const { t } = useT()
  const [to, setTo] = useState<string | null | undefined>(undefined)
  const [sentTo, setSentTo] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const sending = useRef(false)
  const target = props.folio ? { folio: props.folio } : { reservation: props.reservation }

  useEffect(() => {
    let live = true
    call<{ email: string | null }>("kamra.api.payment_link_recipient", target).then(
      (r) => live && setTo(r.email || null),
      (e) => {
        if (!live) return
        setTo(null)
        setError(serverError(e))
      },
    )
    return () => {
      live = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.linkId, props.reservation, props.folio])

  async function send() {
    if (sending.current || sentTo) return // a second click never sends it twice
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      const r = await call<{ sent_to: string }>("kamra.api.email_payment_link", {
        link_id: props.linkId,
        ...target,
      })
      setSentTo(r.sent_to)
      props.onSent?.()
    } catch (e) {
      sending.current = false
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const noEmail = to === null && !error
  const note = sentTo
    ? t("Sent to {email}", { email: sentTo })
    : noEmail
      ? t("The guest has no email: add one to their profile to send the link by email.")
      : null
  return (
    <>
      <Button
        variant="outline"
        data-testid="email-payment-link"
        disabled={busy || !to || !!sentTo}
        title={noEmail ? (note ?? undefined) : to ? t("Send to {email}", { email: to }) : undefined}
        onClick={send}
      >
        {sentTo ? <Check className="size-4" aria-hidden /> : <Mail className="size-4" aria-hidden />}
        {busy ? t("Sending…") : sentTo ? t("Sent") : t("Send by email")}
      </Button>
      {(note || error) && (
        <p
          role={error ? "alert" : "status"}
          className={
            "order-last basis-full text-xs " + (error ? "text-rose-700" : sentTo ? "text-emerald-700" : "text-zinc-500")
          }
        >
          {error ? translate(error) : note}
        </p>
      )}
    </>
  )
}
