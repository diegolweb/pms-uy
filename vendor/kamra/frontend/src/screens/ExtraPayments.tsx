/*  Extra payment link (HR-525): a payment link for an amount that belongs to
    no booking, for the admin only (the menu entry and loose_link.create both
    say so). An amount, dollars or pesos, and the link to copy: nothing else to
    set, and nothing kept - no folio, no cash movement, no list. Whether it was
    paid is seen at the gateway. */

import { useState, type FormEvent } from "react"
import { Button } from "../components/ui/button"
import { call, getCurrentProperty } from "../lib/api"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount, moneyLocale, withCur } from "../lib/money"
import { serverError } from "../lib/resource"
import { typedAmount } from "../lib/typedAmount"

type Currency = "USD" | "UYU"
const SYMBOL: Record<Currency, string> = { USD: "US$", UYU: "$" }
type ExtraLink = { url: string; amount: string; currency: Currency }

const fieldCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

export default function ExtraPayments() {
  const { t } = useT()
  useUILanguage()
  const [text, setText] = useState("")
  const [currency, setCurrency] = useState<Currency>("USD")
  const [link, setLink] = useState<ExtraLink | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const amount = typedAmount(text, moneyLocale(), 2)

  // another amount is another link: the one on screen must never be sent for it
  const forget = () => {
    setLink(null)
    setCopied(false)
    setError(null)
  }

  async function generate(e: FormEvent) {
    e.preventDefault()
    if (amount === null || busy) return
    forget()
    setBusy(true)
    try {
      setLink(await call<ExtraLink>("kamra_uy.payments.loose_link.create",
        { property: getCurrentProperty(), amount: amount.toFixed(2), currency }))
    } catch (err) {
      setError(serverError(err))
    } finally {
      setBusy(false)
    }
  }

  async function copy(url: string) {
    try {
      await navigator.clipboard.writeText(url)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }

  return (
    <div className="max-w-xl space-y-5">
      <header>
        <h1 className="text-xl font-semibold tracking-tight">{t("Extra payment link")}</h1>
        <p className="mt-0.5 text-sm text-zinc-500">
          {t("For an amount that belongs to no reservation. Nothing is recorded here: the payment is seen in Mercado Pago.")}
        </p>
      </header>
      <form onSubmit={(e) => void generate(e)} className="space-y-3">
        <div className="grid grid-cols-[1fr_9rem] gap-3">
          <label className="block">
            <span className="mb-1 block text-sm font-medium text-zinc-600">{t("Amount")}</span>
            <input className={fieldCls} inputMode="decimal" autoComplete="off" value={text} disabled={busy}
              aria-invalid={!!text && amount === null}
              onChange={(e) => { forget(); setText(e.target.value) }} />
          </label>
          <label className="block">
            <span className="mb-1 block text-sm font-medium text-zinc-600">{t("Currency")}</span>
            <select className={fieldCls} value={currency} disabled={busy}
              onChange={(e) => { forget(); setCurrency(e.target.value as Currency) }}>
              <option value="USD">{t("Dollars")}</option>
              <option value="UYU">{t("Pesos")}</option>
            </select>
          </label>
        </div>
        {!!text && amount === null && <p className="text-xs text-rose-700">{t("Write an amount above zero.")}</p>}
        <Button type="submit" disabled={amount === null || busy}>{busy ? t("Generating…") : t("Generate link")}</Button>
      </form>
      {error && <p role="alert" className="text-sm text-rose-600">{error}</p>}
      {link && (
        <section aria-label={t("Payment link")} className="space-y-2">
          <p className="text-sm text-zinc-700">
            <strong className="whitespace-nowrap">{withCur(fmtAmount(link.amount, link.currency), SYMBOL[link.currency])}</strong>
            {" · "}{t("Good for 72 hours and a single payment.")}
          </p>
          <code className="block break-all rounded-lg bg-zinc-100 px-3 py-2 text-xs">{link.url}</code>
          <Button variant="outline" onClick={() => void copy(link.url)}>{copied ? t("Copied") : t("Copy link")}</Button>
        </section>
      )}
    </div>
  )
}
