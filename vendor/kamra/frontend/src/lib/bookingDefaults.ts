import { sleepsParty, type RoomCapacity } from "./occupancy"
import { canSell, type RoomSales } from "./roomsToSell"

/** How many guests a type sleeps, as the price counts a smaller room left (kamra.pricing.full_occupancy). */
export const roomSize = (rt?: RoomCapacity) => Number(rt?.max_total_occupants || rt?.adults_capacity) || 0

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
  // smallest first, then the server's order
  const fitting = roomTypes.filter((rt) => sleepsParty(rt, party)).sort((a, b) => roomSize(a) - roomSize(b))
  return (
    fitting.find((rt) => canSell(sales[rt.name]))?.name ||
    current ||
    (fitting[0] ?? roomTypes[0])?.name ||
    ""
  )
}

/** Whether to say that the type Kamra puts first has none left and another stands
 * in for it: only for one that sleeps more. Between two that sleep the same there
 * is nothing to explain, and with few of each it would nearly always be there.
 * Nor for one with none left either: with the hotel full it stands in for nothing. */
export function biggerStandsIn(
  roomTypes: (RoomCapacity & { name: string })[],
  sales: RoomSales | null,
  preferred: string,
  current: string,
): boolean {
  const size = (name: string) => roomSize(roomTypes.find((rt) => rt.name === name))
  return !!sales?.[preferred] && !canSell(sales[preferred]) && canSell(sales[current]) && size(current) > size(preferred)
}
