// What the invoice dialog says of an invoice not issued yet. With the provider connected it
// goes out on its own: making it in the portal too would issue it twice. The desk never goes
// to the portal: it waits, or calls the manager; only an admin records a number, and is asked
// again when the provider cannot tell whether it had issued it. An issued one opens its
// printed copy, and so does its credit note. One that stopped for the buyer's details says
// which ones and asks for them here. And with the invoicing service down, it can be issued as
// the message says, once what is known to be missing is typed. The real InvoiceDialog runs in headless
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
import { initLang } from "./lib/dir"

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
    const { pathname } = new URL(route.request().url())
    if (pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const answer = o.server?.(pathname.replace(`${FACTURA}.`, ""), route.request().postDataJSON() ?? {})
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
