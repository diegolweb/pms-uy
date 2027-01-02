app_name = "kamra"
app_title = "Kamra"
app_publisher = "HeyKoala"
app_description = (
	"Open-source, AI-native hotel PMS — front desk, direct booking, "
	"housekeeping, folios and GST billing, with an MCP tool layer so AI "
	"agents can run the property."
)
app_email = "hello@kamrapms.com"
app_license = "apache-2.0"

# Branding shown in the Desk navbar, app switcher and marketplace listing.
app_logo_url = "/assets/kamra/kamra-mark.svg"
app_icon = "octicon octicon-home"
app_color = "#1E7B4F"

# The product UI is the React SPA at /kamra; surface it in the Apps launcher
# (and the /apps grid) so users land on it instead of the Desk.
add_to_apps_screen = [
	{
		"name": "kamra",
		"logo": "/assets/kamra/kamra-mark.svg",
		"title": "Kamra",
		"route": "/kamra",
	}
]

# Automated end-of-day: post room charges, flag no-shows, per property.
scheduler_events = {
	"cron": {
		"0 * * * *": [
			"kamra.channel_manager.push_all_ari",
			# custom reports with Daily/Weekly email schedule
			"kamra.custom_reports.run_scheduled_custom_reports",
			# online exchange rates for the business date (off unless a
			# property turns on fx_auto_fetch; only fills missing rates)
			"kamra.ledger.auto_fetch_exchange_rates",
			# WhatsApp photos not copied when they came in: Meta keeps them a week
			"kamra.whatsapp.keep_missed_images",
		],
		# 09:00 - send self check-in links to upcoming arrivals, for properties
		# that turned the setting on (a plain automation, not an agent)
		# (and company payment reminders, off unless a property turns them on)
		"0 9 * * *": ["kamra.prearrival.run_prearrival_outreach",
		              "kamra.statements.run_payment_reminders"],
		# 07:00 on the site's clock (System Settings > Time Zone) - the occupied
		# rooms whose guest stays tonight turn Dirty, for housekeeping to go
		"0 7 * * *": ["kamra.housekeeping.dirty_occupied_rooms"],
		# Mondays - nights on sale that no season prices
		"0 9 * * 1": ["kamra.seasons.warn_missing_seasons"],
		# every 15 min - escalate overdue housekeeping tasks up the ladder;
		# also release expired Held / Pending Payment reservations (ADR-006)
		# and, past the property's release time, today's non-guaranteed
		# arrivals (no-show policy, off unless a release time is set)
		# also close the day: the night audit runs per property at its own
		# night_audit_time on its own clock (default 03:00), one date a tick
		"*/15 * * * *": [
			"kamra.folio.nightly_audit_all_properties",
			"kamra.housekeeping.escalate_overdue_tasks",
			"kamra.reservation_state.expire_holds",
			# payment links nobody sent, and platform guests' links that expired
			"kamra.link_watch.run",
			# group blocks past their cutoff give unpicked rooms back to sale
			"kamra.group_blocks.release_expired_blocks",
			"kamra.no_show.release_non_guaranteed_arrivals",
			# properties that check arrivals in / departures out by themselves
			# (off unless a property turns it on)
			"kamra.auto_stay.run_auto_stays",
			# day-use past planned ETD → front-desk bell once per stay
			"kamra.day_use.alert_overdue_day_use",
		],
		# 08:30 - the banquet team's morning list: follow-ups gone quiet,
		# tentative holds about to lapse, payments due, event orders missing
		"30 8 * * *": ["kamra.banquet.run_banquet_reminders"],
		# 04:15 - wipe the public demo so it cannot be used as a live PMS
		# (no-op unless kamra_demo_mode is on and the site is a playground)
		"15 4 * * *": ["kamra.scripts.reset_demo.scheduled"],
		# 03:30 - storage limitation (DPDP s.8(7)): erase guests idle past
		# their property's retention period
		"30 3 * * *": ["kamra.privacy.apply_retention",
		               # recreation memberships past their last day (#632)
		               "kamra.recreation.expire_memberships"],
		# 03:40 - the same for conversations: WhatsApp message text and AI
		# assistant chats past the property's message retention period
		"40 3 * * *": ["kamra.privacy.apply_message_retention",
		               # and the guest-messages assistant's drafts and hand-over summaries
		               "kamra.assistant_conversations.prune"],
		# 03:50 - finished kitchen print jobs (guest names on the ticket)
		# are kept a week for reprints, then dropped
		"50 3 * * *": ["kamra.printing.purge_old_jobs"],
		# 03:55 - bell notifications are kept 30 days, then dropped
		"55 3 * * *": ["kamra.notifications.purge_old"],
		# 04:45 - drop old kamrapms.com Hosting Enquiry leads (default 24 months;
		# Won / converted stays; site_config hosting_enquiry_retention_months)
		"45 4 * * *": ["kamra.hosting_enquiry_retention.purge_expired_hosting_enquiries"],
		# 06:00 and 18:00 - warm the GitHub latest-release cache for the update nag
		"0 6,18 * * *": ["kamra.health.poll_github_releases"],
		# 05:35 - the anonymous install heartbeat (#657); off in Settings,
		# or with KAMRA_TELEMETRY=0 / DO_NOT_TRACK=1 / kamra_telemetry: 0
		# ponytail: one fixed minute for every install; add jitter if the endpoint sees bursts
		"35 5 * * *": ["kamra.telemetry.send_heartbeat"],
		# every minute - outbound webhook retries that are due (backoff), and
		# a Channex booking-revisions pull per connection (catches a missed webhook)
		"* * * * *": ["kamra.webhooks.retry_due",
		              "kamra.channel_manager.enqueue_channex_pulls",
		              # the OTA guest-message index per Channex connection (channel_messages)
		              "kamra.channel_messages.enqueue_message_pulls",
		              # the ARI outbox: what waited for its batch window, pause or retry
		              "kamra.channel_ari.enqueue_ari_flushes",
		              # a guest message the assistant left 5 minutes in Auto rings the desk
		              "kamra.assistant_conversations.watch_pending",
		              # a change's holder link or payment past its time expires
		              # (kamra.assistant_changes; the booking is never touched)
		              "kamra.assistant_changes.expire_changes"],
		# 06:20 (03:20 in Montevideo on a UTC scheduler) - the ARI outbox's
		# nightly sweep: only differences (the day entering the 500-day
		# horizon, what a trigger missed); never a full sync on a timer
		"20 6 * * *": ["kamra.channel_ari.nightly_sweep"],
	},
}

