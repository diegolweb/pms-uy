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
  (window as any).manual
    ? <CashMovementDialog movement={(window as any).manual.movement} admin onClose={() => {}} />
    : <CashMovementDialog reservation="RES-T-0001" admin={false} intent={(window as any).intent} onClose={() => {}} />,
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
// `platform`: who collects for a room of the group (D-HR-231), and then `proposes` and `collected` also take the part answered
// `collected`: what it says Kamra had collected for an amount; `earlier`: what the amount held before
async function opened({ saved = null, refs = null, proposes = () => "Sí", collected = () => "100.00", earlier = () => null,
  channel = null, intent = null, lang = "en", platform = null, changes = [], manual = null } = {}) {
  const context = await browser.newContext()
  await context.addInitScript((m) => { window.manual = m ?? undefined }, manual)
  await context.addInitScript((i) => { window.intent = i ?? undefined }, intent)
  await context.addInitScript((l) => localStorage.setItem("kamra-lang", l), lang)
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.sent = []
  page.askedWith = []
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
        const q = Object.fromEntries(url.searchParams)
        const args = { ...q, ...body }
        page.askedWith.push(args.platform_part || null)
        const includes = proposes(args.amount, args.platform_part || null)
        if (includes === "fails") return route.fulfill({ status: 500, contentType: "application/json", body: "{}" })
        return reply(includes === undefined ? null : {
          paid: collected(args.amount, args.platform_part || null), currency: "USD", includes, earlier: earlier(args.amount),
          platform: platform && { name: platform, part: saved?.platform_part ?? null },
        })
      }
      case `${API}.movement_properties`:
        return reply([{ name: "Hotel T", property_name: "Hotel T" }])
      case `${API}.history`:
        return reply(changes.length ? [{ at: "2026-12-18 10:00:00", by: "Desk", changes }] : [])
      case `${API}.save_movement`: {
        const data = JSON.parse(body.data)
        page.sent.push(data)
        return reply(movement({ ...data, name: "CM-00001", can_invoice: Number(data.amount) > 0 }))
      }
      default:
        return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByTestId("cash-movement-form").locator("select").first().waitFor()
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
    for (const [button, said, method] of [["Yes", "Sí", "Otro"], ["No, it is the guest's card", "No", "Otro"], ["Yes", "Sí", "MO-TO MP"],
      ["No, it is the guest's card", "No", "MO-TO MP"]]) {
      const page = await opened({ proposes: () => undefined, channel: "Expedia" })
      await fill(page, "200", method)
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

// D-HR-231: in a group with a room whose money Airbnb or Despegar collects, how much of the amount the platform paid
describe("how much of a cash movement the platform paid", () => {
  const share = (page) => page.getByRole("group", { name: /How much of this amount did/ })
  const chosen = async (page) => {
    const on = share(page).getByRole("radio", { checked: true })
    return (await on.count()) ? on.evaluate((e) => e.parentElement.textContent) : null
  }
  const pick = async (page, answer, part) => {
    await share(page).getByRole("radio", { name: answer }).check()
    if (part !== undefined) await share(page).getByRole("textbox").fill(part)
    await page.waitForTimeout(500)
  }
  const NOTHING = { platform: "Airbnb", proposes: () => "No", collected: () => "0.00" } // nothing collected in Kamra
  const old = (over) => movement({ amount: "900.00", platform_part: null, ...over })
  const send = async (page) => {
    await button(page).click()
    await page.waitForTimeout(200)
    return page.sent.at(-1)
  }

  test("it comes unmarked, is not saved without an answer, and each answer is what is saved", async () => {
    for (const [answer, part, said, line] of [
      ["All of it", undefined, "900.00", "The guest paid none of this amount."],
      ["None of it", undefined, "0.00", null],
      ["Part of it", "850", "850.00", "The rest, US$50.00, was paid by the guest."],
    ]) {
      const page = await opened(NOTHING)
      assert.equal(await share(page).count(), 0) // no amount yet
      await fill(page, "900")
      assert.equal(await chosen(page), null)
      assert.ok(await button(page).isDisabled())
      assert.match(await share(page).innerText(), /cannot be saved without an answer/)
      await pick(page, answer, part)
      assert.equal(await share(page).getByRole("status").count(), line ? 1 : 0)
      if (line) assert.equal(await share(page).getByRole("status").innerText(), line)
      assert.equal((await send(page)).platform_part, said)
      assert.equal(page.sent.length, 1)
    }
  })

  test("a part that is empty, zero or more than the amount is not saved", async () => {
    const page = await opened(NOTHING)
    await fill(page, "900")
    for (const [part, why] of [["", /Write how much/], ["0", /Write how much/], ["900.01", /cannot be more than/]]) {
      await pick(page, "Part of it", part)
      assert.ok(await button(page).isDisabled(), part)
      assert.match(await share(page).innerText(), why)
    }
  })

  test("with another amount «All» and «None» follow it, and a part stays while it fits; another currency empties it", async () => {
    for (const [answer, part, said] of [["All of it", undefined, "950.00"], ["None of it", undefined, "0.00"], ["Part of it", "850", "850.00"]]) {
      const page = await opened(NOTHING)
      await fill(page, "900")
      await pick(page, answer, part)
      await fill(page, "800")
      assert.equal(await button(page).isDisabled(), part === "850")
      await fill(page, "950")
      assert.equal((await send(page)).platform_part, said)
      if (part) {
        await page.getByLabel("Currency").selectOption("UYU")
        await page.waitForTimeout(500)
        assert.equal(await share(page).getByRole("textbox").inputValue(), "")
        assert.ok(await button(page).isDisabled())
      }
    }
  })

  test("a saved answer is shown and sent again", async () => {
    for (const [platform_part, answer] of [["900.00", "All of it"], ["0.00", "None of it"], ["850.00", "Part of it"]]) {
      const page = await opened({ ...NOTHING, saved: old({ platform_part }) })
      assert.equal(await chosen(page), answer)
      if (answer === "Part of it") assert.equal(await share(page).getByRole("textbox").inputValue(), "850.00")
      await page.getByLabel("Description").fill("Otra")
      assert.equal((await send(page)).platform_part, platform_part)
    }
  })

  test("one from before the question needs it only when its amount or its currency changes", async () => {
    const page = await opened({ platform: "Airbnb", proposes: () => null, saved: old() }) // and 100 collected in Kamra
    assert.equal(await chosen(page), null)
    assert.equal(await share(page).getByRole("status").count(), 0)
    assert.equal(await question(page).count(), 0)
    await page.getByLabel("Description").fill("Otra")
    await page.getByLabel("Movement amount").fill("950")
    await page.waitForTimeout(500)
    assert.ok(await button(page).isDisabled())
    assert.match(await share(page).innerText(), /cannot be saved without an answer/)
    await page.getByLabel("Movement amount").fill("900")
    await page.getByLabel("Currency").selectOption("UYU")
    await page.waitForTimeout(500)
    assert.ok(await button(page).isDisabled())
    await page.getByLabel("Currency").selectOption("USD")
    await page.waitForTimeout(500)
    const data = await send(page)
    assert.deepEqual([data.platform_part, data.includes_paid], [null, null]) // read as it was: nothing answered for the desk
  })

  test("the other question waits for this one and is asked again with the part", async () => {
    const page = await opened({
      platform: "Airbnb", proposes: (_a, part) => (part === "850.00" ? "No" : null), collected: () => "100.00",
    })
    await fill(page, "900")
    assert.equal(await question(page).count(), 0)
    assert.equal(await tells(page).count(), 0)
    await pick(page, "Part of it", "850")
    assert.equal(page.askedWith.at(-1), "850.00")
    assert.equal(await marked(page), "No, it is separate")
    await question(page).getByLabel("Yes, it is the total").check()
    await pick(page, "None of it") // another answer: what was said of the guest's money was about the other one
    assert.equal(page.askedWith.at(-1), "0.00")
    assert.equal(await marked(page), null)
    assert.ok(await button(page).isDisabled())
    await question(page).getByLabel("No, it is separate").check()
    const data = await send(page)
    assert.deepEqual([data.platform_part, data.includes_paid, data.paid_before], ["0.00", "No", "100.00"])
  })

  test("the other question does not come before there is an amount", async () => {
    const page = await opened({ platform: "Airbnb", proposes: () => null, collected: () => "400.00" })
    assert.equal(await question(page).count(), 0)
    await fill(page, "900")
    assert.equal(await question(page).count(), 0)
    assert.equal(await share(page).count(), 1)
  })

  test("«Yes» from before the question counted the platform's money: with «None of it» it is not sent again", async () => {
    const page = await opened({
      platform: "Airbnb", proposes: () => "No", collected: () => "0.00", saved: old({ includes_paid: "Sí", paid_before: "900.00" }),
    })
    await pick(page, "None of it")
    const data = await send(page)
    assert.deepEqual([data.platform_part, data.includes_paid, data.paid_before], ["0.00", "No", null])
  })

  test("one that was never asked, now paid another way, is not saved without an answer", async () => {
    for (const was of [{ payment_method: "Saldo MP" }, { payment_method: "Tarjeta", virtual_card: "Sí" }]) {
      const page = await opened({ ...NOTHING, saved: old(was) })
      assert.equal(await share(page).count(), 0)
      await page.getByLabel("Payment method").selectOption("Efectivo")
      await page.waitForTimeout(500)
      assert.ok(await button(page).isDisabled())
      await pick(page, "All of it")
      assert.equal((await send(page)).platform_part, "900.00")
    }
  })

  test("with nothing of the guest's in the amount, what Kamra collected is not said to be zero", async () => {
    const page = await opened({
      platform: "Airbnb", refs: { total: "900.00", paid: "100.00", currency: "USD", group_owes: null },
      proposes: () => "No", collected: (_a, part) => (part === "900.00" ? "0.00" : "100.00"),
    })
    await fill(page, "900")
    await pick(page, "All of it")
    assert.equal(await question(page).count(), 0)
    assert.equal(await page.getByText("Collected in Kamra", { exact: true }).count(), 0)
    assert.equal((await send(page)).platform_part, "900.00")
  })

  test("with the invoice made it is seen and not changed", async () => {
    const page = await opened({ ...NOTHING, saved: old({ platform_part: "850.00", can_edit_fiscal: false }) })
    assert.equal(await chosen(page), "Part of it")
    assert.equal(await share(page).locator("input:enabled").count(), 0)
    await page.getByLabel("Description").fill("Otra")
    assert.ok(!("platform_part" in (await send(page)))) // left out: the saved one stays
  })

  test("a later look-up that fails does not lose the answer", async () => {
    const page = await opened({ ...NOTHING, proposes: (amount) => (amount === "950.00" ? "fails" : "No") })
    await fill(page, "900")
    await pick(page, "Part of it", "850")
    await fill(page, "950")
    assert.equal((await send(page)).platform_part, "850.00")
  })

  test("the first look-up is made again on its own when it fails, and then the question comes", async () => {
    let fails = 2
    const page = await opened({ ...NOTHING, saved: old(), proposes: () => (fails-- > 0 ? "fails" : "No") })
    assert.equal(await share(page).count(), 0)
    await share(page).waitFor()
    assert.equal(page.askedWith.length, 3)
  })

  test("«Changes» calls each field and value what the form does", async () => {
    const changes = [
      ["amount", "900.00", "850.00"], ["platform_part", null, "800.00"], ["includes_paid", "Sí", null], ["currency", "USD", "UYU"],
      ["payment_method", "Tarjeta", "Efectivo"], ["resident", "Sí", "No"], ["collection_date", null, "2026-12-18"],
      ["guest_name", "Ana", "Eva"], ["invoice_mismatch", 0, 1], ["stay_due", "1", "2"],
    ].map(([field, from, to]) => ({ field, from, to }))
    const lines = async (lang, name) => {
      const page = await opened({ ...NOTHING, saved: old(), changes, lang })
      await page.getByText(name, { exact: true }).click()
      const items = page.locator("details li li")
      await items.first().waitFor()
      return items.allTextContents()
    }
    assert.deepEqual(await lines("en", "Changes"), [
      "Movement amount: 900.00 → 850.00", "Paid by the platform: No answer → 800.00",
      "The amount includes what was already collected in Kamra: Yes → No answer", "Currency: USD → UYU", "Payment method: Card → Cash",
      "Uruguayan resident: Yes → No", "Collection date: — → 18 Dec 2026", "Customer: Ana → Eva", "The invoice does not match: No → Yes",
      "stay_due: 1 → 2",
    ])
    assert.match((await lines("es", "Cambios"))[1], /^Pagado por la plataforma: Sin respuesta → 800[.,]00$/)
    assert.match((await lines("pt", "Alterações"))[1], /^Pago pela plataforma: Sem resposta → 800[.,]00$/)
  })

  test("nothing is asked nor sent with no such room, of Kamra's own money or of the virtual card", async () => {
    const none = await opened({ proposes: () => undefined })
    await fill(none, "900")
    assert.equal(await share(none).count(), 0)
    assert.ok(!("platform_part" in (await send(none))))
    const own = await opened(NOTHING)
    await fill(own, "900", "Saldo MP")
    assert.equal(await share(own).count(), 0)
    assert.ok(!("platform_part" in (await send(own))))
    const card = await opened({ ...NOTHING, saved: old({ virtual_card: "Sí" }) })
    assert.equal(await share(card).count(), 0)
  })

  test("two platforms are named in the reader's language", async () => {
    for (const [lang, name, asks] of [
      ["es", "Airbnb", "¿Cuánto de este importe lo pagó Airbnb?"],
      ["es", "Airbnb y Despegar", "¿Cuánto de este importe lo pagaron Airbnb y Despegar?"],
      ["pt", "Airbnb y Despegar", "Quanto deste valor foi pago por Airbnb e Despegar?"],
      ["en", "Airbnb y Despegar", "How much of this amount did Airbnb and Despegar pay?"],
    ]) {
      const page = await opened({ ...NOTHING, platform: name, saved: old(), lang })
      assert.equal(await page.getByText(asks, { exact: true }).count(), 1, asks)
    }
  })
})

// 112B: a manual movement is money received or paid out of the cash; paid out, it is saved below zero
describe("money paid out of the cash, by hand", () => {
  const side = (page) => page.getByRole("group", { name: "Type" }).getByRole("button", { pressed: true }).innerText()
  const manual = (over) => movement({ reservation: null, guest_name: null, description: "Taxi", resident: null, ...over })
  const typed = (page) => page.getByLabel("Movement amount").inputValue()
  const ofInvoice = (page) => page.getByText(/^(Uruguayan resident|Invoicing date|Series|Invoice number|Generate invoice|Print the receipt)$/)
  const write = async (page, amount) => {
    await page.getByLabel("Description").fill("Taxi")
    await fill(page, amount, "Efectivo")
  }

  test("it starts as received; paid out, chosen or typed with its sign, goes below zero with nothing of an invoice", async () => {
    for (const [amount, press, side_, sent] of [["500", null, "Money received", "500.00"], ["500", "Money paid out", "Money paid out", "-500.00"],
      ["-500", null, "Money paid out", "-500.00"], ["- 1234.50", "Money received", "Money received", "1234.50"]]) {
      const page = await opened({ manual: {} })
      assert.equal(await side(page), "Money received")
      assert.equal(await ofInvoice(page).count(), 4)
      await page.getByLabel("Yes").check()
      await write(page, amount)
      if (press) await page.getByRole("button", { name: press }).click()
      assert.equal(await side(page), side_)
      assert.equal(await typed(page), amount.replace(/^- ?/, ""))
      const out = side_ === "Money paid out"
      assert.equal(await ofInvoice(page).count(), out ? 0 : 4)
      await button(page).click()
      await page.waitForTimeout(200)
      assert.deepEqual([page.sent.at(-1).amount, page.sent.at(-1).resident, page.sent.at(-1).reservation], [sent, out ? null : "Sí", null])
      assert.equal(await side(page), side_) // saved, it opens as it was written
      assert.equal(await ofInvoice(page).count(), out ? 0 : 6)
    }
  })

  test("a saved one opens as paid out, without the sign, and «Changes» keeps it", async () => {
    const page = await opened({ manual: { movement: manual({ amount: "-500.00", can_invoice: false }) },
      changes: [{ field: "amount", from: "-500.00", to: "650.50" }] })
    assert.deepEqual([await side(page), await typed(page), await ofInvoice(page).count()], ["Money paid out", "500.00", 0])
    assert.ok(await button(page).isDisabled()) // nothing changed
    await page.getByText("Changes", { exact: true }).click()
    assert.equal(await page.locator("details li li").first().innerText(), "Movement amount: -500.00 → 650.50")
    await write(page, "650")
    await button(page).click()
    await page.waitForTimeout(200)
    assert.equal(page.sent.at(-1).amount, "-650.00")
  })

  test("the movement of a booking is only above zero, with nothing to choose", async () => {
    const page = await opened({ proposes: () => undefined })
    assert.equal(await page.getByRole("button", { name: "Money paid out" }).count(), 0)
    await fill(page, "-500")
    assert.equal(await typed(page), "-500")
    assert.ok(await button(page).isDisabled())
  })
})
