"""
WhatsApp for the till: receipts, payment reminders, online-order updates and automatic answers.

Each business connects its own WhatsApp Business number (Settings > WhatsApp). The app then sends, without anyone having
to open WhatsApp:
  - a receipt to a named customer after a sale;
  - a reminder to a customer whose credit sale is overdue, again after a few days, up to a limit the business sets;
  - a message to an online-store customer when their order moves;
and answers a customer who texts BALANCE (what they owe and how to pay), STOP or START.

Every message is first recorded in "WhatsApp Message Log" under a unique key, and only the process that recorded it
sends it, so a retry, a double tap or two workers at once can never send the same message twice. The log doubles as the
list the till shows, and WhatsApp's own reports (sent, delivered, read, failed) update it through the webhook.

Customers who send STOP are never messaged again (until they send START). WhatsApp only lets a business start a
conversation with an approved template, so the wording the business registers with Meta must match whatsapp_rules.py
(docs/WHATSAPP.md has the exact text).

Settings and sending: get_whatsapp_settings, save_whatsapp_settings, test_whatsapp, preview_reminders,
send_receipt, send_reminder, list_whatsapp_messages. Meta's side: whatsapp_webhook. Background: run_hourly.
"""

from __future__ import annotations

import json
import secrets

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, cint, flt, getdate, now, now_datetime
from werkzeug.wrappers import Response

from murzak_pos.api import overview_calc, whatsapp_client
from murzak_pos.api import whatsapp_rules as rules
from murzak_pos.api.access_control import CREDIT_ROLES, ensure_record_access, require_any_role
from murzak_pos.api.payment_gateway_common import (
	get_callback_base_url,
	new_callback_token,
	require_gateway_admin,
	resolve_company,
)
from murzak_pos.api.whatsapp_client import WhatsAppError

SETTINGS = "WhatsApp Settings"
LOG = "WhatsApp Message Log"
OPT_OUT = "WhatsApp Opt Out"
MASK = "***"
SECRET_FIELDS = ("access_token", "app_secret")
# The fields a business may change through save_whatsapp_settings
EDITABLE_FIELDS = (
	"enabled",
	"phone_number_id",
	"business_account_id",
	"api_version",
	"send_receipts",
	"send_reminders",
	"send_order_updates",
	"auto_reply",
	"reminder_first_after_days",
	"reminder_repeat_days",
	"reminder_max",
	"reminder_min_amount",
	"send_hour",
	"payment_instructions",
	"template_language",
	"template_receipt",
	"template_reminder",
	"template_order_update",
)
MAX_REMINDERS_PER_RUN = 200
WALK_IN = "Walk-in Customer"
SALE_DOCUMENTS = (("Sales Invoice", False), ("POS Invoice", True))
# The test message WhatsApp gives every new number, so a connection can be proved before any template is approved
TEST_TEMPLATE, TEST_LANGUAGE = "hello_world", "en_US"
CONFIG_FAILURE_PAUSE_SECONDS = 6 * 60 * 60


# --- settings -------------------------------------------------------------------------------------


