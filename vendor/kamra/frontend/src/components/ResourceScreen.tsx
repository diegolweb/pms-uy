import {
  useCallback,
  useEffect,
  useRef,
  useState,
  Fragment,
  Suspense,
  type ComponentType,
  type ReactNode,
} from "react"
import { useLocation, useOutletContext, useSearchParams } from "react-router-dom"
import type { ShellContext } from "../AppShell"
import { Columns3, Download, Plus, Search, Trash2 } from "lucide-react"
import { Sheet } from "./ui/sheet"
import { call, getCurrentProperty } from "../lib/api"
import { cn } from "../lib/utils"
import {
  createResource,
  deleteResource,
  listResource,
  serverError,
  updateResource,
  type Row,
} from "../lib/resource"
import { frappeFetch } from "../lib/api"
import { Badge } from "./ui/badge"
import { Button } from "./ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "./ui/card"
import { Switch } from "./ui/switch"
import FileField from "./FileField"
import ImageField from "./ImageField"
import ChoiceGroupsField from "./ChoiceGroupsField"
import TagPills from "./TagPills"
import MadeRecipe from "./MadeRecipe"
import { DayPicker, dayNames } from "./DayPicker"
import { cur, fmtAmount } from "../lib/money"
import { fmtUnitCost } from "../lib/stockCost"
import { otaPlatform } from "../lib/otaPlatform"
import { formPayload, isLocked } from "../lib/formPayload"
import { useT, t as translate, useUILanguage } from "../lib/i18n"
import { useAuth } from "../lib/auth"
import { downloadCsv } from "../lib/csv"
import { todayPlus } from "../lib/stay"
import { shownStamp } from "../lib/shownDates"

const BACKDATE_ROLES = ["Finance", "Hotel Admin", "System Manager", "Administrator"]

function isoToday() {
  const d = new Date()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, "0")
  const day = String(d.getDate()).padStart(2, "0")
  return `${y}-${m}-${day}`
}


/** Keys from kamra.settings.menu_masters - property-editable master lists. */
export type MenuMasterKey =
  | "allergens"
  | "prep_stations"
  | "courses"
  | "categories"

/** Options loaded from a doctype: the value stored, the label shown. */
export interface OptionSource {
  linkDoctype: string
  /** field stored/filtered on (default: the record name) */
  valueField?: string
  /** field shown (default: the value) */
  labelField?: string
  propertyScoped?: boolean
  orderBy?: string
}

/** The Floor master as an option source: floor names in the master's order. */
export const floorSource: OptionSource = {
  linkDoctype: "Floor",
  valueField: "floor_name",
  propertyScoped: true,
  orderBy: "sort_order asc, floor_name asc",
}

export type FilterSpec = {
  field: string
  label: string
  /** static options */
  options?: string[]
  /** what each static option shows, when its value is a code (e.g. "1") */
  optionLabels?: Record<string, string>
  /** the option the screen opens on (default: all), unless the address names another
   *  (`?status=Checked In`); a search it leaves empty offers all of them */
  initial?: string
} & Partial<Omit<OptionSource, "linkDoctype">> & { linkDoctype?: string; optionsFrom?: "Floor" }

type Opt = { value: string; label: string }

function sourceOf(f: FilterSpec): OptionSource | null {
  if (f.optionsFrom === "Floor") return floorSource
  return f.linkDoctype ? (f as OptionSource) : null
}

function loadOptions(src: OptionSource): Promise<Opt[]> {
  const vf = src.valueField ?? "name"
  const lf = src.labelField ?? vf
  return listResource(src.linkDoctype, {
    fields: Array.from(new Set([vf, lf])),
    filters: src.propertyScoped ? [["property", "=", getCurrentProperty()]] : undefined,
    limit: 500,
    orderBy: src.orderBy ?? `${lf} asc`,
  }).then((r) =>
    r.map((x) => ({ value: String(x[vf] ?? ""), label: String(x[lf] ?? x[vf] ?? "") })),
  )
}

/** A bespoke part of the form: it reads the draft and writes to it. */
export interface CustomFieldProps {
  draft: Record<string, unknown>
  patch: (values: Record<string, unknown>) => void
  recordName?: string
}

export interface FieldSpec {
  field: string
  label: string
  type:
    | "data"
    | "int"
    | "float"
    | "currency"
    | "select"
    | "check"
    | "switch" // a 0/1 field shown as Settings' on/off switch, label left and switch right
    | "date"
    | "link"
    | "readonly"
    | "password"
    | "image"
    | "tags"
    // the dish's choice groups (milk, ice, extras) as ticks; the rows live in the `modifier_groups` child table
    | "choice_groups"
    | "recipe" // an ingredient made here: its batch recipe, a child table
    | "days" // days of the week, one button each; stores "fri, sat"
    | "custom" // its own component (`component`), across the form
    | "file" // a private file (a PDF or a photo) attached to the record
    | "hidden" // not drawn: a custom field writes it and it is saved
  component?: ComponentType<CustomFieldProps>
  options?: string[] // for select / tags (static fallback)
  /** Load options from Settings → F&B → Menu master lists */
  optionsFrom?: MenuMasterKey
  /** select options loaded from a doctype (e.g. the property's floors) */
  source?: OptionSource
  /** with `source`: offer "Add a floor" to type a value not in the list yet */
  allowNew?: string
  linkDoctype?: string // for link
  /** link options only from the current property (the target has a `property` field) */
  linkPropertyScoped?: boolean
  required?: boolean
  /** its own row, at half the form's width (the levy fields stack one under another) */
  ownRow?: boolean
  /** what a NEW row starts with, when the doctype's own default is not empty/off */
  defaultValue?: unknown
  hint?: string // for image: recommended size/format
  dependsOn?: (draft: Record<string, unknown>) => boolean
  /** Shown and saved only for who holds this permission type on the doctype. */
  perm?: string
  /** Saved only when changed here, so an old value can't overwrite a newer one. */
  onlyIfChanged?: boolean
  /** Text fields: read-only while this field of the saved record is set. */
  lockedBy?: string
  /** Block dates before today unless the user may backdate (Finance / Hotel Admin). */
  notPast?: boolean
}

