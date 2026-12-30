/*  Change how many people a confirmed booking is for (kamra.party_change),
    from its page. The desk sees the total before and after, what is paid and
    what is left to pay, priced by the code the save runs, and the save carries
    the total it saw. Charging the price of the new party is the desk's choice (a
    box, ticked to begin with unless fewer people would pay more). A platform's booking keeps its total, and says so;
    what its guests cost beyond what was sold may be charged at the hotel, for the amount the desk leaves in the box. */

import { useEffect, useState } from "react"
import { X } from "lucide-react"
import { call } from "../lib/api"
import { useEscapeLayer, useTouched } from "../lib/escapeLayer"
import { cur, fmtAmount, moneyDigits, moneyLocale, taxLabel, withCur } from "../lib/money"
import { maxPriceDigits, parsePrice } from "../lib/nightPrices"
import { serverError } from "../lib/resource"
import { t as translate, useT } from "../lib/i18n"
import { CountInput } from "./CountInput"
import { HomeMoneyNote } from "./ShownMoney"
import { Button } from "./ui/button"

/** what a platform's guests cost beyond what it sold, chargeable at the hotel (before tax) */
interface Difference {
  /** on the folio, when the platform takes the booking's money; in the total, when the hotel does */
  how: "charge" | "total"
  /** null when a night has no price */
  suggested: number | null
  /** what is charged now, and the same with its tax */
  amount: number
  charged: number
  tax_rate: number
  now_price: number | null
  sold_price: number | null
  sold_type: string | null
  sold_guests: number | null
  /** left for the guest to pay without any of it */
  balance: number | null
  /** what the platform collects, and whether its virtual card pays it */
  platform_amount: number
  card: boolean
  /** why it cannot be changed here */
  stuck: string | null
}

interface PartyPreview {
  changes: boolean
  current_amount: number
  new_amount: number
  paid: number
  /** left to pay after the change; below zero, the guest is in credit */
  new_balance: number | null
  /** the same if the total stays as it is */
  kept_balance: number | null
  /** the live invoice, as text, when the new total leaves the stay under it (73C) */
  invoiced?: string | null
  /** why the total, or part of it, does not follow the party */
  kept: "collected" | "platform" | "whole" | "nights" | null
  /** the platform that sold the booking */
  channel: string | null
  extra?: Difference | null
}

const typed = (text: string) => {
  const n = parsePrice(text.replace(",", "."), maxPriceDigits(moneyDigits()))
  return n !== null && n > 0 ? n : null
}
// without the thousands mark, which the box would read as decimals
const asTyped = (n: number) => new Intl.NumberFormat(moneyLocale(), {
  useGrouping: false, minimumFractionDigits: moneyDigits(), maximumFractionDigits: moneyDigits(),
}).format(n)

const money = (n: number) => withCur(fmtAmount(n))