def ensure_settings(company: str) -> str:
	"""The business's WhatsApp settings, made (switched off) if it has none. Safe to run again."""
	if frappe.db.exists(SETTINGS, company):
		return company
	doc = frappe.get_doc(
		{
			"doctype": SETTINGS,
			"company": company,
			"verify_token": secrets.token_urlsafe(16),
			"callback_token": new_callback_token(),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _settings_doc(company: str):
	return frappe.get_doc(SETTINGS, company) if frappe.db.exists(SETTINGS, company) else None


def webhook_url(token: str) -> str:
	return f"{get_callback_base_url()}/api/method/murzak_pos.api.whatsapp_api.whatsapp_webhook?t={token}"


def _public(doc) -> dict:
	"""What the settings screen may see. A saved key is never sent back, only that one is saved."""
	data = {field: doc.get(field) for field in EDITABLE_FIELDS}
	data["company"] = doc.company
	for field in SECRET_FIELDS:
		data[field] = MASK if doc.get_password(field, raise_exception=False) else ""
	data.update(
		{
			"webhook_url": webhook_url(doc.callback_token),
			"verify_token": doc.verify_token,
			"last_tested_on": str(doc.last_tested_on or ""),
			"last_test_result": doc.last_test_result or "",
			"templates": {
				kind: {"name": doc.get(field), **rules.TEMPLATE_TEXT[kind]}
				for kind, field in (
					(rules.RECEIPT, "template_receipt"),
					(rules.REMINDER, "template_reminder"),
					(rules.ORDER_UPDATE, "template_order_update"),
				)
			},
			"template_footer": rules.TEMPLATE_FOOTER,
		}
	)
	return data


@frappe.whitelist()
def get_whatsapp_settings(company: str | None = None) -> dict:
	require_gateway_admin()
	company = resolve_company(company)
	ensure_settings(company)
	return {"success": True, "data": _public(frappe.get_doc(SETTINGS, company))}


@frappe.whitelist(methods=["POST"])
def save_whatsapp_settings(settings, company: str | None = None) -> dict:
	"""Save the connection and the choices. A secret sent as "***" (or empty) stays as it was saved."""
	require_gateway_admin()
	company = resolve_company(company)
	if isinstance(settings, str):
		settings = json.loads(settings or "{}")
	ensure_settings(company)
	doc = frappe.get_doc(SETTINGS, company)
	for field in EDITABLE_FIELDS:
		if field in settings:
			doc.set(field, settings[field])
	for field in SECRET_FIELDS:
		value = (settings.get(field) or "").strip()
		if value and value != MASK:
			doc.set(field, value)
	doc.save(ignore_permissions=True)
	return {"success": True, "data": _public(doc)}


def _ready(settings) -> bool:
	"""Switched on, and holds what is needed to send."""
	return bool(
		settings
		and cint(settings.enabled)
		and settings.phone_number_id
		and settings.get_password("access_token", raise_exception=False)
	)


# --- the log and the opt-out list -----------------------------------------------------------------


def _claim(settings, kind: str, to: str, key: str, body: str, reference: tuple, party: str, template: str):
	"""Record that this message is being sent. None when it was already sent (or is being sent by another process)."""
	if frappe.db.exists(LOG, {"dedupe_key": key}):
		return None
	try:
		log = frappe.get_doc(
			{
				"doctype": LOG,
				"company": settings.company,
				"direction": "Out",
				"kind": kind,
				"status": rules.QUEUED,
				"phone": to,
				"party_name": (party or "")[:140],
				"reference_doctype": reference[0],
				"reference_name": reference[1],
				"template": template,
				"body": body[:1000],
				"sent_at": now(),
				"dedupe_key": key,
			}
		)
		log.insert(ignore_permissions=True)
		frappe.db.commit()
		return log
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback()
		return None


def _opted_out(company: str, number: str) -> bool:
	return bool(frappe.db.exists(OPT_OUT, f"{company}|{number}"))


def _opted_out_numbers(company: str) -> set[str]:
	return set(frappe.get_all(OPT_OUT, filters={"company": company}, pluck="phone"))


def _set_opt_out(company: str, number: str, stopped: bool) -> None:
	key = f"{company}|{number}"
	if stopped and not frappe.db.exists(OPT_OUT, key):
		frappe.get_doc(
			{"doctype": OPT_OUT, "opt_key": key, "company": company, "phone": number, "opted_out_on": now()}
		).insert(ignore_permissions=True)
	elif not stopped and frappe.db.exists(OPT_OUT, key):
		frappe.delete_doc(OPT_OUT, key, ignore_permissions=True, force=True)
	frappe.db.commit()


def _send(
	settings,
	*,
	kind: str,
	to: str,
	payload: dict,
	body: str,
	key: str,
	reference: tuple = ("", ""),
	party: str = "",
	template: str = "",
	business_initiated: bool = True,
) -> dict:
	"""
	Send one message once. Returns {"status": sent | duplicate | opted_out | failed, "log", "error", "error_class"}.

	A failure that might work next time (WhatsApp busy, no network) frees the key so the next run tries again; one that
	never will (the number is not on WhatsApp) keeps it so the same message is not tried hourly for ever.
	"""
	if business_initiated and _opted_out(settings.company, to):
		return {"status": "opted_out", "log": None}
	log = _claim(settings, kind, to, key, body, reference, party, template)
	if not log:
		return {"status": "duplicate", "log": None}
	try:
		message_id = whatsapp_client.send(settings, payload)
	except WhatsAppError as e:
		kind_of_error = rules.error_class(e.code)
		changes = {"status": rules.FAILED, "error": str(e)[:500]}
		if kind_of_error != "permanent":
			changes["dedupe_key"] = None
		frappe.db.set_value(LOG, log.name, changes)
		frappe.db.commit()
		return {"status": "failed", "log": log.name, "error": str(e), "error_class": kind_of_error}
	except Exception:
		frappe.db.set_value(
			LOG, log.name, {"status": rules.FAILED, "error": "Unexpected error", "dedupe_key": None}
		)
		frappe.db.commit()
		frappe.log_error("WhatsApp send", frappe.get_traceback())
		return {"status": "failed", "log": log.name, "error": "Unexpected error", "error_class": "retry"}
	frappe.db.set_value(LOG, log.name, {"status": rules.SENT, "wa_message_id": message_id})
	frappe.db.commit()
	return {"status": "sent", "log": log.name, "message_id": message_id}


def _shop_name(company: str) -> str:
	return frappe.db.get_value("Company", company, "company_name") or company


def _how_to_pay(settings, account: str | None = None) -> str:
	mpesa = frappe.db.get_value(
		"MPESA Settings",
		{"company": settings.company},
		["is_active", "shortcode", "shortcode_type", "till_number"],
		as_dict=True,
	)
	return rules.payment_instructions(mpesa, settings.payment_instructions, account)


# --- receipts ---------------------------------------------------------------------------------------


def _receipt_target(doctype: str, name: str):
	"""(invoice, customer name, number) for a receipt, or None when there is nobody to send it to."""
	invoice = frappe.get_doc(doctype, name)
	if invoice.docstatus != 1 or cint(invoice.get("is_return")) or not invoice.get("customer"):
		return None
	# The sales invoice made at shift close from the day's till sales is not a sale; the customer already got the receipt
	if cint(invoice.get("is_consolidated")):
		return None
	if invoice.customer == WALK_IN:
		return None
	customer = frappe.db.get_value("Customer", invoice.customer, ["customer_name", "mobile_no"], as_dict=True)
	number = rules.normalize_number(invoice.get("contact_mobile") or (customer or {}).get("mobile_no"))
	if not number:
		return None
	return invoice, (customer or {}).get("customer_name") or invoice.customer, number


def _send_receipt(settings, doctype: str, name: str, repeat_key: str = "") -> dict:
	target = _receipt_target(doctype, name)
	if not target:
		return {"status": "no_number"}
	invoice, customer_name, number = target
	from murzak_pos.api.sales_list_calc import short_receipt

	receipt = short_receipt(doctype, name)
	values = rules.receipt_values(
		customer_name,
		_shop_name(settings.company),
		receipt,
		invoice.grand_total,
		invoice.outstanding_amount,
	)
	template = settings.template_receipt or rules.DEFAULT_TEMPLATES[rules.RECEIPT]
	return _send(
		settings,
		kind=rules.RECEIPT,
		to=number,
		payload=rules.template_message(number, template, settings.template_language, values),
		body=rules.template_preview(template, values, rules.RECEIPT),
		key=rules.cycle_key(settings.company, rules.RECEIPT, name, repeat_key or "1"),
		reference=(doctype, name),
		party=customer_name,
		template=template,
	)


def queue_receipt(doc, method=None) -> None:
	"""
	Hooked on a sale being submitted: queue its WhatsApp receipt when the business has them on. It runs in the
	background after the sale is saved, and a fault here must never stop a sale.
	"""
	try:
		if cint(doc.get("is_return")) or cint(doc.get("is_consolidated")) or not doc.get("customer"):
			return
		if doc.customer == WALK_IN:
			return
		flags = frappe.db.get_value(SETTINGS, doc.company, ["enabled", "send_receipts"], as_dict=True)
		if not (flags and cint(flags.enabled) and cint(flags.send_receipts)):
			return
		frappe.enqueue(
			"murzak_pos.api.whatsapp_api.send_receipt_job",
			queue="short",
			enqueue_after_commit=True,
			doctype=doc.doctype,
			name=doc.name,
		)
	except Exception:
		frappe.log_error("WhatsApp receipt queue", frappe.get_traceback())


def send_receipt_job(doctype: str, name: str) -> None:
	"""The background job behind queue_receipt."""
	try:
		company = frappe.db.get_value(doctype, name, "company")
		settings = _settings_doc(company)
		if _ready(settings) and cint(settings.send_receipts):
			_send_receipt(settings, doctype, name)
	except Exception:
		frappe.log_error("WhatsApp receipt", frappe.get_traceback())


@frappe.whitelist(methods=["POST"])
def send_receipt(doctype: str, name: str) -> dict:
	"""Send one sale's receipt to its customer now (the "Send on WhatsApp" button), if WhatsApp is connected."""
	if doctype not in ("Sales Invoice", "POS Invoice"):
		frappe.throw(_("Choose a sale."), frappe.ValidationError)
	ensure_record_access(doctype, name)
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw(_("You do not have access to this sale."), frappe.PermissionError)
	company = frappe.db.get_value(doctype, name, "company")
	settings = _settings_doc(company)
	if not _ready(settings):
		return {"success": False, "message": _("WhatsApp is not connected for this business.")}
	# A second press within the same minute is the same press
	result = _send_receipt(settings, doctype, name, repeat_key=now_datetime().strftime("%Y%m%d%H%M"))
	return _outcome(result)


def _outcome(result: dict) -> dict:
	status = result["status"]
	if status == "sent":
		return {"success": True, "message": _("Sent on WhatsApp."), "data": result}
	messages = {
		"no_number": _("This customer has no mobile number WhatsApp can use."),
		"opted_out": _("This customer asked not to get WhatsApp messages."),
		"duplicate": _("This message was just sent."),
	}
	return {
		"success": False,
		"message": messages.get(status) or result.get("error") or _("Not sent."),
		"data": result,
	}


# --- reminders --------------------------------------------------------------------------------------


def _owed_rows(company: str, customer: str | None = None) -> list[dict]:
	"""Unpaid sales of both kinds with what says whether they are late: dates, customer terms and mobile."""
	parts, values = [], {"company": company, "walk_in": WALK_IN}
	extra = ""
	if customer:
		extra = " AND d.customer = %(customer)s"
		values["customer"] = customer
	for doctype, unmerged in SALE_DOCUMENTS:
		merged = " AND IFNULL(d.consolidated_invoice, '') = ''" if unmerged else ""
		parts.append(
			"SELECT d.customer AS customer, d.customer_name AS customer_name, c.mobile_no AS mobile_no, "
			"d.posting_date AS posting_date, d.due_date AS due_date, d.outstanding_amount AS outstanding_amount, "
			f"c.payment_terms AS payment_terms FROM `tab{doctype}` d "
			"LEFT JOIN `tabCustomer` c ON c.name = d.customer "
			"WHERE d.docstatus = 1 AND d.company = %(company)s AND d.is_return = 0 AND d.outstanding_amount > 0 "
			f"AND d.customer != %(walk_in)s{merged}{extra}"
		)
	rows = frappe.db.sql(
		f"SELECT * FROM ({' UNION ALL '.join(parts)}) s ORDER BY posting_date LIMIT 2000",
		values,
		as_dict=True,
	)
	for row in rows:
		row["has_terms"] = bool(row.get("payment_terms"))
	return rows


def _history(company: str):
	"""A lookup of the reminders already sent to a customer since a day (a new stretch of owing starts a new count)."""

	def lookup(customer: str, since) -> dict:
		sent = frappe.get_all(
			LOG,
			filters={
				"company": company,
				"kind": rules.REMINDER,
				"reference_name": customer,
				"status": ["!=", rules.FAILED],
				"sent_at": [">=", str(since)],
			},
			fields=["sent_at"],
			order_by="sent_at desc",
			limit_page_length=50,
		)
		return {"count": len(sent), "last": getdate(sent[0].sent_at) if sent else None}

	return lookup


def _schedule(settings) -> dict:
	return rules.reminder_settings(
		{
			"reminder_first_after_days": settings.reminder_first_after_days,
			"reminder_repeat_days": settings.reminder_repeat_days,
			"reminder_max": settings.reminder_max,
			"reminder_min_amount": settings.reminder_min_amount,
		}
	)


def plan_for(settings, today=None) -> dict:
	"""Who would be reminded right now, and who is left out and why. Sends nothing."""
	today = getdate(today)
	items = overview_calc.overdue_customer_items(_owed_rows(settings.company), today)
	return rules.plan_reminders(
		items, today, _history(settings.company), _opted_out_numbers(settings.company), _schedule(settings)
	)


def _send_reminder(settings, item: dict) -> dict:
	template = settings.template_reminder or rules.DEFAULT_TEMPLATES[rules.REMINDER]
	values = rules.reminder_values(
		item["name"],
		_shop_name(settings.company),
		item["amount"],
		item["days_overdue"],
		_how_to_pay(settings, item["name"]),
	)
	return _send(
		settings,
		kind=rules.REMINDER,
		to=item["number"],
		payload=rules.template_message(item["number"], template, settings.template_language, values),
		body=rules.template_preview(template, values, rules.REMINDER),
		key=rules.cycle_key(
			settings.company, rules.REMINDER, item["customer"], item["cycle_start"], item["reminder_number"]
		),
		reference=("Customer", item["customer"]),
		party=item["name"],
		template=template,
	)


def run_reminders(settings, today=None, hour=None) -> dict:
	"""
	Remind every customer who is due one, from the business's chosen hour. Returns what happened, for tests and logs.

	A fault in the connection itself (a stale key) stops the run and pauses this business for a few hours, so a broken
	key is not tried, and logged, every hour.
	"""
	outcome = {"sent": 0, "failed": 0, "skipped": 0, "paused": False}
	if not (_ready(settings) and cint(settings.send_reminders)):
		return outcome
	hour = now_datetime().hour if hour is None else hour
	if not rules.in_sending_window(hour, cint(settings.send_hour)):
		return outcome
	pause_key = f"murzak_pos:whatsapp_pause:{settings.company}"
	if frappe.cache().get_value(pause_key):
		outcome["paused"] = True
		return outcome

	plan = plan_for(settings, today)
	outcome["skipped"] = len(plan["skipped"])
	for item in plan["send"][:MAX_REMINDERS_PER_RUN]:
		result = _send_reminder(settings, item)
		if result["status"] == "sent":
			outcome["sent"] += 1
		elif result["status"] == "failed":
			outcome["failed"] += 1
			if result.get("error_class") == "config":
				frappe.cache().set_value(pause_key, 1, expires_in_sec=CONFIG_FAILURE_PAUSE_SECONDS)
				frappe.log_error("WhatsApp connection", f"{settings.company}: {result.get('error')}")
				outcome["paused"] = True
				break
	return outcome


def run_hourly() -> None:
	"""Scheduled every hour. One business failing never stops the others."""
	for company in frappe.get_all(SETTINGS, filters={"enabled": 1, "send_reminders": 1}, pluck="name"):
		try:
			run_reminders(frappe.get_doc(SETTINGS, company))
		except Exception:
			frappe.db.rollback()
			frappe.log_error("WhatsApp reminders run", f"{company}\n{frappe.get_traceback()}")


@frappe.whitelist()
def preview_reminders(company: str | None = None) -> dict:
	"""Who the next run would remind and who would be left out, so the owner can trust it before switching it on."""
	company = resolve_company(company)
	require_any_role(CREDIT_ROLES, _("see payment reminders"))
	ensure_settings(company)
	plan = plan_for(frappe.get_doc(SETTINGS, company))
	return {"success": True, "data": plan}


@frappe.whitelist(methods=["POST"])
def send_reminder(customer: str, company: str | None = None) -> dict:
	"""Remind one customer of everything they owe, now (the manager's "Send reminder" button)."""
	company = resolve_company(company)
	require_any_role(CREDIT_ROLES, _("send payment reminders"))
	ensure_record_access("Customer", customer)
	settings = _settings_doc(company)
	if not _ready(settings):
		return {"success": False, "message": _("WhatsApp is not connected for this business.")}

	today = getdate()
	rows = _owed_rows(company, customer)
	owed = round(sum(flt(r["outstanding_amount"]) for r in rows), 2)
	if owed <= 0:
		return {"success": False, "message": _("This customer owes nothing.")}
	# The amount is everything they owe; how late it is comes from their oldest overdue sale (0 when none is late yet)
	late = overview_calc.overdue_customer_items(rows, today)
	days = late[0]["days_overdue"] if late else 0
	item = {
		"customer": customer,
		"name": rows[0].get("customer_name") or customer,
		"mobile": rows[0].get("mobile_no"),
		"amount": owed,
	}
	number = rules.normalize_number(item.get("mobile"))
	if not number:
		return _outcome({"status": "no_number"})
	item = {
		**item,
		"number": number,
		"amount": round(flt(item["amount"]), 2),
		"days_overdue": days,
		"reminder_number": now_datetime().strftime("manual%Y%m%d%H%M"),
		"cycle_start": str(today),
	}
	return _outcome(_send_reminder(settings, item))


# --- online orders ----------------------------------------------------------------------------------

ORDER_NOTES = {
	"New": "We have received it.",
	"Confirmed": "We are getting it ready.",
	"Ready": "It is ready.",
	"Delivered": "Thank you for shopping with us.",
	"Cancelled": "Please contact us if this is a surprise.",
}


def queue_order_update(order: str, status: str) -> None:
	"""Called after an online order is placed or moves: queue its WhatsApp message when the business has them on."""
	try:
		company = frappe.db.get_value("Sales Order", order, "company")
		flags = frappe.db.get_value(SETTINGS, company, ["enabled", "send_order_updates"], as_dict=True)
		if not (flags and cint(flags.enabled) and cint(flags.send_order_updates)):
			return
		frappe.enqueue(
			"murzak_pos.api.whatsapp_api.notify_order_update",
			queue="short",
			enqueue_after_commit=True,
			order=order,
			status=status,
		)
	except Exception:
		frappe.log_error("WhatsApp order queue", frappe.get_traceback())


def notify_order_update(order: str, status: str) -> None:
	"""
	Tell the customer where their online order is. Called after the order is placed and each time its status changes;
	every fault is swallowed, because the order itself must never fail over a message.
	"""
	try:
		row = frappe.db.get_value(
			"Sales Order", order, ["company", "customer", "custom_online_token"], as_dict=True
		)
		if not row:
			return
		settings = _settings_doc(row.company)
		if not (_ready(settings) and cint(settings.send_order_updates)):
			return
		customer = frappe.db.get_value("Customer", row.customer, ["customer_name", "mobile_no"], as_dict=True)
		number = rules.normalize_number((customer or {}).get("mobile_no"))
		if not number:
			return
		from murzak_pos.api.online_store_api import storefront_base

		note = ORDER_NOTES.get(status, "")
		if row.custom_online_token:
			note = f"{note} Track it: {storefront_base()}/track/{row.custom_online_token}".strip()
		values = rules.order_update_values(
			customer.customer_name, order, _shop_name(row.company), status, note
		)
		template = settings.template_order_update or rules.DEFAULT_TEMPLATES[rules.ORDER_UPDATE]
		_send(
			settings,
			kind=rules.ORDER_UPDATE,
			to=number,
			payload=rules.template_message(number, template, settings.template_language, values),
			body=rules.template_preview(template, values, rules.ORDER_UPDATE),
			key=rules.cycle_key(row.company, rules.ORDER_UPDATE, order, status),
			reference=("Sales Order", order),
			party=customer.customer_name,
			template=template,
		)
	except Exception:
		frappe.log_error("WhatsApp order update", frappe.get_traceback())


# --- testing the connection and reading the log -----------------------------------------------------


@frappe.whitelist(methods=["POST"])
def test_whatsapp(company: str | None = None, phone_number: str | None = None) -> dict:
	"""Prove the connection: read the connected number's details, and send WhatsApp's own "hello_world" if asked."""
	require_gateway_admin()
	company = resolve_company(company)
	ensure_settings(company)
	settings = frappe.get_doc(SETTINGS, company)
	if not (settings.phone_number_id and settings.get_password("access_token", raise_exception=False)):
		return {"success": False, "message": _("Add the phone number ID and the access token first.")}

	def remember(text: str) -> None:
		frappe.db.set_value(SETTINGS, company, {"last_tested_on": now(), "last_test_result": text[:500]})
		frappe.db.commit()

	try:
		info = whatsapp_client.phone_info(settings)
	except WhatsAppError as e:
		remember(str(e))
		return {"success": False, "message": str(e)}

	data = dict(info)
	if phone_number:
		number = rules.normalize_number(phone_number)
		if not number:
			return {"success": False, "message": _("That is not a phone number WhatsApp can use.")}
		result = _send(
			settings,
			kind=rules.TEST,
			to=number,
			payload=rules.template_message(number, TEST_TEMPLATE, TEST_LANGUAGE, []),
			body="hello_world",
			key=rules.cycle_key(company, rules.TEST, number, now_datetime().strftime("%Y%m%d%H%M%S")),
			template=TEST_TEMPLATE,
			business_initiated=False,
		)
		data["test_message"] = result["status"]
		if result["status"] == "failed":
			remember(result.get("error") or "")
			return {"success": False, "message": result.get("error"), "data": data}
	remember(
		_("Connected to {0} ({1}).").format(info["verified_name"] or "WhatsApp", info["display_phone_number"])
	)
	return {"success": True, "message": _("WhatsApp is connected."), "data": data}


@frappe.whitelist()
def list_whatsapp_messages(
	company: str | None = None, limit: int = 50, kind: str | None = None, status: str | None = None
) -> dict:
	"""The business's recent WhatsApp messages, newest first: what went out, what came back, and what failed."""
	company = resolve_company(company)
	require_any_role(CREDIT_ROLES, _("see WhatsApp messages"))
	filters = {"company": company}
	if kind:
		filters["kind"] = kind
	if status:
		filters["status"] = status
	rows = frappe.get_all(
		LOG,
		filters=filters,
		fields=[
			"name",
			"direction",
			"kind",
			"status",
			"phone",
			"party_name",
			"reference_doctype",
			"reference_name",
			"body",
			"error",
			"sent_at",
		],
		order_by="creation desc",
		limit_page_length=max(1, min(cint(limit) or 50, 200)),
	)
	return {"success": True, "data": rows}


# --- what WhatsApp sends us -------------------------------------------------------------------------


def _find_customer(company: str, number: str) -> dict | None:
	"""The business's customer whose mobile number is this one."""
	tail = number[-9:]
	owner = " AND custom_company = %(company)s" if frappe.db.has_column("Customer", "custom_company") else ""
	candidates = frappe.db.sql(
		"SELECT name, customer_name, mobile_no FROM `tabCustomer` WHERE disabled = 0 "
		"AND REPLACE(REPLACE(REPLACE(IFNULL(mobile_no, ''), ' ', ''), '-', ''), '+', '') LIKE %(tail)s"
		+ owner,
		{"tail": f"%{tail}", "company": company},
		as_dict=True,
	)
	for row in candidates:
		if rules.normalize_number(row.mobile_no) == number:
			return row
	return None


def _reply(settings, message: dict, number: str, text: str) -> None:
	_send(
		settings,
		kind=rules.REPLY,
		to=number,
		payload=rules.text_message(number, text),
		body=text,
		key=rules.cycle_key(settings.company, rules.REPLY, message["id"]),
		party=message.get("name") or "",
		business_initiated=False,
	)


def handle_message(settings, message: dict) -> None:
	"""One message from a customer: record it once, then answer if it is a keyword and answering is on."""
	company = settings.company
	number = rules.normalize_number(message["from"]) or message["from"]
	key = rules.cycle_key(company, rules.INBOUND, message["id"])
	if frappe.db.exists(LOG, {"dedupe_key": key}):
		return
	try:
		frappe.get_doc(
			{
				"doctype": LOG,
				"company": company,
				"direction": "In",
				"kind": rules.INBOUND,
				"status": rules.RECEIVED,
				"phone": number,
				"party_name": message.get("name") or "",
				"wa_message_id": message["id"],
				"body": message.get("text") or f"[{message.get('type') or 'message'}]",
				"sent_at": now(),
				"dedupe_key": key,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback()
		return

	word = rules.parse_keyword(message.get("text"))
	if not word:
		return
	# STOP and START are honoured even when answers are off, or WhatsApp is switched off: the customer's choice is
	# not optional. Only the written answer depends on the business having answers on.
	can_answer = _ready(settings) and cint(settings.auto_reply)
	shop = _shop_name(company)
	if word == "stop":
		_set_opt_out(company, number, True)
		if can_answer:
			_reply(settings, message, number, rules.stop_reply(shop))
	elif word == "start":
		_set_opt_out(company, number, False)
		if can_answer:
			_reply(settings, message, number, rules.start_reply(shop))
	elif not can_answer:
		return
	elif word == "help":
		_reply(settings, message, number, rules.help_reply(shop))
	elif word == "balance":
		customer = _find_customer(company, number)
		if not customer:
			_reply(settings, message, number, rules.unknown_number_reply(shop))
			return
		owed = sum(flt(r["outstanding_amount"]) for r in _owed_rows(company, customer.name))
		_reply(
			settings,
			message,
			number,
			rules.balance_reply(
				shop, customer.customer_name, owed, _how_to_pay(settings, customer.customer_name)
			),
		)


def handle_status(settings, status: dict) -> None:
	"""WhatsApp's report on a message we sent: sent, delivered, read or failed."""
	row = frappe.db.get_value(
		LOG, {"company": settings.company, "wa_message_id": status["id"]}, ["name", "status"], as_dict=True
	)
	if not row or not rules.moves_forward(row.status, status["status"]):
		return
	changes = {"status": status["status"]}
	if status["status"] == rules.FAILED:
		changes["error"] = (
			f"{status.get('error_text') or 'WhatsApp could not deliver it'} ({status.get('error_code')})"
		)[:500]
		if rules.error_class(status.get("error_code")) != "permanent":
			changes["dedupe_key"] = None
	frappe.db.set_value(LOG, row.name, changes)
	frappe.db.commit()


def _plain(text: str) -> Response:
	return Response(text, status=200, mimetype="text/plain")


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@rate_limit(limit=600, seconds=60)
def whatsapp_webhook(t: str | None = None, **kwargs):
	"""
	The address given to Meta. It carries the business's own key (`?t=`), as the payment callbacks do.

	GET is Meta checking the address when it is saved: it must be answered with Meta's own challenge, and only when the
	verify token matches. POST is a report or a customer's message: it is believed only when the signature Meta puts on
	it matches the business's app secret. Every handler can safely receive the same report twice.
	"""
	name = frappe.db.get_value(SETTINGS, {"callback_token": t}, "name") if t else None
	settings = frappe.get_doc(SETTINGS, name) if name else None

	if frappe.request.method == "GET":
		import hmac

		token = frappe.form_dict.get("hub.verify_token") or ""
		if (
			settings
			and frappe.form_dict.get("hub.mode") == "subscribe"
			and settings.verify_token
			and hmac.compare_digest(str(token), settings.verify_token)
		):
			return _plain(str(frappe.form_dict.get("hub.challenge") or ""))
		frappe.throw(_("Verification failed."), frappe.PermissionError)

	if not settings:
		frappe.log_error(
			"WhatsApp webhook with unknown key", (frappe.request.get_data(as_text=True) or "")[:2000]
		)
		return _plain("ok")
	body = frappe.request.get_data() or b""
	secret = settings.get_password("app_secret", raise_exception=False)
	if not rules.verify_signature(secret, body, frappe.get_request_header("X-Hub-Signature-256")):
		frappe.log_error("WhatsApp webhook signature", f"{settings.company}: signature did not match")
		frappe.throw(_("Signature did not match."), frappe.PermissionError)

	try:
		parsed = rules.parse_webhook(json.loads(body.decode("utf-8") or "{}"))
	except ValueError:
		return _plain("ok")
	if parsed["phone_number_ids"] and str(settings.phone_number_id) not in parsed["phone_number_ids"]:
		return _plain("ok")

	for status in parsed["statuses"]:
		try:
			handle_status(settings, status)
		except Exception:
			frappe.db.rollback()
			frappe.log_error("WhatsApp status", frappe.get_traceback())
	for message in parsed["messages"]:
		try:
			handle_message(settings, message)
		except Exception:
			frappe.db.rollback()
			frappe.log_error("WhatsApp message", frappe.get_traceback())
	return _plain("ok")


def purge_old_messages(days: int = 365) -> None:
	"""Messages older than a year are removed (the log is a convenience, the sale and the payment are the record)."""
	cutoff = add_days(getdate(), -days)
	for name in frappe.get_all(
		LOG, filters={"creation": ["<", str(cutoff)]}, pluck="name", limit_page_length=5000
	):
		frappe.delete_doc(LOG, name, ignore_permissions=True, force=True)
	frappe.db.commit()
