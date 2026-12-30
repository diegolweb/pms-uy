// The currency a stay is invoiced in, picked at check-in: where the country
// pack offers it (kamra.localization.invoice_currency, Uruguay: dollars or
// pesos), kamra.checkin.checkin_flow carries `invoice_currency` and the last
// screen of the guided check-in shows the choice with the pack's proposal
// picked and the note of the one picked (the rate the invoice goes out with).
// The desk may pick the other one; kamra.api.check_in takes the pick. Without
// an offer there is nothing to pick and check_in goes as before. The real
// CheckInDialog runs in headless Chromium against a stubbed server:
//
//   node --test scripts/checkin-invoice-currency.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const RES = "RES-T-0001"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import CheckInDialog from "./components/CheckInDialog"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter>
    <AuthProvider>
      <CheckInDialog reservation="${RES}" onClose={() => {}} onDone={() => {}} />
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

// --- what the Uruguay pack offers (kamra_uy.fiscal.model.currency_choice) ------

const options = [
  { code: "USD", label: "Dólares (USD)", note: "El CFE lleva la cotización del BCU del 19-12-2026: 1 USD = 40,123 UYU." },
  { code: "UYU", label: "Pesos uruguayos (UYU)",
    note: "Los importes se convierten de USD con la cotización del BCU del 19-12-2026: 1 USD = 40,123 UYU." },
]
const HIGH_SEASON = {
  title: "Moneda de la factura",
  text: "Se propone en dólares: el check-in cae en la alta temporada (del 16 de noviembre al domingo de Turismo).",
  options,
  currency: "USD",
}
const LOW_SEASON = {
  ...HIGH_SEASON,
  text: "Se propone en pesos: el check-in cae fuera de la alta temporada.",
  currency: "UYU",
}

// --- the stubbed server -------------------------------------------------------

function flow(offer) {
  return {
    reservation: {
      name: RES, status: "Confirmed", guest: "G-1", guest_name: "Test Guest", room_type: "RT-1",
      check_in_date: "2026-12-20", check_out_date: "2026-12-22", nights: 2, adults: 2, children: 0, vip: 0,
      source: "Direct", special_requests: "", checked_in_by: null, checked_in_at: null,
    },
    guest: {
      name: "G-1", full_name: "Test Guest", phone: null, email: "guest@example.com", nationality: null,
      id_type: null, id_number: null, id_on_file: true, id_expiry_date: null, id_status: "none", id_used_count: 0,
      has_photo: false, gender: null, date_of_birth: null, address: "", home_nationality: ["Uruguayan", "Uruguay"],
    },
    vocabulary: { id_types: [] },
    steps: [],
    residence: null,
    invoice_currency: offer,
    missing_required: [],
    pending_backfill: [],
    rooms: [],
    request_presets: [],
    till: null,
    ids: { ok: true, missing: [], online: false, precheckin_status: "", precheckin_on: null, occupants: [] },
    billing: {
      payer: "Guest", source: "Direct", channel: null, ota_ref: null, pay_at_hotel: 0, company: null,
      company_name: null, billing_rules: [], group_booking: null, group_name: null, stay_total: 200,
      advance_paid: 0, balance_due: 200, options: ["Guest"],
    },
    room: {
      room: "R-101", room_number: "101", housekeeping_status: "Clean", entire_place: null,
      room_type_name: "Doble", assigned_by: null, assigned_at: null,
    },
    deposit: { applies: false, satisfied: true, security: null, advance: null, security_due: 0, advance_due: 0 },
    grc: { signed: false },
    keys: { count: 1, cards: "", issued_by: null, adapter: "", adapter_label: "", manual: true },
    stay_info: {
      guest_wifi_name: "", guest_wifi_password: "", breakfast_hours: "", emergency_number: "",
      guest_info_note: "", checkout_time: "", configured: false,
    },
    room_charges: { allowed: true, recommend_block: false },
    records: {},
  }
}

