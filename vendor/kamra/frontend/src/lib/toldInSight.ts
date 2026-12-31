import { useEffect, useRef } from "react"
import { CHARGED_BEFORE, OTHER_PAID_BEFORE, PAID_BEFORE, REFUNDED_BEFORE } from "./api"

const TOLD = [CHARGED_BEFORE, REFUNDED_BEFORE, PAID_BEFORE, OTHER_PAID_BEFORE]

/** The box of a screen's notice: when it says that what was asked had been done before the connection dropped, the
 *  screen goes to it, or whoever does not see it asks for the same money again. Any other notice moves nothing. */
export function useToldInSight(said: string | null) {
  const box = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!said || !TOLD.includes(said)) return
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches
    box.current?.scrollIntoView({ block: "nearest", behavior: still ? "auto" : "smooth" })
  }, [said])
  return box
}
