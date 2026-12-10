import { t } from "./i18n"

/** What a cancellation or a no-show costs, in the reader's words, from the
 *  server's basis ("First Night", "Full Stay", "50% of stay"). */
export function feeText(basis: string): string {
  const pct = /^([\d.]+)% of stay$/.exec(basis)?.[1]
  if (basis === "Full Stay" || pct === "100") return t("the full stay")
  if (basis === "First Night") return t("the first night")
  return pct ? t("{pct}% of the stay", { pct }) : t(basis)
}

/** The same inside a sentence that already has its article in English. */
export const bareFeeText = (basis: string) => feeText(basis).replace(/^the /, "")
