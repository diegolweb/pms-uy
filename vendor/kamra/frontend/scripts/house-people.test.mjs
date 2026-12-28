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
import InHouse from "./screens/InHouse"
import { initLang } from "./lib/dir"
const Card = () => <p>card {useLocation().pathname}</p>
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/in-house"]}><Routes><Route element={<Outlet context={{ refreshKey: 0 }} />}>
    <Route path="/in-house" element={<InHouse />} /><Route path="/grc/:name" element={<Card />} />
  </Route></Routes></MemoryRouter>))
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
async function opened(answer) {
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
      return json({ date: asked, today: "2027-06-14", arrivals: [], departures: [], in_house: [], rooms: [] })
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
