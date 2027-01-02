// What the invoice dialog says of an invoice not issued yet. With the provider connected it
// goes out on its own: making it in the portal too would issue it twice. The desk never goes
// to the portal: it waits, or calls the manager; only an admin records a number, and is asked
// again when the provider cannot tell whether it had issued it. An issued one opens its
// printed copy, and so does its credit note. One that stopped for the buyer's details says
// which ones and asks for them here. And with the invoicing service down, it can be issued as
// the message says, once what is known to be missing is typed. And it goes with the date chosen,
// previewed with it. The real InvoiceDialog runs in headless
// Chromium against a stubbed server.
//
//   node --test scripts/invoice-waiting.test.mjs
//
// Needs this frontend's node_modules and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, test } from "node:test"
import { build } from "esbuild"
import { chromium } from "playwright"
import { viteGlob } from "./esbuild-vite-glob.mjs"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const FACTURA = "/api/method/kamra_uy.caja.factura"
const ENTRY = `
import { createRoot } from "react-dom/client"
import InvoiceDialog from "./components/InvoiceDialog"
import { call } from "./lib/api"
import { initLang } from "./lib/dir"

;(window as any).__call = call

const o = (window as any).__o
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <InvoiceDialog movement={o.movement} mode={o.mode} admin={o.admin} onClose={() => {}} onChanged={() => {}} />,
))
`
const RETRY = "Not issued yet: Kamra keeps trying on its own. Don't make it in the portal, or it would go out twice."
const RECORD = "Record the Factura Express number"
const HALF_HOUR = " If it has not gone out in 30 minutes, call the manager."
const DOWN = /The invoicing service does not answer: .* can be issued anyway/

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
after(() => browser?.close())

const invoice = (over) => ({
  state: "pending", uy_cfe: "CFE-1", cfe_type: "e-ticket", serie: null, number: null, invoice_date: null, pdf_url: null,
  qr_url: null, credited: "0.00", by_hand: false, total: "70.00", currency: "USD", cae: null, dgi_status: null,
  way: "retry", recordable: true, ...over,
})
const movement = (over) => ({
  name: "CM-00001", property: "Hotel T", reservation: "RES-T-0001", description: "Reserva RES-T-0001", amount: "70.00",
  currency: "USD", payment_method: "Tarjeta", resident: "Sí", invoice: null, credit_notes: [], can_invoice: false, ...over,
})

async function opened(o) {
  const context = await browser.newContext()
  await context.addInitScript((given) => {
    localStorage.setItem("kamra-lang", "en")
    window.__o = given
  }, { admin: false, mode: "view", movement: o.movement, ...(o.admin && { admin: true }), ...(o.mode && { mode: o.mode }) })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, (route) => {
    const { pathname, searchParams } = new URL(route.request().url())
    if (pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const answer = o.server?.(pathname.replace(`${FACTURA}.`, ""), route.request().postDataJSON() ?? Object.fromEntries(searchParams))
    if (answer === "cut") return route.abort() // it arrived; what is lost is the answer
    if (answer?.status) {
      return route.fulfill({ status: answer.status, contentType: "application/json", body: JSON.stringify(answer.body) })
    }
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message: answer ?? null }) })
  })
  await page.goto(`${ORIGIN}/`)
  await page.getByRole("dialog").waitFor()
  return page
}
const says = (page, text) => page.getByText(text, { exact: true }).count()
const offers = (page, name) => page.getByRole("button", { name, exact: true }).count()

test("the desk waits or calls the manager, never goes to the portal; an admin does", async () => {
  const desk = {
    retry: RETRY + HALF_HOUR,
    call: "Not issued yet, and it may not go out on its own. Don't make it in the portal: call the manager.",
    portal: "Not issued yet, and it may not go out on its own. Don't make it in the portal: call the manager.",
    search: "It is not known whether it was issued. Don't make another one: call the manager.",
  }
  for (const [way, text] of Object.entries(desk)) {
    const page = await opened({ movement: movement({ invoice: invoice({ way }) }) })
    assert.deepEqual([way, await says(page, text), await offers(page, RECORD)], [way, 1, 0])
  }
  const stopped = invoice({ state: "needs_attention", way: null, recordable: false })
  assert.equal(await says(await opened({ movement: movement({ invoice: stopped }) }),
    "It could not be issued. Don't make it in the portal: call the manager."), 1)

  const admin = await opened({ movement: movement({ invoice: invoice() }), admin: true })
  assert.deepEqual([await says(admin, RETRY), await offers(admin, RECORD)], [1, 1])
  const portal = await opened({ movement: movement({ invoice: invoice({ way: "portal" }) }), admin: true })
  assert.equal(await says(portal, "Not issued yet: make it in the Factura Express portal and record its number here."), 1)
  const call = await opened({ movement: movement({ invoice: invoice({ way: "call", reason: "Gsoft: 60" }) }), admin: true })
  assert.equal(await says(call, "Gsoft: 60"), 1)
})

