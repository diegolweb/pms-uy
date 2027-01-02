// A reply goes to the guest on the screen, never to another one. With the inbox
// open on Ana, the bell's link to Bruno changed the address and nothing else, and
// "your room is 105" reached Ana; and what was written for one guest on WhatsApp
// stayed in the box when the next one was opened (HR-450). The same goes for the
// pictures, that take longer to go out (98B). Since 99A every channel is on one
// screen: the real MessageCenter runs in headless Chromium against a stubbed
// server, entered by the addresses the bell still says:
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
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import MessageCenter from "./screens/MessageCenter"
import { initLang } from "./lib/dir"

// what the bell does: navigate() with the inbox already mounted
function Bell() {
  window.ring = useNavigate()
  const { pathname, search } = useLocation()
  window.address = pathname + search
  return null
}

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={[location.hash.slice(1)]}>
    <AuthProvider>
      <Bell />
      <Routes>
        <Route path="/messages" element={<MessageCenter />} />
        <Route path="/ota-messages" element={<MessageCenter />} />
        <Route path="/whatsapp" element={<MessageCenter />} />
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
    asked: (body) => body.thread,
    threads: "kamra.channel_messages.threads",
    thread: "kamra.channel_messages.thread",
    reply: "kamra.channel_messages.reply",
    image: "kamra.channel_messages.reply_image",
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
    asked: (body) => body.number,
    threads: "kamra.whatsapp.threads",
    thread: "kamra.whatsapp.thread",
    reply: "kamra.whatsapp.reply",
    image: "kamra.whatsapp.reply_image",
    list: (rows) => rows.map(([id, name, more]) => ({
      number: `+59890000${id}`, guest_name: name, reservation: null, last_message: "…", last_direction: "Inbound",
      last_status: "Received", last_at: AT, ...more,
    })),
    react: "kamra.whatsapp.react",
    read: (name, _more, said) => ({
      session_open: true,
      messages: [{
        name, direction: "Inbound", message_type: "Text", template_name: null, content: `I am ${name}`,
        status: "Received", error: null, creation: AT, reservation: null, ...said,
      }],
    }),
  },
}

// Meta's form of a number, or the one with the plus: the server takes both
const digits = (id) => id.replace("+", "")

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
 *  messages do not come, `server.refuse` what the channel says to whatever is
 *  sent, `server.sent` what went out, `server.images` the
 *  pictures (each waits for `server.releaseImage()` with `holdImages`). With `css` it is painted
 *  as in the panel, `width` px wide; `more` follows Ana's "I am Ana". `other` is the
 *  list of the channel that is not `screen` (none: the server says null); `said`, what else
 *  the server tells of a WhatsApp message; `touch`, a phone;
 *  `server.calls`, every method asked. */
