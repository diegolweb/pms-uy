import { useEffect, useState } from "react"
import { ArrowLeft, Printer } from "lucide-react"
import { Link, useParams } from "react-router-dom"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { Button } from "../components/ui/button"
import { fmtAmount, withCur } from "../lib/money"
import { useT, useTIn } from "../lib/i18n"
import { listStamp } from "../lib/localDates"

/** The printable allowance voucher: the digital form of the paper slip,
 * numbered, with the manager who signed it off with their PIN, in the language
 * of the guest who signs it; the buttons, in the desk's. Data from
 * kamra.api.allowance_voucher; React escapes every value. */

interface Voucher {
  /** the booking's language, else the hotel's */
  language: string
  property: { property_name: string; address: string; phone: string | null }
  serial: string
  posted_on: string
  folio: string
  bill_to_name: string | null
  reservation: string | null
  guest_name: string | null
  room: string | null
  amount: number
  gst_rate: number
  tax: number
  total: number
  reason_code: string | null
  reason: string
  requested_by: string
  requested_by_name: string
  requested_on: string
  channel: string | null
  approved_by: string | null
  approved_by_name: string | null
  approved_by_role: string | null
  /** job title from Staff & access, else the role */
  approved_by_title: string | null
  approved_with_pin: boolean
  approved_on: string
}

const money = (n: number) =>
  withCur(fmtAmount(n || 0))

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex justify-between gap-4 py-1">
      <span className="text-zinc-500">{label}</span>
      <span className="text-right">{children}</span>
    </div>
  )
}

export default function AllowanceVoucher() {
  const { t } = useT()
  const { name } = useParams()
  const [v, setV] = useState<Voucher | null>(null)
  const { t: g, lang, ready } = useTIn(v?.language)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (name)
      call<Voucher>("kamra.api.allowance_voucher", { allowance_request: name })
        .then(setV)
        .catch((e) => setError(serverError(e)))
  }, [name])

  if (error) return <p className="py-10 text-center text-sm text-rose-600">{error}</p>
  if (!v || !ready) return <p className="py-10 text-center text-zinc-400">{t("Loading…")}</p>

  return (
    <div className="mx-auto max-w-2xl">
      <div className="mb-4 flex items-center justify-between print:hidden">
        <Link to="/allowances" className="inline-flex items-center gap-1 text-sm text-zinc-500 hover:text-zinc-800">
          <ArrowLeft className="size-4" aria-hidden />{t("Allowances")}
        </Link>
        <Button onClick={() => window.print()}>
          <Printer className="size-4" aria-hidden />{t("Print voucher")}
        </Button>
      </div>

      <div lang={lang} className="rounded-xl border border-zinc-200 bg-white p-8 text-sm print:border-0">
        <div className="mb-5 flex items-start justify-between border-b border-zinc-300 pb-4">
          <div>
            <h1 className="text-lg font-bold">{v.property.property_name}</h1>
            <p className="text-xs text-zinc-500">{v.property.address}</p>
            {v.property.phone && <p className="text-xs text-zinc-500">{v.property.phone}</p>}
          </div>
          <div className="text-right">
            <p className="text-sm font-semibold">{g("ALLOWANCE VOUCHER")}</p>
            <p className="font-mono text-lg font-bold text-brand-700">{v.serial}</p>
            <p className="text-xs text-zinc-500">{listStamp(v.posted_on, lang)}</p>
          </div>
        </div>

        <Row label={g("Guest")}>{v.bill_to_name || v.guest_name || "-"}</Row>
        <Row label={g("Room")}>{v.room || "-"}</Row>
        <Row label={g("Folio")}>{v.folio}</Row>
        {v.reservation && <Row label={g("Reservation")}>{v.reservation}</Row>}

        <div className="my-4 rounded-lg bg-zinc-50 px-4 py-3">
          <Row label={g("Allowance")}>{money(v.amount)}</Row>
          <Row label={g("Tax reversed ({rate}%)", { rate: String(v.gst_rate) })}>{money(v.tax)}</Row>
          <div className="mt-1 border-t border-zinc-200 pt-1 font-medium">
            <Row label={g("Taken off the bill")}>{money(v.total)}</Row>
          </div>
        </div>

        {v.reason_code && <Row label={g("Reason code")}>{v.reason_code}</Row>}
        <Row label={g("Reason")}>{v.reason}</Row>
        <Row label={g("Requested by")}>
          {v.requested_by_name}{" "}
          <span className="text-zinc-500">({listStamp(v.requested_on, lang)}{v.channel && v.channel !== "Desk" ? `, ${v.channel}` : ""})</span>
        </Row>
        <Row label={g("Approved by")}>
          {v.approved_by ? (
            <>
              {v.approved_by_name}
              {v.approved_by_title && <span className="text-zinc-500">, {g(v.approved_by_title)}</span>}
              <span className="block text-xs text-zinc-500">
                {v.approved_with_pin ? g("Approved with PIN") : g("Approved")}, {listStamp(v.approved_on, lang)}
              </span>
            </>
          ) : (
            <span className="text-zinc-500">{g("No approval needed at this property")}</span>
          )}
        </Row>

        <div className="mt-12 grid grid-cols-2 gap-10 text-xs text-zinc-500">
          <div className="border-t border-zinc-400 pt-1">
            {g("Approved by")}{v.approved_by_name ? `: ${v.approved_by_name}` : ""}
          </div>
          <div className="border-t border-zinc-400 pt-1">{g("Guest or requester")}</div>
        </div>
      </div>
    </div>
  )
}
