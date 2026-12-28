/*  The guest profile's Documents card: the ID type, number, place of issue,
    dates, the scan, and the address proof, with whether the papers are
    already on file, still valid, and have been used on earlier stays, so
    the desk reuses them instead of asking again. Edits go to the Guest
    record. Everything here is a warning or a record: it never blocks a
    check-in. Data from kamra.api.guest_journey (documents). */

import { useEffect, useRef, useState } from "react"
import { Camera, FileX2, ImageOff, Loader2, ScanLine, ShieldCheck, Trash2, Upload, UserRound } from "lucide-react"
import { guestFile, idDocumentImage, removeGuestFile, saveGuestFile, saveGuestProfile, type GuestFileKind } from "../lib/api"
import { copyNotice, printScan, scanFailure, scanLabel, useDeskScanner, type Scan, type ScanKind } from "../lib/deskScanner"
import { serverError } from "../lib/resource"
import { findCountry, useCountries } from "../lib/countries"
import { useT, t as translate } from "../lib/i18n"
import { useLocale } from "../lib/money"
import { cn } from "../lib/utils"
import { shownDate } from "../lib/shownDates"
import { Badge } from "./ui/badge"
import { Button } from "./ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "./ui/card"
import CameraCapture from "./CameraCapture"
import CountryInput from "./CountryInput"
import DocumentImage, { isPdf } from "./DocumentImage"


export interface GuestDocs {
  id: {
    type: string | null
    number: string | null
    /** the country that issued it and the Guest field that keeps it, where the
        tax or the invoice goes by it; null elsewhere */
    country?: string | null
    country_field?: string | null
    place_of_issue: string | null
    issue_date: string | null
    expiry_date: string | null
    status: "none" | "valid" | "expiring" | "expired"
    on_file: boolean
    scan_reservation: string | null
    scan_on: string | null
    /** an image kept on the profile itself */
    file: boolean
  }
  address_proof: { on_file: boolean }
  photo: boolean
  /** which picture each document is, to delete that one */
  pictures?: { id: string | null; address: string | null; scan: string | null }
  used: { count: number; last_on: string | null; last_reservation: string | null }
  retention: "Store" | "Verify & Discard" | null
}

const label = "mb-1 block text-xs font-medium uppercase tracking-wider text-zinc-400"
const input =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

