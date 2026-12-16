import { getLang } from "./dir"
import { listDate, listDay, listStamp } from "./localDates"

/** Server dates as a screen shows them, in the language it is being read in. Only for what is painted: what sorts,
 *  filters, exports or goes to the server keeps the server's own date. */
const text = (value: unknown) => (value == null ? "" : String(value))

/** "16/12/2026" */
export const shownDate = (value: unknown) => listDate(text(value), getLang())
/** "16/12/2026 10:22" */
export const shownStamp = (value: unknown) => listStamp(text(value), getLang())
/** "16/12" */
export const shownDay = (value: unknown) => listDay(text(value), getLang())