// as Frappe ships them: the name is the key, the code is in lower case
const COUNTRIES = [
  { name: "Argentina", code: "ar" }, { name: "Brazil", code: "br" }, { name: "Germany", code: "de" },
  { name: "Paraguay", code: "py" }, { name: "Russian Federation", code: "ru" }, { name: "Spain", code: "es" },
  { name: "Uruguay", code: "uy" },
]

class Server {
  constructor(offer) {
    this.flow = flow(offer)
    this.checkIns = []
    this.saved = []
    this.unknown = []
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
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.property_locale":
        return reply(this.locale ?? null)
      case "kamra.checkin.checkin_flow":
        return reply(this.flow)
      case "kamra.checkin.save_guest_details":
        if (this.refuse) {
          return route.fulfill({ status: 417, contentType: "application/json",
            body: JSON.stringify({ exception: `frappe.exceptions.ValidationError: ${this.refuse}` }) })
        }
        this.saved.push(route.request().postDataJSON())
        if (this.saved.at(-1).residence_country && this.flow.residence) {
          this.flow = { ...this.flow, missing_required: [],
            residence: { ...this.flow.residence, country: this.saved.at(-1).residence_country, missing: false } }
        }
        return reply(this.flow)
      case "kamra.api.update_occupants": {
        const { occupants } = route.request().postDataJSON()
        this.occupants = occupants
        return reply({ rows: occupants.map((_, i) => ({ row: `O-${i}` })) })
      }
      case "kamra.checkin.confirm_billing":
        this.flow.records = { billing_check: { payer: route.request().postDataJSON().payer } }
        return reply(this.flow)
      case "kamra.checkin.skip_checkin_step":
        return reply(this.flow)
      case "kamra.checkin.complete_checkin_step":
        this.done = [...(this.done ?? []), route.request().postDataJSON().step]
        return reply(this.flow)
      case "/api/resource/Country":
        return route.fulfill({ contentType: "application/json", body: JSON.stringify({ data: COUNTRIES }) })
      case "kamra.checkin.price_by_document":
        this.priced = (this.priced ?? 0) + 1
        this.flow = { ...this.flow, ...this.byDocument }
        return reply(this.flow)
      case "kamra.api.upload_id_document":
        this.flow.guest = { ...this.flow.guest, id_on_file: true, id_photo_on_file: true, email: "new@example.com" }
        return reply({ ok: true })
      case "kamra.api.check_in":
        this.checkIns.push(route.request().postDataJSON())
        return reply({ ok: true, reservation: RES, room: "R-101", checked_in_by: "desk@example.com" })
      default:
        this.unknown.push(method)
        return reply(null)
    }
  }
}

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})

async function opened(offer, { lang = "en", change = {}, byDocument = {}, locale, ready = /Check-in summary|Resumen del check-in/ } = {}) {
  const server = new Server(offer)
  Object.assign(server.flow, change)
  server.byDocument = byDocument
  server.locale = locale
  const context = await browser.newContext()
  await context.addInitScript((l) => {
    localStorage.setItem("kamra-lang", l)
    localStorage.setItem("kamra_property", "Hotel T")
  }, lang)
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  if (process.env.DEBUG_CHECKIN) {
    await page.waitForTimeout(2000)
    console.log("errors:", page.errors, "unknown:", server.unknown,
      "\nbody:", (await page.innerText("body")).slice(0, 1200))
  }
  await page.getByText(ready).first().waitFor()
  page.server = server
  return page
}

const choice = (page) => page.getByTestId("checkin-invoice-currency")
const picked = async (page) =>
  (await choice(page).getByRole("radio", { checked: true }).allInnerTexts()).map((s) => s.trim())
const note = (page) => page.getByTestId("checkin-invoice-currency-note")

async function checkIn(page) {
  await page.getByRole("button", { name: "Check in to room 101" }).click()
  await page.waitForFunction(() => document.body.innerText.includes("Print registration card"))
  return page.server.checkIns
}

// --- the tests ------------------------------------------------------------------

