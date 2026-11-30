"""
The rules behind the WhatsApp connection, with no database and no network.

Every function takes plain values (text, numbers, dates, dicts) and returns plain results, so each rule can be tested
with a few lines of data. The database reads, the role checks and the calls to WhatsApp are in whatsapp_api.py and
whatsapp_client.py.

What is decided here
- how a phone number is written for WhatsApp (digits with the country code, 254712345678);
- the exact message bodies WhatsApp is sent (an approved template with its fill-in values, or a plain text reply);
- which customers are chased for an overdue balance, how often, and how many times (the reminder schedule);
- whether a message from WhatsApp really came from WhatsApp (the signature check) and what is inside it;
- which keyword a customer typed (STOP, START, BALANCE, HELP) and the wording of each automatic reply;
- which failures are worth trying again and which are not.

Why templates: WhatsApp only lets a business start a conversation with a pre-approved message (a "template"). Plain text
is allowed only as a reply, within 24 hours of the customer's last message. So receipts, reminders and order updates are
templates (their approved names are kept in the business's WhatsApp Settings), and the replies to a customer's own
message are plain text.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import date, timedelta

# --- kinds of message and their states (the values stored in WhatsApp Message Log) ----------------

RECEIPT = "Receipt"
REMINDER = "Payment reminder"
ORDER_UPDATE = "Order update"
TEST = "Test"
REPLY = "Reply"
INBOUND = "Inbound"

QUEUED, SENT, DELIVERED, READ, FAILED, RECEIVED = "Queued", "Sent", "Delivered", "Read", "Failed", "Received"
# A message only ever moves forward: a late "sent" report must not undo "read"
_RANK = {QUEUED: 0, SENT: 1, DELIVERED: 2, READ: 3}
_FROM_WHATSAPP = {"sent": SENT, "delivered": DELIVERED, "read": READ, "failed": FAILED}

# The names the business registers its templates under, unless it chooses its own
DEFAULT_TEMPLATES = {
	RECEIPT: "murzak_receipt",
	REMINDER: "murzak_payment_reminder",
	ORDER_UPDATE: "murzak_order_update",
}

# The wording to register with WhatsApp (Meta) for each template. {{1}}, {{2}}... are filled in at send time, in this
# order. Registered as category "Utility". The opt-out line is the template's footer, so every business message tells the
# customer how to stop them.
TEMPLATE_TEXT = {
	RECEIPT: {
		"body": (
			"Hello {{1}}, thank you for shopping at {{2}}. Receipt {{3}} for {{4}}. Balance still to pay: {{5}}."
		),
		"variables": ["customer name", "shop name", "receipt number", "total", "balance still to pay"],
	},
	REMINDER: {
		"body": (
			"Hello {{1}}, this is a friendly reminder from {{2}}. You have an unpaid balance of {{3}} "
			"({{4}}). {{5}}"
		),
		"variables": ["customer name", "shop name", "amount owed", "how late it is", "how to pay"],
	},
	ORDER_UPDATE: {
		"body": "Hello {{1}}, your order {{2}} from {{3}} is now {{4}}. {{5}}",
		"variables": ["customer name", "order number", "shop name", "order status", "tracking link or note"],
	},
}
TEMPLATE_FOOTER = "Reply STOP to stop these messages."

# --- reminder schedule defaults --------------------------------------------------------------------

DEFAULT_FIRST_AFTER_DAYS = 1  # the first reminder goes out this many days after the due date
DEFAULT_REPEAT_DAYS = 7  # then again this many days after the last one
DEFAULT_MAX_REMINDERS = 3  # and never more than this many for one stretch of owing
DEFAULT_SEND_HOUR = 9  # from this hour of the day (Kenya time), so nobody is messaged at night
LAST_SEND_HOUR = 20  # reminders are not sent from this hour (8 in the evening) until the next morning
MAX_REMINDER_LIMIT = 10
MAX_PARAM_LENGTH = 200

# What the "Meta" error codes mean for us. Tried again later only when it might work next time.
PERMANENT_CODES = {
	131026,  # the number is not on WhatsApp
	131030,  # the number is not allowed to receive messages from this account yet (test mode)
	131008,
	131009,  # a value is missing or the wrong shape
	132000,  # the number of values does not match the template
	132001,  # the template does not exist, or not in this language
	132005,
	132007,
	132012,
	132015,
	132016,  # the template text or values were refused
	470,  # the customer has not messaged in 24 hours (plain text refused)
	131047,  # the same, newer code
}
CONFIG_CODES = {
	0,
	10,
	100,
	190,
	200,
	368,
	131031,
	131042,
}  # the connection itself needs fixing: the key, the account
# anything else (rate limits, WhatsApp being down, no network) is worth trying again later


class WhatsAppProblem(ValueError):
	"""A request that cannot be used. `code` says why."""

	def __init__(self, code: str):
		super().__init__(code)
		self.code = code


# --- numbers and money -----------------------------------------------------------------------------


def normalize_number(raw, default_country: str = "254") -> str:
	"""
	A phone number as digits with the country code (254712345678), or '' when it cannot be a mobile number.

	Kenyan numbers may be written 0712 345 678, 712345678, +254 712 345 678 or 00254712345678. A number that already
	starts with another country code is kept as written (8 to 15 digits, which is what WhatsApp accepts).
	"""
	digits = re.sub(r"\D", "", str(raw or ""))
	if digits.startswith("00"):
		digits = digits[2:]
	if not digits:
		return ""
	if digits.startswith("0") and len(digits) == 10:
		digits = default_country + digits[1:]
	elif len(digits) == 9 and digits[0] in "17":
		digits = default_country + digits
	if digits.startswith("0") or not 8 <= len(digits) <= 15:
		return ""
	if digits.startswith("254") and not re.fullmatch(r"254[17]\d{8}", digits):
		return ""
	return digits


def money(value) -> str:
	"""KES 1,250 or KES 1,250.50: whole shillings are shown without cents."""
	try:
		amount = round(float(value or 0), 2)
	except (TypeError, ValueError):
		amount = 0.0
	text = f"{amount:,.2f}"
	return "KES " + (text[:-3] if text.endswith(".00") else text)


def clean_param(value, fallback: str = "-") -> str:
	"""
	A template fill-in value. WhatsApp refuses new lines, tabs and runs of spaces inside one, and empty values.
	"""
	text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
	return (text[:MAX_PARAM_LENGTH] or fallback).strip()


def lateness_text(days_overdue: int) -> str:
	"""How late a balance is, in words for the customer."""
	days = int(days_overdue or 0)
	if days <= 0:
		return "due now"
	return "1 day overdue" if days == 1 else f"{days} days overdue"


def payment_instructions(mpesa: dict | None, custom: str | None, account: str | None = None) -> str:
	"""
	How the customer can pay, in one line. The business's own wording wins; otherwise it is built from the M-Pesa settings
	(a Paybill with the account to quote, or a Till number); otherwise a plain request to pay at the shop.
	"""
	own = clean_param(custom, "")
	if own:
		return own
	mpesa = mpesa or {}
	code = clean_param(mpesa.get("shortcode"), "")
	if mpesa.get("is_active") and code:
		if (mpesa.get("shortcode_type") or "") == "BuyGoods":
			till = clean_param(mpesa.get("till_number") or code, "")
			return f"Pay by M-Pesa Till {till}."
		quote = f", account {clean_param(account, '')}" if clean_param(account, "") else ""
		return f"Pay by M-Pesa Paybill {code}{quote}."
	return "Please pay at the shop."


# --- the messages WhatsApp is sent -----------------------------------------------------------------


def template_message(to: str, name: str, language: str, values: list) -> dict:
	"""The body of a template message: the approved template's name and the values for its {{1}}, {{2}}..."""
	payload: dict = {
		"messaging_product": "whatsapp",
		"to": to,
		"type": "template",
		"template": {"name": name, "language": {"code": language or "en"}},
	}
	if values:
		payload["template"]["components"] = [
			{"type": "body", "parameters": [{"type": "text", "text": clean_param(v)} for v in values]}
		]
	return payload


