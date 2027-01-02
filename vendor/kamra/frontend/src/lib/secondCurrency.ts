/*  The hotel's amounts in its other currency, to read and never to charge: the
    rate it keeps today (kamra.ledger.rate_to_show, the one its till takes), the
    sum, and how it is written. The booking window («Show in») and the converter
    in the top bar both go through here. */

import { call, getCurrentProperty } from "./api"
import { t } from "./i18n"
import { cur, fmtAmount, locale, moneyDigits, moneyLocale, withCur } from "./money"

export interface SecondCurrency {
  currency: string
  symbol: string
  home_currency: string
  /** Home units per 1 foreign; null while there is none to use. */
  rate: number | null
  rate_date: string | null
  /** Today has none of its own: this is the last one kept, and the screen says so. */
  last_kept?: boolean
  /** Whose quote the rate is and of what day ("2026-12-18"), when an app says so
   *  (kamra.ledger.rate_origin); null for a rate typed on the Currency Desk. */
  rate_source?: string | null
  source_date?: string | null
}
export type Rated = SecondCurrency & { rate: number; rate_date: string }

/** null: the hotel has no second currency. Asked each time it is needed: a desk stays open for days. */
export const loadSecondCurrency = () =>
  call<SecondCurrency | null>("kamra.ledger.rate_to_show", { property: getCurrentProperty() })

/** A foreign currency the till takes today, with the rate it takes it at. */
export type TillRate = Rated & { buy_rate: number }

/** The ones the server would take (`in_use`): which they are is its rule, not the screen's. */
export const loadTillRates = () =>
  call<{ rates: (Omit<TillRate, "rate"> & { in_use: boolean })[] }>(
    "kamra.ledger.list_exchange_rates", { property: getCurrentProperty() })
    .then((r) => r.rates.filter((x) => x.in_use).map((x): TillRate => ({ ...x, rate: x.buy_rate })))

export const hasRate = (c: SecondCurrency | null | undefined): c is Rated => Number(c?.rate) > 0

/** The rate as it was quoted, the number above 1. A peso is kept as 0.024923361
 *  dollars (9 places) of a quote of 40.123: the quote is the shortest number that
 *  is kept that way. `perHome`: foreign units per 1 home, not the other way. */
export function quoted(rate: number): { perHome: boolean; n: number } {
  if (!(rate < 1)) return { perHome: false, n: rate }
  for (let places = 0; places <= 6; places++) {
    const n = Number((1 / rate).toFixed(places))
    if (n > 0 && Math.abs(1 / n - rate) <= 5.01e-10) return { perHome: true, n }
  }
  return { perHome: true, n: 1 / rate }
}

/** Half up, away from zero: 1.005 is 1.01 though a float keeps it a hair below. */
function rounded(n: number, digits: number) {
  const unit = 10 ** digits
  return (Math.sign(n) * Math.round(Number((Math.abs(n) * unit).toPrecision(14)))) / unit
}

/** An amount of one of the two currencies in the other, to the cent. */
export function convert(amount: number, c: Rated, to: "home" | "second"): number {
  const { perHome, n } = quoted(c.rate)
  return rounded((to === "second") === perHome ? amount * n : amount / n,
    moneyDigits(to === "second" ? c.currency : undefined))
}

/** A home amount as the desk writes it, or in the second currency when `shown` is set. */
export const moneyIn = (shown: Rated | null) => (n: number | null | undefined) =>
  shown
    ? withCur(fmtAmount(convert(n || 0, shown, "second"), shown.currency), shown.symbol)
    : withCur(fmtAmount(n || 0))

/** "US$1 = $40,123" */
export function rateText(c: Rated): string {
  const { perHome, n } = quoted(c.rate)
  const figure = n.toLocaleString(moneyLocale(), { maximumFractionDigits: perHome ? 6 : 9 })
  return perHome ? `${withCur(1)} = ${withCur(figure, c.symbol)}` : `${withCur(1, c.symbol)} = ${withCur(figure)}`
}

/** The same, never split between two lines: for inside a sentence. */
export const rateUnbroken = (c: Rated) => rateText(c).replaceAll(" ", "\u00a0")

const PESOS = ["ARS", "CLP", "COP", "CUP", "DOP", "MXN", "PHP", "UYU"]

function spoken(code: string): string {
  if (code === "USD") return t("Dollars")
  if (code === "EUR") return t("Euros")
  if (PESOS.includes(code)) return t("Pesos")
  return code
}

/** What the desk calls each one, «Dollars» and «Pesos»; their codes where both have the same name. */
export function currencyNames(c: SecondCurrency): { home: string; second: string } {
  const home = spoken(c.home_currency), second = spoken(c.currency)
  return home === second ? { home: c.home_currency, second: c.currency } : { home, second }
}

/** The hotel's own symbol, or its code where the pack has none. */
export const homeSign = () => cur().trim() || locale().currency