export default function PartyDialog(props: {
  reservation: string
  guestName: string
  /** the room's number, once it has one */
  room?: string | null
  roomType?: string | null
  nights: number
  adults: number
  childCount: number
  onClose: () => void
  onDone: () => void
}) {
  const { t, tn } = useT()
  const { reservation } = props
  const [adults, setAdults] = useState(props.adults)
  const [children, setChildren] = useState(props.childCount)
  // the server's answer, tagged with the party it was asked for
  const [preview, setPreview] = useState<(PartyPreview & { key: string }) | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  // the box as the desk left it; untouched, ticked when the party changes. On a booking
  // whose price was kept before, the same party may still take its price, and fewer people may
  // come to more than they pay: then it starts empty.
  // What the desk marked holds only where it marked it (`at`)
  const [ticked, setTicked] = useState<{ on: boolean; at: string } | null>(null)
  // the difference as the desk left it, for the party it left it at (`at`)
  const [left, setLeft] = useState<{ on?: boolean; text?: string; at: string } | null>(null)
  const [owedBack, setOwedBack] = useState<number | null>(null)
  const [recheck, setRecheck] = useState(0)
  const [busy, setBusy] = useState(false)
  const { touched, touchProps } = useTouched()
  useEscapeLayer(() => {
    if (!busy && !touched.current) props.onClose()
  })

  const key = `${adults}+${children}`
  useEffect(() => {
    setPreviewError(null)
    let live = true
    const timer = setTimeout(() => {
      call<PartyPreview>("kamra.party_change.party_preview", { reservation, adults, children })
        .then((p) => live && setPreview({ ...p, key: `${adults}+${children}` }))
        .catch((e) => {
          if (!live) return
          setPreview(null)
          setPreviewError(serverError(e))
        })
    }, 250)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [reservation, adults, children, recheck])
  // a save that was refused is explained until the desk changes the party
  useEffect(() => setSaveError(null), [adults, children])

  const shown = preview?.key === key ? preview : null
  const differs = !!shown && Math.abs(shown.new_amount - shown.current_amount) >= 0.005
  const fewerForMore = differs && shown.new_amount > shown.current_amount
    && adults + children < props.adults + props.childCount
  const at = !shown?.changes ? "same" : fewerForMore ? "fewer for more" : "changed"
  const charge = differs && (ticked?.at === at ? ticked.on : at === "changed")
  const problem = saveError ?? previewError

  const x = shown?.extra ?? null
  const people = adults + children
  const [more, fewer] = [people > props.adults + props.childCount, people < props.adults + props.childCount]
  // nothing to charge: no more people than were sold, or they are fewer now and nothing was charged
  const asks = !!x && !x.stuck && (x.amount > 0 || (!fewer && x.suggested !== 0))
  const starts = !x ? null
    : !(x.amount > 0) ? x.suggested
    : !shown?.changes || !x.suggested ? x.amount
    : fewer ? Math.min(x.suggested, x.amount) : x.suggested
  const mine = left?.at === key ? left : null
  const extraOn = asks && (mine?.on ?? (x.amount > 0 ? !shown?.changes || x.suggested !== 0 : more && !!x.suggested))
  const extraText = mine?.text ?? (starts === null ? "" : asTyped(starts))
  // the amount in the box, read as it was written unless the desk typed another
  const extraIs = !extraOn ? 0 : mine?.text === undefined ? starts : typed(mine.text)
  const withTax = (n: number) => Math.round(n * (1 + (x?.tax_rate ?? 0) / 100) * 100 + 1e-6) / 100
  const extraTaxed = extraIs === null ? null : Math.abs(extraIs - (x?.amount ?? 0)) < 0.005 ? x?.charged ?? 0 : withTax(extraIs)
  const extraMoves = asks && extraIs !== null && Math.abs(extraIs - x.amount) >= 0.005
  const stands = shown?.current_amount ?? 0
  const balance = asks ? (x.balance === null || extraTaxed === null ? null : Math.round((x.balance + extraTaxed) * 100) / 100)
    : charge ? shown.new_balance : shown?.kept_balance ?? null

  async function save() {
    if (!shown) return
    setBusy(true)
    setSaveError(null)
    try {
      const out = await call<{ credit?: number } | null>("kamra.party_change.change_party", {
        reservation,
        adults,
        children,
        // the total the desk saw: refused if it would be another by now
        expected_total: charge ? shown.new_amount : shown.current_amount,
        keep_price: differs && !charge ? 1 : 0,
        ...(asks ? { extra_amount: extraIs, expected_extra: x.amount } : {}),
      })
      if (Number(out?.credit ?? 0) > 0) return setOwedBack(Number(out?.credit)) // said here: the page of the booking does not
      props.onDone()
    } catch (e) {
      setSaveError(serverError(e))
      setPreview(null)
      setRecheck((n) => n + 1) // the desk looks at it again before saving
    } finally {
      setBusy(false)
    }
  }

  const kept = !shown?.changes || asks || x?.stuck
    ? null
    : x?.how === "charge"
      ? t("The total does not change: {channel} collects it.", { channel: shown.channel ?? "" })
    : shown.kept === "platform"
      ? t("The total does not change by itself: {channel} set the price. If you agreed to charge more, use “Change the total price”.", { channel: shown.channel ?? "" })
      : shown.kept === "collected"
        ? t("The total does not change: {channel} collects it. Settle the difference there or charge it separately at the hotel.", { channel: shown.channel ?? "" })
        : shown.kept === "whole"
          ? t("The total does not change by itself: it was set by hand. If you agreed to charge more, use “Change the total price”.")
          : shown.kept === "nights" && (charge || !differs)
            ? t("Nights with a price set by hand keep that price.")
            : null

  const count = (label: string, value: number, min: number, set: (n: number) => void) => (
    <div>
      <span className="mb-1 block text-xs text-zinc-500">{label}</span>
      <CountInput
        value={value}
        min={min}
        onChange={set}
        aria-label={label}
        inputClassName="rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm"
      />
    </div>
  )

  const channel = shown?.channel ?? ""
  const difference = asks && (
    <>
      {x.how === "charge" && (
        <p className="tabular-nums">
          {x.card
            ? t("{channel}'s virtual card pays {a}: it does not change.", { channel, a: money(x.platform_amount) })
            : t("{channel} collects {a}: it does not change.", { channel, a: money(x.platform_amount) })}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 py-0.5">
        <label className="flex items-start gap-2 font-medium">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={extraOn}
            disabled={busy}
            onChange={(e) => setLeft({ ...mine, on: e.target.checked, at: key })}
          />
          <span>{x.how === "charge" ? t("Charge the difference at the hotel") : t("Charge the difference")}</span>
        </label>
        {extraOn && (
          <span className="flex items-center gap-1.5 pl-5 sm:pl-0">
            <span aria-hidden>{cur()}</span>
            <input
              inputMode="decimal"
              value={extraText}
              disabled={busy}
              aria-label={t("Difference to charge")}
              aria-invalid={extraIs === null}
              onChange={(e) => setLeft({ ...mine, text: e.target.value, at: key })}
              className="w-28 rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm tabular-nums text-zinc-900"
            />
          </span>
        )}
      </div>
      {extraOn && x.tax_rate > 0 && extraTaxed !== null && (
        <p className="tabular-nums">{t("With {tax}, {amount}.", { tax: taxLabel(), amount: money(extraTaxed) })}</p>
      )}
      {!shown?.changes && x.amount > 0 && extraOn && x.how === "charge" && <p>{t("Untick it to remove the charge.")}</p>}
      {(shown?.changes || !(x.amount > 0)) && !!x.suggested && x.now_price !== null && (
        <p className="tabular-nums">
          {t("{type} for {n}: {b}.", { type: props.roomType ?? "", n: people, b: money(x.now_price) })}
          {x.sold_type && x.sold_price !== null && (
            <span className="block">
              {t("As sold, {type} for {n}: {b}.", { type: x.sold_type, n: x.sold_guests ?? "", b: money(x.sold_price) })}
            </span>
          )}
        </p>
      )}
      <p className="font-medium tabular-nums">
        {x.how === "total" && extraMoves && extraTaxed !== null
          ? t("The total goes from {a} to {b}.", { a: money(stands), b: money(stands - x.charged + extraTaxed) })
          : t("Total {amount}", { amount: money(stands + (x.how === "charge" ? extraTaxed ?? 0 : 0)) })}
      </p>
    </>
  )

  if (owedBack !== null)
    return (
      <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center" role="dialog" aria-modal="true" aria-label={t("Change guests")}>
        <div className="absolute inset-0 bg-black/40" aria-hidden />
        <div className="relative w-full max-w-md space-y-4 rounded-t-2xl bg-white px-5 py-5 text-sm shadow-2xl sm:rounded-2xl">
          <p role="alert" className="rounded-lg bg-amber-50 px-3 py-2 text-amber-900">
            {t("The guest had already paid it: give {amount} back before check-in.", { amount: money(owedBack) })}
          </p>
          <div className="flex justify-end">
            <Button autoFocus onClick={props.onDone}>{t("Close")}</Button>
          </div>
        </div>
      </div>
    )

  return (
    <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center" role="dialog" aria-modal="true" aria-label={t("Change guests")}>
      <div className="absolute inset-0 bg-black/40" onClick={busy ? undefined : props.onClose} aria-hidden />
      <div {...touchProps} className="relative w-full max-w-md rounded-t-2xl bg-white shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4">
          <div>
            <h2 className="text-lg font-semibold text-zinc-900">{t("Change guests")}</h2>
            <p className="text-sm text-zinc-500">
              {[props.guestName, [props.room, props.roomType].filter(Boolean).join(" "), tn(props.nights, "{n} night", "{n} nights")]
                .filter(Boolean)
                .join(" · ")}
            </p>
          </div>
          <Button variant="ghost" disabled={busy} onClick={props.onClose} aria-label={t("Close")}>
            <X className="size-5" />
          </Button>
        </header>

        <div className="space-y-3 px-5 py-4 text-sm">
          <fieldset disabled={busy} className="grid grid-cols-2 gap-3">
            {count(t("Adults"), adults, 1, setAdults)}
            {count(t("Children"), children, 0, setChildren)}
          </fieldset>
          <HomeMoneyNote />

          {problem && (
            <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-rose-700">
              {translate(problem)}
            </p>
          )}

          {!previewError && (
            <div className="space-y-1 rounded-lg bg-amber-50 px-3 py-2 text-amber-900" aria-live="polite">
              {shown ? (
                <>
                  {difference ? difference : differs ? (
                    <>
                      <label className="flex items-start gap-2 font-medium tabular-nums">
                        <input
                          type="checkbox"
                          className="mt-0.5"
                          checked={charge}
                          disabled={busy}
                          onChange={(e) => setTicked({ on: e.target.checked, at })}
                        />
                        <span>{t("Change the total from {a} to {b}", { a: money(shown.current_amount), b: money(shown.new_amount) })}</span>
                      </label>
                      {!charge && <p className="tabular-nums">{t("The total stays at {a}.", { a: money(shown.current_amount) })}</p>}
                    </>
                  ) : (
                    <p className="font-medium tabular-nums">{t("Total {amount}", { amount: money(shown.current_amount) })}</p>
                  )}
                  {balance !== null && (
                    <p className="tabular-nums">
                      {balance < 0
                        ? t("Paid so far {paid}. The guest is {credit} in credit after this change.", {
                            paid: money(shown.paid),
                            credit: money(-balance),
                          })
                        : t("Paid so far {paid}. Still to pay after this change: {balance}.", {
                            paid: money(shown.paid),
                            balance: money(balance),
                          })}
                    </p>
                  )}
                  {charge && shown.invoiced && <p>{t("The invoice is for {amount} and will no longer match the total. The Manager makes the credit note.", { amount: shown.invoiced })}</p>}
                  {x?.stuck && <p>{translate(x.stuck)}</p>}
                  {kept && <p>{kept}</p>}
                </>
              ) : (
                <p>{t("Checking the new total…")}</p>
              )}
            </div>
          )}
        </div>

        <footer className="flex justify-end gap-2 border-t border-zinc-100 px-5 py-3">
          <Button variant="outline" disabled={busy} onClick={props.onClose}>
            {t("Cancel")}
          </Button>
          <Button disabled={busy || (asks && extraIs === null) || !(shown?.changes || charge || extraMoves)} onClick={() => void save()}>
            {busy ? t("Saving…") : t("Save")}
          </Button>
        </footer>
      </div>
    </div>
  )
}
