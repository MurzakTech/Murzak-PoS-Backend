# Copyright (c) 2026, Murzak POS and Contributors
# See license.txt
"""
Tests for the WhatsApp rules: phone numbers, the messages sent, who is reminded and when, the signature on what
WhatsApp sends back, and what a customer's typed word means. No database and no network are needed.
"""

import hashlib
import hmac
import json
import unittest
from datetime import date
from typing import ClassVar

from murzak_pos.api import whatsapp_rules as rules

TODAY = date(2026, 11, 30)


class NumberCase(unittest.TestCase):
	def test_kenyan_numbers_are_written_with_the_country_code(self):
		for raw in (
			"0712 345 678",
			"712345678",
			"+254 712 345 678",
			"254712345678",
			"00254712345678",
			"0712-345-678",
		):
			self.assertEqual(rules.normalize_number(raw), "254712345678", raw)

	def test_a_new_style_01_number_works(self):
		self.assertEqual(rules.normalize_number("0112345678"), "254112345678")

	def test_numbers_from_other_countries_are_kept(self):
		self.assertEqual(rules.normalize_number("+44 7911 123456"), "447911123456")

	def test_things_that_are_not_numbers_give_nothing(self):
		for raw in (None, "", "abc", "12345", "0712", "254812345678", "07123456789", "1" * 16):
			self.assertEqual(rules.normalize_number(raw), "", raw)


class MoneyAndWordsCase(unittest.TestCase):
	def test_money_hides_empty_cents_only(self):
		self.assertEqual(rules.money(1250), "KES 1,250")
		self.assertEqual(rules.money(1250.5), "KES 1,250.50")
		self.assertEqual(rules.money(None), "KES 0")
		self.assertEqual(rules.money("x"), "KES 0")

	def test_a_template_value_has_no_new_lines_or_double_spaces(self):
		self.assertEqual(rules.clean_param("a\n\nb\t c   d"), "a b c d")

	def test_an_empty_template_value_is_replaced_because_whatsapp_refuses_it(self):
		self.assertEqual(rules.clean_param("  "), "-")
		self.assertEqual(rules.clean_param(None), "-")

	def test_a_very_long_value_is_cut(self):
		self.assertEqual(len(rules.clean_param("x" * 1000)), rules.MAX_PARAM_LENGTH)

	def test_lateness_in_words(self):
		self.assertEqual(rules.lateness_text(0), "due now")
		self.assertEqual(rules.lateness_text(1), "1 day overdue")
		self.assertEqual(rules.lateness_text(12), "12 days overdue")


class HowToPayCase(unittest.TestCase):
	paybill: ClassVar[dict] = {
		"is_active": 1,
		"shortcode": "123456",
		"shortcode_type": "Paybill",
		"till_number": "",
	}
	till: ClassVar[dict] = {
		"is_active": 1,
		"shortcode": "123456",
		"shortcode_type": "BuyGoods",
		"till_number": "987654",
	}

	def test_the_business_own_words_win(self):
		self.assertEqual(
			rules.payment_instructions(self.paybill, "Pay to Equity 0123", "Amina"), "Pay to Equity 0123"
		)

	def test_a_paybill_names_the_account(self):
		self.assertEqual(
			rules.payment_instructions(self.paybill, "", "Amina"),
			"Pay by M-Pesa Paybill 123456, account Amina.",
		)

	def test_a_till_gives_the_till_number(self):
		self.assertEqual(rules.payment_instructions(self.till, "", "Amina"), "Pay by M-Pesa Till 987654.")

	def test_with_no_mpesa_the_customer_is_asked_to_pay_at_the_shop(self):
		self.assertEqual(rules.payment_instructions(None, "", "Amina"), "Please pay at the shop.")
		self.assertEqual(
			rules.payment_instructions({**self.paybill, "is_active": 0}, "", "Amina"),
			"Please pay at the shop.",
		)


