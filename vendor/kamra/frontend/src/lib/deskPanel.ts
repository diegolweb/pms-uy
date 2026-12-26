/*  The desk menu a property actually uses (kamra.localization.desk_panel, on
    kamra.api.property_locale as `desk_panel`). Kamra's apps cover every kind
    of property; a country pack may list, by user profile, the pages its
    hotel uses. Applied in one place - visibleApps - so the sidebar, the
    switcher and /apps, search (Ctrl/Cmd+K), Reports and Home follow it; the
    shell's guard, Today and a few links read it here.

    It only ever REMOVES: a page shows when Kamra already gives it to this
    user (its app and its item gate) and the profile lists it. No list, an
    empty one or a failed load: Kamra as it ships. */

import type { AppDef, AppNavItem } from "./apps"
import { locale } from "./money"
import type { TodayLayout } from "./rooms"

export interface DeskPanelGroup {
  title: string
  paths: string[]
}

export interface DeskPanelProfile {
  id: string
  roles: string[]
  /** every Kamra role the user holds must be one of `roles` */
  only: boolean
  apps: { app: string; groups: DeskPanelGroup[] }[]
  /** route prefixes open by address that are not in the menu */
  also: string[]
  /** a fixed Today for this profile (no Customize); null = Today as ever */
  home: TodayLayout | null
}

export interface DeskPanel {
  profiles: DeskPanelProfile[]
  /** the folio's hand-posted charge types, the first preset; null = Kamra's */
  charge_types: string[] | null
}

const current = (panel?: DeskPanel | null): DeskPanel | null => {
  const p = panel === undefined ? locale().desk_panel : panel
  return p?.profiles?.length ? p : null
}

const under = (path: string, prefix: string) =>
  prefix === "/" ? path === "/" : path === prefix || path.startsWith(prefix.endsWith("/") ? prefix : prefix + "/")

const hrefPath = (href: string) => {
  try {
    return new URL(href, "http://desk.invalid").pathname
  } catch {
    return href
  }
}

/** Does this menu item stand for that listed path? */
const isItem = (item: AppNavItem, path: string) =>
  item.to ? item.to === path : !!item.href && under(hrefPath(item.href), path)

/** The roles Kamra's apps and their items name - the ones a profile's `only` weighs. */
const kamraRoles = (all: AppDef[]) =>
  new Set(all.flatMap((a) => [...a.roles, ...a.items.flatMap((i) => i.roles ?? [])]))

/** The profile this user gets: the first whose roles they hold (and, with
 *  `only`, holding no Kamra role outside it). Null: Kamra's menu, less what
 *  no profile lists. */
export function panelProfile(roles: string[], all: AppDef[], panel?: DeskPanel | null): DeskPanelProfile | null {
  const p = current(panel)
  if (!p) return null
  const known = kamraRoles(all)
  const mine = roles.filter((r) => known.has(r))
  return p.profiles.find((prof) =>
    prof.roles.some((r) => roles.includes(r)) &&
    (!prof.only || mine.every((r) => prof.roles.includes(r)))) ?? null
}

/** The pages a profile lists (or every profile, for a user none matches). */
function allowed(p: DeskPanel, prof: DeskPanelProfile | null) {
  const pool = prof ? [prof] : p.profiles
  return {
    paths: new Set(pool.flatMap((x) => x.apps.flatMap((a) => a.groups.flatMap((g) => g.paths)))),
    also: pool.flatMap((x) => x.also),
  }
}

/** The apps this user sees, shaped by the panel. `shown` = the apps Kamra
 *  gives them; `all` = every app (with the pack's pages); `visible` = Kamra's
 *  item gate (itemVisible) for this user. */
