/*  Caja Mayor (HR-487; the owner's section 3, D-SC-9, D-HR-154): every cash
    movement, the reservations' and the manual ones, for the admin only (the
    menu entry and caja.api both say so). Filters on top - from/to (the
    server's last 15 days with today until the admin picks dates), a search
    over every typed field, the payment method and the currency - then the
    two totals, never converted, over everything the filter finds, and the
    table. A row opens its form; its menu holds what applies to it (view the
    invoice, print the receipt, print the invoice, the credit note, and the
    invoice of a manual movement still without one). «Agregar Movimiento
    Manual» and «Exportar Movimientos» (Excel or CSV, the same filter). */

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode, type RefObject } from "react"
import { createPortal } from "react-dom"
import { Download, MoreHorizontal, Plus, Search, TriangleAlert } from "lucide-react"
import { Button } from "../components/ui/button"
import CashMovementDialog from "../components/CashMovementDialog"
import InvoiceDialog, { type InvoiceMode } from "../components/InvoiceDialog"
import { useAuth } from "../lib/auth"
import { useT, useUILanguage } from "../lib/i18n"
import { fmtAmount } from "../lib/money"
import { listDate } from "../lib/localDates"
import { useChangedHere } from "../lib/realtime"
import {
  CASH_CURRENCIES,
  PAYMENT_METHODS,
  methodName,
  exportMovements,
  invoiceLive,
  invoiceMissing,
  invoiceNumber,
  invoiceParts,
  isCashAdmin,
  listMovements,
  receiptUrl,
  type CashCurrency,
  type CashFilters,
  type Movement,
  type MovementList,
  type PaymentMethod,
} from "../lib/caja"

const PAGE = 100

const fieldCls =
  "rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

type Open =
  | { kind: "form"; movement: Movement | null }
  | { kind: "invoice"; movement: Movement; mode: InvoiceMode }

/** A menu pinned to its button but drawn on the page body: inside the table,
    whose container scrolls sideways, it grew a scrollbar and was cut off. It
    opens under the button (above it when the screen ends first), never past an
    edge, and closes on a click outside, Escape, a scroll or a resize. With the
    keyboard: opening it puts the focus on its first option, the arrows go
    through them, Escape closes it back on its button and Tab closes it and
    goes on from that button. */
function FloatingMenu(props: { anchor: RefObject<HTMLElement | null>; onClose: () => void; className: string; children: ReactNode }) {
  const { anchor, onClose } = props
  const menu = useRef<HTMLDivElement>(null)
  const [at, setAt] = useState<{ top: number; left: number } | null>(null)
  useLayoutEffect(() => {
    const a = anchor.current
    const m = menu.current
    if (!a || !m) return
    const r = a.getBoundingClientRect()
    const w = m.offsetWidth
    const h = m.offsetHeight
    const gap = 4
    const edge = 8
    const vw = document.documentElement.clientWidth
    const vh = window.innerHeight
    const rtl = getComputedStyle(a).direction === "rtl"
    const left = Math.max(edge, Math.min(rtl ? r.left : r.right - w, vw - w - edge))
    const top =
      r.bottom + gap + h <= vh - edge
        ? r.bottom + gap
        : r.top - gap - h >= edge
          ? r.top - gap - h
          : Math.max(edge, vh - h - edge)
    setAt({ top, left })
  }, [anchor])
  // once placed (hidden until then, so it could not take the focus)
  const focused = useRef(false)
  useEffect(() => {
    if (!at || focused.current) return
    focused.current = true
    items()[0]?.focus({ preventScroll: true })
  }, [at])
  function items() {
    return Array.from(menu.current?.querySelectorAll<HTMLElement>("[role=menuitem]") ?? [])
  }
  function onKeyDown(e: ReactKeyboardEvent<HTMLDivElement>) {
    if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Home" || e.key === "End") {
      e.preventDefault()
      const all = items()
      if (!all.length) return
      const i = all.indexOf(document.activeElement as HTMLElement)
      const next =
        e.key === "Home" ? 0
          : e.key === "End" ? all.length - 1
            : e.key === "ArrowDown" ? (i + 1) % all.length
              : (i <= 0 ? all.length - 1 : i - 1)
      all[next].focus({ preventScroll: true })
    } else if (e.key === "Tab") {
      // back on its button first: the browser then moves on from there, to
      // what follows (or precedes) the button, not to the end of the page
      anchor.current?.querySelector("button")?.focus({ preventScroll: true })
      onClose()
    }
  }
  useEffect(() => {
    const away = (e: PointerEvent) => {
      const target = e.target as Node
      if (!menu.current?.contains(target) && !anchor.current?.contains(target)) onClose()
    }
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return
      onClose()
      anchor.current?.querySelector("button")?.focus()
    }
    document.addEventListener("pointerdown", away)
    document.addEventListener("keydown", key)
    window.addEventListener("scroll", onClose, true)
    window.addEventListener("resize", onClose)
    return () => {
      document.removeEventListener("pointerdown", away)
      document.removeEventListener("keydown", key)
      window.removeEventListener("scroll", onClose, true)
      window.removeEventListener("resize", onClose)
    }
  }, [anchor, onClose])
  return createPortal(
    <div ref={menu} role="menu" style={at ?? { top: 0, left: 0, visibility: "hidden" }} onKeyDown={onKeyDown}
      className={"fixed z-50 " + props.className}>
      {props.children}
    </div>,
    document.body,
  )
}

