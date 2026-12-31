// What the desk's lists say about money and stays (HR-450): Billing shows what is owed
// back to a guest (it said "0", in green); Reservations shows the booking just made
// without a reload, and a guest still in the room after the departure day. The real
// screens run in headless Chromium against a stubbed server:
//
//   node --test scripts/desk-lists.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"

// the shell's own part: refreshKey grows when a booking is made or anything changes
const ENTRY = `
import { useState } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes, useNavigate } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { CashierAuthProvider } from "./lib/cashierAuth"
import { ResourceScreen } from "./components/ResourceScreen"
import Billing from "./screens/Billing"
import { reservationsConfig } from "./screens/configs"
import { initLang } from "./lib/dir"

function Shell() {
  const [refreshKey, setRefreshKey] = useState(0)
  window.go = useNavigate()
  window.changed = () => setRefreshKey((k) => k + 1)
  return <Outlet context={{ refreshKey, canBook: true, openBooking: () => {} }} />
}

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={[location.hash.slice(1)]}>
    <AuthProvider>
      <CashierAuthProvider>
        <Routes>
          <Route element={<Shell />}>
            <Route path="/billing" element={<Billing />} />
            <Route path="/reservations" element={<ResourceScreen config={reservationsConfig} />} />
          </Route>
        </Routes>
      </CashierAuthProvider>
    </AuthProvider>
  </MemoryRouter>,
))
`

let bundle
let browser
let context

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
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => context?.close())

const folio = (name, balance) => ({
  name, guest_name: `Guest ${name}`, status: "Open", invoice_number: null, grand_total: 100, payments_total: 100 - balance, balance,
})
const stay = (name, status, check_in_date, check_out_date) => ({
  name, guest_name: `Guest ${name}`, room: "Hotel T-104", status, check_in_date, check_out_date, source: "Manual",
  amount_after_tax: 180, advance_paid: 0,
})

/** The screen open; `server.rows` is what each doctype's list holds, `server.lists` what was asked. */
async function opened(screen, rows) {
  const server = { rows, lists: [], searches: [], found: [] }
  context = await browser.newContext({ locale: "en-GB", timezoneId: "America/Montevideo" })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.clock.setFixedTime(new Date("2027-06-14T15:00:00Z"))
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    const json = (body) => route.fulfill({ contentType: "application/json", body: JSON.stringify(body) })
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: '<!doctype html><body><div id="root"></div><script type="module" src="/app.js"></script></body>',
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    if (url.pathname.startsWith("/api/resource/")) {
      const doctype = decodeURIComponent(url.pathname.split("/")[3])
      server.lists.push(Object.fromEntries([...url.searchParams].map(([k, v]) => [k, /^\[/.test(v) ? JSON.parse(v) : v])))
      const asked = (name) => (server.lists.at(-1).filters ?? []).find?.(([field]) => field === name)?.[2]
      const [status, names] = [asked("status"), asked("name")]
      return json({
        data: (server.rows[doctype] ?? []).filter((r) => (!status || r.status === status) && (!names || names.includes(r.name))),
      })
    }
    if (url.pathname.endsWith("kamra.reservation_search.search")) {
      const search = JSON.parse(route.request().postData())
      server.searches.push(search)
      return json({ message: server.found.filter((n) =>
        !search.status || server.rows.Reservation.some((r) => r.name === n && r.status === search.status)) })
    }
    if (url.pathname.endsWith("kamra.api.whoami"))
      return json({ message: { user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] } })
    if (url.pathname.endsWith("kamra.api.property_locale"))
      return json({ message: { currency: "USD", currency_symbol: "US$", id_types: [], payment_modes: ["Cash"], instant_payment_modes: [] } })
    return json({ message: /guests_owing$|audit_history$/.test(url.pathname) ? [] : null })
  })
  await page.goto(`${ORIGIN}/#/${screen}`)
  return { page, server }
}

const row = (page, name) => page.getByRole("row", { name: new RegExp(name) })

test("Billing: what is owed back to the guest is said, not a zero", async () => {
  const { page } = await opened("billing", { Folio: [folio("F-1", -100.5), folio("F-2", 0), folio("F-3", 40)] })
  const balance = async (name) => (await row(page, name).getByRole("cell").last().innerText()).trim()
  await row(page, "F-1").first().waitFor()
  assert.match(await balance("F-1"), /^\D*100\.50 in credit$/)
  assert.match(await balance("F-2"), /^\D*0\.00$/)
  assert.match(await balance("F-3"), /^\D*40(\.00)?$/)
})

test("Reservations: a booking just made is there without a reload", async () => {
  const first = stay("RES-T-1", "Confirmed", "2027-06-15", "2027-06-16")
  const { page, server } = await opened("reservations", { Reservation: [first] })
  await row(page, "RES-T-1").waitFor()
  server.rows.Reservation = [first, stay("RES-T-2", "Confirmed", "2027-06-15", "2027-06-16")]
  await page.evaluate(() => window.changed())
  await row(page, "RES-T-2").waitFor()
})

