import { useEffect, useRef, useState } from "react"
import { Button } from "./ui/button"
import { call } from "../lib/api"
import { cur, fmtAmount, moneyDigits, withCur } from "../lib/money"
import { HomeMoneyNote } from "./ShownMoney"
import { maxPriceDigits, parsePrice } from "../lib/nightPrices"
import { serverError } from "../lib/resource"
import { t as translate, useT } from "../lib/i18n"
import { cn } from "../lib/utils"

/** The booking's whole total, as stay_rates tells the page about it. */
export interface StayTotalState {
  editable: boolean
  why_not: string | null
  current_amount: number
}

interface TotalPreview {
  current_amount: number
  new_amount: number
  difference: number
  needs_confirmation: boolean
  paid: number
  new_balance: number
  /** the live invoice, as text, when the new total leaves the stay under it (73C) */
  invoiced?: string | null
  tax_amount: number
  /** the open payment links the save annuls */
  links: { link_id: string; amount: number; currency: string }[]
  residence: { declared: string | null; basis: string; home_country: string } | null
  /** nothing declared yet: the total it becomes with a document from here */
  total_if_home: number | null
  /** the platform that sold the booking */
  channel: string | null
}

const money = (n: number) => withCur(fmtAmount(n))
const signed = (n: number) => `${n > 0 ? "+" : n < 0 ? "−" : ""}${money(Math.abs(n))}`

/** The open "Change the total price" box of a booking that has not checked in:
 *  what the guest will pay for the stay, tax included. The server splits it
 *  over the nights, so the preview is what the save will leave: the total, what
 *  is still to pay, the tax inside and the payment links it annuls. */
export default function StayTotal({
  reservation,
  total,
  onClose,
  onSaved,
}: {
  reservation: string
  total: StayTotalState
  onClose: () => void
  onSaved: () => void | Promise<void>
}) {
  const { t } = useT()
  const [text, setText] = useState("")
  const [reason, setReason] = useState("")
  // the server's answer for `amount`, tagged with the amount it was asked for
  const [preview, setPreview] = useState<(TotalPreview & { key: number }) | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [recheck, setRecheck] = useState(0)
  const [busy, setBusy] = useState(false)
  const input = useRef<HTMLInputElement>(null)

  // a comma is a decimal point too: both are typed at the desk
  const amount = parsePrice(text.replace(",", "."), maxPriceDigits(moneyDigits()))
  const bad = text.trim() !== "" && amount === null

  useEffect(() => input.current?.focus(), [])
  useEffect(() => {
    setPreviewError(null)
    if (amount === null) {
      setPreview(null)
      return
    }
    let live = true
    const timer = setTimeout(() => {
      call<TotalPreview>("kamra.api.stay_total_preview", { reservation, total: amount })
        .then((p) => live && setPreview({ ...p, key: amount }))
        .catch((e) => {
          if (!live) return
          setPreview(null)
          setPreviewError(serverError(e))
        })
    }, 350)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [amount, reservation, recheck])
  // a save that was refused is explained until the desk changes the figure
  useEffect(() => setSaveError(null), [amount])

  const fresh = preview !== null && preview.key === amount
  const problem = saveError ?? previewError

  async function save() {
    if (!preview || preview.key !== amount) return
    setBusy(true)
    setSaveError(null)
    try {
      await call("kamra.api.set_stay_total", {
        reservation,
        total: amount,
        // the total the desk saw: refused if the booking has another by now
        seen_total: preview.current_amount,
        reason: reason.trim() || undefined,
      })
      await onSaved()
    } catch (e) {
      setSaveError(serverError(e))
      setPreview(null)
      setRecheck((n) => n + 1) // the desk looks at it again before saving
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-3 space-y-3 rounded-xl border border-zinc-200 p-4" data-stay-total>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h3 className="text-sm font-semibold text-zinc-800">{t("Change the total price")}</h3>
        <p className="text-sm text-zinc-500 tabular-nums">
          {t("Total now: {amount}", { amount: money(preview?.current_amount ?? total.current_amount) })}
        </p>
      </div>
      <HomeMoneyNote />

      <label className="block text-sm">
        <span className="text-zinc-600">{t("New total, tax included")}</span>
        <span className="mt-1 flex items-center gap-1">
          <span className="text-zinc-500">{cur()}</span>
          <input
            ref={input}
            inputMode="decimal"
            autoComplete="off"
            disabled={busy}
            aria-invalid={bad}
            className={cn(
              "w-32 rounded-md border px-2 py-1 text-right font-medium tabular-nums",
              bad ? "border-rose-400" : "border-zinc-300",
            )}
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
        </span>
      </label>
      <label className="block text-sm">
        <span className="text-zinc-600">{t("Reason (optional)")}</span>
        <input
          maxLength={140}
          disabled={busy}
          className="mt-1 w-full rounded-md border border-zinc-300 px-2 py-1"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
      </label>

      {problem && (
        <p role="alert" className="text-sm text-rose-700">
          {translate(problem)}
        </p>
      )}

      {amount !== null && !previewError && (
        <div className="space-y-0.5 rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-900" aria-live="polite">
          {fresh && preview ? (
            <>
              <p className="font-medium">
                {t("New total {to}, was {from}, {diff}", {
                  to: money(preview.new_amount),
                  from: money(preview.current_amount),
                  diff: signed(preview.difference),
                })}
              </p>
              <p>
                {preview.new_balance < 0 // as the night prices' box says it
                  ? t("Paid so far {paid}. The guest is {credit} in credit after this change.", {
                      paid: money(preview.paid),
                      credit: money(-preview.new_balance),
                    })
                  : t("Paid so far {paid}. Still to pay after this change: {balance}.", {
                      paid: money(preview.paid),
                      balance: money(preview.new_balance),
                    })}
              </p>
              <p>
                {preview.total_if_home !== null
                  ? t(
                      "ID document not indicated: if it is from {country}, tax is added and the total becomes {amount}. Indicate it first to set the final price.",
                      { country: preview.residence?.home_country ?? "", amount: money(preview.total_if_home) },
                    )
                  : preview.tax_amount > 0
                    ? t("The total includes {amount} of tax.", { amount: money(preview.tax_amount) })
                    : t("No tax on this total.")}
              </p>
              {preview.invoiced && <p>{t("The invoice is for {amount} and will no longer match the total. The Manager makes the credit note.", { amount: preview.invoiced })}</p>}
              {preview.needs_confirmation &&
                preview.links.map((l) => (
                  <p key={l.link_id}>{t("The link of {amount} will be annulled.", { amount: money(l.amount) })}</p>
                ))}
              {preview.channel && (
                <p>{t("The price on {channel} does not change, only the one here.", { channel: preview.channel })}</p>
              )}
            </>
          ) : (
            <p>{t("Checking the new total…")}</p>
          )}
        </div>
      )}

      <div className="flex flex-wrap gap-2">
        <Button disabled={busy || !fresh || !preview?.needs_confirmation} onClick={() => void save()} data-stay-total-save>
          {busy
            ? t("Saving…")
            : amount !== null
              ? t("Save new total {amount}", { amount: money(amount) })
              : t("Save")}
        </Button>
        <Button variant="outline" disabled={busy} onClick={onClose}>
          {t("Cancel")}
        </Button>
      </div>
    </div>
  )
}
