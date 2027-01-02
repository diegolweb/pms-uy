import { useCallback, useEffect, useRef, useState } from "react"
import {
  Camera, ArrowLeft, BedDouble, CalendarCheck, IdCard, Loader2, Plus, Printer, Receipt, ScanLine, Trash2, Upload } from "lucide-react"
import { Link, useLocation, useParams } from "react-router-dom"
import { call, getCurrentProperty, type StayDocument } from "../lib/api"
import DocumentImage, { StoredDocument } from "../components/DocumentImage"
import EditableNationality from "../components/EditableNationality"
import NationalityInput from "../components/NationalityInput"
import { Button } from "../components/ui/button"
import { chargesTax, likelyNationality, taxLabel, useLocale, fmtAmount, withCur } from "../lib/money"
import { nationalityName } from "../lib/nationalities"
import { serverError } from "../lib/resource"
import { useAuth } from "../lib/auth"
import { reservationPath } from "../lib/routing"
import { useChangedHere } from "../lib/realtime"
import { useT, useTIn, t as translate, useUILanguage } from "../lib/i18n"
import { cn } from "../lib/utils"
import { otaPlatform } from "../lib/otaPlatform"
import { listDate, listStamp } from "../lib/localDates"
import RoomChangeDialog from "../components/RoomChangeDialog"
import GuestCardDigits, { type GuestCard } from "../components/GuestCardDigits"
import { copyNotice, printScan, scanFailure, scanLabel, useDeskScanner } from "../lib/deskScanner"


/** Printable Guest Registration Card (GRC) - sign at check-in. The card, in the
 *  language of the guest who signs it; the desk's tools around it, in the desk's. */

interface Occupant {
  row?: string | null
  id_file?: string | null
  full_name: string
  age: number | null
  gender: string | null
  nationality: string | null
  id_type: string | null
  id_number: string | null
  phone: string | null
  /** "YYYY-MM-DD HH:MM:SS"; guests sharing a room can arrive and leave apart */
  arrived_at?: string | null
  left_at?: string | null
}

interface Grc {
  /** the booking's language, else the hotel's */
  language: string
  property: {
    property_name: string
    logo_url: string | null
    address: string
    gstin: string | null
    tax_id_label?: string
    phone: string | null
    checkin_time: string
    checkout_time: string
  }
  readiness?: {
    id_on_file: boolean
    address_on_file: boolean
    occupants: number
    pax: number
    precheckin_status: string
    signed: boolean
  }
  signature?: string | null
  /** signed on the desk's screen at check-in, not online */
  signed_at_desk?: boolean
  /** whose ID the card lets the hotel copy (kamra.guest_card.copies): nobody's (0: signed online, or before it said
   *  so), the guest's (1), or theirs and that of who stays with them (2) */
  copy: 0 | 1 | 2
  /** the card of their own the guest paid with, which they declare above their signature */
  guest_card?: GuestCard | null
  tax_label?: string
  reservation: {
    name: string
    status?: string
    room_number?: string | null
    room_type_name?: string | null
    room: string
    room_type: string
    check_in_date: string
    actual_check_in?: string | null
    actual_check_out?: string | null
    check_out_date: string
    planned_check_in_time?: string | null
    planned_check_out_time?: string | null
    nights: number
    adults: number
    children: number
    rate_total: number
    advance_paid: number
    company: string | null
    booked_by_name: string | null
    source: string
    channel?: string | null
    special_requests: string | null
  }
  money?: {
    folio: string
    grand_total: number
    paid_total: number
    balance: number
    advance: number
    deposit_held: number
    refunded: number
  } | null
  guest: {
    full_name: string
    phone: string | null
    email: string | null
    nationality: string | null
    id_type: string | null
    id_number: string | null
    id_file?: string | null
    address_proof_file?: string | null
    guest_id?: string
    address: string
  }
  occupants: Occupant[]
  documents?: StayDocument[]
}

const inr = (n: number) =>
  fmtAmount(n)

function Row(props: { label: string; value?: string | null }) {
  return (
    <div className="flex border-b border-zinc-200 py-1.5 text-sm">
      <span className="w-40 shrink-0 text-zinc-500">{props.label}</span>
      <span className="min-w-0 break-words font-medium">{props.value || "-"}</span>
    </div>
  )
}

const sectionCls = "mb-1 text-xs font-semibold uppercase tracking-wider text-zinc-400"
/** What the guest signs under: every paragraph the same, on screen and on paper. */
const smallPrintCls = "text-[11px] leading-relaxed text-zinc-500"

const DECLARATION =
  "I declare under oath that the purchase made with the card ending in {last4} was made with my consent and with express authorization to pay for this booking at {hotel} in {city}."

const STATUS_TONE: Record<string, string> = {
  Confirmed: "bg-sky-50 text-sky-700",
  "Checked In": "bg-emerald-50 text-emerald-700",
  "Checked Out": "bg-zinc-100 text-zinc-600",
  Cancelled: "bg-rose-50 text-rose-700",
  "No Show": "bg-amber-50 text-amber-700",
}

const emptyOccupant = (): Occupant => ({
  full_name: "", age: null, gender: "", nationality: likelyNationality(),
  id_type: "", id_number: "", phone: "",
})

/** A row of the editor, with a key of its own: by its place, the row after a removed one took over its picture. */
type EditorRow = Occupant & { uid: number }
let lastUid = 0
const withUid = (o: Occupant, uid = ++lastUid): EditorRow => ({ ...o, uid })

const editInputCls =
  "rounded-lg border border-zinc-300 bg-white px-2 py-1 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"

/** One occupant's arrival or departure: a time the desk can correct, or
 *  stamp with the current time. Empty is sent as null (clears it). */
function OccupantTime(props: {
  label: string
  value?: string | null
  nowLabel: string
  onChange: (v: string | null) => void
}) {
  const toServer = (v: string) => (v ? `${v.replace("T", " ")}:00` : null)
  return (
    <span className="flex items-center gap-1 text-xs text-zinc-500">
      {props.label}
      <input
        type="datetime-local"
        className={`${editInputCls} w-44`}
        aria-label={props.label}
        value={props.value ? toDatetimeLocalValue(props.value) : ""}
        onChange={(e) => props.onChange(toServer(e.target.value))}
      />
      {!props.value && (
        <button
          type="button"
          className="rounded-lg border border-zinc-200 px-2 py-1 font-medium text-zinc-600 hover:border-brand-400 hover:text-brand-700"
          onClick={() => props.onChange(toServer(toDatetimeLocalValue(null)))}
        >
          {props.nowLabel}
        </button>
      )}
    </span>
  )
}

