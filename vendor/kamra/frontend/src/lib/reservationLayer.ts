import { useCallback, useLayoutEffect, useRef, type ContextType } from "react"
import { UNSAFE_LocationContext, useLocation, useNavigate, useNavigationType } from "react-router-dom"
import { usePathShown } from "./apps"
import { PUBLIC_PREFIXES } from "./publicPages"

/*  A booking opens over the screen the desk is on. Every link to one goes to /reservations?open=<name> (lib/routing);
    followed from another screen of the desk, that screen stays under it, mounted and as it was (its tab, its filters,
    what is half written), and the booking's panel goes over it (components/ReservationLayer). The address is the
    booking's: a reload or a new tab opens it in Reservations, and the browser's Back closes it. */

type Shown = ContextType<typeof UNSAFE_LocationContext>
/** `idx`: the place of the screen in the browser's history (react-router keeps it there). */
type Under = { shown: Shown; idx: number }

const LIST = "/reservations"
const place = () => Number((window.history.state as { idx?: number } | null)?.idx ?? 0)
const isPublic = (path: string) => PUBLIC_PREFIXES.some((p) => path === p || path.startsWith(p + "/"))

export interface OpenReservation {
  name: string
  close: () => void
}

/** The location the routes paint, and the booking open over it, if any. */
export function useReservationLayer(): { shown: Shown; open: OpenReservation | null } {
  const location = useLocation()
  const navigationType = useNavigationType()
  const navigate = useNavigate()
  const listShown = usePathShown()(LIST)

  // what each booking was opened over, by its entry in the history: Back and Forward find it again. Only in memory:
  // after a reload there is no screen to keep, and it opens in Reservations
  const under = useRef(new Map<string, Under>())
  const last = useRef<Under | null>(null)

  const name = location.pathname === LIST ? new URLSearchParams(location.search).get("open") : null
  let over = name && listShown ? under.current.get(location.key) : undefined
  if (name && listShown && !over && navigationType !== "POP" && last.current) {
    const path = last.current.shown.location.pathname
    if (path !== LIST && !isPublic(path)) {
      over = last.current // from another booking's panel too: the same screen is still under it
      under.current.set(location.key, over)
    }
  }
  const shown = over?.shown ?? { location, navigationType }

  const closing = useRef(false)
  useLayoutEffect(() => {
    closing.current = false
    if (!over) last.current = { shown: { location, navigationType }, idx: place() }
    else last.current = over
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location, navigationType])

  const key = location.key
  const close = useCallback(() => {
    if (closing.current || !over) return
    closing.current = true
    // a link inside the panel closes it and goes somewhere else in the same press: by then the address is another
    setTimeout(() => {
      if ((window.history.state as { key?: string } | null)?.key !== key) return
      const back = place() - over.idx
      const { location: to } = over.shown
      if (back > 0) navigate(-back)
      else navigate(to, { replace: true, state: to.state })
    })
  }, [key, over, navigate])

  return { shown, open: over && name ? { name, close } : null }
}
