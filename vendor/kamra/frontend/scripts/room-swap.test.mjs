// Swap Rooms (82A): two guests to come exchange rooms. Each menu finds a booking by name, reference, date or room and
// tells apart two of the same name; what stops the swap is said before the button, which stays off; the question names
// who gets which room, and what is sent is what was shown. The real screen in headless Chromium, a stubbed server:
//
//   node --test scripts/room-swap.test.mjs          (SHOTS=<dir>: also its pictures at 1280 and 390, with its styles)

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { chromium } from "playwright"
import { viteGlob } from "./esbuild-vite-glob.mjs"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import RoomSwap from "./screens/RoomSwap"
import { initLang } from "./lib/dir"
initLang().then(() => createRoot(document.getElementById("root")!).render(<MemoryRouter><RoomSwap /></MemoryRouter>))
`
const row = (n, guest_name, room_number, room_type_name, its = {}) => ({
  reservation: `RES-T-${n}`, guest_name, check_in_date: "2026-12-29", check_out_date: "2027-01-03", nights: 5, adults: 2,
  children: 0, room: room_number && `H-${room_number}`, room_number, room_type_name, sold_type_name: null,
  channel: "Booking.com", amount_after_tax: 1050, ...its,
})
const ROWS = [
  row("0045", "Ana Pérez", "108", "Doble"),
  row("0044", "Ana Pérez", "109", "Triple", { amount_after_tax: 1250 }),
  row("0048", "Bruno Díaz", "116", "Doble", { channel: "Airbnb" }),
  row("0070", "Carla Sosa", null, "Doble", { check_in_date: "2027-01-10", check_out_date: "2027-01-12", nights: 2, channel: "Website" }),
]

let bundle, css = "", browser
const open = []
before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl", ".css": "empty" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  if (process.env.SHOTS) {
    const { compile } = await import("@tailwindcss/node")
    const { Scanner } = await import("@tailwindcss/oxide")
    const sheet = await compile(fs.readFileSync(path.join(SRC, "index.css"), "utf8"), { base: SRC, onDependency() {} })
    css = sheet.build(new Scanner({ sources: [{ base: SRC, pattern: "**/*.tsx", negated: false }] }).scan())
  }
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => Promise.all(open.splice(0).map((p) => p.context().close())))

/** The screen in Spanish. `check`: what the server says of a pair; `refuse`: what it answers to the swap, once. */
async function show({ check = () => ({ problems: [], notices: [] }), refuse, width = 1280 } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  open.push(page)
  page.setDefaultTimeout(5000)
  Object.assign(page, { sent: [], asked: [], say: true })
  page.on("dialog", (d) => { page.asked.push(d.message()); return page.say ? d.accept() : d.dismiss() })
  let rows = ROWS
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/")
      return route.fulfill({ contentType: "text/html", body: `<!doctype html><meta name=viewport content="width=device-width"><style>${css}</style><div id="root" style="padding:16px"></div><script type="module" src="/app.js"></script>` })
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const its = () => route.request().postDataJSON()
    switch (url.pathname.replace("/api/method/", "")) {
      case "kamra.room_swap.swap_candidates": return reply(rows)
      case "kamra.room_swap.swap_preview": return reply(check(its()))
      case "kamra.room_swap.swap_rooms": {
        page.sent.push(its())
        if (refuse) {
          const message = refuse
          refuse = null
          return route.fulfill({ status: 417, contentType: "application/json", body: JSON.stringify({
            exc_type: "ValidationError", _server_messages: JSON.stringify([JSON.stringify({ message })]) }) })
        }
        const [a, b] = [its().reservation, its().other].map((n) => rows.find((r) => r.reservation === n))
        const into = (r, o) => ({ ...r, room: o.room, room_number: o.room_number, room_type_name: o.room_type_name, sold_type_name: r.room_type_name })
        const now = { a: into(a, b), b: into(b, a) }
        rows = rows.map((r) => r === a ? now.a : r === b ? now.b : r)
        return reply({ ok: true, ...now })
      }
      default: return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByRole("heading", { name: "Intercambiar Habitaciones" }).waitFor()
  return page
}
const menu = (page, name) => page.getByRole("combobox", { name, exact: true })
const button = (page) => page.getByRole("button", { name: "Intercambiar Habitaciones" })
async function pick(page, name, text) {
  await menu(page, name).click()
  await menu(page, name).fill(text)
  await page.getByRole("option").first().click()
}
async function shot(page, name) {
  if (process.env.SHOTS) await page.screenshot({ path: path.join(process.env.SHOTS, `${name}.png`), fullPage: true })
}

test("a booking is found by name, reference, date or room, and two of the same name are told apart", async () => {
  const page = await show()
  await page.getByText("Solo aparecen las reservas confirmadas que todavía no han hecho el check-in.").waitFor()
  await menu(page, "Cambiar a").click()
  const options = page.getByRole("option")
  assert.equal(await options.count(), 4)
  for (const [text, refs] of [["perez", ["0045", "0044"]], ["t-0048", ["0048"]], ["10/01/2027", ["0070"]], ["perez 109", ["0044"]]]) {
    await menu(page, "Cambiar a").fill(text)
    const found = await options.allInnerTexts()
    assert.deepEqual(found.map((f) => /RES-T-(\d+)/.exec(f)[1]), refs, text)
  }
  assert.match((await options.allInnerTexts())[0], /Ana Pérez\s*Habitación 109\s*29\/12\/2026 → 03\/01\/2027 · RES-T-0044/)
  await options.first().click()
  await menu(page, "por").click()
  assert.equal(await options.count(), 3) // never the one chosen on the other side
})

test("what stops it is said before the button, which stays off", async () => {
  const why = "La habitación 108 (Doble) es para 2 personas y en la reserva de Bruno Díaz son 3."
  const page = await show({ check: () => ({ problems: [why], notices: [] }) })
  await pick(page, "Cambiar a", "108")
  assert.equal(await button(page).isDisabled(), true)
  await pick(page, "por", "bruno")
  await page.getByRole("alert").getByText(why).waitFor()
  assert.equal(await button(page).isDisabled(), true)
  await shot(page, "no-1280")
})

test("it asks who gets which room, sends what was shown, and shows both as they are after", async () => {
  for (const width of [1280, 390]) {
    const page = await show({ width, check: () => ({ problems: [], notices: ["Ana Pérez (RES-T-0044) pasa de Triple a Doble y conserva su precio: US$1.250,00. Si le corresponde otro, cámbielo desde su reserva."] }) })
    await menu(page, "Cambiar a").click()
    await shot(page, `menu-${width}`)
    await pick(page, "Cambiar a", "108")
    await pick(page, "por", "109")
    await page.getByText("conserva su precio").waitFor()
    await shot(page, `antes-${width}`)
    page.say = false
    await button(page).click()
    assert.deepEqual(page.sent, [])
    page.say = true
    await button(page).click()
    await page.getByRole("status").waitFor()
    assert.equal(page.asked[1], "¿Está seguro de que desea asignar la habitación 109 a Ana Pérez (RES-T-0045), y la habitación 108 a Ana Pérez (RES-T-0044)?")
    assert.deepEqual(page.sent, [{ reservation: "RES-T-0045", other: "RES-T-0044", room_a: "H-108", room_b: "H-109" }])
    assert.equal(await page.getByRole("status").innerText(),
      "Listo: Ana Pérez (RES-T-0045) tiene la habitación 109 y Ana Pérez (RES-T-0044), la 108. Los precios no cambiaron.")
    const [first] = await page.locator("section dl").allInnerTexts()
    assert.match(first, /109 · Triple/)
    assert.match(first, /Tipo que reservó\s*Doble/)
    await shot(page, `hecho-${width}`)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "no sideways scroll")
    await button(page).click() // undone by pressing it again, with the rooms they have now
    await page.waitForFunction(() => document.querySelector("section dl").innerText.includes("108"))
    assert.deepEqual([page.sent[1].room_a, page.sent[1].room_b], ["H-109", "H-108"])
  }
})

test("a refusal of the server is shown as it says it", async () => {
  const page = await show({ refuse: "Una de las reservas cambió mientras miraba. Revísela y vuelva a intentarlo." })
  await pick(page, "Cambiar a", "108")
  await pick(page, "por", "116")
  await button(page).click()
  await page.getByRole("alert").getByText("cambió mientras miraba").waitFor()
  assert.equal(await page.getByRole("status").count(), 0)
})
