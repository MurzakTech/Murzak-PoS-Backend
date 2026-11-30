# Copyright (c) 2026, Murzak POS and Contributors
# See license.txt
"""
Tests for the WhatsApp connection: a message goes out once and only once, a customer who sent STOP is never messaged,
a failure is handled the right way, reminders follow the schedule, and what WhatsApp sends back is believed only when it
is signed. No database or network is needed; every Frappe call and every call to WhatsApp is replaced.
"""

import hashlib
import hmac
import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from murzak_pos.api import whatsapp_api as api
from murzak_pos.api import whatsapp_rules as rules
from murzak_pos.api.whatsapp_client import WhatsAppError

COMPANY = "Duka Ltd"


def settings(**overrides):
	values = {
		"company": COMPANY,
		"enabled": 1,
		"phone_number_id": "111",
		"send_receipts": 1,
		"send_reminders": 1,
		"send_order_updates": 1,
		"auto_reply": 1,
		"send_hour": 9,
		"reminder_first_after_days": 1,
		"reminder_repeat_days": 7,
		"reminder_max": 3,
		"reminder_min_amount": 0,
		"payment_instructions": "",
		"template_language": "en",
		"template_receipt": "murzak_receipt",
		"template_reminder": "murzak_payment_reminder",
		"template_order_update": "murzak_order_update",
		"verify_token": "verify-me",
		"callback_token": "tok",
		"api_version": "v21.0",
		"token": "secret-token",
		"secret": "app-secret",
	}
	values.update(overrides)
	doc = SimpleNamespace(**values)
	doc.get = lambda field, default=None: getattr(doc, field, default)
	doc.get_password = lambda field, raise_exception=True: {
		"access_token": doc.token,
		"app_secret": doc.secret,
	}.get(field)
	return doc


def webhook(**kwargs):
	"""The webhook without its rate limiter, which needs Redis."""
	fn = api.whatsapp_webhook
	while hasattr(fn, "__wrapped__"):
		fn = fn.__wrapped__
	return fn(**kwargs)


class SendCase(unittest.TestCase):
	"""One message, once."""

	def send(self, claimed=True, opted_out=False, business_initiated=True, error=None):
		db = MagicMock()
		log = SimpleNamespace(name="LOG-1")
		client = MagicMock()
		if error:
			client.send.side_effect = error
		else:
			client.send.return_value = "wamid.1"
		with (
			patch.object(api, "_opted_out", return_value=opted_out),
			patch.object(api, "_claim", return_value=log if claimed else None),
			patch.object(api, "whatsapp_client", client),
			patch.object(api.frappe, "db", db),
			patch.object(api.frappe, "log_error"),
		):
			result = api._send(
				settings(),
				kind=rules.RECEIPT,
				to="254712345678",
				payload={"x": 1},
				body="hi",
				key="k",
				business_initiated=business_initiated,
			)
		return result, client, db

	def test_a_message_is_sent_and_recorded_as_sent(self):
		result, client, db = self.send()
		self.assertEqual(result["status"], "sent")
		client.send.assert_called_once()
		db.set_value.assert_called_once_with(api.LOG, "LOG-1", {"status": "Sent", "wa_message_id": "wamid.1"})

	def test_a_message_already_recorded_is_not_sent_again(self):
		result, client, _db = self.send(claimed=False)
		self.assertEqual(result["status"], "duplicate")
		client.send.assert_not_called()

	def test_a_customer_who_sent_stop_is_not_messaged(self):
		result, client, _db = self.send(opted_out=True)
		self.assertEqual(result["status"], "opted_out")
		client.send.assert_not_called()

	def test_a_reply_to_the_customer_own_message_is_allowed_even_after_stop(self):
		result, client, _db = self.send(opted_out=True, business_initiated=False)
		self.assertEqual(result["status"], "sent")
		client.send.assert_called_once()

	def test_a_failure_that_might_work_later_frees_the_key(self):
		result, _client, db = self.send(error=WhatsAppError("busy", 130429))
		self.assertEqual(result["status"], "failed")
		self.assertEqual(result["error_class"], "retry")
		changes = db.set_value.call_args[0][2]
		self.assertEqual(changes["status"], "Failed")
		self.assertIn("dedupe_key", changes)
		self.assertIsNone(changes["dedupe_key"])

	def test_a_failure_that_never_works_keeps_the_key_so_it_is_not_tried_for_ever(self):
		result, _client, db = self.send(error=WhatsAppError("not on whatsapp", 131026))
		self.assertEqual(result["error_class"], "permanent")
		self.assertNotIn("dedupe_key", db.set_value.call_args[0][2])

	def test_an_unexpected_fault_is_logged_not_raised(self):
		result, _client, db = self.send(error=RuntimeError("boom"))
		self.assertEqual(result["status"], "failed")
		self.assertIsNone(db.set_value.call_args[0][2]["dedupe_key"])


