import { useState } from "react"
import { useT } from "../lib/i18n"
import { Button } from "./ui/button"

/** The guest's own card, declared on the registration card they sign (kamra.guest_card). */
export interface GuestCard {
  /** the last 4 digits of each card the declaration names */
  cards: string[]
  /** those the desk wrote */
  typed: string[]
  /** some card's digits only the guest can say */
  by_hand: boolean
  /** and they are still to ask: the card is neither shown, printed nor signed before */
  ask: boolean
  /** the payment gateway was not asked its digits yet */
  pending: boolean
  city?: string
  can_save?: boolean
}

const four = (s: string) => /^[0-9]{4}$/.test(s)

/** Asks the desk the last 4 digits of the card (or the two cards) the guest paid with; once they
 *  are known, says which ones the registration card carries and lets the desk correct its own. */
export default function GuestCardDigits(props: {
  card: GuestCard
  busy?: boolean
  /** true once kept */
  onSave: (last4: string[]) => Promise<boolean>
}) {
  const { t } = useT()
  const { card } = props
  const [draft, setDraft] = useState<string[] | null>(null)
  const [wrong, setWrong] = useState(false)
  const rows = draft ?? (card.ask ? [""] : null)
  const canWrite = card.by_hand && card.can_save !== false

  async function save() {
    // the second card left empty is no card
    const given = (rows ?? []).filter((x, i) => x || i === 0)
    if (!given.every(four)) return setWrong(true)
    setWrong(false)
    if (await props.onSave(given)) setDraft(null)
  }

  if (!rows || !canWrite)
    return card.cards.length ? (
      <div data-testid="guest-card-known" className="space-y-1 rounded-xl border border-zinc-200 bg-white px-4 py-3 text-sm text-zinc-700">
        {card.cards.map((last4) => (
          <p key={last4}>{t("The card carries the declaration for the payment card ending in {last4}.", { last4 })}</p>
        ))}
        {canWrite && (
          <div className="flex flex-wrap gap-x-4">
            <button type="button" className="font-medium text-brand-700 hover:underline" onClick={() => setDraft([...card.typed])}>
              {t("Change")}
            </button>
            {card.typed.length === 1 && (
              <button type="button" className="font-medium text-brand-700 hover:underline" onClick={() => setDraft([...card.typed, ""])}>
                {t("Paid with another card too")}
              </button>
            )}
          </div>
        )}
      </div>
    ) : null

  return (
    <form
      data-testid="guest-card-ask"
      className="space-y-3 rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-amber-900"
      onSubmit={(e) => { e.preventDefault(); void save() }}
    >
      <p className="text-sm font-medium">
        {t("The guest paid with their own card. Ask them for its last 4 numbers: they go on the card they sign.")}
      </p>
      <div className="flex flex-wrap items-end gap-3">
        {rows.map((value, i) => (
          <label key={i} className="text-sm">
            <span className="mb-1 block">{t("Last 4 numbers of the card")}</span>
            <input
              className="w-28 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-lg tabular-nums tracking-widest text-zinc-900 focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
              inputMode="numeric"
              autoComplete="off"
              maxLength={4}
              value={value}
              onChange={(e) => {
                const next = e.target.value.replace(/[^0-9]/g, "").slice(0, 4)
                setWrong(false)
                setDraft(rows.map((x, j) => (j === i ? next : x)))
              }}
            />
          </label>
        ))}
        <Button type="submit" disabled={props.busy}>{t("Save")}</Button>
      </div>
      {wrong && <p role="alert" className="text-sm font-medium text-rose-700">{t("Type the 4 numbers.")}</p>}
      {rows.length === 1 && (
        <button type="button" className="text-sm font-medium text-brand-700 hover:underline" onClick={() => setDraft([...rows, ""])}>
          {t("Paid with another card too")}
        </button>
      )}
    </form>
  )
}
