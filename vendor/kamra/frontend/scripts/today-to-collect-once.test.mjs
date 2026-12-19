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
  constructor() {
    this.asked = []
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
        return reply(SNAPSHOT)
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
async function opened(server, { remembered = false } = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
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
