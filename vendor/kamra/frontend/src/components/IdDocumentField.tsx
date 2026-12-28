import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { Camera, Check, IdCard, Loader2, RefreshCw, ScanLine, TriangleAlert, Upload } from "lucide-react"
import { call } from "../lib/api"
import { copyNotice, printScan, scanFailure, scanLabel, useDeskScanner, type ScanRequest } from "../lib/deskScanner"
import { Button } from "./ui/button"
import DocumentImage from "./DocumentImage"
import type { KeptDocument } from "../lib/api"
import { cn } from "../lib/utils"
import { t as translate, useUILanguage } from "../lib/i18n"

/* Capture a photo of a guest's ID.
 *
 * Deliberately does NOT use lib/api.ts `uploadFile()`. That helper hardcodes
 * is_private="0" and sends no doctype/docname, so whatever it uploads lands on
 * a public, guessable /files/ URL attached to nothing. That is fine for a menu
 * photo and catastrophic for an Aadhaar card. This posts a data URL to a
 * token- or role-gated Kamra endpoint that forces is_private=1 instead.
 *
 * One component, two callers: the guest's check-in page passes
 * kamra.public_api.precheckin_upload_id + a token, the desk passes
 * kamra.api.upload_id_document + a reservation. Mirrors the backend, where
 * both gates land in the same storage helper.
 *
 * `scan` (the desk only): on a computer, "Scan" next to "Upload" where there is
 * a scanner, else "Upload" alone. The scan goes to the same endpoint as a file,
 * as the scanner made it. On a tablet or a phone the single button stays, and
 * the device's own camera opens through `capture`.
 */

const MAX_EDGE = 1600
const QUALITY = 0.8

/** Downscale before upload. This is a UX measure, not a security one - a 12MB
 *  phone photo over hotel wifi is a failed check-in. The server re-encodes and
 *  trusts nothing that arrives from here. */
export async function toDownscaledDataUrl(file: File): Promise<string> {
  const bitmap = await createImageBitmap(file)
  const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
  const canvas = document.createElement("canvas")
  canvas.width = Math.round(bitmap.width * scale)
  canvas.height = Math.round(bitmap.height * scale)
  const ctx = canvas.getContext("2d")
  if (!ctx) throw new Error("Couldn't read that photo. Please try again.")
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
  bitmap.close?.()
  return canvas.toDataURL("image/jpeg", QUALITY)
}