class MessageShapeCase(unittest.TestCase):
	def test_a_template_message_carries_the_name_language_and_values_in_order(self):
		payload = rules.template_message("254712345678", "murzak_receipt", "en", ["Amina", "Duka", "#0033"])
		self.assertEqual(payload["messaging_product"], "whatsapp")
		self.assertEqual(payload["type"], "template")
		self.assertEqual(payload["to"], "254712345678")
		self.assertEqual(payload["template"]["name"], "murzak_receipt")
		self.assertEqual(payload["template"]["language"], {"code": "en"})
		params = payload["template"]["components"][0]["parameters"]
		self.assertEqual([p["text"] for p in params], ["Amina", "Duka", "#0033"])
		self.assertTrue(all(p["type"] == "text" for p in params))

	def test_a_template_with_no_values_has_no_components(self):
		self.assertNotIn("components", rules.template_message("1", "hello_world", "en_US", [])["template"])

	def test_a_template_message_with_no_language_falls_back_to_english(self):
		self.assertEqual(rules.template_message("1", "x", "", ["a"])["template"]["language"], {"code": "en"})

	def test_a_text_message(self):
		payload = rules.text_message("254712345678", "Hello")
		self.assertEqual(payload["type"], "text")
		self.assertEqual(payload["text"], {"preview_url": False, "body": "Hello"})

	def test_the_log_shows_the_words_the_customer_read(self):
		values = rules.reminder_values("Amina", "Duka", 1500, 9, "Pay by M-Pesa Till 1.")
		text = rules.template_preview("murzak_payment_reminder", values, rules.REMINDER)
		self.assertIn("Hello Amina", text)
		self.assertIn("KES 1,500", text)
		self.assertIn("9 days overdue", text)
		self.assertNotIn("{{", text)

	def test_every_template_has_the_variables_its_values_fill(self):
		self.assertEqual(
			len(rules.receipt_values("A", "S", "#1", 10, 0)),
			len(rules.TEMPLATE_TEXT[rules.RECEIPT]["variables"]),
		)
		self.assertEqual(
			len(rules.reminder_values("A", "S", 10, 1, "x")),
			len(rules.TEMPLATE_TEXT[rules.REMINDER]["variables"]),
		)
		self.assertEqual(
			len(rules.order_update_values("A", "SO-1", "S", "Ready", "")),
			len(rules.TEMPLATE_TEXT[rules.ORDER_UPDATE]["variables"]),
		)

	def test_every_template_body_names_each_of_its_variables_once(self):
		for kind, spec in rules.TEMPLATE_TEXT.items():
			for number in range(1, len(spec["variables"]) + 1):
				self.assertEqual(spec["body"].count("{{" + str(number) + "}}"), 1, f"{kind} {number}")


class ReminderDueCase(unittest.TestCase):
	def due(self, late, count=0, since=None, first=1, repeat=7, maximum=3):
		return rules.reminder_due(late, count, since, first, repeat, maximum)

	def test_nothing_is_sent_before_the_first_day(self):
		self.assertEqual(self.due(0), "not_late_yet")
		self.assertIsNone(self.due(1))

	def test_the_first_reminder_goes_straight_away_once_late(self):
		self.assertIsNone(self.due(30, count=0))

	def test_the_next_waits_for_the_repeat_days(self):
		self.assertEqual(self.due(10, count=1, since=3), "waiting")
		self.assertIsNone(self.due(10, count=1, since=7))

	def test_it_stops_at_the_limit(self):
		self.assertEqual(self.due(60, count=3, since=30), "limit_reached")

	def test_settings_are_kept_within_safe_limits(self):
		schedule = rules.reminder_settings(
			{
				"reminder_first_after_days": -5,
				"reminder_repeat_days": 0,
				"reminder_max": 99,
				"reminder_min_amount": -1,
			}
		)
		self.assertEqual(
			schedule, {"first_after": 0, "repeat_every": 1, "max_reminders": 10, "min_amount": 0.0}
		)

	def test_a_setting_that_is_not_a_number_uses_the_default(self):
		schedule = rules.reminder_settings({"reminder_first_after_days": "x", "reminder_max": None})
		self.assertEqual(schedule["first_after"], rules.DEFAULT_FIRST_AFTER_DAYS)
		self.assertEqual(schedule["max_reminders"], rules.DEFAULT_MAX_REMINDERS)