def text_message(to: str, body: str) -> dict:
	"""A plain text message: only allowed as a reply, within 24 hours of the customer's own message."""
	return {
		"messaging_product": "whatsapp",
		"to": to,
		"type": "text",
		"text": {"preview_url": False, "body": str(body or "")[:4000]},
	}


def template_preview(name: str, values: list, kind: str) -> str:
	"""The words the customer will read, for the message log: the template's wording with the values put in."""
	text = TEMPLATE_TEXT.get(kind, {}).get("body") or f"[{name}]"
	for index, value in enumerate(values, start=1):
		text = text.replace("{{" + str(index) + "}}", clean_param(value))
	return text


def receipt_values(customer_name, shop, receipt, total, balance) -> list:
	return [customer_name or "Customer", shop, receipt, money(total), money(balance)]


def reminder_values(customer_name, shop, amount, days_overdue, how_to_pay) -> list:
	return [customer_name or "Customer", shop, money(amount), lateness_text(days_overdue), how_to_pay]


def order_update_values(customer_name, order, shop, status, note) -> list:
	return [customer_name or "Customer", order, shop, str(status or "").lower(), note or "Thank you."]


# --- the reminder schedule -------------------------------------------------------------------------


def reminder_due(
	days_overdue, sent_count, days_since_last, first_after, repeat_every, max_reminders
) -> str | None:
	"""
	None when a reminder should go out now, otherwise why not: `not_late_yet`, `limit_reached` or `waiting`.

	The first goes out `first_after` days after the due date; each next one `repeat_every` days after the last; and no more
	than `max_reminders` in all, so a customer is never pestered without end.
	"""
	if days_overdue < first_after:
		return "not_late_yet"
	if sent_count >= max_reminders:
		return "limit_reached"
	if sent_count == 0:
		return None
	if days_since_last is None or days_since_last >= repeat_every:
		return None
	return "waiting"


