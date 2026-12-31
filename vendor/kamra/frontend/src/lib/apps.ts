/*  The Kamra app suite. One PMS, several apps - like a workspace suite:
    Front Desk is where the day happens; Housekeeping, Operations, Events,
    Revenue, Finance and Admin are their own rooms. The switcher in the top
    bar and the /apps launcher move between them; Search (Ctrl/Cmd+K) jumps
    anywhere and the sidebar follows.

    Every app is open and included - Kamra is fully open source. */

import {
  ArrowLeftRight,
  BadgePercent,
  Ban,
  Share2,
  Network,
  MessagesSquare,
  PhoneCall,
  BedDouble,
  Briefcase,
  Building2,
  CalendarDays,
  CalendarRange,
  ClipboardCheck,
  ClipboardList,
  Clock,
  Code2,
  ExternalLink,
  FileSpreadsheet,
  HeartPulse,
  Dumbbell,
  Home,
  Landmark,
  Layers,
  LayoutGrid,
  ListChecks,
  ListTodo,
  Package,
  PackageSearch,
  Boxes,
  Printer,
  Plus,
  Receipt,
  FileText,
  ScrollText,
  Settings as SettingsIcon,
  Shirt,
  Smartphone,
  Sparkles,
  Store,
  Tags,
  Ticket,
  Compass,
  TrendingUp,
  UserCog,
  Users,
  UtensilsCrossed,
  ConciergeBell,
  BarChart3,
  ChartLine,
  ShieldCheck,
  Globe,
  Camera,
  HelpCircle,
  Search,
  Lock,
  LayoutDashboard,
  Wallet,
  BookOpen,
  History,
  Banknote,
  Calculator,
  MoonStar,
  FileUp,
  DoorOpen,
  Hash,
  ListOrdered,
  HandCoins,
  CalendarClock,
  Scale,
  Link2,
} from "lucide-react"
import { useEffect, useState } from "react"

import { call } from "./api"
import { useAuth } from "./auth"
import { hiddenRoutes, pathHidden, shapeApps } from "./deskPanel"
import { locale } from "./money"

import { hasPerm, type Can } from "./can"

/** "Night audit" is what most hotels call End of Day; EOD is what they type. */
const EOD_KEYWORDS = ["End of day", "EOD", "Close the day", "Roll the date"]

/** Shared tile treatment for switcher and launcher. One quiet system, not a rainbow. */
export const APP_TILE =
  "border border-zinc-200 bg-zinc-50 text-zinc-700"

export interface AppNavItem {
  to?: string
  href?: string // external (Frappe Desk, HK mobile app) - opens a new tab
  label: string
  icon: React.ComponentType<{ className?: string; strokeWidth?: number }>
  roles?: string[] // per-item gate on top of the app's gate (fallback when `perm` is set)
  /** [doctype, permission type] that shows this item (Role Permission Manager) */
  perm?: [string, string]
  /** The same, where any one of several shows it. */
  anyPerm?: [string, string][]
  /** Sidebar section label within an app (e.g. Cashier / Billing / Books). */
  group?: string
  /** Other words search (Ctrl/Cmd+K) finds this page by. */
  keywords?: string[]
  /** Drawn as a highlighted entry in the sidebar (Kamra Agent). */
  featured?: boolean
}

export interface AppDef {
  id: string
  name: string
  icon: React.ComponentType<{ className?: string; strokeWidth?: number }>
  /** @deprecated kept for callers; all apps share APP_TILE */
  tint: string
  description: string
  /** fallback only: the app shows when the user holds Property: app_<id>
   *  (Role Permission Manager); these were its defaults */
  roles: string[]
  items: AppNavItem[]
  /** extra route prefixes that belong to this app (detail pages etc.) */
  extraPrefixes?: string[]
  /** Shown even when the property's module list does not name this app.
   *  Unit owners are not a module a hotel turns off. */
  always?: boolean
}

/** Who may make a «Booking link» (HR-480; the front desk since 87A): the roles
 *  kamra_uy.booking.enlace's require_roles takes plus the admins it lets
 *  through (authz.ADMIN) - fixed roles, not a permission a hotel can grant,
 *  so neither the button nor the page ends in a 403. */
export const BOOKING_LINK_ROLES = ["Front Desk", "Revenue Manager", "Hotel Admin", "System Manager", "Administrator"]
export const BOOKING_LINK_PAGE = "/booking-settings/links"

