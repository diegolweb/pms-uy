/*  What a stay's three figures leave out (kamra.api._stay_balances), in the same
    words wherever they are shown: who else pays part of it, what of it is for the
    rest of its group, and what the group of a guest in house still owes. */

import { useShownMoney } from "./ShownMoney"
import { useT } from "../lib/i18n"

export interface StayShares {
  covered?: number
  covered_by?: { reservation?: string; company?: string } | null
  for_others?: number
  group_owes?: number
}

const above0 = (n?: number) => Number(n ?? 0) > 0

export function GroupOwes({ amount, className }: { amount?: number; className?: string }) {
  const { t } = useT()
  const money = useShownMoney()
  return above0(amount) ? <span className={className}>{t("The group owes {amount}", { amount: money(amount ?? 0) })}</span> : null
}

/** What a company on credit takes of a stay, in a list: it is not the guest's to pay, nor paid. */
export function OnCredit({ m, className }: { m: StayShares; className?: string }) {
  const { t } = useT()
  const money = useShownMoney()
  return above0(m.covered) && m.covered_by?.company ? (
    <span className={className}>{t("On credit to {company}: {amount}", { company: m.covered_by.company, amount: money(m.covered ?? 0) })}</span>
  ) : null
}

export default function StayShareLines({ m }: { m: StayShares }) {
  const { t } = useT()
  const money = useShownMoney()
  return (
    <>
      {above0(m.covered) && m.covered_by && (
        <p className="mt-2 text-sm text-zinc-600">
          {m.covered_by.company
            ? t("On credit to {company}: {amount}", { company: m.covered_by.company, amount: money(m.covered ?? 0) })
            : t("Paid by the group's main booking {reservation}: {amount}", { reservation: m.covered_by.reservation ?? "", amount: money(m.covered ?? 0) })}
        </p>
      )}
      {above0(m.for_others) && (
        <p className="mt-2 text-sm text-zinc-600">{t("Includes {amount} for the rest of the group.", { amount: money(m.for_others ?? 0) })}</p>
      )}
      <GroupOwes amount={m.group_owes} className="mt-2 block text-sm font-medium text-amber-700" />
    </>
  )
}