export default function GuestDocuments({ guestId, guestName, docs, onSaved }: {
  guestId: string
  guestName: string
  docs: GuestDocs
  onSaved: () => void
}) {
  const { t, lang } = useT()
  const idTypes = useLocale().id_types
  const id = docs.id
  const [type, setType] = useState(id.type ?? "")
  const [number, setNumber] = useState(id.number ?? "")
  const [country, setCountry] = useState(id.country ?? "")
  const [place, setPlace] = useState(id.place_of_issue ?? "")
  const [issued, setIssued] = useState(id.issue_date ?? "")
  const [expires, setExpires] = useState(id.expiry_date ?? "")
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [scan, setScan] = useState<string | null>(null)
  const [scanBusy, setScanBusy] = useState(false)
  // saving starts this card over: the scan under way ends first
  const { scanning } = useDeskScanner()

  const dirty =
    type !== (id.type ?? "") || number !== (id.number ?? "") || country !== (id.country ?? "") || place !== (id.place_of_issue ?? "") ||
    issued !== (id.issue_date ?? "") || expires !== (id.expiry_date ?? "")

  const countryField = id.country_field
  const countries = useCountries(!!countryField)

  async function save() {
    // typed, not picked: the server only takes a country's exact name
    const found = findCountry(countries, country, lang)
    const picked = found?.name ?? country.trim()
    if (picked && countries.length && !found) {
      setErr(t("Pick the country that issued the guest's document."))
      return
    }
    setBusy(true)
    try {
      await saveGuestProfile(guestId, {
        id_type: type, id_number: number, id_place_of_issue: place,
        id_issue_date: issued || null, id_expiry_date: expires || null,
        ...(countryField ? { [countryField]: picked || null } : {}),
      })
      setErr(null)
      onSaved()
    } catch (e) { setErr(serverError(e)) } finally { setBusy(false) }
  }

  async function viewScan() {
    if (!id.scan_reservation) return
    setScanBusy(true)
    try {
      setScan((await idDocumentImage(id.scan_reservation)).data)
      setErr(null)
    } catch (e) { setErr(serverError(e)) } finally { setScanBusy(false) }
  }

  // a property on Verify & Discard keeps no ID images on the profile
  const keepsIds = docs.retention !== "Verify & Discard"

  const status = {
    none: { tone: "zinc", text: t("No ID on file") },
    valid: { tone: "green", text: t("ID on file") },
    expiring: { tone: "amber", text: t("Expires {date}", { date: shownDate(id.expiry_date) }) },
    expired: { tone: "rose", text: t("Expired {date}", { date: shownDate(id.expiry_date) }) },
  }[id.status] as { tone: "zinc" | "green" | "amber" | "rose"; text: string }

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("Documents")}</CardTitle>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge tone={status.tone}>{translate(status.text)}</Badge>
          {docs.used.count > 0 && (
            <Badge tone="brand">
              {docs.used.count === 1
                ? t("Used on 1 earlier stay")
                : t("Used on {n} earlier stays", { n: docs.used.count })}
              {docs.used.last_on ? ` · ${t("last {date}", { date: shownDate(docs.used.last_on) })}` : ""}
            </Badge>
          )}
          <Badge tone={docs.address_proof.on_file ? "green" : "zinc"}>
            {docs.address_proof.on_file ? t("Address proof on file") : t("No address proof")}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="block text-sm">
            <span className={label}>{t("Document type")}</span>
            <input list="guest-id-types" className={input} value={type}
              onChange={(e) => setType(e.target.value)} />
            <datalist id="guest-id-types">
              {idTypes.map((x) => <option key={x} value={x} />)}
            </datalist>
          </label>
          <label className="block text-sm">
            <span className={label}>{t("ID number")}</span>
            <input className={input} value={number} onChange={(e) => setNumber(e.target.value)} />
          </label>
          {countryField && (
            <label className="block text-sm">
              <span className={label}>{t("Country of the document")}</span>
              <CountryInput list="guest-document-countries" className={input} countries={countries}
                value={country} onChange={setCountry}
                unknown={t("Pick the country that issued the guest's document.")} />
            </label>
          )}
          <label className="block text-sm">
            <span className={label}>{t("Place of issue")}</span>
            <input className={input} value={place} onChange={(e) => setPlace(e.target.value)} />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block text-sm">
              <span className={label}>{t("Date of issue")}</span>
              <input type="date" className={input} value={issued} onChange={(e) => setIssued(e.target.value)} />
            </label>
            <label className="block text-sm">
              <span className={label}>{t("Date of expiry")}</span>
              <input type="date" className={cn(input, id.status === "expired" && "border-rose-300")}
                value={expires} min={issued || undefined} onChange={(e) => setExpires(e.target.value)} />
            </label>
          </div>
        </div>

        {/* the photo and the proofs themselves, or the plain "none" the desk can act on */}
        <div className="flex flex-wrap gap-3">
          <ImageTile guestId={guestId} kind="photo" has={docs.photo} facing="user"
            label={t("Photo")} empty={<><UserRound className="size-6" aria-hidden />{t("No photo (optional)")}</>}
            onChanged={onSaved} />
          {!docs.id.file && id.scan_reservation ? (
            scan ? (
              <DocumentImage src={scan} alt={t("ID scan")} className="h-28 rounded-lg border border-zinc-200 object-cover"
                kept={{ kind: "id", person: guestName, reservation: id.scan_reservation, file: docs.pictures?.scan }}
                onDeleted={() => { setScan(null); onSaved() }} />
            ) : (
              <button type="button" onClick={viewScan} disabled={scanBusy}
                className="flex h-28 w-44 flex-col items-center justify-center gap-1 rounded-lg border border-dashed border-brand-400 bg-brand-50/40 text-xs font-medium text-brand-700 hover:bg-brand-50">
                <ShieldCheck className="size-6" aria-hidden />
                {scanBusy ? t("Opening…") : t("View ID scan")}
                {id.scan_on ? <span className="font-normal text-zinc-500">{shownDate(id.scan_on)}</span> : null}
              </button>
            )
          ) : (
            <ImageTile guestId={guestId} kind="id" has={docs.id.file} file={docs.pictures?.id} facing="environment" scans={{ nombre: guestName, tipo: "documento" }} canStore={keepsIds}
              label={t("ID proof")} empty={<><ImageOff className="size-6" aria-hidden />{t("No ID proof")}</>}
              onChanged={onSaved} />
          )}
          <ImageTile guestId={guestId} kind="address" has={docs.address_proof.on_file} file={docs.pictures?.address} facing="environment" scans={{ nombre: guestName, tipo: "domicilio" }} canStore={keepsIds}
            label={t("Address proof")} empty={<><FileX2 className="size-6" aria-hidden />{t("No address proof")}</>}
            onChanged={onSaved} />
        </div>

        {docs.retention === "Verify & Discard" && (
          <p className="rounded-lg bg-zinc-50 px-3 py-2 text-xs text-zinc-600">
            {t("This property deletes ID scans at checkout and keeps only the last 4 digits. The profile keeps the type, dates and that the ID was verified. Ask for the ID again on a new stay.")}
          </p>
        )}
        {err && <p className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{translate(err)}</p>}
        <Button variant="outline" disabled={busy || scanning || !dirty} onClick={save}>
          {busy ? t("Saving…") : t("Save documents")}
        </Button>
      </CardContent>
    </Card>
  )
}

