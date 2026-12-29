/*  One person of the guest register (86C): what is on file, to read against
    their document, with its picture beside when the hotel keeps one. It is
    saved on the guest's profile or on their line of the stay.

    The main guest's document decides the tax, so here it is only filled in:
    what is there already is read, and corrected on the profile. If filling it
    in changes the tax, the server says by how much and saves nothing until the
    desk agrees. */

import { useEffect, useState, type FormEvent } from "react"
import { Link } from "react-router-dom"

import { call, type StayDocument } from "../lib/api"
import { useCountries } from "../lib/countries"
import { t as translate, useT } from "../lib/i18n"
import { fmtAmount, useLocale, withCur } from "../lib/money"
import { serverError } from "../lib/resource"
import { nationalityName } from "../lib/nationalities"
import { API, type RegisterPerson, type RegisterState } from "../screens/GuestRegister"
import CountryInput from "./CountryInput"
import { StoredDocument } from "./DocumentImage"
import NationalityInput from "./NationalityInput"
import NationalityList from "./NationalityList"
import { Button } from "./ui/button"

const FIELDS = ["first_names", "last_names", "gender", "birth", "document_type", "document", "document_country", "nationality", "residence"] as const
type Field = (typeof FIELDS)[number]
type Values = Record<Field, string>
interface Details extends Values {
  guest: string | null
  names_ok: boolean
  locked: Field[]
  documents: StayDocument[]
}
type Saved = RegisterState & { needs_agreement?: 1; difference?: number; invoice_kept?: 1 }

const input = "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
const label = "mb-1 block text-xs font-medium text-zinc-600"

