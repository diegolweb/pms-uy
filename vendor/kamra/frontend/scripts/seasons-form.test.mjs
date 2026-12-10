// The Seasons form (HR-463): before saving, it shows the price of each room type and
// party before and after, as the server works it out; it asks for the third person's
// price where the room charges by person; a season another one covers says so before it
// is saved; and Delete asks first, in every list. The real screen runs in headless
// Chromium against a stubbed server:
//
//   node --test scripts/seasons-form.test.mjs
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

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { ResourceScreen } from "./components/ResourceScreen"
import { channelRoomMappingsConfig, seasonsConfig } from "./screens/configs"
import { initLang } from "./lib/dir"

const config = location.hash === "#mappings" ? channelRoomMappingsConfig : seasonsConfig
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter><AuthProvider><ResourceScreen config={config} /></AuthProvider></MemoryRouter>,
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

const ROOM_TYPES = [
  { name: "Hotel T-DBL", room_type_name: "Double", base_occupancy: 2, adults_capacity: 2, extra_adult_price: 0 },
  { name: "Hotel T-TPL", room_type_name: "Triple", base_occupancy: 2, adults_capacity: 3, extra_adult_price: 20 },
]
const SEASON = {
  name: "SEA-1", season_name: "January", room_type: "Hotel T-TPL", start_date: "2027-01-04", end_date: "2027-01-17",
  adjustment_type: "Absolute", adjustment_value: 190, priced_by_occupancy: 1, extra_adult_price: 40, child_price: 40,
  days_of_week: "", priority: 0, minimum_nights: 5, disabled: 0,
}
const room = (over = {}) => ({
  room_type: "Hotel T-TPL", name: "Triple", covered: 1, acts: 1, changed: 1, covered_by: [],
  examples: [{ date: "2027-01-08", nights: 1, prices: [{ adults: 2, before: 190, after: 228 }, { adults: 3, before: 230, after: 276 }] }],
  ...over,
})

/** The list open; `server.preview` answers season_preview, `server.asked` and `server.sent` are what came. */
async function opened(screen = "seasons") {
  const server = { asked: [], sent: [], lists: [], preview: { problem: null, priority: 1, rooms: [room()] } }
  context = await browser.newContext({ locale: "en-GB", timezoneId: "America/Montevideo" })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, (route) => {
    const request = route.request()
    const url = new URL(request.url())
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
      const [, , , doctype, name] = url.pathname.split("/").map(decodeURIComponent)
      if (request.method() !== "GET") {
        server.sent.push({ method: request.method(), name, body: request.postDataJSON() })
        return json({ data: {} })
      }
      if (name) return json({ data: SEASON })
      if (doctype === "Season") server.lists.push(Object.fromEntries(url.searchParams))
      const mapping = { name: "CRM-1", connection: "CMC-1", room_type: "Hotel T-TPL", external_room_id: "x" }
      return json({ data: { Season: [SEASON], "Room Type": ROOM_TYPES, "Channel Room Mapping": [mapping] }[doctype] ?? [] })
    }
    if (url.pathname.endsWith("kamra.seasons.season_preview")) {
      server.asked.push(request.postDataJSON().season)
      return json({ message: server.preview })
    }
    if (url.pathname.endsWith("kamra.api.whoami"))
      return json({ message: { user: "adm@example.com", full_name: "Adm", roles: ["Hotel Admin"] } })
    if (url.pathname.endsWith("kamra.api.property_locale"))
      return json({ message: { currency: "USD", currency_symbol: "US$", id_types: [], payment_modes: [], instant_payment_modes: [] } })
    return json({ message: null })
  })
  await page.goto(`${ORIGIN}/#${screen}`)
  return { page, server }
}

async function fill(page, kind, value) {
  await page.getByRole("button", { name: "New", exact: true }).click()
  await page.getByLabel("Name").fill("Weekend")
  await page.getByLabel("Room type (blank = all)").selectOption({ label: "Triple" })
  await page.getByLabel("Start date").fill("2027-01-08")
  await page.getByLabel("End date (inclusive)").fill("2027-01-08")
  await page.getByLabel("Adjustment").selectOption(kind)
  await page.getByLabel({ Percent: /^Percentage/, Absolute: /^Price for 2/ }[kind]).fill(value)
}