class SendingWindowCase(unittest.TestCase):
	def test_reminders_go_from_the_chosen_hour_until_the_evening(self):
		self.assertFalse(rules.in_sending_window(8, 9))
		for hour in (9, 12, 19):
			self.assertTrue(rules.in_sending_window(hour, 9), hour)
		self.assertFalse(rules.in_sending_window(20, 9))
		self.assertFalse(rules.in_sending_window(23, 9))

	def test_a_late_choice_still_gets_its_own_hour(self):
		self.assertTrue(rules.in_sending_window(21, 21))
		self.assertFalse(rules.in_sending_window(22, 21))
		self.assertFalse(rules.in_sending_window(20, 21))


class PlanCase(unittest.TestCase):
	schedule: ClassVar[dict] = {"first_after": 1, "repeat_every": 7, "max_reminders": 3, "min_amount": 0}

	def item(self, customer="C1", mobile="0712345678", amount=1000, late=5):
		return {
			"customer": customer,
			"name": customer,
			"mobile": mobile,
			"amount": amount,
			"days_overdue": late,
		}

	def plan(self, items, history=None, opted_out=None, schedule=None):
		return rules.plan_reminders(
			items,
			TODAY,
			history or (lambda c, s: {"count": 0, "last": None}),
			opted_out or set(),
			schedule or self.schedule,
		)

	def test_a_late_customer_with_a_number_is_reminded(self):
		out = self.plan([self.item()])
		self.assertEqual(len(out["send"]), 1)
		first = out["send"][0]
		self.assertEqual(first["number"], "254712345678")
		self.assertEqual(first["reminder_number"], 1)
		self.assertEqual(first["cycle_start"], "2026-11-25")
		self.assertEqual(out["skipped"], [])

	def test_the_reason_each_customer_is_left_out_is_given(self):
		out = self.plan(
			[
				self.item("A", mobile=""),
				self.item("B", mobile="0722000000"),
				self.item("C", amount=0.5),
			],
			opted_out={"254722000000"},
			schedule={**self.schedule, "min_amount": 10},
		)
		self.assertEqual(out["send"], [])
		self.assertEqual(
			{s["customer"]: s["reason"] for s in out["skipped"]},
			{"A": "no_number", "B": "opted_out", "C": "too_small"},
		)

	def test_the_count_comes_from_the_history_since_the_stretch_began(self):
		asked = []

		def history(customer, since):
			asked.append((customer, since))
			return {"count": 1, "last": date(2026, 11, 28)}

		out = self.plan([self.item(late=10)], history=history)
		self.assertEqual(asked, [("C1", date(2026, 11, 20))])
		self.assertEqual(out["skipped"][0]["reason"], "waiting")

	def test_a_second_reminder_is_numbered_two(self):
		out = self.plan([self.item(late=20)], history=lambda c, s: {"count": 1, "last": date(2026, 11, 20)})
		self.assertEqual(out["send"][0]["reminder_number"], 2)

	def test_a_customer_at_the_limit_is_left_alone(self):
		out = self.plan([self.item(late=60)], history=lambda c, s: {"count": 3, "last": date(2026, 11, 1)})
		self.assertEqual(out["skipped"][0]["reason"], "limit_reached")

	def test_the_message_key_differs_for_each_reminder_and_each_stretch(self):
		one = rules.cycle_key("Acme", rules.REMINDER, "C1", "2026-11-25", 1)
		two = rules.cycle_key("Acme", rules.REMINDER, "C1", "2026-11-25", 2)
		later = rules.cycle_key("Acme", rules.REMINDER, "C1", "2026-12-25", 1)
		self.assertEqual(len({one, two, later}), 3)
		self.assertEqual(one, "Acme|Payment reminder|C1|2026-11-25|1")


