// A room of a group that had already paid something in Kamra (a deposit, a link, the
// platform): «Cash movement» says how much and asks whether the amount holds it. The
// server proposes the answer for each amount it can tell, the front desk may change it, and
// what is saved is what the form shows; with no answer, or while it is looked up, nothing is. The real CashMovementDialog runs in headless Chromium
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
  <CashMovementDialog reservation="RES-T-0001" admin={false} intent={(window as any).intent} onClose={() => {}} />,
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
// `collected`: what it says Kamra had collected for an amount; `earlier`: what the amount held before
async function opened({ saved = null, refs = null, proposes = () => "Sí", collected = () => "100.00", earlier = () => null,
  channel = null, intent = null, lang = "en" } = {}) {
  const context = await browser.newContext()
  await context.addInitScript((i) => { window.intent = i ?? undefined }, intent)
  await context.addInitScript((l) => localStorage.setItem("kamra-lang", l), lang)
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
        return reply({ movement: saved, defaults: { ...DEFAULTS, reference_amounts: refs, virtual_card_channel: channel } })
      case `${API}.paid_before`: {
        const includes = proposes(body.amount)
        if (includes === "fails") return route.fulfill({ status: 500, contentType: "application/json", body: "{}" })
        return reply(includes === undefined ? null : {
          paid: collected(body.amount), currency: "USD", includes, earlier: earlier(body.amount),
        })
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
const tells = (page) => page.getByText("Choose one: with this amount, Kamra cannot tell.")
const button = (page, name = "Save") => page.getByRole("button", { name, exact: true })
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

  test("an amount that matches nothing is not answered for the front desk, nor saved until it is", async () => {
    for (const [answer, said] of [["No, it is separate", "No"], ["Yes, it is the total", "Sí"]]) {
      const page = await opened({ proposes: (amount) => (amount === "800.00" ? null : "Sí") })
      await fill(page, "800")
      assert.equal(await marked(page), null)
      assert.equal(await tells(page).count(), 1)
      assert.ok(await button(page).isDisabled())
      await question(page).getByLabel(answer).check()
      assert.equal(await tells(page).count(), 0)
      assert.equal(await save(page), said)
      assert.equal(page.sent.length, 1)
      assert.equal(page.sent[0].paid_before, "100.00")
    }
  })

  test("«Save and generate invoice» waits for the answer too", async () => {
    const page = await opened({ proposes: () => null, intent: "invoice" })
    await fill(page, "800")
    const go = button(page, "Save and generate invoice")
    assert.ok(await go.isDisabled())
    await question(page).getByLabel("No, it is separate").check()
    await go.click()
    await page.waitForTimeout(200)
    assert.equal(page.sent.at(-1).includes_paid, "No")
  })

  test("with the amount changed, nothing is saved until what it holds is known", async () => {
    const page = await opened({ proposes: (amount) => (amount === "800.00" ? null : PROPOSES(amount)) })
    await fill(page, "120")
    await page.getByLabel("Movement amount").fill("800")
    assert.ok(await button(page).isDisabled())
    await page.waitForTimeout(500)
    assert.ok(await button(page).isDisabled())
    await page.getByLabel("Movement amount").fill("220")
    assert.equal(await save(page), "Sí") // the click waits for the proposal
  })

  test("if the server cannot say, there is no question and it is saved with no answer", async () => {
    const page = await opened({ proposes: () => "fails" })
    await fill(page, "800")
    assert.equal(await question(page).count(), 0)
    assert.equal(await save(page), null)
  })

  test("an invoiced movement, whose answer cannot be changed, is not held by it", async () => {
    const page = await opened({ saved: movement({ can_edit_fiscal: false }), proposes: () => null })
    await page.getByLabel("Description").fill("Otra")
    assert.equal(await save(page), null)
  })

  test("a saved answer is shown over the proposal", async () => {
    const page = await opened({ saved: movement({ includes_paid: "No" }), proposes: PROPOSES })
    assert.equal(await marked(page), "No, it is separate")
  })

  test("the figure the form showed is saved with the answer", async () => {
    let paid = "100.00"
    const page = await opened({ proposes: PROPOSES, collected: () => paid })
    await fill(page, "220")
    paid = "120.00" // a link paid with the form open
    assert.equal(await save(page), "Sí")
    assert.equal(page.sent.at(-1).paid_before, "100.00")
  })

  test("an answer is for the figure it was given on", async () => {
    const page = await opened({ proposes: PROPOSES, collected: (amount) => (amount === "90.00" ? "120.00" : "100.00") })
    await fill(page, "70")
    await question(page).getByLabel("No, it is separate").check()
    await fill(page, "90")
    assert.equal(await marked(page), "Yes, it is the total")
  })

  test("once the saved amount changes, the form proposes again, and goes back with the old amount", async () => {
    const saved = movement({ amount: "220.00", includes_paid: "Sí", paid_before: "100.00" })
    const page = await opened({ saved, proposes: PROPOSES })
    await fill(page, "120")
    assert.equal(await marked(page), "No, it is separate")
    await fill(page, "220")
    assert.equal(await marked(page), "Yes, it is the total")
    await fill(page, "120")
    assert.equal(await save(page), "No")
  })

  test("a raised amount may hold only what it held before", async () => {
    const saved = movement({ amount: "160.00", includes_paid: "Sí", paid_before: "100.00" })
    const now = (amount, then) => (amount === "160.00" ? null : then)
    const page = await opened({
      saved, proposes: () => "earlier", collected: (amount) => now(amount, "120.00") ?? "100.00",
      earlier: (amount) => now(amount, "100.00"),
    })
    assert.equal(await question(page).getByRole("radio").count(), 2)
    await fill(page, "200")
    assert.match(await question(page).innerText(), /120[.,]00 had already been collected/)
    assert.match(await marked(page), /Only the .*100[.,]00 from before/)
    assert.equal(await save(page), "Sí")
    assert.equal(page.sent.at(-1).paid_before, "100.00")
  })

  test("what was collected is said once, in dollars as the rest of the desk writes them", async () => {
    const refs = { total: "0.00", paid: "0.00", currency: "USD", group_owes: "340.00" } // the deposit is on the group's bill
    const said = async (page) => (await page.getByTestId("cash-movement-form").innerText()).match(/Collected in Kamra\s+\S+|US\$100[.,]00|USD.?\d/g)
    const page = await opened({ refs, proposes: PROPOSES })
    assert.deepEqual(await said(page), ["US$100.00"])
    await fill(page, "100", "Saldo MP") // nothing to ask: the figures of the booking say it
    assert.equal(await question(page).count(), 0)
    assert.deepEqual(await said(page), ["Collected in Kamra\nUS$100.00"])
  })

  test("nothing is asked with nothing collected, nor of what documents Kamra's own money", async () => {
    assert.equal(await question(await opened({ proposes: () => undefined })).count(), 0)
    const page = await opened({ proposes: PROPOSES })
    await fill(page, "100", "Saldo MP")
    assert.equal(await question(page).count(), 0)
    const none = await opened({ proposes: () => "No", collected: () => "0.00" })
    await fill(none, "80")
    assert.equal(await question(none).count(), 0)
    assert.equal(await save(none), "No") // what is collected with the form open is apart
    assert.equal(none.sent.at(-1).paid_before, null)
  })
})

