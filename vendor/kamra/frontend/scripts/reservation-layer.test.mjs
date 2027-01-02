// A booking opened from any screen of the desk opens over it: the same panel as in Reservations, with the screen
// under it as it was. «To collect and to refund» on Today, the registration card, a ticket with its own panel open and
// the Message Center; every way to close it and where the desk stays; what changes in it, seen under it with what was
// half written kept; its own links; and a new tab or a reload, that open it in Reservations as always. The panel as it
// is built (vite, with its styles) runs in headless Chromium against a stubbed server:
//
//   node --test scripts/reservation-layer.test.mjs
//
// Needs this frontend's node_modules (vite, and playwright, a dev dependency) and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, afterEach, before, describe, test } from "node:test"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { chromium } from "playwright"
import { build } from "vite"

const ROOT = path.resolve(import.meta.dirname, "..")
const ORIGIN = "http://kamra.test"
const DORA = "RES-T-1"
const AT = "2027-06-14 10:00:00"

const files = new Map()
let browser
let contexts = []

before(async () => {
  const out = await build({
    root: ROOT, base: "/", configFile: false, logLevel: "silent", publicDir: false, plugins: [react(), tailwindcss()],
    build: { write: false, minify: false, reportCompressedSize: false },
  })
  for (const f of out.output) files.set(`/${f.fileName}`, f.type === "chunk" ? f.code : f.source)
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => Promise.all(contexts.splice(0).map((c) => c.close())))

const TYPES = { ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2" }

const LOCALE = {
  currency_symbol: "$", locale: "es-UY", currency: "UYU", tax_label: "IVA", tax_id_label: "RUT", tax_rates: [0, 10, 22],
  id_types: ["Passport"], id_type_hints: {}, payment_modes: ["Cash"], instant_payment_modes: [], outlet_payment_modes: ["Cash"],
  card_payment_modes: [], default_nationality: "", adult_age: 18, minor_ids: "foreign", fnb_charge_words: [], desk_pages: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}
const STAY = {
  name: DORA, guest_name: "Dora Diaz", check_in_date: "2027-06-13", check_out_date: "2027-06-16", status: "Checked In", room: "T-102",
}
const COLUMNS = { top: [], left: ["platform_collections"], right: [], hidden: [] }
const person = (row, full_name) => ({
  row, full_name, age: 40, gender: "", nationality: "", id_type: "", id_number: "", phone: "", id_file: null, arrived_at: null, left_at: null,
})

class Server {
  requests = null // the stay's special requests
  occupants = [person("o1", "Dora Diaz"), person("o2", "Luis Diaz")]
  owing = 30
  said = 24 // messages in Dora's conversation

  detail() {
    return {
      ...STAY, group: null, source: "OTA", channel: "Booking.com", residence: null, booking_type: "Individual", property: "Hotel T",
      nights: 3, adults: 2, children: 0, room_number: "102", room_type: "T-DBL", room_type_name: "Double", special_requests: this.requests,
      open_requests: [], late_arrival: 0, occupants: [], night_rates: [], precheckin_status: "Not Started", group_paid: 0, paid_on_bills: 0,
      documents: [], amount_after_tax: 300, advance_paid: 0, folio_name: "FOLIO-T-1", collection: null,
      money: { total: 300, paid: 0, due: 300, has_folio: true, source: "folio" },
      deposit: { pct: 0, expected: 0, paid: 0, due: 0, link_url: null, link_amount: null, can_take: false },
      guest: { name: "G-1", full_name: "Dora Diaz", phone: null, email: null, vip: 0, blacklisted: 0, stays: 1, last_stay: null },
      booker: null, cancellation: null, warnings: { id_document_missing: false, id_unverified: false }, checkin_backfill: [],
      actions: {
        can_check_in: false, can_check_out: false, can_cancel: false, can_confirm: false, can_no_show: false, can_amend: true,
        can_reinstate: false, can_reverse_check_in: false, can_delete: false,
      },
    }
  }

  card() {
    return {
      language: "en", copy: 0, signature: null, guest_card: null, tax_label: "IVA", documents: [], occupants: this.occupants,
      property: {
        property_name: "Hotel T", logo_url: null, address: "", gstin: null, phone: null, email: null, checkin_time: "14:00", checkout_time: "11:00",
      },
      money: { folio: "FOLIO-T-1", grand_total: 300, paid_total: 0, balance: 300, advance: 0, deposit_held: 0, refunded: 0 },
      reservation: {
        ...STAY, room: "102", room_number: "102", room_type: "DBL", nights: 3, adults: 2, children: 0, rate_total: 300, advance_paid: 0,
        company: null, booked_by_name: null, source: "OTA", special_requests: this.requests,
      },
      guest: { full_name: "Dora Diaz", phone: null, email: null, nationality: null, id_type: null, id_number: null, guest_id: "G-1", address: "" },
    }
  }

  ticket() {
    return {
      name: "TKT-1", subject: "Towels", category: "Housekeeping", priority: "Medium", status: "Open", source: "Manual", room: "T-102",
      linked_to: null, guest_name: "Dora Diaz", due_by: AT, creation: AT, breached: 0, overdue: false, assigned_to_user: null,
      assigned_to_name: null, resolved_by: null, resolved_by_name: null, age_hours: 0, minutes_left: 50, events: [], linked: [],
      description: null, resolution_note: null, resolve_minutes: null, response_minutes: null,
      stay: { ...STAY, guest_name: this.requests ?? STAY.guest_name },
    }
  }

  owed() {
    const rows = Array.from({ length: this.owing }, (_, i) => ({
      name: i ? `RES-T-${i + 1}` : DORA, guest_name: i ? `Guest ${i + 1}` : "Dora Diaz", channel: "Booking.com", status: "Confirmed",
      collector: "Hotel", check_in_date: "2027-06-20", nights: 2, charge_from: null, free_cancel_until: null, amount: 100,
      folio: null, state: i % 2 ? "now" : "ask", group: false, parts: null, outside: null,
    }))
    return { count: rows.length, total: rows.length * 100, refunds: { count: 0, total: 0 }, today: "2027-06-14", rows }
  }

  answer(method, body) {
    switch (method) {
      case "kamra.api.whoami":
        return { user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"], can: {
          Reservation: ["read", "write", "view_stays", "handle_stays"], "WhatsApp Message": ["reply_messages"], "Service Ticket": ["read", "write"],
          Property: ["app_front_desk"],
        } }
      case "kamra.api.property_locale": return LOCALE
      case "kamra.public_api.site_info": return { demo_mode: false, source_code: [] }
      case "kamra.api.my_properties": return [{ name: "Hotel T", property_name: "Hotel T", city: null }]
      case "kamra.notifications.bell":
        return { modules: ["front-desk"], unread: 1, items: [{
          name: "N-1", module: "front-desk", subject: "Dora wants a cot", route: `/reservations?open=${DORA}`, age: 5, unread: true,
        }] }
      case "kamra.message_center.unanswered": return { count: 1 }
      case "kamra.today_layout.get_today_layout":
        return { layout: COLUMNS, property_default: COLUMNS, built_in: COLUMNS, source: "default",
          widgets: [{ id: "platform_collections", home: "left" }] }
      case "kamra.api.front_desk_snapshot":
        return { date: "2027-06-14", today: "2027-06-14", calendar_today: "2027-06-14", business_date: "2027-06-14", arrivals: [], departures: [],
          in_house: [], rooms: [] }
      case "kamra.booking_requests.booking_requests": return { requests: [], count: 0 }
      case "kamra.channel_payments.to_collect": return this.owed()
      case "kamra.api.reservation_detail": return { ...this.detail(), name: body.reservation }
      case "kamra.api.save_special_requests":
        this.requests = body.special_requests
        this.occupants = [...this.occupants.map((o) => ({ ...o, row: `${o.row}b`, age: 41 })), person("o3b", "Nina Diaz")]
        this.owing = 29
        return {}
      case "kamra_uy.caja.api.movement_for_reservation": return { movement: null, defaults: null }
      case "kamra.api.linked_records": return { reservations: [], folios: [] }
      case "kamra.api.registration_card": return this.card()
      case "kamra.tickets.tickets_search":
        return { tickets: [this.ticket()], counts: { open: 1, mine: 0, unassigned: 1, overdue: 0, resolved: 0, all: 1 } }
      case "kamra.tickets.ticket_detail": return this.ticket()
      case "kamra.whatsapp.threads":
        return [{ number: "+59890000001", guest_name: "Dora Diaz", reservation: DORA, last_message: "…", last_direction: "Inbound",
          last_status: "Received", last_at: AT, unanswered: true }]
      case "kamra.whatsapp.thread":
        return { session_open: true, messages: Array.from({ length: this.said }, (_, i) => ({
          name: `m${i}`, direction: "Inbound", message_type: "Text", template_name: null, content: `Message ${i}, long enough to take its place`,
          status: "Received", error: null, creation: AT, reservation: DORA,
        })) }
      default: return /(search|list|_of|rates|states|requests|assignees|languages|modules|apps|instructions|show)$/.test(method) ? [] : null
    }
  }

  async route(route) {
    const url = new URL(route.request().url())
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const json = (body) => route.fulfill({ contentType: "application/json", body: JSON.stringify(body) })
    if (url.pathname.startsWith("/api/resource/")) return json({ data: url.pathname.split("/").length > 4 ? { name: decodeURIComponent(url.pathname.split("/").pop()) } : [] })
    if (url.pathname.startsWith("/api/")) {
      const method = url.pathname.replace("/api/method/", "")
      let body = Object.fromEntries(url.searchParams)
      try { body = { ...body, ...route.request().postDataJSON() } } catch { /* a GET */ }
      return json({ message: this.answer(method, body) })
    }
    const file = files.get(url.pathname)
    if (file) return route.fulfill({ contentType: TYPES[path.extname(url.pathname)] ?? "application/octet-stream", body: Buffer.from(file) })
    if (path.extname(url.pathname)) return route.fulfill({ status: 404, body: "" })
    return route.fulfill({ contentType: "text/html", body: String(files.get("/index.html")) })
  }
}

async function opened(at, { server = new Server(), width = 1280 } = {}) {
  const context = await browser.newContext({ locale: "en-GB", viewport: { width, height: 800 } })
  contexts.push(context)
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  await context.route(`${ORIGIN}/**`, (route) => server.route(route))
  context.setDefaultTimeout(6000)
  const page = await context.newPage()
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.goto(`${ORIGIN}/kamra${at}`)
  return { page, server, context }
}

const layer = (page, name = DORA) => page.getByRole("dialog").filter({ has: page.getByRole("heading", { name, exact: true }) })
const isOpen = (page, name) => layer(page, name).getByText("Special requests").waitFor()
const isShut = (page, name) => layer(page, name).waitFor({ state: "detached" })
const address = (page) => page.evaluate(() => (location.pathname.replace("/kamra", "") || "/") + location.search)
const still = (page) => page.evaluate(() => document.body.style.overflow)
const CLOSE = {
  "the X": (page, name) => layer(page, name).getByRole("button", { name: "Close", exact: true }).first().click(),
  "a click outside": (page) => page.mouse.click(20, 500),
  Escape: (page) => page.keyboard.press("Escape"),
  Back: (page) => page.goBack(),
}
/** A change made in the booking's panel. */
async function change(page, text) {
  const card = layer(page)
  await card.locator("textarea").first().fill(text)
  const saved = page.waitForResponse((r) => r.url().includes("save_special_requests"))
  await card.getByRole("button", { name: /save/i }).filter({ visible: true }).last().click()
  await saved
}

describe("Today, «To collect and to refund»", () => {
  for (const [how, shut] of Object.entries(CLOSE)) {
    test(`${how}: the same place of the same list`, async () => {
      const { page } = await opened("/")
      await page.getByRole("button", { name: "Show all" }).click()
      const row = page.getByRole("link", { name: "Guest 26", exact: true })
      await row.evaluate((e) => e.scrollIntoView({ block: "center" }))
      const at = async () => [await page.evaluate(() => scrollY), Math.round((await row.boundingBox()).y)]
      const before = await at()
      assert.ok(before[0] > 300, "the page is scrolled")
      await row.click()
      await isOpen(page, "RES-T-26")
      assert.equal(await address(page), "/reservations?open=RES-T-26")
      assert.equal(await still(page), "hidden")
      assert.equal(await page.getByRole("link", { name: "Today", exact: true }).first().getAttribute("aria-current"), "page", "the menu says Today")
      await shut(page, "RES-T-26")
      await isShut(page, "RES-T-26")
      assert.equal(await address(page), "/")
      assert.deepEqual(await at(), before)
      assert.equal(await still(page), "")
      assert.deepEqual(page.errors, [])
    })
  }

  test("its buttons too; closed twice in a row it does not leave Today; and Forward opens it again", async () => {
    const { page } = await opened("/tickets")
    await page.getByText("Towels").waitFor()
    await page.getByRole("link", { name: "Today", exact: true }).first().click()
    await page.getByRole("link", { name: "Open reservation" }).first().click()
    await isOpen(page)
    await layer(page).getByRole("button", { name: "Close", exact: true }).first().dblclick()
    await isShut(page)
    await page.waitForTimeout(200)
    assert.equal(await address(page), "/")
    await page.goForward()
    await isOpen(page)
    await page.getByText("To collect and to refund").waitFor({ state: "attached" })
    await page.goBack()
    await isShut(page)
    assert.equal(await address(page), "/")
  })

  test("what changes in it is seen under it at once", async () => {
    const { page } = await opened("/")
    await page.getByText("30 to collect", { exact: false }).waitFor()
    await page.getByRole("link", { name: "Dora Diaz", exact: true }).click()
    await isOpen(page)
    await change(page, "A cot")
    await page.getByText("29 to collect", { exact: false }).waitFor({ state: "attached" })
    assert.ok(await layer(page).isVisible())
  })

  test("another tab and a reload open it in Reservations, as always", async () => {
    const { page, context } = await opened("/")
    const row = page.getByRole("link", { name: "Dora Diaz", exact: true })
    const [tab] = await Promise.all([context.waitForEvent("page"), row.click({ modifiers: ["ControlOrMeta"] })])
    await isOpen(tab)
    await tab.getByRole("button", { name: "Configure table columns" }).waitFor({ state: "attached" })
    assert.equal(await tab.getByText("To collect and to refund").count(), 0)
    assert.equal(await layer(page).count(), 0)
    await row.click()
    await isOpen(page)
    await page.reload()
    await isOpen(page)
    assert.equal(await page.getByText("To collect and to refund").count(), 0)
    await layer(page).getByRole("button", { name: "Close", exact: true }).first().click()
    await isShut(page)
    assert.equal(await address(page), "/reservations")
  })

  test("the bell and the search open it over the screen, one over another, and closing goes back to it", async () => {
    const { page } = await opened("/tickets")
    await page.getByText("Towels").waitFor()
    await page.getByRole("button", { name: /Notifications/ }).first().click()
    await page.getByText("Dora wants a cot").click()
    await isOpen(page)
    await page.keyboard.press("Control+k")
    await page.getByRole("dialog").getByRole("textbox").or(page.getByPlaceholder(/Search/)).last().waitFor()
    await page.keyboard.press("Escape") // the search, not the booking
    await page.waitForTimeout(150)
    assert.ok(await layer(page).isVisible())
    await page.keyboard.press("Escape")
    await isShut(page)
    assert.equal(await address(page), "/tickets")
  })
})

describe("the registration card", () => {
  const openCard = async (...args) => {
    const all = await opened(`/grc/${DORA}`, ...args)
    await all.page.getByText("Occupant register").waitFor()
    return { ...all, names: all.page.getByPlaceholder("Full name"), link: all.page.getByRole("link", { name: "Open reservation" }) }
  }

  test("what is half written stays, and who the booking added is in the register", async () => {
    const { page, names, link } = await openCard()
    await names.nth(1).fill("Luis Alberto Diaz")
    await page.getByRole("button", { name: /Add/ }).last().click()
    await names.nth(2).fill("Half writ")
    await link.click()
    await isOpen(page)
    await change(page, "A cot")
    await page.getByText("A cot").first().waitFor({ state: "attached" }) // on the card, under it
    await page.keyboard.press("Escape")
    await isShut(page)
    assert.equal(await address(page), `/grc/${DORA}`)
    assert.deepEqual(await names.evaluateAll((all) => all.map((e) => e.value)), ["Dora Diaz", "Luis Alberto Diaz", "Half writ", "Nina Diaz"])
    assert.deepEqual(await page.getByPlaceholder("Age").evaluateAll((all) => all.map((e) => e.value)), ["41", "41", "", "40"])
    assert.deepEqual(page.errors, [])
  })

  test("the booking's own links go where they say, also to the card under it", async () => {
    const { page, link, names } = await openCard()
    await names.first().fill("Half written")
    await link.click()
    await isOpen(page)
    await layer(page).getByRole("link", { name: /registration/i }).first().click()
    await isShut(page)
    await page.waitForTimeout(200)
    assert.equal(await address(page), `/grc/${DORA}`)
    assert.equal(await names.first().inputValue(), "Half written")
    await link.click()
    await isOpen(page)
    await layer(page).getByRole("link", { name: /Open bill|Open folio/ }).first().click()
    await isShut(page)
    await page.waitForTimeout(200)
    assert.equal(await address(page), "/billing/FOLIO-T-1")
  })
})

test("a ticket open under it: Escape and the X close only the booking, and the page stays still until both are shut", async () => {
  const { page } = await opened("/tickets")
  await page.getByText("Towels").click()
  const box = page.getByTestId("ticket-stay")
  const note = page.getByPlaceholder(/Add a note/)
  await note.fill("Half a note")
  for (const how of ["Escape", "the X"]) {
    await box.getByRole("link").click()
    await isOpen(page)
    if (how === "Escape") {
      await change(page, "Dora with a cot")
      await box.getByText("Dora with a cot").waitFor({ state: "attached" })
    }
    await CLOSE[how](page)
    await isShut(page)
    assert.ok(await box.isVisible(), how)
    assert.equal(await note.inputValue(), "Half a note")
    assert.equal(await address(page), "/tickets?ticket=TKT-1")
    assert.equal(await still(page), "hidden")
  }
  await page.keyboard.press("Escape")
  await box.waitFor({ state: "detached" })
  assert.equal(await still(page), "")
  assert.deepEqual(page.errors, [])
})

for (const width of [1280, 390]) {
  test(`the Message Center (${width}): the same conversation at the same place, with its reply half written and a new message in`, async () => {
    const { page, server } = await opened("/messages", { width })
    await page.getByText("Message 23,").waitFor()
    const box = page.getByPlaceholder("Write your reply…")
    await box.fill("Half a reply")
    const chat = page.locator("div.overflow-y-auto").filter({ hasText: "Message 3," }).last()
    await page.waitForTimeout(600) // it goes down to the last one when it opens
    await page.getByRole("link", { name: /Open the booking/ }).scrollIntoViewIfNeeded()
    const at = async () => [await chat.evaluate((e) => Math.round(e.scrollTop)), await page.evaluate(() => Math.round(scrollY))]
    await chat.evaluate((e) => { e.scrollTop = 150 })
    const before = await at()
    assert.equal(before[0], 150)
    await page.getByRole("link", { name: /Open the booking/ }).click()
    await isOpen(page)
    server.said = 25
    await page.getByText("Message 24,").waitFor({ state: "attached", timeout: 20_000 })
    await page.waitForTimeout(600)
    await layer(page).getByRole("button", { name: "Close", exact: true }).first().click()
    await isShut(page)
    assert.deepEqual(await at(), before)
    assert.equal(await box.inputValue(), "Half a reply")
    assert.match(await address(page), /^\/messages/)
    assert.deepEqual(page.errors, [])
  })
}