/** One picture slot on the card: shows what is on file, and lets the desk
 *  scan a new document (on a phone or a tablet, take it with the camera; a
 *  person's photo, always with the camera), or upload one. The photo is removed
 *  here; a document, by an admin and from its picture in large. */
function ImageTile({ guestId, kind, has, file, label, empty, facing, scans, canStore = true, onChanged }: {
  guestId: string
  kind: GuestFileKind
  has: boolean
  file?: string | null
  label: string
  empty: React.ReactNode
  facing: "user" | "environment"
  /** a document the desk's scanner can read; a person's photo is not one */
  scans?: { nombre: string; tipo: ScanKind }
  canStore?: boolean
  onChanged: () => void
}) {
  const { t } = useT()
  const [src, setSrc] = useState<string | null>(null)
  const [camera, setCamera] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const scanner = useDeskScanner()
  const [scanning, setScanning] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!has) { setSrc(null); return }
    let live = true
    guestFile(guestId, kind).then((r) => { if (live) setSrc(r.is_image || isPdf(r.data) ? r.data : null) }).catch(() => {})
    return () => { live = false }
  }, [guestId, kind, has])

  async function save(data: string, scan?: Scan) {
    setBusy(true)
    try {
      await saveGuestFile(guestId, kind, data)
      if (scan) printScan(scan)
      setSrc(data); setErr(null); setCamera(false); setNotice(scan ? copyNotice(scan) : null)
      onChanged()
    } catch (e) { setErr(serverError(e)) } finally { setBusy(false) }
  }

  async function scanIt() {
    if (!scans) return
    setScanning(true); setErr(null); setNotice(null)
    try {
      const s = await scanner.scan(scans)
      setScanning(false)
      await save(s.data, s)
    } catch (e) { setErr(scanFailure(e)) } finally { setScanning(false) }
  }

  function pick(f: File | undefined) {
    if (!f) return
    const r = new FileReader()
    r.onload = () => void save(String(r.result))
    r.readAsDataURL(f)
  }

  async function remove() {
    setBusy(true)
    try {
      await removeGuestFile(guestId, kind)
      setSrc(null); setErr(null)
      onChanged()
    } catch (e) { setErr(serverError(e)) } finally { setBusy(false) }
  }

  return (
    <div className="w-44">
      <div className="mb-1 text-xs font-medium uppercase tracking-wider text-zinc-400">{translate(label)}</div>
      {src ? (
        <DocumentImage src={src} alt={translate(label)} className="h-28 w-44 rounded-lg border border-zinc-200 object-cover"
          kept={scans && kind !== "photo" ? { kind, person: scans.nombre, guest: guestId, file } : undefined}
          onDeleted={() => { setSrc(null); setErr(null); setNotice(null); onChanged() }} />
      ) : (
        <div className={cn("flex h-28 w-44 flex-col items-center justify-center gap-1 rounded-lg border border-dashed text-xs",
          has ? "border-emerald-300 bg-emerald-50/50 text-emerald-700" : "border-zinc-300 bg-zinc-50 text-zinc-400")}>
          {has ? <><ShieldCheck className="size-6" aria-hidden />{t("On file")}</> : translate(empty)}
        </div>
      )}
      {canStore && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1">
          {!scanner.desk || !scans ? (
            <button type="button" disabled={busy} onClick={() => setCamera(true)}
              className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-xs font-medium text-brand-700 hover:bg-brand-50 disabled:opacity-40">
              <Camera className="size-3.5" />{t("Take photo")}
            </button>
          ) : scanner.available && (
            <button type="button" disabled={busy || scanner.scanning} onClick={() => void scanIt()}
              className={cn("inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-start text-xs font-medium text-brand-700 hover:bg-brand-50",
                !scanning && "disabled:opacity-40")}>
              {scanning ? <Loader2 className="size-3.5 shrink-0 animate-spin" /> : <ScanLine className="size-3.5 shrink-0" />}
              {scanLabel(scanning, has || !!src)}
            </button>
          )}
          <button type="button" disabled={busy || scanning} onClick={() => fileRef.current?.click()}
            className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-xs font-medium text-zinc-600 hover:bg-zinc-100 disabled:opacity-40">
            <Upload className="size-3.5" />{t("Upload")}
          </button>
          {has && kind === "photo" && (
            <button type="button" disabled={busy || scanning} onClick={remove} aria-label={t("Remove")} title={t("Remove")}
              className="ms-auto rounded-md p-1 text-zinc-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40">
              <Trash2 className="size-3.5" />
            </button>
          )}
          <input ref={fileRef} type="file" accept="image/jpeg,image/png" className="hidden"
            onChange={(e) => { pick(e.target.files?.[0]); e.target.value = "" }} />
        </div>
      )}
      {err && <p className="mt-1 text-xs text-rose-700">{translate(err)}</p>}
      {notice && !err && <p className="mt-1 text-xs text-amber-800">{notice}</p>}
      {camera && (
        <CameraCapture title={translate(label)} facing={facing} frame={kind === "photo" ? undefined : "document"}
          onUse={(d) => void save(d)} onClose={() => setCamera(false)}
          onUpload={() => { setCamera(false); fileRef.current?.click() }} />
      )}
    </div>
  )
}

/** The guest's photo for the profile header, or their initial. */
export function GuestAvatar({ guestId, has, initial }: { guestId: string; has: boolean; initial: string }) {
  const [src, setSrc] = useState<string | null>(null)
  useEffect(() => {
    if (!has) { setSrc(null); return }
    let live = true
    guestFile(guestId, "photo").then((r) => { if (live) setSrc(r.data) }).catch(() => {})
    return () => { live = false }
  }, [guestId, has])
  return src ? (
    <DocumentImage src={src} alt={translate("Photo")} className="size-14 rounded-2xl object-cover" />
  ) : (
    <div className="flex size-14 items-center justify-center rounded-2xl bg-brand-50 text-xl font-semibold text-brand-700">
      {initial}
    </div>
  )
}
