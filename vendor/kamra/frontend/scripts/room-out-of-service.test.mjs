// "Out of order (repairs)" with dates takes the room off sale on those dates and
// no others. The Out of Order status has no dates: set along with the hold, it
// closed the room on every night of the year, and kept it closed after the
// repairs (HR-445). The real RoomDrawer runs in headless Chromium against a
// stubbed server:
//
//   node --test scripts/room-out-of-service.test.mjs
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
const STATUS = "kamra.api.set_housekeeping_status"
const BLOCK = "kamra.api.create_room_block"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import RoomDrawer from "./components/RoomDrawer"
import { initLang } from "./lib/dir"

const nothing = () => {}
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter>
    <RoomDrawer room="HT-104" initialTab="status" onClose={nothing} onChanged={nothing}
      onCheckOut={nothing} onCheckIn={nothing} onMove={nothing} />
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
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

const detail = (status) => ({
  date: "2026-12-10",
  room: {
    name: "HT-104", property: "Hotel T", room_number: "104", room_type: "RT-1", room_type_name: "Apartment",
    floor: null, housekeeping_status: status, occupancy_status: "Vacant", notes: null,
  },
  room_type: {}, photos: [], stay: null, next_arrival: null, blocks: [], tasks: [],
  can: { supervise: true, block: true, desk: true },
})

/** Take the room out for repairs from today, as the desk does; what the server was asked to write. */
async function takeOut(status) {
  const sent = []
  const context = await browser.newContext()
  await context.addInitScript(() => localStorage.setItem("kamra-lang", "en"))
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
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
    const method = url.pathname.replace("/api/method/", "")
    if (method === STATUS || method === BLOCK) sent.push({ method, ...route.request().postDataJSON() })
    const message = method === "kamra.rooms.room_detail" ? detail(status) : {}
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
  })
  await page.goto(`${ORIGIN}/`)
  const take = page.getByRole("button", { name: "Take out of service", exact: true })
  await take.click()
  await page.getByRole("button", { name: "Out of order (repairs)", exact: true }).click()
  await take.click() // the form's own: the one that opened it is gone
  await take.waitFor()
  await page.getByText("Why?", { exact: true }).waitFor({ state: "detached" })
  await context.close()
  return sent
}

for (const status of ["Clean", "Out of Order"]) {
  test(`repairs with dates on a room that is ${status}: only the dates close it, and it needs a clean after`, async () => {
    const [block, hk, ...more] = await takeOut(status)
    assert.deepEqual([block.method, block.from_date, block.to_date, block.reason],
      [BLOCK, "2026-12-10", "2026-12-11", "Maintenance"])
    assert.deepEqual([hk.method, hk.status], [STATUS, "Dirty"])
    assert.deepEqual(more, [])
  })
}
