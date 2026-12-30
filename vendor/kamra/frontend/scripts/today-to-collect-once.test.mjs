// Today asks kamra.channel_payments.to_collect ONCE per load, not twice at
// the same time (HR-542): the list is the heaviest call on Today (1-2 s on a
// real hotel), and the second one, asked while the first was still on its
// way, only doubled the server's work. A new refreshKey (a change in the
// hotel, an action on another screen) still asks again: the card is never
// left with an old list. The real AppShell and the real Today run in
// headless Chromium against a stubbed server:
//
//   node --test scripts/today-to-collect-once.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const PROPERTY = "Hotel T"

// the panel as main.tsx mounts it (the sign-in gate, the shell, Today on "/"),
// without StrictMode: a built panel runs each effect once
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { CashierAuthProvider } from "./lib/cashierAuth"
import App from "./App"
import { initLang } from "./lib/dir"
import { flows } from "./components/AgentGuide"

;(window as any).flows = flows  // the assistant's guide, asked by its own test

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/"]}>
    <AuthProvider>
      <CashierAuthProvider>
        <App />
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

const LOCALE = {
  currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_label: "IVA", tax_id_label: "RUT",
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash", "Card"],
  instant_payment_modes: [], outlet_payment_modes: ["Cash", "Card"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_charge_words: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const LAYOUT = {
  top: ["kpis"],
  left: ["booking_requests", "platform_collections", "arrivals", "departures"],
  right: ["room_board", "in_house", "housekeeping", "open_tasks"],
  hidden: ["open_tasks"],
}

const SNAPSHOT = {
  date: "2026-12-19", today: "2026-12-19", arrivals: [], departures: [], in_house: [], rooms: [], minutes_saved_30d: 0,
}

const TO_COLLECT = {
  count: 1, total: 45.31, today: "2026-12-19",
  refunds: { count: 0, total: 0 },
  rows: [{
    name: "RES-1", guest_name: "Guest RES-1", channel: "Booking.com", ota_ref_tail: null, status: "Checked In",
    collector: "Hotel", check_in_date: "2026-12-18", nights: 2, charge_from: null, free_cancel_until: null,
    amount: 45.31, folio: null, state: "in_house",
  }],
}

/** The panel's server; `asked` counts each method, in order of asking. */
class Server {
  constructor(snapshot = SNAPSHOT) {
    this.asked = []
    this.sent = {}
    this.snapshot = snapshot
  }

  count(method) {
    return this.asked.filter((m) => m === method).length
  }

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
    this.asked.push(method)
    this.sent[method] = route.request().postData() ?? url.search
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.property_locale":
        return reply(LOCALE)
      case "kamra.languages.enabled_ui_languages":
        return reply({ enabled: ["en", "es", "pt"] })
      case "kamra.public_api.site_info":
        return reply({ demo_mode: false, source_code: [] })
      case "kamra.api.my_properties":
        return reply([{ name: PROPERTY, property_name: PROPERTY, city: null }])
      case "kamra.api.enabled_modules":
      case "kamra.apps.my_apps":
        return reply([])
      case "kamra.notifications.bell":
        return reply({ modules: [], unread: 0, items: [] })
      case "kamra.today_layout.get_today_layout":
        return reply({ layout: LAYOUT, source: "default", property_default: LAYOUT, built_in: LAYOUT, can_set_default: false })
      case "kamra.api.front_desk_snapshot":
        return reply(this.snapshot)
      case "kamra.channel_payments.to_collect":
        // the heavy one: a real hotel answers it in 1-2 s
        await new Promise((r) => setTimeout(r, 400))
        return reply(TO_COLLECT)
      default:
        return reply(null)
    }
  }
}

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})

/** Opens the panel on Today; `remembered`: this browser has the property's pack from an earlier visit. */
async function opened(server, { remembered = false, width = 1280 } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } })
  await context.addInitScript(([p, pack]) => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", p)
    if (pack) localStorage.setItem("kamra_locale", JSON.stringify(pack))
    sessionStorage.setItem("kamra:app", "front-desk")
  }, [PROPERTY, remembered ? LOCALE : null])
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  // the realtime socket's fallback poll (lib/realtime.ts) is a new refreshKey: its clock is ours
  await page.clock.install()
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  await page.getByText("Por cobrar y por devolver").waitFor()
  // whatever else the load sets off (the property's pack, the layout) has landed by now
  await page.waitForTimeout(1500)
  return page
}