test("the price before and after is shown before saving, for each party", async () => {
  const { page, server } = await opened()
  await fill(page, "Percent", "20")
  await page.getByRole("button", { name: "Fri" }).click()
  await page.getByText(/2 guests 190\S* → 228\S* · 3 guests 230\S* → 276/).waitFor()
  const asked = server.asked.at(-1)
  assert.deepEqual([asked.room_type, asked.adjustment_type, asked.adjustment_value, asked.start_date], ["Hotel T-TPL", "Percent", 20, "2027-01-08"])
  assert.equal(server.sent.length, 0, "nothing is saved to show it")
  await page.getByRole("button", { name: "Save", exact: true }).click()
  await page.getByRole("dialog").waitFor({ state: "detached" })
  const { body } = server.sent[0]
  assert.deepEqual([body.adjustment_type, body.adjustment_value, body.days_of_week], ["Percent", 20, "fri"])
})

test("a fixed price of a room that charges by person asks for the third person", async () => {
  const { page, server } = await opened()
  await fill(page, "Absolute", "250")
  await page.getByLabel("Third person").fill("40")
  await page.getByRole("button", { name: "Save", exact: true }).click()
  await page.getByRole("dialog").waitFor({ state: "detached" })
  const { body } = server.sent[0]
  assert.deepEqual([body.adjustment_value, body.extra_adult_price, body.priced_by_occupancy], [250, 40, 1])
  // and shows both when the season is opened again
  await page.getByRole("row", { name: /January/ }).click()
  assert.equal(await page.getByLabel("Price for 2").inputValue(), "190")
  assert.equal(await page.getByLabel("Third person").inputValue(), "40")
})

test("a season another one covers says so before it is saved", async () => {
  const { page, server } = await opened()
  server.preview = { problem: null, priority: 1, rooms: [room({
    acts: 0, changed: 0, examples: [],
    covered_by: [{ name: "SEA-1", season: "January", from: "2027-01-08", to: "2027-01-08", nights: 1 }],
  })] }
  await fill(page, "Percent", "20")
  await page.getByRole("button", { name: "Save", exact: true }).click()
  const told = page.getByRole("alert")
  await told.waitFor()
  assert.match(await told.innerText(), /does not change any price[\s\S]*Triple: “January” covers it/)
  assert.equal(server.sent.length, 0)
  await page.getByRole("button", { name: "Save anyway" }).click()
  await page.getByRole("dialog").waitFor({ state: "detached" })
  assert.equal(server.sent.length, 1)
})

test("Delete asks first, with the name and what happens to the price", async () => {
  const { page, server } = await opened()
  server.preview = { problem: null, priority: 0, rooms: [room({
    examples: [{ date: "2027-01-04", nights: 14, prices: [{ adults: 2, before: 190, after: 90 }, { adults: 3, before: 230, after: 110 }] }],
  })] }
  await page.getByRole("row", { name: /January.*Triple/ }).click()
  await page.getByRole("button", { name: "Delete" }).click()
  const told = page.getByRole("alert")
  await told.waitFor()
  assert.match(await told.innerText(), /Delete “January”[\s\S]*2 guests 190\S* → 90\S* · 3 guests 230\S* → 110\S* \(14 nights\)/)
  assert.equal(server.sent.length, 0)
  await page.getByRole("button", { name: "Keep" }).click()
  await page.getByRole("button", { name: "Delete" }).click()
  await page.getByRole("button", { name: "Delete for good" }).click()
  await page.getByRole("dialog").waitFor({ state: "detached" })
  assert.deepEqual(server.sent.map((s) => [s.method, s.name]), [["DELETE", "SEA-1"]])
})

test("and so does a list that only says what happens", async () => {
  const { page, server } = await opened("mappings")
  await page.getByRole("row", { name: /CMC-1/ }).click()
  await page.getByRole("button", { name: "Delete" }).click()
  assert.match(await page.getByRole("alert").innerText(), /Hotel T-TPL[\s\S]*stops sending its availability/)
  assert.equal(server.sent.length, 0)
})

test("the list says the room type and the minimum, and filters on the server", async () => {
  const { page, server } = await opened()
  await page.getByRole("row", { name: /January.*Triple.*5/ }).waitFor()
  await page.getByRole("combobox").first().selectOption({ label: "Triple" })
  await page.waitForTimeout(300)
  const last = server.lists.at(-1)
  assert.ok(JSON.parse(last.filters).some(([f, , v]) => f === "room_type" && v === "Hotel T-TPL"))
  assert.equal(last.limit_page_length, "50")
})
