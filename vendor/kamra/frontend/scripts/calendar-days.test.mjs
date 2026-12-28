// A day is the same day on every clock: the server sends "2027-06-15" and both
// desk calendars must head that column "15" and open the 15th from it, west and
// east of UTC. Read as UTC midnight it was the 14th in Montevideo, so the column
// that said "15" booked the 16th; and "today" taken from UTC was already tomorrow
// from 21:00 there (HR-446). The real TapeChart, CalendarView and BookingDialog run
// in headless Chromium, in three time zones, against a stubbed server:
//
//   node --test scripts/calendar-days.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build, transform } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const DAYS = 14

// For each zone, 14 June 2027 (a Monday) at noon and at an hour when UTC is on another day.
const ZONES = [
  { zone: "America/Montevideo", noon: "2027-06-14T15:00:00Z", edge: "2027-06-15T01:30:00Z" }, // 22:30
  { zone: "Atlantic/Canary", noon: "2027-06-14T11:00:00Z", edge: "2027-06-13T23:30:00Z" }, // 00:30
  { zone: "Pacific/Auckland", noon: "2027-06-14T00:00:00Z", edge: "2027-06-13T20:00:00Z" }, // 08:00
]
const TODAY = "2027-06-14"

/** `date` plus `n` days, reckoned in UTC from end to end: no local clock involved. */
const plus = (date, n) => new Date(Date.parse(`${date}T00:00:00Z`) + n * 86_400_000).toISOString().slice(0, 10)

// The shell's own part: each calendar gets openBooking and the form opens with what it was handed.
const ENTRY = `
import { useState } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { CashierAuthProvider } from "./lib/cashierAuth"
import { BookingDialog } from "./components/BookingDialog"
import { CalendarView } from "./components/CalendarView"
import TapeChart from "./screens/TapeChart"
import { initLang } from "./lib/dir"

function Shell() {
  const [booking, setBooking] = useState(null)
  return (
    <>
      <Outlet context={{ refreshKey: 0, canBook: true, openBooking: setBooking }} />
      {booking && <BookingDialog initial={booking} onClose={() => setBooking(null)} onBooked={() => {}} />}
      <Routes>
        <Route path="/calendar" element={
          <CalendarView refreshKey={0} onPick={(room_type, date) => setBooking({ room_type, date })} />} />
        <Route path="*" element={null} />
      </Routes>
    </>
  )
}

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={[location.hash.slice(1)]}>
    <AuthProvider>
      <CashierAuthProvider>
        <Routes>
          <Route element={<Shell />}>
            <Route path="/tape" element={<TapeChart />} />
            <Route path="/calendar" element={null} />
          </Route>
        </Routes>
      </CashierAuthProvider>
    </AuthProvider>
  </MemoryRouter>,
))
`

let bundle
let browser

before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true,
    write: false,
    format: "esm",
    jsx: "automatic",
    outdir: "out",
    logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl" },
  })
  bundle = {
    js: out.outputFiles.find((f) => f.path.endsWith(".js")).text,
    css: out.outputFiles.find((f) => f.path.endsWith(".css"))?.text ?? "",
  }
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

// --- the stubbed server -------------------------------------------------------

const OPTIONS = {
  room_types: [{ name: "RT-1", room_type_name: "Doble", base_price: 160, adults_capacity: 2, children_capacity: 0 }],
  meal_plans: [], rate_plans: [], companies: [], travel_agents: [], ota_channels: [], ota_commission: {},
  can_set_rate: false, experiences: [],
  property: {
    sell_message: null, offer_day_use: 0, free_cancel_days: 7, cancellation_fee: "Full Stay",
    no_show_charge: "Full Stay", deposit_pct: 100, country: "Uruguay", pets_allowed: 0, pet_charge: 0,
    pet_charge_basis: "Per stay", has_levy: 0, room_levy_label: "", checkin_time: "14:00", checkout_time: "10:00",
  },
}

const datesFrom = (start) => Array.from({ length: DAYS }, (_, i) => plus(start, i))

function tape(start) {
  return {
    start, dates: datesFrom(start), position: [],
    rooms: [{
      name: "R-101", room_number: "101", room_type: "RT-1", room_type_name: "Doble", housekeeping_status: "Clean",
      blocks: [],
      bookings: [{
        name: "RES-T-0001", room: "R-101", guest_name: "Test Guest", status: "Confirmed",
        check_in_date: "2027-06-17", check_out_date: "2027-06-19", is_day_use: 0,
      }],
    }],
    conflicts: [{
      room: "R-101", room_number: "101", date: "2027-06-17", out_res: "RES-T-0000", out_guest: "Guest A",
      etd: "15:00", in_res: "RES-T-0001", in_guest: "Test Guest", eta: "11:00",
    }],
  }
}

function availability(start) {
  return {
    start, days: DAYS, dates: datesFrom(start),
    room_types: [{
      room_type: "RT-1", room_type_name: "Doble", total_rooms: 4,
      cells: datesFrom(start).map((date) => ({ date, available: 4, rate: 160 })),
    }],
  }
}

class Server {
  /** start_date of each calendar request, in order. */
  starts = []

  async answer(route) {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><head><style>${bundle.css}</style></head>` +
          `<body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle.js })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const sent = () => route.request().postDataJSON()
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.property_locale":
        return reply({
          currency: "USD", currency_symbol: "US$", id_types: [], payment_modes: ["Cash"], instant_payment_modes: [],
          default_nationality: "",
        })
      case "kamra.api.tape_chart":
        this.starts.push(sent().start_date)
        return reply(tape(sent().start_date))
      case "kamra.api.availability_calendar":
        this.starts.push(sent().start_date)
        return reply(availability(sent().start_date))
      case "kamra.api.booking_options":
        return reply(OPTIONS)
      case "kamra.api.rooms_to_sell":
        return reply({ "RT-1": { free: 4, without_room: false } })
      case "kamra.api.guest_search":
        return reply([])
      default:
        return reply(null)
    }
  }
}