// Today's calls that the shell's refreshKey sets off: each one, once per load
const TODAY_CALLS = [
  "kamra.channel_payments.to_collect",
  "kamra.booking_requests.booking_requests",
  "kamra.api.front_desk_snapshot",
  "kamra.dashboards.property_dashboard",
]

const once = (server) => Object.fromEntries(TODAY_CALLS.map((m) => [m, server.count(m)]))
const ONCE = Object.fromEntries(TODAY_CALLS.map((m) => [m, 1]))

describe("Today asks for its lists once per load", () => {
  test("a browser that has the property's pack from an earlier visit", async () => {
    const server = new Server()
    const page = await opened(server, { remembered: true })
    assert.deepEqual(once(server), ONCE, server.asked.join("\n"))
    assert.match(await page.locator("#root").innerText(), /US\$45,31/)
    assert.deepEqual(page.errors, [])
  })

  test("a new browser: the screen waits for the pack, then asks once, in its money", async () => {
    const server = new Server()
    const page = await opened(server)
    assert.deepEqual(once(server), ONCE, server.asked.join("\n"))
    assert.ok(
      server.asked.indexOf("kamra.api.property_locale") < server.asked.indexOf("kamra.channel_payments.to_collect"),
      server.asked.join("\n"),
    )
    assert.match(await page.locator("#root").innerText(), /US\$45,31/)
    assert.deepEqual(page.errors, [])
  })

  test("a new refreshKey (a change in the hotel) asks for the list again", async () => {
    const server = new Server()
    const page = await opened(server, { remembered: true })
    assert.equal(server.count("kamra.channel_payments.to_collect"), 1, server.asked.join("\n"))
    // no socket here: the shell's fallback poll (25 s) says something changed; the card's own minute is not up
    await page.clock.runFor(26_000)
    await page.waitForTimeout(1000)
    assert.equal(server.count("kamra.channel_payments.to_collect"), 2, server.asked.join("\n"))
    assert.deepEqual(page.errors, [])
  })
})

// 91D: past midnight Today is still on the day before until the close, and who has an early flight leaves in those
// hours. They are in a group of their own, under their day; the tile and the day's own list keep counting the hotel's day.
const stay = (name, guest_name, room, check_in_date, check_out_date) => ({
  name, guest_name, room: `HR-${room}`, room_type: "DBL", room_type_name: "Doble", status: "Checked In", source: "Direct",
  check_in_date, check_out_date, nights: 2, adults: 2, children: 0, paid_total: 200, balance_due: 0, covered: 0,
  group_owes: 0, to_give_back: 0,
})
const LATE = stay("RES-L", "Queda De Ayer", "101", "2026-12-26", "2026-12-28")
const EARLY = [
  stay("RES-A", "Vuela Temprano", "102", "2026-12-27", "2026-12-29"),
  stay("RES-B", "Vuela También", "103", "2026-12-27", "2026-12-29"),
]
const STAYS_ON = stay("RES-C", "Sigue Alojada", "104", "2026-12-28", "2026-12-30")
const HOUSE = { ...SNAPSHOT, business_date: "2026-12-28", in_house: [LATE, ...EARLY, STAYS_ON] }
const NIGHT = { ...HOUSE, date: "2026-12-28", today: "2026-12-28", calendar_today: "2026-12-29", departures: [LATE] }
const DAY = { ...HOUSE, date: "2026-12-29", today: "2026-12-29", calendar_today: "2026-12-29", departures: [LATE, ...EARLY] }

/** The card «Salidas»: the innermost block with its title and its rows. */
const card = (page) => page.locator("div", { has: page.getByRole("heading", { name: "Salidas", exact: true }) })
  .filter({ has: page.getByText("Queda De Ayer") }).last()
const names = (scope) => scope.locator("li").evaluateAll((all) =>
  all.map((li) => ["Queda De Ayer", "Vuela Temprano", "Vuela También", "Sigue Alojada"].find((n) => li.innerText.includes(n))))

