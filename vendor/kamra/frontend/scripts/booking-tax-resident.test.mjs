// The booking a desk makes is the booking it was quoted: where the country
// taxes by the guest's document (Uruguay), the New booking form asks for it,
// prices the stay with the answer and must send the same answer when it creates
// the booking - one room, several rooms or the waitlist. Left out, the form said
// 1,232 and the booking was made at 1,120, without its tax (HR-440). The real
// BookingDialog runs in headless Chromium against a stubbed server:
//
//   node --test scripts/booking-tax-resident.test.mjs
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
const CREATE = "kamra.api.create_booking"
const WALK_IN = "kamra.api.walk_in"
const CREATE_GROUP = "kamra.api.create_group_booking"

// a date well ahead of any day this runs: the form refuses past arrivals
const ARRIVAL = `${new Date().getFullYear() + 1}-01-18`

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { CashierAuthProvider } from "./lib/cashierAuth"
import { BookingDialog } from "./components/BookingDialog"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter>
    <AuthProvider>
      <CashierAuthProvider>
        <BookingDialog initial={{ date: "${ARRIVAL}", stays: 7, guest_name: "Test Guest" }}
          onClose={() => {}} onBooked={() => {}} />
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

// --- the stubbed server -------------------------------------------------------

const OPTIONS = {
  room_types: [{ name: "RT-1", room_type_name: "Doble", base_price: 160, adults_capacity: 2, children_capacity: 0 }],
  meal_plans: [], rate_plans: [], companies: [], travel_agents: [], ota_channels: [], ota_commission: {},
  can_set_rate: false, experiences: [],
  property: {
    sell_message: null, offer_day_use: 0, free_cancel_days: 7, cancellation_fee: "Full Stay",
    no_show_charge: "Full Stay", deposit_pct: 100, country: "Uruguay", pets_allowed: 0, pet_charge: 0,
    pet_charge_basis: "Per stay", has_levy: 0, room_levy_label: "", checkin_time: "14:00", checkout_time: "10:00",
  },
}

/** 7 nights at 160, plus the 10% of a guest with a document from here; what the bill charges an
 *  add-on at, the stay's rate, once the document is known (kamra_uy residence.quote_for). */
function quote(asked) {
  const tax = asked.tax_resident === "1" ? 112 : 0
  return {
    nights: 7, nightly: [{ date: ARRIVAL, rate: 160 }], room_total: 1120, meal_total: 0, discount: 0,
    amount_before_tax: 1120, tax_percent: tax ? 10 : 0, tax_amount: tax, amount_after_tax: 1120 + tax,
    ...(asked.tax_resident ? { account_tax_rate: tax ? 10 : 0 } : {}),
  }
}

class Server {
  constructor(asks, experiences = []) {
    this.asks = asks
    this.experiences = experiences
    this.created = []
    this.unknown = []
    this.hits = []
    this.skipped = []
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
    if (url.pathname === "/api/resource/Reservation") {
      const data = [{ name: "RES-T-0001", room: "Hotel T-104" }, { name: "RES-T-0002", room: "Hotel T-105" }]
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ data }) })
    }
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const sent = () => route.request().postDataJSON()
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.property_locale":
        return reply({
          currency: "USD", currency_symbol: "US$", id_types: [], payment_modes: ["Cash"], instant_payment_modes: [],
          default_nationality: "Uruguayan", ...(this.asks ? { asks_residence: true, residence_basis: "document" } : {}),
        })
      case "kamra.api.booking_options":
        return reply({ ...OPTIONS, experiences: this.experiences })
      case "kamra.api.rooms_to_sell":
        return reply({ "RT-1": { free: 5, without_room: false } })
      case "kamra.api.guest_search":
        return reply(this.hits.filter((h) => h.full_name.startsWith(sent().q ?? sent().query ?? "")))
      case "kamra.api.get_quote":
        return reply(quote(sent()))
      case "kamra.api.available_rooms":
        return reply([{ name: "R-101", room_number: "101", housekeeping_status: "Clean" }])
      case WALK_IN:
        this.created.push({ method, ...sent() })
        return reply({ reservation: "RES-T-0001", room: "R-101", room_number: "101", folio: null, paid: 0 })
      case CREATE:
        this.created.push({ method, ...sent() })
        return reply({ reservation: "RES-T-0001", room: null, amount_after_tax: 0 })
      case CREATE_GROUP:
        this.created.push({ method, ...sent() })
        return reply({ group_booking: "GRP-T-0001", created: ["RES-T-0001", "RES-T-0002"], skipped: this.skipped })
      case "kamra.api.reservation_detail":
        return reply({ deposit: null })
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

async function opened({ asks = true, experiences = [] } = {}) {
  const server = new Server(asks, experiences)
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  if (process.env.DEBUG_BOOKING) {
    await page.waitForTimeout(2000)
    console.log("errors:", page.errors, "unknown:", server.unknown,
      "\nbody:", (await page.innerText("body")).slice(0, 3000))
  }
  page.server = server
  await page.getByRole("button", { name: "Confirm booking" }).and(page.locator(":enabled")).waitFor()
  return page
}

const pickDocument = (page, name) => page.getByTestId("tax-resident").getByText(name, { exact: true }).click()

/** Press `button` and return the one request that made the booking. */
async function book(page, button = "Confirm booking") {
  const asked = page.waitForRequest((r) => [CREATE, CREATE_GROUP].some((m) => r.url().endsWith(`/${m}`)))
  await page.getByRole("button", { name: button, exact: true }).click()
  await asked
  await page.getByRole("button", { name: button, exact: true }).waitFor({ state: "detached" })
  assert.equal(page.server.created.length, 1)
  assert.deepEqual(page.errors, [])
  return page.server.created[0]
}

