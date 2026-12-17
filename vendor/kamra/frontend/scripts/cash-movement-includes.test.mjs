// A room of a group that had already paid something in Kamra (a deposit, a link, the
// platform): «Cash movement» says how much and asks whether the amount holds it. The
// server proposes the answer for each amount, the front desk may change it, and what is
// saved is what the form shows. The real CashMovementDialog runs in headless Chromium
// against a stubbed server.
//
//   node --test scripts/cash-movement-includes.test.mjs
//
// Needs this frontend's node_modules and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const API = "kamra_uy.caja.api"

const ENTRY = `
import { createRoot } from "react-dom/client"
import CashMovementDialog from "./components/CashMovementDialog"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <CashMovementDialog reservation="RES-T-0001" admin={false} onClose={() => {}} />,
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
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

const DEFAULTS = {
  property: "Hotel T", reservation: "RES-T-0001", guest_name: "Test Guest", movement_date: "2026-12-17",
  description: "Reserva RES-T-0001", resident: "Sí", resident_charged: null, reference_amounts: null,
}
const movement = (over) => ({
  ...DEFAULTS, name: "CM-00001", amount: "70.00", currency: "USD", payment_method: "Tarjeta", reference: null,
  collection_date: null, includes_paid: null, invoice: null, invoice_mismatch: false, credit_notes: [],
  had_invoice: false, can_edit_fiscal: true, can_delete: false, can_invoice: true, settled: [], created_by: "Desk",
  created_at: "2026-12-17 10:00:00", modified_by: "Desk", modified_at: "2026-12-17 10:00:00", ...over,
})

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})

// `proposes`: amount -> the answer of caja.api.paid_before; null, nothing to ask
async function opened({ saved = null, proposes = () => "Sí" } = {}) {
  const context = await browser.newContext()
  await context.addInitScript(() => localStorage.setItem("kamra-lang", "en"))
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.sent = []
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const body = route.request().postDataJSON() ?? {}
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (url.pathname.replace("/api/method/", "")) {
      case `${API}.movement_for_reservation`:
        return reply({ movement: saved, defaults: DEFAULTS })
      case `${API}.paid_before`: {
        const includes = proposes(body.amount)
        return reply(includes === undefined ? null : { paid: "100.00", currency: "USD", includes })
      }
      case `${API}.save_movement`: {
        const data = JSON.parse(body.data)
        page.sent.push(data)
        return reply(movement({ ...data, name: "CM-00001" }))
      }
      default:
        return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByLabel("Movement amount").waitFor()
  await page.waitForTimeout(500)
  return page
}

const question = (page) => page.getByRole("group", { name: /already been collected in Kamra/ })
const marked = async (page) => {
  const on = question(page).getByRole("radio", { checked: true })
  return (await on.count()) ? on.evaluate((e) => e.parentElement.textContent) : null
}
async function fill(page, amount, method = "Tarjeta") {
  await page.getByLabel("Movement amount").fill(amount)
  await page.getByLabel("Currency").selectOption("USD")
  await page.getByLabel("Payment method").selectOption(method)
  await page.waitForTimeout(500)
}
async function save(page) {
  await page.getByRole("button", { name: "Save", exact: true }).click()
  await page.waitForTimeout(200)
  return page.sent.at(-1).includes_paid
}

const PROPOSES = (amount) => (amount ? (amount === "120.00" ? "No" : "Sí") : null)

describe("what Kamra collected before a cash movement", () => {
  test("it says how much and starts from what the server proposes for each amount", async () => {
    const page = await opened({ proposes: PROPOSES })
    assert.match(await question(page).innerText(), /100[.,]00 had already been collected/)
    assert.equal(await marked(page), null)
    await fill(page, "120")
    assert.equal(await marked(page), "No, it is separate")
    await fill(page, "220")
    assert.equal(await marked(page), "Yes, it is the total")
    assert.equal(await save(page), "Sí")
  })

  test("what the front desk chooses stays and is what is saved", async () => {
    const page = await opened({ proposes: PROPOSES })
    await fill(page, "70")
    await question(page).getByLabel("No, it is separate").check()
    await fill(page, "80")
    assert.equal(await marked(page), "No, it is separate")
    assert.equal(await save(page), "No")
  })

  test("saved before its proposal arrives, the server is left to work it out", async () => {
    const page = await opened({ proposes: PROPOSES })
    await fill(page, "120")
    await page.getByLabel("Movement amount").fill("220")
    assert.equal(await save(page), null)
  })

  test("a saved answer is shown over the proposal", async () => {
    const page = await opened({ saved: movement({ includes_paid: "No" }), proposes: PROPOSES })
    assert.equal(await marked(page), "No, it is separate")
  })

  test("nothing is asked with nothing collected, nor of what documents Kamra's own money", async () => {
    assert.equal(await question(await opened({ proposes: () => undefined })).count(), 0)
    const page = await opened({ proposes: PROPOSES })
    await fill(page, "100", "Saldo MP")
    assert.equal(await question(page).count(), 0)
  })
})
