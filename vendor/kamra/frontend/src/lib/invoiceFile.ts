import { useEffect, useState } from "react"
import { flushSync } from "react-dom"

/** A browser names a printed or saved PDF after the page title, so the bill
 *  is printed under "<customer> - <DD-MM-YYYY>" (e.g. "Rajesh Kumar -
 *  27-11-2026.pdf") instead of the app's own title. */

/** Characters Windows and macOS refuse in a file name. */
const UNSAFE = /[\\/:*?"<>|]+/g

export function invoiceFileName(customer: string | null | undefined, isoDate: string | null | undefined) {
  const who = (customer ?? "").replace(UNSAFE, " ").replace(/\s+/g, " ").trim() || "Invoice"
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate ?? "")
  return m ? `${who} - ${m[3]}-${m[2]}-${m[1]}` : who
}

/** Print the page under `title`, then put the page title back. */
export function printAs(title: string) {
  const before = document.title
  const restore = () => {
    document.title = before
    window.removeEventListener("afterprint", restore)
  }
  window.addEventListener("afterprint", restore)
  document.title = title
  window.print()
}

/** True while the page is being printed or saved as a PDF, however it was asked
 *  for (a button, Ctrl+P). The browser takes the page as it is when
 *  `beforeprint` returns, so the change is painted before that. */
export function usePrinting() {
  const [printing, setPrinting] = useState(false)
  useEffect(() => {
    const start = () => flushSync(() => setPrinting(true))
    const end = () => setPrinting(false)
    window.addEventListener("beforeprint", start)
    window.addEventListener("afterprint", end)
    return () => {
      window.removeEventListener("beforeprint", start)
      window.removeEventListener("afterprint", end)
    }
  }, [])
  return printing
}
