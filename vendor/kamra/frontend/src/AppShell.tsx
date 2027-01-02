import { lazy, Suspense, useEffect, useRef, useState } from "react"
import {
  ChevronDown,
  Globe,
  IndianRupee,
  KeyRound,
  LayoutGrid,
  Link2,
  LockKeyhole,
  LogOut,
  Menu,
  Moon,
  Plus,
  Search,
  Settings as SettingsIcon,
  Sun,
  UserRound,
  X,
} from "lucide-react"
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom"
import UpdateNag from "./components/UpdateNag"
import ErrorBoundary from "./components/ErrorBoundary"
import SetupNag from "./components/SetupNag"
import { Avatar } from "./components/ui/avatar"
import { Button } from "./components/ui/button"
import { Sheet } from "./components/ui/sheet"
import {
  appForPath,
  BOOKING_LINK_PAGE,
  BOOKING_LINK_ROLES,
  useConnectedApps,
  itemVisible,
  usePathShown,
  visibleApps,
  type AppDef,
  type AppNavItem,
} from "./lib/apps"
import ConnectedAppIcon from "./components/ConnectedAppIcon"
import {
  call,
  enabledModules,
  getCurrentProperty,
  hasChosenProperty,
  myProperties,
  setCurrentProperty,
  type PropertyRow,
} from "./lib/api"
import { asset } from "./lib/asset"
import { useAuth } from "./lib/auth"
import { subscribeRealtime } from "./lib/realtime"
import { holdPage } from "./lib/pageHold"
import type { OpenReservation } from "./lib/reservationLayer"
import { MESSAGES_PATH, useUnansweredMessages } from "./lib/unansweredMessages"
import { getTheme, setTheme } from "./lib/theme"
import { setLang } from "./lib/dir"
import { useOfferedLanguages, useT } from "./lib/i18n"
import { loadLocale, locale, localeKnown } from "./lib/money"
import { cn } from "./lib/utils"
import { useKiosk } from "./lib/kiosk"
import { getSiteInfo, versionLabel } from "./lib/siteInfo"
import { SourceCodeLink } from "./components/SourceCodeLink"
import AlertSettings from "./components/AlertSettings"
import NotificationHost from "./components/NotificationHost"
import MessagesButton, { useMessagesLabel } from "./components/MessagesButton"
import NotificationBell from "./components/NotificationBell"
import ReservationLayer from "./components/ReservationLayer"
import CurrencyConverter from "./components/CurrencyConverter"
import CashierPinDialog from "./components/CashierPinDialog"
import { useCashierAuth } from "./lib/cashierAuth"


// On-demand UI kept out of the entry chunk: the booking dialog opens on
// request; the palette and help panel load right after the shell paints.
const BookingDialog = lazy(() =>
  import("./components/BookingDialog").then((m) => ({ default: m.BookingDialog })),
)
const CommandPalette = lazy(() =>
  import("./components/CommandPalette").then((m) => ({ default: m.CommandPalette })),
)
const HelpPanel = lazy(() => import("./components/HelpPanel"))
const HotelBookingLinks = lazy(() => import("./components/HotelBookingLinks"))

export interface BookingInitial {
  room_type?: string
  /** a specific room (a vacant tape chart cell); used while room_type matches */
  room?: string
  room_number?: string
  date?: string
  guest?: string
  guest_name?: string
  phone?: string
  email?: string
  stays?: number
  adults?: number
  children?: number
  walkIn?: boolean
}

export interface ShellContext {
  refreshKey: number
  canBook: boolean
  openBooking: (initial: BookingInitial) => void
  /** The property's enabled_modules (empty = all; undefined while loading) -
   *  the same filter the sidebar and MCP apply. */
  modules?: string[]
}

// fallback for Reservation: Handle Stays (kamra.api.create_booking / walk_in)
const BOOKING_ROLES = [
  "Front Desk",
  "Kamra Agent",
  "Hotel Admin",
  "System Manager",
  "Administrator",
]

