/*  Every payment link sent for a booking (or one folio), newest first, with
    what became of it (kamra.api.payment_links): pending until it expires,
    paid, annulled by the desk or replaced by a newer link - and a flag when
    money still came in on one that was annulled. An open link can be
    annulled here (kamra.api.annul_payment_link): the gateway stops taking
    money on it and whoever opens it is told it is no longer valid. Shown in
    the deposit panel and on the folio. A live link can be copied from here:
    copying one is sending it, and its time counts from then. */
import { useCallback, useEffect, useState } from "react"
import { Check, Copy, Link2 } from "lucide-react"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { moneyLocale } from "../lib/money"
import { useShownMoney } from "./ShownMoney"
import { useT, t as translate } from "../lib/i18n"
import { Button } from "./ui/button"
import type { DepositState } from "./DepositPanel"

export interface PaymentLinkRow {
  link_id: string
  amount: number
  currency: string | null
  url: string | null
  state: "Open" | "Paid" | "Annulled" | "Replaced"
  creation: string
  owner: string | null
  annulled_by: string | null
  annulled_at: string | null
  late_payment: boolean
  status: string | null
  expires_at: string | null
}

/** A server date (naive, the hotel's time) or an ISO one, short and local. */
function when(s: string | null): string {
  if (!s) return ""
  const d = new Date(s.includes("T") ? s : s.replace(" ", "T"))
  if (Number.isNaN(d.getTime())) return s.slice(0, 16)
  return d.toLocaleString(moneyLocale() || undefined, { dateStyle: "short", timeStyle: "short" })
}

/** An open link still takes money: the gateway has not called it paid or expired. */
export function isLive(row: PaymentLinkRow): boolean {
  if (row.state !== "Open" || row.status === "paid") return false
  if (row.status === "expired" || row.status === "cancelled" || row.status === "closed") return false
  return !(row.expires_at && new Date(row.expires_at).getTime() < Date.now())
}

/** The desk copied a link, or opened WhatsApp with it, to send it: its time - and the booking's, if it
    waits for that payment - counts from now (kamra.api.payment_link_sent). */
export const markLinkSent = (linkId: string) =>
  call<{ ok: boolean }>("kamra.api.payment_link_sent", { link_id: linkId })

/** The link that still takes money and a new one would annul (kamra.payments.create_payment_link),
    if any: one already paid or expired is not announced. */
export const openLink = (rows: PaymentLinkRow[]) => rows.find(isLive) ?? null

export default function PaymentLinks(props: {
  reservation?: string
  folio?: string
  /** bump to reload (a link was just created) */
  refreshKey?: unknown
  onRows?: (rows: PaymentLinkRow[]) => void
  onDeposit?: (d: DepositState) => void
  /** the server annulled this link (a box still offering it should go) */
  onAnnulled?: (linkId: string) => void
  /** a link was copied to send it (the booking's own time may have moved) */
  onSent?: () => void
  /** the wrapper's spacing (default: below the deposit amounts) */
  className?: string
}) {
  const { t } = useT()
  const [rows, setRows] = useState<PaymentLinkRow[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const { reservation, folio, onRows } = props

  const load = useCallback(async () => {
    try {
      const r = (await call<PaymentLinkRow[] | null>("kamra.api.payment_links", folio ? { folio } : { reservation })) ?? []
      setRows(r)
      onRows?.(r)
    } catch (e) {
      setError(serverError(e))
    }
  }, [reservation, folio, onRows])

  useEffect(() => {
    void load()
  }, [load, props.refreshKey])

  async function copy(row: PaymentLinkRow) {
    setError(null)
    try {
      await navigator.clipboard.writeText(row.url || "")
    } catch {
      return // clipboard blocked: nothing was copied
    }
    setCopied(row.link_id)
    setTimeout(() => setCopied(null), 1500)
    try {
      await markLinkSent(row.link_id)
      props.onSent?.()
      await load()
    } catch (e) {
      setError(serverError(e))
    }
  }

  const fmt = useShownMoney()

  async function annul(row: PaymentLinkRow) {
    if (!window.confirm(t("Annul this link of {amt}? Whoever opens it will see it is no longer valid.", { amt: fmt(row.amount) }))) return
    setBusy(row.link_id)
    setError(null)
    try {
      const r = await call<{ deposit?: DepositState }>("kamra.api.annul_payment_link", { link_id: row.link_id })
      props.onAnnulled?.(row.link_id)
      if (r.deposit) props.onDeposit?.(r.deposit)
      await load()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(null)
    }
  }

  function stateText(row: PaymentLinkRow): string {
    if (row.state === "Paid") return t("Paid")
    if (row.state === "Annulled")
      return t("Annulled by {who} on {when}", { who: row.annulled_by || "-", when: when(row.annulled_at) })
    if (row.state === "Replaced") return t("Replaced by a newer link")
    if (row.status === "paid") return t("Paid")
    // its bill is closed: nothing is owed on it and its page takes no money
    if (row.status === "closed") return t("Closed")
    if (!isLive(row)) return t("Expired")
    return row.expires_at ? t("Pending · expires {when}", { when: when(row.expires_at) }) : t("Pending")
  }

  if (!rows.length && !error) return null

  return (
    <div data-testid="payment-links" className={`${props.className ?? "mt-3"} space-y-1.5`}>
      <h4 className="text-xs font-medium text-zinc-500">{t("Payment links")}</h4>
      <ul className="space-y-1.5">
        {rows.map((row) => (
          <li key={row.link_id} className="rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <Link2 className="size-3.5 shrink-0 text-zinc-400" aria-hidden />
              <span className="font-semibold tabular-nums text-zinc-900">{fmt(row.amount)}</span>
              <span className="text-zinc-400">{when(row.creation)}</span>
              <span
                className={
                  "rounded-full px-2 py-0.5 font-medium " +
                  (row.state === "Paid" || row.status === "paid"
                    ? "bg-emerald-50 text-emerald-700"
                    : isLive(row)
                      ? "bg-amber-50 text-amber-700"
                      : "bg-zinc-100 text-zinc-600")
                }
              >
                {stateText(row)}
              </span>
              {row.state === "Open" && row.status !== "paid" && row.status !== "closed" && (
                <Button
                  variant="ghost"
                  className="ml-auto h-7 px-2 text-xs text-rose-700"
                  disabled={busy !== null}
                  onClick={() => annul(row)}
                >
                  {busy === row.link_id ? t("Annulling…") : t("Annul")}
                </Button>
              )}
            </div>
            {isLive(row) && row.url && (
              <div className="mt-1 flex items-center gap-2">
                <a href={row.url} target="_blank" rel="noreferrer" className="min-w-0 flex-1 truncate text-brand-700 hover:underline">
                  {row.url}
                </a>
                <Button variant="ghost" className="h-7 shrink-0 px-2 text-xs" onClick={() => copy(row)}>
                  {copied === row.link_id ? <Check className="size-3.5" aria-hidden /> : <Copy className="size-3.5" aria-hidden />}
                  {copied === row.link_id ? t("Copied") : t("Copy link")}
                </Button>
              </div>
            )}
            {row.late_payment && (
              <p className="mt-1 font-medium text-rose-700">{t("A payment came in after it was annulled: review it")}</p>
            )}
          </li>
        ))}
      </ul>
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{translate(error)}</div>
      )}
    </div>
  )
}
