import { useCallback, useState } from "react"

/** What is being written in an inbox, kept per conversation: the text belongs
 *  to the one it was written in, so opening another (the list, the bell, a
 *  link) never carries it along, and coming back finds it again. */
export function useReplyDrafts(conversation: string | null) {
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const setDraft = useCallback((text: string) => {
    if (conversation) setDrafts((d) => ({ ...d, [conversation]: text }))
  }, [conversation])
  /** The reply to `to` went out: its text goes, unless it was edited meanwhile. */
  const sent = useCallback((to: string, text: string) => {
    setDrafts((d) => (d[to] === text ? { ...d, [to]: "" } : d))
  }, [])
  return { draft: (conversation && drafts[conversation]) || "", setDraft, sent }
}
