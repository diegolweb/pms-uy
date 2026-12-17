// The country pack settles what it collected outside Kamra (Uruguay: Caja Mayor) before the
// check-out sheet works out the bill. When that fails the bill asks for what is already
// paid, so the sheet shows no figure to collect or give back: why, and a button to try
// again. The real CheckOutDialog runs in headless Chromium against a stubbed server.
//
//   node --test scripts/check-out-unread.test.mjs
//
// Needs this frontend's node_modules and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const SETTLE = "kamra_uy.caja.saldo.settle_for_checkout"
const CONTEXT = "kamra.api.checkout_context"
const FAILED = /Something went wrong on the server/

const ENTRY = `
import { createRoot } from "react-dom/client"
import CheckOutDialog from "./components/CheckOutDialog"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <CheckOutDialog reservation="RES-T-0001" onDone={() => {}} onClose={() => {}} />,
))
`

const BILL = {
  folio: "FOLIO-T-1", name: "FOLIO-T-1", folio_type: "Guest", status: "Open", invoice_number: null, balance: 73,
  grand_total: 253, paid_total: 180, refundable: 180, city_ledger_company: null, side: "guest", has_charges: true, charges: [],
}
const asks = (amount) => ({
  reservation: {
    name: "RES-T-0001", status: "Checked In", guest: "G", guest_name: "Test Guest", company: null, company_name: null,
    group_booking: null, room: "R", room_number: "101", room_type_name: "Double", check_in_date: "2026-12-15", check_out_date: "2026-12-17",
  },
  currency_symbol: "US$", payment_modes: ["Cash"], pin_required: false, till_open: true,
  till: { required: false, open: true, can_open: true }, folios: [{ ...BILL, balance: amount }], groups: {},
  totals: { charges: 253, paid: 253 - amount, balance: amount, owed: amount, refund_due: 0, to_city_ledger: 0 },
  billing: { company: null, company_name: null, rules: [] }, city_ledger: [], credit: null, deposit: null,
  collect: [{ folio: "FOLIO-T-1", folio_type: "Guest", amount, invoiced: false }], refunds: [], virtual_card: null,
  pending_bills: [], late_checkout: null, early_departure: null, companions: [], blockers: [], notices: [], settled: false,
  actions: { can_checkout: false, can_withhold_deposit: false, can_check_out_role: true }, sop: { steps: [], next_tip: null },
})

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
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

async function opened(fails) {
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_locale", JSON.stringify({ currency: "USD", currency_symbol: "US$", caja_settles: true }))
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.calls = []
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const breaks = () => route.fulfill({
      status: 500, contentType: "application/json",
      body: JSON.stringify({ exc_type: "QueryDeadlockError" }),
    })
    page.calls.push(method)
    const gone = page.calls.filter((m) => m === method).length
    if (method === fails && gone === 1) return breaks()
    if (method === SETTLE) {
      page.settled = true
      return reply([])
    }
    // until what was paid outside is settled, the bill asks for it too
    if (method === CONTEXT) return reply(asks(page.settled ? 40 : 73))
    return reply(null)
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByRole("alert").first().waitFor()
  return page
}

describe("a check-out sheet that could not work out the bill", () => {
  for (const fails of [SETTLE, CONTEXT]) {
    test(`${fails}: no figure until it is read again`, async () => {
      const page = await opened(fails)
      const shown = await page.locator("body").innerText()
      assert.match(shown, FAILED)
      assert.doesNotMatch(shown, /73[.,]00|40[.,]00/)
      assert.equal(await page.getByRole("button", { name: "Continue" }).isDisabled(), true)
      await page.getByRole("button", { name: "Try again" }).click()
      await page.getByText(/40[.,]00/).first().waitFor()
      assert.doesNotMatch(await page.locator("body").innerText(), FAILED)
    })
  }
})