async function opened(screen, { rows = guests.slice(0, 2), other = null, at = `/${screen}`, more = "", css = "", width = 1280, said = null, touch = false } = {}) {
  const server = {
    rows, sent: [], hold: null, release: null, fail: null, refuse: null, images: [], holdImages: false, releaseImage: null, calls: [],
    said, reactions: [],
  }
  const context = await browser.newContext({ locale: "en-GB", viewport: { width, height: 800 }, hasTouch: touch })
  contexts.push(context)
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
    // only there over https, as the panel is served
    crypto.randomUUID ??= () => "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (c) =>
      (Number(c) ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (Number(c) / 4)))).toString(16))
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.clock.install() // goes on as ever, and can be put forward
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
    const method = url.pathname.replace("/api/method/", "")
    const named = Object.keys(INBOXES).find((s) => Object.values(INBOXES[s]).includes(method)) ?? screen
    const inbox = INBOXES[named]
    server.calls.push(method)
    if (server.refuse && [inbox.reply, inbox.image, inbox.react].includes(method)) {
      return route.fulfill({
        status: 502, contentType: "application/json",
        body: JSON.stringify({ exc_type: "AssistantChannelError", _server_messages: JSON.stringify([JSON.stringify({ message: server.refuse })]) }),
      })
    }
    switch (method) {
      case "kamra.api.whoami":
        return reply({
          user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"],
          can: { "Channel Message Thread": ["reply_messages"], "WhatsApp Message": ["reply_messages"] },
        })
      case inbox.threads: {
        const list = named === screen ? server.rows : other
        return reply(list && inbox.list(list))
      }
      case inbox.thread: {
        const [id, name] = guests.find(([g]) => digits(inbox.key(g)) === digits(inbox.asked(body())))
        if (server.fail === id) return route.fulfill({ status: 502, contentType: "application/json", body: "{}" })
        if (server.hold === id) await new Promise((done) => (server.release = done))
        return reply(inbox.read(name, more, server.said))
      }
      case "kamra.whatsapp.react": {
        const { number, message, emoji } = body()
        server.reactions.push([number, message, emoji])
        server.said = { ...server.said, reactions: emoji ? [{ by: "property", emoji }] : [] }
        return reply({ sent: true })
      }
      case inbox.reply:
        server.sent.push([inbox.asked(body()), body().text])
        return reply({ id: "sent", sender: "property", text: body().text, at: AT, attachments: [] })
      case inbox.image: {
        const { data, client_id, caption } = body()
        server.images.push({ to: inbox.asked(body()), data: data.slice(0, 23), client_id, caption })
        if (server.holdImages) await new Promise((done) => (server.releaseImage = done))
        return reply({ sent: true, id: `image-${server.images.length}` })
      }
      default:
        return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/#${at}`)
  await page.getByText("I am Ana").waitFor()
  const box = page.getByPlaceholder("Write your reply…")
  return {
    page, server, box,
    ring: (id) => page.evaluate((to) => window.ring(to), INBOXES[screen].link(id)),
    send: () => page.getByRole("button", { name: "Send", exact: true }).click(),
    // Ctrl+V with a picture copied and the focus on the page
    paste: () => page.evaluate(async () => {
      const canvas = Object.assign(document.createElement("canvas"), { width: 40, height: 30 })
      canvas.getContext("2d").fillRect(0, 0, 20, 30)
      const png = await new Promise((done) => canvas.toBlob(done, "image/png"))
      const clipboardData = new DataTransfer()
      clipboardData.items.add(new File([png], "map.png", { type: "image/png" }))
      document.body.dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }))
    }),
    to: INBOXES[screen].key,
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

    test("a pasted image goes to its guest only, and once", async () => {
      const { page, server, box, ring, send, paste, to } = await opened(screen)
      const tray = page.getByRole("button", { name: "Remove the image" })
      await paste()
      await tray.waitFor()
      await ring("2")
      await page.getByText("I am Bruno").waitFor()
      assert.equal(await tray.count(), 0, "Ana's image is not in Bruno's tray")
      await box.fill("Hello Bruno")
      await send()
      await page.waitForFunction((el) => el.value === "", await box.elementHandle())
      assert.deepEqual([server.sent, server.images], [[[to("2"), "Hello Bruno"]], []])

      await page.getByRole("button", { name: /^Ana/ }).click()
      await page.getByText("I am Ana").waitFor()
      assert.equal(await tray.count(), 1, "and it is still there in hers")
      await paste()
      await page.waitForFunction(() => document.querySelectorAll('li img[src^="data:image/jpeg"]').length === 2)
      await box.fill("The way here")
      server.holdImages = true
      await page.getByRole("button", { name: "Send", exact: true }).evaluate((b) => { b.click(); b.click() })
      // Bruno opens with the first one still on its way: the second and the text are Ana's too
      for (const n of [1, 2]) {
        for (let i = 0; !server.releaseImage && i < 100; i++) await page.waitForTimeout(20)
        assert.equal(server.images.length, n)
        if (n === 1) {
          await ring("2")
          await page.getByText("I am Bruno").waitFor()
        }
        const release = server.releaseImage
        server.releaseImage = null
        release()
      }
      await page.waitForTimeout(300)
      const caption = screen === "whatsapp"
      assert.deepEqual(server.images.map((i) => [i.to, i.data, i.caption || ""]), [
        [to("1"), "data:image/jpeg;base64,", caption ? "The way here" : ""],
        [to("1"), "data:image/jpeg;base64,", ""],
      ])
      assert.equal(new Set(server.images.map((i) => i.client_id)).size, 2, "each one with its number")
      assert.deepEqual(server.sent.slice(1), caption ? [] : [[to("1"), "The way here"]])
      assert.equal(await tray.count(), 0)
      await page.getByRole("button", { name: /^Ana/ }).click()
      await page.getByText("I am Ana").waitFor()
      assert.equal(await tray.count(), 0, "nothing is left in Ana's tray")
      assert.equal(await box.inputValue(), "")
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

// 99A: one list for every channel, and nothing of one conversation reaches another's channel
test("Ana on WhatsApp and Bruno on Airbnb: nothing written, chosen or on its way changes guest", async () => {
  const airbnb = { provider: "AirBNB", platform: "Airbnb" }
  const { page, server, box, send, paste } = await opened("whatsapp", {
    rows: [["1", "Ana", { unanswered: true }]], other: [["2", "Bruno", airbnb]], at: "/whatsapp?number=598900001",
  })
  const tray = page.getByRole("button", { name: "Remove the image" })
  const show = async (name) => {
    await page.getByRole("button", { name: new RegExp(`^${name}`) }).click()
    await page.getByText(`I am ${name}`).waitFor()
  }
  const reads = () => server.calls.filter((m) => m === "kamra.channel_messages.thread").length
  assert.equal(await page.evaluate(() => window.address), "/messages?number=598900001", "the old address, moved")
  assert.equal(reads(), 0)
  await box.fill("Ana, half written")
  await paste()
  await tray.waitFor()

  await show("Bruno")
  assert.deepEqual([await box.inputValue(), await tray.count()], ["", 0])
  await box.fill("Hello Bruno")
  await send()
  await page.waitForFunction((el) => el.value === "", await box.elementHandle())
  assert.deepEqual([server.sent, server.images], [[["t2", "Hello Bruno"]], []])
  assert.ok(server.calls.includes("kamra.channel_messages.reply") && !server.calls.includes("kamra.whatsapp.reply"))

  await show("Ana")
  assert.deepEqual([await box.inputValue(), await tray.count()], ["Ana, half written", 1])
  // nor is Bruno's conversation read while hers is the open one, not even after answering him
  const before = reads()
  await page.clock.fastForward(125_000)
  await page.waitForTimeout(200)
  assert.equal(reads(), before)

  await paste()
  await page.waitForFunction(() => document.querySelectorAll('li img[src^="data:image/jpeg"]').length === 2)
  server.holdImages = true
  await send()
  for (const n of [1, 2]) {
    for (let i = 0; !server.releaseImage && i < 100; i++) await page.waitForTimeout(20)
    assert.equal(server.images.length, n)
    if (n === 1) {
      await show("Bruno")
      await box.fill("Bruno, one moment")
    }
    const release = server.releaseImage
    server.releaseImage = null
    release()
  }
  await page.waitForTimeout(300)
  assert.deepEqual(server.images.map((i) => [i.to, i.caption]), [["+598900001", "Ana, half written"], ["+598900001", ""]])
  assert.equal(server.calls.filter((m) => m === "kamra.whatsapp.reply_image").length, 2)
  assert.ok(!server.calls.includes("kamra.channel_messages.reply_image"))
  assert.equal(server.sent.length, 1)
  assert.equal(await box.inputValue(), "Bruno, one moment")

  // Meta refuses Ana's text and then a picture with it: said once, by the picture, and the text is still there
  await show("Ana")
  server.refuse = "Meta does not deliver to this number"
  await box.fill("Ana, are you there?")
  await send()
  const refusal = page.getByText(server.refuse)
  await refusal.waitFor()
  await paste()
  await tray.waitFor()
  await send()
  await page.getByRole("button", { name: "Retry" }).waitFor()
  assert.equal(await refusal.count(), 1)
  assert.equal(await page.getByRole("alert").filter({ hasText: server.refuse }).count(), 1)
  assert.deepEqual([await box.inputValue(), await tray.count()], ["Ana, are you there?", 1])
})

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

// A reaction came in as a message that said "reaction", and there was no way to send one (113E).
test("a reaction is put, changed and taken away on its message, as on WhatsApp, and comes back if it is refused", async () => {
  const css = await panelCss()
  await Promise.all([1440, 390].map(async (width) => {
    const touch = width === 390
    const { page, server } = await opened("whatsapp", {
      css, width, touch, said: { reactable: true, reactions: [{ by: "guest", emoji: "🙌" }] },
    })
    const bubble = page.locator("[class*='group/bubble']")
    const picker = page.getByRole("dialog", { name: "React to this message" })
    const open = async () => {
      if (!touch) {
        await bubble.hover()
        return bubble.getByRole("button", { name: "React to this message" }).click()
      }
      const box = await bubble.boundingBox()
      const cdp = await page.context().newCDPSession(page)
      await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: box.x + 30, y: box.y + 12 }] })
      await picker.waitFor()
      await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] })
    }
    const pick = async (emoji) => {
      await open()
      await picker.getByRole("button", { name: emoji, exact: true }).first().click()
      assert.equal(await picker.count(), 0)
    }
    const ours = (emoji) => bubble.getByRole("button", { name: `The hotel reacted with ${emoji}. Remove the reaction` })
    await bubble.getByRole("button", { name: "Ana reacted with 🙌" }).waitFor()
    server.said.reactions = []
    await pick("👍")
    await ours("👍").waitFor()
    await open()
    const box = await picker.boundingBox()
    assert.ok(box.x >= 0 && box.x + box.width <= width && box.y >= 0 && box.y + box.height <= 800, `inside the window at ${width}`)
    await page.getByRole("button", { name: "More emojis" }).click()
    await picker.getByRole("button", { name: "🧉", exact: true }).click()
    await ours("🧉").waitFor()
    await page.waitForTimeout(200)

    server.refuse = "WhatsApp says no"
    await pick("😢")
    await page.getByText("WhatsApp says no").waitFor()
    await ours("🧉").waitFor()
    assert.equal(await ours("😢").count(), 0, "the one it had is back")
    server.refuse = null

    // a press on our own takes it away; a finger is told whose it is first
    await (touch ? ours("🧉").tap() : ours("🧉").click())
    if (touch) await page.getByRole("tooltip").getByRole("button", { name: "Remove the reaction" }).click()
    await page.waitForTimeout(200)
    assert.equal(await ours("🧉").count(), 0)
    assert.deepEqual(server.reactions.map(([to, , emoji]) => [to, emoji]), ["👍", "🧉", ""].map((e) => ["+598900001", e]))
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width)

    server.said = { reactable: false, edited_at: AT, before: ["I was Ana"] } // where WhatsApp takes none, none is offered
    await page.clock.fastForward(11_000)
    await page.getByRole("button", { name: /^Edited/ }).waitFor()
    assert.equal(await page.getByRole("button", { name: "React to this message" }).count(), 0)
    await page.getByRole("button", { name: /^Edited/ }).click()
    await page.getByRole("tooltip").getByText("I was Ana").waitFor()
  }))
})