class ReminderRunCase(unittest.TestCase):
	def plan(self, count=2):
		return {
			"send": [
				{
					"customer": f"C{i}",
					"name": f"C{i}",
					"number": "254712345678",
					"amount": 100,
					"days_overdue": 3,
					"reminder_number": 1,
					"cycle_start": "2026-11-27",
				}
				for i in range(count)
			],
			"skipped": [{"customer": "X", "name": "X", "reason": "no_number"}],
		}

	def run_reminders(self, hour=10, results=None, plan=None, paused=False, **overrides):
		cache = MagicMock()
		cache.get_value.return_value = 1 if paused else None
		sender = MagicMock(side_effect=results or [{"status": "sent"}] * 5)
		with (
			patch.object(api, "plan_for", return_value=plan or self.plan()),
			patch.object(api, "_send_reminder", sender),
			patch.object(api.frappe, "cache", return_value=cache),
			patch.object(api.frappe, "log_error"),
		):
			outcome = api.run_reminders(settings(**overrides), today=date(2026, 11, 30), hour=hour)
		return outcome, sender, cache

	def test_every_customer_due_is_reminded(self):
		outcome, sender, _cache = self.run_reminders()
		self.assertEqual(outcome, {"sent": 2, "failed": 0, "skipped": 1, "paused": False})
		self.assertEqual(sender.call_count, 2)

	def test_nothing_goes_out_before_the_business_chosen_hour(self):
		outcome, sender, _cache = self.run_reminders(hour=8)
		self.assertEqual(outcome["sent"], 0)
		sender.assert_not_called()

	def test_a_late_hour_still_sends(self):
		outcome, _sender, _cache = self.run_reminders(hour=17)
		self.assertEqual(outcome["sent"], 2)

	def test_nobody_is_messaged_at_night(self):
		for hour in (20, 23, 0, 4):
			_outcome, sender, _cache = self.run_reminders(hour=hour)
			sender.assert_not_called()

	def test_nothing_goes_out_when_reminders_are_off(self):
		_outcome, sender, _cache = self.run_reminders(send_reminders=0)
		sender.assert_not_called()

	def test_nothing_goes_out_when_whatsapp_is_off(self):
		_outcome, sender, _cache = self.run_reminders(enabled=0)
		sender.assert_not_called()

	def test_nothing_goes_out_without_a_token(self):
		_outcome, sender, _cache = self.run_reminders(token="")
		sender.assert_not_called()

	def test_a_duplicate_or_opted_out_customer_is_not_counted_as_sent(self):
		outcome, _sender, _cache = self.run_reminders(
			results=[{"status": "duplicate"}, {"status": "opted_out"}]
		)
		self.assertEqual((outcome["sent"], outcome["failed"]), (0, 0))

	def test_one_customer_failing_does_not_stop_the_rest(self):
		outcome, sender, _cache = self.run_reminders(
			results=[{"status": "failed", "error_class": "permanent", "error": "x"}, {"status": "sent"}]
		)
		self.assertEqual((outcome["sent"], outcome["failed"]), (1, 1))
		self.assertEqual(sender.call_count, 2)

	def test_a_broken_connection_stops_the_run_and_pauses_the_business(self):
		outcome, sender, cache = self.run_reminders(
			results=[
				{"status": "failed", "error_class": "config", "error": "token expired"},
				{"status": "sent"},
			]
		)
		self.assertTrue(outcome["paused"])
		self.assertEqual(sender.call_count, 1)
		cache.set_value.assert_called_once()
		self.assertEqual(cache.set_value.call_args[1]["expires_in_sec"], api.CONFIG_FAILURE_PAUSE_SECONDS)

	def test_a_paused_business_is_left_alone_until_the_pause_ends(self):
		outcome, sender, _cache = self.run_reminders(paused=True)
		self.assertTrue(outcome["paused"])
		sender.assert_not_called()

	def test_one_run_never_sends_more_than_the_cap(self):
		many = self.plan(api.MAX_REMINDERS_PER_RUN + 25)
		_outcome, sender, _cache = self.run_reminders(plan=many, results=[{"status": "sent"}] * 500)
		self.assertEqual(sender.call_count, api.MAX_REMINDERS_PER_RUN)

	def test_hourly_run_isolates_a_business_that_fails(self):
		seen = []

		def fake(doc, **kwargs):
			seen.append(doc.company)
			if doc.company == "Bad":
				raise RuntimeError("boom")

		with (
			patch.object(api.frappe, "get_all", return_value=["Bad", "Good"]),
			patch.object(api.frappe, "get_doc", side_effect=lambda _d, name: settings(company=name)),
			patch.object(api, "run_reminders", side_effect=fake),
			patch.object(api.frappe, "db", MagicMock()),
			patch.object(api.frappe, "log_error") as log_error,
		):
			api.run_hourly()
		self.assertEqual(seen, ["Bad", "Good"])
		log_error.assert_called_once()


