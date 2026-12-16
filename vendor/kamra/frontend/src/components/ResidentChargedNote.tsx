/** What a movement says in "Uruguayan resident" against what its stay was
 *  charged (`resident_charged`, the server's; null when there is nothing to
 *  say). It only warns: whoever makes the invoice decides. */
import type { Resident } from "../lib/caja"
import { useT } from "../lib/i18n"

export default function ResidentChargedNote({ chosen, charged }: { chosen: Resident | "" | null; charged?: Resident | null }) {
  const { t } = useT()
  if (!chosen || !charged || chosen === charged) return null
  return (
    <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900">
      {charged === "Sí"
        ? t("This stay was charged a resident's VAT. With \"No\", the invoice goes out without that VAT.")
        : t("This stay was charged no VAT (foreign document with its photo). With \"Yes\", the invoice goes out with VAT.")}
    </p>
  )
}