# DPDP Rules: keep logs of access to personal data for at least one year
# (Frappe's own defaults are 30 and 90 days).
default_log_clearing_doctypes = {
	"Access Log": [365],
	"Activity Log": [365],
}

# Apps
# ------------------

required_apps = ["payments"]

# Localization packs by country (regional_overrides style). A future
# kamra_uae APP declares its own to claim "United Arab Emirates".
kamra_localization = {
	"India": "kamra.localization.india",
	"Indonesia": "kamra.localization.indonesia",
	"Thailand": "kamra.localization.thailand",
	"Malaysia": "kamra.localization.malaysia",
	"United Arab Emirates": "kamra.localization.uae",
	"Saudi Arabia": "kamra.localization.saudi",
	"Brazil": "kamra.localization.brazil",
	"Brasil": "kamra.localization.brazil",
	"Nicaragua": "kamra.localization.nicaragua",
	"Germany": "kamra.localization.germany",
	"Philippines": "kamra.localization.philippines",
}

# Served single-page app
# -----------------------
# The React front-end mounts at /kamra and owns all client-side routes
# (front desk, booking engine, housekeeping, self check-in). The `kamra` www
# page (kamra/www/kamra.py) serves the built shell with the CSRF token
# injected; every deep link falls through to it so browser refresh works.
update_website_context = "kamra.panel_language.sign_in_title"