/** False once the card has left the screen: a scan takes a while, and its copy is not printed over another stay's. */
function useOnScreen() {
  const on = useRef(true)
  useEffect(() => {
    on.current = true
    return () => { on.current = false }
  }, [])
  return on
}

/** The register after somebody else changed it (the booking, open over this card): `was` is what these rows were
 *  read from and `next` what there is now. What is typed, added or taken off here and not saved yet stays. */
function followRegister(rows: EditorRow[], was: Occupant[], next: Occupant[]): EditorRow[] {
  const plain = (o: Occupant) => o.full_name.trim().toLowerCase()
  const left = [...next]
  // by its row, or by its name when the list was written again with other rows
  const take = (o: Occupant) => {
    const byRow = left.findIndex((n) => !!n.row && n.row === o.row)
    const i = byRow >= 0 ? byRow : left.findIndex((n) => !!plain(o) && plain(n) === plain(o))
    return i < 0 ? undefined : left.splice(i, 1)[0]
  }
  const readFrom = (r: Occupant) => was.find((o) => !!o.row && o.row === r.row)
  const kept = rows.flatMap((r) => {
    const from = readFrom(r)
    const now = take(from ?? r)
    const base = from ?? emptyOccupant()
    const typed = Object.entries(r).filter(([field, value]) =>
      field !== "uid" && field !== "row" && (value ?? null) !== (base[field as keyof Occupant] ?? null))
    if (now) return [{ ...withUid(now, r.uid), ...Object.fromEntries(typed) }]
    // a line just added is the desk's too, unless it is the blank one an empty register starts with
    return typed.length || (!from && rows.length > 1) ? [r] : []
  })
  for (const o of was) if (!rows.some((r) => !!o.row && r.row === o.row)) take(o)
  const all = [...kept, ...left.map((o) => withUid(o))]
  return all.length ? all : [withUid(emptyOccupant())]
}

