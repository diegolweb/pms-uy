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
import tailwindcss from "@tailwindcss/vite"
import { build as viteBuild } from "vite"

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

const VOUCHERS = [{ code: "OFFER10", discount_type: "Percent", value: 10, min_nights: 1 }]
const OPTIONS = {
  room_types: [{ name: "RT-1", room_type_name: "Doble", base_price: 160, adults_capacity: 2, children_capacity: 0 }],
  meal_plans: [], rate_plans: [], companies: [], travel_agents: [], ota_channels: ["Airbnb", "Booking.com"], ota_commission: {},
  platform_collects: ["Airbnb"],
  can_set_rate: false, experiences: [],
  property: {
    sell_message: null, offer_day_use: 0, free_cancel_days: 7, cancellation_fee: "Full Stay",
    no_show_charge: "Full Stay", deposit_pct: 100, country: "Uruguay", pets_allowed: 0, pet_charge: 0,
    pet_charge_basis: "Per stay", has_levy: 0, room_levy_label: "", checkin_time: "14:00", checkout_time: "10:00",
  },
}

/** 7 nights at 160, plus the 10% of a guest with a document from here; what the bill charges an
 *  add-on at, the stay's rate, once the document is known (kamra_uy residence.quote_for). */
function quote(asked, { nights, rate, own = {} } = { nights: 7, rate: 160 }) {
  const room = nights * rate
  const tax = asked.tax_resident === "1" ? room / 10 : 0
  return {
    nights, nightly: Array.from({ length: nights }, () => ({ date: ARRIVAL, rate, gst_rate: tax ? 10 : 0 })),
    room_total: room, meal_total: 0, discount: 0,
    amount_before_tax: room, tax_percent: tax ? 10 : 0, tax_amount: tax, amount_after_tax: room + tax, residence_tax: tax,
    advance: { percent: 100, amount: room + tax },
    ...own,
    ...(asked.tax_resident ? { account_tax_rate: tax ? 10 : 0 } : {}),
    // the server knows whether the walk-in's profile has the photo of the document (residence._warn_photo)
    ...(asked.arriving && asked.tax_resident === "0" && asked.guest !== "GUEST-PHOTO"
      ? { photo_missing_tax: room / 10, photo_missing_rates: Array(nights).fill(10) } : {}),
  }
}

class Server {
  constructor(asks, experiences = [], options = {}) {
    this.asks = asks
    this.options = options
    this.experiences = experiences
    this.created = []
    this.refused = []
    this.quoted = []
    this.rated = []
    this.unknown = []
    this.hits = []
    this.skipped = []
    this.roomed = []
    this.sold = []
    this.roomStatus = "Clean"
    this.roomsAfter = 0
    this.cuts = 0
  }