/** Free text in a cell (a name, a description, a reference) that wraps only
    between its words: a code in it (RES-2026-00600, LOTE39X-R1) never splits
    at its hyphen. */
function Unsplit(props: { text: string }) {
  return (
    <>
      {props.text.split(/(\s+)/).map((part, i) =>
        i % 2 ? part : part && <span key={i} className="whitespace-nowrap">{part}</span>)}
    </>
  )
}

/** What a row's menu offers, each only when it applies. */
function RowMenu(props: { row: Movement; onPick: (what: InvoiceMode | "form") => void }) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const box = useRef<HTMLDivElement>(null)
  const close = useCallback(() => setOpen(false), [])
  const inv = props.row.invoice
  const item = "flex w-full items-center gap-2 px-3 py-2 text-start text-sm hover:bg-zinc-100"
  // the menu is a React child of this box (on the body in the page): its
  // clicks stop here and never open the row's form
  return (
    <div ref={box} className="relative" onClick={(e) => e.stopPropagation()}>
      <Button variant="ghost" aria-label={t("Actions")} aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <MoreHorizontal className="size-4" />
      </Button>
      {open && (
        <FloatingMenu anchor={box} onClose={close}
          className="w-56 overflow-hidden rounded-lg border border-zinc-200 bg-white py-1 shadow-lg">
          {inv && (
            <button role="menuitem" className={item} onClick={() => { setOpen(false); props.onPick("view") }}>
              {t("Invoice")}
            </button>
          )}
          {Number(props.row.amount) > 0 && ( // money paid out has no receipt
            <a role="menuitem" className={item} href={receiptUrl(props.row.name)} target="_blank" rel="noreferrer"
              onClick={() => setOpen(false)}>
              {t("Print the receipt")}
            </a>
          )}
          {invoiceParts(inv).map((p) => p.pdf_url && (
            <a key={p.uy_cfe} role="menuitem" className={item} href={p.pdf_url} target="_blank" rel="noreferrer"
              onClick={() => setOpen(false)}>
              {t("Print the invoice")}{inv?.parts ? ` ${invoiceNumber(p)}` : ""}
            </a>
          ))}
          {invoiceLive(inv) && (
            <button role="menuitem" className={item} onClick={() => { setOpen(false); props.onPick("credit") }}>
              {t("Generate credit note")}
            </button>
          )}
          {props.row.can_invoice && (
            <button role="menuitem" className={item} onClick={() => { setOpen(false); props.onPick("generate") }}>
              {t("Generate invoice")}
            </button>
          )}
          <button role="menuitem" className={item} onClick={() => { setOpen(false); props.onPick("form") }}>
            {t("Edit")}
          </button>
        </FloatingMenu>
      )}
    </div>
  )
}

