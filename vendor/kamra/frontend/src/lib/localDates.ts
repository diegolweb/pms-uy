/** Reception dates in the reader's format (HR-127).
 *
 * Spanish and Portuguese read the day first, as their date pickers do: a moment as dd-mm (dd-mm-aaaa outside the
 * current year) and hh:mm with no seconds, a list date as dd/mm/aaaa. Other languages keep the format Kamra
 * already uses (RoomDrawer's useDates): day and short month, and hh:mm, in the browser's locale when it is of the
 * panel's language and else in that language's (en-GB; Arabic in "ar"),
 * with the year on the same terms: outside the current year for a moment, always in a list (it runs into the next).
 *
 * Server values are naive "YYYY-MM-DD[ HH:MM[:SS]]" on the property's clock, so the wall time is read as written.
 * Pure: no React, no DOM; scripts/local-dates-check.mjs runs it in Node. */

const DAY_FIRST = new Set(["es", "pt"])
const STAMP = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?/

/** Where a language's dates have no locale of their own: day, month and year, as today (HR-562). */
const DATE_LOCALE: Record<string, string> = { es: "es-UY", pt: "pt-BR", en: "en-GB" }

/** The locale of the panel's language, not the browser's: a Spanish browser wrote "18 dic 2026" on an English
 * screen (HR-562). The one given, or the browser's, only when it is of that language. */
const kamraLocale = (lang: string, locale?: string) => {
  if (lang === "ar") return "ar"
  const base = lang.split("-")[0]
  const asked = locale ?? Intl.DateTimeFormat().resolvedOptions().locale
  return asked.split("-")[0] === base ? asked : DATE_LOCALE[base] ?? lang
}

/** A server moment as {date, time} for "{date} at {time}" sentences; null when it is not a date. */
export function momentParts(
  value: string | null | undefined,
  lang: string,
  options: { locale?: string; now?: Date } = {},
): { date: string; time: string } | null {
  const match = STAMP.exec(value ?? "")
  if (!match) return null
  const [, year, month, day, hour = "00", minute = "00"] = match
  const thisYear = Number(year) === (options.now ?? new Date()).getFullYear()
  if (DAY_FIRST.has(lang)) {
    return { date: thisYear ? `${day}-${month}` : `${day}-${month}-${year}`, time: `${hour}:${minute}` }
  }
  const at = new Date(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute))
  const locale = kamraLocale(lang, options.locale)
  return {
    date: at.toLocaleDateString(locale, { day: "numeric", month: "short", ...(thisYear ? {} : { year: "numeric" }) }),
    time: at.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" }),
  }
}

/** A stay's dates, "16/12/2026 → 17/12/2026", as the lists write each one. */
export function stayDates(from: string | null | undefined, to: string | null | undefined, lang: string): string {
  return `${listDate(from, lang)} → ${listDate(to, lang)}`
}

/** A server date (YYYY-MM-DD) for a list; the value itself when it is not a date. */
export function listDate(value: string | null | undefined, lang: string, locale?: string): string {
  const match = STAMP.exec(value ?? "")
  if (!match) return value ?? ""
  const [, year, month, day] = match
  if (DAY_FIRST.has(lang)) return `${day}/${month}/${year}`
  return new Date(Number(year), Number(month) - 1, Number(day))
    .toLocaleDateString(kamraLocale(lang, locale), { day: "numeric", month: "short", year: "numeric" })
}

/** A server moment written as the lists write the day, "16/12/2026 10:22"; a plain date, without the time. */
export function listStamp(value: string | null | undefined, lang: string, locale?: string): string {
  const [, , , , hour, minute] = STAMP.exec(value ?? "") ?? []
  return listDate(value, lang, locale) + (hour ? ` ${hour}:${minute}` : "")
}

/** A night within a stay already dated, "16/12"; the value itself when it is not a date. */
export function listDay(value: string | null | undefined, lang: string, locale?: string): string {
  const match = STAMP.exec(value ?? "")
  if (!match) return value ?? ""
  const [, year, month, day] = match
  if (DAY_FIRST.has(lang)) return `${day}/${month}`
  return new Date(Number(year), Number(month) - 1, Number(day))
    .toLocaleDateString(kamraLocale(lang, locale), { day: "numeric", month: "short" })
}
