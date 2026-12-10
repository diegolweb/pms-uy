import { useT } from "../lib/i18n"
import { NATIONALITIES, nationalityName } from "../lib/nationalities"

/** The nationality suggestions for an input with list={id}: the nationality as
 *  the screen says it is the value, the country its label in English, so
 *  typing either one finds it. */
export default function NationalityList(props: { id: string }) {
  const { lang } = useT()
  return (
    <datalist id={props.id}>
      {NATIONALITIES.map(([nationality, country]) => (
        <option key={nationality} value={nationalityName(nationality, lang)}
          label={lang.startsWith("en") ? country : undefined} />
      ))}
    </datalist>
  )
}
