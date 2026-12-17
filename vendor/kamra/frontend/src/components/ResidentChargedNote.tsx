/** What a movement says in "Uruguayan resident" against what its stay was
 *  charged (`resident_charged`, the server's; null when there is nothing to
 *  say), and both amounts when the movement's is not the booking's total. It
 *  only warns: whoever makes the invoice decides. */
import type { ReferenceAmounts, Resident } from "../lib/caja"
import { useT } from "../lib/i18n"
import { fmtAmount } from "../lib/money"

export default function ResidentChargedNote({ chosen, charged, amount, currency, booking }: {
  chosen: Resident | "" | null
  charged?: Resident | null
  /** the movement's own */
  amount: string | null
  currency: string
  booking?: ReferenceAmounts | null
}) {
  const { t } = useT()
  if (!chosen || !charged || chosen === charged) return null
  const differs = amount !== null && booking?.currency === currency && Math.abs(Number(amount) - Number(booking.total)) >= 0.005
  const money = (v: string) => `${currency} ${fmtAmount(v, currency)}`
  return (
    <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
      {charged === "Sí"
        ? t("This stay was charged a resident's VAT. With \"No\", the invoice goes out without that VAT.")
        : t("This stay was charged no VAT (foreign document with its photo). With \"Yes\", the invoice goes out with VAT.")}
      {differs && " " + t("The movement is for {amount} and the booking total is {total}.", {
        amount: money(amount), total: money(booking.total),
      })}
    </p>
  )
}