export default function CajaMayor() {
  const { t } = useT()
  const lang = useUILanguage()
  const { roles } = useAuth()
  const admin = isCashAdmin(roles)
  // the dates go out empty until the admin picks some: the server applies its
  // 15 days in the hotel's day and says which (date_from, date_to)
  const [filters, setFilters] = useState<CashFilters>({ date_from: "", date_to: "", q: "", payment_method: "", currency: "" })
  const [q, setQ] = useState("")
  const [data, setData] = useState<MovementList | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [open, setOpen] = useState<Open | null>(null)
  const [exporting, setExporting] = useState(false)
  const [exportMenu, setExportMenu] = useState(false)
  const exportBox = useRef<HTMLDivElement>(null)
  const closeExport = useCallback(() => setExportMenu(false), [])
  const asked = useRef(0)

  const load = useCallback((f: CashFilters) => {
    const mine = ++asked.current
    setError(null)
    listMovements(f, 0, PAGE).then(
      (r) => {
        if (mine === asked.current) setData(r)
      },
      (e) => {
        if (mine === asked.current) setError((e as Error).message)
      },
    )
  }, [])

  useEffect(() => load(filters), // eslint-disable-line react-hooks/exhaustive-deps -- refetch on filter change only
    [filters.date_from, filters.date_to, filters.q, filters.payment_method, filters.currency])

  // the search goes out once the typing stops
  useEffect(() => {
    const id = setTimeout(() => setFilters((f) => (f.q === q.trim() ? f : { ...f, q: q.trim() })), 300)
    return () => clearTimeout(id)
  }, [q])

  function more() {
    if (!data) return
    setLoadingMore(true)
    listMovements(applied(), data.rows.length, PAGE).then(
      (r) => setData((d) => (d ? { ...r, rows: [...d.rows, ...r.rows] } : r)),
      (e) => setError((e as Error).message),
    ).finally(() => setLoadingMore(false))
  }

  async function download(fmt: "xlsx" | "csv") {
    setExportMenu(false)
    setExporting(true)
    setError(null)
    try {
      await exportMovements(fmt, applied())
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setExporting(false)
    }
  }

  // a saved, invoiced or deleted movement: the list and its totals again
  const refresh = useCallback(() => load(filters), [load, filters])
  useChangedHere(refresh)  // from a booking open over the list too
  const set = <K extends keyof CashFilters>(k: K, v: CashFilters[K]) => setFilters((f) => ({ ...f, [k]: v }))
  // the dates shown: the admin's, else the ones the server applied
  const from = filters.date_from || data?.date_from || ""
  const to = filters.date_to || data?.date_to || ""
  // what the list shows, for the next page and the export
  const applied = (): CashFilters => ({ ...filters, date_from: from, date_to: to })
  // one date picked: the other stays the one in view, not the server's default
  const pickDates = (f: string, t2: string) => setFilters((cur) => ({ ...cur, date_from: f, date_to: t2 }))
  const money = (v: string, c: string) => `${c} ${fmtAmount(v, c)}`

  return (
    <div className="space-y-5">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">{t("Cash Ledger")}</h1>
          <p className="mt-0.5 text-sm text-zinc-500">{t("The hotel's cash movements, from reservations and by hand.")}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => setOpen({ kind: "form", movement: null })}>
            <Plus className="size-4" aria-hidden />{t("Add manual movement")}
          </Button>
          <div ref={exportBox} className="relative">
            <Button variant="outline" disabled={exporting || !data} aria-expanded={exportMenu}
              onClick={() => setExportMenu((o) => !o)}>
              <Download className="size-4" aria-hidden />{exporting ? t("Exporting…") : t("Export movements")}
            </Button>
            {exportMenu && (
              <FloatingMenu anchor={exportBox} onClose={closeExport}
                className="w-44 overflow-hidden rounded-lg border border-zinc-200 bg-white py-1 shadow-lg">
                <button role="menuitem" className="block w-full px-3 py-2 text-start text-sm hover:bg-zinc-100"
                  onClick={() => void download("xlsx")}>Excel (.xlsx)</button>
                <button role="menuitem" className="block w-full px-3 py-2 text-start text-sm hover:bg-zinc-100"
                  onClick={() => void download("csv")}>CSV (.csv)</button>
              </FloatingMenu>
            )}
          </div>
        </div>
      </header>

      <section className="flex flex-wrap items-end gap-2" aria-label={t("Filters")}>
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Date from")}</span>
          <input type="date" className={fieldCls} value={from}
            onChange={(e) => e.target.value && pickDates(e.target.value, to)} />
        </label>
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Date to")}</span>
          <input type="date" className={fieldCls} value={to}
            onChange={(e) => e.target.value && pickDates(from, e.target.value)} />
        </label>
        <label className="block min-w-0 flex-1 basis-56">
          <span className="mb-1 block text-xs text-zinc-500">{t("Search")}</span>
          <span className="relative block">
            <Search className="pointer-events-none absolute start-2.5 top-1/2 size-4 -translate-y-1/2 text-zinc-400" aria-hidden />
            <input type="search" className={fieldCls + " w-full ps-8"} value={q} onChange={(e) => setQ(e.target.value)}
              placeholder={t("Name, reference, amount, invoice…")} />
          </span>
        </label>
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Payment method")}</span>
          <select className={fieldCls} value={filters.payment_method ?? ""}
            onChange={(e) => set("payment_method", e.target.value as PaymentMethod | "")}>
            <option value="">{t("All")}</option>
            {PAYMENT_METHODS.map((p) => <option key={p} value={p}>{t(methodName(p))}</option>)}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-xs text-zinc-500">{t("Currency")}</span>
          <select className={fieldCls} value={filters.currency ?? ""}
            onChange={(e) => set("currency", e.target.value as CashCurrency | "")}>
            <option value="">{t("All")}</option>
            {CASH_CURRENCIES.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
      </section>

      {error && <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">{t(error)}</p>}

      {data && (
        <section className="grid grid-cols-2 gap-3 sm:max-w-md" aria-label={t("Totals")}>
          {CASH_CURRENCIES.map((c) => (
            <div key={c} className="rounded-xl border border-zinc-200 bg-white px-4 py-3">
              <div className="whitespace-nowrap text-xl font-semibold">{money(data.totals[c], c)}</div>
              <div className="text-[10px] font-medium uppercase tracking-widest text-zinc-400">{t("Total {currency}", { currency: c })}</div>
            </div>
          ))}
        </section>
      )}

      {!data && !error && <p className="text-sm text-zinc-400">{t("Loading…")}</p>}

      {data && (
        // no code, number, amount or date splits (nowrap, and `Unsplit` in the free text); at 1280 it fits, and
        // narrower it scrolls sideways with «…» pinned to the end
        <div className="overflow-x-auto rounded-xl border border-zinc-200 bg-white">
          <table className="w-full text-sm">
            <thead className="border-b border-zinc-200 bg-zinc-50 text-start text-xs text-zinc-500">
              <tr>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Movement date")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Customer name")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Description")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-end font-medium">{t("Amount and currency")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Payment method")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Reference")}</th>
                <th className="whitespace-nowrap px-2.5 py-2 text-start font-medium">{t("Invoice series and number")}</th>
                <th className="sticky end-0 w-10 bg-zinc-50 px-1 py-2 shadow-[inset_1px_0_0_var(--color-zinc-200)]"><span className="sr-only">{t("Actions")}</span></th>
              </tr>
            </thead>
            <tbody>
              {data.rows.length === 0 && (
                <tr><td colSpan={8} className="px-3 py-6 text-center text-zinc-500">{t("No movements with these filters.")}</td></tr>
              )}
              {data.rows.map((r) => (
                <tr key={r.name} className="group cursor-pointer border-b border-zinc-100 last:border-0 hover:bg-zinc-50"
                  onClick={() => setOpen({ kind: "form", movement: r })}>
                  <td className="whitespace-nowrap px-2.5 py-2">{listDate(r.movement_date, lang)}</td>
                  <td className="px-2.5 py-2"><Unsplit text={r.guest_name ?? ""} /></td>
                  <td className="px-2.5 py-2"><Unsplit text={r.description} /></td>
                  <td className={"whitespace-nowrap px-2.5 py-2 text-end font-medium tabular-nums " + (Number(r.amount) < 0 ? "text-rose-700" : "")}>
                    {money(r.amount, r.currency)}
                  </td>
                  <td className="whitespace-nowrap px-2.5 py-2">{t(methodName(r.payment_method))}</td>
                  <td className="px-2.5 py-2"><Unsplit text={r.reference ?? ""} /></td>
                  <td className="px-2.5 py-2">
                    {/* the warning under the number, not beside it: the table fits at 1280 */}
                    <div className="flex flex-col items-start gap-1 whitespace-nowrap">
                      {invoiceParts(r.invoice).map((p) => invoiceNumber(p)
                        ? <span key={p.uy_cfe}>{invoiceNumber(p)}</span>
                        : !("missing" in p && p.missing) && <span key={p.uy_cfe} className="text-zinc-500">{t("Invoice pending")}</span>)}
                      {invoiceMissing(r.invoice) && <span className="text-xs font-medium text-rose-700">{t("An invoice is missing")}</span>}
                      {r.invoice_mismatch && (
                        <span className="inline-flex items-center gap-1 rounded-md bg-amber-50 px-1.5 py-0.5 text-xs font-medium text-amber-800">
                          <TriangleAlert className="size-3" aria-hidden />{t("The invoice does not match")}
                        </span>
                      )}
                    </div>
                  </td>
                  <td className="sticky end-0 bg-white px-1 py-1 shadow-[inset_1px_0_0_var(--color-zinc-200)] group-hover:bg-zinc-50">
                    <RowMenu row={r} onPick={(what) =>
                      setOpen(what === "form" ? { kind: "form", movement: r } : { kind: "invoice", movement: r, mode: what })} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.rows.length < data.count && (
            <div className="border-t border-zinc-100 px-3 py-2 text-center">
              <Button variant="ghost" disabled={loadingMore} onClick={more}>
                {loadingMore ? t("Loading…") : t("Show more ({shown} of {count})", { shown: String(data.rows.length), count: String(data.count) })}
              </Button>
            </div>
          )}
        </div>
      )}

      {open?.kind === "form" && (
        <CashMovementDialog
          movement={open.movement}
          admin={admin}
          onClose={() => setOpen(null)}
          onChanged={refresh}
        />
      )}
      {open?.kind === "invoice" && (
        <InvoiceDialog
          movement={open.movement}
          mode={open.mode}
          admin={admin}
          onClose={() => setOpen(null)}
          onChanged={refresh}
        />
      )}
    </div>
  )
}
