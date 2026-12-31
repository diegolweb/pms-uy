import { sleepsParty, type RoomCapacity } from "./occupancy"
import { canSell, type RoomSales } from "./roomsToSell"

/** The room type New booking shows for the selected dates (#549).
 *
 * `roomTypes` must already be cheapest-first (then name). A type picked by
 * hand is never changed. Else it is the first that can be sold for the dates
 * and sleeps the party, whatever other dates left on screen: the dialog opens on
 * tonight, and a night with no doubles must not leave the triple, at its full
 * price, on dates that have them. With nothing to sell, or no answer about what
 * is left (`sales` empty), the one on screen stays, so the form still has a value.
 */
export function pickRoomType(
  roomTypes: (RoomCapacity & { name: string })[],
  sales: RoomSales,
  party: { adults: number; children: number; extra?: number },
  current: string,
  byHand = false,
): string {
  if (byHand) return current
  // smallest first, as the price counts a smaller room left (kamra.pricing.full_occupancy); then the server's order
  const size = (rt: RoomCapacity) => Number(rt.max_total_occupants || rt.adults_capacity) || 0
  const fitting = roomTypes.filter((rt) => sleepsParty(rt, party)).sort((a, b) => size(a) - size(b))
  return (
    fitting.find((rt) => canSell(sales[rt.name]))?.name ||
    current ||
    (fitting[0] ?? roomTypes[0])?.name ||
    ""
  )
}
