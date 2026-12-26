// A reply goes to the guest on the screen, never to another one. With the inbox
// open on Ana, the bell's link to Bruno changed the address and nothing else, and
// "your room is 105" reached Ana; and what was written for one guest on WhatsApp
// stayed in the box when the next one was opened (HR-450). The real OtaMessages
// and WhatsAppChat run in headless Chromium against a stubbed server:
//
//   node --test scripts/inbox-reply.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, afterEach, before, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"
import tailwindcss from "@tailwindcss/vite"
import { build as viteBuild } from "vite"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import OtaMessages from "./screens/OtaMessages"
import WhatsAppChat from "./screens/WhatsAppChat"
import { initLang } from "./lib/dir"

// what the bell does: navigate() with the inbox already mounted
function Bell() {
  window.ring = useNavigate()
  return null
}

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={[location.hash.slice(1)]}>
    <AuthProvider>
      <Bell />
      <Routes>
        <Route path="/ota-messages" element={<OtaMessages />} />
        <Route path="/whatsapp" element={<WhatsAppChat />} />
      </Routes>
    </AuthProvider>
  </MemoryRouter>,
))
`

const AT = "2027-06-14 10:00:00"
const guests = [["1", "Ana"], ["2", "Bruno"], ["3", "Carla"]]

const INBOXES = {
  "ota-messages": {
    link: (id) => `/ota-messages?thread=t${id}`,
    key: (id) => `t${id}`,
    box: "Write your reply…",
    asked: (body) => body.thread,
    threads: "kamra.channel_messages.threads",
    thread: "kamra.channel_messages.thread",
    reply: "kamra.channel_messages.reply",
    list: (rows) => ({
      app_missing: false, connected: true, is_admin: false,
      threads: rows.map(([id, name, more]) => ({
        thread: `t${id}`, provider: "BookingCom", platform: "Booking.com", reservation: null, guest_name: name,
        inquiry: false, check_in: null, check_out: null, nights: 0, room_type: null, last_at: AT,
        last_sender: "guest", unanswered: true, no_reply_needed: false, is_closed: false, preview: null, ...more,
      })),
    }),
    read: (name, more) => ({ messages: [{ id: name, sender: "guest", text: `I am ${name}${more}`, at: AT, attachments: [] }] }),
  },
  whatsapp: {
    link: (id) => `/whatsapp?number=59890000${id}`,
    key: (id) => `+59890000${id}`,
    box: "Reply to the guest…",
    asked: (body) => body.number,
    threads: "kamra.whatsapp.threads",
    thread: "kamra.whatsapp.thread",
    reply: "kamra.whatsapp.reply",
    list: (rows) => rows.map(([id, name]) => ({
      number: `+59890000${id}`, guest_name: name, reservation: null, last_message: "…", last_direction: "Inbound",
      last_status: "Received", last_at: AT,
    })),
    read: (name) => ({
      session_open: true,
      messages: [{
        name, direction: "Inbound", message_type: "Text", template_name: null, content: `I am ${name}`,
        status: "Received", error: null, creation: AT, reservation: null,
      }],
    }),
  },
}

let bundle
let browser
let contexts = []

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
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => Promise.all(contexts.splice(0).map((c) => c.close())))

/** The inbox open on Ana. `server.rows` is the list, `server.hold` the thread
 *  whose messages wait for `server.release()`, `server.fail` the one whose
 *  messages do not come, `server.sent` what went out. With `css` it is painted
 *  as in the panel, `width` px wide; `more` follows Ana's "I am Ana". */
async function opened(screen, { rows = guests.slice(0, 2), more = "", css = "", width = 1280 } = {}) {
  const inbox = INBOXES[screen]
  const server = { rows, sent: [], hold: null, release: null, fail: null }
  const context = await browser.newContext({ locale: "en-GB", viewport: { width, height: 800 } })
  contexts.push(context)
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><head><style>${css}</style></head>` +
          '<body><div id="root"></div><script type="module" src="/app.js"></script></body>',
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const body = () => route.request().postDataJSON()
    switch (url.pathname.replace("/api/method/", "")) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case inbox.threads:
        return reply(inbox.list(server.rows))
      case inbox.thread: {
        const [id, name] = guests.find(([g]) => inbox.key(g) === inbox.asked(body()))
        if (server.fail === id) return route.fulfill({ status: 502, contentType: "application/json", body: "{}" })
        if (server.hold === id) await new Promise((done) => (server.release = done))
        return reply(inbox.read(name, more))
      }
      case inbox.reply:
        server.sent.push([inbox.asked(body()), body().text])
        return reply({ id: "sent", sender: "property", text: body().text, at: AT, attachments: [] })
      default:
        return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/#/${screen}`)
  await page.getByText("I am Ana").waitFor()
  const box = page.getByPlaceholder(inbox.box)
  return {
    page, server, box,
    ring: (id) => page.evaluate((to) => window.ring(to), inbox.link(id)),
    send: () => page.getByRole("button", { name: "Send", exact: true }).click(),
    to: inbox.key,
  }
}