class InboundCase(unittest.TestCase):
	def handle(self, text, exists=False, customer=None, **overrides):
		message = {"id": "m1", "from": "254712345678", "name": "Amina", "type": "text", "text": text}
		db = MagicMock()
		db.exists.return_value = exists
		with (
			patch.object(api.frappe, "db", db),
			patch.object(api, "now", return_value="2026-11-30 10:00:00"),
			patch.object(api.frappe, "get_doc") as get_doc,
			patch.object(api, "_set_opt_out") as opt,
			patch.object(api, "_reply") as reply,
			patch.object(api, "_shop_name", return_value="Duka"),
			patch.object(api, "_find_customer", return_value=customer),
			patch.object(
				api, "_owed_rows", return_value=[{"outstanding_amount": 1200}, {"outstanding_amount": 300}]
			),
			patch.object(api, "_how_to_pay", return_value="Pay by M-Pesa Till 1."),
		):
			api.handle_message(settings(**overrides), message)
		return get_doc, opt, reply

	def test_every_message_is_recorded(self):
		get_doc, _opt, _reply = self.handle("just a chat")
		logged = get_doc.call_args[0][0]
		self.assertEqual(logged["direction"], "In")
		self.assertEqual(logged["status"], "Received")
		self.assertEqual(logged["body"], "just a chat")

	def test_a_message_seen_before_is_ignored(self):
		get_doc, opt, reply = self.handle("STOP", exists=True)
		get_doc.assert_not_called()
		opt.assert_not_called()
		reply.assert_not_called()

	def test_a_sentence_is_recorded_but_not_answered(self):
		_get_doc, opt, reply = self.handle("hello do you have rice")
		opt.assert_not_called()
		reply.assert_not_called()

	def test_stop_ends_the_messages_and_says_so(self):
		_get_doc, opt, reply = self.handle("STOP")
		opt.assert_called_once_with(COMPANY, "254712345678", True)
		self.assertIn("no longer", reply.call_args[0][3])

	def test_stop_is_honoured_even_with_answers_off(self):
		_get_doc, opt, reply = self.handle("STOP", auto_reply=0)
		opt.assert_called_once_with(COMPANY, "254712345678", True)
		reply.assert_not_called()

	def test_stop_is_honoured_even_when_whatsapp_is_switched_off(self):
		_get_doc, opt, reply = self.handle("stop", enabled=0)
		opt.assert_called_once_with(COMPANY, "254712345678", True)
		reply.assert_not_called()

	def test_start_brings_the_messages_back(self):
		_get_doc, opt, reply = self.handle("START")
		opt.assert_called_once_with(COMPANY, "254712345678", False)
		self.assertIn("again", reply.call_args[0][3])

	def test_balance_gives_everything_the_customer_owes_and_how_to_pay(self):
		customer = SimpleNamespace(name="CUST-1", customer_name="Amina W")
		_get_doc, _opt, reply = self.handle("Balance", customer=customer)
		text = reply.call_args[0][3]
		self.assertIn("KES 1,500", text)
		self.assertIn("Amina W", text)
		self.assertIn("Pay by M-Pesa Till 1.", text)

	def test_balance_from_a_number_that_is_nobody_is_told_so(self):
		_get_doc, _opt, reply = self.handle("balance", customer=None)
		self.assertIn("could not find", reply.call_args[0][3])

	def test_balance_is_not_answered_when_answers_are_off(self):
		_get_doc, _opt, reply = self.handle("balance", auto_reply=0)
		reply.assert_not_called()

	def test_a_recorded_reply_cannot_repeat_for_the_same_message(self):
		self.assertEqual(
			rules.cycle_key(COMPANY, rules.REPLY, "m1"), rules.cycle_key(COMPANY, rules.REPLY, "m1")
		)


