import { useState, type InputHTMLAttributes } from "react"
import { countryName, findCountry, type Country } from "../lib/countries"
import { useT } from "../lib/i18n"

/** A country to pick or type, said in the language of the screen; what
 *  `onChange` gets is the server's own name for it, the one that is stored, or
 *  what was typed while it is no country. `unknown` is said under the field
 *  when it is left like that. */
export default function CountryInput({ value, onChange, countries, list, unknown, ...rest }: {
  value: string
  onChange: (country: string) => void
  countries: Country[]
  list: string
  unknown: string
} & Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "onFocus" | "onBlur" | "list">) {
  const { lang } = useT()
  // what is being typed; null when nobody is typing
  const [typed, setTyped] = useState<string | null>(null)
  const found = findCountry(countries, value, lang)
  const wrong = typed === null && !!value.trim() && countries.length > 0 && !found
  return (
    <>
      <input
        autoComplete="off"
        {...rest}
        list={list}
        aria-invalid={wrong || undefined}
        value={typed ?? (found ? countryName(found, lang) : value)}
        // the one there is selected, so typing replaces it
        onFocus={(e) => e.target.select()}
        onChange={(e) => {
          setTyped(e.target.value)
          onChange(findCountry(countries, e.target.value, lang)?.name ?? e.target.value)
        }}
        onBlur={() => setTyped(null)}
      />
      <datalist id={list}>
        {countries
          .map((c) => ({ key: c.name, name: countryName(c, lang) }))
          .sort((a, b) => a.name.localeCompare(b.name, lang))
          .map((c) => <option key={c.key} value={c.name} />)}
      </datalist>
      {wrong && <span role="alert" className="mt-1 block basis-full text-xs text-rose-700">{unknown}</span>}
    </>
  )
}