function OccupantsEditor(props: {
  reservation: string
  occupants: Occupant[]
  onSaved: () => void
}) {
  useUILanguage()
  const loc = useLocale()
  const idTypes = loc.id_types
  /** A minor is recorded by name and age; ID only where the register needs it. */
  const noMinorId = (o: Occupant) =>
    o.age !== null && o.age < loc.adult_age && !["all", "optional"].includes(loc.minor_ids) &&
    (!o.nationality ||
      o.nationality.trim().toLowerCase() === loc.default_nationality.trim().toLowerCase())
  const [rows, setRows] = useState<EditorRow[]>(() =>
    (props.occupants.length ? props.occupants : [emptyOccupant()]).map((o) => withUid(o)),
  )
  const readFrom = useRef(props.occupants)
  // the booking open over the card changed something: until this list is saved again, it follows what is read
  const follows = useRef(false)
  useChangedHere(useCallback(() => { follows.current = true }, []))
  useEffect(() => {
    const was = readFrom.current
    if (!follows.current || was === props.occupants) return
    readFrom.current = props.occupants
    setRows((now) => followRegister(now, was, props.occupants))
  }, [props.occupants])
  const [busy, setBusy] = useState(false)
  // On the desk's computer: the scanner for an occupant's ID, next to the file.
  const scanner = useDeskScanner()
  const desk = scanner.desk
  const [scanning, setScanning] = useState<string | null>(null)
  const [scans, setScans] = useState<Record<string, string>>({})
  const [notice, setNotice] = useState<string | null>(null)
  const [idBusy, setIdBusy] = useState<string | null>(null)
  const [idErr, setIdErr] = useState<string | null>(null)
  const onScreen = useOnScreen()

  function set(i: number, patch: Partial<Occupant>) {
    setRows((r) => r.map((row, j) => (j === i ? { ...row, ...patch } : row)))
  }

  /** The occupant's ID, from a file or from the scanner: the same endpoint. */
  async function uploadOccupantId(row: string, read: () => Promise<string>) {
    setIdBusy(row)
    setIdErr(null)
    setNotice(null)
    try {
      const r = await call<{ file: string }>(
        "kamra.api.upload_occupant_id",
        { reservation: props.reservation, row, image: await read() },
      )
      // by its row, not its place: the list can change while a scan runs
      setRows((all) => all.map((o) => (o.row === row ? { ...o, id_file: r.file } : o)))
      return true
    } catch (e) {
      setIdErr(serverError(e))
      return false
    } finally {
      setIdBusy(null)
    }
  }

  /** An admin deleted an occupant's ID: what is typed in the register stays. */
  function idDeleted(row: string) {
    setRows((all) => all.map((o) => (o.row === row ? { ...o, id_file: null } : o)))
    setScans(({ [row]: _, ...rest }) => rest)
    setNotice(null)
    props.onSaved()
  }

  async function scanOccupantId(row: string, nombre: string) {
    setScanning(row)
    setIdErr(null)
    setNotice(null)
    try {
      const s = await scanner.scan({ nombre, tipo: "documento" })
      setScanning(null)
      if (!await uploadOccupantId(row, async () => s.data) || !onScreen.current) return
      printScan(s)
      setScans((all) => ({ ...all, [row]: s.data }))
      setNotice(copyNotice(s))
    } catch (e) {
      setIdErr(scanFailure(e))
    } finally {
      setScanning(null)
    }
  }

  async function save() {
    setBusy(true)
    const sent = rows.filter((r) => r.full_name.trim())
    try {
      const out = await call<{ rows: Occupant[] }>(
        "kamra.api.update_occupants",
        {
          reservation: props.reservation,
          occupants: sent.map(({ uid: _, ...o }) => o),
        },
      )
      // the same people in the same order: each keeps its key, and its picture stays up; and what was typed, added or
      // removed while it saved stays as it was left
      setRows((now) => {
        const next = now.flatMap((r) => {
          const i = sent.findIndex((o) => o.uid === r.uid)
          if (i < 0 || !out.rows[i]) return rows.includes(r) ? [] : [r]
          const typed = Object.entries(r).filter(([field, value]) => value !== sent[i][field as keyof EditorRow])
          return [{ ...withUid(out.rows[i], r.uid), ...Object.fromEntries(typed) }]
        })
        return next.length ? next : [withUid(emptyOccupant())]
      })
      readFrom.current = out.rows
      follows.current = false
      props.onSaved()
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-4 rounded-xl border border-zinc-200 bg-white p-4 print:hidden">
      <h2 className="text-sm font-semibold">{translate("Occupant register")}</h2>
      <p className="mb-3 mt-0.5 text-xs text-zinc-400">{translate("Everyone staying in the room - required for the hotel register. Saved occupants print on the GRC above.")}</p>
      <div className="space-y-2">
        {rows.map((o, i) => (
          <div key={o.uid} className="flex flex-wrap items-center gap-1.5">
            <input
              className={`${editInputCls} w-40`}
              placeholder={translate("Full name")}
              value={o.full_name}
              onChange={(e) => set(i, { full_name: e.target.value })}
            />
            <input
              className={`${editInputCls} w-16`}
              type="number"
              placeholder={translate("Age")}
              value={o.age ?? ""}
              onChange={(e) =>
                set(i, { age: e.target.value === "" ? null : Number(e.target.value) })
              }
            />
            <select
              className={editInputCls}
              value={o.gender ?? ""}
              onChange={(e) => set(i, { gender: e.target.value })}
            >
              <option value="">{translate("Gender")}</option>
              {["Male", "Female", "Other"].map((g) => (
                <option key={g} value={g}>{translate(g)}</option>
              ))}
            </select>
            <NationalityInput
              className={`${editInputCls} w-24`}
              placeholder={translate("Nationality")}
              value={o.nationality ?? ""}
              onChange={(nationality) => set(i, { nationality })}
            />
            {noMinorId(o) ? (
              <span
                className="text-xs text-zinc-400"
                title={translate("Children's data: the register needs only name and age, so no ID is kept")}
              >{translate("Under ")}{loc.adult_age}{translate(": name and age only")}</span>
            ) : (<>
            <select
              className={editInputCls}
              value={o.id_type ?? ""}
              onChange={(e) => set(i, { id_type: e.target.value })}
            >
              <option value="">{translate("ID type")}</option>
              {/* a value recorded under another list stays visible */}
              {[
                ...idTypes,
                ...(o.id_type && !idTypes.includes(o.id_type) ? [o.id_type] : []),
              ].map((t) => (
                <option key={t} value={t}>{translate(t)}</option>
              ))}
            </select>
            <input
              className={`${editInputCls} w-36`}
              placeholder={translate("ID number")}
              value={o.id_number ?? ""}
              onChange={(e) => set(i, { id_number: e.target.value })}
            />
            {o.row && idBusy === o.row ? (
              <span className="px-2 py-1 text-xs font-medium text-zinc-500">{translate("Saving…")}</span>
            ) : o.row ? (<>
              {scanner.available && (
                <button
                  type="button"
                  disabled={scanner.scanning || !o.full_name.trim()}
                  onClick={() => { if (o.row) void scanOccupantId(o.row, o.full_name.trim()) }}
                  className={cn("flex items-center gap-1 rounded-lg border border-zinc-200 px-2 py-1 text-xs font-medium text-zinc-500 hover:border-brand-400 hover:text-brand-700",
                    scanning !== o.row && "disabled:pointer-events-none disabled:opacity-50")}
                >
                  {scanning === o.row ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : <ScanLine className="size-3.5" aria-hidden />}
                  {scanLabel(scanning === o.row, !!o.id_file)}
                </button>
              )}
              {scanning !== o.row && (
                <label
                  className={`flex cursor-pointer items-center gap-1 rounded-lg border px-2 py-1 text-xs font-medium ${
                    o.id_file
                      ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                      : "border-zinc-200 text-zinc-500 hover:border-brand-400 hover:text-brand-700"
                  }`}
                  title={(o.id_file ? translate("Replace this occupant's ID document") : translate("Capture or upload this occupant's ID document"))}
                >
                  {desk ? <Upload className="size-3.5" aria-hidden /> : <Camera className="size-3.5" aria-hidden />}
                  {o.id_file ? translate("ID ✓ Replace") : desk ? translate("Upload") : translate("Capture ID")}
                  <input
                    type="file"
                    accept="image/*"
                    capture="environment"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0]
                      e.target.value = ""
                      if (!f || !o.row) return
                      const row = o.row
                      setScans(({ [row]: _, ...rest }) => rest)
                      void uploadOccupantId(row, () => fileToDataUrl(f))
                    }}
                  />
                </label>
              )}
              {scans[o.row] ? (
                <DocumentImage src={scans[o.row]} alt={translate("Picture of the ID")} className="h-20 w-auto rounded border border-zinc-200"
                  kept={{ kind: "id", person: o.full_name, reservation: props.reservation, row: o.row, file: o.id_file }} onDeleted={() => idDeleted(o.row!)} />
              ) : o.id_file && (
                <StoredDocument reservation={props.reservation} named={false} className="h-20 w-auto rounded border border-zinc-200"
                  doc={{ kind: "id", person: o.full_name, row: o.row, guest: null, file: o.id_file }} onDeleted={() => idDeleted(o.row!)} />
              )}
            </>) : (
              <span className="text-xs text-zinc-400" title={translate("Save the register first, then capture this occupant's ID")}>{translate("save row → ID")}</span>
            )}
            </>)}
            <OccupantTime
              label={translate("Arrived")}
              value={o.arrived_at}
              nowLabel={translate("Arrived now")}
              onChange={(v) => set(i, { arrived_at: v })}
            />
            {(o.arrived_at || o.left_at) && (
              <OccupantTime
                label={translate("Left")}
                value={o.left_at}
                nowLabel={translate("Left now")}
                onChange={(v) => set(i, { left_at: v })}
              />
            )}
            <button
              className="rounded p-1 text-zinc-400 hover:text-rose-500"
              aria-label={translate("Remove occupant")}
              onClick={() => setRows((r) => r.filter((_, j) => j !== i))}
            >
              <Trash2 className="size-4" aria-hidden />
            </button>
          </div>
        ))}
      </div>
      <div className="mt-3 flex gap-2">
        <Button
          variant="outline"
          onClick={() => setRows((r) => [...r, withUid(emptyOccupant())])}
        >
          <Plus className="size-4" aria-hidden />{translate(" Add occupant")}</Button>
        <Button disabled={busy} onClick={save}>
          {busy ? translate("Saving…") : translate("Save register")}
        </Button>
      </div>
      {idErr && <p className="mt-2 text-xs font-medium text-rose-700">{translate(idErr)}</p>}
      {notice && <p className="mt-2 text-xs font-medium text-amber-800">{notice}</p>}
    </div>
  )
}


