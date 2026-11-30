"""
WhatsApp Business Cloud API client (Meta).

Each business connects its own WhatsApp Business number: its "phone number ID" and a permanent access token come from
the Meta developer dashboard. Messages are sent with one call to Meta's Graph API; Meta then reports each message's
progress (sent, delivered, read, failed) and the customer's replies to the business's webhook (whatsapp_api.py).

This file only talks to Meta. What to say, to whom and when are decided in whatsapp_rules.py and whatsapp_api.py.
"""

from __future__ import annotations

import frappe
import requests
from frappe import _

GRAPH_URL = "https://graph.facebook.com"
DEFAULT_VERSION = "v21.0"
REQUEST_TIMEOUT = 30


class WhatsAppError(Exception):
	"""WhatsApp refused a request or could not be reached. `code` is Meta's error number when it gave one."""

	def __init__(self, message: str, code=None):
		super().__init__(message)
		self.code = code


def _version(settings) -> str:
	version = (settings.get("api_version") or DEFAULT_VERSION).strip()
	return version if version.startswith("v") else f"v{version}"


def _token(settings) -> str:
	return settings.get_password("access_token", raise_exception=False) or ""


def _request(settings, method: str, path: str, **kwargs) -> dict:
	token = _token(settings)
	if not token:
		raise WhatsAppError(_("The WhatsApp access token is missing."), 190)
	url = f"{GRAPH_URL}/{_version(settings)}/{path}"
	try:
		response = requests.request(
			method, url, headers={"Authorization": f"Bearer {token}"}, timeout=REQUEST_TIMEOUT, **kwargs
		)
	except requests.exceptions.RequestException as e:
		raise WhatsAppError(_("Could not reach WhatsApp: {0}").format(str(e)))
	try:
		data = response.json()
	except ValueError:
		raise WhatsAppError(_("WhatsApp sent an unreadable reply ({0}).").format(response.status_code))
	error = data.get("error") if isinstance(data, dict) else None
	if error or not response.ok:
		error = error or {}
		details = (error.get("error_data") or {}).get("details")
		message = details or error.get("message") or str(response.status_code)
		raise WhatsAppError(_("WhatsApp: {0}").format(message), error.get("code"))
	return data


def send(settings, payload: dict) -> str:
	"""Send one message (see whatsapp_rules.template_message / text_message). Returns WhatsApp's id for it."""
	data = _request(settings, "POST", f"{settings.phone_number_id}/messages", json=payload)
	messages = data.get("messages") or []
	if not messages or not messages[0].get("id"):
		raise WhatsAppError(_("WhatsApp accepted the request but gave no message id."))
	return str(messages[0]["id"])


def phone_info(settings) -> dict:
	"""The connected number's own details: the number, the verified business name and its quality rating."""
	data = _request(
		settings,
		"GET",
		str(settings.phone_number_id),
		params={"fields": "display_phone_number,verified_name,quality_rating"},
	)
	return {
		"display_phone_number": data.get("display_phone_number") or "",
		"verified_name": data.get("verified_name") or "",
		"quality_rating": data.get("quality_rating") or "",
	}
