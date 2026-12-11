// The rooms of a group that wait for their payment are rooms of the group: the
// server cancels and moves them with the rest, so the buttons are on and the
// question says how many. It asked "Cancel 1 room(s)?" and cancelled three. The
// real GroupControl runs in headless Chromium against a stubbed server:
//
//   node --test scripts/group-pending-payment.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import GroupControl from "./components/GroupControl"
import { AuthProvider } from "./lib/auth"
import { initLang } from "./lib/dir"

// the screen always runs under the desk's sign-in: its linked records ask it (HR-479)
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter><AuthProvider><GroupControl row={{ name: "GRP-1" }} reload={() => {}} /></AuthProvider></MemoryRouter>,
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
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

const detail = (statuses, today) => ({
  business_date: today,
  group: {
    rooms_total: statuses.length, name: "GRP-1", group_name: "Family T", company: null, status: "Confirmed",
    group_type: null, master_reservation: null, master_pays: null, in_house: 0, check_in_date: "2031-03-12",
    check_out_date: "2031-03-14", cutoff_date: null, released_on: null, holds_inventory: false, notes: null,
    attrition_pct: 0, deposit_due: 0,
  },
  pickup: [],
  money: { block_value: 0, booked: 300, deposits: 0, paid: 0, deposit_due: 0, due: 300 },
  attrition: { warn: false, pickup_pct: 100, days_to_cutoff: 0, fee_estimate: 0 },
  room_types: [],
  can_set_rate: false,
  rooming_list: statuses.map((status, i) => ({
    name: `RES-${i + 1}`, guest: `G-${i + 1}`, guest_name: `Guest ${i + 1}`, phone: null, room_type: "RT-1",
    room_type_name: "Apartment", room: `R-${i + 1}`, room_number: `10${i + 1}`, status, check_in_date: "2031-03-12",
    check_out_date: "2031-03-14", pays_own_charges: 0, own_balance: 0, amount: 100, is_master: false,
  })),
  event: null, master_folio: null, master_folio_status: null, master_folio_balance: 0,
})

/** The group's screen with rooms in these statuses, and the questions it asked (each answered no). */
async function open(statuses, today = "2031-03-01") {
  const asked = []
  const context = await browser.newContext()
  await context.addInitScript(() => localStorage.setItem("kamra-lang", "en"))
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.on("dialog", (dialog) => {
    asked.push(dialog.message())
    return dialog.dismiss()
  })
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const message = url.pathname.endsWith("kamra.api.group_detail") ? detail(statuses, today)
      : url.pathname.endsWith("kamra.api.whoami") ? { user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] }
      : {}
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByText("Family T", { exact: true }).waitFor()
  const button = (name) => page.getByRole("button", { name, exact: true })
  return { page, asked, button, close: () => context.close() }
}

test("one room paid and two waiting for their payment: cancelling and moving say three", async () => {
  const { page, asked, button, close } = await open(["Confirmed", "Pending Payment", "Pending Payment", "Cancelled"])
  await button("Cancel rooms").click()
  await button("Change dates").click()
  await page.getByLabel("New departure").fill("2031-03-15")
  await button("Apply").click()
  assert.equal(asked.length, 2)
  assert.match(asked[0], /^Cancel 3 room\(s\)\?/)
  assert.match(asked[1], /^Move 3 room\(s\) to 2031-03-12 → 2031-03-15\?/)
  // only the paid one can be checked in
  assert.equal(await button("Check in (1)").isEnabled(), true)
  await close()
})

test("every room waiting for its payment: they can be cancelled, moved and named, not checked in", async () => {
  const { page, button, close } = await open(["Pending Payment", "Pending Payment"])
  assert.equal(await button("Cancel rooms").isEnabled(), true)
  assert.equal(await button("Change dates").isEnabled(), true)
  assert.equal(await button("Check in (0)").isEnabled(), false)
  await page.getByLabel("Guest name for RES-2").fill("Another Guest")
  assert.equal(await button("Save names (1)").isEnabled(), true)
  await close()
})

test("the arrival date passed with the rooms still unpaid: the group is not done", async () => {
  const { page, close } = await open(["Pending Payment", "Pending Payment"], "2031-03-13")
  await page.getByText("2 of 2 rooms have a guest name.").waitFor()
  assert.equal(await page.getByText("every guest has checked out").count(), 0)
  await close()
})
