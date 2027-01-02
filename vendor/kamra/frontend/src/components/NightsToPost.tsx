import { t as translate } from "../lib/i18n"

/** Why a month's occupancy counts fewer nights than were sold: a night counts once its charge is on the bill. Nothing
 * when they are the same. One wording for Revenue reports and Indicators. */
export function NightsToPost({ pending, total }: { pending?: number; total?: number }) {
  if (!pending) return null
  return (
    <p className="text-amber-700">
      {translate("Sold room nights the occupancy doesn't count yet: {pending} of {total}. Each night is posted when its day closes; if the guest arrived days later, the earlier ones are posted at check-out.", {
        pending: String(pending), total: String(total ?? 0),
      })}
    </p>
  )
}