def in_sending_window(hour: int, send_hour: int) -> bool:
	"""
	Whether a reminder may be sent at this hour (0 to 23, Kenya time): from the business's chosen hour until 8 in the
	evening. A server that was down at nine still sends at noon, but never at eleven at night. A business that chooses a
	late hour gets that one hour.
	"""
	return send_hour <= hour < max(send_hour + 1, LAST_SEND_HOUR)


def reminder_settings(raw: dict) -> dict:
	"""The schedule from a business's settings, with sensible limits so a typing mistake cannot flood a customer."""

	def whole(value, default, low, high):
		try:
			number = int(value)
		except (TypeError, ValueError):
			return default
		return max(low, min(number, high))

	return {
		"first_after": whole(raw.get("reminder_first_after_days"), DEFAULT_FIRST_AFTER_DAYS, 0, 365),
		"repeat_every": whole(raw.get("reminder_repeat_days"), DEFAULT_REPEAT_DAYS, 1, 365),
		"max_reminders": whole(raw.get("reminder_max"), DEFAULT_MAX_REMINDERS, 1, MAX_REMINDER_LIMIT),
		"min_amount": max(0.0, float(raw.get("reminder_min_amount") or 0)),
	}


def cycle_key(company: str, kind: str, reference: str, *parts) -> str:
	"""The unique key that stops one message going out twice (two runs at once, a retry, a double tap)."""
	return "|".join([company, kind, str(reference), *[str(p) for p in parts]])


def plan_reminders(items: list[dict], today: date, history, opted_out: set[str], schedule: dict) -> dict:
	"""
	Who is reminded now, and who is left out and why.

	`items` come from overview_calc.overdue_customer_items: one per customer with `customer`, `name`, `mobile`, `amount`
	and `days_overdue`. `history(customer, since)` gives {"count", "last"} for the reminders already sent to that customer
	since that day (a new stretch of owing starts a new count). `opted_out` holds the numbers that sent STOP.

	Returns {"send": [...], "skipped": [{"customer", "name", "reason"}]}. Each item to send carries the number, the
	amount, the days overdue, the reminder's number (1 for the first), and the key that makes it go out only once.
	"""
	send, skipped = [], []
	for item in items:
		customer, name = item.get("customer"), item.get("name") or item.get("customer")
		number = normalize_number(item.get("mobile"))
		if not number:
			skipped.append({"customer": customer, "name": name, "reason": "no_number"})
			continue
		if number in opted_out:
			skipped.append({"customer": customer, "name": name, "reason": "opted_out"})
			continue
		amount = float(item.get("amount") or 0)
		if amount < schedule["min_amount"] or amount <= 0:
			skipped.append({"customer": customer, "name": name, "reason": "too_small"})
			continue
		late = int(item.get("days_overdue") or 0)
		since = today - timedelta(days=late)
		seen = history(customer, since) or {}
		count = int(seen.get("count") or 0)
		last = seen.get("last")
		days_since = (today - last).days if last else None
		why_not = reminder_due(
			late,
			count,
			days_since,
			schedule["first_after"],
			schedule["repeat_every"],
			schedule["max_reminders"],
		)
		if why_not:
			skipped.append({"customer": customer, "name": name, "reason": why_not})
			continue
		send.append(
			{
				"customer": customer,
				"name": name,
				"number": number,
				"amount": round(amount, 2),
				"days_overdue": late,
				"reminder_number": count + 1,
				"cycle_start": since.isoformat(),
			}
		)
	return {"send": send, "skipped": skipped}


# --- messages that arrive from WhatsApp -------------------------------------------------------------


def verify_signature(app_secret: str | None, body: bytes | None, header: str | None) -> bool:
	"""
	True when WhatsApp's signature matches the body: HMAC-SHA256 of the raw body with the app secret, sent as
	`sha256=<hex>`. Without the secret nothing can be proved, so the answer is False.
	"""
	if not app_secret or body is None or not header or not header.startswith("sha256="):
		return False
	expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected, header[len("sha256=") :].strip())