function SearchShortcut() {
  const { t } = useT()
  const isMac = /Mac|iP(hone|ad|od)/.test(navigator.platform)
  const combo = isMac ? "⌘K" : "Ctrl+K"
  return (
    <button
      onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
      title={t("Search: find a guest or booking, or jump anywhere - press {combo}", { combo: isMac ? "⌘ Command" : "Ctrl" + " + K" })}
      aria-label={t("Open search")}
      className="flex w-full items-center gap-2 rounded-lg border border-zinc-200 bg-zinc-50/70 px-3 py-2 text-sm text-zinc-400 hover:bg-zinc-100 hover:text-zinc-600"
    >
      <Search className="size-4 shrink-0" aria-hidden />
      <span className="truncate whitespace-nowrap">{t("Search guests, bookings, screens, settings…")}</span>
      <kbd className="ml-auto hidden rounded border border-zinc-200 bg-white px-1.5 py-0.5 text-[10px] font-semibold text-zinc-500 @min-[14rem]:inline">
        {combo}
      </kbd>
    </button>
  )
}

/** Account menu: theme, profile, settings, sign out — keeps the top bar quiet. */
function AccountMenu({
  user,
  isAdministrator,
  onSignOut,
}: {
  user: string
  isAdministrator: boolean
  onSignOut: () => void
}) {
  const { t } = useT()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const { status: pinStatus, refresh: refreshPinStatus } = useCashierAuth()
  const [settingPin, setSettingPin] = useState(false)
  const [dark, setDark] = useState(() =>
    document.documentElement.classList.contains("dark"),
  )
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false)
    }
    window.addEventListener("mousedown", onDown)
    window.addEventListener("keydown", onKey)
    return () => {
      window.removeEventListener("mousedown", onDown)
      window.removeEventListener("keydown", onKey)
    }
  }, [open])

  const go = (to: string) => {
    setOpen(false)
    navigate(to)
  }

  const itemCls =
    "flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-sm text-zinc-700 hover:bg-zinc-50"

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Account menu")}
        aria-expanded={open}
        aria-haspopup="menu"
        title={user}
        className="inline-flex max-w-[11rem] items-center gap-1.5 rounded-lg px-1.5 py-1 text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900 max-sm:px-0.5"
      >
        <Avatar name={user} className="size-7 text-[10px]" />
        <span className="hidden min-w-0 truncate text-xs font-medium @3xl:inline @max-7xl:group-has-data-converter/bar:hidden">
          {user}
        </span>
        <ChevronDown className="size-3.5 shrink-0 text-zinc-400 max-md:group-has-data-converter/bar:hidden" aria-hidden />
      </button>
      {open && (
        <div
          role="menu"
          className="absolute end-0 top-10 z-50 w-56 rounded-lg border border-zinc-200 bg-white p-1.5 shadow-lg ring-1 ring-black/5"
        >
          <p className="truncate px-2.5 py-1.5 text-xs font-medium text-zinc-500">
            {user}
          </p>
          <div className="my-1 border-t border-zinc-100" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setTheme(dark ? "light" : "dark")
              setDark(!dark)
            }}
          >
            {dark ? (
              <Sun className="size-4 shrink-0 text-zinc-500" aria-hidden />
            ) : (
              <Moon className="size-4 shrink-0 text-zinc-500" aria-hidden />
            )}
            <span className="min-w-0 flex-1 text-start">
              {dark ? t("Switch to light mode") : t("Switch to dark mode")}
            </span>
            {getTheme() === "system" ? (
              <span className="text-[10px] text-zinc-400">{t("System")}</span>
            ) : null}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/appearance")}
          >
            <UserRound className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Profile")}
          </button>
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => go("/settings/general")}
          >
            <SettingsIcon className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Settings")}
          </button>
          {isAdministrator && (
            <button
              type="button"
              role="menuitem"
              className={itemCls}
              onClick={() => go("/update-password")}
            >
              <KeyRound className="size-4 shrink-0 text-zinc-500" aria-hidden />
              {t("Change password")}
            </button>
          )}
          {pinStatus?.approves && (
            <button
              type="button"
              role="menuitem"
              className={itemCls}
              onClick={() => {
                setOpen(false)
                setSettingPin(true)
              }}
            >
              <LockKeyhole className="size-4 shrink-0 text-zinc-500" aria-hidden />
              {t("Set my cashier PIN")}
            </button>
          )}
          <div className="my-1 border-t border-zinc-100" />
          <button
            type="button"
            role="menuitem"
            className={itemCls}
            onClick={() => {
              setOpen(false)
              onSignOut()
            }}
          >
            <LogOut className="size-4 shrink-0 text-zinc-500" aria-hidden />
            {t("Sign out")}
          </button>
        </div>
      )}
      {settingPin && (
        <CashierPinDialog onClose={() => setSettingPin(false)}
          onSaved={() => { setSettingPin(false); void refreshPinStatus() }} />
      )}
    </div>
  )
}