export interface ScreenConfig {
  doctype: string
  title: string
  description?: string
  columns: {
    field: string
    label: string
    badge?: boolean
    /** Map a Check field (0/1) to Active / Disabled badges. */
    statusCheck?: boolean
    /** A cost per unit: keeps the decimals a small unit needs. */
    format?: "unitCost" | "room" | "days" | "count" | "yesno"
    /** Show the linked record's label, not its name; `empty` is a blank's text. */
    source?: OptionSource
    empty?: string
    /** The property's currency goes after the label. */
    money?: boolean
    /** A booking's source: an OTA booking with this field of its row set shows
     *  that platform as saved ("Booking.com", "Expedia"), not "OTA". */
    otaChannel?: string
    /** A server method that gives this column's amount by row name ({name: amount}) for
     *  the rows shown and the CSV's; while it answers, or if it fails, the row's own field. */
    amountOf?: string
  }[]
  form: FieldSpec[]
  propertyScoped?: boolean
  allowCreate?: boolean
  allowDelete?: boolean
  orderBy?: string
  /** Fields searched (LIKE) by the search box. Adds a search input when set. */
  searchFields?: string[]
  /** Instead of `searchFields`: a server method that takes the text and the status and dates of the list, and gives the
   *  names of the rows it finds (200 at most). `hint` is what the box says inside. A text looks at every value of a filter
   *  that has an `initial`, unless the user picked one; `?q=` in the address opens the list with that text. */
  serverSearch?: { method: string; hint: string }
  /** Dropdown filters shown in the toolbar (e.g. status). */
  filters?: FilterSpec[]
  /** Rows per page (adds pagination when set). */
  pageSize?: number
  /** Date-range filter on this date field (adds From/To pickers). */
  dateFilter?: { field: string; label: string }
  /** Stays list (HR-431): by default only the rows whose `endField` is today
   *  or later, ordered by `startField` nearest first (ties by name). Adds an
   *  order toggle (nearest / farthest first) and a "show past ones too" box;
   *  a search or a date range always looks at the past ones as well.
   *  A row whose `status` is `openStatus` has not ended whatever its dates say
   *  (a guest still in the room after the departure day). Overrides `orderBy`. */
  upcoming?: { startField: string; endField: string; openStatus?: string }
  /** Asked before saving: what to tell the user first, or null to save straight on. */
  saveWarning?: (draft: Record<string, unknown>, name?: string) => Promise<string[] | null>
  /** The field that names a record when it is about to be deleted (default: the first column). */
  nameField?: string
  /** What deleting the record does, said before deleting it. */
  deleteNote?: string | ((row: Row) => Promise<string[]>)
  /** Custom section rendered in the drawer below the form (existing rows only). */
  extra?: ComponentType<{ row: Row; reload: () => void }>
  /** A block on top of the list (68M: the website's non-refundable rate on Rate Plans): `reload`
   *  repaints the list, `changed` moves each time a record is saved or deleted from here. */
  top?: ComponentType<{ reload: () => void; changed: number }>
  /** The permission type on the doctype that shows `extra`. */
  extraPerm?: string
  /** Replace the generic edit form with a bespoke detail panel (existing rows).
   *  When set, the drawer opens wide and the panel owns its own actions. */
  detailPanel?: ComponentType<{
    row: Row
    reload: () => void
    onClose: () => void
  }>
}

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 " +
  "disabled:bg-zinc-50 disabled:text-zinc-400"

function parseTags(value: unknown): string[] {
  if (Array.isArray(value))
    return value.map((x) => String(x).trim()).filter(Boolean)
  return String(value ?? "")
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean)
}

function TagsInput(props: {
  value: unknown
  onChange: (v: string) => void
  options: string[]
  t: (s: string) => string
}) {
  const selected = parseTags(props.value)
  const available = props.options.filter(
    (o) => !selected.some((s) => s.toLowerCase() === o.toLowerCase()),
  )
  const toggle = (tag: string) => {
    const next = selected.some((s) => s.toLowerCase() === tag.toLowerCase())
      ? selected.filter((s) => s.toLowerCase() !== tag.toLowerCase())
      : [...selected, tag]
    props.onChange(next.join(", "))
  }
  return (
    <TagPills
      selected={selected.map((tag) => ({ key: tag, label: props.t(tag) }))}
      available={available.map((tag) => ({ key: tag, label: props.t(tag) }))}
      onToggle={toggle}
      noneSelected={props.t("None selected")}
    />
  )
}

