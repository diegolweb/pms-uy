// Today › "To collect and to refund": what is owed back, and what is still to
// collect, to the cent - as the booking, the folio and check-out say it. It
// wrote US$35 for a refund of US$34.91 (HR, J2-14). The real
// PlatformCollections runs in headless Chromium against a stubbed server:
//
//   node --test scripts/today-collections-cents.test.mjs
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
import { AuthProvider } from "./lib/auth"
import PlatformCollections from "./components/PlatformCollections"
import { initLang } from "./lib/dir"
import { loadLocale } from "./lib/money"

// as the app does before Today shows: the property's money (US$, es-UY)
Promise.all([initLang(), loadLocale()]).then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/"]}>
    <AuthProvider>
      <PlatformCollections />
    </AuthProvider>
  </MemoryRouter>,
))
`

const LOCALE = {
  currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_label: "IVA", tax_id_label: "RUT",
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash", "Card"],
  instant_payment_modes: [], outlet_payment_modes: ["Cash", "Card"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_charge_words: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const row = (name, state, amount) => ({
  name, guest_name: `Guest ${name}`, channel: "Booking.com", ota_ref_tail: null, status: "Checked In",
  collector: "Hotel", check_in_date: "2026-12-08", nights: 2, charge_from: null, free_cancel_until: null,
  amount, folio: null, state,
})
const TO_COLLECT = {
  count: 1, total: 45.3114, today: "2026-12-09",
  refunds: { count: 1, total: 34.9122 },
  rows: [row("RES-1", "refund", 34.9122), row("RES-2", "in_house", 45.3114)],
}

let bundle
let browser

before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

async function answer(route) {
  const url = new URL(route.request().url())
  if (url.pathname === "/") {
    return route.fulfill({
      contentType: "text/html",
      body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
    })
  }
  if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
  if (url.pathname.startsWith("/socket.io")) return route.abort()
  const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
  switch (url.pathname.replace("/api/method/", "")) {
    case "kamra.api.whoami":
      return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
    case "kamra.api.property_locale":
      return reply(LOCALE)
    case "kamra.languages.enabled_ui_languages":
      return reply({ enabled: ["en", "es", "pt"] })
    case "kamra.channel_payments.to_collect":
      return reply(TO_COLLECT)
    default:
      return reply(null)
  }
}

test("Today says to the cent what is owed back and what is still to collect", async () => {
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, answer)
  await page.goto(`${ORIGIN}/`)
  await page.getByText("Por cobrar y por devolver").waitFor()
  const text = await page.locator("#root").innerText()
  assert.match(text, /US\$34,91/, text)
  assert.match(text, /US\$45,31/, text)
  assert.doesNotMatch(text, /US\$(35|45)(?![,\d])/, text)
  await context.close()
})