  /** What the server answers when the booking comes out at another total than `expected_total`. */
  refuse(route) {
    this.refused.push(route.request().postDataJSON())
    return route.fulfill({ status: 417, contentType: "application/json", body: JSON.stringify({
      exc_type: "PriceConfirmationRequired", _server_messages: JSON.stringify([JSON.stringify({ message: "The price changed" })]) }) })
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
        return reply({ ...OPTIONS, ...this.options, experiences: this.experiences })
      case "kamra.api.rooms_to_sell":
        this.sold.push(sent())
        return reply(this.left ?? { "RT-1": { free: 5, without_room: false } })
      case "kamra.api.guest_search":
        return reply(this.hits.filter((h) => h.full_name.startsWith(sent().q ?? sent().query ?? "")))
      case "kamra.rates.rate_options":
        this.rated.push(sent())
        return reply(null)
      case "kamra.api.get_quote":
        this.quoted.push(sent())
        return reply(quote(sent(), typeof this.priced === "function" ? this.priced(sent()) : this.priced))
      case "kamra.api.available_rooms":
        this.roomed.push(sent())
        await new Promise((done) => setTimeout(done, this.roomsAfter))
        return reply([{ name: "R-101", room_number: "101", housekeeping_status: this.roomStatus }])
      case WALK_IN:
        if (this.moved?.(sent())) return this.refuse(route)
        this.created.push({ method, ...sent() })
        if (this.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
        return reply({ reservation: "RES-T-0001", room: "R-101", room_number: "101", folio: null, paid: 0,
          ...(this.created.length > 1 ? { idempotent_replay: 1, checked_in: 0 } : {}) })
      case CREATE:
        if (this.moved?.(sent())) return this.refuse(route)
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

/** The panel's real styles: without them the form is not a window that scrolls. */
async function panelCss() {
  const out = await viteBuild({
    root: path.dirname(SRC),
    configFile: false,
    logLevel: "silent",
    plugins: [tailwindcss()],
    build: { write: false, rollupOptions: { input: path.join(SRC, "index.css") } },
  })
  return String(out.output.find((f) => f.fileName.endsWith(".css")).source)
}

async function opened({ asks = true, experiences = [], options = {}, priced, left } = {}) {
  const server = new Server(asks, experiences, options)
  server.left = left
  server.priced = priced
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

  for (const cuts of [1, 2]) {
    test(`a walk-in booked with its answer lost ${cuts === 1 ? "once, asked again by itself: nothing said" : "twice: pressed again, the desk is told"}`, async () => {
      const page = await opened()
      await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
      await pickDocument(page, "Foreign document")
      const go = page.getByRole("button", { name: /continue to check-in/i }).and(page.locator(":enabled"))
      page.server.cuts = cuts
      await go.click()
      if (cuts > 1) {
        await page.getByText(/Can't reach Kamra right now/).first().waitFor()
        await go.click()
      }
      await page.getByText(/Check-in not finished yet/).first().waitFor()
      const said = page.getByText(/This arrival was already booked before the connection dropped/)
      // behind the check-in's window, and inside it, where it is read
      assert.equal(await said.count(), (cuts - 1) * 2)
      assert.equal(await page.getByRole("dialog").last().getByText(/This arrival was already booked/).count(), cuts - 1)
      assert.equal(new Set(page.server.created.map((c) => c.idempotency_key)).size, 1)
      assert.deepEqual(page.errors, [])
    })
  }

  // HR-500: the site already collected the stay; the server refuses to take it again
  for (const [site, name, due] of [["Airbnb", "Document from Uruguay", 112], ["Airbnb", "Foreign document", 0],
    ["Booking.com", "Document from Uruguay", 1232]]) {
    test(`a walk-in from ${site}, "${name}": proposes to collect ${due}`, async () => {
      const page = await opened()
      // the form asks for the site on a new booking and keeps it when it turns into a walk-in
      await page.locator("select", { has: page.locator(`option[value="${site}"]`) }).selectOption(site)
      await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
      await pickDocument(page, name)
      const amount = page.getByRole("spinbutton", { name: /Amount collected/ })
      await page.waitForFunction(([el, want]) => Number(el.value) === want, [await amount.elementHandle(), due])
      const go = page.getByRole("button", { name: /continue to check-in/i })
      await go.and(page.locator(":enabled")).click()
      for (let i = 0; i < 20 && !page.server.created.length; i++) await page.waitForTimeout(50)
      assert.deepEqual([page.server.created[0].booked_via, page.server.created[0].payment_amount], [site, due])
    })
  }

  // 45j: the site has the money: nothing is required now, by the rate nor by what the site sold it for
  for (const [site, sold, rooms] of [["Airbnb", "", 1], ["Airbnb", "1500", 1], ["Airbnb", "", 2], ["Booking.com", "", 1]]) {
    test(`a booking from ${site}, ${rooms} room(s), sold for "${sold}": says what is required now only if the hotel collects`, async () => {
      const page = await opened()
      await page.locator("select", { has: page.locator(`option[value="${site}"]`) }).selectOption(site)
      if (sold) await page.getByPlaceholder("Rate card price").fill(sold)
      for (let i = 1; i < rooms; i++) await page.getByRole("button", { name: "Add another room" }).click()
      await pickDocument(page, "Document from Uruguay")
      await page.waitForFunction(() => /sold it for/.test(document.querySelector("aside")?.innerText ?? ""))
      const said = await page.locator("aside").innerText()
      if (site === "Airbnb") assert.doesNotMatch(said, /Deposit expected now|Advance US\$/)
      else assert.match(said, /Deposit expected now: US\$1,232/)
    })
  }

  // L45F-B12: the hotel asks 110 for the night and the site sold it for 200: [room, tax, total], what is
  // said to be required now and what is proposed to collect
  for (const [site, name, sums, required, due] of [
    ["Airbnb", "Document from Uruguay", [200, 20, 220], null, 20],
    ["Airbnb", "Foreign document", [200, 0, 200], null, 0],
    ["Booking.com", "Document from Uruguay", [200, 20, 220], 220, 220]]) {
    test(`a walk-in ${site} sold for 200, "${name}": the quote adds up to ${sums[2]}`, async () => {
      const page = await opened()
      page.server.priced = { nights: 1, rate: 110 }
      await page.locator("select", { has: page.locator(`option[value="${site}"]`) }).selectOption(site)
      await page.getByPlaceholder("Rate card price").fill("200")
      await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
      await pickDocument(page, name)
      const amount = page.getByRole("spinbutton", { name: /Amount collected/ })
      await page.waitForFunction(([el, want]) => Number(el.value) === want &&
        /1 night(?!s)/.test(document.querySelector("aside")?.innerText ?? ""), [await amount.elementHandle(), due])
      const said = (await page.locator("aside").innerText()).replace(/\s+/g, " ")
      const money = (text) => [...text.matchAll(/US\$([\d.,]+\d)/g)].map((m) => Number(m[1].replaceAll(",", "")))
      assert.deepEqual(money(said).slice(0, 3), sums, said)
      assert.equal(money(/Deposit expected now.*/.exec(said)?.[0] ?? "")[0] ?? null, required, said)
    })
  }

  // the server saves a site's booking at what it sold it for plus the tax of a guest who lives here, that of
  // the agreed extra guests included; their charge, the pets and the cleaning go on the hotel's bill: 3
  // nights sold for 200. [room, tax, total], required now, proposed to collect, and what the bill adds
  const GUEST = { over_capacity_total: 90 }
  const FEES = { pet_charge: 12, cleaning_fee: 15 }
  for (const [site, name, own, sums, required, due, bill] of [
    ["Airbnb", "Document from Uruguay", GUEST, [200, 29, 229], null, 29, "extra guests US$90.00"],
    ["Airbnb", "Foreign document", GUEST, [200, 0, 200], null, 0, "extra guests US$90.00"],
    ["Booking.com", "Document from Uruguay", GUEST, [200, 29, 229], 229, 229, "extra guests US$90.00"],
    ["Booking.com", "Foreign document", GUEST, [200, 0, 200], 200, 200, "extra guests US$90.00"],
    ["Airbnb", "Document from Uruguay", FEES, [200, 20, 220], null, 20, "pets US$13.20 and cleaning US$16.50"],
    ["Booking.com", "Foreign document", FEES, [200, 0, 200], 200, 200, "pets US$12.00 and cleaning US$15.00"],
    ["Airbnb", "Document from Uruguay", { meal_total: 30 }, [200, 20, 220], null, 20, null]]) {
    test(`a walk-in ${site} sold for 200, "${name}", and ${Object.keys(own)}: ${sums.join(" ")}, then ${bill}`, async () => {
      const page = await opened()
      page.server.priced = { nights: 3, rate: 110, own }
      await page.locator("select", { has: page.locator(`option[value="${site}"]`) }).selectOption(site)
      await page.getByPlaceholder("Rate card price").fill("200")
      await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
      const requoted = page.waitForResponse((r) =>
        r.url().endsWith("/kamra.api.get_quote") && !!r.request().postDataJSON().tax_resident)
      await pickDocument(page, name)
      await requoted
      await page.waitForTimeout(100)
      const said = (await page.locator("aside").innerText()).replace(/\s+/g, " ")
      const money = (text) => [...text.matchAll(/US\$([\d.,]+\d)/g)].map((m) => Number(m[1].replaceAll(",", "")))
      assert.deepEqual(money(said).slice(0, sums.length), sums, said)
      assert.equal(money(/Deposit expected now.*/.exec(said)?.[0] ?? "")[0] ?? null, required, said)
      assert.equal(/The hotel's bill also charges: (.*?)\.(?= |$)/.exec(said)?.[1] ?? null, bill, said)
      assert.equal(Number(await page.getByRole("spinbutton", { name: /Amount collected/ }).inputValue()), due)
    })
  }

  // create_group_booking keeps neither the extra guests nor the pets
  for (const site of ["", "Booking.com"]) {
    test(`a second room, sold by "${site || "the hotel"}": extra guests and pets leave the quote and come back without it`, async () => {
      const page = await opened({ options: {
        room_types: [{ ...OPTIONS.room_types[0], max_extra_beds: 1 }],
        property: { ...OPTIONS.property, pets_allowed: 1, pet_charge: 12 },
      } })
      const asked = []
      page.on("request", (r) => r.url().endsWith("/kamra.api.get_quote") && asked.push(r.postDataJSON()))
      const last = async (n) => {
        for (let i = 0; i < 60 && asked.length < n; i++) await page.waitForTimeout(50)
        await page.waitForTimeout(400)
        return asked.splice(0)
      }
      const party = (q) => [q.over_capacity_charge ?? 0, q.pets ?? 0]
      if (site) {
        await page.locator("select", { has: page.locator(`option[value="${site}"]`) }).selectOption(site)
        await page.getByPlaceholder("Rate card price").fill("200")
      }
      await page.getByLabel("Pets").fill("1")
      const beds = page.locator("label", { hasText: /^Extra guests/ }).locator("input")
      await beds.fill("1")
      await beds.blur()
      await page.getByPlaceholder("What you agreed for them").fill("30")
      assert.deepEqual(party((await last(1)).at(-1)), [30, 1])

      // no reason was written: with one room it cannot be booked, and with two there is nothing to explain
      const confirm = page.getByRole("button", { name: "Confirm booking" })
      assert.equal(await confirm.isDisabled(), true)
      await page.getByRole("button", { name: "Add another room" }).click()
      const two = await last(2)
      assert.ok(two.length >= 2)
      assert.deepEqual(two.map(party), two.map(() => [0, 0]))
      assert.deepEqual([await page.getByLabel("Pets").count(), await beds.count()], [0, 0])
      await page.getByText("With several rooms, pets are added later, on each room's card.").waitFor()
      assert.equal(await confirm.isDisabled(), false)

      await page.getByRole("button", { name: "Remove room" }).click()
      assert.deepEqual(party((await last(1)).at(-1)), [30, 1])
      assert.deepEqual([await page.getByLabel("Pets").inputValue(), await beds.inputValue()], ["1", "1"])
      assert.equal(await page.getByText("With several rooms, pets").count(), 0)
      await page.getByRole("button", { name: "Add another room" }).click()
      await last(2)
      await pickDocument(page, "Foreign document")
      const sent = await book(page)
      assert.equal(sent.method, CREATE_GROUP)
      assert.doesNotMatch(JSON.stringify(sent), /pets|over_capacity/)
    })
  }

  // nor a voucher, the levy exemption and the add-ons: the total is what the rooms are saved at (HR-506)
  test("a second room: the voucher, the levy exemption and the add-ons leave the total and come back without it", async () => {
    const page = await opened({
      asks: false,
      experiences: [{ name: "EXP-1", experience_name: "Sunset walk", category: null, price: 10, gst_rate: 0,
        duration: null, description: null, image_url: null }],
      options: { can_set_rate: true, vouchers: VOUCHERS, property: { ...OPTIONS.property, has_levy: 1, room_levy_label: "City tax" } },
    })
    // 1,120 a room; 10% less with the voucher and 50 less without the levy
    page.server.priced = (asked) => {
      const off = (asked.voucher_code ? 112 : 0) + (asked.levy_exempt ? 50 : 0)
      return { nights: 7, rate: 160, own: { discount: off, amount_after_tax: 1120 - off } }
    }
    const total = (text) => page.waitForFunction((want) =>
      document.querySelector("aside .text-3xl")?.textContent.includes(want), text)
    const voucher = page.getByLabel("Voucher")
    const exempt = page.getByLabel("Exempt this stay from the City tax")
    await voucher.selectOption("OFFER10")
    await exempt.check()
    await page.getByRole("button", { name: "Company, add-ons & arrival details" }).click()
    await page.getByRole("button", { name: /Sunset walk/ }).click()
    await total("968")

    await page.getByRole("button", { name: "Add another room" }).click()
    await total("2,240")
    assert.deepEqual([await voucher.count(), await exempt.count()], [0, 0])
    assert.doesNotMatch(await page.locator("aside").innerText(), /Voucher|Add-ons/)
    await page.getByText(/^With several rooms, the voucher is applied later/).waitFor()
    assert.equal(await page.getByText(/cannot be combined with a rate plan or a voucher/).count(), 0)

    await page.getByRole("button", { name: "Remove room" }).click()
    await total("968")
    assert.deepEqual([await voucher.inputValue(), await exempt.isChecked()], ["OFFER10", true])

    await page.getByRole("button", { name: "Add another room" }).click()
    await total("2,240")
    const sent = await book(page)
    assert.equal(sent.method, CREATE_GROUP)
    assert.doesNotMatch(JSON.stringify(sent), /voucher|levy|addons|EXP-1/)
  })

  test("one room: the voucher, the levy exemption and the add-ons are sent as typed", async () => {
    const page = await opened({
      asks: false,
      experiences: [{ name: "EXP-1", experience_name: "Sunset walk", category: null, price: 10, gst_rate: 0,
        duration: null, description: null, image_url: null }],
      options: { vouchers: VOUCHERS, property: { ...OPTIONS.property, has_levy: 1, room_levy_label: "City tax" } },
    })
    await page.getByLabel("Voucher").selectOption("OFFER10")
    await page.getByLabel("Exempt this stay from the City tax").check()
    await page.getByRole("button", { name: "Company, add-ons & arrival details" }).click()
    await page.getByRole("button", { name: /Sunset walk/ }).click()
    const sent = await book(page)
    assert.deepEqual([sent.method, sent.voucher_code, sent.levy_exempt, sent.addons],
      [CREATE, "OFFER10", 1, [{ experience: "EXP-1", qty: 1 }]])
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

// With a triple Kamra put for three, two went on being quoted it whole until the dates changed (HR 106F)
describe("Kamra picks the room type for the guests, as they change", () => {
  const type = (name, room_type_name, sleeps) => ({ name, room_type_name, base_price: 190,
    adults_capacity: sleeps, children_capacity: 1, max_total_occupants: sleeps })
  const own = {
    asks: false, options: { room_types: [type("RT-2", "Doble", 2), type("RT-3", "Triple", 3)] },
    left: { "RT-2": { free: 1, without_room: false }, "RT-3": { free: 1, without_room: false } },
  }
  const shown = (page) => page.locator("select", { has: page.locator("option", { hasText: "Triple" }) })
  const adults = (page) => page.locator("label", { hasText: /^Adults/ }).locator("input")
  /** Say how many and wait for the price of `room`: no other type is quoted for them on the way. */
  const say = async (page, n, room) => {
    const from = page.server.quoted.length
    await adults(page).fill(String(n))
    for (let i = 0; i < 60 && page.server.quoted.length === from; i++) await page.waitForTimeout(50)
    assert.deepEqual(page.server.quoted.slice(from).map((q) => [q.adults, q.room_type]), [[n, room]])
    assert.equal(await shown(page).inputValue(), room)
  }

  test("three get the triple and two a double again, with the dates as they were", async () => {
    const page = await opened(own)
    assert.equal(await shown(page).inputValue(), "RT-2")
    await say(page, 3, "RT-3")
    await say(page, 2, "RT-2")
    assert.equal(page.server.sold.length, 1)
  })

  test("a room type picked by hand stays, and a walk-in's nights are asked as one", async () => {
    const page = await opened(own)
    await shown(page).selectOption("RT-3")
    await say(page, 3, "RT-3")
    await say(page, 2, "RT-3")
    assert.ok(page.server.rated.every((r) => r.arriving === undefined))
    await page.getByRole("radio", { name: "Walk-in" }).click()
    for (let i = 0; i < 60 && !page.server.rated.at(-1).arriving; i++) await page.waitForTimeout(50)
    assert.equal(page.server.rated.at(-1).arriving, 1)
    assert.equal(page.server.quoted.at(-1).arriving, 1)
  })
})

// D-HR-202: New booking says what the season asks for and books fewer nights anyway. The server refuses a
// short stay without `short_stay`, so every way of saving has to send it, and so does every quote
describe("Below the season's minimum of nights: a notice, never a stop", () => {
  const nightsOf = (a) => Math.round((Date.parse(a.check_out_date) - Date.parse(a.check_in_date)) / 864e5)
  const minimum = (n) => (a) => ({ nights: nightsOf(a), rate: 160, own: { minimum_nights: n(a) } })
  const NOTICE = /This season requires a minimum of (\d+) nights\. You can still create the booking\./
  const notice = (page) => page.getByRole("status").filter({ hasText: NOTICE })
  // a field's label also holds its − and + buttons
  const field = (page, name) => page.locator("label", { hasText: name }).locator("input")
  const nights = (page) => field(page, /^Nights/)
  /** The form opens on 7 nights: ask for one. */
  const oneNight = async (page) => {
    await nights(page).fill("1")
    await notice(page).waitFor()
    return page
  }
  const short = async (own) => oneNight(await opened({ asks: false, priced: minimum(() => 3), ...own }))

  test("it shows under the dates, stays while the adults change and leaves at the minimum", async () => {
    const page = await short()
    await notice(page).waitFor()
    assert.match(await notice(page).innerText(), /minimum of 3 nights/)
    const [dates, box] = [await field(page, /^Check-in/).boundingBox(), await notice(page).boundingBox()]
    const under = await nights(page).boundingBox()
    assert.ok(dates.y + dates.height <= box.y && box.y + box.height <= under.y, "between the dates and the counts")

    await page.evaluate(() => {
      window.gone = 0
      new MutationObserver(() => { if (!/minimum of 3 nights/.test(document.body.innerText)) window.gone++ })
        .observe(document.body, { childList: true, subtree: true, characterData: true })
    })
    const asked = page.server.quoted.length
    await field(page, /^Adults/).fill("1")
    for (let i = 0; i < 40 && page.server.quoted.length === asked; i++) await page.waitForTimeout(50)
    await page.waitForTimeout(100)
    assert.equal(page.server.quoted.at(-1).adults, 1)
    assert.equal(await page.evaluate(() => window.gone), 0, "it blinked")

    await nights(page).fill("3")
    await notice(page).waitFor({ state: "detached" })
    await nights(page).fill("2")
    await notice(page).waitFor()
    assert.ok(page.server.quoted.every((q) => q.short_stay === 1))
    assert.ok(page.server.rated.length)
    assert.ok(page.server.rated.every((q) => q.short_stay === 1))
  })

  // On a 1366x768 laptop the dates sit at the foot of the form and the notice came out below it (80B)
  test("it is brought into sight under the dates, once, and the focus stays in the date", async () => {
    const css = await panelCss()
    for (const [tab, reducedMotion] of [["Reservation", "no-preference"], ["Walk-in", "reduce"]]) {
      const page = await opened({ priced: minimum(() => 3) })
      await page.setViewportSize({ width: 1366, height: 768 })
      await page.emulateMedia({ reducedMotion })
      await page.addStyleTag({ content: css })
      await page.getByRole("radio", { name: tab, exact: true }).click()
      const [arrival, departure] = [field(page, /^Check-in/), field(page, /^Check-out/)]
      const form = page.locator(".overflow-y-auto", { has: departure })
      const scrolled = () => form.evaluate((e) => e.scrollTop)
      const settled = async () => {
        for (let last = -1, now = await scrolled(); now !== last; now = await scrolled()) {
          last = now
          await page.waitForTimeout(150)
        }
        return scrolled()
      }
      const inSight = async (what) => {
        const [view, box] = [await form.boundingBox(), await what.boundingBox()]
        return box.y >= view.y - 1 && box.y + box.height <= view.y + view.height + 1
      }
      // the dates at the foot of what is seen, as the desk meets them
      await departure.evaluate((e) => e.scrollIntoView({ block: "end" }))
      const before = await settled()

      const next = new Date(`${await arrival.inputValue()}T00:00:00Z`)
      next.setUTCDate(next.getUTCDate() + 1)
      await departure.fill(next.toISOString().slice(0, 10))
      await notice(page).waitFor()
      assert.ok((await settled()) > before, `${tab}: it did not scroll`)
      assert.ok(await inSight(notice(page)), `${tab}: the notice is cut`)
      assert.ok((await inSight(arrival)) && (await inSight(departure)), `${tab}: the dates left`)
      assert.ok(await departure.evaluate((e) => e === document.activeElement), `${tab}: the focus left the date`)

      // further down, with the notice out of sight (a lower window: this short form has no more to
      // scroll): the same notice does not call again
      await page.setViewportSize({ width: 1366, height: 500 })
      const adults = field(page, /^Adults/)
      await adults.evaluate((e) => e.scrollIntoView({ block: "start" }))
      const down = await settled()
      assert.ok(!(await inSight(notice(page))), `${tab}: the notice is still in sight`)
      const asked = page.server.quoted.length
      await adults.fill("1")
      for (let i = 0; i < 40 && page.server.quoted.length === asked; i++) await page.waitForTimeout(50)
      assert.equal(page.server.quoted.at(-1).adults, 1)
      await page.waitForTimeout(100)
      assert.equal(await settled(), down, `${tab}: the adults moved the form`)
    }
  })

  // The walk-in's rooms are asked again for the new dates: "hasn't been cleaned yet" comes back after the
  // notice, above it, and pushed it out of the window (82E)
  test("a room not cleaned, said later above it, does not leave the notice cut", async () => {
    const page = await opened({ priced: minimum(() => 3) })
    page.server.roomStatus = "Dirty"
    page.server.roomsAfter = 900
    await page.setViewportSize({ width: 1366, height: 768 })
    await page.emulateMedia({ reducedMotion: "reduce" })
    await page.addStyleTag({ content: await panelCss() })
    await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
    const dirty = page.getByText(/hasn't been cleaned yet/)
    await dirty.waitFor()
    const departure = field(page, /^Check-out/)
    const form = page.locator(".overflow-y-auto", { has: departure })
    await departure.evaluate((e) => e.scrollIntoView({ block: "end" }))
    const next = new Date(`${await field(page, /^Check-in/).inputValue()}T00:00:00Z`)
    next.setUTCDate(next.getUTCDate() + 1)
    await departure.fill(next.toISOString().slice(0, 10))
    await notice(page).waitFor()
    assert.equal(await dirty.count(), 0, "the rooms answered before the quote: nothing is measured")
    await dirty.waitFor()
    await page.waitForTimeout(150)
    const [view, box] = [await form.boundingBox(), await notice(page).boundingBox()]
    assert.ok(box.y + box.height <= view.y + view.height + 1, `cut ${box.y + box.height - view.y - view.height}px`)
  })

  test("other dates never show the minimum of the ones before", async () => {
    const page = await short({ priced: minimum((a) => (a.check_in_date === ARRIVAL ? 3 : 1)) })
    await notice(page).waitFor()
    await field(page, /^Check-in/).fill(ARRIVAL.replace("-18", "-25"))
    await notice(page).waitFor({ state: "detached", timeout: 250 })
    await page.waitForTimeout(600)
    assert.equal(await notice(page).count(), 0)
  })

  test("one room and the waitlist are sent as a short stay", async () => {
    for (const [button, wait] of [["Confirm booking", undefined], ["Waitlist", 1]]) {
      const page = await short()
      await notice(page).waitFor()
      const sent = await book(page, button)
      assert.deepEqual([sent.method, sent.short_stay, sent.waitlist], [CREATE, 1, wait])
    }
  })

  test("one room and the waitlist keep the platform it was booked via, and its price", async () => {
    for (const [button, wait] of [["Confirm booking", undefined], ["Waitlist", 1]]) {
      const page = await short()
      await page.locator("label", { hasText: "Booked via" }).locator("select").selectOption("Booking.com")
      await page.locator("label", { hasText: "Sold for (incl. tax)" }).locator("input").fill("100")
      const sent = await book(page, button)
      assert.deepEqual([sent.waitlist, sent.booked_via, sent.ota_total], [wait, "Booking.com", 100])
    }
  })

  test("several rooms: the highest minimum of them, and the group is sent as a short stay", async () => {
    const page = await short({ options: { room_types: [...OPTIONS.room_types,
      { ...OPTIONS.room_types[0], name: "RT-2", room_type_name: "Triple" }] },
    priced: minimum((a) => (a.room_type === "RT-2" ? 4 : 2)) })
    await notice(page).filter({ hasText: "minimum of 2 nights" }).waitFor()
    await page.getByRole("button", { name: "Add another room" }).click()
    await page.locator("select", { has: page.locator('option[value="RT-2"]') }).last().selectOption("RT-2")
    await notice(page).filter({ hasText: "minimum of 4 nights" }).waitFor()
    const sent = await book(page)
    assert.deepEqual([sent.method, sent.short_stay, sent.rooms.length], [CREATE_GROUP, 1, 2])
    assert.ok(page.server.quoted.every((q) => q.short_stay === 1))
  })

  test("a walk-in says it too and is sent as a short stay", async () => {
    const page = await short()
    await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
    await notice(page).waitFor()
    await page.getByRole("button", { name: /continue to check-in/i }).and(page.locator(":enabled")).click()
    for (let i = 0; i < 20 && !page.server.created.length; i++) await page.waitForTimeout(50)
    assert.deepEqual([page.server.created[0].method, page.server.created[0].short_stay], [WALK_IN, 1])
  })
})

// 81A: the total is what is saved, and what the check-in will add for want of the photo is said before confirming
describe("A walk-in with a foreign document and no photo of it", () => {
  const line = (page) => page.getByTestId("id-photo-missing")

  test("the line is there only then: not for a document from here, a profile with the photo or a booking", async () => {
    const page = await opened()
    page.server.hits = [{ name: "GUEST-PHOTO", full_name: "Ana Photo", phone: null, email: null, vip: 0, blacklisted: 0, stays: 1 }]
    await pickDocument(page, "Foreign document")
    await page.getByText("US$1,120").first().waitFor()
    await page.waitForTimeout(500)
    assert.equal(await line(page).count(), 0)
    await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
    await line(page).waitFor()
    assert.match(await line(page).innerText(), /without it the stay adds US\$112.00 of tax/)
    const total = page.getByRole("button", { name: /continue to check-in/i })
    assert.match(await total.innerText(), /1,120/)
    await pickDocument(page, "Document from Uruguay")
    await line(page).waitFor({ state: "detached" })
    await pickDocument(page, "Foreign document")
    await line(page).waitFor()
    await page.locator('input[value="Test Guest"]').fill("Ana Photo")
    await page.getByText("Ana Photo").last().click()
    await line(page).waitFor({ state: "detached" })
    assert.equal(page.server.quoted.at(-1).guest, "GUEST-PHOTO")
    assert.match(await total.innerText(), /1,120/)
    assert.deepEqual(page.errors, [])
  })

  test("sold by a site: the tax is on what the site sold it for", async () => {
    const page = await opened()
    page.server.priced = { nights: 1, rate: 110 }
    await page.locator("select", { has: page.locator('option[value="Booking.com"]') }).selectOption("Booking.com")
    await page.getByPlaceholder("Rate card price").fill("200")
    await page.getByRole("radio", { name: "Walk-in", exact: true }).click()
    await pickDocument(page, "Foreign document")
    await line(page).getByText(/adds US\$20.00 of tax/).waitFor()
  })
})

// 82E: a year of six digits typed over Check-out priced thousands of nights and stopped the server for everybody
describe("A departure with the wrong year never reaches the server", () => {
  const TOO_LONG = "The stay cannot be longer than 400 nights. Check the dates."
  const nightsOf = (a) => (Date.parse(a.check_out_date) - Date.parse(a.check_in_date)) / 864e5
  const field = (page, name) => page.locator("label", { hasText: name }).locator("input")

  test("typed key by key, or as a number of nights: it is said there, and the right date goes on", async () => {
    const page = await opened()
    const [departure, nights] = [field(page, /^Check-out/), field(page, /^Nights/)]
    const { server } = page
    const said = page.getByText(TOO_LONG)
    const confirm = page.getByRole("button", { name: "Confirm booking" })
    const year = ARRIVAL.slice(0, 4)

    await departure.focus()
    await page.keyboard.type("0130122026", { delay: 30 })
    assert.match(await departure.inputValue(), /^(\d{4}-\d{2}-\d{2})?$/, "a year of more than four digits")

    await departure.fill("9026-12-30")
    await said.waitFor()
    assert.ok(await confirm.isDisabled())
    await departure.fill(`${year}-01-20`)
    await said.waitFor({ state: "detached" })

    await nights.fill("5000")
    await said.waitFor()
    assert.ok(await confirm.isDisabled())
    await page.waitForTimeout(600) // the quote waits for the typing to end
    await departure.fill(`${year}-01-21`)
    await said.waitFor({ state: "detached" })
    await confirm.and(page.locator(":enabled")).waitFor()

    assert.equal(server.quoted.at(-1).check_out_date, `${year}-01-21`)
    const asked = [...server.quoted, ...server.rated, ...server.sold, ...server.roomed]
    assert.deepEqual(asked.filter((a) => !(nightsOf(a) <= 400)), [])
    assert.deepEqual(page.errors, [])
  })
})

// A double cleaned, sold or freed between the quote and the save moves the triple's price: the form said
// 380, 380 were collected and the booking was kept at 460 (HR 106I)
describe("The total on screen is the one saved, or nothing is", () => {
  const total = (page, re) => page.waitForFunction((re) => new RegExp(re).test(document.querySelector("aside")?.innerText ?? ""), re.source)
  for (const [kind, button, method] of [["Walk-in", /continue to check-in$/i, WALK_IN], ["Reservation", /^Confirm booking$/, CREATE]]) {
    test(`${kind}: refused, it is quoted again, what was typed stays and it goes at the new total`, async () => {
      let rate = 100
      const page = await opened({ asks: false, priced: () => ({ nights: 7, rate }) })
      if (kind === "Walk-in") {
        await page.getByRole("radio", { name: "Walk-in" }).click()
        for (let i = 0; i < 60 && !(page.server.quoted.at(-1).arriving && page.server.rated.at(-1).arriving); i++) await page.waitForTimeout(50)
      }
      const go = page.locator("button", { hasText: button }).and(page.locator(":enabled"))
      await total(page, /\b700\b/)
      await go.waitFor()
      rate = 110
      page.server.moved = (asked) => asked.expected_total !== 7 * rate
      const [quoted, rated] = [page.server.quoted.length, page.server.rated.length]
      await go.click()
      await total(page, /\b770\b/)
      assert.deepEqual(page.server.refused.map((a) => a.expected_total), [700])
      assert.equal(page.server.created.length, 0)
      assert.equal(page.server.quoted.length, quoted + 1)
      assert.match(await page.locator("aside").innerText(), /The price changed/)
      await page.waitForTimeout(500)
      assert.equal(page.server.rated.length, rated + 1)
      await go.click()
      for (let i = 0; i < 60 && !page.server.created.length; i++) await page.waitForTimeout(50)
      const [sent] = page.server.created
      assert.deepEqual([sent.method, sent.guest_name, sent.expected_total], [method, "Test Guest", 770])
      // the same booking asked again: the total is no part of its key
      assert.equal(sent.idempotency_key, page.server.refused[0].idempotency_key)
    })
  }

  // the double freed is the reason the triple moved: put by Kamra, the room is chosen again; by hand, it stays
  for (const [who, end, total] of [["Kamra", "RT-2", 700], ["the desk", "RT-3", 770]]) {
    test(`refused, what is left is asked again: a triple put by ${who} ends in ${end}`, async () => {
      let rate = 100
      const type = (name, room_type_name, sleeps) => ({ name, room_type_name, base_price: 100,
        adults_capacity: sleeps, children_capacity: 1, max_total_occupants: sleeps })
      const left = (doubles) => ({ "RT-2": { free: doubles, without_room: false }, "RT-3": { free: 1, without_room: false } })
      const page = await opened({ asks: false, left: left(who === "Kamra" ? 0 : 1),
        options: { room_types: [type("RT-2", "Doble", 2), type("RT-3", "Triple", 3)] },
        priced: (a) => ({ nights: 7, rate: a.room_type === "RT-3" ? rate : 100 }) })
      const room = page.locator("select", { has: page.locator("option", { hasText: "Triple" }) })
      if (who !== "Kamra") await room.selectOption("RT-3")
      for (let i = 0; i < 60 && page.server.quoted.at(-1).room_type !== "RT-3"; i++) await page.waitForTimeout(50)
      const go = page.getByRole("button", { name: "Confirm booking" }).and(page.locator(":enabled"))
      await go.waitFor()
      rate = 110
      page.server.left = left(1)
      page.server.moved = (a) => a.expected_total !== (a.room_type === "RT-3" ? 770 : 700)
      const asked = page.server.sold.length
      await go.click()
      for (let i = 0; i < 60 && !page.server.refused.length; i++) await page.waitForTimeout(50)
      await page.waitForTimeout(900)
      assert.equal(page.server.sold.length, asked + 1)
      assert.equal(await room.inputValue(), end)
      assert.match(await page.locator("aside").innerText(), who === "Kamra" ? /available now: Doble/ : /The price changed/)
      await go.click()
      for (let i = 0; i < 60 && !page.server.created.length; i++) await page.waitForTimeout(50)
      assert.deepEqual(page.server.created.map((a) => [a.room_type, a.expected_total]), [[end, total]])
    })
  }

  test("a day use is quoted at its hours, as it is saved", async () => {
    const page = await opened({ asks: false, options: { property: { ...OPTIONS.property, offer_day_use: 1 } } })
    await page.getByRole("button", { name: "Day use" }).or(page.getByRole("radio", { name: "Day use" })).click()
    for (let i = 0; i < 60 && !page.server.quoted.at(-1).check_in_time; i++) await page.waitForTimeout(50)
    const sent = await book(page)
    const hours = (a) => [a.check_in_time, a.check_out_time]
    assert.deepEqual(hours(page.server.quoted.at(-1)), ["10:00", "18:00"])
    assert.deepEqual(hours(sent), ["10:00", "18:00"])
  })

  test("quoted the same again after a refusal, it goes without it: a good booking is never stuck", async () => {
    const page = await opened({ asks: false })
    page.server.moved = (asked) => asked.expected_total !== undefined
    const go = page.getByRole("button", { name: "Confirm booking" }).and(page.locator(":enabled"))
    await go.click()
    for (let i = 0; i < 60 && !page.server.refused.length; i++) await page.waitForTimeout(50)
    await page.waitForTimeout(700)
    await go.click()
    for (let i = 0; i < 60 && !page.server.created.length; i++) await page.waitForTimeout(50)
    assert.deepEqual(page.server.created.map((a) => a.expected_total), [undefined])
  })

  test("neither a platform's price nor the waitlist send it", async () => {
    let page = await opened({ asks: false })
    await page.locator("label", { hasText: "Booked via" }).locator("select").selectOption("Booking.com")
    await page.locator("label", { hasText: "Sold for (incl. tax)" }).locator("input").fill("900")
    assert.equal((await book(page)).expected_total, undefined)
    page = await opened({ asks: false })
    assert.equal((await book(page, "Waitlist")).expected_total, undefined)
  })
})

// Above the dates, the notice was out of sight at a phone's width while they were being changed (HR 106I)
test("a bigger room standing in is said once, right under the dates", async () => {
  const type = (name, room_type_name, sleeps) => ({ name, room_type_name, base_price: 190,
    adults_capacity: sleeps, children_capacity: 1, max_total_occupants: sleeps })
  const page = await opened({ asks: false, options: { room_types: [type("RT-2", "Doble", 2), type("RT-3", "Triple", 3)] },
    left: { "RT-2": { free: 0, without_room: false }, "RT-3": { free: 1, without_room: false } } })
  const notice = page.getByRole("status").filter({ hasText: /No Doble is left for these dates/ })
  await notice.waitFor()
  assert.equal(await notice.count(), 1)
  const [date, nights] = [page.locator('input[type="date"]').first(), page.locator("label", { hasText: /^Nights/ }).locator("input")]
  const [above, box, below] = [await date.boundingBox(), await notice.boundingBox(), await nights.boundingBox()]
  assert.ok(above.y < box.y && box.y < below.y, JSON.stringify([above, box, below]))
})
