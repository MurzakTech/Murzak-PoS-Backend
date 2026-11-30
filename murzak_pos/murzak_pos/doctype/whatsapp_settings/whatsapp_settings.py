# Copyright (c) 2026, Murzak POS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from murzak_pos.api import whatsapp_rules as rules


class WhatsAppSettings(Document):
	def validate(self):
		for field in ("phone_number_id", "business_account_id"):
			value = (self.get(field) or "").strip()
			if value and not value.isdigit():
				frappe.throw(_("{0} must be digits only.").format(self.meta.get_label(field)))
			self.set(field, value)

		hour = frappe.utils.cint(self.send_hour)
		if not 0 <= hour <= 23:
			frappe.throw(_("The hour must be between 0 and 23."))
		if not 1 <= frappe.utils.cint(self.reminder_max) <= rules.MAX_REMINDER_LIMIT:
			frappe.throw(
				_("Reminders per overdue stretch must be between 1 and {0}.").format(rules.MAX_REMINDER_LIMIT)
			)
		if frappe.utils.cint(self.reminder_repeat_days) < 1:
			frappe.throw(_("Remind again after at least 1 day."))

		for field in ("template_receipt", "template_reminder", "template_order_update"):
			name = (self.get(field) or "").strip()
			if name and not all(c.islower() or c.isdigit() or c == "_" for c in name):
				frappe.throw(_("A template name uses lower case letters, digits and underscores only."))
			self.set(field, name)

		if self.enabled:
			problem = rules.settings_problem(
				{
					"phone_number_id": self.phone_number_id,
					"has_token": bool(self.get_password("access_token", raise_exception=False)),
					"has_secret": bool(self.get_password("app_secret", raise_exception=False)),
				}
			)
			if problem:
				frappe.throw(_(problem))
