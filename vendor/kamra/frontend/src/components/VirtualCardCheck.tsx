/** A card payment on a stay the platform's virtual card pays (HR-461g): the desk says whether it was
 *  charged to that card. Marked with the card's key (channel_payments.VIRTUAL_CARD_KEY), check-out
 *  counts it as the card's; without it, as the guest's own. */
import { useLocale, type Locale } from "../lib/money"
import { useT } from "../lib/i18n"
import { cn } from "../lib/utils"
import { isCard } from "../lib/cardNetwork"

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