class SignatureCase(unittest.TestCase):
	body = b'{"object":"whatsapp_business_account"}'

	def sign(self, secret, body=None):
		return "sha256=" + hmac.new(secret.encode(), body or self.body, hashlib.sha256).hexdigest()

	def test_the_right_signature_passes(self):
		self.assertTrue(rules.verify_signature("s3cret", self.body, self.sign("s3cret")))

	def test_a_signature_made_with_another_secret_fails(self):
		self.assertFalse(rules.verify_signature("s3cret", self.body, self.sign("other")))

	def test_a_changed_body_fails(self):
		self.assertFalse(rules.verify_signature("s3cret", self.body + b" ", self.sign("s3cret")))

	def test_without_a_secret_nothing_can_be_proved(self):
		self.assertFalse(rules.verify_signature("", self.body, self.sign("")))
		self.assertFalse(rules.verify_signature(None, self.body, "sha256=abc"))

	def test_a_missing_or_malformed_header_fails(self):
		self.assertFalse(rules.verify_signature("s3cret", self.body, None))
		self.assertFalse(rules.verify_signature("s3cret", self.body, "abc"))
		self.assertFalse(rules.verify_signature("s3cret", None, self.sign("s3cret")))


def payload(statuses=None, messages=None, contacts=None, phone_number_id="111"):
	return {
		"entry": [
			{
				"changes": [
					{
						"value": {
							"metadata": {"phone_number_id": phone_number_id},
							"statuses": statuses or [],
							"messages": messages or [],
							"contacts": contacts or [],
						}
					}
				]
			}
		]
	}


class WebhookCase(unittest.TestCase):
	def test_a_delivery_report_is_read(self):
		out = rules.parse_webhook(
			payload(statuses=[{"id": "wamid.1", "status": "delivered", "recipient_id": "2547"}])
		)
		self.assertEqual(out["phone_number_ids"], {"111"})
		self.assertEqual(out["statuses"][0]["id"], "wamid.1")
		self.assertEqual(out["statuses"][0]["status"], rules.DELIVERED)

	def test_a_failure_carries_its_reason(self):
		out = rules.parse_webhook(
			payload(
				statuses=[
					{"id": "w", "status": "failed", "errors": [{"code": 131026, "title": "Undeliverable"}]}
				]
			)
		)
		self.assertEqual(out["statuses"][0]["status"], rules.FAILED)
		self.assertEqual(out["statuses"][0]["error_code"], 131026)
		self.assertEqual(out["statuses"][0]["error_text"], "Undeliverable")

	def test_a_customer_message_is_read_with_their_name(self):
		out = rules.parse_webhook(
			payload(
				messages=[{"id": "m1", "from": "254712345678", "type": "text", "text": {"body": "BALANCE"}}],
				contacts=[{"wa_id": "254712345678", "profile": {"name": "Amina"}}],
			)
		)
		self.assertEqual(
			out["messages"],
			[{"id": "m1", "from": "254712345678", "name": "Amina", "type": "text", "text": "BALANCE"}],
		)

	def test_a_picture_has_no_text(self):
		out = rules.parse_webhook(
			payload(messages=[{"id": "m1", "from": "2547", "type": "image", "image": {}}])
		)
		self.assertEqual(out["messages"][0]["text"], "")

	def test_rubbish_is_left_out_not_guessed_at(self):
		out = rules.parse_webhook(
			payload(
				statuses=[{"status": "delivered"}, {"id": "x", "status": "mystery"}],
				messages=[{"id": "m"}, {"from": "2547"}],
			)
		)
		self.assertEqual(out["statuses"], [])
		self.assertEqual(out["messages"], [])

	def test_empty_or_missing_payloads_are_safe(self):
		for value in (None, {}, {"entry": None}, {"entry": [None]}, {"entry": [{"changes": [None]}]}):
			out = rules.parse_webhook(value)
			self.assertEqual((out["statuses"], out["messages"]), ([], []))

	def test_a_message_only_moves_forward(self):
		self.assertTrue(rules.moves_forward(rules.QUEUED, rules.SENT))
		self.assertTrue(rules.moves_forward(rules.SENT, rules.READ))
		self.assertFalse(rules.moves_forward(rules.READ, rules.DELIVERED))
		self.assertFalse(rules.moves_forward(rules.DELIVERED, rules.SENT))
		self.assertFalse(rules.moves_forward(rules.SENT, rules.SENT))

	def test_a_failure_cannot_undo_a_delivery(self):
		self.assertTrue(rules.moves_forward(rules.SENT, rules.FAILED))
		self.assertFalse(rules.moves_forward(rules.DELIVERED, rules.FAILED))
		self.assertFalse(rules.moves_forward(rules.READ, rules.FAILED))