test("Reservations: a guest still in the room after the departure day is asked for", async () => {
  const { page, server } = await opened("reservations", {
    Reservation: [stay("RES-T-1", "Checked In", "2027-06-10", "2027-06-13")],
  })
  await page.getByRole("combobox").first().selectOption("") // the list opens on Confirmed
  await row(page, "RES-T-1").waitFor()
  const asked = server.lists.findLast((l) => l.fields?.includes("check_out_date"))
  assert.deepEqual(asked.or_filters, [["check_out_date", ">=", "2027-06-14"], ["status", "=", "Checked In"]])
  assert.ok(!asked.filters.some(([field]) => field === "check_out_date"), "the date alone does not decide")
})

// The founder, 26-12: the list opens on the confirmed ones; 31-12: «si buscas un número de reserva no aparece nada». A
// guest in house or a cancelled booking is found with the screen just opened, whatever its status (69G, 100A).
test("Reservations: opens on Confirmed, and a search looks at every status unless one is picked", async () => {
  const { page, server } = await opened("reservations", {
    Reservation: [
      stay("RES-T-1", "Confirmed", "2027-06-15", "2027-06-16"),
      stay("RES-T-2", "Checked In", "2027-06-13", "2027-06-16"),
    ],
  })
  const status = page.getByRole("combobox").first()
  const box = page.getByPlaceholder("Guest, room, booking no.…")
  await row(page, "RES-T-1").waitFor()
  assert.equal(await status.inputValue(), "Confirmed")
  assert.equal(await row(page, "RES-T-2").count(), 0)
  server.found = ["RES-T-2"]
  await box.fill("RES-T-2")
  await row(page, "RES-T-2").waitFor()
  assert.equal(await status.inputValue(), "", "the list says it looks at all of them")
  assert.equal(await row(page, "RES-T-1").count(), 0)
  assert.deepEqual(server.searches.at(-1), { property: "Hotel T", query: "RES-T-2" })
  // a status picked while searching is respected, and one click away from all of them again
  await status.selectOption("Confirmed")
  await page.getByText("Nothing with status “Confirmed” in this search.").waitFor()
  assert.equal(server.searches.at(-1).status, "Confirmed")
  await page.getByRole("button", { name: "Search in all statuses" }).click()
  await row(page, "RES-T-2").waitFor()
  assert.equal(await box.inputValue(), "RES-T-2", "the search stays")
})

test("Reservations: without the text it is as it was, and ?q= opens it with one", async () => {
  const { page, server } = await opened("reservations", {
    Reservation: [
      stay("RES-T-1", "Confirmed", "2027-06-15", "2027-06-16"),
      stay("RES-T-2", "Checked In", "2027-06-13", "2027-06-16"),
    ],
  })
  const status = page.getByRole("combobox").first()
  const box = page.getByPlaceholder("Guest, room, booking no.…")
  await row(page, "RES-T-1").waitFor()
  server.found = ["RES-T-2"]
  await page.evaluate(() => window.go("/reservations?q=5473925505"))
  await row(page, "RES-T-2").waitFor()
  assert.equal(await box.inputValue(), "5473925505")
  await box.fill("")
  await row(page, "RES-T-1").waitFor()
  assert.equal(await status.inputValue(), "Confirmed")
  assert.equal(await row(page, "RES-T-2").count(), 0)
})

// The night audit and the search send to a guest in the house («Extend a stay»): the
// address names the status, and a booking's own link opens it whatever its status (69G).
test("Reservations: the address names the status, also with the list open, and ?open= opens any booking", async () => {
  const { page } = await opened("reservations?status=Checked%20In", {
    Reservation: [
      stay("RES-T-1", "Confirmed", "2027-06-15", "2027-06-16"),
      stay("RES-T-2", "Checked In", "2027-06-13", "2027-06-16"),
    ],
  })
  const status = page.getByRole("combobox").first()
  const go = (to) => page.evaluate((path) => window.go(path), to)
  await row(page, "RES-T-2").waitFor()
  assert.equal(await status.inputValue(), "Checked In")
  await go("/reservations")
  await row(page, "RES-T-1").waitFor()
  assert.equal(await status.inputValue(), "Confirmed")
  await go("/reservations?status=Checked%20In")
  await row(page, "RES-T-2").waitFor()
  await status.selectOption("Cancelled")
  await go("/reservations?status=Checked%20In") // the same link again
  await row(page, "RES-T-2").waitFor()
  await go("/reservations?status=Nonsense")
  await row(page, "RES-T-1").waitFor()
  assert.equal(await status.inputValue(), "Confirmed")
  const asked = page.waitForRequest((r) => r.url().endsWith("/api/resource/Reservation/RES-T-2"))
  await go("/reservations?open=RES-T-2")
  await asked
  await page.getByRole("dialog").waitFor()
})
