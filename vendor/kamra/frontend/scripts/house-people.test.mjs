// "Total guests staying" on In House: its number without opening it, a line per person (one nobody wrote down too), and
// never another day's number. The real screen runs in headless Chromium against a stubbed server:
//
//   node --test scripts/house-people.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is a dev dependency) and playwright's Chromium.

import assert from "node:assert/strict"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes, useLocation } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import InHouse from "./screens/InHouse"
import RegistrationCard from "./screens/RegistrationCard"
import { initLang } from "./lib/dir"
const Card = () => <><p>card {useLocation().pathname}</p><RegistrationCard /></>
const Reservations = () => <p>reservations {useLocation().search}</p>
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/in-house"]}><AuthProvider><Routes><Route element={<Outlet context={{ refreshKey: 0 }} />}>
    <Route path="/in-house" element={<InHouse />} /><Route path="/grc/:name" element={<Card />} />
    <Route path="/reservations" element={<Reservations />} />
  </Route></Routes></AuthProvider></MemoryRouter>))
`

let bundle
let browser
let context

before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => context?.close())

const person = (reservation, name, kind, extra = {}) => ({
  reservation, name, kind, main: false, guest_name: "Ana Ferro", age: null, room_number: "302", room_type_name: "Triple",
  check_out_date: "2027-06-16", ...extra,
})
const TODAY = [
  person("RES-1", "Ana Ferro", "adult", { main: true }), person("RES-1", "Nina Ferro", "child", { age: 8 }),
  person("RES-1", null, "adult"),
]
const house = (people) => ({
  date: "", people, adults: people.filter((p) => p.kind === "adult").length,
  children: people.filter((p) => p.kind === "child").length, infants: 0,
})

/** The screen open; `answer(date)` is what the server says of a day (undefined: today). */
async function opened(answer, { day = {}, found = [], card = null } = {}) {
  context = await browser.newContext({ locale: "en-GB", timezoneId: "America/Montevideo" })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.clock.setFixedTime(new Date("2027-06-14T15:00:00Z"))
  await page.route(`${ORIGIN}/**`, async (route) => {
    const url = new URL(route.request().url())
    const json = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: '<!doctype html><body><div id="root"></div><script type="module" src="/app.js"></script></body>',
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const asked = url.searchParams.get("date") ?? JSON.parse(route.request().postData() || "{}").date
    if (url.pathname.endsWith("front_desk_snapshot"))
      return json({ date: asked, today: "2027-06-14", arrivals: [], departures: [], in_house: [], rooms: [], ...day })
    if (url.pathname.endsWith("kamra.reservation_search.search")) {
      const { query, among } = JSON.parse(route.request().postData())
      return json((found[query] ?? []).filter((n) => among.includes(n)))
    }
    if (url.pathname.endsWith("kamra.api.registration_card")) return json(card)
    if (url.pathname.endsWith("kamra.api.whoami")) return json({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
    if (url.pathname.endsWith("house_people.people_in_house")) return json(await answer(asked))
    return json(null)
  })
  await page.goto(ORIGIN)
  return page
}
const tab = (page) => page.getByRole("tab", { name: /Total guests staying/ })

test("the number is on the tab, next to In house, and it is the lines it opens", async () => {
  const page = await opened(() => house(TODAY))
  await page.getByRole("tab", { name: /Total guests staying\s*3/ }).waitFor()
  assert.deepEqual((await page.getByRole("tab").allInnerTexts()).map((x) => x.split("\n")[0].replace(/\d+$/, "").trim()),
    ["Arrivals", "In house", "Total guests staying", "Departures"])
  await tab(page).click()
  await page.getByText("2 adults · 1 child", { exact: true }).waitFor()
  const lines = (await page.locator("tbody tr").allInnerTexts()).map((x) => x.replace(/\s+/g, " "))
  assert.equal(lines.length, 3)
  assert.match(lines[0], /Ana Ferro Adult 302 ?Triple/)
  assert.match(lines[1], /Nina Ferro Child, 8 years old · Booking of Ana Ferro 302/)
  assert.match(lines[2], /No name yet Adult · Booking of Ana Ferro 302/)
  await page.getByText("Nina Ferro").click()
  await page.getByText("card /grc/RES-1").waitFor()
})

test("another day has its own number, and a slow answer of the day before does not replace it", async () => {
  let release
  const slow = new Promise((done) => { release = done })
  const page = await opened(async (date) => {
    if (date === "2027-06-15") { await slow; return house(TODAY) }
    return house(date ? TODAY.slice(0, 1) : TODAY)
  })
  await page.getByRole("tab", { name: /Total guests staying\s*3/ }).waitFor()
  await page.getByLabel("Next day").click()
  await page.getByRole("tab", { name: /Total guests staying\s*…/ }).waitFor()
  await page.getByLabel("Next day").click()
  await page.getByRole("tab", { name: /Total guests staying\s*1/ }).waitFor()
  const late = page.waitForResponse((r) => r.url().includes("people_in_house"))
  release()
  await late
  await page.waitForTimeout(100)
  assert.match(await tab(page).innerText(), /1\s*$|^1\s/)
})

// The founder, 31-12: one box for names, rooms, booking numbers…; the kitchen's totals never shrink with it (100A).
const stay = (name, guest_name, room, extra = {}) => ({
  name, guest_name, room: room && `Hotel T-${room}`, room_type: "T-DBL", room_type_name: "Double", status: "Checked In", source: "OTA",
  channel: "Booking.com", check_in_date: "2027-06-13", check_out_date: "2027-06-16", nights: 3, adults: 2, children: 0,
  paid_total: 100, balance_due: 0, ...extra,
})
const CARD = {
  language: "en", money: null, tax_label: "VAT", signature: null, signed_at_desk: false, guest_card: null, copy: 1,
  property: { property_name: "Hotel T", logo_url: null, address: "", gstin: null, phone: null, email: null, checkin_time: "15:00", checkout_time: "11:00" },
  readiness: { id_on_file: true, address_on_file: true, occupants: 1, pax: 2, precheckin_status: "Not sent", signed: false },
  reservation: { name: "RES-2027-00001", status: "Checked In", room_id: "Hotel T-302", room_number: "302", room: "302", room_type: "DBL",
    room_type_name: "Double", check_in_date: "2027-06-13", check_out_date: "2027-06-16", nights: 3, adults: 2, children: 0, rate_total: 100,
    advance_paid: 0, source: "OTA", channel: "Booking.com", special_requests: null },
  guest: { full_name: "Ana Ferro", phone: null, email: null, nationality: null, id_type: null, id_number: null },
  occupants: [], documents: [],
}

test("the search: how many in each list, what the server finds, the totals whole, and it is still there after a card", async () => {
  const [ana, luiz] = ["RES-2027-00001", "RES-2027-00031"]
  const people = [
    person(ana, "Ana Ferro", "adult", { main: true }), person(ana, "Nina Ferro", "child", { age: 8 }),
    person(luiz, "Luíz Prado", "adult", { main: true, guest_name: "Luíz Prado", room_number: "107" }),
  ]
  const page = await opened(() => house(people), {
    day: { in_house: [stay(ana, "Ana Ferro", "302"), stay(luiz, "Luíz Prado", "107", { source: "Website", channel: null, balance_due: 40 })] },
    found: { "099 123 456": [ana] }, card: CARD,
  })
  const count = (name, text) => page.getByRole("tab", { name: new RegExp(`${name}\\s*${text}`) }).waitFor()
  const box = page.getByPlaceholder("Guest, room, booking no.…")
  await count("In house", "2")
  // nobody in the open list, one in another: it says so, and a click goes there
  await box.fill("luiz 107")
  await count("In house", "1\\s*of 2")
  await count("Total guests staying", "1\\s*of 3")
  await page.getByRole("button", { name: "1 in In house" }).click()
  await page.getByRole("cell", { name: /Luíz Prado/ }).waitFor()
  assert.equal(await page.locator("tbody tr").count(), 1)
  await box.fill("31") // that booking, not every number with a 31
  await count("In house", "1\\s*of 2")
  // what is not on the screen comes from the server, with everybody of that booking; the totals stay whole
  await box.fill("099 123 456")
  await count("In house", "1\\s*of 2")
  await tab(page).click()
  await page.getByText("Filtered list: 2 of 3 people. The totals above are for everyone.").waitFor()
  await page.getByText("2 adults · 1 child", { exact: true }).waitFor()
  // the card: its booking one click away, and back to the same list with the same search
  await page.getByText("Nina Ferro").click()
  assert.equal(await page.getByRole("link", { name: "Open reservation" }).getAttribute("href"), `/reservations?open=${ana}`)
  await page.getByRole("link", { name: "In House" }).click()
  assert.equal(await box.inputValue(), "099 123 456")
  await page.getByText("Filtered list: 2 of 3 people.").waitFor()
  await page.getByRole("button", { name: "Clear search and filters" }).click()
  await count("Total guests staying", "3$")
  // the filters, and nobody at all: on to Reservations with the text
  await page.getByRole("tab", { name: /In house/ }).click()
  await page.getByLabel("Channel").selectOption("Direct")
  await page.getByLabel("Payment").selectOption("With a balance due")
  await count("In house", "1\\s*of 2")
  await box.fill("zzz")
  await page.getByText("No matches on this day.").waitFor()
  await page.getByRole("button", { name: "Search in Reservations" }).click()
  await page.getByText("reservations ?q=zzz").waitFor()
})
