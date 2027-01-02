/*  A panel over the screen keeps the page under it still. Several can be open at once, one over another:
    the page scrolls again when the last one closes, not the first. */

let panels = 0

/** Hold the page; what it gives back lets go of it. */
export function holdPage(): () => void {
  panels++
  document.body.style.overflow = "hidden"
  let held = true
  return () => {
    if (!held) return
    held = false
    if (!--panels) document.body.style.overflow = ""
  }
}

/** A panel is open over the screen. */
export const pageHeld = () => panels > 0
