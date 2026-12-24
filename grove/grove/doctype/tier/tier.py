# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt

from grove import failure
from grove.access import DEFAULT_LIMITS, LIMIT_TABLES, default_tier, validate_limit_rows
from grove.billing.pricing import forget_figures


class Tier(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.grove.doctype.key_limit.key_limit import KeyLimit
		from grove.grove.doctype.model_limit.model_limit import ModelLimit

		key_limits: DF.Table[KeyLimit]
		limit_scope: DF.Literal["Model", "Key"]
		limits: DF.Table[ModelLimit]
		max_realtime_sessions: DF.Int
		spend_limit: DF.Currency
	# end: auto-generated types

	def validate(self):
		if flt(self.spend_limit) < 0:
			frappe.throw("A spend limit cannot be negative.")
		self.validate_spend_limit_is_not_lowered()
		for table in LIMIT_TABLES.values():
			validate_limit_rows(self.get(table))

	def validate_spend_limit_is_not_lowered(self):
		before = self.get_doc_before_save()
		if not before or flt(self.spend_limit) >= flt(before.spend_limit):
			return
		# A Total team has no spend limit, so its keys do not hold this one up.
		teams = frappe.get_all(
			"Grove Team",
			filters={"tier": ("in", self.team_tiers), "key_cap_window": ("!=", "Total")},
			pluck="name",
		)
		holder = teams and frappe.db.get_value(
			"Grove API Key", {"team": ("in", teams), "status": "active"}, "team"
		)
		if holder:
			frappe.throw(f"Team {holder} holds an active key, so this tier's spend limit cannot be lowered.")

	@property
	def team_tiers(self):
		"""What a team on the tier names: the tier, or nothing when it is the default."""
		return [self.name, ""] if self.name == default_tier() else [self.name]

	def on_update(self):
		"""Every team on the tier shows its new limits at once. A raised spend limit queues the
		clearing of the overrides it passed."""
		# ponytail: one cache delete per team; a pattern delete if a tier ever holds a lakh of them.
		for team in frappe.get_all("Grove Team", filters={"tier": ("in", self.team_tiers)}, pluck="name"):
			forget_figures(team)
		before = self.get_doc_before_save()
		if before and flt(self.spend_limit) > flt(before.spend_limit):
			frappe.enqueue_doc(
				"Tier", self.name, "clear_passed_spend_limit_overrides", enqueue_after_commit=True
			)

	@failure.reports_failure()
	def clear_passed_spend_limit_overrides(self):
		"""Job: a team's `spend_limit_override` this tier's limit is now above goes. Nothing waits
		on it: `access.team_limits` already takes the higher of the two."""
		teams = frappe.get_all(
			"Grove Team",
			filters={"tier": ("in", self.team_tiers), "spend_limit_override": (">", 0)},
			fields=["name", "spend_limit_override"],
		)
		passed = [team.name for team in teams if flt(team.spend_limit_override) < flt(self.spend_limit)]
		if passed:
			frappe.db.set_value("Grove Team", {"name": ("in", passed)}, "spend_limit_override", 0)


def copied(rows):
	fields = ("model", "metric", "window", "value")
	return [{field: row.get(field) for field in fields if row.get(field) is not None} for row in rows]


def ensure(name):
	"""`name`, inserted as a copy of the default tier when Grove has not seen it: Central names a
	team's tier and the sync never refuses one; the operator tunes the new tier in Desk."""
	if frappe.db.exists("Tier", name):
		return name
	default = default_tier()
	if default:
		source = frappe.get_doc("Tier", default)
	else:
		source = frappe._dict(limits=DEFAULT_LIMITS, key_limits=[])
	frappe.get_doc(
		{
			"doctype": "Tier",
			"__newname": name,
			"spend_limit": flt(source.get("spend_limit")),
			"max_realtime_sessions": cint(source.get("max_realtime_sessions")),
			"limit_scope": source.get("limit_scope") or "Model",
			"limits": copied(source.limits),
			"key_limits": copied(source.key_limits),
		}
	).insert()
	return name