// HR-559 (D-HR-169): «Tarjeta» or «Otro» on a stay whose virtual card is to charge is asked whether it was that card
describe("whether a card movement was the platform's virtual card", () => {
  const ask = (page) => page.getByRole("alertdialog", { name: "Is it Expedia's virtual card?" })
  test("it is asked before saving, with no way round it, and the answer is saved", async () => {
    for (const [button, said] of [["Yes", "Sí"], ["No, it is the guest's card", "No"]]) {
      const page = await opened({ proposes: () => undefined, channel: "Expedia" })
      await fill(page, "200", "Otro")
      await page.getByRole("button", { name: "Save", exact: true }).click()
      await ask(page).waitFor()
      assert.equal(page.sent.length, 0)
      await ask(page).getByRole("button", { name: button, exact: true }).click()
      await page.waitForTimeout(300)
      assert.equal(page.sent.at(-1).virtual_card, said)
    }
    const closed = await opened({ proposes: () => undefined, channel: "Expedia" })
    await fill(closed, "200")
    await closed.getByRole("button", { name: "Save", exact: true }).click()
    await ask(closed).getByRole("button", { name: "Close" }).click()
    await closed.waitForTimeout(200)
    assert.equal(closed.sent.length, 0)
  })
  test("the guest's own money, or a stay with no card to charge, is not asked", async () => {
    for (const [method, channel] of [["Efectivo", "Expedia"], ["Tarjeta", null]]) {
      const page = await opened({ proposes: () => undefined, channel })
      await fill(page, "200", method)
      await page.getByRole("button", { name: "Save", exact: true }).click()
      await page.waitForTimeout(300)
      assert.equal(await page.getByRole("alertdialog").count(), 0)
      assert.equal(page.sent.at(-1).virtual_card, undefined)
    }
  })
})
