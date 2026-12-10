/*  After checking a group in at once: the guests whose stay now carries tax only
    because the photo of their ID is missing (kamra.api.group_check_in), so the
    desk asks for it then and not at check-out. */

import { t } from "./i18n"

export const photoMissingNotice = (names?: string[]) =>
  names?.length
    ? t("The photo of the ID is missing for {names}: without it their stay adds tax. Upload it and it is not charged.", {
        names: names.join(", "),
      })
    : ""