test("one that stopped for the buyer's details says which, and asks for them here", async () => {
  const stopped = invoice({ state: "needs_attention", way: null, recordable: false, lacks: ["address", "city"] })
  const page = await opened({
    movement: movement({ invoice: stopped, can_invoice: true }),
    server: (what) => what === "preview" && {
      cfe_type: "e-factura-exportacion", lines: [{ rate: "0", amount: "70.00" }], buyer: { name: "Ana" },
      needs: ["address", "city"], amount: "70.00",
    },
  })
  assert.equal(await page.getByText("are missing: Address, City. Complete them here").count(), 1)
  await page.getByRole("button", { name: "Complete the details" }).click()
  await page.getByLabel("City").waitFor()
})

test("a number is recorded over the provider's silence only with a second yes, and what it had issued is shown", async () => {
  const sent = []
  const page = await opened({
    movement: movement({ invoice: invoice({ way: "search" }) }),
    admin: true,
    server: (what, body) => {
      if (what !== "record_manual") return null
      sent.push(body.unverified_ok ?? 0)
      return body.unverified_ok
        ? { ...movement({ invoice: invoice({ state: "issued", way: null, serie: "A", number: "7" }) }), already_issued: true }
        : { status: 409, body: { unverified: true } }
    },
  })
  await page.getByRole("button", { name: RECORD, exact: true }).click()
  await page.getByLabel("Series").fill("A")
  await page.getByLabel("Invoice number").fill("900")
  await page.getByRole("button", { name: "Record number", exact: true }).click()
  await page.getByText(/the DGI will have it twice/).waitFor()
  await page.getByRole("button", { name: "Record it anyway", exact: true }).click()
  await page.getByText(/Gsoft had already issued it: it is this one/).waitFor()
  assert.deepEqual([sent, await says(page, "A-7")], [[0, 1], 1])
})

test("an issued invoice and its credit note open their printed copies", async () => {
  const issued = { state: "issued", way: null, recordable: false, serie: "A" }
  const page = await opened({
    movement: movement({
      invoice: invoice({ ...issued, number: "7", pdf_url: "https://gsoft.test/7" }),
      credit_notes: [{ uy_cfe: "CFE-2", ...issued, number: "8", amount: "70.00", date: null, pdf_url: "https://gsoft.test/8" }],
    }),
  })
  assert.equal(await page.getByRole("link", { name: "Print the invoice" }).getAttribute("href"), "https://gsoft.test/7")
  assert.equal(await page.getByRole("link", { name: "Print the credit note" }).getAttribute("href"), "https://gsoft.test/8")
})

test("a credit note goes out once how much was given back is typed, and says when the check-out will ask for it again", async () => {
  const again = /The booking still costs USD 300\.00\. Unless you lower its price too/
  const asked = async (ask) => {
    const sent = []
    const page = await opened({
      admin: true, mode: "credit",
      movement: movement({ amount: "300.00", invoice: invoice({ state: "issued", way: null, recordable: false, total: "300.00" }) }),
      server: (what, given) => {
        if (what !== "credit_note") return null
        sent.push(given.guest_in_hand)
        return given.guest_in_hand === undefined ? { status: 422, body: { credit_ask: ask } } : movement({})
      },
    })
    await page.getByLabel("Reason (goes on the credit note)").fill("UT")
    await page.getByRole("button", { name: "Issue credit note", exact: true }).click()
    const box = page.getByTestId("credit-in-hand")
    await box.waitFor()
    return { page, sent, field: box.locator("input"), issue: page.getByRole("button", { name: "Issue credit note", exact: true }) }
  }
  const ask = { amount: "300.00", guess: "20.00", top: "300.00", spare: "20.00", price: "300.00", price_currency: "USD" }
  const { page, sent, field, issue } = await asked(ask)
  assert.deepEqual([await field.inputValue(), await issue.isDisabled(), await page.getByText(again).count()], ["", true, 0])
  for (const [typed, warned, off] of [["0", 0, false], ["20", 0, false], ["20,01", 1, false], ["300", 1, false], ["301", 0, true]]) {
    await field.fill(typed)
    assert.deepEqual([typed, await page.getByText(again).count(), await issue.isDisabled()], [typed, warned, off])
  }
  await field.fill("50")
  await issue.click() // the warning does not stop it
  await page.getByTestId("credit-in-hand").waitFor({ state: "detached" })
  assert.deepEqual(sent, [undefined, "50.00"])

  const { spare, price, price_currency, ...left } = ask // the booking has left, or was cancelled
  const gone = await asked(left)
  await gone.field.fill("300")
  assert.deepEqual([await gone.page.getByText(again).count(), await gone.issue.isDisabled()], [0, false])
})