website_route_rules = [
	{"from_route": "/kamra/<path:app_path>", "to_route": "kamra"},
]

# Clean, shareable guest URLs redirect into the SPA's routes.
website_redirects = [
	{"source": r"/book$", "target": "/kamra/book"},
	{"source": r"/book/(.*)", "target": r"/kamra/book/\1"},
	{"source": r"/stay$", "target": "/kamra/stay"},
	{"source": r"/stay/(.*)", "target": r"/kamra/stay/\1"},
	{"source": r"/hk$", "target": "/kamra/hk"},
	{"source": r"/checkin/(.*)", "target": r"/kamra/checkin/\1"},
	# Frappe password-reset emails land on /update-password?key=… — keep the key
	# and show Kamra's own set-password screen instead of Desk's HTML form.
	{
		"source": r"/update-password$",
		"target": "/kamra/update-password",
		"forward_query_parameters": True,
	},
]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "kamra",
# 		"logo": "/assets/kamra/logo.png",
# 		"title": "Kamra",
# 		"route": "/kamra",
# 		"has_permission": "kamra.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/kamra/css/kamra.css"
# app_include_js = "/assets/kamra/js/kamra.js"

# include js, css files in header of web template
# web_include_css = "/assets/kamra/css/kamra.css"
# web_include_js = "/assets/kamra/js/kamra.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "kamra/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "kamra/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "kamra.utils.jinja_methods",
# 	"filters": "kamra.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "kamra.install.before_install"
after_install = "kamra.install.after_install"
after_migrate = ["kamra.install.after_migrate"]

# Uninstallation
# ------------

# before_uninstall = "kamra.uninstall.before_uninstall"
# after_uninstall = "kamra.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "kamra.utils.before_app_install"
# after_app_install = "kamra.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "kamra.utils.before_app_uninstall"
# after_app_uninstall = "kamra.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "kamra.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "kamra.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# Guest has no property link, so Property User Permissions can't limit it;
# these apply Kamra's stay-history rule to Frappe's own REST, Desk and
# private file downloads too (see kamra.authz.guest_query_conditions).
# Every Kamra DocType linking a Property fails closed under the opt-in
# kamra_strict_property_scope site setting; with it off these add nothing.
_PROPERTY_SCOPED = (
	"Agent Action Log", "AI Assistant Settings", "Allowance Request", "Assistant Change Request",
	"Assistant Conversation",
	"Assistant Knowledge Entry",
	"Banquet Checklist Template",
	"Banquet Dish", "Banquet Function Task", "Banquet Menu",
	"Banquet Service Item", "Cancelled Invoice", "Cash Transfer", "Cashier", "Cashier Session", "Cashier Terminal",
	"Cashier Transaction", "Channel ARI Outbox", "Channel Manager Connection", "Channel Message Thread", "Channel Restriction",
	"Channel Provider Connection", "City Ledger Account", "City Ledger Entry",
	"Company Payment Request", "Copilot Conversation", "Credit Note", "Daily KPI Snapshot", "Discount Voucher",
	"ERPNext Sync Log",
	"Exchange Rate",
	"Exchange Transaction", "Experience", "External POS Charge", "Floor", "Folio", "Folio Ledger Entry",
	"Folio Reprint", "Group Booking", "Holiday Package", "Housekeeping Task", "Hurdle Rate",
	"Indicator Month", "Ingredient", "Ingredient Ledger Entry", "Ingredient Stock", "Kamra Custom Report", "Kamra Notification", "Kamra Notification Read", "Kitchen Printer",
	"Laundry Order", "Laundry Rate", "Lost And Found Item", "MCP OAuth Grant",
	"Meal Plan", "Menu Item", "Menu Modifier Group", "Menu Modifier Option", "Messaging Assistant Settings",
	"Night Audit Log", "Night Audit Run", "Outbound Webhook",
	"Outbound Webhook Delivery", "Payment Gateway Settings", "Payment Link Record",
	"Petty Cash Voucher", "POS Order", "POS Outlet", "POS Refund", "POS Table Reservation",
	"Print Job",
	"Proforma Folio", "Property Setting", "Rate Guardrail", "Rate Plan", "Rate Restriction",
	"Recreation Booking", "Recreation Customer", "Recreation Facility",
	"Recreation Membership", "Recreation Plan", "Recreation Therapist",
	"Recreation Treatment", "Recreation Visit",
	"Reservation",
	"Long Stay Discount", "Revenue Budget", "Room", "Room Block", "Room Discrepancy", "Room Type", "Season",
	"Security Deposit", "Sellable Unit", "Service Ticket", "Shift Handover", "SOP Template", "Ticket Event",
	"Tax Withheld", "Transaction Code", "Turnover Profile", "Unit Owner", "Vendor", "Vendor Bill", "Venue", "Venue Booking",
	"WhatsApp Message", "ZATCA Invoice", "ZATCA Settings",
)

