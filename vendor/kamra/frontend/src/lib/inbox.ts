import type { ReactNode } from "react"
import type { AssistantChannel } from "../components/AssistantDraft"
import type { ChatImages } from "../components/ChatImages"
import type { Reaction } from "../components/MessageReactions"

/* The one shape of the Message Center (screens/MessageCenter): each channel's hook
   (lib/otaInbox, lib/whatsappInbox) reads and sends its own way and gives this. */

export type Channel = AssistantChannel

export interface InboxRow {
  /** `${channel}:${key}`: the only identity on the screen, for drafts and pictures too */
  id: string
  channel: Channel
  /** the thread (platforms); the number's whatsappKey (WhatsApp) */
  key: string
  name: string
  /** what the channel buttons go by, and its name */
  provider: string
  platform: string
  /** the hotel's time, "2027-06-14 10:00:00": the same clock in every channel */
  lastAt: string | null
  unanswered: boolean
  reservation: string | null
  /** beside the channel, under the name */
  line: ReactNode
  /** what an inquiry asks for, on its own line */
  ask: string | null
  /** the last message */
  preview: ReactNode
  /** beside the channel, over the open conversation */
  header: string
}

export interface InboxBubble {
  id: string
  side: "guest" | "property" | "system"
  at: string | null
  /** it holds a picture: a narrower bubble, close around it */
  photo: boolean
  body: ReactNode
  /** «Sent», «Failed» (WhatsApp) */
  status?: string
  /** it never reached the guest: why, in the desk's words */
  failed?: string | null
  /** the platform still has its picture in hand */
  pending?: boolean
  /** not a message: a line that says something happened, with no bubble */
  quiet?: boolean
  /** on its lower edge (WhatsApp) */
  reactions?: Reaction[]
  /** the channel takes a reaction to it now */
  reactable?: boolean
  /** whoever wrote it changed it: the texts it had before, none where they are not known */
  edited?: { before: string[]; label: string }
}

export interface Inbox {
  /** null until the first list is here */
  rows: InboxRow[] | null
  listError: string | null
  /** the platforms' messages are not switched on in Channex */
  appMissing?: boolean
  isAdmin?: boolean
  /** of the open conversation, and never of another */
  bubbles: InboxBubble[]
  error: string | null
  /** WhatsApp's 24 hours; null where it is not known yet or there is no such thing */
  sessionOpen: boolean | null
  loadList: () => void
  loadOpen: () => void
  // every send takes the conversation it was pressed in: nothing asks for «the open one» after a wait
  reply: (key: string, text: string) => Promise<void>
  /** the pictures and `draft` with them; `sent`, once that text went out */
  sendImages: (key: string, chat: ChatImages, draft: string, sent: () => void) => Promise<void>
  noReply: (key: string) => Promise<void>
  /** the hotel's reaction to the message `id`, "" to take it away: on the screen at once, and back if it is refused */
  react?: (key: string, id: string, emoji: string) => Promise<void>
  /** the assistant's panel sent this one */
  assistantSent: (key: string, m: { message_id: string; text: string; at: string | null }) => void
}

export const inboxId = (channel: Channel, key: string) => `${channel}:${key}`

/** What was loaded or failed for one conversation: never shown under another's name. */
export const heldFor = <T extends { key: string }>(key: string | null, held: T | null) => (held && held.key === key ? held : null)
