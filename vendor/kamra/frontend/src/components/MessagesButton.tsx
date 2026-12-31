/** Beside the bell: the Message Center, with how many conversations wait for an
 *  answer. The sidebar only lists the app one is in, and on a phone it is closed. */
import { MessagesSquare } from "lucide-react"
import { Link } from "react-router-dom"

import { useT } from "../lib/i18n"
import { MESSAGES_PATH } from "../lib/unansweredMessages"

/** «Message Center, 5 unanswered»; only its name while the number is not known. */
export function useMessagesLabel(unanswered: number | null): string {
  const { t } = useT()
  return unanswered === null ? t("Message Center") : t("Message Center, {n} unanswered", { n: unanswered })
}

export default function MessagesButton({ unanswered }: { unanswered: number | null }) {
  const label = useMessagesLabel(unanswered)
  return (
    <Link
      to={MESSAGES_PATH}
      aria-label={label}
      title={label}
      className="relative rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
    >
      <MessagesSquare className="size-4" aria-hidden />
      {!!unanswered && (
        <span className="absolute -end-1 -top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-600 px-1 text-[10px] font-semibold leading-none text-white">
          {unanswered > 99 ? "99+" : unanswered}
        </span>
      )}
    </Link>
  )
}