describe("The invoice currency at check-in", () => {
  test("high season: dollars proposed, with the rate the CFE carries, and check_in takes them", async () => {
    const page = await opened(HIGH_SEASON)
    await choice(page).waitFor()
    assert.match(await choice(page).innerText(), /Moneda de la factura/)
    assert.match(await choice(page).innerText(), /alta temporada/)
    assert.deepEqual(await picked(page), ["Dólares (USD)"])
    assert.equal(await note(page).innerText(), options[0].note)
    const [sent] = await checkIn(page)
    assert.equal(sent.reservation, RES)
    assert.equal(sent.invoice_currency, "USD")
    assert.deepEqual(page.errors, [])
  })

  test("low season: pesos proposed, with the rate they are converted at", async () => {
    const page = await opened(LOW_SEASON)
    await choice(page).waitFor()
    assert.deepEqual(await picked(page), ["Pesos uruguayos (UYU)"])
    assert.equal(await note(page).innerText(), options[1].note)
    const [sent] = await checkIn(page)
    assert.equal(sent.invoice_currency, "UYU")
  })

  test("the desk changes it before checking in, and check_in takes the pick", async () => {
    const page = await opened(LOW_SEASON)
    await choice(page).getByRole("radio", { name: "Dólares (USD)" }).click()
    assert.deepEqual(await picked(page), ["Dólares (USD)"])
    assert.equal(await note(page).innerText(), options[0].note)
    const [sent] = await checkIn(page)
    assert.equal(sent.invoice_currency, "USD")
  })

  test("without an offer there is nothing to pick and check_in goes as before", async () => {
    const page = await opened(null)
    assert.equal(await choice(page).count(), 0)
    const [sent] = await checkIn(page)
    assert.equal(sent.reservation, RES)
    assert.equal("invoice_currency" in sent, false)
  })

  test("a pack that gives no title gets the desk's own, in the desk's language", async () => {
    const page = await opened({ ...HIGH_SEASON, title: "" }, { lang: "es" })
    await choice(page).waitFor()
    assert.match(await choice(page).innerText(), /^Moneda de la factura/)
    assert.equal(await choice(page).getByRole("radiogroup").getAttribute("aria-label"), "Moneda de la factura")
  })
})