# These hang from a channel connection and have no property field: they are
# scoped through their connection's property, with the strict scope off too
# (kamra.authz.connection_query_conditions).
_CONNECTION_SCOPED = ("Channel ARI State", "Channel Booking Revision", "Channel Room Mapping")

permission_query_conditions = {
	"Guest": "kamra.authz.guest_query_conditions",
	"Itinerary": "kamra.authz.itinerary_query_conditions",
	**{dt: "kamra.authz.property_query_conditions" for dt in _PROPERTY_SCOPED},
	**{dt: "kamra.authz.connection_query_conditions" for dt in _CONNECTION_SCOPED},
	# both apply (Frappe ANDs a doctype's conditions): chats stay their owner's
	"Copilot Conversation": ["kamra.authz.property_query_conditions",
	                         "kamra.authz.copilot_query_conditions"],
}

has_permission = {
	"File": "kamra.authz.file_has_permission",
	"Guest": "kamra.authz.guest_has_permission",
	"Itinerary": "kamra.authz.itinerary_has_permission",
	**{dt: "kamra.authz.property_has_permission" for dt in _PROPERTY_SCOPED},
	**{dt: "kamra.authz.connection_has_permission" for dt in _CONNECTION_SCOPED},
}

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	doctype: {
		"on_update": "kamra.realtime.notify",
		"after_insert": "kamra.realtime.notify",
		"on_trash": "kamra.realtime.notify",
	}
	for doctype in ("Reservation", "Folio", "Room", "Housekeeping Task",
	                "Venue Booking", "Group Booking", "POS Order",
	                "Service Ticket", "Laundry Order", "Agent Action Log")
}

# The notification bell (kamra.notifications): a short line for the module
# that should know, written next to the realtime ping. The bell itself
# re-fetches when a new Kamra Notification is pinged.
for _dt, _events in {
	"Folio": {"on_update": "on_folio_update"},
	"Housekeeping Task": {"after_insert": "on_housekeeping_task_insert",
	                      "on_update": "on_housekeeping_task_update"},
	"Ingredient Ledger Entry": {"after_insert": "on_ingredient_ledger_insert"},
	"Laundry Order": {"after_insert": "on_laundry_order_insert"},
	"POS Order": {"after_insert": "on_pos_order_insert",
	              "on_update": "on_pos_order_update"},
	"Rate Plan": {"on_update": "on_rate_plan_update"},
	"Room Type": {"on_update": "on_room_type_update"},
	"Season": {"after_insert": "on_season_change", "on_update": "on_season_change"},
	"Service Ticket": {"after_insert": "on_service_ticket_insert",
	                   "on_update": "on_service_ticket_update"},
	"Venue Booking": {"after_insert": "on_venue_booking_insert",
	                  "on_update": "on_venue_booking_update"},
}.items():
	for _event, _fn in _events.items():
		_have = doc_events.setdefault(_dt, {}).get(_event)
		doc_events[_dt][_event] = ([_have] if _have else []) + [f"kamra.notifications.{_fn}"]
