/** A card payment on a stay the platform's virtual card pays (HR-461g): the desk says whether it was
 *  charged to that card. Marked with the card's key (channel_payments.VIRTUAL_CARD_KEY), check-out
 *  counts it as the card's; without it, as the guest's own. */
import { useState } from "react"
import { CreditCard, X } from "lucide-react"
import { useLocale, type Locale } from "../lib/money"
import { useT } from "../lib/i18n"
import { cn } from "../lib/utils"
import { isCard } from "../lib/cardNetwork"
import { useEscapeLayer } from "../lib/escapeLayer"
import { answerCardPayment, serverError, type CardAsk } from "../lib/api"
import { answerMovementCard } from "../lib/caja"
import { Button } from "./ui/button"

export const VIRTUAL_CARD_KEY = "virtual-card:"

/** A way to pay that is a card (localization.card_payment_modes): the virtual card is charged by one. */
export const isCardMode = (mode: string, loc: Locale) => isCard(mode) || (loc.card_payment_modes ?? []).includes(mode)

/** The way to pay a virtual card's charge opens with, as check-out proposes it: the card the country
 *  pack names for it, else the property's first card. */
export const virtualCardMode = (loc: Locale) =>
  loc.payment_modes.find((m) => m === loc.virtual_card_payment_mode) ?? loc.payment_modes.find((m) => isCardMode(m, loc))

/** The idempotency key to send: the card's mark in front when the payment is the virtual card's. */
export const paymentKeyFor = (key: string, card: boolean) => (card ? VIRTUAL_CARD_KEY + key : key)

/** Whether a payment by `mode` is the virtual card's: a card mode on such a stay, with the box ticked. */
export function useVirtualCard(channel: string | null | undefined, mode: string, checked: boolean): boolean {
  const loc = useLocale()
  return !!channel && checked && isCardMode(mode, loc)
}

export default function VirtualCardCheck({ channel, mode, checked, onChange, className }: {
  channel: string | null | undefined
  mode: string
  checked: boolean
  onChange: (checked: boolean) => void
  className?: string
}) {
  const { t } = useT()
  const loc = useLocale()
  if (!channel || !isCardMode(mode, loc)) return null
  return (
    <label className={cn("flex min-h-11 items-center gap-2 text-sm text-zinc-600", className)}>
      <input
        type="checkbox"
        className="size-5 accent-brand-600"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
      />
      {t("Charged to {channel}'s virtual card", { channel })}
    </label>
  )
}

/** Whether a payment about to be recorded is asked whose card it was first (D-HR-169): one by a card,
 *  its box not ticked, of just what is left to charge to the platform's virtual card (`due`). */
export function asksWhose(channel: string | null | undefined, mode: string, checked: boolean, amount: number,
  due: number | null | undefined, loc: Locale): boolean {
  return !!channel && !checked && isCardMode(mode, loc) && (due ?? 0) > 0.005 && Math.abs(amount - (due ?? 0)) < 0.005
}

/** Before a card payment of just what the virtual card brings is recorded unticked (asksWhose): was it
 *  that card? No way round it: closing it records nothing. `onAnswer(true)`, record it as the card's. */
export function VirtualCardAsk({ channel, busy, onAnswer, onClose }: {
  channel: string
  busy?: boolean
  onAnswer: (card: boolean) => void
  onClose: () => void
}) {
  const { t } = useT()
  useEscapeLayer(() => { if (!busy) onClose() })
  return (
    <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center" role="alertdialog" aria-modal="true"
      aria-label={t("Is it {channel}'s virtual card?", { channel })} data-testid="virtual-card-ask">
      <div className="absolute inset-0 bg-black/40" onClick={busy ? undefined : onClose} aria-hidden />
      <div className="relative w-full max-w-md rounded-t-2xl bg-white shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4">
          <h2 className="text-lg font-semibold text-zinc-900">{t("Is it {channel}'s virtual card?", { channel })}</h2>
          <Button variant="ghost" disabled={busy} onClick={onClose} aria-label={t("Close")}>
            <X className="size-5" />
          </Button>
        </header>
        <footer className="flex flex-col-reverse gap-2 px-5 py-4 sm:flex-row sm:justify-end">
          <Button variant="outline" className="min-h-11 justify-center" disabled={busy} onClick={() => onAnswer(false)}>
            {t("No, it is the guest's card")}
          </Button>
          <Button className="min-h-11 justify-center" disabled={busy} onClick={() => onAnswer(true)}>{t("Yes")}</Button>
        </footer>
      </div>
    </div>
  )
}

/** On a booking's page, instead of asking for the virtual card again: each card payment taken
 *  without its mark, asked whose it was (channel_payments.card_asks). The answer is kept on it. */
export function CardAsks({ asks, channel, money, day, onAnswered }: {
  asks: CardAsk[]
  channel: string
  money: (n: number) => string
  day: (iso: string | null) => string
  onAnswered: () => void
}) {
  const { t } = useT()
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const answer = async (a: CardAsk, card: boolean) => {
    setBusy(a.payment)
    setError(null)
    try {
      await (a.movement ? answerMovementCard(a.movement, card) : answerCardPayment(a.payment, card))
      onAnswered()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(null)
    }
  }
  return (
    <div className="mt-3 space-y-2" data-testid="card-asks">
      {asks.map((a) => (
        <div key={a.payment} className="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-amber-900">
          <CreditCard className="mt-0.5 size-4 shrink-0" aria-hidden />
          <div className="min-w-0">
            <p className="text-sm font-semibold">
              {t("Was the {amount} payment of {date} {channel}'s virtual card?", { amount: a.text ?? money(a.amount ?? 0), date: day(a.date), channel })}
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button className="min-h-11" disabled={!!busy} onClick={() => void answer(a, true)}>{t("Yes")}</Button>
              <Button variant="outline" className="min-h-11" disabled={!!busy} onClick={() => void answer(a, false)}>
                {t("No, it was the guest's card")}
              </Button>
            </div>
          </div>
        </div>
      ))}
      {error && <p role="alert" className="text-sm text-rose-700">{error}</p>}
    </div>
  )
}
