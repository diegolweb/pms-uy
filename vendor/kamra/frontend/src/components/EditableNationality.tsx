import { useEffect, useId, useState } from "react"
import { saveGuestProfile } from "../lib/api"
import { serverError } from "../lib/resource"
import { Button } from "./ui/button"
import { t as translate, useTIn } from "../lib/i18n"
import { nationalityName, normalizeNationality } from "../lib/nationalities"
import NationalityInput from "./NationalityInput"
import NationalityList from "./NationalityList"

const inputCls =
  "rounded-lg border border-zinc-300 bg-white px-2 py-1 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

/** Inline nationality edit - updates the Guest profile (shown on folio & GRC). */
export default function EditableNationality(props: {
  guestId: string
  value: string | null
  onSaved?: (nationality: string) => void
  /** inline: folio fact row; row: GRC label/value layout */
  variant?: "inline" | "row"
  /** the card's, when it is not the desk's (useTIn) */
  lang?: string
}) {
  const { lang, t } = useTIn(props.lang)
  const listId = useId()
  const variant = props.variant ?? "inline"
  const displayed = nationalityName(props.value, lang) || "-"
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState(props.value ?? "")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!editing) setVal(props.value ?? "")
  }, [props.value, editing])

  async function save() {
    const next = normalizeNationality(val)
    if (!next) return
    setBusy(true)
    setError(null)
    try {
      await saveGuestProfile(props.guestId, { nationality: next })
      props.onSaved?.(next)
      setEditing(false)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  function startEdit() {
    setVal(props.value ?? "")
    setError(null)
    setEditing(true)
  }

  const editor = editing ? (
    <span className="flex flex-wrap items-center gap-1 print:hidden">
      <NationalityInput
        className={inputCls}
        value={val}
        onChange={setVal}
        placeholder={translate("Nationality")}
        list={listId}
      />
      <NationalityList id={listId} />
      <Button
        variant="outline"
        className="!px-2 !py-1 text-xs"
        disabled={busy || !val.trim()}
        onClick={save}
      >
        {busy ? "…" : translate("Save")}
      </Button>
      <button
        type="button"
        className="text-xs text-zinc-400"
        disabled={busy}
        onClick={() => setEditing(false)}
      >
        ✕
      </button>
      {error && <span className="text-xs text-rose-600">{translate(error)}</span>}
    </span>
  ) : (
    <span className="font-medium">
      <span className="print:inline">{displayed}</span>
      <button
        type="button"
        className="ml-2 text-xs font-medium text-brand-700 hover:underline print:hidden"
        onClick={startEdit}
      >{translate("edit")}</button>
    </span>
  )

  if (variant === "row") {
    return (
      <div className="flex border-b border-zinc-200 py-1.5 text-sm">
        <span className="w-40 shrink-0 text-zinc-500">{t("Nationality")}</span>
        {editor}
      </div>
    )
  }

  return editor
}