export function IdDocumentField({
  method, params, uploaded, onUploaded, label = "Add a photo of your ID", hint, scan, preview: shows = true, stored, kept, onDeleted,
}: {
  /** Whitelisted method: the guest's token endpoint or the desk's. */
  method: string
  /** Everything but `data` - a token, or a reservation. */
  params: Record<string, unknown>
  /** Server-side truth: has this booking already got one? */
  uploaded: boolean
  /** The picture just saved, for a caller that shows it itself. */
  onUploaded: (data: string) => void
  label?: string
  hint?: string
  /** The desk's own screens: whose document the scanner reads. Never the guest's page. */
  scan?: ScanRequest
  /** false: the caller shows the picture. */
  preview?: boolean
  /** The one already on file, shown until another is taken here. */
  stored?: ReactNode
  /** The desk's own screens: which document the one just taken is, for the admin to delete it. */
  kept?: KeptDocument
  onDeleted?: () => void
}) {
  useUILanguage()
  const scanner = useDeskScanner()
  const desk = !!scan && scanner.desk
  const fileRef = useRef<HTMLInputElement>(null)
  const [preview, setPreview] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [scanning, setScanning] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)

  /** The one way in, from a file or from the scanner. */
  const send = useCallback(async (read: () => Promise<string>) => {
    setBusy(true)
    setErr(null)
    setNotice(null)
    try {
      const data = await read()
      await call(method, { ...params, data })
      // Kept only for this session: Frappe refuses a Guest session any private
      // file, so after a reload the guest sees "received", never the image.
      setPreview(data)
      onUploaded(data)
      return true
    } catch (e) {
      setErr(e instanceof Error ? translate(e.message) : String(e))
      return false
    } finally {
      setBusy(false)
      if (fileRef.current) fileRef.current.value = ""
    }
  }, [method, params, onUploaded])

  const pick = useCallback((file: File | undefined) => {
    if (file) void send(() => toDownscaledDataUrl(file))
  }, [send])

  async function scanIt(request: ScanRequest) {
    setScanning(true)
    setErr(null)
    setNotice(null)
    try {
      const s = await scanner.scan(request)
      setScanning(false)
      if (await send(async () => s.data)) printScan(s)
      setNotice(copyNotice(s))
    } catch (e) {
      setErr(scanFailure(e))
    } finally {
      setScanning(false)
    }
  }

  // deleted from the caller's own picture: the one taken here is not there either
  useEffect(() => { if (!uploaded) setPreview(null) }, [uploaded])

  const have = uploaded || !!preview

  return (
    <div>
      <input
        ref={fileRef}
        type="file"
        accept="image/jpeg,image/png"
        capture="environment"
        className="hidden"
        onChange={(e) => void pick(e.target.files?.[0])}
      />

      {shows && preview && (
        <div className="mb-2">
          <DocumentImage src={preview} alt={translate("Your ID")}
            className="max-h-44 w-auto rounded-lg border border-zinc-200"
            kept={kept} onDeleted={() => { setPreview(null); setNotice(null); onDeleted?.() }} />
        </div>
      )}
      {shows && !preview && stored && <div className="mb-2">{stored}</div>}

      {/* wraps: the buttons drop to their own row when they don't fit beside the
          title, never squeeze it under them (68P) */}
      <div className={cn("flex flex-wrap items-center gap-3 rounded-lg border p-3",
        have ? "border-emerald-300 bg-emerald-50/60" : "border-zinc-300 bg-white")}>
        {have ? (
          <Check className="size-5 shrink-0 text-emerald-600" />
        ) : desk ? (
          <IdCard className="size-5 shrink-0 text-zinc-400" />
        ) : (
          <Camera className="size-5 shrink-0 text-zinc-400" />
        )}
        <div className="min-w-0 flex-[1_1_12rem]">
          <div className={cn("text-sm font-semibold",
            have ? "text-emerald-800" : "text-zinc-700")}>
            {have ? translate("ID photo received") : translate(label)}
          </div>
          {hint && !have && <div className="mt-0.5 text-xs text-zinc-500">{translate(hint)}</div>}
        </div>
        {scan && desk && !busy ? (
          <div className="ml-auto flex flex-wrap justify-end gap-2">
            {scanner.available && (
              <Button type="button" variant="outline" disabled={scanner.scanning} onClick={() => void scanIt(scan)}
                className={cn(scanning && "disabled:opacity-100")}>
                {scanning ? <Loader2 className="size-4 animate-spin" /> : <ScanLine className="size-4" />}
                {scanLabel(scanning, have)}
              </Button>
            )}
            <Button type="button" variant="outline" disabled={scanning} onClick={() => fileRef.current?.click()}>
              <Upload className="size-4" />{translate("Upload")}
            </Button>
          </div>
        ) : (
          <Button type="button" variant="outline" disabled={busy}
            onClick={() => fileRef.current?.click()} className="ml-auto shrink-0">
            {busy ? <Loader2 className="size-4 animate-spin" />
              : have ? <RefreshCw className="size-4" />
                : <Camera className="size-4" />}
            {busy ? translate("Uploading") : have ? translate("Replace") : translate("Add photo")}
          </Button>
        )}
      </div>

      {err && (
        <div className="mt-2 flex items-start gap-1.5 rounded-lg border border-rose-300 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700">
          <TriangleAlert className="mt-px size-3.5 shrink-0" />{translate(err)}
        </div>
      )}
      {notice && !err && (
        <p className="mt-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-900">{notice}</p>
      )}
    </div>
  )
}