export default function GuestRegisterPerson({ person, onCancel, onSaved }: {
  person: RegisterPerson
  onCancel: () => void
  onSaved: (state: RegisterState, notice: string | null) => void
}) {
  const { t, lang } = useT()
  const loc = useLocale()
  const countries = useCountries(true)
  const [was, setWas] = useState<Details | null>(null)
  const [form, setForm] = useState<Values | null>(null)
  const [agree, setAgree] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    call<Details>(`${API}.person`, { reservation: person.reservation, row: person.row })
      .then((d) => {
        if (!live) return
        setWas(d)
        setForm(Object.fromEntries(FIELDS.map((f) => [f, d[f]])) as Values)
      })
      .catch((e) => live && setError(serverError(e)))
    return () => { live = false }
  }, [person.reservation, person.row])

  if (!was || !form) {
    return <p className="mt-3 text-sm text-zinc-500">{error ? translate(error) : t("Loading…")}</p>
  }

  const set = (patch: Partial<Values>) => { setForm({ ...form, ...patch }); setAgree(null); setError(null) }
  const locked = (f: Field) => was.locked.includes(f)

  async function save(e: FormEvent) {
    e.preventDefault()
    if (busy || !was || !form) return
    const values: Partial<Values> = {}
    for (const f of FIELDS) {
      const typed = form[f].trim()
      if (typed && !was.locked.includes(f) && typed !== was[f]) values[f] = typed
    }
    // the two boxes go together, and saving them is what confirms them
    if (values.first_names || values.last_names || !was.names_ok) {
      values.first_names = form.first_names.trim()
      values.last_names = form.last_names.trim()
    }
    // what the page proposed and the desk leaves is what they read: it is kept
    if (person.residence_proposed && form.residence) values.residence = form.residence
    if (!Object.keys(values).length) { onCancel(); return }
    setBusy(true)
    setError(null)
    try {
      const s = await call<Saved>(`${API}.save_person`, {
        reservation: person.reservation, row: person.row, values: JSON.stringify(values), ...(agree !== null ? { agreed: agree } : {}),
      })
      if (s.needs_agreement) setAgree(s.difference ?? 0)
      else onSaved(s, s.invoice_kept ? t("Saved. The invoice of this stay is already issued: its total does not change.") : null)
    } catch (err) {
      setError(serverError(err))
    } finally {
      setBusy(false)
    }
  }

  const read = (text: string, value: string) => (
    <div>
      <span className={label}>{text}</span>
      <span className="block py-1.5 text-sm text-zinc-900">{value}</span>
    </div>
  )
  const id = `register-${person.reservation}-${person.row ?? "guest"}`

  return (
    <form onSubmit={(e) => void save(e)} aria-label={t("Details of {name}", { name: person.name })}
      className="mt-3 grid gap-4 rounded-lg border border-zinc-200 bg-zinc-50 p-3 md:grid-cols-[minmax(0,1fr)_15rem]">
      <div className="grid content-start gap-3 sm:grid-cols-2">
        <label className="block">
          <span className={label}>{t("First names")}</span>
          <input className={input} autoComplete="off" value={form.first_names} onChange={(e) => set({ first_names: e.target.value })} />
        </label>
        <label className="block">
          <span className={label}>{t("Last names")}</span>
          <input className={input} autoComplete="off" value={form.last_names} onChange={(e) => set({ last_names: e.target.value })} />
        </label>
        <label className="block">
          <span className={label}>{t("Sex")}</span>
          <select className={input} value={form.gender === "Female" || form.gender === "Male" ? form.gender : ""} onChange={(e) => set({ gender: e.target.value })}>
            <option value="">-</option>
            <option value="Female">{t("Female")}</option>
            <option value="Male">{t("Male")}</option>
          </select>
        </label>
        <label className="block">
          <span className={label}>{t("Date of birth")}</span>
          <input type="date" className={input} value={form.birth} onChange={(e) => set({ birth: e.target.value })} />
          {loc.guest_register_birth && !form.birth && <span className="mt-1 block text-xs text-amber-800">{t("Needed for the Ministry of the Interior.")}</span>}
        </label>
        {locked("document_type") ? read(t("Type of document"), t(was.document_type)) : (
          <label className="block">
            <span className={label}>{t("Type of document")}</span>
            <select className={input} value={form.document_type} onChange={(e) => set({ document_type: e.target.value })}>
              <option value="">-</option>
              {loc.id_types.map((x) => <option key={x} value={x}>{t(x)}</option>)}
            </select>
          </label>
        )}
        {locked("document") ? read(t("Document number"), was.document) : (
          <label className="block">
            <span className={label}>{t("Document number")}</span>
            <input className={input} autoComplete="off" value={form.document} onChange={(e) => set({ document: e.target.value })} />
          </label>
        )}
        {locked("document_country") ? read(t("Country of the document"), countryLabel(was.document_country)) : (
          <label className="block">
            <span className={label}>{t("Country of the document")}</span>
            <CountryInput list={`${id}-document`} className={input} countries={countries} value={form.document_country}
              // the residence nobody has said follows the document
              onChange={(document_country) => set({ document_country,
                ...(person.residence_proposed && form.residence === form.document_country ? { residence: document_country } : {}) })} unknown={t("Pick the country from the list.")} />
          </label>
        )}
        {locked("nationality") ? read(t("Nationality"), nationalityName(was.nationality, lang)) : (
          <label className="block">
            <span className={label}>{t("Nationality")}</span>
            <NationalityInput list={`${id}-nationality`} className={input} value={form.nationality}
              onChange={(nationality) => set({ nationality })} />
            <NationalityList id={`${id}-nationality`} />
          </label>
        )}
        <label className="block">
          <span className={label}>{t("Country of residence")}</span>
          <CountryInput list={`${id}-residence`} className={input} countries={countries} value={form.residence}
            onChange={(residence) => set({ residence })} unknown={t("Pick the country from the list.")} />
        </label>
        {was.locked.length > 0 && was.guest && (
          <p className="text-xs text-zinc-500 sm:col-span-2">
            {t("The main guest's document decides the tax of the stay, so it is not changed from here.")}{" "}
            <Link to={`/guests/${encodeURIComponent(was.guest)}`} className="font-medium text-brand-700 hover:underline">
              {t("Correct it on the guest's profile")}
            </Link>
          </p>
        )}
      </div>
      {was.documents.length > 0 && (
        <div className="space-y-2 max-md:order-first">
          {was.documents.map((doc) => <StoredDocument key={doc.file} reservation={person.reservation} doc={doc} className="max-h-72 w-full rounded-lg object-contain" named={false} />)}
        </div>
      )}
      <div className="space-y-2 md:col-span-2">
        {agree !== null && (
          <p role="alert" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-950">
            {agree > 0
              ? t("With this document the stay pays {amount} more in tax. Save it anyway?", { amount: withCur(fmtAmount(agree), loc.currency_symbol) })
              : t("With this document the stay pays {amount} less in tax. Save it anyway?", { amount: withCur(fmtAmount(-agree), loc.currency_symbol) })}
          </p>
        )}
        {error && <p role="alert" className="text-sm text-rose-700">{translate(error)}</p>}
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={busy}>{busy ? t("Saving…") : agree !== null ? t("Yes, save it") : t("Save")}</Button>
          <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{t("Cancel")}</Button>
        </div>
      </div>
    </form>
  )

  function countryLabel(name: string): string {
    const code = countries.find((c) => c.name === name)?.code
    if (!code || lang.startsWith("en")) return name
    try {
      return new Intl.DisplayNames([lang], { type: "region" }).of(code) ?? name
    } catch {
      return name
    }
  }
}