test("with the invoicing service down, it can be issued as the message says, once what is missing is typed", async () => {
  const server = (needs) => (what) =>
    what === "preview" ? { status: 503, body: { exc_type: "CoreDown", buyer: { name: "Ana" }, needs } }
      : what === "generate" ? movement({ invoice: invoice({ recordable: false }) }) : null
  const page = await opened({ movement: movement({ can_invoice: true }), mode: "generate", server: server([]) })
  await page.getByText(DOWN).waitFor()
  await page.getByRole("button", { name: "Issue invoice", exact: true }).click()
  await page.getByText(RETRY + HALF_HOUR, { exact: true }).waitFor()

  const lacking = await opened({ movement: movement({ can_invoice: true }), mode: "generate", server: server(["city"]) })
  const issue = lacking.getByRole("button", { name: "Issue invoice", exact: true })
  await lacking.getByLabel("City").waitFor()
  assert.equal(await issue.isDisabled(), true)
  await lacking.getByLabel("City").fill("Rosario")
  assert.equal(await issue.isDisabled(), false)
})

test("the invoice is emailed to the address offered; a platform's booking needs the guest's own; unticked, it is not", async () => {
  const generate = async (mail) => {
    const sent = []
    const page = await opened({
      movement: movement({ can_invoice: true }), mode: "generate",
      server: (what, given) => {
        if (what === "generate") sent.push(given)
        return what === "preview"
          ? { cfe_type: "e-ticket", lines: [{ rate: "10", amount: "70.00" }], buyer: { name: "Ana" }, needs: [], amount: "70.00", mail }
          : what === "generate" ? movement({ invoice: invoice({ mail: { to: given.mail_to ?? null, state: given.mail_to ? "waiting" : "none", at: null } }) }) : null
      },
    })
    const box = page.getByRole("checkbox", { name: "Email the invoice" })
    await box.waitFor()
    return { page, sent, box, email: page.getByLabel("Email", { exact: true }), issue: page.getByRole("button", { name: "Issue invoice", exact: true }) }
  }
  const direct = await generate({ to: "ana@example.com", platform: null })
  assert.deepEqual([await direct.box.isChecked(), await direct.email.inputValue()], [true, "ana@example.com"])
  await direct.issue.click()
  await direct.page.getByText("It will be sent to ana@example.com a few minutes after it is issued.").waitFor()
  assert.deepEqual(direct.sent, [{ name: "CM-00001", mail_to: "ana@example.com" }])

  const platform = await generate({ to: "", platform: "Booking.com" })
  assert.deepEqual([await platform.page.getByText(/This booking is from Booking\.com/).count(), await platform.issue.isDisabled()], [1, true])
  await platform.email.fill("ana@")
  // half an address: the button is off, so nothing "goes out on its own" yet
  assert.deepEqual([await platform.issue.isDisabled(), await platform.page.getByText("Type an email or untick the box.").count(),
    await platform.page.getByText(/^It goes out on its own/).count()], [true, 1, 0])
  await platform.email.fill("ana@example.com")
  assert.equal(await platform.issue.isDisabled(), false)
  await platform.box.uncheck()
  assert.equal(await platform.email.count(), 0)
  await platform.issue.click()
  await platform.page.getByText("Not sent by email.").waitFor()
  assert.deepEqual(platform.sent, [{ name: "CM-00001" }])
})