// A country that taxes by the guest's document (kamra.localization
// guest_residence, basis "document") exempts a foreign one only with its photo:
// the desk reads what is missing and what it costs before the last button.
describe("A foreign document without its photo", () => {
  const FOREIGN = {
    home_country: "Uruguay", declared: "non_resident", country: "Argentina", can_declare: true, missing: false,
    basis: "document", photo_missing_tax: 24,
  }
  const notice = (page) => page.getByTestId("id-photo-missing")
  const VISA = {
    visa_types: [], visa_section: "Visa", visa_hint: "", visa_number_label: "Visa number", visa_photo_label: "Visa photo",
  }
  const ID_STEP = {
    step_key: "guest_ids", step_type: "confirm", title: "Guest & IDs", instruction: "", prompt_to_guest: "",
    is_blocking: 1, sequence: 1, relevant: true, state: "todo", facts_ok: true, tip: "",
  }

  test("the summary says the photo is missing and how much tax it adds", async () => {
    const page = await opened(null, { change: { residence: FOREIGN } })
    assert.match(await notice(page).innerText(), /photo of the ID document is missing.*24/)
    await checkIn(page) // a warning, never a block
    assert.deepEqual(page.errors, [])
  })

  test("with the photo, or with no tax at stake, it says nothing", async () => {
    const page = await opened(null, { change: { residence: { ...FOREIGN, photo_missing_tax: null } } })
    assert.equal(await notice(page).count(), 0)
  })

  test("the ID step says it too, and a new kind of ID needs the country that issued it", async () => {
    const page = await opened(null, {
      change: { residence: { ...FOREIGN, country: null, missing: true }, steps: [ID_STEP], missing_required: ["residence"],
        vocabulary: { id_types: ["National ID", "Passport"], ...VISA } },
      ready: /Is the guest's ID document from Uruguay/,
    })
    assert.match(await notice(page).innerText(), /24/)
    await page.getByLabel("ID type").first().selectOption("National ID")
    await page.getByRole("button", { name: /continue/i }).click()
    await page.getByText("Pick the country that issued the guest's document.").waitFor()
    assert.deepEqual(page.server.saved, [])
    await page.getByLabel("Country of the document").fill("Paraguay")
    await page.getByRole("button", { name: /continue/i }).click()
    for (let i = 0; i < 20 && !page.server.saved.length; i++) await page.waitForTimeout(50)
    assert.equal(page.server.saved[0].residence_country, "Paraguay")
    assert.equal(page.server.saved[0].id_type, "National ID")
  })

  test("the document said when booking is saved on leaving the step, with nothing touched, and only once", async () => {
    const said = (declared) => opened(null, {
      change: { residence: { ...FOREIGN, declared, country: null, missing: true, photo_missing_tax: null }, steps: [ID_STEP],
        missing_required: ["residence"], vocabulary: { id_types: ["Passport"], ...VISA } },
      ready: /Is the guest's ID document from Uruguay/,
    })
    for (const way of [/^Done, continue$/, /^Skip to check-in$/]) {
      const page = await said("resident")
      await page.getByRole("button", { name: way }).click()
      await page.getByText("Check-in summary").waitFor()
      assert.deepEqual(page.server.saved.map((x) => x.residence_country), ["Uruguay"])
      await page.getByRole("button", { name: "Back", exact: true }).click()
      await page.getByRole("button", { name: way }).click()
      await checkIn(page)
      assert.equal(page.server.saved.length, 1)
      assert.deepEqual(page.errors, [])
    }
    // a foreign one needs its country: asked for there, not at the last button
    const page = await said("non_resident")
    await page.getByRole("button", { name: "Skip to check-in" }).click()
    await page.getByRole("alert").getByText("Pick the country that issued the guest's document.").waitFor()
    assert.deepEqual(page.server.saved, [])
    await page.getByLabel("Country of the document").fill("Argentina")
    await page.getByRole("button", { name: "Skip to check-in" }).click()
    await checkIn(page)
    assert.deepEqual(page.server.saved.map((x) => x.residence_country), ["Argentina"])
  })

  test("marked foreign without its country, Skip and Back go on and save the rest, and the check-in still asks for it", async () => {
    for (const kept of [null, "Uruguay"]) {
      const page = await opened(null, {
        change: {
          residence: { ...FOREIGN, declared: null, country: kept, missing: !kept, photo_missing_tax: null },
          guest: { ...flow(null).guest, nationality: kept && "Uruguayan" },
          steps: [{ ...ID_STEP, step_key: "welcome", title: "Welcome", state: "done" }, { ...ID_STEP, sequence: 2 }],
          missing_required: kept ? [] : ["residence"], vocabulary: { id_types: ["Passport"], ...VISA },
        },
        ready: /Is the guest's ID document from Uruguay/,
      })
      const foreign = page.getByRole("radio", { name: "Foreign document" })
      const button = (name) => page.getByRole("button", { name, exact: true })
      await foreign.click()
      await page.getByLabel("Phone", { exact: true }).fill("+54 11 5555 0000")
      await button("Back").click()
      await page.getByRole("heading", { name: /Welcome/ }).waitFor()
      const [sent] = page.server.saved
      assert.equal(sent.phone, "+54 11 5555 0000")
      assert.equal("residence_country" in sent || "nationality" in sent, false)
      await button("Continue").click()
      assert.equal(await foreign.getAttribute("aria-checked"), "true")
      await button("Skip").click()
      await page.getByText("Check-in summary").waitFor()
      assert.match(await page.getByTestId("disabled-reason").innerText(), /country of the guest's ID document/)
      assert.equal(await button("Check in to room 101").isDisabled(), true)
      await button("Back").click()
      assert.equal(await foreign.getAttribute("aria-checked"), "true")
      await button("Skip to check-in").click()
      await page.getByRole("alert").getByText("Pick the country that issued the guest's document.").waitFor()
      await page.getByLabel("Country of the document").fill("Argentina")
      await button("Skip to check-in").click()
      await checkIn(page)
      assert.deepEqual(page.server.saved.map((x) => x.residence_country), [undefined, "Argentina"])
      assert.deepEqual(page.errors, [])
    }
  })

  test("the country of the document gives the nationality, in the desk's language, until somebody writes one", async () => {
    const page = await opened(null, {
      lang: "es",
      change: { residence: { ...FOREIGN, country: null, missing: true }, steps: [ID_STEP], missing_required: ["residence"],
        vocabulary: { id_types: ["Passport"], ...VISA } },
      ready: /documento del huésped es de Uruguay/,
    })
    const nationality = page.getByLabel("Nacionalidad", { exact: true }).first()
    const country = page.getByLabel("País del documento", { exact: true })
    assert.equal(await nationality.inputValue(), "")
    await country.fill("Brazil")
    assert.equal(await nationality.inputValue(), "Brasil")
    await nationality.fill("alemania")
    await country.fill("Argentina")
    assert.equal(await nationality.inputValue(), "Alemania")
    await page.getByRole("button", { name: /continuar/i }).last().click()
    for (let i = 0; i < 20 && !page.server.saved.length; i++) await page.waitForTimeout(50)
    assert.equal(page.server.saved[0].nationality, "German")
    assert.deepEqual(page.errors, [])
  })

  test("the country is typed and read in the desk's language, and the server gets its own name for it", async () => {
    const page = await opened(null, {
      lang: "es",
      change: { residence: { ...FOREIGN, country: "Brazil" }, steps: [ID_STEP], vocabulary: { id_types: ["Passport"], ...VISA } },
      ready: /documento del huésped es de Uruguay/,
    })
    const country = page.getByLabel("País del documento", { exact: true })
    const nationality = page.getByLabel("Nacionalidad", { exact: true }).first()
    await page.waitForFunction(() => document.querySelectorAll("#checkin-residence-countries option").length > 0)
    assert.equal(await country.inputValue(), "Brasil")
    assert.deepEqual(await page.locator("#checkin-residence-countries option").evaluateAll((o) => o.map((x) => x.value)),
      ["Alemania", "Argentina", "Brasil", "España", "Paraguay", "Rusia", "Uruguay"])
    // no country: said there, before going on
    await country.fill("Alemannia")
    await country.blur()
    await page.getByRole("alert").getByText(/país que emitió/).waitFor()
    await page.getByRole("button", { name: /continuar/i }).last().click()
    assert.equal(await page.getByRole("alert").getByText(/país que emitió/).count(), 2)
    assert.deepEqual(page.server.saved, [])
    await country.fill("rusia")
    assert.equal(await nationality.inputValue(), "Rusia")
    await country.fill("ALEMANIA")
    await country.blur()
    assert.equal(await country.inputValue(), "Alemania")
    await page.getByRole("button", { name: /continuar/i }).last().click()
    for (let i = 0; i < 20 && !page.server.saved.length; i++) await page.waitForTimeout(50)
    assert.equal(page.server.saved[0].residence_country, "Germany")
    assert.equal(page.server.saved[0].nationality, "German")
    assert.deepEqual(page.errors, [])
  })

  test("the photo of the ID, added last, keeps everything the desk typed before it", async () => {
    const page = await opened(null, {
      change: { residence: { ...FOREIGN, country: null, missing: true }, steps: [ID_STEP], missing_required: ["residence"],
        vocabulary: { id_types: ["National ID", "Passport"], ...VISA } },
      ready: /Is the guest's ID document from Uruguay/,
    })
    const field = (name) => page.getByLabel(name, { exact: true }).first()
    await field("Country of the document").fill("Argentina")
    await field("Phone").fill("+54 11 5555 0000")
    await field("Nationality").fill("Argentine")
    await page.getByLabel("ID type").first().selectOption("Passport")
    await field("ID number").fill("AAB123456")
    const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    await page.locator('input[type="file"]').first()
      .setInputFiles({ name: "id.png", mimeType: "image/png", buffer: Buffer.from(png, "base64") })
    // what nobody touched follows the server: the reload has happened
    await page.waitForFunction(() => [...document.querySelectorAll("input")].some((i) => i.value === "new@example.com"))
    assert.equal(await field("Country of the document").inputValue(), "Argentina")
    assert.equal(await field("Phone").inputValue(), "+54 11 5555 0000")
    assert.equal(await field("Nationality").inputValue(), "Argentine")
    assert.equal(await page.getByLabel("ID type").first().inputValue(), "Passport")
    assert.equal(await field("ID number").inputValue(), "AAB123456")
    await page.getByRole("button", { name: /continue/i }).click()
    for (let i = 0; i < 20 && !page.server.saved.length; i++) await page.waitForTimeout(50)
    const { phone, nationality, id_type, id_number, residence_country } = page.server.saved[0]
    assert.deepEqual({ phone, nationality, id_type, id_number, residence_country }, {
      phone: "+54 11 5555 0000", nationality: "Argentine", id_type: "Passport", id_number: "AAB123456",
      residence_country: "Argentina",
    })
    assert.deepEqual(page.errors, [])
  })

  test("another guest put on the booking starts with their own details, not with what was typed for the first", async () => {
    const page = await opened(null, {
      change: { residence: { ...FOREIGN, country: null, missing: true }, steps: [ID_STEP], missing_required: ["residence"],
        vocabulary: { id_types: ["National ID", "Passport"], ...VISA } },
      ready: /Is the guest's ID document from Uruguay/,
    })
    const field = (name) => page.getByLabel(name, { exact: true }).first()
    await field("Country of the document").fill("Argentina")
    await field("Phone").fill("+54 11 5555 0000")
    await field("ID number").fill("AAB123456")
    page.server.flow.guest = { ...page.server.flow.guest, name: "G-2", full_name: "Second Guest", phone: "+598 2 555 0000" }
    const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    await page.locator('input[type="file"]').first()
      .setInputFiles({ name: "id.png", mimeType: "image/png", buffer: Buffer.from(png, "base64") })
    await page.waitForFunction(() => [...document.querySelectorAll("input")].some((i) => i.value === "new@example.com"))
    assert.equal(await field("Phone").inputValue(), "+598 2 555 0000")
    assert.equal(await field("ID number").inputValue(), "")
    const country = field("Country of the document")
    assert.equal(await country.count() ? await country.inputValue() : "", "")
    assert.deepEqual(page.errors, [])
  })
})

// Leaving a step by any way keeps what the desk put in it, as "Done, continue"
// does; what cannot be saved stays on the screen with the reason.
describe("Going to another step with something not saved yet", () => {
  const step = (step_key, title, sequence) => ({
    step_key, step_type: "confirm", title, instruction: "", prompt_to_guest: "", is_blocking: 1, sequence,
    relevant: true, state: "todo", facts_ok: true, tip: "",
  })
  const onIds = () => opened(null, {
    change: {
      steps: [step("guest_ids", "Guest & IDs", 1), step("billing_check", "Who pays", 2)],
      billing: { ...flow(null).billing, company: "C-1", company_name: "Test Co", options: ["Guest", "Company"] },
      deposit: { ...flow(null).deposit, security: { status: "None", held: 0, due: 0, history: [] } },
    },
    ready: /Everyone staying/,
  })
  const summary = (page) => page.getByText("Check-in summary")

  test("to the check-in, with the phone and the ID number typed", async () => {
    const page = await onIds()
    await page.getByLabel("Phone", { exact: true }).fill("+54 11 5555 0000")
    await page.getByLabel("ID number", { exact: true }).first().fill("AAB123456")
    page.server.refuse = "That ID number is not valid."
    await page.getByRole("button", { name: "Skip to check-in" }).click()
    await page.getByRole("alert").getByText("That ID number is not valid.").waitFor()
    assert.equal(await summary(page).count(), 0)
    assert.equal(await page.getByLabel("ID number", { exact: true }).first().inputValue(), "AAB123456")
    page.server.refuse = null
    await page.getByRole("button", { name: "Skip to check-in" }).click()
    await summary(page).waitFor()
    assert.equal(page.server.saved.length, 1)
    assert.equal(page.server.saved[0].phone, "+54 11 5555 0000")
    assert.equal(page.server.saved[0].id_number, "AAB123456")
    assert.deepEqual(page.server.done, ["guest_ids"])
    assert.deepEqual(page.errors, [])
  })

  test("by the steps above, with another guest and who pays; with nothing typed, nothing is sent", async () => {
    const page = await onIds()
    const above = (name) => page.getByRole("navigation", { name: "Steps" }).getByRole("button", { name })
    await above(/Who pays/).click()
    await page.getByText("Stay total").waitFor()
    await above(/Guest & IDs/).click()
    assert.equal(page.server.done, undefined)
    await page.getByPlaceholder("ID number").fill("BBC987")
    await above(/Who pays/).click()
    await page.getByRole("alert").getByText("Type the guest's name first.").waitFor()
    await page.getByPlaceholder("Full name").fill("Second Guest")
    await above(/Who pays/).click()
    await page.getByText("Stay total").waitFor()
    assert.deepEqual(page.server.occupants.map((o) => [o.full_name, o.id_number]), [["Second Guest", "BBC987"]])
    await page.getByRole("button", { name: /Test Co/ }).click()
    await page.getByRole("button", { name: "Skip to check-in" }).click()
    await summary(page).waitFor()
    assert.deepEqual(page.server.flow.records, { billing_check: { payer: "Company" } })
    assert.deepEqual(page.errors, [])
  })
})

// Money still owed is never shown as done: the payment step says how much is
// missing and so does the last screen, whatever a security deposit would say.
describe("Money still to collect at check-in", () => {
  const owing = (change = {}) => {
    const base = flow(null)
    return {
      billing: { ...base.billing, stay_total: 297, advance_paid: 100.5, balance_due: 196.5, ...change },
    }
  }
  const PAY_STEP = {
    step_key: "security_deposit", step_type: "action", title: "Deposit and advance", instruction: "", prompt_to_guest: "",
    is_blocking: 1, sequence: 1, relevant: true, state: "todo", facts_ok: false, tip: "",
  }

  test("the summary says how much is left, and nothing when it is all paid", async () => {
    const page = await opened(null, { change: owing() })
    assert.match(await page.getByTestId("still-to-collect").innerText(), /196[.,]50? still to collect/)
    const paid = await opened(null, { change: owing({ balance_due: 0 }) })
    assert.equal(await paid.getByTestId("still-to-collect").count(), 0)
  })

  test("a document that is not the one said when booking is priced before anything is shown", async () => {
    const said = {
      home_country: "Uruguay", declared: "non_resident", country: "Uruguay", can_declare: true, missing: false,
      basis: "document", photo_missing_tax: null,
    }
    const page = await opened(null, {
      change: { ...owing({ stay_total: 950, advance_paid: 950, balance_due: 0 }), residence: said },
      byDocument: {
        ...owing({ stay_total: 1045, advance_paid: 950, balance_due: 95 }), residence: { ...said, declared: "resident" },
      },
    })
    assert.equal(page.server.priced, 1)
    assert.match(await page.getByTestId("still-to-collect").innerText(), /95(\.00)? still to collect/)
    await checkIn(page)
    assert.match(await page.getByTestId("still-to-collect").innerText(), /95(\.00)? still to collect/)
  })

  test("a stay the company pays is not collected at the desk", async () => {
    const page = await opened(null, {
      change: owing({ payer: "Company", balance_due: 0, covered: 196.5, covered_by: { company: "Test Co" } }),
    })
    assert.equal(await page.getByTestId("still-to-collect").count(), 0)
  })

  test("what a company, a group or a virtual card leaves to the guest is still to collect", async () => {
    for (const [change, left] of [
      [{ payer: "Company", balance_due: 35 }, /35(\.00)? still to collect/],
      [{ payer: "Group", balance_due: 68.9 }, /68[.,]90? still to collect/],
      [{ payer: "OTA prepaid", collector: "Virtual card", balance_due: 391.25, card_due: 322.35 }, /68[.,]90? still to collect/],
    ]) {
      const page = await opened(null, { change: owing(change) })
      assert.match(await page.getByTestId("still-to-collect").innerText(), left)
    }
  })

  // paid for a person who does not come, or a tax taken off, before arrival: "left to pay 0" and not a word of it (95B)
  test("who pays says what goes back to the guest, as the booking's page does, and nothing when nothing does", async () => {
    const step = { step_key: "billing_check", step_type: "action", title: "Who pays?", instruction: "", prompt_to_guest: "",
      is_blocking: 1, sequence: 1, relevant: true, state: "todo", facts_ok: false, tip: "" }
    const told = { channel: "Airbnb", charge_from: null, free_cancel_until: null, due: 0, refund: 0, refund_parts: null, guest_refund: 0 }
    const opens = async (change) => {
      const page = await opened(null, { change: {
        ...owing({ payer: "OTA prepaid", stay_total: 1050, advance_paid: 1155, balance_due: 0, ...change }), steps: [step],
        deposit: { ...flow(null).deposit, security: { status: "None", held: 0, due: 0, history: [] } } }, ready: /Left to pay/ })
      assert.deepEqual(page.errors, [])
      return page.getByTestId("goes-back")
    }
    assert.match(await (await opens({ collection: { ...told, collector: "OTA", state: "refund_due", refund: 105, guest_refund: 105 } })).innerText(),
      /To refund: \D*105(\.00)? to the guest/)
    assert.match(await (await opens({ balance_due: 1050, card_due: 1050,
      collection: { ...told, channel: "Booking.com", collector: "Virtual card", state: "to_collect", due: 1050, guest_refund: 200 } })).innerText(),
      /Charge \D*1,?050(\.00)? to it; then \D*200(\.00)? goes back to the guest/)
    assert.match(await (await opens({ left_outside: { amount: 200, by: "Caja Mayor" } })).innerText(),
      /200(\.00)? more than this stay costs was paid in Caja Mayor/)
    assert.equal(await (await opens({ collection: null, left_outside: null })).count(), 0)
  })

  test("the payment step says what is missing, not that a deposit was taken", async () => {
    const deposit = {
      applies: true, satisfied: false, security_due: 0, advance_due: 196.5,
      security: { status: "None", held: 0, due: 0, history: [] },
      advance: { pct: 100, expected: 297, paid: 100.5, due: 196.5, link_url: null, link_amount: null, can_take: true },
    }
    const page = await opened(null, {
      change: { ...owing(), deposit, steps: [PAY_STEP] }, ready: /still to collect/,
    })
    assert.equal(await page.getByText("Security deposit is taken. Continue.").count(), 0)
    await page.getByRole("button", { name: "Continue without collecting" }).waitFor()
    assert.deepEqual(page.errors, [])
  })

  test("the platform's virtual card is asked for its part alone, and then the guest for theirs", async () => {
    const deposit = (due, card) => ({
      applies: true, satisfied: false, security_due: 0, advance_due: due,
      security: { status: "None", held: 0, due: 0, history: [] },
      advance: { pct: 100, expected: 330, paid: 330 - due, due, card_due: card, guest_due: 30, link_url: null, link_amount: null, can_take: true },
    })
    const vcc = { payer: "OTA prepaid", collector: "Virtual card", channel: "Booking.com", stay_total: 330 }
    const locale = {
      currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_rates: [0], id_types: [], id_type_hints: {},
      payment_modes: ["Cash", "Foreign card"], card_payment_modes: ["Foreign card"], virtual_card_payment_mode: "Foreign card",
      instant_payment_modes: [], outlet_payment_modes: [], fnb_charge_words: [], desk_pages: [], integrations: { payment_gateways: [] },
    }
    const opens = async (due, card) => {
      const page = await opened(null, { locale, change: {
        ...owing({ ...vcc, balance_due: due, card_due: card }), deposit: deposit(due, card), steps: [PAY_STEP] }, ready: /still to collect/ })
      await page.getByRole("button", { name: "Record payment", exact: true }).click()
      return [await page.getByLabel("Amount", { exact: true }).inputValue(),
        await page.getByLabel("Charged to Booking.com's virtual card").evaluateAll((all) => all.map((x) => x.checked))]
    }
    assert.deepEqual(await opens(330, 300), ["300", [true]])
    assert.deepEqual(await opens(30, 0), ["30", []])  // the card paid its part: not even the box
  })
})
