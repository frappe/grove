# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class KeyTransfer(Document):
	"""One hand-over of a Grove API Key between teams, written by `GroveAPIKey.transfer`, or into
	a plan's pool, by `GroveSubscriptionKey.adopt`, which names the record that took it over:
	`creation` is when and `owner` who. Never read to decide anything."""


def transfers_of(keys):
	"""{key: its hand-overs, oldest first}, an adoption under both of its records."""
	rows = frappe.get_list(
		"Key Transfer",
		or_filters={"api_key": ("in", keys), "subscription_key": ("in", keys)},
		fields=["api_key", "subscription_key", "from_team", "to_team", "creation"],
		order_by="creation",
	)
	transfers = {}
	for row in rows:
		for key in {row.pop("api_key"), row.pop("subscription_key")} & set(keys):
			transfers.setdefault(key, []).append(row)
	return transfers