test("an email corrected too late says where the previous one went; with the guest's data erased, only that it was sent", async () => {
  const at = "2026-12-31 11:20:00"
  const sent = (mail) => movement({ invoice: invoice({ mail: { state: "sent", at, ...mail } }) })
  const page = await opened({
    movement: sent({ to: "wrong@example.com" }), mode: "view",
    server: (what, given) => (what === "send_mail" ? sent({ to: given.email, state: "sending", earlier: "wrong@example.com" }) : null),
  })
  await page.getByRole("button", { name: "Resend" }).click()
  await page.getByLabel("Email", { exact: true }).fill("ana@example.com")
  await page.getByRole("button", { name: "Send by email" }).click()
  await page.getByText("Being sent to ana@example.com").waitFor()
  assert.equal(await page.getByText("The previous email had already gone out to wrong@example.com.").count(), 1)

  const erased = await opened({ movement: sent({ to: null }), mode: "view", server: () => null })
  await erased.getByText(/^Invoice sent on .*2026/).waitFor()
  assert.equal(await erased.getByText("Not sent by email.").count(), 0)
})

const BY_BOOKING = "/api/method/kamra_uy.caja.api.movement_for_reservation"
const LOST = /we don't know if this was done\. Check before doing it again/

test("cut after it was issued, it is asked for once and shown as issued; not there, it can be asked for again", async () => {
  const asked = []
  const issued = movement({ invoice: invoice({ state: "issued", serie: "A", number: "123", way: null }) })
  const ready = { cfe_type: "e-ticket", lines: [{ rate: "10", amount: "70.00" }], buyer: { name: "Ana" }, needs: [], amount: "70.00" }
  const open = (now, generate = () => "cut") => opened({
    movement: movement({ can_invoice: true }), mode: "generate",
    server: (what) => {
      asked.push(what)
      if (what === "preview") return asked.filter((w) => w === "preview").length === 1 ? "cut" : ready // a read goes again
      if (what === "generate") return generate()
      return what === BY_BOOKING ? now() : null
    },
  })
  const issue = (page) => page.getByRole("button", { name: "Issue invoice" }).click()
  const times = (what) => asked.splice(0).filter((w) => w === what).length

  const page = await open(() => ({ movement: issued }))
  await issue(page)
  await page.getByText(/A-123/).first().waitFor()
  assert.equal(await page.getByRole("alert").count(), 0)
  assert.equal(times("generate"), 1)

  // it was still going out when the movement was read, twice: asked for again, the server says it is there
  let there = false
  let sent = 0
  const slow = await open(() => ({ movement: there ? issued : movement({ can_invoice: true }) }), () => {
    if (++sent === 1) return "cut"
    there = true
    return { status: 409, body: { exc_type: "CajaConflict", _server_messages: "[]" } }
  })
  await issue(slow)
  await slow.getByText("That didn't go through. Please try again.").waitFor()
  await issue(slow)
  await slow.getByText(/A-123/).first().waitFor()
  assert.equal(await slow.getByRole("alert").count(), 0)
  assert.equal(times("generate"), 2)

  // nor can it be read: nobody knows
  const dark = await open(() => "cut")
  await issue(dark)
  await dark.getByText(LOST).waitFor()
  assert.equal(times("generate"), 1)
})

test("a credit note cut after it was made is asked for once and shown, also if it was still on its way", async () => {
  const asked = []
  let there = true
  const whole = invoice({ state: "issued", serie: "A", number: "123", way: null })
  const note = { uy_cfe: "CFE-2", state: "issued", serie: "A", number: "9", amount: "20.00", date: "2026-12-31" }
  const open = () => opened({
    movement: movement({ invoice: whole }), mode: "credit", admin: true,
    server: (what) => {
      asked.push(what)
      if (what === "credit_note") return "cut"
      if (what !== BY_BOOKING) return null
      return { movement: movement(there ? { invoice: { ...whole, credited: "20.00" }, credit_notes: [note] } : { invoice: whole }) }
    },
  })
  const issue = async (page) => {
    await page.getByRole("dialog").locator("input").first().fill("20")
    await page.getByRole("dialog").locator("textarea, input").last().fill("Se cobró de más")
    await page.getByRole("button", { name: "Issue credit note" }).click()
  }
  const page = await open()
  await issue(page)
  await page.getByText(/A-9\b/).first().waitFor()
  assert.equal(asked.splice(0).filter((w) => w === "credit_note").length, 1)

  there = false
  const slow = await open()
  await issue(slow)
  await slow.getByText(LOST).waitFor()
  there = true
  await issue(slow)
  await slow.getByText(/A-9\b/).first().waitFor()
  assert.equal(asked.filter((w) => w === "credit_note").length, 1)
})