let contexts = []
beforeEach(async () => {
  await Promise.all(contexts.map((c) => c.close()))
  contexts = []
})

async function opened(screen, zone, now) {
  const server = new Server()
  const context = await browser.newContext({ timezoneId: zone, locale: "en-GB" })
  contexts.push(context)
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.clock.setFixedTime(new Date(now))
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/#/${screen}`)
  page.server = server
  await (screen === "tape" ? page.locator("[data-room]") : page.locator("tbody tr")).first().waitFor()
  return page
}

/** What each screen heads its columns with, "Tue 15", and the free cells under them, in the same order. */
const COLUMNS = {
  tape: {
    heads: (page) => page.getByText("Room", { exact: true }).locator("xpath=following-sibling::div"),
    cells: (page) => page.locator("[data-room]").getByRole("button", { name: "New booking" }),
  },
  calendar: {
    heads: (page) => page.locator("thead th + th"),
    cells: (page) => page.locator("tbody tr").getByRole("button"),
  },
}

const heads = async (page, screen) =>
  (await COLUMNS[screen].heads(page).allInnerTexts()).map((s) => s.replace(/\s+/g, " ").trim())

// --- the tests ------------------------------------------------------------------

for (const { zone, noon, edge } of ZONES) {
  describe(`The desk calendars in ${zone}`, () => {
    for (const screen of ["tape", "calendar"]) {
      test(`${screen}: the column "15" is the 15th and books the 15th`, async () => {
        const page = await opened(screen, zone, noon)
        const columns = await heads(page, screen)
        assert.deepEqual(columns.slice(0, 3), ["Mon 14", "Tue 15", "Wed 16"])
        assert.equal(columns.length, DAYS)
        const at = columns.findIndex((c) => c.endsWith(" 15"))
        // dispatched, not aimed: without Tailwind the tape's bars and cells have no layout to hit
        await COLUMNS[screen].cells(page).nth(at).dispatchEvent("click")
        await page.getByRole("button", { name: "Confirm booking" }).waitFor()
        assert.equal(await page.getByLabel("Check-in", { exact: true }).inputValue(), "2027-06-15")
        assert.deepEqual(page.errors, [])
      })

      test(`${screen}: it starts today when UTC is on another day, and turns whole pages`, async () => {
        const page = await opened(screen, zone, edge)
        assert.equal(page.server.starts.at(-1), TODAY)
        const step = screen === "tape" ? 7 : DAYS
        for (const [name, start] of [[/^Next/, plus(TODAY, step)], [/^Previous/, TODAY]]) {
          const asked = page.waitForRequest((r) => /tape_chart|availability_calendar/.test(r.url()))
          await page.getByRole("button", { name }).click()
          assert.equal((await asked).postDataJSON().start_date, start)
        }
        assert.deepEqual(page.errors, [])
      })
    }

    test("tape: a changeover conflict names its own day", async () => {
      const page = await opened("tape", zone, noon)
      await page.getByText(/^Room 101 on (17 Jun|Jun 17):/).waitFor()
    })

    test("calendar: the title spans the days it shows", async () => {
      const page = await opened("calendar", zone, noon)
      await page.getByText(/(14 Jun - 27 Jun|Jun 14 - Jun 27,) 2027/).waitFor()
    })
  })
}

describe("lib/stay: a day is read and written on the device's own calendar", () => {
  const clock = process.env.TZ
  after(() => {
    if (clock === undefined) delete process.env.TZ
    else process.env.TZ = clock
  })

  for (const { zone, noon, edge } of ZONES) {
    test(zone, async (t) => {
      const { code } = await transform(fs.readFileSync(path.join(SRC, "lib/stay.ts"), "utf8"), { loader: "ts" })
      const stay = await import(`data:text/javascript,${encodeURIComponent(code)}`)
      process.env.TZ = zone
      const day = stay.dayOf("2027-06-15")
      assert.deepEqual([day.getFullYear(), day.getMonth(), day.getDate(), day.getDay()], [2027, 5, 15, 2])
      assert.equal(stay.isoDate(day), "2027-06-15")
      assert.ok(Number.isNaN(stay.dayOf("2027-02-31").getTime()), "not a day: an invalid date, never another day")
      for (const now of [noon, edge]) {
        t.mock.timers.enable({ apis: ["Date"], now: new Date(now) })
        assert.deepEqual([-30, 0, 1].map(stay.todayPlus), ["2027-05-15", "2027-06-14", "2027-06-15"])
        t.mock.timers.reset()
      }
    })
  }
})

test("lib/stay: a year still being typed is not a stay that is too long, nor dates to ask the server about", async () => {
  const { code } = await transform(fs.readFileSync(path.join(SRC, "lib/stay.ts"), "utf8"), { loader: "ts" })
  const stay = await import(`data:text/javascript,${encodeURIComponent(code)}`)
  for (const typed of ["", "0002-01-05", "0020-01-05", "0202-01-05"]) {
    assert.equal(stay.stayTooLong(typed, "2027-01-08"), false, typed)
    assert.equal(stay.stayDatesOk(typed, "2027-01-08"), false, typed)
  }
  assert.equal(stay.stayDatesOk("2027-01-05", "2027-01-08"), true)
  assert.equal(stay.stayTooLong("2027-01-05", "9026-01-08"), true)
})
