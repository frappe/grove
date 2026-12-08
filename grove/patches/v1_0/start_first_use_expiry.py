import frappe
from frappe.utils import add_days, now_datetime

from grove.keys import EXPIRY_DAYS


def execute():
	"""Expiry from first use is gone: a key minted with it and not yet used counts from now."""
	for rule, days in EXPIRY_DAYS.items():
		frappe.db.set_value(
			"Grove API Key",
			{"status": "active", "expiry": rule, "expires_at": ("is", "not set")},
			"expires_at",
			add_days(now_datetime(), days),
			update_modified=False,
		)
