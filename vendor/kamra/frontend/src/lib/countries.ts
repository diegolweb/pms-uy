import { useEffect, useState } from "react"
import { nationalityCode, normalizeNationality, plain } from "./nationalities"
import { listResource } from "./resource"

/** A country as the server keeps it: its name ("Germany") is what is stored
 *  and sent, its code (ISO 3166-1) names it in the reader's language. */
export interface Country {
  name: string
  code: string
}

/** The server's countries, for a screen that asks for one; empty until they come. */
export function useCountries(asked: boolean): Country[] {
  const [countries, setCountries] = useState<Country[]>([])
  useEffect(() => {
    if (!asked) return
    listResource("Country", { fields: ["name", "code"], orderBy: "name asc", limit: 500 })
      .then((rows) => setCountries(rows.map((r) => ({ name: r.name, code: String(r.code ?? "").toUpperCase() }))))
      .catch(() => setCountries([]))
  }, [asked])
  return countries
}

const regions = new Map<string, Intl.DisplayNames | null>()

/** A country as the screen says it: the server's own name in English, the
 *  country's name in any other language ("Germany" -> "Alemania"). */
export function countryName(country: Country, lang: string): string {
  if (lang.startsWith("en")) return country.name
  try {
    let names = regions.get(lang)
    if (!names) regions.set(lang, names = new Intl.DisplayNames([lang], { type: "region", fallback: "none" }))
    return names.of(country.code) ?? country.name
  } catch {
    // a language or a code the browser does not know: the name as it is
    return country.name
  }
}

/** The country somebody typed, in the language of the screen or in English,
 *  whatever the accents and capitals ("alemania", "Germany", "usa"). */
export function findCountry(countries: Country[], typed: string, lang: string): Country | undefined {
  const key = plain(typed)
  if (!key) return undefined
  const code = nationalityCode(normalizeNationality(typed, lang))
  return countries.find((c) => plain(c.name) === key)
    ?? countries.find((c) => plain(countryName(c, lang)) === key)
    ?? (code ? countries.find((c) => c.code === code) : undefined)
}
