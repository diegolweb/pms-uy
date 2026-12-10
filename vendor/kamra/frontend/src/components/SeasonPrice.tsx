/** A season's price in its form: what it does, its value, the extra person's
 *  price where the room charges by person, and what saving it would change.
 *  The server works out every price shown (kamra.seasons.season_preview), with
 *  the same code that sells the night. */
import { useEffect, useState } from "react"
import { call, getCurrentProperty } from "../lib/api"
import { listDate } from "../lib/localDates"
import { getLang } from "../lib/dir"
import { cur, fmtAmount } from "../lib/money"
import { listResource, serverError, type Row } from "../lib/resource"
import { useT, t as translate, tn as translateCount } from "../lib/i18n"
import type { CustomFieldProps } from "./ResourceScreen"

interface Example {
  date: string
  nights: number
  prices: { adults: number; before: number; after: number }[]
}

interface RoomChange {
  room_type: string
  name: string
  covered: number
  acts: number
  changed: number
  examples: Example[]
  covered_by: { name: string; season: string; from: string; to: string; nights: number }[]
}

interface Preview {
  problem: string | null
  priority: number | null
  rooms: RoomChange[]
}

const FIELDS = [
  "room_type", "start_date", "end_date", "adjustment_type", "adjustment_value", "priced_by_occupancy",
  "extra_adult_price", "child_price", "days_of_week", "priority", "disabled", "advance_percent",
]

const ask = (season: Record<string, unknown>) =>
  call<Preview>("kamra.seasons.season_preview", { property: getCurrentProperty(), season })

const seasonOf = (draft: Record<string, unknown>, name?: string) => ({
  ...Object.fromEntries(FIELDS.filter((f) => f in draft).map((f) => [f, draft[f]])),
  ...(name ? { name } : {}),
})

const money = (n: number) => `${cur()}${fmtAmount(n)}`

/** "190 → 228", or "2 guests 190 → 228 · 3 guests 230 → 276". */
const prices = (e: Example) =>
  e.prices
    .map((p) =>
      [e.prices.length > 1 && translateCount(p.adults, "{n} guest", "{n} guests"), `${money(p.before)} → ${money(p.after)}`]
        .filter(Boolean).join(" "))
    .join(" · ")

const exampleLine = (e: Example) =>
  `${listDate(e.date, getLang())}: ${prices(e)}` +
  (e.nights > 1 ? ` (${translateCount(e.nights, "{n} night", "{n} nights")})` : "")

const coveredLine = (c: RoomChange["covered_by"][number]) =>
  translate("“{season}” covers it from {from} to {to}.", {
    season: c.season, from: listDate(c.from, getLang()), to: listDate(c.to, getLang()),
  })

/** Why the season about to be saved would not move any price, or null. */
export async function seasonWarning(draft: Record<string, unknown>, name?: string): Promise<string[] | null> {
  if (Number(draft.disabled ?? 0) || !Number(draft.adjustment_value ?? 0)) return null
  const { problem, rooms } = await ask(seasonOf(draft, name))
  if (problem || !rooms.some((r) => r.covered) || rooms.some((r) => r.acts)) return null
  return [
    translate("This season does not change any price."),
    ...rooms.flatMap((r) => r.covered_by.map((c) => `${r.name}: ${coveredLine(c)}`)),
    draft.room_type
      ? translate("To put this one first, leave its priority blank.")
      : translate("To change those nights, make one season for each room type."),
  ]
}

/** What deleting a season does to the prices. */
export async function seasonDeleteNote(row: Row): Promise<string[]> {
  const { rooms } = await ask({ name: row.name, disabled: 1 })
  const lines = rooms.flatMap((r) => r.examples.map((e) => `${r.name}, ${exampleLine(e)}`))
  return lines.length
    ? [translate("Without it, these nights are sold at another price:"), ...lines]
    : [translate("No price changes.")]
}

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 disabled:bg-zinc-50 disabled:text-zinc-400"

const VALUE_LABEL: Record<string, string> = {
  Percent: "Percentage (20 = 20% more, -10 = 10% less)",
  Amount: "Amount per night (20 = 20 more, -10 = 10 less)",
  Absolute: "Price per night",
}