/** A select whose options come from a doctype; allowNew adds a typed value. */
function SourceSelect(props: {
  spec: FieldSpec
  value: unknown
  onChange: (v: unknown) => void
  t: (s: string) => string
}) {
  const { spec, value, onChange, t } = props
  const [opts, setOpts] = useState<Opt[]>([])
  const [adding, setAdding] = useState(false)
  useEffect(() => {
    loadOptions(spec.source!).then(setOpts).catch(() => setOpts([]))
  }, [spec.source])
  const cur = String(value ?? "")
  if (adding)
    return (
      <div className="flex gap-2">
        <input
          autoFocus
          className={inputCls}
          value={cur}
          placeholder={t(spec.allowNew ?? "")}
          onChange={(e) => onChange(e.target.value)}
        />
        <button
          type="button"
          className="text-xs text-zinc-500 hover:text-zinc-700"
          onClick={() => setAdding(false)}
        >
          {t("Choose from list")}
        </button>
      </div>
    )
  return (
    <select
      className={inputCls}
      value={cur}
      onChange={(e) => {
        if (e.target.value === NEW) {
          onChange("")
          setAdding(true)
        } else onChange(e.target.value)
      }}
    >
      <option value="">-</option>
      {cur && !opts.some((o) => o.value === cur) && <option value={cur}>{cur}</option>}
      {opts.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
      {spec.allowNew && <option value={NEW}>{t(spec.allowNew)}</option>}
    </select>
  )
}
const NEW = "__new__"

function FieldInput(props: {
  spec: FieldSpec
  value: unknown
  onChange: (v: unknown) => void
  linkOptions: Record<string, string[]>
  masterOptions: Partial<Record<MenuMasterKey, string[]>>
  /** Translate display labels; API values stay English. */
  t: (s: string) => string
  canBackdate?: boolean
  locked?: boolean
  /** the form so far and the row's name, for a field that reads them */
  draft?: Record<string, unknown>
  recordName?: string
  doctype?: string
}) {
  useUILanguage()
  const { spec, value, onChange, t, canBackdate } = props
  const masterOpts =
    (spec.optionsFrom && props.masterOptions[spec.optionsFrom]) ||
    spec.options ||
    []
  switch (spec.type) {
    case "days":
      return <DayPicker value={String(value ?? "")} onChange={onChange} />
    case "recipe":
      return (
        <MadeRecipe value={value} onChange={onChange}
          draft={props.draft ?? {}} recordName={props.recordName} />
      )
    case "tags":
      return (
        <TagsInput
          value={value}
          onChange={(v) => onChange(v)}
          options={masterOpts}
          t={t}
        />
      )
    case "select":
      if (spec.source)
        return (
          <SourceSelect spec={spec} value={value} onChange={onChange} t={t} />
        )
      return (
        <select
          className={inputCls}
          value={String(value ?? "")}
          onChange={(e) => onChange(e.target.value)}
        >
          <option value="">-</option>
          {masterOpts.map((o) => (
            <option key={o} value={o}>
              {t(o)}
            </option>
          ))}
        </select>
      )
    case "link":
      return (
        <select
          className={inputCls}
          value={String(value ?? "")}
          onChange={(e) => onChange(e.target.value)}
        >
          <option value="">-</option>
          {(props.linkOptions[spec.linkDoctype ?? ""] ?? []).map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
        </select>
      )
    case "check":
      return (
        <input
          type="checkbox"
          className="size-4 accent-brand-600"
          checked={Boolean(Number(value ?? 0))}
          onChange={(e) => onChange(e.target.checked ? 1 : 0)}
        />
      )
    case "switch":
      return (
        <Switch
          on={Boolean(Number(value ?? 0))}
          label={spec.label}
          onToggle={() => onChange(Number(value ?? 0) ? 0 : 1)}
        />
      )
    case "date":
      return (
        <input
          type="date"
          className={inputCls}
          value={String(value ?? "")}
          min={spec.notPast && !canBackdate ? isoToday() : undefined}
          onChange={(e) => onChange(e.target.value)}
        />
      )
    case "int":
    case "float":
    case "currency":
      return (
        <input
          type="number"
          className={inputCls}
          value={value === null || value === undefined ? "" : Number(value)}
          onChange={(e) =>
            onChange(e.target.value === "" ? null : Number(e.target.value))
          }
        />
      )
    case "readonly":
      return (
        <input className={inputCls} disabled value={String(value ?? "")} />
      )
    case "password":
      // a stored secret is never shown nor sent back: always empty on open
      return (
        <input
          type="password"
          autoComplete="new-password"
          className={inputCls}
          value={String(value ?? "")}
          onChange={(e) => onChange(e.target.value)}
        />
      )
    case "file":
      return (
        <FileField label={spec.label} value={String(value ?? "")} onChange={onChange}
          attach={{ doctype: props.doctype, docname: props.recordName, fieldname: spec.field }} />
      )
    case "image":
      return (
        <ImageField
          hint={t(spec.hint || "JPG/PNG/WebP · under 1 MB")}
          value={String(value ?? "")}
          onChange={(url) => onChange(url)}
        />
      )
    default: {
      const optionLabels = masterOpts.map((option) => ({ value: option, label: t(option) }))
      const labelCounts = new Map<string, number>()
      for (const { label } of optionLabels) {
        labelCounts.set(label, (labelCounts.get(label) ?? 0) + 1)
      }
      // Keep distinct original values selectable when their translations coincide.
      const suggestions = optionLabels.map((option) => ({
        ...option,
        label: (labelCounts.get(option.label) ?? 0) > 1 && option.label !== option.value
          ? `${option.label} (${option.value})`
          : option.label,
      }))
      const rawValue = String(value ?? "")
      const selected = suggestions.find((option) => option.value === rawValue)
      // a text field may suggest fixed options too, while still taking any text
      const suggests = !!spec.optionsFrom || (spec.type === "data" && !!spec.options)
      return (
        <>
          <input
            className={inputCls}
            disabled={props.locked}
            list={suggests ? `masters-${spec.field}` : undefined}
            value={selected?.label ?? rawValue}
            onChange={(e) => {
              const entered = e.target.value
              const suggestion = suggestions.find((option) => option.label === entered)
              // Store the master value; free text remains available for new categories.
              onChange(suggestion?.value ?? entered)
            }}
          />
          {suggests && suggestions.length > 0 && (
            <datalist id={`masters-${spec.field}`}>
              {suggestions.map((option) => (
                <option key={option.value} value={option.label} />
              ))}
            </datalist>
          )}
        </>
      )
    }
  }
}

function FieldWrap({ as: Tag, ...props }: {
  as: "label" | "div"; className: string; children: ReactNode
}) {
  return <Tag {...props} />
}

const BADGE_TONES: Record<string, "green" | "sky" | "amber" | "rose" | "zinc"> = {
  Confirmed: "green", "Checked In": "sky", "Checked Out": "zinc",
  Cancelled: "rose", "No Show": "rose", Waitlist: "amber",
  Requested: "amber", Held: "amber", "Pending Payment": "amber",
  Open: "amber", Closed: "zinc", Enquiry: "amber", Completed: "zinc",
  Clean: "green", Dirty: "amber", Inspected: "sky", "Out of Order": "rose",
  "In Progress": "sky", Done: "green",
}

/** The room's number: its record is named after the property too ("Hotel X-104"). */
const roomNumber = (room: unknown) => String(room).split("-").pop() ?? ""

/** The whole text on hover, for the ones a cell may cut. */
const longText = (v: unknown) => (typeof v === "string" && v.length > 20 ? v : undefined)

/** The platform an OTA booking came from, when the column shows it and the row has it. */
const otaChannelOf = (c: ScreenConfig["columns"][number], row: Row): string | null =>
  c.otaChannel ? otaPlatform(row[c.field], row[c.otaChannel]) : null

/** The amounts the server gives the columns that ask it (`amountOf`): column -> row name -> amount. */
type Served = Record<string, Record<string, number>>
const AMOUNTS_PER_CALL = 500 // the server's cap (channel_payments.PAID_AT_BOOKING_MAX)

/** Each `amountOf` column's amounts for these rows, in batches; a column whose call fails is
 *  left out, and its rows show their own field, as before. */
async function amountsFor(columns: ScreenConfig["columns"], names: string[]): Promise<Served> {
  const out: Served = {}
  await Promise.all(
    columns.filter((c) => c.amountOf && names.length).map(async (c) => {
      const got: Record<string, number> = {}
      try {
        for (let i = 0; i < names.length; i += AMOUNTS_PER_CALL)
          Object.assign(got, await call<Record<string, number>>(c.amountOf!, { names: names.slice(i, i + AMOUNTS_PER_CALL) }))
        out[c.field] = got
      } catch {
        // the row's own field stands
      }
    }),
  )
  return out
}

/** A column's or a field's label; `{v0}` in it is the property's currency. */
const labelText = (c: { label: string; money?: boolean }, t: typeof translate) =>
  c.money ? `${t(c.label)} ${cur()}` : c.label.includes("{v0}") ? t(c.label, { v0: cur() }) : t(c.label)

const cellValue = (v: unknown, t: (s: string) => string = translate) =>
  typeof v === "number"
    ? fmtAmount(v)
    : v == null || v === ""
      ? "-"
      : typeof v === "string"
        ? (/^\d{4}-\d{2}-\d{2}( \d{2}:|$)/.test(v) ? shownStamp(v) : t(v))
        : String(v)

export function ResourceScreen({
  config,
  headerAction,
}: {
  config: ScreenConfig
  /** Extra control rendered in the header next to New (e.g. a bulk import). */
  headerAction?: ReactNode
}) {
  const { t, lang } = useT()
  const { roles, can } = useAuth()
  // what the server would refuse is not offered; a doctype `can` doesn't list is left to the server
  const may = (ptype: string) => !can?.[config.doctype] || can[config.doctype].includes(ptype)
  const form = config.form.filter((f) => !f.perm || may(f.perm))
  const canBackdate = roles.some((r) => BACKDATE_ROLES.includes(r))
  const [rows, setRows] = useState<Row[]>([])
  const [served, setServed] = useState<Served>({})
  const [editing, setEditing] = useState<Row | "new" | null>(null)
  const [draft, setDraft] = useState<Record<string, unknown>>({})
  // the record as the form opened it, to tell what was changed (null: new)
  const [loaded, setLoaded] = useState<Record<string, unknown> | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  // told before the second click: what a save would not do, what a delete would
  const [warning, setWarning] = useState<string[] | null>(null)
  const [deleting, setDeleting] = useState<string[] | null>(null)
  const [columnLabels, setColumnLabels] = useState<Record<string, Opt[]>>({})
  const [linkOptions, setLinkOptions] = useState<Record<string, string[]>>({})
  const [masterOptions, setMasterOptions] = useState<
    Partial<Record<MenuMasterKey, string[]>>
  >({})
  // Frappe-style list settings: choose which columns this table shows,
  // remembered per user per doctype.
  const colsKey = `kamra:cols:${config.doctype}`
  const [hiddenCols, setHiddenCols] = useState<Set<string>>(() => {
    try {
      return new Set(JSON.parse(localStorage.getItem(colsKey) || "[]"))
    } catch {
      return new Set()
    }
  })
  const [colsOpen, setColsOpen] = useState(false)
  const toggleCol = (field: string) => {
    setHiddenCols((prev) => {
      const next = new Set(prev)
      if (next.has(field)) next.delete(field)
      else if (next.size < config.columns.length - 1) next.add(field)
      localStorage.setItem(colsKey, JSON.stringify([...next]))
      return next
    })
  }
  const visibleCols = config.columns.filter((c) => !hiddenCols.has(c.field))
  const [searchParams, setSearchParams] = useSearchParams()
  const askedText = config.serverSearch ? (searchParams.get("q") ?? "") : ""
  const [search, setSearch] = useState(askedText)
  const [debounced, setDebounced] = useState(askedText.trim())
  // the search gave as many as it gives: there may be more
  const [cut, setCut] = useState(false)
  /** What the address asks of a filter that has an `initial`; null when nothing it knows. */
  const inAddress = (f: FilterSpec) => {
    const val = f.initial ? searchParams.get(f.field) : null
    return val && f.options?.includes(val) ? val : null
  }
  const [filterVals, setFilterVals] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      (config.filters ?? []).flatMap((f) => (f.initial ? [[f.field, inAddress(f) ?? f.initial]] : [])),
    ),
  )
  // a link followed with the list already open: each one counts, also the same one again; leaving
  // such an address goes back to `initial`, and any other move leaves the user's choice alone
  const locationKey = useLocation().key
  const named = useRef<Record<string, string | null>>({})
  // the filters whose value the user picked, not the screen nor the address
  const [picked, setPicked] = useState<Record<string, boolean>>({})
  const pick = (field: string, val: string) => {
    setFilterVals((v) => ({ ...v, [field]: val }))
    setPicked((p) => ({ ...p, [field]: true }))
  }
  useEffect(() => {
    if (askedText) {
      setSearch(askedText)
      setDebounced(askedText.trim())
      setSearchParams((p) => { p.delete("q"); return p }, { replace: true })
    }
    for (const f of config.filters ?? []) {
      if (!f.initial) continue
      const val = inAddress(f)
      const next = val ?? (named.current[f.field] ? f.initial : null)
      named.current[f.field] = val
      if (next) {
        setFilterVals((v) => (v[f.field] === next ? v : { ...v, [f.field]: next }))
        setPicked((p) => (p[f.field] ? { ...p, [f.field]: false } : p))
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [locationKey])
  const [filterOpts, setFilterOpts] = useState<Record<string, Opt[]>>({})
  useEffect(() => {
    for (const f of config.filters ?? []) {
      const src = sourceOf(f)
      if (src)
        loadOptions(src)
          .then((o) => setFilterOpts((p) => ({ ...p, [f.field]: o })))
          .catch(() => {})
    }
    for (const c of config.columns)
      if (c.source)
        loadOptions(c.source)
          .then((o) => setColumnLabels((p) => ({ ...p, [c.field]: o })))
          .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [config.doctype])
  const cellText = (c: ScreenConfig["columns"][number], v: unknown): string | null =>
    c.source
      ? v ? (columnLabels[c.field]?.find((o) => o.value === v)?.label ?? String(v)) : c.empty ? t(c.empty) : "-"
      : c.format === "days" ? dayNames(String(v ?? "")) || t("Every day")
      : c.format === "count" ? String(v ?? 0)
      : c.format === "yesno" ? t(Number(v ?? 0) ? "Yes" : "No") : null
  const [dateFrom, setDateFrom] = useState("")
  const [dateTo, setDateTo] = useState("")
  const [page, setPage] = useState(0)
  // HR-431: stays lists open on what has not ended yet, nearest arrival first
  const [nearestFirst, setNearestFirst] = useState(true)
  const [showPast, setShowPast] = useState(false)
  // a search or a date range finds past stays too, as it always did
  const pastByQuery = !!(debounced || dateFrom || dateTo)

  /** What each filter does now: a text typed looks at all the values of one the screen opened on, and says so. */
  const inForce = (f: FilterSpec) =>
    config.serverSearch && debounced && f.initial && !picked[f.field] ? "" : (filterVals[f.field] ?? "")

  // a filter the screen opened with, not the user, may be what hides the row searched for
  const hiding = pastByQuery && rows.length === 0
    ? config.filters?.find((f) => f.initial && inForce(f))
    : undefined

  const pageSize = config.pageSize ?? 0

  /** Filters and order of the current view (list and CSV export alike). `found`: the names the server's search gave. */
  function viewQuery(found?: string[]) {
    const filters: (string | number | string[])[][] = []
    if (config.propertyScoped)
      filters.push(["property", "=", getCurrentProperty()])
    if (found) filters.push(["name", "in", found])
    for (const f of config.filters ?? []) {
      const val = inForce(f)
      if (val) filters.push([f.field, "=", val])
    }
    if (config.dateFilter?.field) {
      if (dateFrom) filters.push([config.dateFilter.field, ">=", dateFrom])
      if (dateTo) filters.push([config.dateFilter.field, "<=", dateTo])
    }
    const up = config.upcoming
    let orFilters =
      debounced && config.searchFields?.length
        ? config.searchFields.map((f) => [f, "like", `%${debounced}%`])
        : undefined
    // never both: a search looks at the past ones too
    if (up && !showPast && !pastByQuery) {
      orFilters = [[up.endField, ">=", todayPlus(0)]]
      if (up.openStatus) orFilters.push(["status", "=", up.openStatus])
    }
    const orderBy = up
      ? `${up.startField} ${nearestFirst ? "asc" : "desc"}, name asc`
      : config.orderBy
    return {
      filters: filters.length ? filters : undefined,
      orFilters,
      orderBy,
    }
  }

  const fields = Array.from(
    new Set([
      "name",
      ...config.columns.flatMap((c) => (c.otaChannel ? [c.field, c.otaChannel] : [c.field])),
    ]),
  )

  /** The rows of the current view, and whether the server's search may have more than it gave. */
  async function viewRows(limit: number, start = 0): Promise<{ rows: Row[]; cut: boolean }> {
    if (!config.serverSearch || !debounced)
      return { rows: await listResource(config.doctype, { fields, ...viewQuery(), limit, start }), cut: false }
    const status = config.filters?.find((f) => f.field === "status")
    const found = await call<string[]>(config.serverSearch.method, {
      property: getCurrentProperty(),
      query: debounced,
      status: (status && inForce(status)) || undefined,
      from_date: dateFrom || undefined,
      to_date: dateTo || undefined,
    })
    return {
      rows: found.length ? await listResource(config.doctype, { fields, ...viewQuery(found), limit, start }) : [],
      cut: found.length >= 200,
    }
  }

  // debounce the search box
  useEffect(() => {
    const t = setTimeout(() => setDebounced(search.trim()), 300)
    return () => clearTimeout(t)
  }, [search])

  // any search/filter change resets to the first page
  useEffect(
    () => setPage(0),
    [debounced, filterVals, picked, dateFrom, dateTo, nearestFirst, showPast],
  )

  // saves and deletes made here, for the block on top (config.top) to read its own state again
  const [changed, setChanged] = useState(0)
  const editingRef = useRef(editing)
  editingRef.current = editing
  const asked = useRef(0)
  const load = useCallback(() => {
    const ask = ++asked.current
    viewRows(pageSize || 100, pageSize ? page * pageSize : 0)
      .then(({ rows: r, cut: more }) => {
        if (ask !== asked.current) return // a later one is on its way
        // the rows and the amounts the server gives (amountOf) are painted together, never a
        // stale or zero figure first; a failed call paints the rows' own fields
        const paint = (s: Served) => {
          if (ask !== asked.current) return // a later one is on its way
          setServed(s)
          setRows(r)
          setCut(more)
          if (!editingRef.current) setError(null) // not the open form's own error
        }
        if (config.columns.some((c) => c.amountOf))
          amountsFor(config.columns, r.map((x) => x.name)).then(paint, () => paint({}))
        else paint({}) // a screen that asks no amounts paints at once, as always
      })
      .catch((e) => ask === asked.current && !editingRef.current && setError(serverError(e)))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    config.doctype,
    debounced,
    filterVals,
    picked,
    page,
    dateFrom,
    dateTo,
    nearestFirst,
    showPast,
  ])

  // and again when the shell says something changed: a booking made from here,
  // or anything live (the web, a platform, another desk)
  const refreshKey = useOutletContext<ShellContext | undefined>()?.refreshKey
  useEffect(load, [load, refreshKey])

  // ?open=<name> - a link from another record opens that row's panel
  const openParam = searchParams.get("open")
  useEffect(() => {
    if (!openParam) return
    openEdit({ name: openParam })
    setSearchParams(
      (p) => {
        p.delete("open")
        return p
      },
      { replace: true },
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openParam])

  async function exportCsv() {
    const { rows: all } = await viewRows(2000)
    const cols = visibleCols
    const servedAll = await amountsFor(cols, all.map((x) => x.name))
    downloadCsv(
      `${config.doctype.toLowerCase().replace(/ /g, "-")}-${todayPlus(0)}`,
      cols.map((c) => labelText(c, t)),
      all.map((r) =>
        cols.map((c) => {
          const v = (servedAll[c.field]?.[r.name] ?? r[c.field]) as string | number | null
          if (c.format === "room" && v) return roomNumber(v)
          if (c.statusCheck) return t(v ? "Disabled" : "Active")
          const channel = otaChannelOf(c, r)
          if (channel) return channel
          const text = cellText(c, v)
          if (text !== null) return text
          // a word the list shows translated (a badge, a source, a status) goes out as the list shows it;
          // numbers stay numbers for the spreadsheet
          return typeof v === "string" && v ? t(v) : v
        }),
      ),
    )
  }

  // load link options and menu master lists once per screen
  useEffect(() => {
    const links = config.form.filter((f) => f.type === "link" && f.linkDoctype)
    links.forEach((f) => {
      listResource(f.linkDoctype!, {
        fields: ["name"],
        filters: f.linkPropertyScoped
          ? [["property", "=", getCurrentProperty()]]
          : undefined,
        limit: 100,
        orderBy: "name asc",
      }).then((r) =>
        setLinkOptions((prev) => ({
          ...prev,
          [f.linkDoctype!]: r.map((x) => x.name),
        })),
      )
    })
    if (config.form.some((f) => f.optionsFrom)) {
      call<Record<MenuMasterKey, string[]>>("kamra.settings.menu_masters", {
        property: getCurrentProperty(),
      })
        .then(setMasterOptions)
        .catch(() => setMasterOptions({}))
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [config.doctype])

  function openEdit(row: Row | "new") {
    setEditing(row)
    setWarning(null)
    setDeleting(null)
    setError(null)
    if (row === "new") {
      // ponytail: transaction dates default to today when notPast is set
      const defaults: Record<string, unknown> = {}
      for (const spec of config.form) {
        if (spec.type === "date" && spec.notPast) defaults[spec.field] = isoToday()
        if (spec.defaultValue !== undefined) defaults[spec.field] = spec.defaultValue
      }
      setDraft(defaults)
      setLoaded(null)
      return
    }
    // List rows only carry column fields - fetch the full document so
    // form extras (location, slugs, etc.) aren't blank and can't wipe DB values.
    const secrets = config.form.filter((f) => f.type === "password").map((f) => f.field)
    const withoutSecrets = (doc: Row) => {
      const copy: Record<string, unknown> = { ...doc }
      for (const field of secrets) delete copy[field]
      return copy
    }
    setDraft(withoutSecrets(row))
    setLoaded(withoutSecrets(row))
    frappeFetch<{ data: Row }>(
      `/api/resource/${encodeURIComponent(config.doctype)}/${encodeURIComponent(row.name)}`,
    )
      .then((r) => {
        setDraft(withoutSecrets(r.data))
        setLoaded(withoutSecrets(r.data))
      })
      .catch((e) => setError(serverError(e)))
  }

  // what was told is about the form as it was
  useEffect(() => setWarning(null), [draft])

  async function save() {
    setBusy(true)
    try {
      if (config.saveWarning && !warning) {
        const told = await config.saveWarning(draft, editing === "new" ? undefined : (editing as Row).name)
        if (told) {
          setWarning(told)
          setDeleting(null)
          return
        }
      }
      const payload = formPayload(form, draft, editing === "new" ? null : loaded)
      if (config.propertyScoped) payload.property = getCurrentProperty()
      if (editing === "new") {
        await createResource(config.doctype, payload)
      } else if (editing) {
        await updateResource(config.doctype, editing.name, payload)
      }
      setEditing(null)
      setChanged((n) => n + 1)
      load()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  async function askRemove() {
    if (editing === "new" || !editing) return
    setWarning(null)
    setError(null)
    const note = config.deleteNote
    if (typeof note !== "function") return setDeleting(note ? [t(note)] : [])
    setBusy(true)
    try {
      setDeleting(await note(editing))
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  /** What the open record is called, as its list calls it. */
  function recordLabel() {
    const field = config.nameField ?? config.columns[0].field
    const column = config.columns.find((c) => c.field === field)
    const value = String(loaded?.[field] ?? "")
    return (column && value && cellText(column, value)) || value || (editing as Row).name
  }

  async function remove() {
    if (editing === "new" || !editing) return
    setBusy(true)
    try {
      await deleteResource(config.doctype, editing.name)
      setEditing(null)
      setChanged((n) => n + 1)
      load()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card>
      <CardHeader className="flex-wrap gap-x-4 gap-y-2">
        {/* the title and description take the room the buttons leave and wrap inside it, so a long description
            never squeezes the buttons (a button's label stays on one line); on a phone the buttons drop below */}
        <div className="min-w-0 flex-1 basis-56">
          <CardTitle>{t(config.title)}</CardTitle>
          {config.description && (
            <p className="mt-0.5 text-xs text-zinc-400">
              {t(config.description)}
            </p>
          )}
        </div>
        <div className="flex max-w-full flex-none flex-wrap items-center gap-2">
          {headerAction}
          {config.allowCreate !== false && may("create") && (
            <Button onClick={() => openEdit("new")}>
              <Plus className="size-4" aria-hidden />
              {t("New")}
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent>
        {config.top && (
          <Suspense fallback={null}>
            <config.top reload={load} changed={changed} />
          </Suspense>
        )}
        {error && !editing && (
          <div className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
            {translate(error)}
          </div>
        )}
        <div className="mb-4 flex flex-wrap items-center gap-2">
            {config.searchFields?.length || config.serverSearch ? (
              <div className={cn("relative", config.serverSearch && "w-full sm:w-72")}>
                <Search className="pointer-events-none absolute left-2.5 top-2 size-4 text-zinc-400" />
                <input
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder={t(config.serverSearch?.hint ?? "Search…")}
                  className={cn(
                    "rounded-lg border border-zinc-300 bg-white py-1.5 pl-8 pr-3 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600",
                    config.serverSearch ? "w-full" : "w-56",
                  )}
                />
              </div>
            ) : null}
            {config.filters?.map((f) => (
              <select
                key={f.field}
                value={inForce(f)}
                onChange={(e) => pick(f.field, e.target.value)}
                className="rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
              >
                <option value="">{t("{label}: all", { label: t(f.label) })}</option>
                {f.options
                  ? f.options.map((o) => (
                      <option key={o} value={o}>
                        {t(f.optionLabels?.[o] ?? o)}
                      </option>
                    ))
                  : (filterOpts[f.field] ?? []).map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
              </select>
            ))}
            {config.dateFilter && (
              <div className="flex flex-wrap items-center gap-1.5 text-sm text-zinc-500">
                <span className="text-xs">{t(config.dateFilter.label)}</span>
                <input
                  type="date"
                  aria-label={(`${t(config.dateFilter.label)} ${t("from")}`)}
                  className="rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm"
                  value={dateFrom}
                  onChange={(e) => setDateFrom(e.target.value)}
                />
                <span className="text-xs">{t("to")}</span>
                <input
                  type="date"
                  aria-label={(`${t(config.dateFilter.label)} ${t("to")}`)}
                  className="rounded-lg border border-zinc-300 bg-white px-2 py-1.5 text-sm"
                  value={dateTo}
                  onChange={(e) => setDateTo(e.target.value)}
                />
                {(dateFrom || dateTo) && (
                  <button
                    className="text-xs text-zinc-400 hover:text-zinc-600"
                    onClick={() => {
                      setDateFrom("")
                      setDateTo("")
                    }}
                  >
                    {t("Clear")}
                  </button>
                )}
              </div>
            )}
            {config.upcoming && (
              <>
                <select
                  value={nearestFirst ? "nearest" : "farthest"}
                  onChange={(e) => setNearestFirst(e.target.value === "nearest")}
                  aria-label={t("Arrival order")}
                  // the longest order (es, pt) fits its card whole down to 320 px: below 360, smaller and tighter letters and less
                  // room inside; never wider than the card (HR-534)
                  className="max-w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 max-[359px]:px-2 max-[359px]:text-xs max-[359px]:tracking-tight"
                >
                  <option value="nearest">{t("Nearest arrival first")}</option>
                  <option value="farthest">{t("Farthest arrival first")}</option>
                </select>
                <label
                  className="flex items-center gap-1.5 text-sm text-zinc-600"
                  title={
                    pastByQuery
                      ? t("A search or a date range always shows the past ones too.")
                      : undefined
                  }
                >
                  <input
                    type="checkbox"
                    className="size-4 accent-brand-600"
                    checked={showPast || pastByQuery}
                    disabled={pastByQuery}
                    onChange={(e) => setShowPast(e.target.checked)}
                  />
                  {t("Show past ones too")}
                </label>
              </>
            )}
            <div className="relative ml-auto flex items-center gap-2">
              <button
                onClick={exportCsv}
                title={t("Download the current view as CSV (Excel-ready)")}
                aria-label={t("Export as CSV")}
                className="flex items-center gap-1.5 rounded-lg border border-zinc-200 px-2.5 py-1.5 text-sm text-zinc-500 hover:bg-zinc-50 hover:text-zinc-700"
              >
                <Download className="size-4" aria-hidden />
                {t("Export")}
              </button>
              <button
                onClick={() => setColsOpen((o) => !o)}
                title={t("Choose which columns this table shows")}
                aria-label={t("Configure table columns")}
                className="flex items-center gap-1.5 rounded-lg border border-zinc-200 px-2.5 py-1.5 text-sm text-zinc-500 hover:bg-zinc-50 hover:text-zinc-700"
              >
                <Columns3 className="size-4" aria-hidden />
                {t("Columns")}
              </button>
              {colsOpen && (
                <div className="absolute right-0 z-30 mt-1 w-56 rounded-xl border border-zinc-200 bg-white p-2 shadow-xl">
                  {config.columns.map((c) => (
                    <label
                      key={c.field}
                      className="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-sm hover:bg-zinc-50"
                    >
                      <input
                        type="checkbox"
                        className="size-4 accent-brand-600"
                        checked={!hiddenCols.has(c.field)}
                        onChange={() => toggleCol(c.field)}
                      />
                      {labelText(c, t)}
                    </label>
                  ))}
                  <button
                    className="mt-1 w-full rounded-lg px-2 py-1 text-left text-xs text-zinc-400 hover:text-zinc-600"
                    onClick={() => setColsOpen(false)}
                  >
                    {t("Done")}
                  </button>
                </div>
              )}
            </div>
          </div>
        <div className="overflow-x-auto">
          {/* each column as wide as what it says; a narrow screen scrolls the table, never cuts a date or a name */}
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-zinc-200 text-left text-xs font-medium uppercase tracking-wider text-zinc-500">
                {visibleCols.map((c) => (
                  <th
                    key={c.field}
                    className={
                      "py-2 pr-3 align-bottom last:pr-0" +
                      (typeof rows[0]?.[c.field] === "number" && !c.badge && !c.statusCheck && c.format !== "yesno" ? " text-right" : "")
                    }
                  >
                    {labelText(c, t)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100">
              {rows.map((row) => (
                <tr
                  key={row.name}
                  className="cursor-pointer hover:bg-zinc-50"
                  onClick={() => openEdit(row)}
                >
                  {visibleCols.map((c) => (
                    <td
                      key={c.field}
                      title={longText(otaChannelOf(c, row) ?? cellText(c, row[c.field]) ?? row[c.field])}
                      className={
                        "truncate py-2.5 pr-3 last:pr-0 " +
                        (visibleCols.length > 7 ? "max-w-44 2xl:max-w-72" : "max-w-72") +
                        (typeof row[c.field] === "number" && !c.badge && !c.statusCheck && c.format !== "yesno"
                          ? " text-right tabular-nums"
                          : "")
                      }
                    >
                      {c.statusCheck ? (
                        <Badge tone={row[c.field] ? "zinc" : "green"}>
                          {t(row[c.field] ? "Disabled" : "Active")}
                        </Badge>
                      ) : c.badge && row[c.field] ? (
                        <Badge
                          tone={BADGE_TONES[String(row[c.field])] ?? "zinc"}
                        >
                          {t(String(row[c.field]))}
                        </Badge>
                      ) : otaChannelOf(c, row) ? (
                        otaChannelOf(c, row)
                      ) : c.amountOf ? (
                        cellValue(served[c.field]?.[row.name] ?? row[c.field], t)
                      ) : c.format === "unitCost" && typeof row[c.field] === "number" ? (
                        fmtUnitCost(row[c.field])
                      ) : c.format === "room" && row[c.field] ? (
                        roomNumber(row[c.field])
                      ) : cellText(c, row[c.field]) !== null ? (
                        cellText(c, row[c.field])
                      ) : (
                        cellValue(row[c.field], t)
                      )}
                    </td>
                  ))}
                </tr>
              ))}
              {rows.length === 0 && !hiding && (
                <tr>
                  <td
                    colSpan={config.columns.length}
                    className="py-6 text-center text-sm text-zinc-400"
                  >
                    {t("Nothing here yet.")}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {/* outside the table, which is wider than a phone */}
        {hiding && (
          <div className="flex flex-col items-center gap-2 py-6 text-center text-sm text-zinc-500">
            <p>
              {t("Nothing with status “{status}” in this search.", {
                status: t(hiding.optionLabels?.[inForce(hiding)] ?? inForce(hiding)),
              })}
            </p>
            <Button variant="outline" onClick={() => pick(hiding.field, "")}>
              {t("Search in all statuses")}
            </Button>
          </div>
        )}
        {cut && (
          <p className="mt-3 text-sm text-zinc-500">
            {t("These are the first {n} found. Type a little more to narrow it down.", { n: 200 })}
          </p>
        )}
        {pageSize > 0 && (page > 0 || rows.length >= pageSize) && (
          <div className="mt-3 flex items-center justify-between text-sm text-zinc-500">
            <span>{t("Page {n}", { n: page + 1 })}</span>
            <div className="flex gap-2">
              <Button
                variant="outline"
                disabled={page === 0}
                onClick={() => setPage((p) => Math.max(0, p - 1))}
              >
                {t("Prev")}
              </Button>
              <Button
                variant="outline"
                disabled={rows.length < pageSize}
                onClick={() => setPage((p) => p + 1)}
              >
                {t("Next")}
              </Button>
            </div>
          </div>
        )}
      </CardContent>

      {editing && (() => {
        const useDetail = editing !== "new" && !!config.detailPanel
        return (
        <Sheet
          wide
          title={
            editing === "new"
              ? (lang !== "en") ? t("New record in {section}", { section: t(config.title) }) : t("New {thing}", {
                  thing: t(config.title.replace(/s$/, "")),
                })
              : String(editing.name)
          }
          description={(useDetail ? undefined : config.description ? t(config.description) : undefined)}
          onClose={() => setEditing(null)}
          footer={
            useDetail ? undefined : (
            <>
            {deleting && (
              <div role="alert" className="mb-3 max-h-48 overflow-y-auto rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                <p className="font-medium">{t("Delete “{name}”? It cannot be undone.", { name: recordLabel() })}</p>
                {deleting.map((line) => <p key={line}>{line}</p>)}
              </div>
            )}
            {warning && (
              <div role="alert" className="mb-3 max-h-48 overflow-y-auto rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
                {warning.map((line) => <p key={line} className="first:font-medium">{line}</p>)}
              </div>
            )}
            {deleting ? (
            <div className="flex justify-end gap-2">
              <Button variant="outline" disabled={busy} onClick={() => setDeleting(null)}>{t("Keep")}</Button>
              <Button variant="outline" className="text-rose-700" disabled={busy} onClick={remove}>{t("Delete for good")}</Button>
            </div>
            ) : (
            <div className="flex items-center justify-between">
              {editing !== "new" && config.allowDelete !== false && may("delete") ? (
                <Button
                  variant="ghost"
                  disabled={busy}
                  onClick={askRemove}
                  aria-label={t("Delete")}
                >
                  <Trash2 className="size-4 text-rose-500" aria-hidden />
                  {t("Delete")}
                </Button>
              ) : (
                <span />
              )}
              <div className="flex gap-2">
                <Button variant="outline" onClick={() => setEditing(null)}>
                  {t("Cancel")}
                </Button>
                <Button disabled={busy} onClick={save}>
                  {busy ? t("Saving…") : warning ? t("Save anyway") : t("Save")}
                </Button>
              </div>
            </div>
            )}
            </>
            )
          }
        >
          {useDetail && config.detailPanel ? (
            <Suspense fallback={<p className="text-sm text-zinc-400">{t("Loading…")}</p>}>
              <config.detailPanel
                key={String((editing as Row).name)} // a link can open another one over it
                row={editing}
                reload={load}
                onClose={() => setEditing(null)}
              />
            </Suspense>
          ) : (
            <div className="space-y-4">
              <div className="grid gap-x-5 gap-y-4 sm:grid-cols-2">
                {form.filter(spec => spec.type !== "hidden" && (spec.dependsOn ? spec.dependsOn(draft) : true)).map((spec) => {
                  const node = spec.type === "custom" && spec.component ? (
                    <div className="sm:col-span-2">
                      <Suspense fallback={<p className="text-sm text-zinc-400">{t("Loading…")}</p>}>
                        <spec.component
                          draft={draft}
                          patch={(values) => setDraft((d) => ({ ...d, ...values }))}
                          recordName={editing === "new" ? undefined : String(editing.name)}
                        />
                      </Suspense>
                    </div>
                  ) : spec.type === "choice_groups" ? (
                    // a row of ticks, not one input: no <label> around it, or a click on any pill would hit the first
                    <div className="block sm:col-span-2">
                      <span className="mb-1.5 block text-sm font-medium text-zinc-600">{labelText(spec, t)}</span>
                      <ChoiceGroupsField
                        outlet={typeof draft.outlet === "string" ? draft.outlet : undefined}
                        value={draft[spec.field]}
                        onChange={(rows) => setDraft((d) => ({ ...d, [spec.field]: rows }))}
                      />
                      {spec.hint && (
                        <span className="mt-1 block text-xs leading-relaxed text-zinc-400">{t(spec.hint)}</span>
                      )}
                    </div>
                  ) : spec.type === "switch" ? (
                    <div className="block">
                      <div className="flex items-center justify-between gap-4 border-y border-zinc-100 py-3">
                        <span className="text-sm text-zinc-800">{labelText(spec, t)}</span>
                        <FieldInput
                          spec={spec}
                          value={draft[spec.field]}
                          onChange={(v) => setDraft((d) => ({ ...d, [spec.field]: v }))}
                          linkOptions={linkOptions}
                          masterOptions={masterOptions}
                          t={t}
                          canBackdate={canBackdate}
                        />
                      </div>
                      {spec.hint && (
                        <span className="mt-1 block text-xs leading-relaxed text-zinc-400">
                          {t(spec.hint)}
                        </span>
                      )}
                    </div>
                  ) : (
                    // a field of several inputs cannot sit inside one <label>
                    <FieldWrap
                      as={spec.type === "recipe" || spec.type === "days" || spec.type === "file" ? "div" : "label"}
                      className={
                        "block" +
                        (spec.type === "check" || spec.type === "tags" || spec.type === "recipe" || spec.type === "days"
                          ? " sm:col-span-2"
                          : "")
                      }
                    >
                      <span className="mb-1.5 block text-sm font-medium text-zinc-600">
                        {labelText(spec, t)}
                        {spec.required && <span className="text-rose-500"> *</span>}
                      </span>
                      <FieldInput
                        spec={spec}
                        value={draft[spec.field]}
                        onChange={(v) =>
                          setDraft((d) => ({ ...d, [spec.field]: v }))
                        }
                        linkOptions={linkOptions}
                        masterOptions={masterOptions}
                        t={t}
                        canBackdate={canBackdate}
                        locked={isLocked(spec, loaded)}
                        doctype={config.doctype}
                        draft={draft}
                        recordName={editing === "new" ? undefined : String(editing.name)}
                      />
                      {spec.hint && spec.type !== "image" && (
                        <span className="mt-1 block text-xs leading-relaxed text-zinc-400">
                          {t(spec.hint)}
                        </span>
                      )}
                    </FieldWrap>
                  )
                  return spec.ownRow ? (
                    <div key={spec.field} className="sm:col-span-2">
                      <div className="sm:w-[calc(50%-0.625rem)]">{node}</div>
                    </div>
                  ) : (
                    <Fragment key={spec.field}>{node}</Fragment>
                  )
                })}
              </div>
              {editing !== "new" && config.extra && (!config.extraPerm || may(config.extraPerm)) && (
                <Suspense fallback={null}>
                  <config.extra row={editing} reload={load} />
                </Suspense>
              )}
              {error && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                  {translate(error)}
                </div>
              )}
            </div>
          )}
        </Sheet>
        )
      })()}
    </Card>
  )
}
