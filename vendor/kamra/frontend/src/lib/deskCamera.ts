/*  Is this the front desk's computer, with a camera to photograph an ID?

    A computer (a mouse or trackpad as its main pointer) ignores the file
    input's `capture` attribute and only opens the file picker, so there the
    desk gets "Take photo" with the webcam next to "Upload". A tablet or a
    phone (a finger as its main pointer) keeps its own camera app, which
    focuses better and takes sharper pictures than the browser can.

    "Take photo" is hidden only when the browser answers that there is no
    camera at all. If it cannot tell, the button stays: the camera dialog
    says plainly what went wrong and offers to upload a file instead. */

import { useEffect, useState } from "react"

/** A mouse or trackpad, and a browser that can open a camera on this page. */
export function deskPointer(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false
  return window.matchMedia("(pointer: fine)").matches && !!navigator.mediaDevices?.getUserMedia
}

export function useDeskCamera(): boolean {
  const [desk, setDesk] = useState(deskPointer)

  useEffect(() => {
    if (!deskPointer()) {
      setDesk(false)
      return
    }
    setDesk(true)
    let live = true
    // Before any permission the browser still lists one entry per kind of
    // device it has (with no label), so an empty list really means none.
    navigator.mediaDevices.enumerateDevices?.()
      .then((list) => {
        if (live && !list.some((d) => d.kind === "videoinput")) setDesk(false)
      })
      .catch(() => {})
    return () => { live = false }
  }, [])

  return desk
}