describe("who leaves on the calendar's day, past midnight", () => {
  for (const width of [390, 1280])
    test(`a group of their own until the close, out several at once (${width})`, async () => {
      const server = new Server(NIGHT)
      const page = await opened(server, { remembered: true, width })
      const early = page.getByRole("region", { name: /^Salidas · mar.* 29 dic/ })
      assert.deepEqual(await names(early), ["Vuela Temprano", "Vuela También"])
      assert.deepEqual(await names(card(page)), ["Queda De Ayer", "Vuela Temprano", "Vuela También"])
      assert.deepEqual((await card(page).locator("h3").allInnerTexts()).filter((x) => /dic/.test(x)).map((x) => x.match(/\d+/)[0]),
        ["28", "29"])
      assert.equal(await early.getByRole("link").getAttribute("href"), "/in-house?tab=departures&date=2026-12-29")
      // the tile keeps the hotel's day
      const tile = page.locator('a[href="/in-house?tab=departures"]').filter({ hasText: "Salidas" })
      assert.match(await tile.innerText(), /(^|\D)1(\D|$)/)
      await early.getByLabel("Seleccionar todo").check()
      await early.getByText("2 seleccionados").waitFor()
      await early.getByRole("button", { name: "Hacer el check-out" }).first().click()
      await page.waitForTimeout(500)
      const sent = decodeURIComponent(server.sent["kamra.api.bulk_stays"] ?? "")
      assert.match(sent, /RES-A.*RES-B/)
      assert.doesNotMatch(sent, /RES-L|RES-C/)
      assert.deepEqual(page.errors, [])
    })

  test("by day, and once the day is closed, one list as always", async () => {
    // a server from before, which does not say the calendar's day, is the same
    for (const snapshot of [DAY, { ...DAY, calendar_today: undefined }]) {
      const page = await opened(new Server(snapshot), { remembered: true })
      assert.deepEqual(await names(card(page)), ["Queda De Ayer", "Vuela Temprano", "Vuela También"])
      assert.equal(await page.getByRole("region", { name: /^Salidas ·/ }).count(), 0)
      assert.equal(await card(page).getByLabel("Seleccionar todo").count(), 1)
      assert.deepEqual(page.errors, [])
    }
  })

  // the day each guest leaves, as «Huéspedes alojados» says it: in the table and in the phone's list
  const WHEN = /Salida vencida desde [^\n]*\d+ dic|Vencida desde [^\n]*\d+ dic|Hoy|Mañana|En \d+ días/
  const told = async (page) => {
    const of = (rows) => rows.evaluateAll((all) => all.map((r) => r.innerText))
    const pick = (texts) => Object.fromEntries([LATE, ...EARLY, STAYS_ON].map((x) =>
      [x.name, texts.find((t) => t.includes(x.guest_name))?.match(WHEN)?.[0]]))
    return [pick(await of(page.locator("table tbody tr"))),
      pick((await of(page.locator("li"))).filter((t) => !t.includes("Hacer el check-out")))]
  }

  test("«Huéspedes alojados» at 05:00: today is the calendar's for who leaves on it, and tomorrow the next", async () => {
    const page = await opened(new Server(NIGHT), { remembered: true })
    const right = { "RES-L": "Hoy", "RES-A": "Hoy", "RES-B": "Hoy", "RES-C": "Mañana" }
    assert.deepEqual(await told(page), [right, right])
  })

  test("«Huéspedes alojados» by day, as always", async () => {
    const page = await opened(new Server(DAY), { remembered: true })
    for (const said of await told(page)) {
      assert.match(said["RES-L"], /encida desde .*28 dic/)
      assert.deepEqual([said["RES-A"], said["RES-B"], said["RES-C"]], ["Hoy", "Hoy", "Mañana"])
    }
  })

  test("the assistant's «who is checking out?» puts first, as leaving today, who leaves on the calendar's day", async () => {
    const page = await opened(new Server(NIGHT), { remembered: true })
    for (const snapshot of [NIGHT, DAY]) {
      const choices = await page.evaluate(async (s) =>
        (await window.flows().checkout.steps[0].load({}, { snapshot: async () => s })).choices, snapshot)
      assert.deepEqual(choices.map((c) => [c.label, c.hint.startsWith("Sale hoy")]),
        [[LATE.guest_name, true], [EARLY[0].guest_name, true], [EARLY[1].guest_name, true], [STAYS_ON.guest_name, false]])
    }
  })
})