for (const screen of Object.keys(INBOXES)) {
  describe(screen, () => {
    test("the bell opens its guest with the inbox on another, and the reply is theirs", async () => {
      const { page, server, box, ring, send, to } = await opened(screen)
      await box.fill("Ana, half written")
      await ring("2")
      await page.getByText("I am Bruno").waitFor()
      assert.equal(await page.getByText("I am Ana").count(), 0)
      assert.equal(await box.inputValue(), "", "Ana's text is not in Bruno's box")
      await box.fill("Bruno, your room is 105")
      await send()
      await page.waitForFunction((el) => el.value === "", await box.elementHandle())
      assert.deepEqual(server.sent, [[to("2"), "Bruno, your room is 105"]])
      await page.getByRole("button", { name: /^Ana/ }).click()
      await page.getByText("I am Ana").waitFor()
      assert.equal(await box.inputValue(), "Ana, half written", "and it is still there in hers")
    })

    test("a conversation newer than the list opens too", async () => {
      const { page, server, box, ring, send, to } = await opened(screen)
      server.rows = guests
      await ring("3")
      await page.getByText("I am Carla").waitFor()
      await box.fill("Hello Carla")
      await send()
      await page.waitForFunction((el) => el.value === "", await box.elementHandle())
      assert.deepEqual(server.sent, [[to("3"), "Hello Carla"]])
    })

    test("messages that arrive late are not shown under another guest", async () => {
      const { page, server, ring } = await opened(screen)
      server.hold = "2"
      await ring("2")
      for (let i = 0; !server.release && i < 100; i++) await page.waitForTimeout(20)
      assert.ok(server.release, "Bruno's messages were asked for")
      assert.equal(await page.getByText("I am Ana").count(), 0, "Ana's are gone before Bruno's come")
      await page.getByRole("button", { name: /^Ana/ }).click()
      await page.getByText("I am Ana").waitFor()
      server.hold = null
      server.release()
      await page.waitForTimeout(200)
      assert.equal(await page.getByText("I am Bruno").count(), 0)
      assert.equal(await page.getByText("I am Ana").count(), 1)
    })

    test("messages that do not come leave no one else's on the screen", async () => {
      const { page, server } = await opened(screen)
      server.fail = "2"
      const failed = page.waitForResponse((r) => r.status() === 502)
      await page.getByRole("button", { name: /^Bruno/ }).click()
      await failed
      await page.waitForTimeout(200)
      assert.equal(await page.getByText("I am Ana").count(), 0)
    })
  })
}

// Whoever answers an Airbnb inquiry sees what the guest picked there; no one
// arrives yet, so the list never says so (69G).
test("an inquiry says its room, dates and guests, and not an arrival", async () => {
  const { page, server } = await opened("ota-messages")
  server.rows = [["1", "Ana"], ["3", "Carla", {
    provider: "AirBNB", platform: "Airbnb", inquiry: true, check_in: "2027-12-26", check_out: "2027-12-30", nights: 4,
    room_type: "Triple", adults: 2, children: 1, infants: 0,
  }]]
  await page.evaluate(() => window.ring("/ota-messages?thread=t3"))
  await page.getByText("Inquiry, not booked yet · Triple · 26 to 30 Dec · 4 nights · 2 adults, 1 child").waitFor()
  const inList = page.getByRole("button", { name: /^Carla/ })
  assert.match(await inList.innerText(), /^Carla[^]*Inquiry, not booked yet/)
  assert.match(await inList.innerText(), /Triple · 26\sto\s30\sDec/)
  assert.doesNotMatch(await inList.innerText(), /Arrives/)
})

/** The panel's own stylesheet, as its build makes it. */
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

// A last message of more than 45 characters widened the page to 843 px on a
// phone, and the nights and guests of the inquiry were left off the screen (69J).
test("a long message is cut in its row and never widens the page", async () => {
  const css = await panelCss()
  const link = `https://example.com/${"a".repeat(60)}`
  const name = "María de los Ángeles Etcheverry Rodríguez"
  const words = "We would like to know if the room has a view and at what time breakfast is served. ".repeat(3)
  const inquiry = {
    guest_name: name, provider: "AirBNB", platform: "Airbnb", inquiry: true, check_in: "2027-12-26",
    check_out: "2027-12-30", nights: 4, room_type: "Triple", adults: 2, children: 1, infants: 0,
  }
  await Promise.all([360, 390, 768, 1024, 1280].map(async (width) => {
    const { page } = await opened("ota-messages", {
      css, width, more: ` ${link}`,
      rows: [["1", "Ana", { ...inquiry, preview: words }], ["2", "Bruno", { ...inquiry, preview: link }]],
    })
    const seen = await page.evaluate(({ name, words, link }) => {
      const p = (text, last) => [...document.querySelectorAll("p")].filter((e) => e.textContent.includes(text)).at(last ? -1 : 0)
      const box = (e) => {
        const text = document.createRange()
        text.selectNodeContents(e)
        return { cut: e.scrollWidth > e.clientWidth, right: Math.ceil(text.getBoundingClientRect().right) }
      }
      return {
        page: document.documentElement.scrollWidth,
        rows: [words.trim(), link].map((text) => p(text)).map((e) => ({
          ...box(e), dots: getComputedStyle(e).textOverflow, edge: Math.ceil(e.getBoundingClientRect().right),
        })),
        header: [p(name, true), p("2\u00a0adults,\u00a01\u00a0child", true)].map(box),
        message: box(p("I am Ana")),
      }
    }, { name, words, link })
    assert.equal(seen.page, width, `the page is as wide as the window at ${width}`)
    assert.ok(seen.rows[0].cut, `the long message does not fit in its row at ${width}`)
    for (const row of seen.rows) {
      assert.ok(row.dots === "ellipsis" && row.edge <= width, `the row cuts its message at ${width}`)
    }
    for (const line of [...seen.header, seen.message]) {
      assert.ok(!line.cut && line.right <= width, `the name, the stay and the message are whole at ${width}`)
    }
  }))
})
