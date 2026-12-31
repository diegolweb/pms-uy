#!/usr/bin/env node
/** Pure regression checks for the booking dialog's default room type (#549). */
import assert from "node:assert/strict"
import { fileURLToPath } from "node:url"
import { build } from "esbuild"

const out = await build({
  entryPoints: [fileURLToPath(new URL("../src/lib/bookingDefaults.ts", import.meta.url))],
  bundle: true, write: false, format: "esm", logLevel: "silent",
})
const { pickRoomType } = await import(`data:text/javascript,${encodeURIComponent(out.outputFiles[0].text)}`)

const types = [{ name: "cheap" }, { name: "mid" }, { name: "dear" }]
const pick = (types, free) => pickRoomType(
  types,
  Object.fromEntries(Object.entries(free).map(([name, n]) => [name, { free: n, without_room: false }])),
  { adults: 2, children: 0 },
  "",
)

assert.equal(pick([], {}), "", "empty catalog")
assert.equal(pick(types, { cheap: 0, mid: 2, dear: 1 }), "mid", "skip empty cheapest; take first with rooms")
assert.equal(pick(types, { cheap: 0, mid: 0, dear: 0 }), "cheap", "fall back to cheapest when none have rooms")
assert.equal(pick(types, { cheap: 3, mid: 1, dear: 1 }), "cheap", "keep cheapest when it has rooms")
assert.equal(pick([{ name: "only" }], {}), "only", "missing count treated as zero: fall back to first")

console.log("booking-defaults-check: ok")
