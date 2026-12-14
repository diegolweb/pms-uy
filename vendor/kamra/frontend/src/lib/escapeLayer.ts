import { useEffect, useRef } from "react"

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
    changes, say) still swallows the key: nothing under it closes either. */
export function useEscapeLayer(onEscape: () => void) {
  const layer = useRef<() => void>(onEscape)
  useEffect(() => {
    layer.current = onEscape
  })
  useEffect(() => {
    const own: Layer = layer
    stack.push(own)
    if (stack.length === 1) window.addEventListener("keydown", onKey, true)
    return () => {
      const i = stack.lastIndexOf(own)
      if (i >= 0) stack.splice(i, 1)
      if (!stack.length) window.removeEventListener("keydown", onKey, true)
    }
  }, [])
}
