import { useT, uiDateLocale } from "../lib/i18n"

export const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const

/** "fri, sat" -> {"fri", "sat"}; blank means every day. */
export const daySet = (s: string) => {
  const set = new Set<string>()
  for (const d of s.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean)) {
    if (d.startsWith("weekend")) ["sat", "sun"].forEach((x) => set.add(x))
    else if (d.startsWith("weekday")) DAYS.slice(0, 5).forEach((x) => set.add(x))
    else set.add(d.slice(0, 3))
  }
  return set
}

/** The short weekday name in the UI language, Monday first. */
export const dayLabel = (i: number) =>
  new Date(2024, 0, 1 + i).toLocaleDateString(uiDateLocale(undefined), { weekday: "short" })

/** "fri, sat" in the UI language ("vie, sáb"); blank when it is every day. */
export const dayNames = (s: string) => {
  const set = daySet(s)
  return DAYS.map((d, i) => (set.has(d) ? dayLabel(i) : null)).filter(Boolean).join(", ")
}

/** The days of the week a rule covers, one button each. Stores "fri, sat". */
export function DayPicker({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const { t } = useT()
  const set = daySet(value)
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-xs text-zinc-600">
      {DAYS.map((d, k) => {
        const on = set.has(d)
        return (
          <button
            key={d}
            type="button"
            aria-pressed={on}
            onClick={() => onChange(DAYS.filter((x) => (x === d ? !on : set.has(x))).join(", "))}
            className={on ? "rounded-md bg-brand-600 px-2 py-1 text-white" : "rounded-md border border-zinc-300 px-2 py-1 text-zinc-700 hover:bg-zinc-50"}
          >
            {dayLabel(k)}
          </button>
        )
      })}
      <span className="ms-1 text-zinc-400">{set.size ? "" : t("None selected: every day.")}</span>
    </div>
  )
}