/** One editable "what actually happened" moment - shown on the printed
 * card, corrected inline by the desk (early check-in, late checkout). */
function toDatetimeLocalValue(raw?: string | null): string {
  // Frappe sends "YYYY-MM-DD HH:MM:SS"; <input type="datetime-local"> needs
  // "YYYY-MM-DDTHH:MM". Falling back to local now (not UTC) when empty.
  if (raw) {
    const s = String(raw).trim().replace(" ", "T")
    const m = s.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/)
    if (m) return `${m[1]}T${m[2]}`
  }
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, "0")
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}`
  )
}

function ActualTimeRow(props: {
  label: string
  reservation: string
  field: "actual_check_in" | "actual_check_out"
  value?: string | null
  /** the card's */
  lang: string
  onSaved: () => void
}) {
  useUILanguage()
  const [editing, setEditing] = useState(false)
  const [val, setVal] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const shown = props.value
    ? listStamp(props.value, props.lang)
    : "-"
  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-zinc-200 py-1.5 text-sm">
      <span className="w-40 shrink-0 text-zinc-500">{props.label}</span>
      {editing ? (
        <span className="flex min-w-0 flex-wrap items-center justify-end gap-1 print:hidden">
          <input
            type="datetime-local"
            className="min-w-0 rounded-lg border border-zinc-300 px-2 py-1 text-sm"
            value={val}
            onChange={(e) => {
              setVal(e.target.value)
              setError(null)
            }}
          />
          <Button
            variant="outline"
            className="!px-2 !py-1 text-xs"
            disabled={busy || !val}
            onClick={async () => {
              if (!val) return
              setBusy(true)
              setError(null)
              try {
                // datetime-local is "YYYY-MM-DDTHH:MM" (sometimes with
                // seconds). Frappe wants "YYYY-MM-DD HH:MM:SS".
                const local = val.replace("T", " ")
                const payload = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(local)
                  ? `${local}:00`
                  : local
                await call("kamra.api.set_actual_times", {
                  reservation: props.reservation,
                  [props.field]: payload,
                })
                setEditing(false)
                props.onSaved()
              } catch (e) {
                setError(e instanceof Error ? translate(e.message) : translate("Could not save"))
              } finally {
                setBusy(false)
              }
            }}
          >
            {busy ? "…" : translate("Save")}
          </Button>
          <button
            type="button"
            className="text-xs text-zinc-400"
            onClick={() => {
              setEditing(false)
              setError(null)
            }}
          >
            ✕
          </button>
          {error && (
            <span className="basis-full text-right text-xs text-rose-600">
              {translate(error)}
            </span>
          )}
        </span>
      ) : (
        <span className="flex flex-1 items-center font-medium">
          {shown}
          <button
            type="button"
            className="ms-auto text-xs font-medium text-brand-700 hover:underline print:hidden"
            onClick={() => {
              setVal(toDatetimeLocalValue(props.value))
              setError(null)
              setEditing(true)
            }}
          >{translate("edit")}</button>
        </span>
      )}
    </div>
  )
}

function fileToDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    const url = URL.createObjectURL(file)
    img.onload = () => {
      const max = 1600
      const scale = Math.min(1, max / Math.max(img.width, img.height))
      const canvas = document.createElement("canvas")
      canvas.width = Math.round(img.width * scale)
      canvas.height = Math.round(img.height * scale)
      canvas.getContext("2d")!.drawImage(img, 0, 0, canvas.width, canvas.height)
      URL.revokeObjectURL(url)
      resolve(canvas.toDataURL("image/jpeg", 0.85))
    }
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("unreadable image")) }
    img.src = url
  })
}

/** Kamra Verify: read the captured ID and fill the guest profile. Offered
 *  where the country pack has it (India); paid per read from the Kamra
 *  Connect wallet. */
function ReadIdButton({ guest, idType, idTypes, onDone }: {
  guest: string
  idType: string | null
  idTypes: string[]
  onDone: () => void
}) {
  const { t, tn } = useT()
  const [type, setType] = useState(idType && idTypes.includes(idType) ? idType : idTypes[0] ?? "")
  const [busy, setBusy] = useState(false)
  const [told, setTold] = useState(false)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  return (
    <div className="flex flex-wrap items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-2 text-xs print:hidden">
      <label className="flex basis-full items-start gap-1.5 text-zinc-500"
        title={t("The guest must know their ID is read by Kamra's verification partner")}>
        <input type="checkbox" className="mt-0.5" checked={told} onChange={(e) => setTold(e.target.checked)} />
        {t("Guest told their ID is read by our verification partner")}
      </label>
      <select value={type} onChange={(e) => setType(e.target.value)}
        className="rounded border border-zinc-200 px-1 py-0.5 text-xs" aria-label={t("ID type to read")}>
        {idTypes.map((x) => <option key={x} value={x}>{t(x)}</option>)}
      </select>
      <button type="button" disabled={busy || !told}
        className="font-medium text-brand-700 hover:underline disabled:opacity-50"
        title={t("Kamra Verify reads the ID and fills the profile. Charged per read to your Kamra Connect wallet.")}
        onClick={async () => {
          setBusy(true); setMsg(null)
          try {
            const r = await call<{ filled: Record<string, string>; charged: number }>(
              "kamra.api.verify_guest_id",
              { property: getCurrentProperty(), guest, id_type: type, consent: 1 })
            const n = Object.keys(r.filled).length
            setMsg({
              ok: true,
              text: n
                ? tn(n, "Filled {n} field · {amt}", "Filled {n} fields · {amt}", { amt: withCur(r.charged) })
                : t("Nothing new on the ID · {amt}", { amt: withCur(r.charged) }),
            })
            onDone()
          } catch (e) {
            setMsg({ ok: false, text: serverError(e) })
          } finally {
            setBusy(false)
          }
        }}>
        {busy ? t("Reading…") : t("Read details")}
      </button>
      {msg && <span className={msg.ok ? "text-emerald-700" : "text-red-700"}>{translate(msg.text)}</span>}
    </div>
  )
}

/** Each stay's card on its own: going from one to another starts from nothing, so neither what was on the screen
 *  nor an answer that comes late for the one before is ever another guest's. */
export default function RegistrationCard() {
  const { name } = useParams()
  return name ? <StayCard key={name} name={name} /> : null
}

/** The screen this card was opened from, with its tab, its day and its search. */
function cameFrom(state: unknown): { to: string; label: string } {
  const from = (state as { from?: unknown } | null)?.from
  if (typeof from === "string" && /^\/in-house(\?|$)/.test(from)) return { to: from, label: "In House" }
  if (from === "/") return { to: from, label: "Today" }
  return { to: "/reservations", label: "Reservations" }
}

// fallback for Reservation: View Stays
const STAY_ROLES = ["Front Desk", "Finance", "Revenue Manager", "Kamra Agent", "Hotel Admin", "System Manager", "Administrator"]

function StayCard({ name }: { name: string }) {
  const { t } = useT()
  const back = cameFrom(useLocation().state)
  const { allowed } = useAuth()
  const loc = useLocale()
  const [d, setD] = useState<Grc | null>(null)
  const { t: g, tn: gn, lang, ready } = useTIn(d?.language) // the card's
  const [savingDigits, setSavingDigits] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [changingRoom, setChangingRoom] = useState(false)
  const [uploading, setUploading] = useState<string | null>(null)
  // On the desk's computer: the scanner for the guest's documents, next to the file.
  const scanner = useDeskScanner()
  const desk = scanner.desk
  const [scanning, setScanning] = useState<string | null>(null)
  const [scans, setScans] = useState<Record<string, string>>({})
  const [notice, setNotice] = useState<string | null>(null)
  const onScreen = useOnScreen()

  const load = useCallback(() =>
    call<Grc>("kamra.api.registration_card", { reservation: name })
      .then((g) => { setD(g); setError(null) })
      .catch((e) => setError(serverError(e))), [name])

  useEffect(() => { void load() }, [load])
  useChangedHere(load)

  if (error && !d)
    return (
      <div className="mx-auto max-w-2xl rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
        {translate(error)}
      </div>
    )
  if (!d || !ready) return <p className="py-10 text-center text-zinc-400">{t("Loading…")}</p>

  const r = d.reservation
  const paidCard = d.guest_card ?? null
  // printed all the same (Ctrl+P), the declaration leaves room to write them by hand
  const declared = paidCard ? [...paidCard.cards, ...(paidCard.ask ? ["____"] : [])] : []
  const declaration = { hotel: d.property.property_name, city: paidCard?.city ?? "" }
  const roomLabel = r.room_number
    ? `${r.room_number} · ${r.room_type_name ?? r.room_type}`
    : g("Unassigned")
  const canMove = r.status === "Confirmed" || r.status === "Checked In"
  const rd = d.readiness
  const checks: { ok: boolean; label: string; hint?: string }[] = rd
    ? [
        { ok: rd.id_on_file, label: t("Guest ID on file") },
        { ok: rd.address_on_file, label: t("Address proof"), hint: t("optional") },
        {
          ok: rd.occupants >= rd.pax,
          label: t("Occupants registered ({n} of {pax})", { n: rd.occupants, pax: rd.pax }),
        },
        {
          ok: rd.signed || rd.precheckin_status === "Verified",
          label: rd.signed ? t("Signed online") : t("Signature"),
          hint: rd.signed ? undefined : t("sign the printed card"),
        },
      ]
    : []

  async function saveDigits(last4: string[]) {
    setSavingDigits(true)
    try {
      await call("kamra.guest_card.save_guest_card", { reservation: r.name, last4 })
      await load()
      return true
    } catch (e) {
      setError(serverError(e))
      return false
    } finally {
      setSavingDigits(false)
    }
  }

  /** A document from a file or from the scanner: the same endpoint. */
  async function upload(kind: "id" | "address", read: () => Promise<string>) {
    if (!d?.guest.guest_id) return false
    setUploading(kind)
    setNotice(null)
    try {
      await call("kamra.api.upload_guest_document", {
        guest: d.guest.guest_id,
        kind,
        image: await read(),
        reservation: r.name,
      })
      await load()
      return true
    } catch (e) {
      setError(serverError(e))
      return false
    } finally {
      setUploading(null)
    }
  }

  /** A document of the guest's profile, for an admin to delete it. */
  const onProfile = (kind: "id" | "address", file?: string | null) => ({
    kept: d.guest.guest_id ? { kind, person: d.guest.full_name ?? "", guest: d.guest.guest_id, file } : undefined,
    onDeleted: () => {
      setScans(({ [kind]: _, ...rest }) => rest)
      setNotice(null)
      void load()
    },
  })

  /** The picture just scanned: an ID of a profile that another stay shares is kept on this booking. */
  const onStay = d.guest.id_file ? undefined : d.documents?.find((x) => x.kind === "id" && !x.row && !x.guest)
  const justScanned = (kind: "id" | "address", file?: string | null) => ({
    ...onProfile(kind, file),
    ...(kind === "id" && onStay && { kept: { ...onStay, reservation: r.name } }),
  })

  async function scanDocument(kind: "id" | "address") {
    if (!d?.guest.guest_id) return
    setScanning(kind)
    setError(null)
    setNotice(null)
    try {
      const s = await scanner.scan({ nombre: d.guest.full_name ?? "", tipo: kind === "id" ? "documento" : "domicilio" })
      setScanning(null)
      if (!await upload(kind, async () => s.data) || !onScreen.current) return
      printScan(s)
      setScans((all) => ({ ...all, [kind]: s.data }))
      setNotice(copyNotice(s))
    } catch (e) {
      setError(scanFailure(e))
    } finally {
      setScanning(null)
    }
  }

  return (
    <div className="mx-auto max-w-5xl">
      {/* action bar - never printed */}
      <div className="mb-4 flex flex-wrap items-center gap-3 print:hidden">
        <Link to={back.to} className="inline-flex items-center gap-1 text-sm text-zinc-500 hover:text-zinc-800">
          <ArrowLeft className="size-4" aria-hidden /> {t(back.label)}
        </Link>
        <div className="flex min-w-0 items-center gap-2">
          <h1 className="truncate text-lg font-semibold text-zinc-900">{t("Registration card")}</h1>
          <span className="font-mono text-sm text-zinc-500">{r.name}</span>
          {r.status && (
            <span className={cn("rounded-full px-2 py-0.5 text-xs font-semibold", STATUS_TONE[r.status] ?? "bg-zinc-100 text-zinc-700")}>
              {t(r.status)}
            </span>
          )}
        </div>
        <div className="ms-auto flex flex-wrap gap-2">
          {allowed("Reservation", "view_stays", STAY_ROLES) && (
            <Link
              to={reservationPath(r.name)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
            >
              <CalendarCheck className="size-4" aria-hidden /> {t("Open reservation")}
            </Link>
          )}
          {canMove && (
            <Button variant="outline" onClick={() => setChangingRoom(true)}>
              <BedDouble className="size-4" aria-hidden />
              {r.room_number ? t("Change room") : t("Assign room")}
            </Button>
          )}
          {d.money && (
            <Link
              to={`/billing/${encodeURIComponent(d.money.folio)}`}
              className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50"
            >
              <Receipt className="size-4" aria-hidden /> {t("Open bill")}
            </Link>
          )}
          <Button disabled={!!paidCard?.ask && paidCard.can_save !== false} onClick={() => window.print()}>
            <Printer className="size-4" aria-hidden /> {t("Print GRC")}
          </Button>
        </div>
      </div>

      {error && (
        <div className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700 print:hidden">
          {translate(error)}
        </div>
      )}

      {paidCard && (
        <div className="mb-4 print:hidden">
          <GuestCardDigits card={paidCard} busy={savingDigits} onSave={saveDigits} />
        </div>
      )}

      <div className="grid items-start gap-4 max-sm:grid-cols-1 lg:grid-cols-[minmax(0,1fr)_17rem]">
        {/* ── the printable card ─────────────────────────────── */}
        <div lang={lang} className={cn("rounded-xl border border-zinc-200 bg-white p-6 shadow-sm print:border-0 print:p-0 print:shadow-none",
          declared.length > 0 && "card-declares")}>
          <div className="mb-5 flex items-start justify-between gap-4 border-b border-zinc-300 pb-4">
            <div className="flex items-start gap-3">
              {d.property.logo_url && (
                <img src={d.property.logo_url} alt="" className="size-12 shrink-0 rounded object-contain" />
              )}
              <div>
                <p className="text-lg font-bold">{d.property.property_name}</p>
                <p className="text-xs text-zinc-500">{d.property.address}</p>
                <p className="text-xs text-zinc-500">
                  {d.property.gstin && (
                    <>
                      {g(d.property.tax_id_label ?? "Tax ID")} {d.property.gstin} ·{" "}
                    </>
                  )}
                  {d.property.phone}
                </p>
              </div>
            </div>
            <div className="text-right">
              <p className="text-sm font-semibold tracking-wide">{g("GUEST REGISTRATION CARD")}</p>
              <p className="font-mono text-xs text-zinc-500">{r.name}</p>
            </div>
          </div>

          <div className="grid gap-x-8 gap-y-5 max-sm:grid-cols-1 sm:grid-cols-2">
            <section>
              <h2 className={sectionCls}>{g("Guest")}</h2>
              <Row label={g("Name")} value={d.guest.full_name} />
              <Row label={g("Phone")} value={d.guest.phone} />
              <Row label={g("Email")} value={d.guest.email} />
              {d.guest.guest_id ? (
                <EditableNationality
                  guestId={d.guest.guest_id}
                  value={d.guest.nationality}
                  variant="row"
                  lang={lang}
                  onSaved={(nationality) =>
                    setD((prev) => (prev ? { ...prev, guest: { ...prev.guest, nationality } } : prev))
                  }
                />
              ) : (
                <Row label={g("Nationality")} value={nationalityName(d.guest.nationality, lang)} />
              )}
              <Row
                label={g("ID")}
                value={d.guest.id_type ? `${g(d.guest.id_type)} · ${d.guest.id_number ?? ""}` : null}
              />
              <Row label={g("Address")} value={d.guest.address} />
              {r.company && <Row label={g("Company")} value={r.company} />}
              {r.booked_by_name && <Row label={g("Booked by")} value={r.booked_by_name} />}
            </section>

            <section>
              <h2 className={sectionCls}>{g("Stay")}</h2>
              <div className="flex items-center border-b border-zinc-200 py-1.5 text-sm">
                <span className="w-40 shrink-0 text-zinc-500">{g("Room")}</span>
                <span className="font-semibold">{roomLabel}</span>
                {canMove && (
                  <button
                    type="button"
                    onClick={() => setChangingRoom(true)}
                    className="ms-auto text-xs font-medium text-brand-700 hover:underline print:hidden"
                  >
                    {t("Change")}
                  </button>
                )}
              </div>
              <Row label={g("Check-in")} value={`${listDate(r.check_in_date, lang)} (${(r.planned_check_in_time || d.property.checkin_time).slice(0, 5)})`} />
              <Row label={g("Check-out")} value={`${listDate(r.check_out_date, lang)} (${(r.planned_check_out_time || d.property.checkout_time).slice(0, 5)})`} />
              <ActualTimeRow label={g("Actual check-in")} reservation={r.name}
                field="actual_check_in" value={r.actual_check_in} lang={lang} onSaved={load} />
              <ActualTimeRow label={g("Actual check-out")} reservation={r.name}
                field="actual_check_out" value={r.actual_check_out} lang={lang} onSaved={load} />
              <Row label={g("Nights")} value={String(r.nights)} />
              <Row
                label={g("Guests")}
                value={
                  gn(r.adults, "{n} adult", "{n} adults") +
                  (r.children ? ` + ${g("{n} child", { n: r.children })}` : "")
                }
              />
              <Row
                label={g("Stay total")}
                value={withCur(inr(r.rate_total)) +
                  (chargesTax() ? ` (${g("incl. {tax}", { tax: d.tax_label ?? taxLabel() })})` : "")}
              />
              <Row label={g("Advance paid")} value={withCur(inr(r.advance_paid))} />
              <Row label={g("Source")} value={otaPlatform(r.source, r.channel) ?? g(r.source)} />
            </section>
          </div>

          {r.special_requests && (
            <p className="mt-4 rounded-lg bg-zinc-50 px-3 py-2 text-sm print:bg-transparent print:px-0">
              <span className="text-zinc-500">{g("Requests")}: </span>
              {r.special_requests}
            </p>
          )}

          {/* documents on file - printed with the card */}
          {(d.guest.id_file || d.guest.address_proof_file) && (
            <div className="mt-5 grid grid-cols-2 gap-4">
              {(
                [
                  ["id", g("ID document"), d.guest.id_file],
                  ["address", g("Address proof"), d.guest.address_proof_file],
                ] as const
              ).map(([kind, label, url]) =>
                url ? (
                  <figure key={kind}>
                    <figcaption className={sectionCls}>{label}</figcaption>
                    <DocumentImage src={url} alt={label} className="max-h-32 rounded-lg border border-zinc-200 object-contain" {...onProfile(kind, url)} />
                  </figure>
                ) : null,
              )}
            </div>
          )}

          <section className="mt-5">
            <h2 className={sectionCls}>{g("Occupants")}</h2>
            {/* on a phone the table scrolls by itself, not the whole page */}
            <div className="max-sm:overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-zinc-300 text-left text-[11px] uppercase tracking-wider text-zinc-400">
                  <th className="py-1 pe-3 font-medium">{g("Name")}</th>
                  <th className="py-1 pe-3 font-medium">{g("Age")}</th>
                  <th className="py-1 pe-3 font-medium">{g("Gender")}</th>
                  <th className="py-1 pe-3 font-medium">{g("Nationality")}</th>
                  <th className="py-1 pe-3 font-medium">{g("ID")}</th>
                  <th className="py-1 font-medium">{g("Arrived")}</th>
                </tr>
              </thead>
              <tbody>
                {d.occupants.map((o, i) => (
                  <tr key={i} className="border-b border-zinc-200">
                    <td className="py-1.5 pe-3 font-medium">{o.full_name}</td>
                    <td className="py-1.5 pe-3">{o.age ?? "-"}</td>
                    <td className="py-1.5 pe-3">{o.gender ? g(o.gender) : "-"}</td>
                    <td className="py-1.5 pe-3">{nationalityName(o.nationality, lang) || "-"}</td>
                    <td className="py-1.5 pe-3">{o.id_type ? `${g(o.id_type)} · ${o.id_number ?? ""}` : "-"}</td>
                    <td className="py-1.5 tabular-nums">
                      {o.arrived_at ? listStamp(o.arrived_at, lang) : "-"}
                      {o.left_at && <span className="block text-xs text-zinc-500">{g("Left {time}", { time: listStamp(o.left_at, lang) })}</span>}
                    </td>
                  </tr>
                ))}
                {d.occupants.length === 0 &&
                  [0, 1, 2].map((i) => (
                    <tr key={i} className="border-b border-zinc-200">
                      <td className="py-4" colSpan={6} />
                    </tr>
                  ))}
              </tbody>
            </table>
            </div>
          </section>

          <p className={cn("mt-6", smallPrintCls)}>
            {d.copy === 0
              ? g("I certify the above details are correct. I agree to the hotel's policies on check-out time, damage to property and applicable taxes, and consent to my details being kept in the guest register as required by law.")
              : d.copy === 2
                ? g("I certify the above details are correct. I agree to the hotel's policies on check-out time, damage to property and applicable taxes, and consent to my details being kept in the guest register as required by law, and to the hotel making and keeping copies of my ID document and of those of the guests staying with me.")
                : g("I certify the above details are correct. I agree to the hotel's policies on check-out time, damage to property and applicable taxes, and consent to my details being kept in the guest register as required by law, and to the hotel making and keeping a copy of my ID document.")}
          </p>

          {/* what they declare and their signature never go on different pages */}
          <div className={declared.length ? "break-inside-avoid" : undefined}>
          {declared.length > 0 && (
            <div data-testid="card-declaration" className="mt-2 space-y-2">
              {declared.map((last4) => (
                <p key={last4} className={smallPrintCls}>{g(DECLARATION, { ...declaration, last4 })}</p>
              ))}
            </div>
          )}

          <div className={cn("grid grid-cols-2 gap-8", declared.length ? "mt-4" : "mt-8")}>
            <div className="text-center text-xs text-zinc-500">
              <div className="flex h-16 items-end justify-center">
                {d.signature && (
                  <img src={d.signature} alt={g("Guest signature")} className="max-h-16 object-contain" />
                )}
              </div>
              <div className="border-t border-zinc-400 pt-1">
                {g("Guest signature")}
                {d.signature && <span className="block text-[10px] text-zinc-400">{d.signed_at_desk ? g("signed at the front desk") : g("signed online at pre-check-in")}</span>}
              </div>
            </div>
            <div className="text-center text-xs text-zinc-500">
              <div className="h-16" />
              <div className="border-t border-zinc-400 pt-1">{g("Front desk (name & sign)")}</div>
            </div>
          </div>
          </div>
        </div>

        {/* ── the desk's rail - never printed ────────────────── */}
        <aside className="space-y-4 print:hidden lg:sticky lg:top-4">
          <div className="rounded-xl border border-zinc-200 bg-white p-4">
            <h2 className="mb-2 text-sm font-semibold text-zinc-800">{t("Registration checklist")}</h2>
            <ul className="space-y-1.5 text-sm">
              {checks.map((c) => (
                <li key={c.label} className="flex items-start gap-2">
                  <span
                    className={cn(
                      "mt-0.5 flex size-4 shrink-0 items-center justify-center rounded-full text-[10px] font-bold",
                      c.ok ? "bg-emerald-100 text-emerald-700" : "bg-zinc-100 text-zinc-400",
                    )}
                    aria-hidden
                  >
                    {c.ok ? "✓" : "·"}
                  </span>
                  <span className={c.ok ? "text-zinc-800" : "text-zinc-500"}>
                    {translate(c.label)}
                    {!c.ok && c.hint && <span className="text-xs text-zinc-400"> · {translate(c.hint)}</span>}
                  </span>
                </li>
              ))}
            </ul>
            {rd && (
              <p className="mt-2 text-xs text-zinc-400">
                {t("Online check-in {status}", { status: t(rd.precheckin_status) })}
              </p>
            )}
          </div>

          <div className="rounded-xl border border-zinc-200 bg-white p-4">
            <h2 className="mb-2 text-sm font-semibold text-zinc-800">{t("Documents")}</h2>
            <div className="space-y-2">
              {(
                [
                  ["id", t("Guest ID"), d.guest.id_file],
                  ["address", t("Address proof"), d.guest.address_proof_file],
                ] as const
              ).map(([kind, label, url]) => {
                const input = (
                  <input
                    type="file"
                    accept="image/*"
                    capture="environment"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0]
                      e.target.value = ""
                      if (!f) return
                      setScans(({ [kind]: _, ...rest }) => rest)
                      void upload(kind, () => fileToDataUrl(f))
                    }}
                  />
                )
                const name = (
                  <span className="flex items-center gap-2">
                    {desk ? <IdCard className="size-4 shrink-0 text-zinc-400" aria-hidden /> : <Camera className="size-4 text-zinc-400" aria-hidden />}
                    {translate(label)}
                  </span>
                )
                return desk ? (
                  <div
                    key={kind}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-200 px-3 py-2 text-sm"
                  >
                    {name}
                    {uploading === kind ? (
                      <span className="text-xs font-medium text-brand-700">{t("Saving…")}</span>
                    ) : (
                      <span className="ms-auto flex items-center gap-3 text-xs font-medium text-brand-700">
                        {scanner.available && (
                          <button type="button" disabled={scanner.scanning} onClick={() => void scanDocument(kind)}
                            className={cn("inline-flex items-center gap-1 enabled:hover:underline", scanning !== kind && "disabled:opacity-50")}>
                            {scanning === kind && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
                            {scanLabel(scanning === kind, !!url)}
                          </button>
                        )}
                        {scanning !== kind && (
                          <label className="cursor-pointer hover:underline">
                            {scanner.available || !url ? t("Upload") : t("Replace")}
                            {input}
                          </label>
                        )}
                      </span>
                    )}
                    {scans[kind] && (
                      <DocumentImage src={scans[kind]} alt={translate(label)} className="max-h-40 w-auto rounded-lg border border-zinc-200" {...justScanned(kind, url)} />
                    )}
                  </div>
                ) : (
                  <label
                    key={kind}
                    className="flex cursor-pointer items-center justify-between gap-2 rounded-lg border border-zinc-200 px-3 py-2 text-sm hover:bg-zinc-50"
                  >
                    {name}
                    <span className="text-xs font-medium text-brand-700">
                      {uploading === kind ? t("Saving…") : url ? t("Replace") : t("Capture")}
                    </span>
                    {input}
                  </label>
                )
              })}
              {/* the profile's ID and address proof are on the card itself, the occupants' in their register */}
              {d.documents?.filter((x) => !x.row && (x.kind === "visa" || (!x.guest && !d.guest.id_file && !scans.id))).map((x) => (
                <StoredDocument key={x.kind} reservation={d.reservation.name} doc={x} onDeleted={load} />
              ))}
              {notice && <p className="text-xs font-medium text-amber-800">{notice}</p>}
              {d.guest.id_file && d.guest.guest_id && loc.integrations.verify_guest_id && (
                <ReadIdButton guest={d.guest.guest_id} idType={d.guest.id_type}
                              idTypes={loc.id_types} onDone={load} />
              )}
            </div>
          </div>

          {d.money && (
            <div className="rounded-xl border border-zinc-200 bg-white p-4">
              <h2 className="mb-2 text-sm font-semibold text-zinc-800">{t("Money")}</h2>
              <dl className="space-y-1 text-sm">
                {(
                  [
                    [t("Charges"), d.money.grand_total, ""],
                    [t("Paid"), d.money.paid_total, "text-emerald-700"],
                    ...(d.money.advance ? [[t("Advance included in amount paid"), d.money.advance, "text-zinc-500"]] : []),
                    ...(d.money.deposit_held ? [[t("Deposit held"), d.money.deposit_held, "text-zinc-500"]] : []),
                    [t("Balance"), d.money.balance, d.money.balance > 0 ? "font-semibold text-rose-600" : "font-semibold text-zinc-400"],
                  ] as [string, number, string][]
                ).map(([k, v, cls]) => (
                  <div key={k} className="flex justify-between">
                    <dt className="text-zinc-500">{translate(k)}</dt>
                    <dd className={cn("tabular-nums", cls)}>{withCur(inr(v))}</dd>
                  </div>
                ))}
              </dl>
              <Link
                to={`/billing/${encodeURIComponent(d.money.folio)}`}
                className="mt-3 block text-sm font-medium text-brand-700 hover:underline"
              >
                {t("Open bill - take payment, settle, invoice →")}
              </Link>
            </div>
          )}
        </aside>
      </div>

      {name && (
        <div className="print:hidden">
          <OccupantsEditor reservation={name} occupants={d.occupants} onSaved={load} />
        </div>
      )}

      {changingRoom && (
        <RoomChangeDialog
          reservation={r.name}
          currentRoomNumber={r.room_number}
          onClose={() => setChangingRoom(false)}
          onMoved={load}
        />
      )}
    </div>
  )
}
