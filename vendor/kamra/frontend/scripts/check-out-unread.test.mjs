// The country pack settles what it collected outside Kamra (Uruguay: Caja Mayor) before the
// check-out sheet works out the bill. When that fails the bill asks for what is already
// paid, so the sheet shows no figure to collect or give back: why, and a button to try
// again. The real CheckOutDialog runs in headless Chromium against a stubbed server.
//
// And the stay it checks out ends there: the sheet says so, with nothing to invoice, print
// or open a till for, whatever the till is, and the screen under it reads its list again.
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
import { call } from "./lib/api"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <CheckOutDialog reservation="RES-T-0001" onDone={() => void call("under.list")} onClose={() => {}} />,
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

async function opened(fails, bill = (page) => asks(page.settled ? 40 : 73)) {
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_locale", JSON.stringify({ currency: "USD", currency_symbol: "US$", caja_settles: true }))
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.calls = []
  page.sent = {}
  page.taken = {} // key: amount, and what is taken twice with it is not
  page.cuts = 0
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
    page.sent[method] = route.request().postData() ?? url.search
    const gone = page.calls.filter((m) => m === method).length
    if (method === fails && gone === 1) return breaks()
    if (method === SETTLE) {
      page.settled = true
      return reply([])
    }
    // until what was paid outside is settled, the bill asks for it too
    if (method === CONTEXT) return reply(bill(page))
    if (method === "kamra.api.add_folio_payments") {
      const { payments } = route.request().postDataJSON()
      const replay = payments.some((p) => p.idempotency_key in page.taken)
      for (const p of payments) page.taken[p.idempotency_key] ??= p.amount
      if (page.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
      return reply({ posted: payments.length, folios: [], ...(replay ? { idempotent_replay: 1 } : {}) })
    }
    if (method === "kamra.api.check_out") return reply({ ok: true, reservation: "RES-T-0001" })
    return reply(null)
  })
  await page.goto(`${ORIGIN}/`)
  if (fails) await page.getByRole("alert").first().waitFor()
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

test("collected after a cut: what is owed by then is another payment; the same one already there is said", async () => {
  let due = 73
  let card = null
  const page = await opened(null, () => ({ ...asks(due), virtual_card: card }))
  const collect = async (cuts = 0) => {
    page.cuts = cuts
    await page.getByRole("button", { name: /^Collect US/ }).click()
    if (cuts) await page.getByText(/Can't reach Kamra right now/).waitFor()
    await page.waitForTimeout(300)
    return [Object.values(page.taken), await page.getByText(/This payment was already recorded before the connection dropped/).count()]
  }
  await page.getByRole("button", { name: "Continue" }).click()
  await page.getByRole("button", { name: /^Collect US/ }).waitFor()
  due = 20 // it arrived; and something else was charged before the bill was read again
  await collect(2)
  assert.deepEqual(await collect(), [[73, 20], 0])
  await collect(2)
  assert.deepEqual(await collect(), [[73, 20, 20], 1]) // the bill was read before it arrived
  assert.deepEqual(await collect(), [[73, 20, 20, 20], 0])

  // the virtual card's line keeps the card's mark in front of its key, and two bills or lines never share one
  card = { amount: 50, mode: "Cash", channel: "Booking.com" }
  due = 73
  await page.reload()
  await page.getByRole("button", { name: "Continue" }).click()
  page.taken = {}
  assert.equal((await collect())[1], 0)
  assert.deepEqual(Object.entries(page.taken).map(([k, a]) => [k.startsWith("virtual-card:"), a]), [[true, 50], [false, 23]])
})

describe("a check-out", () => {
  for (const open of [true, false]) {
    test(`ends with the guest gone, the till ${open ? "open" : "closed"}`, async () => {
      const paid = asks(0)
      const page = await opened(null, () => ({
        ...paid, collect: [], settled: true, till_open: open, till: { required: true, open, can_open: true },
        actions: { ...paid.actions, can_checkout: true },
      }))
      await page.getByRole("button", { name: "Continue" }).click()
      await page.getByRole("button", { name: "Check out", exact: true }).last().click()
      await page.getByRole("status").getByText("Test Guest is checked out.").waitFor()
      assert.doesNotMatch(await page.locator("body").innerText(), /invoice|print|till/i)
      assert.match(page.sent["kamra.api.check_out"], /close_bills\W+1/)
      assert.ok(!page.calls.includes("kamra.api.close_folio"))
      assert.ok(!page.calls.includes("under.list"))
      await page.getByRole("button", { name: "Finish" }).click()
      await page.waitForTimeout(100)
      assert.ok(page.calls.includes("under.list"))
    })
  }
})