/** Language beside the account menu: switches every screen at once. */
function LanguageToggle({ className }: { className?: string }) {
  const { t, lang } = useT()
  const langs = useOfferedLanguages()
  return (
    <label
      title={t("Language")}
      className={cn("relative flex items-center gap-1 rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700", className)}
    >
      {/* in a narrow bar, just the globe: the select lies over it, unseen */}
      <Globe className="size-4 shrink-0" aria-hidden />
      <select
        aria-label={t("Language")}
        value={lang}
        onChange={(e) => setLang(e.target.value)}
        className={cn(
          "max-w-[6rem] cursor-pointer bg-transparent text-xs outline-none @max-md:absolute @max-md:inset-0 @max-md:w-full @max-md:p-0! @max-md:opacity-0",
          // the converter takes its room: the search box is worth more than this label
          "@max-7xl:group-has-data-converter/bar:absolute @max-7xl:group-has-data-converter/bar:inset-0 @max-7xl:group-has-data-converter/bar:w-full @max-7xl:group-has-data-converter/bar:p-0! @max-7xl:group-has-data-converter/bar:opacity-0",
        )}
      >
        {langs.map((l) => (
          <option key={l.code} value={l.code}>
            {l.nativeLabel}
          </option>
        ))}
      </select>
    </label>
  )
}

/** App switcher in the top bar: quiet grid, one accent for the current app. */
function AppSwitcher({ apps, current }: { apps: AppDef[]; current: AppDef }) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const navigate = useNavigate()
  const ref = useRef<HTMLDivElement>(null)
  const connected = useConnectedApps()

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    window.addEventListener("mousedown", onDown)
    return () => window.removeEventListener("mousedown", onDown)
  }, [open])

  const go = (app: AppDef) => {
    setOpen(false)
    const first = app.items.find((i) => i.to)
    if (first?.to) navigate(first.to, { state: { app: app.id } })
  }

  return (
    <div className="relative" ref={ref}>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-label={t("Switch app")}
        title={t("Switch app")}
        className="flex size-8 items-center justify-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800"
      >
        <LayoutGrid className="size-4" strokeWidth={1.75} aria-hidden />
      </button>
      {open && (
        <div className="absolute left-0 top-10 z-50 w-64 rounded-lg border border-zinc-200 bg-white p-1.5 shadow-lg ring-1 ring-black/5">
          <div className="grid grid-cols-3 gap-0.5">
            {apps.map((app) => {
              const active = app.id === current.id
              return (
                <button
                  key={app.id}
                  onClick={() => go(app)}
                  className={cn(
                    "flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors",
                    active ? "bg-zinc-100" : "hover:bg-zinc-50",
                  )}
                >
                  <span
                    className={cn(
                      "flex size-9 items-center justify-center rounded-md border",
                      active
                        ? "border-brand-200 bg-brand-50 text-brand-700"
                        : "border-zinc-200 bg-white text-zinc-600",
                    )}
                  >
                    <app.icon className="size-4" strokeWidth={1.75} aria-hidden />
                  </span>
                  <span
                    className={cn(
                      "text-[11px] font-medium leading-tight",
                      active ? "text-zinc-900" : "text-zinc-600",
                    )}
                  >
                    {t(app.name)}
                  </span>
                </button>
              )
            })}
          </div>
          {connected.length > 0 && (
            <div className="mt-1 grid grid-cols-3 gap-0.5 border-t border-zinc-100 pt-1">
              {connected.map((app) => (
                <a
                  key={app.app_id}
                  href={app.url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={() => setOpen(false)}
                  className="flex flex-col items-center gap-1.5 rounded-md px-1.5 py-2.5 text-center transition-colors hover:bg-zinc-50"
                >
                  <span className="flex size-9 items-center justify-center rounded-md border border-zinc-200 bg-white text-zinc-600">
                    <ConnectedAppIcon src={app.icon} />
                  </span>
                  <span className="text-[11px] font-medium leading-tight text-zinc-600">
                    {app.name}
                  </span>
                </a>
              ))}
            </div>
          )}
          <NavLink
            to="/apps"
            onClick={() => setOpen(false)}
            className="mt-1 block rounded-md px-3 py-2 text-center text-xs font-medium text-zinc-500 hover:bg-zinc-50 hover:text-zinc-800"
          >
            {t("View all apps")}
          </NavLink>
        </div>
      )}
    </div>
  )
}