class StatusCase(unittest.TestCase):
	def update(self, stored, reported, code=None):
		db = MagicMock()
		db.get_value.return_value = SimpleNamespace(name="LOG-1", status=stored) if stored else None
		with patch.object(api.frappe, "db", db):
			api.handle_status(
				settings(),
				{"id": "w1", "status": reported, "error_code": code, "error_text": "Undeliverable"},
			)
		return db

	def test_a_delivery_report_updates_the_message(self):
		db = self.update("Sent", "Delivered")
		db.set_value.assert_called_once_with(api.LOG, "LOG-1", {"status": "Delivered"})

	def test_a_late_report_does_not_move_a_message_back(self):
		self.update("Read", "Delivered").set_value.assert_not_called()

	def test_a_report_for_a_message_we_do_not_know_is_ignored(self):
		self.update(None, "Delivered").set_value.assert_not_called()

	def test_a_failure_is_kept_with_its_reason(self):
		changes = self.update("Sent", "Failed", 131026).set_value.call_args[0][2]
		self.assertEqual(changes["status"], "Failed")
		self.assertIn("Undeliverable", changes["error"])
		self.assertNotIn("dedupe_key", changes)

	def test_a_failure_that_might_pass_frees_the_key(self):
		changes = self.update("Sent", "Failed", 130429).set_value.call_args[0][2]
		self.assertIsNone(changes["dedupe_key"])


KEEP = object()  # "sign it properly"; None or "" mean the report arrived with no signature


class WebhookCase(unittest.TestCase):
	secret = "app-secret"

	def sign(self, body, secret=None):
		return "sha256=" + hmac.new((secret or self.secret).encode(), body, hashlib.sha256).hexdigest()

	def post(self, body: dict, signature=KEEP, token="tok", known=True, **overrides):
		raw = json.dumps(body).encode()
		request = MagicMock(method="POST")
		request.get_data.side_effect = lambda as_text=False: raw.decode() if as_text else raw
		db = MagicMock()
		db.get_value.return_value = "Duka Ltd" if known else None
		with (
			patch.object(api.frappe, "request", request),
			patch.object(api.frappe, "db", db),
			patch.object(api.frappe, "get_doc", return_value=settings(**overrides)),
			patch.object(
				api.frappe,
				"get_request_header",
				return_value=self.sign(raw) if signature is KEEP else signature,
			),
			patch.object(api.frappe, "log_error") as log_error,
			patch.object(api, "handle_status") as status,
			patch.object(api, "handle_message") as message,
		):
			response = webhook(t=token)
		return response, status, message, log_error

	def report(self, phone_number_id="111"):
		return {
			"entry": [
				{
					"changes": [
						{
							"value": {
								"metadata": {"phone_number_id": phone_number_id},
								"statuses": [{"id": "w1", "status": "read"}],
								"messages": [
									{
										"id": "m1",
										"from": "254712345678",
										"type": "text",
										"text": {"body": "hi"},
									}
								],
							}
						}
					]
				}
			]
		}

	def test_a_signed_report_is_processed(self):
		response, status, message, _log = self.post(self.report())
		self.assertEqual(response.status_code, 200)
		status.assert_called_once()
		message.assert_called_once()

	def test_a_report_with_the_wrong_signature_is_refused(self):
		body = json.dumps(self.report()).encode()
		with self.assertRaises(frappe.PermissionError):
			self.post(self.report(), signature=self.sign(body, "someone else"))

	def test_a_report_with_no_signature_is_refused(self):
		for missing in (None, ""):
			with self.assertRaises(frappe.PermissionError):
				self.post(self.report(), signature=missing)

	def test_a_report_is_refused_when_the_business_saved_no_app_secret(self):
		with self.assertRaises(frappe.PermissionError):
			self.post(self.report(), secret="")

	def test_a_report_to_an_unknown_key_changes_nothing_and_says_nothing(self):
		response, status, message, log_error = self.post(self.report(), known=False)
		self.assertEqual(response.status_code, 200)
		status.assert_not_called()
		message.assert_not_called()
		log_error.assert_called_once()

	def test_a_report_for_another_number_is_ignored(self):
		_response, status, message, _log = self.post(self.report(phone_number_id="999"))
		status.assert_not_called()
		message.assert_not_called()

	def test_a_customer_message_is_recorded_even_when_whatsapp_is_switched_off(self):
		_response, _status, message, _log = self.post(self.report(), enabled=0)
		message.assert_called_once()

	def test_a_fault_in_one_message_does_not_lose_the_next(self):
		body = self.report()
		body["entry"][0]["changes"][0]["value"]["messages"].append(
			{"id": "m2", "from": "254712345678", "type": "text", "text": {"body": "stop"}}
		)
		raw = json.dumps(body).encode()
		request = MagicMock(method="POST")
		request.get_data.side_effect = lambda as_text=False: raw.decode() if as_text else raw
		handled = []

		def fake(_settings, message):
			handled.append(message["id"])
			if message["id"] == "m1":
				raise RuntimeError("boom")

		with (
			patch.object(api.frappe, "request", request),
			patch.object(api.frappe, "db", MagicMock(**{"get_value.return_value": "Duka Ltd"})),
			patch.object(api.frappe, "get_doc", return_value=settings()),
			patch.object(api.frappe, "get_request_header", return_value=self.sign(raw)),
			patch.object(api.frappe, "log_error"),
			patch.object(api, "handle_status"),
			patch.object(api, "handle_message", side_effect=fake),
		):
			webhook(t="tok")
		self.assertEqual(handled, ["m1", "m2"])

	def get(self, token="verify-me", mode="subscribe", known=True):
		request = MagicMock(method="GET")
		db = MagicMock()
		db.get_value.return_value = "Duka Ltd" if known else None
		form = {"hub.mode": mode, "hub.verify_token": token, "hub.challenge": "12345"}
		with (
			patch.object(api.frappe, "request", request),
			patch.object(api.frappe, "db", db),
			patch.object(api.frappe, "get_doc", return_value=settings()),
			patch.object(api.frappe, "form_dict", form),
		):
			return webhook(t="tok")

	def test_meta_checking_the_address_gets_its_challenge_back_as_plain_text(self):
		response = self.get()
		self.assertEqual(response.get_data(as_text=True), "12345")
		self.assertEqual(response.mimetype, "text/plain")

	def test_the_wrong_verify_token_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			self.get(token="guess")

	def test_an_unknown_business_key_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			self.get(known=False)

	def test_a_check_that_is_not_a_subscription_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			self.get(mode="unsubscribe")


