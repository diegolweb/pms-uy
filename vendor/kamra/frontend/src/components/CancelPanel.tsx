import { useEffect, useState, type ReactNode } from "react"
import { Link } from "react-router-dom"
import { call } from "../lib/api"
import { bareFeeText } from "../lib/feeText"
import { serverError } from "../lib/resource"
import type { Row } from "../lib/resource"
import { Button } from "./ui/button"
import { useShownMoney } from "./ShownMoney"
import { useT, t as translate } from "../lib/i18n"


/** Cancel a stay the right way: see what it costs, say why, get a
 * cancellation number the guest can keep. Lives in the reservation
 * drawer - the status field itself refuses direct flips to Cancelled. */

const REASONS = [
  "Guest request",
  "Change of plans",
  "Duplicate booking",
  "Payment failed",
  "Weather / travel disruption",
  "Booked elsewhere",
  "Other",
]

interface Preview {
  days_before_arrival: number
  free_cancel_days: number
  /** its dates were non-refundable when it was sold */
  non_refundable?: boolean
  /** sold on the website's non-refundable rate (its Rate Plan), not on non-refundable dates */
  non_refundable_rate?: boolean
  inside_window: boolean
  fee_basis: string
  estimated_fee: number
  /** still waiting for its payment: cancelling is free */
  unsecured?: boolean
  /** the user may waive the fee (the hotel's manager: authz.can_waive_fee) */
  can_waive?: boolean
}

// Not yet paid or confirmed, or on the waitlist: they cancel too, with no fee (api.CANCELS_FREE)
export const CANCELLABLE = ["Confirmed", "Pending Payment", "Held", "Waitlist"]

/** `status` is the open reservation's own: the row may be just a name (?open=) or an old list. */
/** `beside`: the sibling action shown next to "Cancel this stay…" while the
 * panel is closed - "Delete reservation", where the booking may be deleted. */
export default function CancelPanel({ row, status, reload, beside }: {
  row: Row; status: string; reload: () => void; beside?: ReactNode
}) {
  const { t, tn } = useT()
  const money = useShownMoney()
  const [open, setOpen] = useState(false)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [reason, setReason] = useState(REASONS[0])
  const [note, setNote] = useState("")
  const [waive, setWaive] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState<{ cancellation_number: string; fee: number } | null>(null)

  useEffect(() => {
    if (open && !preview)
      call<Preview>("kamra.api.cancellation_preview", {
        reservation: row.name,
      })
        .then(setPreview)
        .catch((e) => setError(serverError(e)))
  }, [open, preview, row.name])

  if (!CANCELLABLE.includes(status) && !done) return null

  if (done)
    return (
      <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
        <p className="font-semibold">
          {t("Cancelled - {n}", { n: done.cancellation_number })}
        </p>
        <p className="mt-0.5">
          {done.fee > 0
            ? t("Cancellation fee {amount} posted to the folio.", {
                amount: money(done.fee),
              })
            : t("No fee applied.")}{" "}
          {t("Give the guest the cancellation number.")}
        </p>
        <Link
          to={`/cancelled/${encodeURIComponent(String(row.name))}`}
          className="mt-1.5 inline-block font-medium text-emerald-900 underline"
        >
          {t("Print / share the confirmation letter")}
        </Link>
      </div>
    )

  return (
    <div className="border-t border-zinc-200 pt-4">
      {!open ? (
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" onClick={() => setOpen(true)}>
            {t("Cancel this stay…")}
          </Button>
          {beside}
        </div>
      ) : (
        <div className="space-y-3">
          {preview && (
            <p className="rounded-lg bg-zinc-50 px-3 py-2 text-sm text-zinc-600">
              {tn(preview.days_before_arrival, "{n} day before arrival.", "{n} days before arrival.")}{" "}
              {preview.unsecured ? (
                t("It is not paid yet - cancelling is free.")
              ) : preview.non_refundable_rate ? (
                t("Non-refundable rate: the whole stay ({amount}) will be charged.", {
                  amount: money(preview.estimated_fee),
                })
              ) : preview.non_refundable ? (
                t("Sold as non-refundable - the whole stay ({amount}) will be charged.", {
                  amount: money(preview.estimated_fee),
                })
              ) : preview.inside_window && preview.fee_basis !== "None" ? (
                <>
                  {t("Inside the {days}-day window - the {basis} ({amount}) will be charged.", {
                    days: preview.free_cancel_days,
                    basis: bareFeeText(preview.fee_basis),
                    amount: money(preview.estimated_fee),
                  })}
                </>
              ) : (
                t("Outside the fee window - cancellation is free.")
              )}
            </p>
          )}
          <label className="block">
            <span className="mb-1 block text-sm font-medium text-zinc-600">
              {t("Reason")}
            </span>
            <select
              className="w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            >
              {REASONS.map((r) => (
                <option key={r} value={r}>{t(r)}</option>
              ))}
            </select>
          </label>
          <textarea
            className="w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
            placeholder={t("Anything worth remembering (optional)")}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          {preview?.can_waive && preview.inside_window && preview.fee_basis !== "None" && (
            <label className="flex items-center gap-2 text-sm text-zinc-600">
              <input
                type="checkbox"
                className="size-4 accent-brand-600"
                checked={waive}
                onChange={(e) => setWaive(e.target.checked)}
              />
              {t("Waive the fee (logged - manager's call)")}
            </label>
          )}
          <div className="flex items-center gap-2">
            <Button
              disabled={busy}
              onClick={async () => {
                setBusy(true)
                setError(null)
                try {
                  const out = await call<{
                    cancellation_number: string
                    fee: number
                  }>("kamra.api.cancel_reservation", {
                    reservation: row.name,
                    reason,
                    note: note || undefined,
                    waive_fee: waive ? 1 : 0,
                  })
                  setDone(out)
                  reload()
                } catch (e) {
                  setError(serverError(e))
                } finally {
                  setBusy(false)
                }
              }}
            >
              {busy ? t("Cancelling…") : t("Confirm cancellation")}
            </Button>
            <Button variant="ghost" onClick={() => setOpen(false)}>
              {t("Keep the booking")}
            </Button>
          </div>
          {error && <p className="text-xs text-rose-600">{translate(error)}</p>}
        </div>
      )}
    </div>
  )
}
