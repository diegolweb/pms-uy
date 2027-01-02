import { useCallback, useEffect, useState } from "react"
import { ArrowLeft, Printer } from "lucide-react"
import { Link, useParams } from "react-router-dom"
import { call } from "../lib/api"
import { Button } from "../components/ui/button"
import { fmtAmount, withCur } from "../lib/money"
import { useT, useTIn } from "../lib/i18n"
import { listDate, listStamp } from "../lib/localDates"
import { reservationPath } from "../lib/routing"
import { useChangedHere } from "../lib/realtime"

/** Printable cancellation confirmation - the guest's proof, with the
 * cancellation number front and center. In the guest's language, as the mail
 * is; the buttons around it, in the desk's. */

interface Letter {
  /** the booking's language, else the hotel's */
  language: string
  property: {
    property_name: string
    logo_url: string | null
    address: string
    phone: string | null
    email: string | null
  }
  guest: { full_name: string; phone: string | null; email: string | null }
  reservation: {
    name: string
    room_type: string
    check_in_date: string
    check_out_date: string
    nights: number
    amount_after_tax: number
    cancellation_number: string
    cancellation_reason: string | null
    cancellation_fee: number
    cancelled_on: string
    /** null while a card payment is asked whose it was (`ask`) */
    advance_paid: number | null
    refund_due: number | null
  }
  /** a card payment of the booking is asked whose it was (D-HR-169): no figure until it is answered */
  ask?: boolean
}

const inr = (n: number) =>
  fmtAmount(n)

export default function CancellationLetter() {
  const { t } = useT()
  const { name } = useParams()
  const [d, setD] = useState<Letter | null>(null)
  const { t: translate, lang, ready } = useTIn(d?.language)

  const load = useCallback(() => {
    if (name)
      call<Letter>("kamra.api.cancellation_letter", { reservation: name }).then(
        setD,
      )
  }, [name])
  useEffect(load, [load])
  useChangedHere(load)

  if (!d || !ready) return <p className="py-10 text-center text-zinc-400">{t("Loading…")}</p>

  const r = d.reservation

  return (
    <div className="mx-auto max-w-2xl">
      <div className="mb-4 flex items-center justify-between print:hidden">
        <Link
          to="/reservations"
          className="inline-flex items-center gap-1 text-sm text-zinc-500 hover:text-zinc-800"
        >
          <ArrowLeft className="size-4" aria-hidden />{t(" Reservations")}</Link>
        <Button onClick={() => window.print()}>
          <Printer className="size-4" aria-hidden />{t(" Print letter")}</Button>
      </div>
      {d.ask && (
        <div role="status" className="mb-4 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800 print:hidden">
          <span>{t("Answer first, on the booking, whose card the payment was.")}</span>
          <Link to={reservationPath(r.name)} className="shrink-0 font-medium text-brand-700 hover:underline">
            {t("Open reservation")}
          </Link>
        </div>
      )}

      <div lang={lang} className="rounded-xl border border-zinc-200 bg-white p-8 print:border-0">
        <div className="mb-6 flex items-start justify-between border-b border-zinc-300 pb-4">
          <div>
            <h1 className="text-lg font-bold">{d.property.property_name}</h1>
            <p className="text-xs text-zinc-500">{d.property.address}</p>
            <p className="text-xs text-zinc-500">
              {d.property.phone}
              {d.property.email && <> · {d.property.email}</>}
            </p>
          </div>
          <div className="text-right">
            <p className="text-sm font-semibold">{translate("CANCELLATION CONFIRMATION")}</p>
            <p className="text-lg font-bold text-brand-700">
              {r.cancellation_number}
            </p>
            <p className="text-xs text-zinc-500">
              {listStamp(r.cancelled_on, lang)}
            </p>
          </div>
        </div>

        <p className="text-sm leading-relaxed">{translate("Dear ")}{d.guest.full_name},
          <br />
          <br />{translate("This confirms that your reservation")}{" "}
          <span className="font-medium">{r.name}</span> - {r.room_type},{" "}
          {listDate(r.check_in_date, lang)}{translate(" to ")}{listDate(r.check_out_date, lang)} ({r.nights === 1 ? translate("{n} night", { n: 1 }) : translate("{n} nights", { n: r.nights })}{translate(") - has been cancelled")}{r.cancellation_reason
            ? ` (${translate(r.cancellation_reason).toLowerCase()})`
            : ""}
          .
        </p>

        <div className="mt-5 space-y-1.5 rounded-lg bg-zinc-50 px-4 py-3 text-sm">
          <div className="flex justify-between">
            <span className="text-zinc-500">{translate("Stay value")}</span>
            <span>{withCur(inr(r.amount_after_tax))}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-zinc-500">{translate("Cancellation fee")}</span>
            <span>
              {r.cancellation_fee > 0 ? withCur(inr(r.cancellation_fee)) : translate("None")}
            </span>
          </div>
          {r.advance_paid != null && r.refund_due != null && r.advance_paid > 0 && (
            <>
              <div className="flex justify-between">
                <span className="text-zinc-500">{translate("Advance paid")}</span>
                <span>{withCur(inr(r.advance_paid))}</span>
              </div>
              <div className="flex justify-between border-t border-zinc-200 pt-1.5 font-medium">
                <span>{translate("Refund due")}</span>
                <span>{withCur(inr(r.refund_due))}</span>
              </div>
            </>
          )}
        </div>

        <p className="mt-5 text-sm leading-relaxed text-zinc-600">{translate("Please keep the cancellation number")}{" "}
          <span className="font-medium text-zinc-900">
            {r.cancellation_number}
          </span>{" "}{translate("for your records. We'd love to host you another time -")}{" "}
          {d.property.phone
            ? translate("call us on {v0} and we'll find you a room.", { v0: String(d.property.phone) })
            : translate("reach out any time and we'll find you a room.")}
        </p>

        <p className="mt-8 text-sm text-zinc-500">{translate("Warm regards,")}<br />
          <span className="font-medium text-zinc-900">
            {d.property.property_name}
          </span>
        </p>
      </div>
    </div>
  )
}