export function shapeApps(shown: AppDef[], all: AppDef[], roles: string[],
  visible: (item: AppNavItem) => boolean, panel?: DeskPanel | null): AppDef[] {
  const p = current(panel)
  if (!p) return shown
  const prof = panelProfile(roles, all, p)
  if (!prof) {
    const { paths, also } = allowed(p, null)
    const keep = (i: AppNavItem) =>
      [...paths].some((path) => isItem(i, path)) || (!!i.to && also.some((a) => under(i.to!, a)))
    return shown
      .map((a) => ({ ...a, items: a.items.filter(keep) }))
      .filter((a) => a.items.length)
  }
  const ids = new Set(shown.map((a) => a.id))
  // a listed path is the item of an app this user sees - its own app first
  const pick = (path: string, home: string) => {
    const pool = [...all.filter((a) => a.id === home), ...all.filter((a) => a.id !== home)]
    for (const app of pool) {
      if (!ids.has(app.id)) continue
      const item = app.items.find((i) => isItem(i, path))
      if (item && visible(item)) return item
    }
    return undefined
  }
  const out: AppDef[] = []
  for (const pa of prof.apps) {
    const base = all.find((a) => a.id === pa.app)
    if (!base) continue
    const items: AppNavItem[] = []
    for (const g of pa.groups) {
      for (const path of g.paths) {
        const item = pick(path, pa.app)
        if (item) items.push({ ...item, group: g.title || undefined })
      }
    }
    if (items.length) out.push({ ...base, items })
  }
  return out
}

/** Is this address a menu page this user's panel leaves out? Its owner is the
 *  menu item with the longest route that covers it ("/" only exact). A drill-in
 *  no menu item covers (a GRC, a cancelled list) always passes. */
export function pathHidden(pathname: string, roles: string[], all: AppDef[], panel?: DeskPanel | null): boolean {
  const p = current(panel)
  if (!p) return false
  const path = pathname.split(/[?#]/)[0] || "/"
  let owner: string | null = null
  for (const app of all) {
    for (const i of app.items) {
      if (i.to && under(path, i.to) && (!owner || i.to.length > owner.length)) owner = i.to
    }
  }
  if (!owner) return false
  const { paths, also } = allowed(p, panelProfile(roles, all, p))
  return !paths.has(owner) && !also.some((a) => under(path, a))
}

/** The addresses this user's panel leaves out, for the bell
 *  (kamra.notifications.bell): it neither shows nor rings a notification that
 *  would open on the "not in this property's menu" notice. Two lists of
 *  routes the server weighs as pathHidden does: the longest entry that covers
 *  an address decides, and a `hide` one leaves it out. `keep` holds only what
 *  can overrule a `hide`: the shown menu pages and the `also` prefixes under
 *  one. Null: no panel, or nothing of Kamra's menu left out. */
export function hiddenRoutes(roles: string[], all: AppDef[], panel?: DeskPanel | null):
  { hide: string[]; keep: string[] } | null {
  const p = current(panel)
  if (!p) return null
  // a menu item with a query or a fragment never owns an address (pathHidden)
  const tos = [...new Set(all.flatMap((a) => a.items.flatMap((i) => (i.to && !/[?#]/.test(i.to) ? [i.to] : []))))]
  const hide = tos.filter((to) => pathHidden(to, roles, all, p))
  if (!hide.length) return null
  const { also } = allowed(p, panelProfile(roles, all, p))
  const shown = [...tos.filter((to) => !hide.includes(to)), ...also]
  const keep = [...new Set(shown.filter((k) => hide.some((h) => k !== h && under(k, h))))]
  return { hide, keep }
}

/** The folio's hand-posted charge types: the panel's, in its order, among
 *  Kamra's (it only removes); else Kamra's. The first is the preset. */
export function chargeTypes(kamra: readonly string[], panel?: DeskPanel | null): string[] {
  const list = (panel === undefined ? locale().desk_panel : panel)?.charge_types
  const keep = (list ?? []).filter((c) => kamra.includes(c))
  return keep.length ? keep : [...kamra]
}

/** Of these charge types, the ones the property uses: all where its panel lists
 *  none, and possibly none (the phone app offers nothing then). */
export function chargesUsed(kamra: readonly string[], panel?: DeskPanel | null): string[] {
  const list = panel?.charge_types
  return list?.length ? kamra.filter((c) => list.includes(c)) : [...kamra]
}

/** This user's fixed Today, or null for Today as ever (with Customize). */
export function panelHome(roles: string[], all: AppDef[], panel?: DeskPanel | null): TodayLayout | null {
  return panelProfile(roles, all, panel)?.home ?? null
}
