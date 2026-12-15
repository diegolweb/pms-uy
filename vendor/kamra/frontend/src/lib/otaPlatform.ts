/** The platform an OTA booking came from, as saved ("Booking.com", "Airbnb"), the
 *  same on the reservations list and the registration card; null when the booking
 *  is not an OTA one or has none saved (then its source, as always). */
export const otaPlatform = (source: unknown, channel: unknown): string | null =>
  source === "OTA" && channel ? String(channel) : null
