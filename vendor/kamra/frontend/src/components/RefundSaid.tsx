import { RotateCcw } from "lucide-react"
import type { ReactNode } from "react"
import type { PlatformCollection } from "../lib/api"
import { t as translate, useUILanguage } from "../lib/i18n"

/* What goes back to the guest, in one wording: the booking's page and the check-in say the same of the same money
   (channel_payments.collection). */

type Money = (amount: number) => string

/** Of money to refund now: how much and to whom, the guest or the platform's virtual card. */
export function refundTitle(c: PlatformCollection, money: Money): ReactNode {
  const channel = c.channel || translate("The OTA")
  if (c.refund_parts?.card)
    return (
      <>
        {translate("To refund")}: {translate("{amount} to {channel}'s card", { amount: money(c.refund_parts.card), channel })} ·{" "}
        <span className="whitespace-nowrap">{translate("{amount} to the guest", { amount: money(c.refund_parts.guest) })}</span>
      </>
    )
  return c.collector === "Virtual card" && !c.refund_parts
    ? translate("To refund: {amount} to {channel}", { amount: money(c.refund), channel })
    : translate("To refund: {amount} to the guest", { amount: money(c.refund) })
}

/** And why, and how, of a stay not cancelled. */
export const refundLine = () =>
  translate("The stay costs less than was charged. Refund it from the folio, by the same means it was charged.")

/** Of money that waits for the platform's virtual card: first the card, then what goes back. */
export const afterCardLine = (c: PlatformCollection, money: Money) =>
  translate("Charge {card} to it; then {amount} goes back to the guest.",
    { card: money(c.due), amount: money(c.guest_refund ?? 0) })

/** Of what is left where the desk took it outside Kamra's bills, beyond what the stay costs. */
export const leftThereLine = (over: { amount: number; by?: string | null }, money: Money) =>
  translate("{amount} more than this stay costs was paid in {by}. It is not given back automatically.",
    { amount: money(over.amount), by: over.by ?? "" })

/** The check-in's notice of it, under what the guest paid and still owes; nothing when nothing goes back. */
export function RefundSaid({ c, left, money }: {
  c?: PlatformCollection | null
  /** what is left in Caja Mayor beyond what the stay costs (its money's `outside.over`) */
  left?: { amount: number; by?: string | null } | null
  money: Money
}) {
  useUILanguage()
  const back = c?.outside_back
  const said: { title?: ReactNode; line?: string }[] = []
  if (c?.state === "refund_due" && c.refund > 0) said.push({ title: refundTitle(c, money), line: refundLine() })
  else if (c?.state === "to_collect" && c.collector === "Virtual card" && (c.guest_refund ?? 0) > (back?.amount ?? 0))
    said.push({ title: afterCardLine(c, money) })
  if (back)
    said.push({
      title: translate("To give back to the guest: {amount}", { amount: back.text }),
      line: translate("Paid in {by}. The virtual card is charged already: it is not given back automatically.", { by: back.by ?? "" }),
    })
  if (left && left.amount > 0) said.push({ title: leftThereLine(left, money) })
  if (!said.length) return null
  return (
    <div className="flex items-start gap-2.5 rounded-lg border border-sky-200 bg-sky-50 px-3 py-2.5 text-sky-900" data-testid="goes-back">
      <RotateCcw className="mt-0.5 size-4 shrink-0" aria-hidden />
      <div className="space-y-1.5">
        {said.map((x, i) => (
          <div key={i}>
            <p className="text-sm font-semibold">{x.title}</p>
            {x.line && <p className="mt-0.5 text-xs text-sky-800">{x.line}</p>}
          </div>
        ))}
      </div>
    </div>
  )
}