class HooksCase(unittest.TestCase):
	"""A fault here must never stop a sale or an order."""

	def invoice(self, **overrides):
		values = {
			"doctype": "Sales Invoice",
			"name": "ACC-1",
			"company": COMPANY,
			"customer": "CUST-1",
			"is_return": 0,
		}
		values.update(overrides)
		return SimpleNamespace(get=lambda key, default=None: values.get(key, default), **values)

	def queue(self, invoice, flags=None, enqueue_error=None):
		db = MagicMock()
		db.get_value.return_value = flags
		enqueue = MagicMock(side_effect=enqueue_error)
		with (
			patch.object(api.frappe, "db", db),
			patch.object(api.frappe, "enqueue", enqueue),
			patch.object(api.frappe, "log_error") as log_error,
		):
			api.queue_receipt(invoice)
		return enqueue, log_error

	def test_a_receipt_is_queued_when_the_business_has_them_on(self):
		enqueue, _log = self.queue(self.invoice(), SimpleNamespace(enabled=1, send_receipts=1))
		enqueue.assert_called_once()
		self.assertTrue(enqueue.call_args[1]["enqueue_after_commit"])
		self.assertEqual(enqueue.call_args[1]["name"], "ACC-1")

	def test_nothing_is_queued_when_receipts_are_off(self):
		enqueue, _log = self.queue(self.invoice(), SimpleNamespace(enabled=1, send_receipts=0))
		enqueue.assert_not_called()

	def test_nothing_is_queued_when_the_business_has_no_settings(self):
		enqueue, _log = self.queue(self.invoice(), None)
		enqueue.assert_not_called()

	def test_a_refund_is_not_sent_as_a_receipt(self):
		enqueue, _log = self.queue(self.invoice(is_return=1), SimpleNamespace(enabled=1, send_receipts=1))
		enqueue.assert_not_called()

	def test_the_invoice_made_at_shift_close_from_the_days_till_sales_is_not_a_second_receipt(self):
		enqueue, _log = self.queue(
			self.invoice(is_consolidated=1), SimpleNamespace(enabled=1, send_receipts=1)
		)
		enqueue.assert_not_called()

	def test_a_walk_in_sale_is_not_sent_anywhere(self):
		enqueue, _log = self.queue(
			self.invoice(customer="Walk-in Customer"), SimpleNamespace(enabled=1, send_receipts=1)
		)
		enqueue.assert_not_called()

	def test_a_queue_that_fails_does_not_fail_the_sale(self):
		_enqueue, log_error = self.queue(
			self.invoice(),
			SimpleNamespace(enabled=1, send_receipts=1),
			enqueue_error=RuntimeError("redis down"),
		)
		log_error.assert_called_once()

	def test_an_order_update_is_queued_only_when_the_business_has_them_on(self):
		for flags, expected in (
			(SimpleNamespace(enabled=1, send_order_updates=1), 1),
			(SimpleNamespace(enabled=1, send_order_updates=0), 0),
		):
			db = MagicMock()
			db.get_value.side_effect = [COMPANY, flags]
			with patch.object(api.frappe, "db", db), patch.object(api.frappe, "enqueue") as enqueue:
				api.queue_order_update("SO-1", "Ready")
			self.assertEqual(enqueue.call_count, expected)

	def test_an_order_update_that_fails_does_not_fail_the_order(self):
		db = MagicMock()
		db.get_value.side_effect = RuntimeError("db down")
		with patch.object(api.frappe, "db", db), patch.object(api.frappe, "log_error") as log_error:
			api.queue_order_update("SO-1", "Ready")
		log_error.assert_called_once()


