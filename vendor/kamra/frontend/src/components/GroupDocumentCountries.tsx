/*  Checking a group in at once where the tax goes by the guest's ID document
    (Uruguay): the stays that could not go in because nobody said the country of
    the document. The desk says it for each guest, it is saved the same way as in
    the guided check-in (kamra.checkin.save_guest_details) and the group check-in
    is tried again for those stays only (HR-479). */

import { useState } from "react"
import { X } from "lucide-react"
import { call } from "../lib/api"
import { useEscapeLayer, useTouched } from "../lib/escapeLayer"
import { findCountry, useCountries } from "../lib/countries"
import { serverError } from "../lib/resource"
import { useT } from "../lib/i18n"
import { cn } from "../lib/utils"
import CountryInput from "./CountryInput"
import { Button } from "./ui/button"

/** A stay kamra.api.group_check_in left out for the country of the ID document. */
export interface NeedsCountry {
  reservation: string
  guest_name: string
  declared: string | null
  home_country: string
}

/** What kamra.api.group_check_in answers. */
export interface GroupCheckInOut {
  results: { reservation: string; checked_in?: number; skipped?: string; error?: string }[]
  checked_in: { reservation: string; guest_name: string; pending: string[] }[]
  skipped: { reservation: string; guest_name: string; reason: string }[]
  photo_missing?: string[]
  needs_document_country?: NeedsCountry[]
}

type Answer = { where: "home" | "abroad" | ""; country: string }

export default function GroupDocumentCountries(props: {
  group: string
  rows: NeedsCountry[]
  onClose(): void
  onDone(out: GroupCheckInOut): void
}) {
  const { t, lang } = useT()
  const countries = useCountries(true)
  // what the booking said is the first answer: resident -> a document from home
  const [answers, setAnswers] = useState<Record<string, Answer>>(() =>
    Object.fromEntries(props.rows.map((r) => [r.reservation, {
      where: r.declared === "resident" ? "home" : r.declared === "non_resident" ? "abroad" : "",
      country: "",
    } satisfies Answer])))
  const [wrong, setWrong] = useState<Set<string>>(new Set())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Escape closes this dialog alone, never the booking under it: not while it
  // saves, nor once a field or a choice has been touched
  const { touched, touchProps } = useTouched()
  useEscapeLayer(() => {
    if (!busy && !touched.current) props.onClose()
  })
  const set = (reservation: string, a: Partial<Answer>) => {
    setAnswers((all) => ({ ...all, [reservation]: { ...all[reservation], ...a } }))
    setWrong((w) => { const n = new Set(w); n.delete(reservation); return n })
  }
  const countryOf = (r: NeedsCountry): string | undefined => {
    const a = answers[r.reservation]
    if (a.where === "home") return r.home_country
    if (a.where === "abroad") return findCountry(countries, a.country, lang)?.name
    return undefined
  }

  async function save() {
    // a row without a country that exists sends nothing and says so
    const missing = new Set(props.rows.filter((r) => !countryOf(r)).map((r) => r.reservation))
    setWrong(missing)
    if (missing.size) return
    setBusy(true)
    setError(null)
    try {
      for (const r of props.rows) {
        await call("kamra.checkin.save_guest_details", { reservation: r.reservation, residence_country: countryOf(r) })
      }
      const out = await call<GroupCheckInOut>("kamra.api.group_check_in", {
        group_booking: props.group, reservations: props.rows.map((r) => r.reservation),
      })
      props.onDone(out)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center" role="dialog" aria-modal="true"
      aria-label={t("Country of each guest's document")} data-testid="group-document-countries">
      <div className="absolute inset-0 bg-black/40" onClick={props.onClose} aria-hidden />
      <div {...touchProps} className="relative w-full max-w-lg rounded-t-2xl bg-white shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4">
          <div>
            <h2 className="text-lg font-semibold text-zinc-900">{t("Country of each guest's document")}</h2>
            <p className="text-sm text-zinc-500">{t("Without it the check-in is not done: the VAT on the invoice depends on it.")}</p>
          </div>
          <Button variant="ghost" onClick={props.onClose} aria-label={t("Close")}>
            <X className="size-5" />
          </Button>
        </header>
        <ul className="max-h-[60vh] divide-y divide-zinc-100 overflow-y-auto px-5">
          {props.rows.map((r) => {
            const a = answers[r.reservation]
            return (
              <li key={r.reservation} className="space-y-2 py-3 text-sm">
                <p className="font-medium text-zinc-900">{r.guest_name || r.reservation}</p>
                <div className="flex flex-wrap items-center gap-2" role="radiogroup" aria-label={r.guest_name || r.reservation}>
                  {(
                    [
                      ["home", t("Document from {country}", { country: r.home_country })],
                      ["abroad", t("Foreign document")],
                    ] as const
                  ).map(([where, label]) => (
                    <button
                      key={where}
                      type="button"
                      role="radio"
                      aria-checked={a.where === where}
                      onClick={() => set(r.reservation, { where })}
                      className={cn(
                        "rounded-lg border px-3 py-1.5 text-sm",
                        a.where === where
                          ? "border-brand-600 bg-brand-50 font-medium text-brand-800"
                          : "border-zinc-300 bg-white text-zinc-700",
                      )}
                    >
                      {label}
                    </button>
                  ))}
                  {a.where === "abroad" && (
                    <CountryInput
                      className="rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm"
                      list={`group-document-countries-${r.reservation}`}
                      aria-label={t("Country of the document")}
                      placeholder={t("Country of the document")}
                      countries={countries}
                      value={a.country}
                      onChange={(country) => set(r.reservation, { country })}
                      unknown={t("Pick the country that issued the guest's document.")}
                    />
                  )}
                </div>
                {wrong.has(r.reservation) && (
                  <p className="text-xs font-medium text-rose-700">{t("Pick the country that issued the guest's document.")}</p>
                )}
              </li>
            )
          })}
        </ul>
        {error && <p className="px-5 pb-2 text-sm text-rose-700">{error}</p>}
        <footer className="flex justify-end gap-2 border-t border-zinc-100 px-5 py-3">
          <Button variant="ghost" onClick={props.onClose} disabled={busy}>{t("Cancel")}</Button>
          <Button onClick={save} disabled={busy}>{t("Save and check in")}</Button>
        </footer>
      </div>
    </div>
  )
}