class KeywordCase(unittest.TestCase):
	def test_the_four_words(self):
		self.assertEqual(rules.parse_keyword("STOP"), "stop")
		self.assertEqual(rules.parse_keyword("start"), "start")
		self.assertEqual(rules.parse_keyword("Balance"), "balance")
		self.assertEqual(rules.parse_keyword("help"), "help")

	def test_case_spaces_and_punctuation_are_ignored(self):
		self.assertEqual(rules.parse_keyword("  Stop!  "), "stop")
		self.assertEqual(rules.parse_keyword("opt out"), "stop")
		self.assertEqual(rules.parse_keyword("how much?"), "balance")

	def test_a_sentence_is_not_a_keyword(self):
		self.assertIsNone(rules.parse_keyword("please stop calling me about the order"))
		self.assertIsNone(rules.parse_keyword("I want to start an order"))
		self.assertIsNone(rules.parse_keyword(""))
		self.assertIsNone(rules.parse_keyword(None))

	def test_replies_name_the_shop(self):
		self.assertIn("Duka", rules.stop_reply("Duka"))
		self.assertIn("START", rules.stop_reply("Duka"))
		self.assertIn("BALANCE", rules.help_reply("Duka"))

	def test_the_balance_reply_gives_the_amount_and_how_to_pay(self):
		text = rules.balance_reply("Duka", "Amina", 2500, "Pay by M-Pesa Till 1.")
		self.assertIn("KES 2,500", text)
		self.assertIn("Pay by M-Pesa Till 1.", text)

	def test_a_balance_of_nothing_says_so(self):
		self.assertIn("nothing", rules.balance_reply("Duka", "Amina", 0, "x"))


class ErrorCase(unittest.TestCase):
	def test_a_number_not_on_whatsapp_is_never_retried(self):
		self.assertEqual(rules.error_class(131026), "permanent")

	def test_a_template_problem_is_never_retried(self):
		self.assertEqual(rules.error_class(132001), "permanent")

	def test_a_stale_key_needs_the_connection_fixed(self):
		self.assertEqual(rules.error_class(190), "config")
		self.assertEqual(rules.error_class("190"), "config")

	def test_anything_else_is_tried_again_later(self):
		self.assertEqual(rules.error_class(130429), "retry")
		self.assertEqual(rules.error_class(None), "retry")
		self.assertEqual(rules.error_class("x"), "retry")


class SettingsProblemCase(unittest.TestCase):
	def test_what_is_missing_is_named_in_order(self):
		self.assertIn("phone number ID", rules.settings_problem({}))
		self.assertIn("access token", rules.settings_problem({"phone_number_id": "1"}))
		self.assertIn("app secret", rules.settings_problem({"phone_number_id": "1", "has_token": True}))

	def test_a_complete_connection_has_no_problem(self):
		self.assertIsNone(
			rules.settings_problem({"phone_number_id": "1", "has_token": True, "has_secret": True})
		)


class JsonCase(unittest.TestCase):
	def test_payloads_survive_a_json_round_trip(self):
		payload_ = rules.template_message("1", "x", "en", ["a"])
		self.assertEqual(json.loads(json.dumps(payload_)), payload_)