class SettingsCase(unittest.TestCase):
	def test_a_saved_key_is_never_sent_back(self):
		doc = settings(callback_token="tok", last_tested_on=None, last_test_result="")
		with patch.object(api, "get_callback_base_url", return_value="https://pos.example.com"):
			data = api._public(doc)
		self.assertEqual(data["access_token"], api.MASK)
		self.assertEqual(data["app_secret"], api.MASK)
		self.assertNotIn("secret-token", json.dumps(data, default=str))
		self.assertNotIn("app-secret", json.dumps(data, default=str))
		self.assertEqual(
			data["webhook_url"],
			"https://pos.example.com/api/method/murzak_pos.api.whatsapp_api.whatsapp_webhook?t=tok",
		)

	def test_an_unsaved_key_shows_as_empty(self):
		doc = settings(callback_token="tok", last_tested_on=None, last_test_result="", token="", secret="")
		with patch.object(api, "get_callback_base_url", return_value="https://x"):
			data = api._public(doc)
		self.assertEqual((data["access_token"], data["app_secret"]), ("", ""))

	def test_the_templates_to_register_are_shown_with_their_names(self):
		doc = settings(callback_token="tok", last_tested_on=None, last_test_result="")
		with patch.object(api, "get_callback_base_url", return_value="https://x"):
			data = api._public(doc)
		self.assertEqual(data["templates"][rules.REMINDER]["name"], "murzak_payment_reminder")
		self.assertIn("{{1}}", data["templates"][rules.REMINDER]["body"])

	def test_ready_needs_it_switched_on_and_a_number_and_a_token(self):
		self.assertTrue(api._ready(settings()))
		self.assertFalse(api._ready(settings(enabled=0)))
		self.assertFalse(api._ready(settings(phone_number_id="")))
		self.assertFalse(api._ready(settings(token="")))
		self.assertFalse(api._ready(None))


class OutcomeCase(unittest.TestCase):
	def test_each_result_has_words_the_cashier_can_read(self):
		self.assertTrue(api._outcome({"status": "sent"})["success"])
		for status in ("no_number", "opted_out", "duplicate"):
			out = api._outcome({"status": status})
			self.assertFalse(out["success"], status)
			self.assertTrue(out["message"], status)

	def test_a_failure_shows_whatsapp_reason(self):
		self.assertEqual(
			api._outcome({"status": "failed", "error": "WhatsApp: bad token"})["message"],
			"WhatsApp: bad token",
		)


class OldMessagesCase(unittest.TestCase):
	def test_only_old_messages_are_removed(self):
		with (
			patch.object(api, "getdate", return_value=date(2026, 11, 30)),
			patch.object(api.frappe, "get_all", return_value=["A", "B"]) as get_all,
			patch.object(api.frappe, "delete_doc") as delete,
			patch.object(api.frappe, "db", MagicMock()),
		):
			api.purge_old_messages()
		self.assertEqual(get_all.call_args[1]["filters"]["creation"][0], "<")
		self.assertEqual(delete.call_count, 2)


if __name__ == "__main__":
	unittest.main()
