# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt

from grove.access import LIMIT_TABLES, limit_scopes, tier_spend_limit, validate_limit_rows
from grove.api.usage import REVOKED_KEY_LISTED_DAYS
from grove.billing.pricing import forget_figures, usd

MAX_ALLOWED_IPS = 50


class GroveTeam(Document):
	"""A control client's team — Central's (`TEAM-00520`) or Press's (`Press Team`) — named by the
	client's id for it. What its keys may call is decided here, not on the key: a key is revoked and
	minted again at will, the team is not. A Model Group and a vendor model are one geography's and
	reach only the keys there; a model of ours reaches every key."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.grove.doctype.allowed_ip.allowed_ip import AllowedIP
		from grove.grove.doctype.grove_model_row.grove_model_row import GroveModelRow
		from grove.grove.doctype.key_limit.key_limit import KeyLimit
		from grove.grove.doctype.model_group_row.model_group_row import ModelGroupRow
		from grove.grove.doctype.model_limit.model_limit import ModelLimit

		allow: DF.TableMultiSelect[GroveModelRow]
		allowed_ips: DF.Table[AllowedIP]
		awaiting_first_request: DF.Check
		cap_message: DF.SmallText | None
		clear_revoked_keys: DF.Check
		clear_revoked_keys_after_days: DF.Int
		deny: DF.TableMultiSelect[GroveModelRow]
		key_cap_window: DF.Literal["Monthly", "Total"]
		key_limits: DF.Table[KeyLimit]
		last_reported_at: DF.Datetime | None
		limit_scope: DF.Data | None
		limits: DF.Table[ModelLimit]
		log_payloads: DF.Check
		model_groups: DF.TableMultiSelect[ModelGroupRow]
		spend_limit_override: DF.Currency
		suspended: DF.Check
		suspended_at_grove: DF.Check
		tier: DF.Link | None
	# end: auto-generated types

	@property
	def limit_scope(self):
		"""Its tier's: a virtual field, read by the form to show the matching override table."""
		return limit_scopes({self.name: self.tier})[self.name]

	def before_insert(self):
		"""A Total team is an operator's to make: the control role inserts teams too."""
		if not self.model_groups:
			defaults = frappe.get_all("Model Group", filters={"is_default": 1}, pluck="name", order_by="name")
			for group in defaults:
				self.append("model_groups", {"model_group": group})

	def validate(self):
		# By doc, not key: one vendor key is a doc per geography, allowed in one and denied in another.
		denied = {row.model for row in self.deny}
		both = sorted(row.model_key for row in self.allow if row.model in denied)
		if both:
			frappe.throw(f"{', '.join(both)} is in both Allow and Deny")
		# Central's sync writes `suspended` as it sees the team; Grove's hold outranks it.
		if self.suspended_at_grove:
			self.suspended = 1
		for table in LIMIT_TABLES.values():
			validate_limit_rows(self.get(table))
		self.validate_spend_limit_override()
		self.validate_allowed_ips()
		# Usage a box still holds lands well inside it; landed, its records hold the key.
		if self.clear_revoked_keys and cint(self.clear_revoked_keys_after_days) < REVOKED_KEY_LISTED_DAYS:
			frappe.throw(f"Revoked keys are cleared after {REVOKED_KEY_LISTED_DAYS} days at the soonest.")

	def validate_spend_limit_override(self):
		"""It only raises the tier's limit: one set below it is refused, and a tier change past it
		lets go of it, as a job does after the tier's own raise (`Tier.clear_passed_spend_limit_overrides`).
		One a new default tier passed is left: `access.team_limits` takes the higher."""
		override = flt(self.spend_limit_override)
		if override < 0:
			frappe.throw("A spend limit override cannot be negative.")
		limit = tier_spend_limit(self.tier)
		if not override or override >= limit:
			return
		if self.has_value_changed("spend_limit_override"):
			frappe.throw(f"A spend limit override cannot be below the tier's spend limit of {usd(limit)}.")
		if self.has_value_changed("tier"):
			self.spend_limit_override = 0

	def validate_allowed_ips(self):
		"""Each row is kept as the CIDR range the gateway reads: one it cannot read fails the whole
		push. IPv4 only, the gateways having no IPv6 address to be reached on."""
		if len(self.allowed_ips) > MAX_ALLOWED_IPS:
			frappe.throw(f"Allowed IPs: at most {MAX_ALLOWED_IPS} rows, not {len(self.allowed_ips)}.")
		for row in self.allowed_ips:
			try:
				row.ip_range = str(ipaddress.IPv4Network((row.ip_range or "").strip()))
			except ValueError as e:
				frappe.throw(
					f"Allowed IPs row {row.idx}: {row.ip_range} is not an IPv4 address or CIDR range ({e})."
				)

	@property
	def allowed_ip_rows(self):
		return [{"ip_range": row.ip_range, "note": row.note or ""} for row in self.allowed_ips]

	def on_update(self):
		forget_figures(self.name)

	@frappe.whitelist()
	def set_suspended_at_grove(self, suspended: bool):
		"""Desk's Suspend Keys / Resume Keys: suspends the team as Central would, marked as Grove's
		own so Central's sync cannot lift it; nothing is revoked. Resume clears both — Central puts
		its own back on its next sync if the invoice is still unpaid."""
		self.suspended_at_grove = self.suspended = suspended
		self.save()

	def revoke_keys(self):
		names = frappe.get_list(
			"Grove API Key", filters={"team": self.name, "status": "active"}, pluck="name"
		)
		for name in names:
			key = frappe.get_doc("Grove API Key", name)
			# Closing the team goes through its suspension.
			key.flags.archive = True
			key.revoke()
		return names
