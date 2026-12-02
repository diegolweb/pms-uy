"""Connect a number that already lives in the WhatsApp Business app on the
hotel's phone (coexistence, Embedded Signup v4): the desk keeps answering
from the phone, Kamra answers too, and each reply from the phone pauses the
assistant (whatsapp._handle_echoes).

The signup page is /whatsapp_connect (kamra/www). The browser gets a one-use
code and the WhatsApp Business account id from Meta's popup; everything else
happens here, server to server, with the Meta app's secret and the business
token never leaving the site. Coexistence needs the Meta app to be a Tech
Provider (business verification and app review); docs-site/whatsapp.md.

Site configuration (bench set-config): kamra_whatsapp_app_id,
kamra_whatsapp_app_secret, kamra_whatsapp_es_config_id (Facebook Login for
Business > Configurations) and kamra_whatsapp_verify_token (the webhook's).

All Meta round trips go through _graph so tests can intercept them.
"""

from __future__ import annotations

from datetime import datetime

import frappe
from frappe import _
from frappe.utils import get_url, now_datetime

from kamra import whatsapp
from kamra.authz import require_perm

CONF_KEYS = ("kamra_whatsapp_app_id", "kamra_whatsapp_app_secret", "kamra_whatsapp_es_config_id",
             "kamra_whatsapp_verify_token")


def _conf() -> frappe._dict:
	conf = frappe._dict({key: frappe.conf.get(key) for key in CONF_KEYS})
	if not all(conf.values()):
		frappe.throw(_("WhatsApp signup is not configured on this site"))
	return conf


def _graph(method: str, path: str, token: str | None, *, params: dict | None = None,
           json: dict | None = None) -> dict:
	"""One Graph API call; Meta's error message (cut to 300) when it says no."""
	import requests

	headers = {"Authorization": f"Bearer {token}"} if token else {}
	try:
		res = requests.request(method, f"{whatsapp.GRAPH_BASE}/{path}", params=params, json=json,
		                       headers=headers, timeout=15)
	except requests.RequestException as exc:
		# only the kind: requests puts the URL in its message, with the query
		# (client_secret, the app secret, the business token)
		frappe.throw(_("Meta did not answer: {0}").format(type(exc).__name__))
	try:
		body = res.json()
	except ValueError:
		body = {}
	if not 200 <= res.status_code < 300:
		error = body.get("error") if isinstance(body, dict) else None
		message = (error or {}).get("message") if isinstance(error, dict) else None
		# Meta's own error message only, never the raw body
		frappe.throw(_("Meta refused it: {0}").format(str(message or f"HTTP {res.status_code}")[:300]))
	return body if isinstance(body, dict) else {}


def exchange_code(code: str) -> str:
	"""The signup's one-use code for the business token (it does not expire
	by itself: automated actions without re-authenticating)."""
	conf = _conf()
	out = _graph("GET", "oauth/access_token", None, params={
		"client_id": conf.kamra_whatsapp_app_id, "client_secret": conf.kamra_whatsapp_app_secret,
		"code": code})
	token = out.get("access_token")
	if not token:
		frappe.throw(_("Meta gave no access token for the signup code."))
	return token


def phone_number(waba_id: str, token: str) -> dict:
	"""The account's number. Coexistence's signup does not say which: with
	several, the one on the WhatsApp Business app."""
	out = _graph("GET", f"{waba_id}/phone_numbers", token, params={
		"fields": "id,display_phone_number,verified_name,is_on_biz_app,platform_type"})
	numbers = out.get("data") or []
	if len(numbers) > 1:
		numbers = [n for n in numbers if n.get("is_on_biz_app")]
	if len(numbers) != 1:
		frappe.throw(_("Expected one phone number on the WhatsApp Business account, found {0}.").format(
			len(numbers)))
	return numbers[0]


