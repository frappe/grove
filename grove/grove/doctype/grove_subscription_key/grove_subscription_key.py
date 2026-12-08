# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import flt

from grove.access import team_limits
from grove.infrastructure.doctype.geography.geography import default_geography
from grove.keys import KeyMixin, add_key_indexes

DOCTYPE = "Grove Subscription Key"


class GroveSubscriptionKey(KeyMixin, Document):
	"""A key with no cap of its own: every one of a team draws on its plan's pool, `allowance`."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		api_secret: DF.Password | None
		expires_at: DF.Datetime | None
		expiry: DF.Literal["Never", "1 Day", "7 Days", "14 Days", "30 Days"]
		geography: DF.Link
		key_hash: DF.Data | None
		masked: DF.Data | None
		server: DF.Data | None
		status: DF.Literal["active", "revoked"]
		team: DF.Link
		title: DF.Data | None
	# end: auto-generated types

	def before_insert(self):
		"""Checked at the mint alone: a plan that ends leaves its keys to be revoked."""
		super().before_insert()
		self.geography = default_geography()
		if not self.geography:
			frappe.throw("Mark one Geography as default: a Subscription key works there alone.")
		if flt(frappe.db.get_value("Grove Team", self.team, "allowance")) <= 0:
			frappe.throw(f"{self.team} holds no plan, so it cannot hold a Subscription key.")

	def validate(self):
		self.validate_status()

	@staticmethod
	def adopt(api_key, team: str, title: str | None = None, server: str | None = None):
		"""A trial's API key joins `team`'s pool: a new record takes its hash, secret and mask, and
		the trial's record is revoked beside it, so one live record holds the hash and the secret
		the server holds keeps working; `server` names that server. A key adopted already answers
		its record: a retry moves nothing. Refused unless the trial's team caps over Total: a
		month's figure would follow the key onto its counter in the pool."""
		held = frappe.db.get_value(DOCTYPE, {"key_hash": api_key.key_hash, "team": team})
		if held:
			return frappe.get_doc(DOCTYPE, held)
		if api_key.status != "active":
			frappe.throw("A revoked key stays revoked. Mint a new one.")
		if team_limits(api_key.team).key_cap_window != "Total":
			frappe.throw(f"{api_key.team} caps keys by the month: what this key spent would follow it.")
		if api_key.geography != default_geography():
			frappe.throw(f"This key is of {api_key.geography}: a Subscription key is of the default one.")
		key = frappe.new_doc(DOCTYPE)
		key.team, key.title, key.status = team, title or api_key.title, "active"
		key.server = server
		key.key_hash, key.masked = api_key.key_hash, api_key.masked
		key.api_secret = api_key.get_password("api_secret", raise_exception=False)
		key.flags.adopted = True
		key.insert()
		api_key.revoke()
		frappe.get_doc(
			{
				"doctype": "Key Transfer",
				"api_key": api_key.name,
				"subscription_key": key.name,
				"from_team": api_key.team,
				"to_team": team,
				"from_title": api_key.title,
			}
		).insert()
		return key


def on_doctype_update():
	add_key_indexes(DOCTYPE)
