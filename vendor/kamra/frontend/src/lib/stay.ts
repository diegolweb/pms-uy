/** Calendar days for every screen, and the stay of the public booking pages.
 *  A day the server sends ("2026-12-26") is read with parseDate or dayOf, and
 *  today is todayPlus(0). Never new Date("2026-12-26"), which is UTC midnight
 *  (still the 25th west of UTC), nor toISOString(), which gives the UTC day.
 *  The stay arrives in the URL (/book/in/out/adults/children), so anything
 *  there may be a typo, a past date or not a date at all: these helpers never
 *  throw. Dates are local YYYY-MM-DD. */

const pad = (n: number) => String(n).padStart(2, "0")

export function isoDate(d: Date) {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

/** A real calendar date, or null (2026-02-31 and "kamra-demo-palace" are not). */
export function parseDate(s?: string | null): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s ?? "")
  if (!m) return null
  const d = new Date(+m[1], +m[2] - 1, +m[3])
  return d.getMonth() === +m[2] - 1 ? d : null
}

/** A day the server sent, to show it: an Invalid Date when it is not one. */
export function dayOf(date: string): Date {
  return parseDate(date) ?? new Date(NaN)
}

/** The day `days` from today on this device's calendar; todayPlus(0) is today. */
export function todayPlus(days: number) {
  const d = new Date()
  d.setDate(d.getDate() + days)
  return isoDate(d)
}

/** The hotel's day: past midnight it is still yesterday until the night audit
 *  closes it, and only the server knows (kamra.business_date.hotel_today). The
 *  desk's screens note the one it sends with their lists; until then, and on
 *  the public pages, today is the calendar's. */
let hotelDay: { day: string; on: string } | null = null

export function noteHotelDay(day?: string | null) {
  if (day === todayPlus(0) || day === todayPlus(-1)) hotelDay = { day, on: todayPlus(0) }
}

/** Past midnight and until the close, the calendar's day, ahead of the hotel's; null the rest of the day. */
export const dayAhead = (s?: { today?: string; calendar_today?: string } | null) =>
  s?.today && s.calendar_today && s.calendar_today > s.today ? s.calendar_today : null

export function hotelToday() {
  return hotelDay?.on === todayPlus(0) ? hotelDay.day : todayPlus(0)
}

/** The age today of who was born that day, as the register keeps it (a baby is 1); "" while the date is no birthday. */
export function ageOn(birth: string, day = hotelToday()): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(birth) || birth > day) return ""
  const years = Number(day.slice(0, 4)) - Number(birth.slice(0, 4)) - (day.slice(5) < birth.slice(5) ? 1 : 0)
  return years > 120 ? "" : String(Math.max(1, years))
}

/** A booking that takes its room but has no check-in until it is paid or the
 *  desk confirms it. */
export const isUnpaid = (status: string) => status === "Pending Payment" || status === "Held"

export function addDays(date: string, days: number) {
  const d = parseDate(date) ?? new Date()
  d.setDate(d.getDate() + days)
  return isoDate(d)
}

/** `date` moved by `days`, or "" while `date` is not a whole date yet (an
 *  empty or half-typed date input), so callers never hit an Invalid Date. */
export function shiftDate(date: string, days: number) {
  const d = parseDate(date)
  if (!d) return ""
  d.setDate(d.getDate() + days)
  return isoDate(d)
}

/** The `max` of a date input: Chrome takes years of six digits without one, and the desk types on past the fourth. */
export const LAST_DAY = "9999-12-31"

/** The longest stay the server prices or saves (kamra.stay_length). */
export const MOST_NIGHTS = 400

/** A year still being typed: the date box gives 0002, 0020 and 0202 on the way to 2027. */
const halfYear = (date: string) => date.startsWith("0")

/** A departure typed with the wrong year: said as the server says it, not while the arrival's year is half typed. */
export const stayTooLong = (checkIn: string, checkOut: string) =>
  !halfYear(checkIn) && checkOut > checkIn && nightsBetween(checkIn, checkOut) > MOST_NIGHTS

/** Two whole dates, departure after arrival and no longer than MOST_NIGHTS: worth asking the server about. */
export function stayDatesOk(checkIn: string, checkOut: string) {
  return !!parseDate(checkIn) && !!parseDate(checkOut) && !halfYear(checkIn) && checkOut > checkIn && !stayTooLong(checkIn, checkOut)
}

export function nightsBetween(a: string, b: string) {
  const x = parseDate(a), y = parseDate(b)
  if (!x || !y) return 1
  return Math.max(1, Math.round((y.getTime() - x.getTime()) / 86_400_000))
}

/** The stay a URL asks for, made sane: a missing or bad check-in is
 *  tomorrow, a past one today; check-out must follow it (else two nights);
 *  at least one adult, never negative children. */
export function stayFromParams(p: {
  checkin?: string
  checkout?: string
  adults?: string
  children?: string
}) {
  const today = todayPlus(0)
  let check_in_date = parseDate(p.checkin) ? p.checkin! : todayPlus(1)
  if (check_in_date < today) check_in_date = today
  const check_out_date =
    parseDate(p.checkout) && p.checkout! > check_in_date
      ? p.checkout!
      : addDays(check_in_date, 2)
  const whole = (v: string | undefined, min: number, dflt: number) => {
    const n = Math.floor(Number(v))
    return Number.isFinite(n) && v ? Math.max(min, n) : dflt
  }
  return {
    check_in_date,
    check_out_date,
    adults: whole(p.adults, 1, 2),
    children: whole(p.children, 0, 0),
    pets: 0,
  }
}