test("a credit note asked for again before the first was saved is refused by the server: the first is shown, and it says so", async () => {
  const seen = []
  let there = false
  const whole = invoice({ state: "issued", serie: "A", number: "123", way: null })
  const note = (uy_cfe, number) => ({ uy_cfe, state: "issued", serie: "A", number, amount: "20.00", date: "2026-12-31" })
  const had = note("CFE-2", "8")
  const page = await opened({
    movement: movement({ invoice: { ...whole, credited: "20.00" }, credit_notes: [had] }), mode: "credit", admin: true,
    server: (what, given) => {
      if (what === BY_BOOKING)
        return { movement: movement({ invoice: whole, credit_notes: there ? [had, note("CFE-3", "9")] : [had] }) }
      if (what !== "credit_note") return null
      seen.push(given.notes_seen)
      if (seen.length === 1) return "cut"
      there = true // the first one, saved while this one waited its turn
      return { status: 409, body: { exc_type: "CajaConflict", _server_messages: "[]" } }
    },
  })
  await page.getByRole("dialog").locator("input").first().fill("20")
  await page.getByLabel("Reason (goes on the credit note)").fill("UT")
  const issue = page.getByRole("button", { name: "Issue credit note", exact: true })
  await issue.click()
  await page.getByText(LOST).waitFor()
  await issue.click()
  await page.getByText(/A-9\b/).first().waitFor()
  assert.equal(await page.getByRole("alert").innerText(),
    "Another credit note for this invoice was made a moment ago. Check it before making another one.")
  assert.deepEqual([seen, await issue.count()], [['["CFE-2"]', '["CFE-2"]'], 0])
})

test("what would be done twice is not sent again by itself, and says so; what the server recognizes is", async () => {
  const asked = []
  const page = await opened({ movement: movement({ invoice: invoice() }), server: (what) => (asked.push(what), "cut") })
  const says = async (method, params = {}) => {
    asked.length = 0
    const error = await page.evaluate(([m, p]) => window.__call(m, p).then(() => "", (e) => e.message), [method, params])
    return [asked.length, LOST.test(error)]
  }
  assert.deepEqual(await says("kamra.api.post_allowance"), [1, true])
  assert.deepEqual(await says("kamra.whatsapp.reply"), [1, true])
  assert.deepEqual(await says("kamra.api.post_discount"), [1, true])
  assert.deepEqual(await says("kamra.api.post_discount", { preview: 1 }), [2, false])
  assert.deepEqual(await says("kamra.api.add_folio_payment"), [2, false])
  assert.deepEqual(await says("kamra.api.reservation_detail"), [2, false])
})

test("the invoice goes with the date chosen, previewed with it; one to come or too old asks nothing and issues nothing", async () => {
  const asked = []
  const rates = { "2027-01-02": { rate: "41.3", day: "2026-12-30" }, "2026-12-29": { rate: "41.125", day: "2026-12-28" }, "2026-12-20": null }
  const page = await opened({
    mode: "generate", movement: movement({ can_invoice: true }),
    server: (what, sent) => {
      if (what !== "preview" && what !== "generate") return null
      asked.push([what, sent.issue_date])
      const date = sent.issue_date ?? "2027-01-02"
      if (what === "generate") return movement({ invoice: invoice({ state: "issued", serie: "A", number: "7", invoice_date: date }) })
      return {
        cfe_type: "e-ticket", lines: [{ rate: "10", amount: "70.00" }], buyer: {}, needs: [], amount: "70.00",
        issue: { date, min: "2026-12-01", max: "2027-01-02", fx: rates[date] },
      }
    },
  })
  const box = page.getByLabel("Date of the invoice")
  const issue = page.getByRole("button", { name: "Issue invoice" })
  await page.getByText(/^Central Bank rate of .*: 41\.3$/).waitFor()
  assert.deepEqual([await box.inputValue(), await box.getAttribute("min"), await box.getAttribute("max")],
    ["2027-01-02", "2026-12-01", "2027-01-02"])
  for (const wrong of ["2027-01-03", "2026-11-30", ""]) {
    await box.fill(wrong)
    await page.getByText("Choose a date from").waitFor()
    assert.equal(await issue.isDisabled(), true, wrong)
  }
  assert.deepEqual(asked, [["preview", undefined]])
  await box.fill("2026-12-20")
  await page.getByText("is not in yet. The invoice goes out on its own").waitFor()
  await box.fill("2026-12-29")
  await page.getByText(/^Central Bank rate of .*: 41\.125$/).waitFor()
  await issue.click()
  await page.getByText("A-7").waitFor()
  assert.deepEqual(asked.slice(1), [["preview", "2026-12-20"], ["preview", "2026-12-29"], ["generate", "2026-12-29"]])
})
