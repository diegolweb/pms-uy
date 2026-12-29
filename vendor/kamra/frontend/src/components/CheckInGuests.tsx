/*  Everyone on the booking, one card each, at the check-in ID step.

    The booking says how many adults and children are coming, so the desk
    sees that many cards: the main guest first, then one per extra guest.
    Each card takes the person's photo, a picture of their ID (on the desk's
    computer, from its scanner or a file; else from the camera), and the ID
    details, typed or read by a code reader (IdScan). A child is kept by name
    and age only, unless the country's register needs their ID. */

import { useImperativeHandle, useRef, useState, type Ref } from "react"
import { Camera, Check, IdCard, Loader2, ScanLine, Upload, UserRound } from "lucide-react"
import { call, type StayDocument } from "../lib/api"
import { copyNotice, printScan, scanFailure, scanLabel, useDeskScanner } from "../lib/deskScanner"
import { serverError } from "../lib/resource"
import { useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"
import CameraCapture from "./CameraCapture"
import DocumentImage, { StoredDocument } from "./DocumentImage"
import { toDownscaledDataUrl } from "./IdDocumentField"
import IdScan, { type IdRead } from "./IdScan"
import ChangeGuestDialog from "./ChangeGuestDialog"
import NationalityInput from "./NationalityInput"
import NationalityList from "./NationalityList"
import { normalizeNationality } from "../lib/nationalities"
import { shownDate } from "../lib/shownDates"
import { ageOn, hotelToday } from "../lib/stay"

export interface GuestOccupant {
  row: string
  full_name: string
  age: number | null
  date_of_birth?: string | null
  /** the age the guest gave online, for the desk to confirm */
  guest_stated_age?: number | null
  gender?: string | null
  nationality?: string | null
  id_type?: string | null
  id_number?: string | null
  has_id: boolean
  exempt: boolean
  has_photo?: boolean
}

/** An ID just scanned or uploaded, and what to say of its copy. */
export interface ShownScan { data: string; notice: string | null }

interface Draft {
  row?: string
  full_name: string
  age: string
  birth: string
  gender: string
  nationality: string
  id_type: string
  id_number: string
  has_id: boolean
  has_photo: boolean
  stated: number | null
}

const draft = (o?: GuestOccupant): Draft => ({
  row: o?.row,
  full_name: o?.full_name ?? "",
  age: o?.age != null ? String(o.age) : "",
  birth: o?.date_of_birth ?? "",
  gender: o?.gender ?? "",
  nationality: o?.nationality ?? "",
  id_type: o?.id_type ?? "",
  id_number: o?.id_number ?? "",
  has_id: !!o?.has_id,
  has_photo: !!o?.has_photo,
  stated: o?.guest_stated_age ?? null,
})

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-2.5 py-2 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

/** For the step that holds the cards: what is typed in them is not lost on leaving. */
export interface GuestsDraft {
  dirty: boolean
  /** Saves the cards and says why not when it cannot; the caller reads the booking again. */
  save: () => Promise<string | null>
}

type Shot = { who: "main" } | { who: number; kind: "id" | "photo" }

export default function CheckInGuests({ reservation, guest, guestName, guestPhone, onlineCheckIn, guestHasPhoto,
  adults, children, occupants, scans, documents, onScan, idTypes, onChanged, onMainRead: fillMain, ref }: {
  reservation: string
  guest: string | null
  guestName: string
  guestPhone?: string | null
  onlineCheckIn?: boolean
  guestHasPhoto: boolean
  adults: number
  children: number
  occupants: GuestOccupant[]
  /** the documents scanned now, by row, to show them */
  scans: Record<string, ShownScan>
  /** the ones already on file */
  documents?: StayDocument[]
  onScan: (row: string, scan: ShownScan | null) => void
  idTypes: string[]
  onChanged: () => void
  /** a scan of the main guest's ID fills the details form; it saves with it */
  onMainRead: (r: IdRead) => void
  ref?: Ref<GuestsDraft>
}) {
  const { t } = useT()
  const loc = useLocale()
  const others = Math.max(occupants.length, (adults || 1) + (children || 0) - 1)
  const [rows, setRows] = useState<Draft[]>(() =>
    Array.from({ length: others }, (_, i) => draft(occupants[i])))
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [scanning, setScanning] = useState<"main" | number | null>(null)
  const [mainRead, setMainRead] = useState<IdRead | null>(null)
  const [shot, setShot] = useState<Shot | null>(null)
  const [changingGuest, setChangingGuest] = useState(false)
  const scanner = useDeskScanner()
  const [scanningId, setScanningId] = useState<number | null>(null)

  const minor = (d: Draft) => d.age !== "" && Number(d.age) < loc.adult_age
  const homeChild = (d: Draft) => minor(d) &&
    (!d.nationality.trim() ||
      normalizeNationality(d.nationality).toLowerCase() === normalizeNationality(loc.default_nationality).toLowerCase())
  const noId = (d: Draft) => homeChild(d) && !["all", "optional"].includes(loc.minor_ids)

  function set(i: number, patch: Partial<Draft>) {
    setRows((r) => r.map((d, j) => (j === i ? { ...d, ...patch } : d)))
    setDirty(true)
  }

  async function busyDo(fn: () => Promise<unknown>) {
    setBusy(true)
    setErr(null)
    try {
      await fn()
    } catch (e) {
      setErr(scanFailure(e))
    } finally {
      setBusy(false)
    }
  }

  /** Keep the register; hands back the saved rows' ids in card order. */
  async function store(): Promise<(string | undefined)[]> {
    const named = rows.filter((d) => d.full_name.trim())
    const out = await call<{ rows: { row: string }[] }>("kamra.api.update_occupants", {
      reservation,
      occupants: named.map((d) => ({
        row: d.row, full_name: d.full_name.trim(), age: d.age === "" ? null : Number(d.age),
        date_of_birth: d.birth, gender: d.gender, nationality: normalizeNationality(d.nationality), id_type: d.id_type, id_number: d.id_number,
      })),
    })
    let k = 0
    const ids = rows.map((d) => (d.full_name.trim() ? out.rows[k++]?.row : undefined))
    setRows((r) => r.map((d, i) => ({ ...d, row: ids[i] ?? d.row })))
    setDirty(false)
    return ids
  }

  async function save() {
    const ids = await store()
    onChanged()
    return ids
  }

  useImperativeHandle(ref, () => ({
    dirty,
    save: async () => {
      // a new card without a name would be left out
      const nameless = rows.some((d) => !d.row && !d.full_name.trim()
        && (d.age || d.gender || d.nationality.trim() || d.id_type || d.id_number.trim()))
      if (nameless) return t("Type the guest's name first.")
      setBusy(true)
      try {
        await store()
        return null
      } catch (e) {
        return serverError(e)
      } finally {
        setBusy(false)
      }
    },
  }))

  function onMainRead(r: IdRead) {
    setScanning(null)
    setMainRead(r)
    fillMain(r)
  }

  function onOtherRead(i: number, r: IdRead) {
    setScanning(null)
    set(i, {
      full_name: r.full_name || rows[i].full_name,
      age: r.age != null ? String(r.age) : rows[i].age,
      birth: r.date_of_birth ?? rows[i].birth,
      gender: r.gender ?? rows[i].gender,
      nationality: r.nationality ?? rows[i].nationality,
      id_type: r.id_type, id_number: r.id_number,
    })
  }

  async function takeShot(data: string) {
    const s = shot
    setShot(null)
    if (s) await busyDo(() => keep(s, data))
  }

  async function keep(s: Shot, data: string, notice: string | null = null) {
    if (s.who === "main") {
      if (!guest) throw new Error(t("This booking has no guest profile."))
      await call("kamra.guest_documents.save_guest_file", { guest, kind: "photo", data })
      onChanged()
      return
    }
    const i = s.who
    // the check-in is read again only once the picture is in: a new guest's
    // card starts over then, and what went wrong would go with it
    const row = dirty || !rows[i].row ? (await store())[i] : rows[i].row
    if (!row) throw new Error(t("Type the guest's name first."))
    await call("kamra.api.upload_occupant_id", { reservation, row, image: data, kind: s.kind })
    setRows((r) => r.map((d, j) => (j === i ? { ...d, ...(s.kind === "id" ? { has_id: true } : { has_photo: true }) } : d)))
    if (s.kind === "id" && scanner.desk) onScan(row, { data, notice })
    onChanged()
  }

  /** An admin deleted an extra guest's ID: what is typed in the cards stays. */
  function idDeleted(row: string) {
    setRows((r) => r.map((d) => (d.row === row ? { ...d, has_id: false } : d)))
    onScan(row, null)
    onChanged()
  }

  // a scan takes a while and the desk goes on typing: it is kept with the cards as they are when it ends
  const latest = useRef(keep)
  latest.current = keep

  const scanId = (i: number) => busyDo(async () => {
    setScanningId(i)
    try {
      const s = await scanner.scan({ nombre: rows[i].full_name.trim(), tipo: "documento" })
      setScanningId(null)
      await latest.current({ who: i, kind: "id" }, s.data, copyNotice(s))
      printScan(s)
    } finally {
      setScanningId(null)
    }
  })

  const uploadId = (i: number, file: File) => busyDo(async () => keep({ who: i, kind: "id" }, await toDownscaledDataUrl(file)))

  const total = 1 + rows.length

  return (
    <section className="space-y-3">
      <NationalityList id="checkin-guest-nationalities" />
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="text-sm font-semibold text-zinc-800">
          {t("Everyone staying ({n})", { n: total })}
        </h4>
        <span className="text-xs text-zinc-500">
          {t("{adults} adults, {children} children on the booking", { adults: adults || 1, children: children || 0 })}
        </span>
      </div>

      {/* main guest: the details form above edits them; here the photo and scan */}
      <div className="rounded-xl border border-zinc-200 bg-white p-3">
        <div className="flex flex-wrap items-center gap-2">
          <UserRound className="size-4 text-zinc-400" aria-hidden />
          <span className="min-w-0 flex-1 truncate text-sm font-semibold">{guestName}</span>
          <button type="button" className="text-xs text-brand-700 underline disabled:opacity-50"
            disabled={busy || scanner.scanning}
            onClick={() => setChangingGuest(true)}>{t("Not the right guest?")}</button>
          <PhotoButton has={guestHasPhoto} disabled={busy || !guest} onClick={() => setShot({ who: "main" })} />
          {!scanner.available && (
            <Button type="button" variant="outline" disabled={busy} onClick={() => setScanning("main")}>
              <ScanLine className="size-4" />{t("Scan ID")}
            </Button>
          )}
        </div>
        {scanning === "main" && (
          <div className="mt-2"><IdScan onRead={onMainRead} onClose={() => setScanning(null)} /></div>
        )}
        {mainRead && (
          <p className="mt-2 rounded-lg bg-emerald-50 px-3 py-2 text-xs text-emerald-900">
            {t("Read from the ID: {name}{dob}. Check it is the guest at the desk.", {
              name: mainRead.full_name || mainRead.id_number,
              dob: mainRead.date_of_birth ? ` · ${shownDate(mainRead.date_of_birth)}` : "",
            })}
          </p>
        )}
      </div>

      {rows.map((d, i) => (
        <div key={i} className="rounded-xl border border-zinc-200 bg-white p-3">
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <span className="flex-1 text-xs font-semibold uppercase tracking-wider text-zinc-500">
              {t("Guest {n}", { n: i + 2 })}
            </span>
            {!noId(d) && (
              <>
                <PhotoButton has={d.has_photo} disabled={busy || !d.full_name.trim()}
                  onClick={() => setShot({ who: i, kind: "photo" })} />
                {!scanner.desk ? (
                  <Button type="button" variant="outline" disabled={busy || !d.full_name.trim()}
                    onClick={() => setShot({ who: i, kind: "id" })}
                    title={t("Take a picture of this guest's ID")}>
                    {d.has_id ? <Check className="size-4 text-emerald-600" /> : <IdCard className="size-4" />}
                    {t("ID picture")}
                  </Button>
                ) : (
                  <>
                    {scanner.available && (
                      <Button type="button" variant="outline" disabled={busy || scanner.scanning || !d.full_name.trim()}
                        onClick={() => void scanId(i)} className={cn(scanningId === i && "disabled:opacity-100")}>
                        {scanningId === i ? <Loader2 className="size-4 animate-spin" />
                          : d.has_id ? <Check className="size-4 text-emerald-600" /> : <ScanLine className="size-4" />}
                        {scanLabel(scanningId === i, d.has_id)}
                      </Button>
                    )}
                    <UploadButton has={d.has_id && !scanner.available} disabled={busy || !d.full_name.trim()}
                      onPick={(f) => void uploadId(i, f)} />
                  </>
                )}
                {!scanner.available && (
                  <Button type="button" variant="outline" disabled={busy} onClick={() => setScanning(i)}>
                    <ScanLine className="size-4" />{t("Scan ID")}
                  </Button>
                )}
              </>
            )}
          </div>
          {scanning === i && (
            <div className="mb-2"><IdScan onRead={(r) => onOtherRead(i, r)} onClose={() => setScanning(null)} /></div>
          )}
          {d.row && scans[d.row] ? (
            <div className="mb-2">
              <DocumentImage src={scans[d.row].data} alt={t("Picture of the ID")}
                className="max-h-44 w-auto rounded-lg border border-zinc-200"
                kept={{ kind: "id", person: d.full_name, reservation, row: d.row, file: documents?.find((x) => x.row === d.row)?.file }}
                onDeleted={() => idDeleted(d.row!)} />
              {scans[d.row].notice && <p className="mt-1 text-xs font-medium text-amber-800">{scans[d.row].notice}</p>}
            </div>
          ) : documents?.filter((x) => d.row && x.row === d.row).map((x) => (
            <div key={x.file} className="mb-2">
              <StoredDocument reservation={reservation} doc={x} named={false} className="max-h-44 w-auto rounded-lg border border-zinc-200"
                onDeleted={() => idDeleted(d.row!)} />
            </div>
          ))}
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <input className={cn(inputCls, "col-span-2")} placeholder={t("Full name")} value={d.full_name}
              onChange={(e) => set(i, { full_name: e.target.value })} />
            <input className={inputCls} placeholder={t("Age")} inputMode="numeric" value={d.age}
              onChange={(e) => set(i, { age: e.target.value.replace(/\D/g, "").slice(0, 3) })} />
            <select className={inputCls} value={d.gender} onChange={(e) => set(i, { gender: e.target.value })}
              aria-label={t("Gender")}>
              <option value="">{t("Gender")}</option>
              {["Male", "Female", "Other"].map((g) => <option key={g} value={g}>{translate(g)}</option>)}
            </select>
            {noId(d) ? (
              <p className="col-span-2 self-center text-xs text-zinc-500 sm:col-span-4">
                {t("Child: name and age are enough, no ID needed.")}
              </p>
            ) : (
              <>
                <select className={inputCls} value={d.id_type} onChange={(e) => set(i, { id_type: e.target.value })}
                  aria-label={t("ID type")}>
                  <option value="">{t("ID type")}</option>
                  {idTypes.map((x) => <option key={x} value={x}>{translate(x)}</option>)}
                </select>
                <input className={inputCls} placeholder={t("ID number")} value={d.id_number} autoComplete="off"
                  onChange={(e) => set(i, { id_number: e.target.value })} />
                <NationalityInput className={cn(inputCls, "col-span-2")} placeholder={t("Nationality")}
                  value={d.nationality} list="checkin-guest-nationalities"
                  onChange={(nationality) => set(i, { nationality })} />
              </>
            )}
            {loc.guest_register && (
              <label className="col-span-2 flex items-center gap-2 text-xs text-zinc-500">
                <span className="shrink-0">{t("Date of birth")}</span>
                <input type="date" className={inputCls} value={d.birth} max={hotelToday()}
                  onChange={(e) => set(i, { birth: e.target.value, ...(ageOn(e.target.value) ? { age: ageOn(e.target.value) } : {}) })} />
              </label>
            )}
            {loc.guest_register && loc.guest_register_birth && !d.birth && (
              <p className="col-span-2 self-center text-xs text-amber-800">{t("Needed for the Ministry of the Interior.")}</p>
            )}
            {loc.minor_ids === "optional" && homeChild(d) && (
              <p className="col-span-2 self-center text-xs text-zinc-500">{t("Child: the check-in does not wait for the ID.")}</p>
            )}
          </div>
          {d.age === "" && d.stated != null && (
            <p className="mt-1 text-xs text-amber-700">
              {t("guest says age {v0}, not confirmed", { v0: String(d.stated) })}
            </p>
          )}
        </div>
      ))}

      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" disabled={busy}
          onClick={() => { setRows((r) => [...r, draft()]); setDirty(true) }}>
          {t("Add a guest")}
        </Button>
        {rows.length > 0 && (
          <Button type="button" disabled={busy || !dirty} onClick={() => void busyDo(save)}>
            {busy && scanningId === null && <Loader2 className="size-4 animate-spin" />}{t("Save guests")}
          </Button>
        )}
        {dirty && <span className="text-xs text-amber-700">{t("Not saved yet")}</span>}
      </div>
      {err && <p className="text-xs font-medium text-rose-700">{err}</p>}

      {shot && (
        <CameraCapture
          title={shot.who !== "main" && shot.kind === "id" ? translate("Picture of the ID") : translate("Guest photo")}
          facing={shot.who !== "main" && shot.kind === "id" ? "environment" : "user"}
          frame={shot.who !== "main" && shot.kind === "id" ? "document" : undefined}
          onUse={(data) => void takeShot(data)}
          onClose={() => setShot(null)}
        />
      )}
      {changingGuest && (
        <ChangeGuestDialog
          reservation={reservation}
          guestName={guestName}
          guestPhone={guestPhone}
          onlineCheckIn={onlineCheckIn}
          onClose={() => setChangingGuest(false)}
          onDone={() => {
            setChangingGuest(false)
            onChanged()
          }}
        />
      )}
    </section>
  )
}

/** The ID from a file, where the desk's computer has no camera for it. */
function UploadButton({ has, disabled, onPick }: { has: boolean; disabled: boolean; onPick: (f: File) => void }) {
  const { t } = useT()
  const file = useRef<HTMLInputElement>(null)
  return (
    <>
      <Button type="button" variant="outline" disabled={disabled} onClick={() => file.current?.click()}>
        {has ? <Check className="size-4 text-emerald-600" /> : <Upload className="size-4" />}
        {t("Upload")}
      </Button>
      <input ref={file} type="file" accept="image/jpeg,image/png" className="hidden"
        onChange={(e) => {
          const f = e.target.files?.[0]
          e.target.value = ""
          if (f) onPick(f)
        }} />
    </>
  )
}

function PhotoButton({ has, disabled, onClick }: { has: boolean; disabled: boolean; onClick: () => void }) {
  const { t } = useT()
  return (
    <Button type="button" variant="outline" disabled={disabled} onClick={onClick}
      title={t("Take the guest's photo")}>
      {has ? <Check className="size-4 text-emerald-600" /> : <Camera className="size-4" />}
      {t("Photo")}
    </Button>
  )
}
