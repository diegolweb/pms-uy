import { useState, type InputHTMLAttributes } from "react"
import { useT } from "../lib/i18n"
import { nationalityName, normalizeNationality } from "../lib/nationalities"

/** A nationality to pick or type, said in the language of the screen; what
 *  `onChange` gets is always the list's own word, the one that is stored.
 *  Pair it with a NationalityList of the same `list` id. */
export default function NationalityInput({ value, onChange, ...rest }: {
  value: string
  onChange: (nationality: string) => void
} & Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "onFocus" | "onBlur">) {
  const { lang } = useT()
  // what is being typed; null when nobody is typing
  const [typed, setTyped] = useState<string | null>(null)
  return (
    <input
      autoComplete="off"
      {...rest}
      value={typed ?? nationalityName(value, lang)}
      // the one there is selected, so typing replaces it
      onFocus={(e) => e.target.select()}
      onChange={(e) => {
        setTyped(e.target.value)
        onChange(normalizeNationality(e.target.value, lang))
      }}
      onBlur={() => setTyped(null)}
    />
  )
}
