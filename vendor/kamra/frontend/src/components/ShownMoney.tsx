import { createContext, useContext, useEffect, useRef, useState } from "react"

import { serverError } from "../lib/resource"
import { t as translate, useT } from "../lib/i18n"
import {
  currencyNames, hasRate, homeSign, loadSecondCurrency, moneyIn, rateText, rateUnbroken, type Rated, type SecondCurrency,
} from "../lib/secondCurrency"
import { shownDate } from "../lib/shownDates"

/** The currency the amounts inside are READ in: null (everywhere but a booking
 *  window switched to the second one) is the hotel's own. */
export const ShownMoney = createContext<Rated | null>(null)

/** Writes an amount that is only read. One that is typed or about to be charged keeps
 *  lib/money.ts, always the hotel's currency, under a <HomeMoneyNote />. */
export const useShownMoney = () => moneyIn(useContext(ShownMoney))

/** Over a form, inside a window shown in the second currency: what is typed here is not in it. */
export function HomeMoneyNote() {
  const { t } = useT()
  if (!useContext(ShownMoney)) return null
  return (
    <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-800" data-testid="home-money-note">
      {t("The amounts here are still in {cur}.", { cur: homeSign() })}
    </p>
  )
}

/** «Show in» of a booking window: the choice, always starting in the hotel's currency, and its control. */
export function useShowIn() {
  const { t } = useT()
  const [second, setSecond] = useState<SecondCurrency | null>(null)
  const [shown, setShown] = useState<Rated | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const asked = useRef(0)

  useEffect(() => {
    let live = true
    loadSecondCurrency().then((c) => live && setSecond(c), () => {})
    return () => {
      live = false
    }
  }, [])

  async function pick(other: boolean) {
    const turn = ++asked.current
    setNote(null)
    if (!other) return setShown(null)
    try {
      const c = await loadSecondCurrency()  // the one kept now, not the one of when the window opened
      if (turn !== asked.current) return
      if (hasRate(c)) setShown(c)
      else setNote(translate("There is no rate kept for today: the amounts stay in {cur}.", { cur: homeSign() }))
    } catch (e) {
      if (turn === asked.current) setNote(translate(serverError(e)))
    }
  }

  const names = second && currencyNames(second)
  const control = names && (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm" data-testid="show-in">
      <label className="flex items-center gap-2 text-zinc-500">
        {t("Show in")}:
        <select
          className="rounded-lg border border-zinc-300 bg-white px-2 py-1 text-sm font-medium text-zinc-800 focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
          value={shown ? "second" : "home"}
          onChange={(e) => void pick(e.target.value === "second")}
        >
          <option value="home">{names.home}</option>
          <option value="second">{names.second}</option>
        </select>
      </label>
      {shown && <RateUsed c={shown} />}
      {note && <span role="alert" className="text-xs text-amber-800">{note}</span>}
    </div>
  )
  return { shown, control }
}

/** "BCU rate of 18/12/2026: US$1 = $41,524": the day of the quote, when the app
 *  that fetched it says whose and of what day; else "Rate of 19/12/2026: …",
 *  the business date the rate is kept for. Not today's own: "Last rate kept, of …". */
export function RateUsed({ c }: { c: Rated }) {
  const { t } = useT()
  return (
    <span className="text-xs tabular-nums text-zinc-500">
      {c.last_kept
        ? t("Last rate kept, of {date}: {rate}", { date: shownDate(c.source_date ?? c.rate_date), rate: rateUnbroken(c) })
        : c.rate_source && c.source_date
        ? t("{source} rate of {date}: {rate}", { source: c.rate_source, date: shownDate(c.source_date), rate: rateText(c) })
        : t("Rate of {date}: {rate}", { date: shownDate(c.rate_date), rate: rateText(c) })}
    </span>
  )
}