const DESK = import.meta.env.PROD ? "" : "http://localhost:8000"

export const APPS: AppDef[] = [
  {
    id: "front-desk",
    name: "Front Desk",
    icon: Building2,
    tint: APP_TILE,
    description: "Arrivals, departures, bookings and guests - the day's work.",
    roles: ["Front Desk", "Night Auditor", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/", label: "Today", icon: Home },
      { to: "/assistant", label: "Kamra Agent", icon: Sparkles, featured: true,
        keywords: ["AI", "Assistant", "Copilot", "Ask"] },
      { to: "/in-house", label: "In House", icon: BedDouble,
        keywords: ["Arrivals", "Departures", "In-house guests", "Who is in", "Due out"] },
      { to: "/reservations", label: "Reservations", icon: ClipboardList },
      // WhatsApp, Booking.com, Expedia and Airbnb: each one's conversations, to whoever may answer them
      { to: "/messages", label: "Message Center", icon: MessagesSquare,
        anyPerm: [["Channel Message Thread", "reply_messages"], ["WhatsApp Message", "reply_messages"]],
        keywords: ["WhatsApp", "Booking", "Expedia", "Messages", "Inbox", "Chat"] },
      // also in Booking Engine, the only page of it that is the front desk's (87A)
      { to: BOOKING_LINK_PAGE, label: "Booking links", icon: Link2, roles: ["Front Desk"] },
      { to: "/tape", label: "Tape Chart", icon: LayoutGrid, perm: ["Room", "view_tape"] },
      { to: "/room-board", label: "Room Board", icon: DoorOpen,
        keywords: ["Rooms", "Room status", "Out of order", "Room history"] },
      { to: "/guests", label: "Guest History", icon: Users, perm: ["Guest", "handle_guests"],
        keywords: ["Guests", "Guest profiles", "Past guests"] },
      { to: "/companies", label: "Companies", icon: Building2, perm: ["Corporate Account", "write"],
        keywords: ["Corporate accounts", "Tax ID", "Company invoice"] },
      // Caja Mayor (HR-487): the hotel's cash book, the admin's only (kamra_uy.caja)
      { to: "/caja-mayor", label: "Cash Ledger", icon: Landmark, group: "Accounts",
        roles: ["Hotel Admin", "System Manager", "Administrator"],
        keywords: ["Caja Mayor", "Cash movements", "Movimientos de caja", "Cash book"] },
      // a payment link of no booking (HR-525), the admin's only (kamra_uy.payments.loose_link)
      { to: "/extra-payments", label: "Extra payment link", icon: Link2, group: "Accounts",
        roles: ["Hotel Admin", "System Manager", "Administrator"],
        keywords: ["Payment link", "Mercado Pago", "Enlace de pago"] },
      { to: "/billing", label: "Billing", icon: Receipt,
        keywords: ["Folios", "Bills", "Invoices"] },
      { to: "/end-of-day", label: "Night Audit", icon: MoonStar,
        keywords: EOD_KEYWORDS },
      { to: "/calendar", label: "Calendar", icon: CalendarDays , perm: ["Room", "view_tape"] },
      { to: "/crs", label: "Central Reservations", icon: Search , perm: ["Itinerary", "view_trips"] },
      { to: "/room-blocks", label: "Room Blocks", icon: Lock , perm: ["Room Block", "manage_blocks"] },
      { to: "/recreation", label: "Recreation", icon: Dumbbell,
        keywords: ["Gym", "Pool", "Spa", "Membership", "Walk-in"] },
      { to: "/groups", label: "Group Booking", icon: Users, perm: ["Group Booking", "book_group"],
        keywords: ["Groups", "Group bookings", "Rooming list", "Blocks"] },
      // two guests to come exchange rooms (82A), the admin's only (kamra.room_swap)
      { to: "/room-swap", label: "Swap Rooms", icon: ArrowLeftRight, group: "Guests",
        roles: ["Hotel Admin", "System Manager", "Administrator"],
        keywords: ["Swap rooms", "Exchange rooms", "Room change"] },
      { to: "/reports", label: "Reports", icon: ChartLine },
      { to: "/settings/front-desk", label: "Settings", icon: SettingsIcon,
        roles: ["Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: ["/grc", "/cancelled", "/agents"],
  },
  {
    id: "housekeeping",
    name: "Housekeeping",
    icon: ClipboardCheck,
    tint: APP_TILE,
    description: "Room status board, tasks, lost & found, and the phone app.",
    roles: [
      "Housekeeping", "Housekeeping Supervisor", "Front Desk", "Hotel Admin",
      "System Manager", "Administrator",
    ],
    items: [
      // the first thing an attendant sees: every room and its status, to mark
      // Clean or Dirty; the rest of the board is the supervisors' (can_supervise)
      { to: "/housekeeping-board", label: "Housekeeping Board", icon: LayoutGrid,
        perm: ["Room", "view_board"],
        keywords: ["Room status", "Dirty rooms", "Assign rooms", "HK board"],
        roles: ["Housekeeping", "Housekeeping Supervisor", "Front Desk", "Hotel Admin",
                "System Manager", "Administrator"] },
      { to: "/room-board", label: "Room Board", icon: DoorOpen,
        perm: ["Room", "view_rooms"],
        roles: ["Housekeeping Supervisor", "Front Desk", "Hotel Admin",
                "System Manager", "Administrator"],
        keywords: ["Rooms", "Room history", "Who cleaned", "Room insights"] },
      { to: "/housekeeping", label: "Tasks", icon: ListChecks },
      { to: "/laundry", label: "Laundry", icon: Shirt },
      { to: "/lost-found", label: "Lost & Found", icon: PackageSearch },
      { to: "/reports", label: "Reports", icon: ChartLine },
      { href: "/kamra/hk", label: "Phone App", icon: Smartphone },
      { to: "/settings/housekeeping", label: "Settings", icon: SettingsIcon,
        roles: ["Housekeeping Supervisor", "Hotel Admin", "System Manager", "Administrator"] },
    ],
  },
  {
    id: "operations",
    name: "Operations",
    icon: ListTodo,
    tint: APP_TILE,
    description: "Guest requests and ops workflows.",
    roles: ["Front Desk", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/tickets", label: "Guest Requests (Tickets)", icon: Ticket, keywords: ["tickets", "service ticket", "complaint", "sla", "request"] },
      { to: "/channels", label: "Channels", icon: PhoneCall,
        roles: ["Hotel Admin", "System Manager", "Administrator"] },
      { to: "/reports", label: "Reports", icon: ChartLine },
      { to: "/settings/operations", label: "Settings", icon: SettingsIcon,
        roles: ["Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: ["/ops-sla"],
  },
  {
    id: "fnb",
    name: "F&B",
    icon: UtensilsCrossed,
    tint: APP_TILE,
    description: "Restaurant POS, kitchen display, the menu and kitchen stock.",
    roles: ["Front Desk", "Finance", "F&B Manager", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/pos", label: "Restaurant POS", icon: UtensilsCrossed },
      { to: "/pos-dashboard", label: "F&B Dashboard", icon: TrendingUp },
      { to: "/kitchen", label: "Kitchen Display", icon: ConciergeBell },
      { to: "/menu-items", label: "Menu", icon: ClipboardList },
      { to: "/ingredients", label: "Ingredients", icon: Boxes,
        keywords: ["Store cupboard", "UOM", "Recipes", "Stock"] },
      { to: "/inventory", label: "Kitchen Inventory", icon: PackageSearch },
      { to: "/outlets", label: "Outlets", icon: Store },
      { to: "/printers", label: "Printers", icon: Printer,
        keywords: ["Kitchen printers", "KOT", "Print station", "Thermal"] },
      { to: "/reports", label: "Reports", icon: ChartLine },
      { to: "/settings/fnb", label: "Settings", icon: SettingsIcon,
        roles: ["Finance", "F&B Manager", "Hotel Admin", "System Manager", "Administrator"] },
    ],
  },
  {
    id: "events",
    name: "Banquets & Groups",
    icon: CalendarRange,
    tint: APP_TILE,
    description:
      "Function prospecting, quotations and event orders - plus room blocks and pickup.",
    roles: ["Front Desk", "Revenue Manager", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/banquet", label: "Banquets", icon: CalendarRange },
      { to: "/banquet-month", label: "Month Availability", icon: CalendarRange },
      { to: "/banquet-diary", label: "Function Diary", icon: CalendarDays },
      { to: "/banquet-registers", label: "Registers", icon: ScrollText },
      { to: "/banquet-catalogue", label: "Menus & Services", icon: UtensilsCrossed },
      { to: "/events", label: "All Functions", icon: ListChecks, perm: ["Venue", "read"] },
      { to: "/groups", label: "Groups & Blocks", icon: Users },
      { to: "/venues", label: "Halls & Venues", icon: Landmark, perm: ["Venue", "read"] },
      { to: "/settings/events", label: "Settings", icon: SettingsIcon,
        roles: ["Revenue Manager", "Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: ["/banquet"],
  },
  {
    id: "revenue",
    name: "Revenue",
    icon: BarChart3,
    tint: APP_TILE,
    description: "Rates, seasons, offers and the partners who sell you.",
    roles: ["Revenue Manager", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/dashboard", label: "Revenue Dashboard", icon: LayoutDashboard,
        keywords: ["Dashboard", "KPIs", "ADR", "RevPAR", "Portfolio"] },
      { to: "/owner", label: "Owner view", icon: Smartphone,
        keywords: ["Phone", "Mobile", "Owner", "Flash", "MTD"] },
      { to: "/reports", label: "Reports", icon: ChartLine },
      { to: "/channel-manager", label: "Channel Manager", icon: Share2 },
      { to: "/ota-mappings", label: "Channel Room Mapping", icon: Network, // its title is too long for the menu in Spanish
        keywords: ["OTA Room Mappings"] },
      { to: "/rate-calendar", label: "Rate Calendar", icon: CalendarDays,
        keywords: ["bar", "best available rate", "base rate", "rack rate", "tariff", "pricing", "price by date"] },
      { to: "/rate-plans", label: "Rate Plans", icon: Tags },
      { to: "/seasons", label: "Seasons", icon: CalendarDays },
      { to: "/channel-restrictions", label: "Stay Restrictions", icon: Ban,
        keywords: ["stop sell", "CTA", "CTD", "min stay", "max stay"] },
      // HR-319: upstream's own "Stay restrictions" (/rate-restrictions, Rate Restriction, #530) is left out of the
      // menu: the hotel sets its stay rules in Stay Restrictions (Channel Restriction, HR-17), the ones certified
      // with Channex, and two entries would read the same in Spanish. Its rules still reach quotes and Channex.
      { to: "/packages", label: "Packages", icon: Package,
        keywords: ["holiday package", "pacote", "carnaval", "reveillon", "special offer", "feriado", "closed package"] },
      { to: "/guardrails", label: "Guardrails", icon: ShieldCheck },
      { to: "/vouchers", label: "Vouchers", icon: BadgePercent },
      { to: "/long-stay", label: "Long-stay Discounts", icon: BadgePercent,
        keywords: ["length of stay", "LOS", "weekly", "monthly", "extended stay"] },
      { to: "/meal-plans", label: "Meal Plans", icon: UtensilsCrossed },
      { to: "/experiences", label: "Experiences", icon: Compass },
      // also in Admin: Room Types hold the base rates revenue works from
      { to: "/room-types", label: "Room Types", icon: LayoutGrid },
      { to: "/travel-agents", label: "Travel Agents", icon: Briefcase },
      { to: "/companies", label: "Companies", icon: Building2,
        keywords: ["Companies", "Corporate accounts", "Credit", "AR"] },
      { to: "/settings/revenue", label: "Settings", icon: SettingsIcon,
        roles: ["Revenue Manager", "Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: ["/revenue-reports", "/indicators"],
  },
  {
    id: "finance",
    name: "Finance",
    icon: Landmark,
    tint: APP_TILE,
    description: "Cashier till, folios, ledgers, night audit and books export.",
    roles: [
      "Finance", "Front Desk", "Night Auditor", "Hotel Admin", "System Manager",
      "Administrator",
    ],
    items: [
      // Cashier
      { to: "/cashier", label: "My Till", icon: Wallet, group: "Cashier" },
      { to: "/cashier/board", label: "All Tills", icon: Landmark, group: "Cashier" },
      { to: "/cashier/sessions", label: "Sessions", icon: Clock, group: "Cashier" },
      { to: "/cashier/petty-cash", label: "Petty Cash", icon: Banknote, group: "Cashier" },
      { to: "/shifts", label: "Shift Handover", icon: Clock, group: "Cashier" },
      { to: "/cashier/fx", label: "Currency Desk", icon: Calculator, group: "Cashier",
        perm: ["Exchange Rate", "use_currency_desk"] },
      // Billing
      { to: "/end-of-day", label: "Night Audit", icon: MoonStar, group: "Billing",
        keywords: EOD_KEYWORDS },
      { to: "/owner", label: "Owner view", icon: Smartphone, group: "Billing",
        keywords: ["Phone", "Mobile", "Owner", "Flash", "MTD"],
        roles: ["Finance", "Night Auditor", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/billing", label: "Billing", icon: Receipt, group: "Billing" },
      { to: "/folio-history", label: "Folio History", icon: History, group: "Billing" },
      { to: "/allowances", label: "Allowances to approve", icon: ListChecks, group: "Billing",
        perm: ["Folio", "bill"],
        keywords: ["Allowance approval", "Write-off", "Manager approval"] },
      // Books
      { to: "/receivables", label: "Receivables", icon: Building2, group: "Books",
        perm: ["City Ledger Account", "view_account"],
        keywords: ["AR", "Accounts receivable", "City ledger", "Direct bill", "Company invoice"] },
      { to: "/ledgers", label: "Books check", icon: BookOpen, group: "Books",
        keywords: ["Ledgers", "Trial balance", "Journal", "Reconciliation"] },
      { to: "/payables", label: "Payables", icon: HandCoins, group: "Books",
        keywords: ["Accounts payable", "Vendors", "Suppliers", "Supplier bills"],
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/cash-forecast", label: "Cash outlook", icon: CalendarClock, group: "Books",
        keywords: ["Cash flow", "Working capital", "Cash forecast", "Next 5 days"],
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/profit-and-loss", label: "Profit and loss", icon: Scale, group: "Books",
        keywords: ["P&L", "Balance sheet", "Expenses"],
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/transaction-codes", label: "Transaction Codes", icon: Hash, group: "Books",
        keywords: ["Txn codes", "Revenue group", "Chart of accounts"],
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/reason-codes", label: "Reason Codes", icon: ListOrdered, group: "Books",
        keywords: ["Void reason", "Refund reason", "Allowance"],
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
      { to: "/reports", label: "Reports", icon: ChartLine, group: "Books" },
      { to: "/accounting-export", label: "Accounting Export", icon: FileSpreadsheet, group: "Books",
        perm: ["Folio Ledger Entry", "export_books"] },
      { to: "/settings/finance", label: "Settings", icon: SettingsIcon, group: "Books",
        roles: ["Finance", "Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: [
      "/billing/", "/cashier/", "/ledgers", "/receivables", "/folio-history",
      "/end-of-day", "/night-audit", "/reason-codes", "/transaction-codes",
      "/voids-allowances", "/balance-sheet", "/allowances",
    ],
  },
  {
    id: "booking-engine",
    name: "Booking Engine",
    icon: Globe,
    tint: APP_TILE,
    description: "Manage direct booking setup, property profile, photo gallery, FAQs, and SEO rules.",
    roles: ["Revenue Manager", "Hotel Admin", "System Manager", "Administrator"],
    items: [
      { to: "/booking-settings/profile", label: "Hotel Profile", icon: Home },
      { to: "/booking-settings/amenities", label: "Amenities", icon: ClipboardList },
      { to: "/booking-settings/photos", label: "Photos", icon: Camera },
      { to: "/booking-settings/policies", label: "Policies", icon: ScrollText },
      { to: "/booking-settings/payments", label: "Payments", icon: Receipt },
      { to: "/booking-settings/faq", label: "FAQ", icon: HelpCircle },
      { to: "/booking-settings/seo", label: "SEO", icon: Search },
      { to: BOOKING_LINK_PAGE, label: "Booking links", icon: Link2 },
      { to: "/settings/booking-engine", label: "Settings", icon: SettingsIcon,
        roles: ["Revenue Manager", "Hotel Admin", "System Manager", "Administrator"] },
    ],
    extraPrefixes: ["/booking-settings"],
  },
  {
    id: "admin",
    name: "Admin",
    icon: SettingsIcon,
    tint: APP_TILE,
    description: "Settings, staff and access, rooms, audit and the Marketplace.",
    roles: ["Hotel Admin", "System Manager", "Administrator"],
    // every other settings page belongs here unless a module app claims it
    extraPrefixes: ["/settings"],
    items: [
      { to: "/settings/general", label: "Settings", icon: SettingsIcon },
      { to: "/health", label: "System Health", icon: HeartPulse },
      // the setup trio, in the order you set a property up
      { to: "/floors", label: "Floors", icon: Layers,
        keywords: ["Floor order", "Storeys", "Levels"] },
      { to: "/room-types", label: "Room Types", icon: LayoutGrid },
      { to: "/rooms", label: "Rooms", icon: BedDouble,
        keywords: ["Add rooms", "Room setup", "Floors", "Room numbers"] },
      { to: "/unit-owners", label: "Unit owners", icon: Building2,
        keywords: ["Owner", "Landlord", "Owner login", "Owner portal"] },
      { to: "/activity", label: "Activity Log", icon: ScrollText },
      { to: "/marketplace", label: "Marketplace", icon: Store },
      {
        to: "/developers",
        label: "Developers",
        icon: Code2,
        roles: ["System Manager", "Administrator"],
      },
      {
        to: "/go-live",
        label: "Go-live Import",
        icon: FileUp,
      },
      {
        to: "/setup",
        label: "New Property",
        icon: Plus,
        roles: ["System Manager", "Administrator"],
      },
      { to: "/settings/staff", label: "Staff & Access", icon: UserCog },
      { to: "/finish-setup", label: "Finish setup", icon: ListChecks, keywords: ["onboarding", "checklist", "getting started", "setup wizard"] },
      {
        href: `${DESK}/app/build`,
        label: "Frappe Desk",
        icon: ExternalLink,
        roles: ["Administrator", "System Manager"],
      },
    ],
  },
  {
    id: "unit-owners",
    name: "My units",
    icon: Building2,
    tint: APP_TILE,
    description: "Occupancy, bookings and revenue for the units you own.",
    roles: ["Owner"],
    always: true,
    items: [
      { to: "/unit-owners", label: "My units", icon: Building2,
        keywords: ["Owner portal", "My units", "Occupancy"] },
    ],
  },
]

/** Which app owns a path? Longest matching item route wins; "/" only exact.
 *  A page listed in two apps (End of Day, Room Types) belongs to
 *  the first one *among* the apps given - pass the user's visible apps so
 *  the page opens inside an app they can actually see. */
export function appForPath(pathname: string, among: AppDef[] = APPS, keep?: string): AppDef {
  const pool = among.length ? among : APPS
  // The app you are in stays put: a page it lists (Rooms from Housekeeping,
  // Reports from Finance) or a drill-in (a folio, a GRC, a guest) opens
  // inside it. Only another app's own menu page switches apps.
  const kept = keep ? pool.find((a) => a.id === keep) : undefined
  if (kept) {
    const owns = (a: AppDef) =>
      [...a.items.filter((i) => i.to).map((i) => i.to!), ...(a.extraPrefixes ?? [])].some(
        (p) => (p === "/" ? pathname === "/" : pathname === p || pathname.startsWith(p.endsWith("/") ? p : p + "/")),
      )
    if (owns(kept)) return kept
    const menuApp = pool.find((a) => a.items.some((i) => i.to === pathname))
    return menuApp ?? kept
  }
  let best: { app: AppDef; len: number } | null = null
  for (const app of pool) {
    const prefixes = [
      ...app.items.filter((i) => i.to).map((i) => i.to!),
      ...(app.extraPrefixes ?? []),
    ]
    for (const p of prefixes) {
      const hit =
        p === "/" ? pathname === "/" : pathname === p || pathname.startsWith(p + "/") || pathname.startsWith(p)
      if (hit && (!best || p.length > best.len))
        best = { app, len: p.length }
    }
  }
  return best?.app ?? APPS[0]
}

/** A page of the property's country pack (kamra.localization.desk_pages):
 *  Uruguay's pending invoices. It lives outside this app - a link, opened in
 *  a new tab. */
export interface DeskPage {
  label: string
  url: string
  roles?: string[]
}

/** The apps with the pack's pages at the end of Front Desk, before its
 *  Settings. The registry itself is never changed. */
export function withDeskPages(apps: AppDef[], pages?: DeskPage[]): AppDef[] {
  if (!pages?.length) return apps
  const extra: AppNavItem[] = pages.map((p) => ({
    href: p.url, label: p.label, icon: FileText,
    ...(p.roles?.length ? { roles: p.roles } : {}),
  }))
  return apps.map((app) => {
    if (app.id !== "front-desk") return app
    const settings = app.items.findIndex((i) => i.to?.startsWith("/settings/"))
    const at = settings < 0 ? app.items.length : settings
    return { ...app, items: [...app.items.slice(0, at), ...extra, ...app.items.slice(at)] }
  })
}

/** The apps this user can reach: their roles must allow it AND the
 *  property must actually run it. Roles alone were never enough - Front
 *  Desk unlocks both F&B and Banquets, so a serviced-apartment operator
 *  had no way to not see them. */
/** With the property's pack pages (from its locale unless given) - the
 *  sidebar and the command palette read this. Shaped last by the property's
 *  desk panel (lib/deskPanel.ts), which only removes. */
export function visibleApps(roles: string[], modules?: string[], can: Can = null,
  deskPages: DeskPage[] | undefined = locale().desk_pages): AppDef[] {
  const all = withDeskPages(APPS, deskPages)
  const shown = all.filter(
    (a) =>
      hasPerm(can, roles, "Property", appPerm(a.id), a.roles) &&
      (!modules?.length || modules.includes(a.id)),
  )
  return shapeApps(shown, all, roles, (item) => itemVisible(item, roles, can))
}

/** For a link inside a screen: does its page show for this user, or does
 *  the property's desk panel leave it out? */
export function usePathShown(): (to: string) => boolean {
  // a panel mounted on its own (RoomDrawer in a test page) has no session:
  // no roles - the profile-less rule, and no panel at all leaves Kamra as is
  let roles: string[] = []
  try {
    roles = useAuth().roles
  } catch {
    /* outside AuthProvider */
  }
  return (to) => !pathHidden(to, roles, withDeskPages(APPS, locale().desk_pages))
}

/** For a link inside a screen to another menu page: is that page in a menu of
 *  this user? Stricter than usePathShown, which without a profile lets
 *  through what any profile lists, with or without the role. */
export function useInMenu(): (to: string) => boolean {
  let roles: string[] = []
  let can: Can = null
  try {
    ;({ roles, can } = useAuth())
  } catch {
    /* outside AuthProvider */
  }
  return (to) =>
    visibleApps(roles, undefined, can).some((a) => a.items.some((i) => i.to === to && itemVisible(i, roles, can)))
}

/** For the bell: the addresses the property's desk panel leaves out of this
 *  user's menu (deskPanel.hiddenRoutes), read on every render as usePathShown
 *  does, so the shell's re-render once the locale lands brings them. */
export function useHiddenRoutes(): { hide: string[]; keep: string[] } | null {
  let roles: string[] = []
  try {
    roles = useAuth().roles
  } catch {
    /* outside AuthProvider */
  }
  return hiddenRoutes(roles, withDeskPages(APPS, locale().desk_pages))
}

/** The Property permission type that opens an app: app_front_desk, ... */
export const appPerm = (id: string) => `app_${id.replace(/-/g, "_")}`

/** Is this menu item for this user? Its permission, else its role list. */
export function itemVisible(item: AppNavItem, roles: string[], can: Can = null): boolean {
  if (item.to === "/assistant" && locale().ai_assistant === false) return false
  if (item.perm) return hasPerm(can, roles, item.perm[0], item.perm[1], item.roles)
  if (item.anyPerm) return item.anyPerm.some(([doctype, ptype]) => hasPerm(can, roles, doctype, ptype, item.roles))
  return !item.roles || item.roles.some((r) => roles.includes(r))
}

/** A connected app from the App Registry (kamra.apps.my_apps): an add-on on
 *  its own site, paired in Marketplace. The server already filtered it to
 *  the roles its manifest names. */
export interface ConnectedApp {
  app_id: string
  name: string
  icon?: string | null
  url: string
}

/** The connected apps this person may open. Empty until it answers, and on
 *  any error: the built-in apps never wait on it. */
export function useConnectedApps(): ConnectedApp[] {
  const [apps, setApps] = useState<ConnectedApp[]>([])
  useEffect(() => {
    let live = true
    call<ConnectedApp[]>("kamra.apps.my_apps")
      .then((rows) => live && setApps(rows ?? []))
      .catch(() => undefined)
    return () => {
      live = false
    }
  }, [])
  return apps
}
