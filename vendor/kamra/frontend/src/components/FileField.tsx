import { useRef, useState } from "react"
import { FileText, Upload } from "lucide-react"

import { uploadFile } from "../lib/api"
import { useT } from "../lib/i18n"
import { serverError } from "../lib/resource"
import { Button } from "./ui/button"

/** A private file of a record (a PDF or a photo): see it, change it, take it
 *  off. The form saves its address; Frappe ties the file to the record. */
export default function FileField({ label, value, onChange, attach }: {
  label: string
  value: string
  onChange: (url: string) => void
  attach: { doctype?: string; docname?: string; fieldname: string }
}) {
  const { t } = useT()
  const input = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function pick(file: File | undefined) {
    if (!file) return
    setBusy(true)
    setError(null)
    try {
      onChange(await uploadFile(file, { ...attach, isPrivate: true }))
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
      if (input.current) input.current.value = ""
    }
  }

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2">
        {/^\/(private\/)?files\//.test(value) && (
          <a href={value} target="_blank" rel="noreferrer"
            className="inline-flex items-center gap-1.5 text-sm font-medium text-brand-700 hover:underline">
            <FileText className="size-4" aria-hidden />
            {t("View")}
          </a>
        )}
        <input ref={input} type="file" className="hidden" accept="application/pdf,image/*" aria-label={label}
          onChange={(e) => void pick(e.target.files?.[0])} />
        <Button variant="outline" disabled={busy} onClick={() => input.current?.click()}>
          <Upload className="size-4" aria-hidden />
          {busy ? t("Uploading…") : value ? t("Replace") : t("Attach")}
        </Button>
        {value && <Button variant="ghost" disabled={busy} onClick={() => onChange("")}>{t("Take off")}</Button>}
      </div>
      {error && <p className="mt-1 text-xs text-rose-600">{t(error)}</p>}
    </div>
  )
}