# Money on a booking's guest bill that did not come through its open payment
# link closes that link (kamra.payments.on_folio_payment), after the two above.
_have = doc_events["Folio"]["on_update"]
doc_events["Folio"]["on_update"] = (
	([_have] if isinstance(_have, str) else list(_have or [])) + ["kamra.payments.on_folio_payment"])
doc_events["Kamra Notification"] = {"after_insert": "kamra.realtime.notify"}
doc_events["Version"] = {"before_insert": "kamra.authz.restricted_out_of_history"}

# Hooks an installed app may declare for the guest-messages assistant's
# changes to a booking (kamra.assistant_changes), each called after the
# commit with one dict and never with the guest's email or phone:
#   kamra_on_change_link    {property, request, reservation, kind, url,
#                            channel, conversation, whatsapp}: hand the holder
#                            the one-time link (to assistant_changes
#                            .holder_email, and by WhatsApp when `whatsapp`)
#   kamra_on_change_applied {property, request, reservation, kind}: tell the
#                            holder what changed
# The link's page is site config kamra_change_page_url ({lang}: es, pt, en).

# privacy.erase_guest ends with an `erase_guest` row: the guest-messages
# assistant's drafts and summaries of that guest's conversations go too
_have = doc_events["Agent Action Log"].get("after_insert")
doc_events["Agent Action Log"]["after_insert"] = (
	([_have] if isinstance(_have, str) else list(_have or []))
	+ ["kamra.assistant_conversations.on_action_log"])
# ...and the knowledge proposals that came from them (before the clean-up
# above deletes the WhatsApp conversations they point to)
_have = doc_events["Agent Action Log"].get("before_insert")
doc_events["Agent Action Log"]["before_insert"] = (
	([_have] if isinstance(_have, str) else list(_have or []))
	+ ["kamra.assistant_knowledge.on_erase_guest"])
del _have

# A reservation booked/modified/cancelled moves availability, so fan the new
# numbers out to the channel manager (Pipeline 1). Runs alongside the realtime
# notify; best-effort and after-commit so it never affects the booking itself.
# The same changes are offered to integrators as outbound webhooks
# (reservation.*, guest.checked_in/out): queued in the transaction, sent
# after commit (kamra.webhooks).
doc_events["Reservation"] = {
	"after_insert": ["kamra.realtime.notify",
	                 "kamra.channel_manager.on_reservation_change",
	                 "kamra.webhooks.on_reservation_insert",
	                 "kamra.notifications.on_reservation_insert"],
	"on_update": ["kamra.realtime.notify",
	              "kamra.channel_manager.on_reservation_change",
	              "kamra.webhooks.on_reservation_update",
	              "kamra.notifications.on_reservation_update",
	              "kamra.group_money.on_reservation_update",
	              # after it: the main room of a web booking of several rooms hands over (book_rooms)
	              "kamra.public_api.on_room_ended",
	              # after it: the last room cancelled, the group with it
	              "kamra.api.on_room_cancelled"],
	"on_trash": ["kamra.realtime.notify",
	             "kamra.channel_manager.on_reservation_change"],
}

# a module the property has turned off takes no new records through the API
# (its method, /api/resource, frappe.client): kamra.module_gate (HR-479b)
doc_events.setdefault("*", {})["before_insert"] = "kamra.module_gate.refuse_when_off"

# What moves availability or price queues an ARI change for the connections
# with an outbox (kamra.channel_ari: only changes, in ranges, under the
# provider's rate limit). Reservations go through on_reservation_change.
for _doctype in ("Season", "Rate Restriction", "Rate Plan", "Room Type", "Hurdle Rate", "Rate Guardrail",
                 "Room", "Room Block", "Channel Room Mapping", "Channel Restriction", "Property",
                 "Group Booking"):
	_events = doc_events.setdefault(_doctype, {})
	for _event in ("on_update", "after_insert", "on_trash"):
		_current = _events.get(_event) or []
		_events[_event] = ([_current] if isinstance(_current, str) else list(_current)) + [
			"kamra.channel_ari.on_ari_source_change"]