/** `reservation`: the booking open over the screen (lib/reservationLayer). */
export default function AppShell({ reservation }: { reservation?: OpenReservation | null }) {
  const { user, isAdministrator, roles, can, allowed, signOut } = useAuth()
  const { t } = useT()
  const location = useLocation()
  const navigate = useNavigate()
  // the property's desk panel (lib/deskPanel.ts): a page it leaves out shows a notice, not the screen
  const pathShown = usePathShown()
  const [booking, setBooking] = useState<BookingInitial | null>(null)
  const [linking, setLinking] = useState(false)
  const [refreshKey, setRefreshKey] = useState(0)
  // a browser that has never had the property's pack (lib/money) shows the screen once it has it
  const [localeReady, setLocaleReady] = useState(localeKnown)
  const [properties, setProperties] = useState<PropertyRow[]>([])
  const [property, setProperty] = useState(getCurrentProperty())
  // a new browser knows its property only once my_properties answers
  const [propertyKnown, setPropertyKnown] = useState(hasChosenProperty)
  // my_properties has answered (even with none, or failed): until then a new
  // browser shows nothing that would ask the server about DEMO_PROPERTY
  const [listed, setListed] = useState(false)
  const ready = propertyKnown || listed
  const [demoMode, setDemoMode] = useState(false)
  const [build, setBuild] = useState<string | null>(null)
  // co-branding: the hotel's name and logo on top, Kamra PMS kept beneath
  const [brand, setBrand] = useState<{ name: string | null; logo: string | null }>({ name: null, logo: null })
  const [navOpen, setNavOpen] = useState(false)

  useEffect(() => {
    getSiteInfo().then((info) => {
      setBuild(versionLabel(info))
      setBrand({ name: info.brand_name ?? null, logo: info.brand_logo ?? null })
      document.title = info.brand_name ? `${info.brand_name} · Kamra PMS` : "Kamra PMS"
    })
  }, [])

  // Phone drawer: close when the route changes (tap a nav link).
  useEffect(() => {
    setNavOpen(false)
  }, [location.pathname])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNavOpen(false)
    }
    document.addEventListener("keydown", onKey)
    const release = holdPage()
    return () => {
      document.removeEventListener("keydown", onKey)
      release()
    }
  }, [navOpen])

  useEffect(() => {
    myProperties().then((props) => {
      setListed(true)
      setProperties(props)
      if (props.length === 0) {
        // Fresh install / Frappe Cloud: force setup wizard, not empty Desk.
        if (
          location.pathname !== "/setup" &&
          !location.pathname.startsWith("/setup/") &&
          pathShown("/setup")
        ) {
          navigate("/setup", { replace: true })
        }
        return
      }
      if (!props.some((p) => p.name === getCurrentProperty())) {
        setCurrentProperty(props[0].name)
        setProperty(props[0].name)
      }
      setPropertyKnown(true)
    }, () => setListed(true))
    call<{ demo_mode: boolean }>("kamra.public_api.site_info")
      .then((info) => setDemoMode(info.demo_mode))
      .catch(() => setDemoMode(false))
  }, [location.pathname, navigate])

  useEffect(() => subscribeRealtime(() => setRefreshKey((k) => k + 1)), [])

  // currency symbol + number locale follow the property's country pack
  useEffect(() => {
    if (!propertyKnown) return
    // the cashier's PIN status (lib/cashierAuth.tsx) is this property's too
    window.dispatchEvent(new CustomEvent("kamra:property-ready", { detail: property }))
    // the screen has asked for its data already, in the money it was shown: it asks again only if the
    // pack changes what it shows (another property, a pack changed since). The same pack again would
    // ask for every list on the screen twice at once on each entry (HR-542).
    const shown = JSON.stringify(locale())
    loadLocale().then((l) => {
      setLocaleReady(true)
      if (JSON.stringify(l) !== shown) setRefreshKey((k) => k + 1)
    })
  }, [property, propertyKnown])

  function switchProperty(name: string) {
    setCurrentProperty(name)
    setProperty(name)
    setPropertyKnown(true)
  }
  // a screen can switch the property too (the owner view on a phone)
  useEffect(() => {
    const on = (e: Event) => {
      setProperty((e as CustomEvent<string>).detail)
      setPropertyKnown(true)
    }
    window.addEventListener("kamra:property", on)
    return () => window.removeEventListener("kamra:property", on)
  }, [])

  // which parts of the product this property runs - undefined until it
  // answers, so nothing flashes in and then disappears
  const [modules, setModules] = useState<string[] | undefined>(undefined)
  useEffect(() => {
    if (!ready) return
    const load = () =>
      enabledModules()
        .then(setModules)
        .catch(() => setModules(undefined))
    load()
    // Settings → Modules switches one on or off without a reload
    window.addEventListener("kamra:modules-changed", load)
    return () => window.removeEventListener("kamra:modules-changed", load)
  }, [property, ready])

  const apps = visibleApps(roles, modules, can)
  // the app the desk was last in, kept across reloads of a shared page
  const lastApp = useRef<string | undefined>(
    (() => {
      try {
        return sessionStorage.getItem("kamra:app") ?? undefined
      } catch {
        return undefined
      }
    })(),
  )
  // the switcher / launcher / palette name the app they open (state.app)
  const routeApp = appForPath(
    location.pathname, apps,
    (location.state as { app?: string } | null)?.app ?? lastApp.current,
  )
  const currentApp = apps.some((a) => a.id === routeApp.id) ? routeApp : apps[0]
  useEffect(() => {
    if (!currentApp) return
    lastApp.current = currentApp.id
    try {
      sessionStorage.setItem("kamra:app", currentApp.id)
    } catch {
      /* private window: the app still follows the page */
    }
  }, [currentApp])
  const floor = location.pathname === "/pos" || location.pathname === "/kitchen"
  const { on: kiosk } = useKiosk()
  const canBook = allowed("Reservation", "handle_stays", BOOKING_ROLES)
  // D-HR-141: whoever has Booking links in their menu (roles, modules and the
  // property's desk panel), and only with the roles its API takes
  const canLink =
    !!property &&
    roles.some((r) => BOOKING_LINK_ROLES.includes(r)) &&
    apps.some((a) => a.items.some((i) => i.to === BOOKING_LINK_PAGE))
  // whoever has the Message Center in their menu, in any app: how many wait for an answer
  const answersMessages = apps.some((a) => a.items.some((i) => i.to === MESSAGES_PATH && itemVisible(i, roles, can)))
  const unanswered = useUnansweredMessages(property, answersMessages && ready)
  const messagesLabel = useMessagesLabel(unanswered)
  // the dialog's «Vouchers» link leaves for another page: close it behind
  useEffect(() => setLinking(false), [location.pathname])

  const items = (currentApp?.items ?? []).filter(
    (item) => itemVisible(item, roles, can),
  )

  const renderItem = (item: AppNavItem) =>
    item.href ? (
      <a
        key={item.href}
        href={item.href}
        target="_blank"
        rel="noreferrer"
        className="flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium text-zinc-600 hover:bg-zinc-100"
      >
        <item.icon className="size-4 shrink-0" aria-hidden />
        <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
      </a>
    ) : item.featured ? (
      <NavLink
        key={item.to}
        to={item.to!}
        className={({ isActive }) =>
          cn(
            "my-1 flex items-center gap-2.5 rounded-lg border px-2 py-1.5 text-sm font-semibold transition-colors",
            isActive
              ? "border-brand-700 bg-brand-600 text-white shadow-sm"
              : "border-brand-100 bg-gradient-to-r from-brand-50 to-white text-brand-800 hover:border-brand-200 hover:from-brand-100",
          )
        }
      >
        {({ isActive }) => (
          <>
            <span className={cn(
              "flex size-6 shrink-0 items-center justify-center rounded-md",
              isActive ? "bg-white/20 text-white" : "bg-brand-600 text-white",
            )}>
              <item.icon className="size-3.5" aria-hidden />
            </span>
            <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
            <span className={cn(
              "ml-auto rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide",
              isActive ? "bg-white/20 text-white" : "bg-brand-100 text-brand-700",
            )}>{t("AI")}</span>
          </>
        )}
      </NavLink>
    ) : (
      <NavLink
        key={item.to}
        to={item.to!}
        end={item.to === "/"}
        aria-label={item.to === MESSAGES_PATH ? messagesLabel : undefined}
        className={({ isActive }) =>
          cn(
            "flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium",
            isActive
              ? "bg-brand-50 text-brand-700"
              : "text-zinc-600 hover:bg-zinc-100",
          )
        }
      >
        <item.icon className="size-4 shrink-0" aria-hidden />
        {item.to === MESSAGES_PATH && unanswered !== null ? (
          // a long name is cut, never the number
          <span className={cn("flex min-w-0 gap-1", unanswered > 0 && "font-bold")} title={messagesLabel}>
            <span className="truncate">{t(item.label)}</span>{" "}
            <span className={cn("shrink-0 tabular-nums", unanswered > 0 && "text-red-600 dark:text-red-400")}>
              ({unanswered})
            </span>
          </span>
        ) : (
          <span className="truncate" title={t(item.label)}>{t(item.label)}</span>
        )}
      </NavLink>
    )

  const navGroups = (() => {
    const groups: { label?: string; items: typeof items }[] = []
    for (const item of items) {
      const g = item.group
      const last = groups[groups.length - 1]
      if (!last || last.label !== g) {
        groups.push({ label: g, items: [item] })
      } else {
        last.items.push(item)
      }
    }
    return groups.map((g, gi) => (
      <div key={g.label ?? `ungrouped-${gi}`} className={gi > 0 ? "mt-3" : undefined}>
        {g.label ? (
          <div className="mb-1 px-2.5 text-[10px] font-semibold uppercase tracking-[0.14em] text-zinc-400">
            {t(g.label)}
          </div>
        ) : null}
        <div className="space-y-0.5">{g.items.map(renderItem)}</div>
      </div>
    ))
  })()

  const navBrand = (
    <NavLink
      to="/"
      end
      aria-label={t("Home")}
      className="flex items-center gap-2 rounded-lg px-1 outline-none focus-visible:ring-2 focus-visible:ring-brand-600"
    >
      <img src={brand.logo || asset("kamra-mark.svg")} alt="" className="size-7 object-contain" aria-hidden />
      {brand.name ? (
        <span className="min-w-0 leading-tight">
          <span className="block truncate text-sm font-semibold text-zinc-900">{brand.name}</span>
          <span className="block text-[10px] font-semibold tracking-[0.2em] text-brand-600">KAMRA PMS</span>
        </span>
      ) : (
        <span className="text-lg font-semibold tracking-tight text-zinc-900">
          kamra
          <span className="ml-1 align-middle text-[10px] font-semibold tracking-[0.2em] text-brand-600">
            PMS
          </span>
        </span>
      )}
    </NavLink>
  )

  const navAppLabel = currentApp ? (
    <div className="mb-2 flex items-center gap-2 rounded-lg px-2 py-1.5">
      <span
        className={cn(
          "flex size-6 items-center justify-center rounded-md",
          currentApp.tint,
        )}
      >
        <currentApp.icon className="size-3.5" aria-hidden />
      </span>
      <span className="text-sm font-semibold text-zinc-800">
        {t(currentApp.name)}
      </span>
    </div>
  ) : null

  const propertySelect = (className: string) => (
    <select
      className={cn("min-w-0 truncate rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-sm font-medium focus:outline-2 focus:outline-brand-600", className)}
      value={property}
      onChange={(e) => switchProperty(e.target.value)}
      aria-label={t("Property")}
    >
      {properties.map((p) => (
        <option key={p.name} value={p.name}>
          {p.property_name}
          {p.city ? ` · ${p.city}` : ""}
        </option>
      ))}
    </select>
  )

  const navFooter = (
    <>
      <div className="mt-auto w-0 min-w-full pt-6">
        <AlertSettings />
      </div>
      {build ? (
        <p
          className="w-0 min-w-full px-2.5 pt-2 text-[11px] text-zinc-400"
          title={t("The Kamra version this site is running")}
        >
          Kamra v{build}
          <SourceCodeLink className="before:mx-1 before:content-['·']" />
        </p>
      ) : null}
    </>
  )

  // a new browser, before my_properties: every screen, the bell and the help
  // panel would ask about DEMO_PROPERTY (and keep its offline copy)
  if (!ready) return <p className="py-20 text-center text-sm text-zinc-400">{t("Loading…")}</p>

  return (
    // Floor pages (POS / Kitchen) get a bounded frame at lg+ so only pane
    // content scrolls; everything else keeps normal page flow.
    <div className={cn("flex min-h-screen flex-col", floor && "lg:h-screen")}>
      <NotificationHost />
      {demoMode && !kiosk && (
        <div className="bg-amber-500 px-4 py-1.5 text-center text-xs font-medium text-amber-950">
          {t("Shared playground, not your hotel. Data is wiped every night.")}
          {" "}
          <a
            href="https://kamrapms.com"
            className="underline underline-offset-2 hover:text-black"
          >
            {t("Get your own Kamra →")}
          </a>
        </div>
      )}
      {!kiosk && !demoMode && <UpdateNag />}
      {!kiosk && !demoMode && properties.some((p) => p.name === property) && <SetupNag />}
      <div className="flex min-h-0 flex-1">
      {/* as wide as the longest page name of the app, on one line, its scrollbar apart: nothing else in it widens it */}
      {!kiosk && (
      <aside className="hidden w-max min-w-56 max-w-64 shrink-0 flex-col border-r border-zinc-200 bg-white px-3 py-5 [scrollbar-gutter:stable] [scrollbar-width:thin] sm:sticky sm:top-0 sm:flex sm:h-screen sm:overflow-y-auto sm:overscroll-contain lg:max-w-92">
        <div className="mb-5 w-0 min-w-full">{navBrand}</div>
        {navAppLabel}
        <nav className="space-y-0.5">{navGroups}</nav>
        {navFooter}
      </aside>
      )}

      {/* Phone: same nav as the sticky aside, in a left drawer (aside is sm+ only). */}
      {!kiosk && navOpen && (
        <div className="fixed inset-0 z-50 sm:hidden" role="dialog" aria-modal="true" aria-label={t("Navigation")}>
          <div
            className="absolute inset-0 bg-black/40 animate-fade-in"
            onClick={() => setNavOpen(false)}
            aria-hidden
          />
          <aside className="absolute inset-y-0 start-0 flex w-max min-w-64 max-w-[calc(100vw-2rem)] flex-col border-e border-zinc-200 bg-white px-3 py-5 shadow-2xl animate-fade-in">
            <div className="mb-5 flex w-0 min-w-full items-center justify-between gap-2">
              <div className="min-w-0 flex-1">{navBrand}</div>
              <button
                type="button"
                className="grid size-9 shrink-0 place-items-center rounded-lg text-zinc-500 hover:bg-zinc-100"
                aria-label={t("Close")}
                onClick={() => setNavOpen(false)}
              >
                <X className="size-5" aria-hidden />
              </button>
            </div>
            {/* on a phone the bar keeps what is used all day; the hotel and the language, here */}
            <div className="mb-4 flex w-0 min-w-full flex-col items-start gap-1 px-1">
              {properties.length > 1 && propertySelect("w-full")}
              <LanguageToggle />
            </div>
            {navAppLabel}
            <nav className="min-h-0 flex-1 space-y-0.5 overflow-y-auto">{navGroups}</nav>
            {navFooter}
          </aside>
        </div>
      )}

      <div className="flex min-w-0 flex-1 flex-col">
        {!kiosk && (
        <header className="group/bar @container sticky top-0 z-40 flex min-w-0 items-center gap-2 border-b max-[380px]:gap-1 border-zinc-200 bg-white/90 px-4 py-2.5 backdrop-blur max-md:has-data-converter:gap-1 max-md:has-data-converter:px-2">
          <button
            type="button"
            className="grid size-8 shrink-0 place-items-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800 sm:hidden"
            aria-label={t("Open menu")}
            title={t("Open menu")}
            aria-expanded={navOpen}
            onClick={() => setNavOpen(true)}
          >
            <Menu className="size-5" strokeWidth={1.75} aria-hidden />
          </button>
          {/* one app (a desk panel's front desk): nothing to switch to */}
          {apps.length > 1 && <AppSwitcher apps={apps} current={currentApp ?? apps[0]} />}
          {properties.length > 1 ? (
            propertySelect("max-w-[40vw] lg:max-w-xs max-sm:hidden")
          ) : (
            <span className="min-w-0 truncate text-sm font-medium text-zinc-600">
              {properties[0]?.property_name ?? ""}
            </span>
          )}
          {/* what does not fit hides by the room in the bar, not the window's width: here the box, then only its icon */}
          <div className="@container flex min-w-9 flex-1 justify-center">
            <div className="hidden w-full max-w-md px-2 @min-[9rem]:block">
              <SearchShortcut />
            </div>
            <button
              type="button"
              onClick={() => window.dispatchEvent(new Event("kamra:open-palette"))}
              aria-label={t("Open search")}
              title={t("Open search")}
              className="ms-auto grid size-9 place-items-center rounded-lg text-zinc-500 hover:bg-zinc-100 @min-[9rem]:hidden"
            >
              <Search className="size-4" aria-hidden />
            </button>
          </div>
          <div className="flex shrink-0 items-center gap-1 @md:gap-2 @3xl:gap-3">
            {answersMessages && <MessagesButton unanswered={unanswered} />}
            <NotificationBell property={property} />
            <LanguageToggle className="max-sm:hidden" />
            {user ? <AccountMenu user={user} isAdministrator={isAdministrator} onSignOut={signOut} /> : null}
            {allowed("Reservation", "view_stays", BOOKING_ROLES) && <CurrencyConverter property={property} />}
            {canLink && (
              <Button variant="outline" onClick={() => setLinking(true)} aria-label={t("Booking link")}>
                <Link2 className="size-4" aria-hidden />
                <span className="hidden @4xl:inline">{t("Booking link")}</span>
              </Button>
            )}
            {canBook && (
              <Button onClick={() => setBooking({})} aria-label={t("New booking")}>
                <Plus className="size-4" aria-hidden />
                <span className={cn("hidden", canLink ? "@xl:inline" : "@lg:inline")}>{t("New booking")}</span>
              </Button>
            )}
          </div>
        </header>
        )}

        <main
          key={property}
          className={
            floor
              ? cn(
                  "max-w-none",
                  kiosk
                    ? "h-[100dvh] overflow-hidden p-0"
                    : "min-h-[calc(100dvh-3.5rem)] overflow-auto p-3 lg:min-h-0 lg:flex-1 lg:overflow-hidden",
                )
              : "w-full max-w-none px-4 py-6 lg:px-6"
          }
        >
          <ErrorBoundary>
          {propertyKnown && !localeReady ? (
            <p className="py-20 text-center text-sm text-zinc-400">{t("Loading…")}</p>
          ) : pathShown(location.pathname) ? (
          <Outlet
            context={
              {
                refreshKey,
                canBook,
                modules,
                openBooking: (initial) => {
                  if (canBook) setBooking(initial)
                },
              } satisfies ShellContext
            }
          />
          ) : (
            /* a page the property's desk panel leaves out, reached by address or a link */
            <div className="mx-auto max-w-md py-16 text-center" role="status">
              <p className="text-sm text-zinc-600">{t("This page is not in this hotel's menu.")}</p>
              <Link to="/" className="mt-3 inline-block text-sm font-medium text-brand-700 hover:underline">
                {t("Back to Today")}
              </Link>
            </div>
          )}
          </ErrorBoundary>
        </main>
        {!kiosk && <SourceCodeLink className="block px-4 pb-4 text-[11px] sm:hidden" />}
      </div>

      {/* before the search and the help, that go over it */}
      {reservation && <ReservationLayer {...reservation} />}

      {/* Never float over the till / kitchen pass in focus mode. */}
      {!kiosk && (
        <Suspense fallback={null}>
          <HelpPanel />
          <CommandPalette />
        </Suspense>
      )}

      {linking && canLink && (
        <Sheet title={t("Booking link")} onClose={() => setLinking(false)}>
          <Suspense fallback={null}>
            <HotelBookingLinks property={property} sources={false} />
          </Suspense>
        </Sheet>
      )}

      {booking && canBook && (
        <Suspense fallback={null}>
          <BookingDialog
            initial={booking}
            onClose={() => setBooking(null)}
            onBooked={() => setRefreshKey((k) => k + 1)}
          />
        </Suspense>
      )}

      <span className="hidden">
        <IndianRupee className="size-3" aria-hidden />
      </span>
    </div>
    </div>
  )
}