def _connection(name: str):
	conn = frappe.get_doc("Channel Provider Connection", name)
	if not conn.waba_id:
		frappe.throw(_("The connection has no WhatsApp Business Account ID."))
	return conn


def subscribe_webhooks(connection: str) -> dict:
	"""Send this account's notifications to this site's webhook, whatever URL
	the Meta app has (production and a test number on dev, each to its own).
	For a hand-made connection too: bench execute ... --args '["<connection>"]'."""
	conn = _connection(connection)
	return _graph("POST", f"{conn.waba_id}/subscribed_apps",
	              conn.get_password("credentials", raise_exception=False), json={
		              "override_callback_uri": get_url("/api/method/kamra.whatsapp.webhook"),
		              "verify_token": conn.get_password("webhook_secret", raise_exception=False)})


def request_sync(connection: str) -> dict:
	"""Ask Meta for the app's contacts, then its chat history (the business
	agreed in the popup). Meta allows it once, within 24 hours of the signup;
	the answers come to the webhook (smb_app_state_sync, history)."""
	conn = _connection(connection)
	token = conn.get_password("credentials", raise_exception=False)
	ids = {}
	for sync_type in ("smb_app_state_sync", "history"):
		out = _graph("POST", f"{conn.external_account_id}/smb_app_data", token,
		             json={"messaging_product": "whatsapp", "sync_type": sync_type})
		ids[sync_type] = out.get("request_id")
	frappe.db.set_value("Channel Provider Connection", conn.name, "coexistence_synced_at", now_datetime())
	return ids


def token_expiry(token: str) -> datetime | None:
	"""When the business token expires; None = never. A token that expires
	leaves an Error Log with the date, so it is renewed in time."""
	conf = _conf()
	out = _graph("GET", "debug_token", None, params={
		"input_token": token,
		"access_token": f"{conf.kamra_whatsapp_app_id}|{conf.kamra_whatsapp_app_secret}"})
	expires = int((out.get("data") or {}).get("expires_at") or 0)
	if not expires:
		return None
	at = whatsapp._at(expires)
	frappe.log_error(title="WhatsApp token expires", message=f"The WhatsApp business token expires on {at}.")
	return at


@frappe.whitelist(methods=["POST"])
@require_perm("WhatsApp Message", "configure")
def complete(property: str, code: str, waba_id: str) -> dict:
	"""The signup page's one call, as soon as Meta's popup gave the code and
	the account: connect the number, subscribe the webhook, ask for the
	app's contacts and history."""
	conf = _conf()
	if not frappe.db.exists("Property", property):
		frappe.throw(_("Property not found."), frappe.DoesNotExistError)
	token = exchange_code(code)
	number = phone_number(waba_id, token)
	where = {"property": property, "channel": "WhatsApp", "provider": "Meta Business"}
	# the active one, else the one this property had (the name is fixed per property, channel, provider)
	name = (frappe.db.get_value("Channel Provider Connection", {**where, "active": 1})
	        or frappe.db.get_value("Channel Provider Connection", where))
	conn = (frappe.get_doc("Channel Provider Connection", name) if name
	        else frappe.new_doc("Channel Provider Connection"))
	digits = "".join(ch for ch in str(number.get("display_phone_number") or "") if ch.isdigit())
	conn.update({
		**where, "active": 1, "external_account_id": number["id"], "waba_id": waba_id,
		"phone_number": f"+{digits}" if digits else conn.get("phone_number"),
		"credentials": token, "app_secret": conf.kamra_whatsapp_app_secret,
		"webhook_secret": conf.kamra_whatsapp_verify_token,
		"token_expires_at": token_expiry(token),
	})
	conn.save(ignore_permissions=True)
	subscribe_webhooks(conn.name)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the number is connected even if the history request fails
	request_sync(conn.name)  # within 24 hours of the signup, or it has to be redone
	return {"connected": True, "phone_number": conn.phone_number,
	        "is_on_biz_app": bool(number.get("is_on_biz_app")), "history_requested": True}
