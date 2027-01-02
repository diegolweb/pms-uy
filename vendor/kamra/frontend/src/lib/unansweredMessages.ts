import { useCallback, useEffect, useRef, useState } from "react"
import { call } from "./api"
import { onChangedHere, subscribeRealtime } from "./realtime"

/*  How many conversations wait for the hotel's answer: the «Unanswered (n)» of the
    Message Center over every channel, for the menu and the top bar of any screen.
    The server says when it may have changed (kamra/realtime.py messages_changed);
    once a minute it is asked anyway, with the tab in sight. */

export const MESSAGES_PATH = "/messages"
const EVERY_MS = 60_000

const listeners = new Set<() => void>()

/** A guest wrote, or somebody answered: on any screen, computer or phone. Or the booking open over the conversations
 *  changed: they say its dates and its guest. */
export function onMessagesChanged(listener: () => void): () => void {
  listeners.add(listener)
  const stop = onChangedHere(listener)
  return () => {
    listeners.delete(listener)
    stop()
  }
}

let ask = () => {}
/** The Message Center read its lists: the number is read too, so that both say the same. */
export const refreshUnanswered = () => ask()

/** null while it is not known (not asked yet, or the server did not answer): never a false 0. */
export function useUnansweredMessages(property: string, may: boolean): number | null {
  const [known, setKnown] = useState<{ property: string; count: number } | null>(null)
  const request = useRef(0)

  const load = useCallback(() => {
    const asked = ++request.current // an answer overtaken by a later question is dropped
    const say = (count?: number) => {
      if (asked !== request.current) return
      setKnown((k) =>
        typeof count !== "number" ? null : k?.property === property && k.count === count ? k : { property, count },
      )
    }
    call<{ count: number } | null>("kamra.message_center.unanswered", { property })
      .then((d) => say(d?.count))
      .catch(() => say())
  }, [property])

  useEffect(() => {
    if (!property || !may) return
    load()
    ask = load
    const inSight = () => document.visibilityState === "visible" && load()
    const stop = subscribeRealtime(
      () => {
        load()
        listeners.forEach((listener) => listener())
      },
      { event: "kamra_messages", filter: (e) => e.property === property, fallbackMs: 0 },
    )
    const timer = setInterval(inSight, EVERY_MS)
    document.addEventListener("visibilitychange", inSight)
    return () => {
      ask = () => {}
      request.current++
      stop()
      clearInterval(timer)
      document.removeEventListener("visibilitychange", inSight)
    }
  }, [property, may, load])

  return may && known?.property === property ? known.count : null
}