// --- the tests ------------------------------------------------------------------

describe("The guest's document goes from the quote to the booking", () => {
  for (const [name, value, total] of [["Document from Uruguay", "1", /1,232/], ["Foreign document", "0", /1,120/]]) {
    test(`one room, "${name}": quoted and made with the same answer`, async () => {
      const page = await opened()
      // the total without an answer is the foreign guest's: wait for the quote itself
      const requoted = page.waitForRequest((r) =>
        r.url().endsWith("/kamra.api.get_quote") && r.postDataJSON().tax_resident === value)
      await pickDocument(page, name)
      await requoted
      await page.waitForFunction((re) => new RegExp(re).test(document.querySelector("aside")?.innerText ?? ""), total.source)
      const sent = await book(page)
      assert.equal(sent.method, CREATE)
      assert.equal(sent.tax_resident, value)
    })
  }

  test("several rooms: the group is made with it", async () => {
    const page = await opened()
    await pickDocument(page, "Document from Uruguay")
    await page.getByRole("button", { name: "Add another room" }).click()
    const sent = await book(page)
    assert.equal(sent.method, CREATE_GROUP)
    assert.equal(sent.rooms.length, 2)
    assert.equal(sent.tax_resident, "1")
  })

  test("the waitlist keeps it too", async () => {
    const page = await opened()
    await pickDocument(page, "Document from Uruguay")
    const sent = await book(page, "Waitlist")
    assert.equal(sent.waitlist, 1)
    assert.equal(sent.tax_resident, "1")
  })

  test("a walk-in is asked too, quoted with the answer and nobody assumed from here", async () => {
    const page = await opened()
    await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
    const amount = page.getByRole("button", { name: /continue to check-in/i })
    await amount.and(page.locator(":enabled")).waitFor()
    await amount.click()
    await page.getByText(/Ask whether the guest's ID document is from Uruguay/).waitFor()
    assert.deepEqual(page.server.created, [])
    await pickDocument(page, "Document from Uruguay")
    await page.getByRole("button", { name: /1,232.*continue to check-in/i }).click()
    for (let i = 0; i < 20 && !page.server.created.length; i++) await page.waitForTimeout(50)
    const [sent] = page.server.created
    assert.deepEqual([sent.method, sent.tax_resident, sent.payment_amount, sent.nationality], [WALK_IN, "1", 1232, undefined])
  })

  test("where nobody asks, nothing is sent", async () => {
    const page = await opened({ asks: false })
    assert.equal(await page.getByTestId("tax-resident").count(), 0)
    assert.equal("tax_resident" in (await book(page)), false)
  })
})

describe("What was booked, and for whom, is what the form says (HR-450)", () => {
  test("fewer rooms than asked: the last screen says so, with the rooms there are", async () => {
    const page = await opened({ asks: false })
    page.server.skipped = [{ room_type: "RT-1", reason: "No Doble left on those dates" }]
    for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "Add another room" }).click()
    assert.equal((await book(page)).rooms.length, 3)
    assert.equal(await page.getByRole("alert").innerText(), "Booked 2 of 3 rooms - No Doble left on those dates")
    const text = await page.innerText("body")
    assert.match(text, /104, 105/)
    assert.match(text, /2 rooms/)
    assert.doesNotMatch(text, /3 rooms(?! -)|No room auto-assigned|Unassigned/)
  })

  const ana = { name: "G-1", full_name: "Ana Uno", phone: "+59899111222", email: null, vip: 0, blacklisted: 0, stays: 1, last_stay: null }
  const guestName = (page) => page.getByPlaceholder("Type to find or create")

  test("another name over a picked guest: the phone leaves with them", async () => {
    const page = await opened({ asks: false })
    page.server.hits = [ana]
    await guestName(page).fill("Ana")
    await page.getByRole("button", { name: /^Ana Uno/ }).click()
    await guestName(page).fill("Bruno Dos")
    const sent = await book(page)
    assert.deepEqual([sent.guest_name, sent.phone, sent.guest], ["Bruno Dos", undefined, undefined])
  })

  test("a phone typed by hand stays when the name is corrected", async () => {
    const page = await opened({ asks: false })
    await page.locator('input[type="tel"]').first().fill("099111222")
    await guestName(page).fill("Bruno Dos")
    assert.match((await book(page)).phone, /99111222$/)
  })
})

describe("An add-on chosen when booking (HR, revision 2f F-1)", () => {
  // the experience's own tax is 22%; the bill charges it at the stay's rate for this guest
  const SUNSET = [{ name: "EXP-1", experience_name: "Sunset walk", category: null, price: 10, gst_rate: 22,
    duration: null, description: null, image_url: null }]
  for (const [name, value, total] of [["Document from Uruguay", "1", /1,243/], ["Foreign document", "0", /1,130/]]) {
    test(`"${name}": the total adds it with the tax the bill will charge it`, async () => {
      const page = await opened({ experiences: SUNSET })
      const requoted = page.waitForRequest((r) =>
        r.url().endsWith("/kamra.api.get_quote") && r.postDataJSON().tax_resident === value)
      await pickDocument(page, name)
      await requoted
      await page.getByRole("button", { name: "Company, add-ons & arrival details" }).click()
      await page.getByRole("button", { name: /Sunset walk/ }).click()
      // 1,232 + 11 or 1,120 + 10: never the 22% the experience carries (1,244.20 or 1,132.20)
      await page.waitForFunction((re) => new RegExp(re).test(document.querySelector("aside")?.innerText ?? ""), total.source)
      assert.doesNotMatch(await page.locator("aside").innerText(), /1,244\.2|1,132\.2/)
    })
  }
})
