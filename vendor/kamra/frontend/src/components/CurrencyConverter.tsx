import { ArrowRightLeft, Check, Copy } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { useT } from "../lib/i18n"
import { cur, fmtAmount, locale, moneyDigits, moneyLocale, withCur } from "../lib/money"
import { serverError } from "../lib/resource"
import {
  convert, currencyNames, hasRate, loadSecondCurrency, type Rated, type SecondCurrency,
} from "../lib/secondCurrency"
import { typedAmount } from "../lib/typedAmount"
import { cn } from "../lib/utils"
import { RateUsed } from "./ShownMoney"
import { Button } from "./ui/button"

const field =
  "rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

/** In the top bar, for a hotel with a second currency: a number, the currency it is IN, and what it makes in
 *  the other one, with the rate it took. Where the bar has no room, an icon opens the same form. Keeps nothing. */
export default function CurrencyConverter({ property }: { property: string }) {
  const { t } = useT()
  const [second, setSecond] = useState<SecondCurrency | null>(null)
  const [text, setText] = useState("")
  const [from, setFrom] = useState<"home" | "second">("home")
  const [out, setOut] = useState<{ typed: string; text: string; c: Rated } | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let live = true
    setSecond(null)
    if (property) loadSecondCurrency().then((c) => live && setSecond(c), () => {})
    return () => {
      live = false
    }
  }, [property])

  const clear = () => {
    setOut(null)
    setProblem(null)
    setCopied(false)
  }
  const shut = () => {
    clear()
    setOpen(false)
  }
  const showing = open || !!out || !!problem
  useEffect(() => {
    if (!showing) return
    const away = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) shut()
    }
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") shut()
    }
    window.addEventListener("mousedown", away)
    window.addEventListener("keydown", esc)
    return () => {
      window.removeEventListener("mousedown", away)
      window.removeEventListener("keydown", esc)
    }
  }, [showing])

  if (!second) return null
  const names = currencyNames(second)

  async function run(e: React.FormEvent) {
    e.preventDefault()
    clear()
    const typed = from === "home" ? second!.home_currency : second!.currency
    const amount = typedAmount(text, moneyLocale(), moneyDigits(typed))
    if (amount === null) return setProblem(t("Type an amount, for example {example}.", { example: fmtAmount(1234.5, typed) }))
    setBusy(true)
    try {
      const c = await loadSecondCurrency() // today's, even if the desk was opened days ago
      if (!hasRate(c)) return setProblem(t("There is no rate kept for today."))
      const inHome = (n: number) => withCur(fmtAmount(n, locale().currency), cur())
      const inSecond = (n: number) => withCur(fmtAmount(n, c.currency), c.symbol)
      setOut(from === "home"
        ? { typed: inHome(amount), text: inSecond(convert(amount, c, "second")), c }
        : { typed: inSecond(amount), text: inHome(convert(amount, c, "home")), c })
    } catch (err) {
      setProblem(t(serverError(err)))
    } finally {
      setBusy(false)
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(out!.text)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      /* clipboard blocked: the figure can be selected */
    }
  }

  return (
    <div className="sm:relative" ref={ref} data-converter data-testid="currency-converter">
      <button
        type="button"
        onClick={() => (open ? shut() : setOpen(true))}
        aria-label={t("Convert currency")}
        title={t("Convert currency")}
        aria-expanded={open}
        className="grid size-8 place-items-center rounded-lg text-zinc-500 hover:bg-zinc-100 @5xl:hidden"
      >
        <ArrowRightLeft className="size-4" aria-hidden />
      </button>
      <div
        className={cn(
          "@max-5xl:absolute @max-5xl:end-0 @max-5xl:top-11 @max-5xl:z-50 @max-5xl:w-72 @max-5xl:rounded-lg @max-5xl:border @max-5xl:border-zinc-200 @max-5xl:bg-white @max-5xl:p-3 @max-5xl:shadow-lg",
          // on a phone it hangs from the whole bar, not from the icon: it would leave the screen
          "max-sm:start-2! max-sm:end-2! max-sm:top-full! max-sm:w-auto!",
          !open && "@max-5xl:hidden",
        )}
      >
        <form onSubmit={run} className="flex items-center gap-1">
          <input
            inputMode="decimal"
            autoComplete="off"
            className={cn(field, "w-20 min-w-0 text-right tabular-nums @max-5xl:flex-1")}
            aria-label={t("Amount to convert")}
            placeholder="0"
            value={text}
            onChange={(e) => {
              setText(e.target.value)
              clear()
            }}
          />
          <select
            className={field}
            aria-label={t("Currency of the amount")}
            title={t("Currency of the amount")}
            value={from}
            onChange={(e) => {
              setFrom(e.target.value as "home" | "second")
              clear()
            }}
          >
            <option value="home">{names.home}</option>
            <option value="second">{names.second}</option>
          </select>
          <Button variant="outline" className="px-2.5" disabled={busy || !text.trim()}>{t("Convert")}</Button>
        </form>
        {(out || problem) && (
          <div
            role="status"
            className="max-w-72 @max-5xl:mt-3 @5xl:absolute @5xl:end-0 @5xl:top-11 @5xl:z-50 @5xl:w-max @5xl:rounded-lg @5xl:border @5xl:border-zinc-200 @5xl:bg-white @5xl:p-3 @5xl:shadow-lg"
          >
            {out ? (
              <>
                <p className="text-sm tabular-nums text-zinc-600">{out.typed} =</p>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-lg font-semibold tabular-nums text-zinc-900">{out.text}</span>
                  <Button variant="ghost" className="px-2" onClick={() => void copy()}>
                    {copied ? <Check className="size-4" aria-hidden /> : <Copy className="size-4" aria-hidden />}
                    {copied ? t("Copied") : t("Copy")}
                  </Button>
                </div>
                <RateUsed c={out.c} />
              </>
            ) : (
              <p className="text-sm text-amber-800">{problem}</p>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
