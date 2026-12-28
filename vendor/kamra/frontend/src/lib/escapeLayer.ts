import { useCallback, useEffect, useRef, type SyntheticEvent } from "react"

/*  Escape closes the dialog on top, and only that one. A dialog drawn over a
    Sheet (the booking) or over another dialog registers here while it is open:
    one listener on the window, in the capture phase, takes the key before the
    Sheet's own listener on the document can see it, and hands it to the layer
    opened last. */

type Layer = { current: () => void }

const stack: Layer[] = []

function onKey(e: KeyboardEvent) {
  if (e.key !== "Escape" || e.isComposing || !stack.length) return
  e.preventDefault()
  e.stopImmediatePropagation()
  stack[stack.length - 1].current()
}

/** While mounted, Escape calls `onEscape` (the latest one) instead of reaching
    what lies under this dialog. A dialog that must not close yet (unsaved
    changes, say) still swallows the key: nothing under it closes either.
    `active` is for a dialog that stays mounted while closed: it holds the
    key only while open. */
export function useEscapeLayer(onEscape: () => void, active = true) {
  const layer = useRef<() => void>(onEscape)
  useEffect(() => {
    layer.current = onEscape
  })
  useEffect(() => {
    if (!active) return
    const own: Layer = layer
    stack.push(own)
    if (stack.length === 1) window.addEventListener("keydown", onKey, true)
    return () => {
      const i = stack.lastIndexOf(own)
      if (i >= 0) stack.splice(i, 1)
      if (!stack.length) window.removeEventListener("keydown", onKey, true)
    }
  }, [active])
}

const CHOICE = 'button, [role="radio"], [role="checkbox"], [role="switch"], [role="option"]'

/** «Touched»: a mark for Escape, set by any change of a field, a press on a
    choice (a button, a radio…) or a stroke on a canvas (the signature) inside
    the element `touchProps` go on; a press in a dialog's header (its close
    button) or on what only shows (`data-only-shows`: a picture) does not count. Values are not compared: once set, it stays set. */
export function useTouched() {
  const touched = useRef(false)
  const onChangeCapture = useCallback(() => {
    touched.current = true
  }, [])
  const onClickCapture = useCallback((e: SyntheticEvent) => {
    const at = e.target instanceof Element ? e.target : null
    if (at?.closest(CHOICE) && !at.closest("header, [data-only-shows]")) touched.current = true
  }, [])
  const onPointerDownCapture = useCallback((e: SyntheticEvent) => {
    if (e.target instanceof Element && e.target.closest("canvas")) touched.current = true
  }, [])
  return { touched, touchProps: { onChangeCapture, onClickCapture, onPointerDownCapture } }
}