export default function SeasonPrice({ draft, patch, recordName }: CustomFieldProps) {
  const { t, tn } = useT()
  const [types, setTypes] = useState<Row[]>([])
  const [preview, setPreview] = useState<Preview | null>(null)
  const [failed, setFailed] = useState<string | null>(null)

  useEffect(() => {
    listResource("Room Type", {
      fields: ["name", "room_type_name", "base_occupancy", "adults_capacity", "extra_adult_price"],
      filters: [["property", "=", getCurrentProperty()], ["disabled", "=", 0]],
      orderBy: "base_price asc",
    }).then(setTypes).catch((e) => setFailed(serverError(e)))
  }, [])

  const kind = String(draft.adjustment_type ?? "")
  // the room types it moves where more guests pay more (kamra.seasons.priced_by_person)
  const byPerson = types.filter((r) =>
    (!draft.room_type || r.name === draft.room_type) &&
    Number(r.adults_capacity ?? 0) > (Number(r.base_occupancy ?? 0) || 2) && Number(r.extra_adult_price ?? 0) > 0)
  const asksExtra = kind === "Absolute" && byPerson.length > 0
  const base = Number(byPerson[0]?.base_occupancy ?? 0) || 2
  const onlyThird = byPerson.every((r) => (Number(r.base_occupancy ?? 0) || 2) === 2 && Number(r.adults_capacity) === 3)
  const extra = !Number(draft.priced_by_occupancy ?? 0) && !Number(draft.extra_adult_price ?? 0) ? null : draft.extra_adult_price

  const season = JSON.stringify(seasonOf(draft, recordName))
  const ready = !!draft.start_date && !!draft.end_date && !!kind &&
    draft.adjustment_value !== null && draft.adjustment_value !== undefined
  useEffect(() => {
    setPreview(null)
    if (!ready) return
    let live = true
    const wait = setTimeout(() => {
      ask(JSON.parse(season))
        .then((p) => { if (live) { setPreview(p); setFailed(null) } })
        .catch((e) => live && setFailed(serverError(e)))
    }, 400)
    return () => { live = false; clearTimeout(wait) }
  }, [season, ready])

  const number = (v: string) => (v === "" ? null : Number(v))
  const shown = (v: unknown) => (v === null || v === undefined || v === "" ? "" : Number(v))
  const off = !!Number(draft.disabled ?? 0)

  return (
    <div className="space-y-4">
      <div className="grid gap-x-5 gap-y-4 sm:grid-cols-2">
        <label className="block">
          <span className="mb-1.5 block text-sm font-medium text-zinc-600">
            {t("Adjustment")}<span className="text-rose-500"> *</span>
          </span>
          {/* 20 as a percentage is not 20 as a price: another kind starts without a value */}
          <select className={inputCls} value={kind} onChange={(e) => patch({ adjustment_type: e.target.value || null, adjustment_value: null })}>
            {!kind && <option value="">-</option>}
            {["Absolute", "Percent", "Amount"].map((o) => <option key={o} value={o}>{t(o)}</option>)}
          </select>
        </label>
        {kind && (
          <label className="block">
            <span className="mb-1.5 block text-sm font-medium text-zinc-600">
              {asksExtra ? t("Price for {n}", { n: base }) : t(VALUE_LABEL[kind] ?? "Value")}
              <span className="text-rose-500"> *</span>
            </span>
            <input
              type="number" step="any" className={inputCls} value={shown(draft.adjustment_value)}
              onChange={(e) => patch({ adjustment_value: number(e.target.value) })}
            />
          </label>
        )}
        {asksExtra && (
          <label className="block sm:col-start-2">
            <span className="mb-1.5 block text-sm font-medium text-zinc-600">
              {onlyThird ? t("Third person") : t("Each extra person")}
              <span className="text-rose-500"> *</span>
            </span>
            <input
              type="number" step="any" min={0} className={inputCls} value={shown(extra)}
              onChange={(e) => patch({ extra_adult_price: number(e.target.value), priced_by_occupancy: e.target.value === "" ? 0 : 1 })}
            />
            <span className="mt-1 block text-xs leading-relaxed text-zinc-400">
              {t("What is added per night in {rooms}", { rooms: byPerson.map((r) => String(r.room_type_name)).join(", ") })}
            </span>
          </label>
        )}
      </div>

      <div className="rounded-lg border border-zinc-200 bg-zinc-50 px-3 py-2.5 text-sm" aria-live="polite">
        <p className="font-medium text-zinc-800">{t("What changes when you save")}</p>
        {failed ? (
          <p className="mt-1 text-rose-700">{failed}</p>
        ) : !ready ? (
          <p className="mt-1 text-zinc-500">{t("Write the dates and the price to see it here.")}</p>
        ) : !preview ? (
          <p className="mt-1 text-zinc-400">{t("Loading…")}</p>
        ) : (
          <>
            {preview.problem && <p className="mt-1 text-rose-700">{preview.problem}</p>}
            {!preview.problem && !preview.rooms.some((r) => r.changed || r.covered_by.length) && (
              <p className="mt-1 text-zinc-500">{off ? t("It is off: no price changes.") : t("No price changes.")}</p>
            )}
            {preview.rooms.filter((r) => r.changed || r.covered_by.length).map((r) => (
              <div key={r.room_type} className="mt-2">
                <p className="text-zinc-800">
                  <span className="font-medium">{r.name}</span>{" · "}
                  {r.changed ? tn(r.changed, "{n} night changes price", "{n} nights change price") : t("no price changes")}
                </p>
                {r.examples.map((e) => (
                  <p key={e.date} className="tabular-nums text-zinc-600">{exampleLine(e)}</p>
                ))}
                {r.covered_by.map((c) => (
                  <p key={c.name} className="text-amber-800">{coveredLine(c)}</p>
                ))}
              </div>
            ))}
          </>
        )}
      </div>
    </div>
  )
}
