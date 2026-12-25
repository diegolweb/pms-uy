/** What the invoice about to go out says in VAT against what the stay's nights
 *  were charged (`vat_differs`, the server's preview; null when they agree): in
 *  any state of the booking, before arrival too, and whatever made them differ
 *  (the "Uruguayan resident" answer, a company's RUT added or taken out). It
 *  only warns: whoever makes the invoice decides. With the movement's amount
 *  and the booking's total when they are not the same. */
import type { InvoicePreview, ReferenceAmounts } from "../lib/caja"
import { useT } from "../lib/i18n"
import { fmtAmount } from "../lib/money"

export default function InvoiceVatNote({ differs, amount, currency, booking }: {
  differs?: InvoicePreview["vat_differs"]
  /** the movement's own */
  amount: string | null
  currency: string
  booking?: ReferenceAmounts | null
}) {
  const { t } = useT()
  if (!differs) return null
  const money = (v: string, cur: string) => `${cur} ${fmtAmount(v, cur)}`
  const other = amount !== null && booking?.currency === currency && Math.abs(Number(amount) - Number(booking.total)) >= 0.005
  return (
    <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
      {differs.charged
        ? t("The stay was charged VAT ({vat}) and this invoice goes out without VAT.", {
          vat: money(differs.vat, differs.currency),
        })
        : t("The stay was charged no VAT and this invoice goes out with VAT.")}
      {other && " " + t("The movement is for {amount} and the booking total is {total}.", {
        amount: money(amount, currency), total: money(booking.total, currency),
      })}
    </p>
  )
}