def parse_webhook(payload: dict | None) -> dict:
	"""
	What WhatsApp reported, in plain form: {"phone_number_ids": set, "statuses": [...], "messages": [...]}.

	A status is {"id", "status", "recipient", "error_code", "error_text"}; a message is {"id", "from", "name", "type",
	"text"}. Anything that does not look right is left out rather than guessed at.
	"""
	statuses, messages, numbers = [], [], set()
	for entry in (payload or {}).get("entry") or []:
		for change in (entry or {}).get("changes") or []:
			value = (change or {}).get("value") or {}
			meta = value.get("metadata") or {}
			if meta.get("phone_number_id"):
				numbers.add(str(meta["phone_number_id"]))
			names = {
				str(c.get("wa_id")): ((c.get("profile") or {}).get("name") or "")
				for c in value.get("contacts") or []
				if isinstance(c, dict)
			}
			for status in value.get("statuses") or []:
				mapped = _FROM_WHATSAPP.get(str(status.get("status") or "").lower())
				if not (status.get("id") and mapped):
					continue
				error = (status.get("errors") or [{}])[0] or {}
				statuses.append(
					{
						"id": str(status["id"]),
						"status": mapped,
						"recipient": str(status.get("recipient_id") or ""),
						"error_code": error.get("code"),
						"error_text": str(error.get("title") or error.get("message") or "")[:300],
					}
				)
			for message in value.get("messages") or []:
				if not (message.get("id") and message.get("from")):
					continue
				sender = str(message["from"])
				messages.append(
					{
						"id": str(message["id"]),
						"from": sender,
						"name": names.get(sender, ""),
						"type": str(message.get("type") or ""),
						"text": str((message.get("text") or {}).get("body") or "")[:1000]
						if message.get("type") == "text"
						else "",
					}
				)
	return {"phone_number_ids": numbers, "statuses": statuses, "messages": messages}


def moves_forward(current: str | None, new: str) -> bool:
	"""Whether a reported state should replace the stored one. Failed always counts unless the message was delivered."""
	if new == FAILED:
		return current not in (DELIVERED, READ)
	if new not in _RANK:
		return False
	return _RANK.get(current or QUEUED, 0) < _RANK[new]


# --- what a customer types back --------------------------------------------------------------------

_STOP = {"stop", "unsubscribe", "optout", "opt out", "cancel", "end", "quit"}
_START = {"start", "subscribe", "unstop", "resume"}
_BALANCE = {"balance", "bal", "statement", "owe", "how much"}
_HELP = {"help", "menu", "hi", "hello"}


def parse_keyword(text) -> str | None:
	"""stop, start, balance or help when the whole message is that word (case, spaces and punctuation ignored)."""
	cleaned = re.sub(r"[^a-z ]", "", str(text or "").lower()).strip()
	cleaned = re.sub(r"\s+", " ", cleaned)
	for word, names in (("stop", _STOP), ("start", _START), ("balance", _BALANCE), ("help", _HELP)):
		if cleaned in names:
			return word
	return None


def stop_reply(shop: str) -> str:
	return f"You will no longer get messages from {shop}. Reply START if you change your mind."


def start_reply(shop: str) -> str:
	return f"Thank you. You will get messages from {shop} again."


def help_reply(shop: str) -> str:
	return f"Hello from {shop}. Reply BALANCE to see what you owe, or STOP to stop our messages."


def balance_reply(shop: str, name: str, amount, how_to_pay: str) -> str:
	if float(amount or 0) <= 0:
		return f"Hello {name}, you owe {shop} nothing. Thank you."
	return f"Hello {name}, your balance with {shop} is {money(amount)}. {how_to_pay}"


def unknown_number_reply(shop: str) -> str:
	return f"Hello from {shop}. We could not find an account for this number. Please ask us at the shop."


# --- failures --------------------------------------------------------------------------------------


def error_class(code) -> str:
	"""`permanent` (this message will never work), `config` (the connection needs fixing) or `retry` (try again later)."""
	try:
		number = int(code)
	except (TypeError, ValueError):
		return "retry"
	if number in PERMANENT_CODES:
		return "permanent"
	if number in CONFIG_CODES:
		return "config"
	return "retry"


def settings_problem(settings: dict) -> str | None:
	"""Why a business cannot switch WhatsApp on yet, in words for the owner; None when it can."""
	if not str(settings.get("phone_number_id") or "").strip():
		return "Add the WhatsApp phone number ID."
	if not settings.get("has_token"):
		return "Add the access token."
	if not settings.get("has_secret"):
		return "Add the app secret, so messages from WhatsApp can be checked."
	return None