del _doctype, _events, _event, _current

# a unit added to (or moved between) unit types an owner holds joins
# that owner's scope at once (#639)
_room = doc_events.setdefault("Room", {})
for _event in ("after_insert", "on_update"):
	_current = _room.get(_event) or []
	_room[_event] = ([_current] if isinstance(_current, str) else list(_current)) + [
		"kamra.owners.on_room_change"]
del _room, _event, _current

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"kamra.tasks.all"
# 	],
# 	"daily": [
# 		"kamra.tasks.daily"
# 	],
# 	"hourly": [
# 		"kamra.tasks.hourly"
# 	],
# 	"weekly": [
# 		"kamra.tasks.weekly"
# 	],
# 	"monthly": [
# 		"kamra.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "kamra.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# A guest's ID scan is downloaded only by who sees it on screen.
extend_doctype_class = {"File": "kamra.authz.GuestFiles"}

# Overriding Methods
# ------------------------------
#
# Frappe's setup wizard writes settings and a System Manager user; on a Kamra
# site only a System Manager may call it (see kamra.setup_guard).
override_whitelisted_methods = {
	"frappe.desk.page.setup_wizard.setup_wizard.setup_complete":
		"kamra.setup_guard.setup_complete",
	"frappe.desk.page.setup_wizard.setup_wizard.initialize_system_settings_and_user":
		"kamra.setup_guard.initialize_system_settings_and_user",
	# only an administrator writes a free email from the hotel's mailbox
	"frappe.core.doctype.communication.email.make": "kamra.authz.make_communication",
	# Frappe's `get` does not ask who may read the fields it filters by
	"frappe.client.get": "kamra.authz.client_get",
	# Frappe's zip does not ask who may download each file (both its names)
	"frappe.core.api.file.zip_files": "kamra.authz.zip_files",
	"frappe.core.doctype.file.file.zip_files": "kamra.authz.zip_files",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "kamra.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Door lock connectors (kamra.door_lock). A vendor app adds its own:
# An app whose tax rules decide the rate of what is charged to a stay's account
# (kamra.api._resolve_charge_gst): each is called with property, charge_type,
# description, is_alcohol, rate (Kamra's), folio, reservation and posting_date,
# and returns the rate the line carries.
# kamra_charge_tax_rate = ["acme_kamra.tax.charge_rate"]
# An app that settles a stay's account its own way before a check-out without
# its sheet (kamra.checkout.settle_and_check_out: several at once from Today, the
# end of day, a whole group and the automatic one): each is called with the
# reservation's name inside that stay's savepoint, right before check_out; if
# the check-out is refused, what it posted is rolled back with it.
# kamra_before_auto_check_out = ["acme_kamra.cash.settle_before_check_out"]
# The same for every check-out (kamra.checkout.settle_elsewhere): called with the
# reservation's name right before its last nights are posted, and by the check-out
# sheet too, which rolls it back; it must not commit or call anybody outside that
# would keep a trace. Returns [{"by", "paid", "left", "in_credit", "after_card"}] for
# the sheet to say; "in_credit", the part of "left" that the bills of rooms already gone
# still show in the guest's favour: [(guest, amount)]; "after_card", of a stay its
# platform's virtual card pays, what of the guest's own money goes back once it is charged, and
# "card_charged", True when that card is charged already.
# kamra_before_check_out = ["acme_kamra.cash.settle_at_check_out"]
# An app that keeps its own record of money the desk took outside Kamra's bills
# (kamra.reservation_state.paid_outside_bills): each is called with the
# reservation's name and returns that money as a text for the desk ("US$300.00"),
# or "" when there is none. A hold with it is not released when its time to pay
# ends, and an arrival with it counts as guaranteed (kamra.no_show.is_guaranteed).
# kamra_paid_outside_bills = ["acme_kamra.cash.paid_outside"]
# The same, for many reservations at once (kamra.reservation_state.paid_outside_bills_of),
# for the Today board and the reservation drawer: each is called with a list of names
# and returns {reservation: {"whole": it settles all its own bill owes, whatever its
# amount; "amount": in the property's currency, what it paid beyond what it already
# settled on the bills and what of Kamra's own it includes, or None if not known now;
# "elsewhere", what it settled on the group's bill or another room's and "amount" still has, left out for the others;
# "slack": what may be missing of a group's bill without asking it; "card": True if
# it was the platform's virtual card, False if the guest's own money, None if it is
# still to ask; "paid", with "card" False, all it paid in the property's currency,
# settled on the bills or not, less what was given back; and with it "movement", the app's record of
# it, "currency" and "symbol" it was paid in, and "per", how much of that currency one of the
# property's is; with "card" True, "guest_paid", what the guest paid on the stay's bills of their
# own (not the app's lines, the card's nor the platform's), which pays first what the desk typed
# (channel_payments._typed_left), and "lines", the start of the idempotency keys of the lines it writes on the bills
# for it: a refund to the guest is never set against them (checkout._refund_sources); and, its amount in the property's
# currency known, "card_unspent", that amount less what it settled on the bills charged to the card and what was given
# back of its lines, with "card_slack", what is not said of it: less what the card still pays, what goes back to the card,
# as the stay's check-out says it, which the booking's page says too (channel_payments._card_back_said), and, charged in
# another currency than the property's, "card_currency", "card_symbol" and "card_per" (how much of it one of the
# property's is), the check-out's currency for it (channel_payments._card_back_text); of every one, "written", its
# amount as the desk wrote it ("US$200.00"), "written_amount", that in the property's currency (None if not known
# now; "written_slack", what the exchange may put on it) and "settled", what of it is on the bills already (or of
# Kamra's own it includes): the booking's page says its amount, and apart what it settles beyond it
# (channel_payments._written); of a loose one (no group nor virtual card) whose app knows what the stay owed
# when its amount was set, "upto", what it may still settle (that less what it settled: what the bill went up by
# since is asked), and "keeps" with "keeps_slack", what its money still covers (the least of that and its amount,
# less what it settled): what is left of it once the bill is settled is said beyond "keeps_slack"
# (channel_payments._loose_left_in_caja); of a group's room that pays its own nights, "upto" too, of its own bill
# (channel_payments._own_reach); of one that ended, cancelled or a no-show, "keeps" is all that came in less what the
# hotel kept and what was given back, with "movement", "per", "currency" and "symbol" for the desk to mark the rest; of a
# group, "left_there" (what is left of its amount, below 0 if it settled more; "record", the app's record of it) and "margin" (what the exchange may put
# on it), which say what the group's last check-out will leave (channel_payments._tell_groups_over), "on_others" when it
# settled bills of other rooms too and each room of the group pays its own, with "given_there", what was given back of it: what
# it lacks once its amount goes down is asked (channel_payments._short_for_others), "asked_at", {room: what of that is
# written on its bill already, its check-out opened} (channel_payments._paid_outside), and, once nobody of
# the group is to come or in, "ended": {"on": the room that tells it, "amount", "text", "by", "movement"}; of one with a live invoice, "invoiced": {"amount": what it is for, less its
# credit notes, in the property's currency; "slack": what the exchange may put on it; "text": as the invoice has it},
# which the price box says when a lower price leaves the stay under it (api._invoiced_beyond); without "upto" it settles all the bill owes; "by", where it was recorded ("Cash book CB-00012"), which the booking's page and
# the Today board say (channel_payments.paid_outside_shown)}} for those with such money.
# With it, a stay paid that way is not asked for it again before it leaves, and, once the virtual
# card is charged, what of it goes back to the guest is said until the app records it was given
# back (channel_payments._paid_outside). Called with `ask=True` too (a link and the booking's
# «Pago»: one stay, as its check-out): then "amount" is worked out even if what it needs is not at
# hand (an exchange rate kept for a while), as the check-out does, rather than None.
# kamra_paid_outside_bills_of = ["acme_kamra.cash.paid_outside_of"]
# The stays of a property (called with its name) whose guest may still be owed some of that
# money, card False, once the virtual card is charged, or whose loose movement ("upto") may have more than the stay
# costs now: the Today board works them out besides its candidates, as their bills may be at zero
# (reservation_state.paid_outside_to_give_back), and says only those with something left.
# kamra_paid_outside_to_give_back = ["acme_kamra.cash.to_give_back"]
# Whether the guest of a stay (called with its name and with what its bills have from cards whose digits are
# known, in the property's currency) paid it, outside Kamra's bills, with another card of their own - never the
# platform's virtual card, nor that same money recorded again - and still has not had it all back: the
# registration card then declares it (kamra.guest_card).
# kamra_guest_card_outside = ["acme_kamra.cash.guests_card"]
# An app that knows where the rates Kamra fetched come from (kamra.ledger.rate_origin):
# each is called with the property and {"currency", "rate", "rate_date"} of the rate in
# use, once per answer of rate_to_show and folio_in_currency, and by list_exchange_rates
# for one kept from an earlier day (a typed one is never asked), and returns {"source": "ECB", "date": "2026-12-18"} when that rate is the
# source's quote of that day, or None. The desk then says «ECB rate of 18/12/2026»
# instead of the business date it is kept for.
# kamra_rate_origin = ["acme_kamra.fx.rate_origin"]
# An app that settles a No Show's fee its own way (kamra.folio.apply_no_show):
# each is called with the reservation's name once the fee is posted; the status
# is written directly, so the Reservation's doc events do not run.
# kamra_after_no_show = ["acme_kamra.cash.settle_no_show"]
# An app that keeps something of a guest outside Kamra's own records
# (kamra.privacy.erase_guest): each is called with guest, the alias that
# replaces their name and the list of their reservations, once Kamra erased its own
# (and, if it takes it, was: the Guest as it stood, to tell which records are theirs).
# kamra_guest_erased = ["acme_kamra.register.on_guest_erased"]
# An app built on Kamra whose functions refuse too a list or an object in a
# parameter annotated as text (kamra.text_args): its package.
# kamra_text_argument_apps = ["acme_kamra"]
# kamra_door_lock_adapters = {"acme": "acme_kamra.locks.AcmeAdapter"}
kamra_door_lock_adapters = {"manual": "kamra.door_lock.ManualAdapter"}

# Remote MCP + OAuth live at /mcp and /mcp/oauth/* (not the SPA).
page_renderer = ["kamra.mcp_http.MCPPageRenderer"]

# Request Events
# ----------------
# Preserve AioSell's Basic-auth header for the channel webhook before Frappe's
# own api-key auth rejects it (see kamra.channels.aiosell.preserve_webhook_auth).
before_request = [
	# a page with no session: the site's language, not the browser's
	"kamra.panel_language.use_site_language",
	# the panel's answers come in the language it is shown in, not the account's
	"kamra.panel_language.use_panel_language",
	"kamra.channels.aiosell.preserve_webhook_auth",
	# the public demo shows the maintenance page while it rebuilds
	"kamra.demo_guard.block_while_rebuilding",
	# a list or an object where a function takes a text (a filter instead of a name)
	"kamra.text_args.guard",
]
after_request = [
	"kamra.panel_language.maintenance_in_site_language",
	"kamra.mcp_http.after_request",
	# every service account call goes in the Agent Action Log
	"kamra.service_accounts.after_request",
]

# Job Events
# ----------
# before_job = ["kamra.utils.before_job"]
# a job made again after a lost race ends well (kamra.lost_race.job_goes_again)
after_job = ["kamra.lost_race.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

before_login = ["kamra.panel_language.at_sign_in"]

auth_hooks = [
	"kamra.mcp_http.authenticate",
	# a service account key reaches only its scoped endpoints (after the
	# key has been resolved to its user, before the endpoint runs)
	"kamra.service_accounts.enforce_scope",
]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

