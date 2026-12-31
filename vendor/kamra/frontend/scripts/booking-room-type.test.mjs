// The room type New booking shows: it does not jump while it can still be sold
// for the dates, by the count its price goes by (HR lote 101, 106A). With the
// last double free every night on one stay and only by moving another booking on
// the next, Kamra left it for the triple without a word and the desk quoted 230.
//
//   node --test scripts/booking-room-type.test.mjs

import assert from "node:assert/strict"
import path from "node:path"
import { test } from "node:test"
import { build } from "esbuild"

const out = await build({
  entryPoints: [path.resolve(import.meta.dirname, "../src/lib/bookingDefaults.ts")],
  bundle: true, write: false, format: "esm", logLevel: "silent",
})
const { pickRoomType, biggerStandsIn } = await import(`data:text/javascript,${encodeURIComponent(out.outputFiles[0].text)}`)

const TYPES = [
  { name: "double", adults_capacity: 2, children_capacity: 1, max_total_occupants: 2, max_extra_beds: 0 },
  { name: "triple", adults_capacity: 3, children_capacity: 2, max_total_occupants: 3, max_extra_beds: 1 },
  { name: "flat", adults_capacity: 5, children_capacity: 4, max_total_occupants: 5, max_extra_beds: 0 },
]
const two = { adults: 2, children: 0 }
const three = { adults: 3, children: 0 }
const free = { free: 1, without_room: false, by_moving: false }
const moving = { free: 0, without_room: true, by_moving: true }
// what a guest taking the room now is answered for that same type (ready_now), and an overbooking allowance
const noRoom = { free: 0, without_room: true, by_moving: false }
const sold = { free: 0, without_room: false, by_moving: false }

test("the type on screen stays while it fits by moving another booking", () => {
  assert.equal(pickRoomType(TYPES, { double: moving, triple: free, flat: free }, two, "double"), "double")
  assert.equal(pickRoomType(TYPES, { double: moving, triple: free, flat: free }, two, ""), "double", "picked too")
})

test("it changes only when it cannot be sold", () => {
  assert.equal(pickRoomType(TYPES, { double: sold, triple: free, flat: free }, two, "double"), "triple")
  assert.equal(pickRoomType(TYPES, { double: sold, triple: sold, flat: sold }, two, "double"), "double", "nothing better")
  assert.equal(pickRoomType(TYPES, {}, two, "triple"), "triple", "no answer: nothing is claimed")
})

test("what other dates left on screen does not hold it", () => {
  // the dialog opens on tonight: with no doubles tonight it shows the triple, and the guest's dates have doubles
  const all = { double: free, triple: free, flat: free }
  const seen = [{ ...all, double: sold }, all, { ...all, double: sold }, { ...all, double: moving }]
    .reduce((shown, sales) => [...shown, pickRoomType(TYPES, sales, two, shown.at(-1))], [""])
  assert.deepEqual(seen.slice(1), ["triple", "double", "triple", "double"])
  // two double types: any of them, before the triple
  const twin = [{ ...TYPES[0], name: "twin" }, ...TYPES]
  assert.equal(pickRoomType(twin, { ...all, twin: sold }, two, "triple"), "double")
  assert.equal(pickRoomType([TYPES[1], TYPES[0]], all, two, ""), "double", "the triple first in the list: the smaller one, or two pay it whole")
  assert.equal(pickRoomType(TYPES, all, { adults: 3, children: 0 }, "triple"), "triple", "three do not fit it")
  assert.equal(pickRoomType(TYPES, { double: sold, triple: sold, flat: free }, two, "triple"), "flat")
  assert.equal(pickRoomType(TYPES, { ...all, double: noRoom }, two, "triple"), "triple", "walk-in")
})

test("a guest taking the room now needs one free now", () => {
  assert.equal(pickRoomType(TYPES, { double: noRoom, triple: free, flat: free }, two, "double"), "triple")
})

test("only a type that sleeps the party is picked", () => {
  const all = { double: free, triple: free, flat: free }
  assert.equal(pickRoomType(TYPES, all, { adults: 3, children: 0 }, ""), "triple")
  assert.equal(pickRoomType(TYPES, all, { adults: 2, children: 1 }, ""), "triple", "two and a child are three")
  assert.equal(pickRoomType(TYPES, { ...all, flat: sold }, { adults: 3, children: 0 }, "flat"), "triple")
  assert.equal(pickRoomType(TYPES, { ...all, double: sold }, { ...two, extra: 1 }, "double"), "triple", "with a bed added")
})

test("a type picked by hand is never changed", () => {
  assert.equal(pickRoomType(TYPES, { double: sold, triple: free, flat: free }, two, "double", true), "double")
  assert.equal(pickRoomType(TYPES, { double: free, triple: free, flat: free }, two, "triple", true), "triple")
})

// The hotel's own types, in the server's order: two doubles that sleep the same, the triple, the flat.
const HOTEL = [TYPES[0], { ...TYPES[0], name: "superior" }, TYPES[1], TYPES[2]]
const left = (own) => ({ double: sold, superior: sold, triple: free, flat: free, ...own })
/** The types shown as the form is told what is left, one answer after another. */
const shown = (...steps) =>
  steps.reduce((seen, [sales, party = two]) => [...seen, pickRoomType(HOTEL, sales, party, seen.at(-1))], [""]).slice(1)

test("what the desk goes through, one answer after another", () => {
  const superior = left({ superior: free }), both = left({ double: free, superior: free })
  assert.deepEqual(shown([left()], [superior]), ["triple", "superior"], "opened on a night with no double")
  assert.deepEqual(shown([superior], [left({ superior: moving })]), ["superior", "superior"], "fits by moving another booking")
  assert.deepEqual(shown([superior], [left()], [superior]), ["superior", "triple", "superior"], "none left, and back")
  assert.deepEqual(shown([superior], [both]), ["superior", "double"], "both left: the first in the list")
  assert.deepEqual(
    shown([both, three], [left(), three], [both]),
    ["triple", "triple", "double"],
    "three adults never get a double; two again, and other dates, they do",
  )
  assert.deepEqual(
    shown([left({ superior: noRoom })], [superior], [left({ superior: noRoom })]),
    ["triple", "superior", "triple"],
    "taking the room now: only one that can be given now",
  )
})

test("it is said that none is left only when the one shown sleeps more", () => {
  const superior = left({ superior: free })
  assert.equal(biggerStandsIn(HOTEL, superior, "double", "superior"), false, "a double for a double: nothing to say")
  assert.equal(biggerStandsIn(HOTEL, left(), "double", "triple"), true)
  assert.equal(biggerStandsIn(HOTEL, left({ double: moving }), "double", "triple"), false, "one can still be sold")
  assert.equal(biggerStandsIn(HOTEL, left(), "triple", "triple"), false, "three, who need it")
  assert.equal(biggerStandsIn(HOTEL, left(), "", "triple"), false, "picked by hand")
  assert.equal(biggerStandsIn(HOTEL, null, "double", "triple"), false, "not known yet")
  assert.equal(biggerStandsIn(HOTEL, left({ triple: sold }), "double", "triple"), false, "the hotel is full: it has none left either")
})
