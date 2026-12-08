# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import hashlib
import secrets

import frappe
from frappe.utils import add_days, get_datetime, now_datetime

from grove.billing.pricing import forget_figures

KEY_PREFIX = "gr_"
# The expiry rules, days after the mint; Never is not in it.
EXPIRY_DAYS = {"1 Day": 1, "7 Days": 7, "14 Days": 14, "30 Days": 30}
# The API table first: a name is looked up in this order.
KEY_DOCTYPES = ("Grove API Key", "Grove Subscription Key")


def hash_secret(secret: str) -> str:
	"""The Redis key id the gateway uses = sha256 of the full presented key."""
	return hashlib.sha256(secret.encode()).hexdigest()


class KeyMixin:
	"""What a Grove API Key and a Grove Subscription Key share: the secret, the expiry, the revoke."""

	def before_insert(self):
		# Blank is no title: NULL, which the (title, team) unique index never counts as a twin.
		self.title = self.title or None
		# `adopt` hands a trial key's secret over; a flag, so no request can name its own hash.
		if not self.flags.adopted:
			self.set_secret(KEY_PREFIX + secrets.token_hex(24))
		days = EXPIRY_DAYS.get(self.expiry)
		self.expires_at = add_days(self.creation, days) if days else None

	def set_secret(self, secret):
		self.key_hash = hash_secret(secret)
		self.api_secret = secret
		self.masked = f"{secret[: len(KEY_PREFIX) + 4]}…"

	def on_update(self):
		forget_figures(self.team)

	def validate_status(self):
		before = self.get_doc_before_save()
		if before and before.status == "revoked" and self.status != "revoked":
			frappe.throw("A revoked key stays revoked. Mint a new one.")

	@frappe.whitelist()
	def revoke(self):
		"""The row stays as the record that it existed and when it stopped, and the gateways' copy
		goes when the next sync prunes the unprojected key."""
		self.status = "revoked"
		self.save()

	def extend_expiry(self, days: int):
		"""`days` more from now, or from its moment when that is later — the arithmetic of the trial
		it follows. A key without a moment (Never) keeps none. No `modified` bump: the wire carries
		no expiry, so the boxes have nothing to learn."""
		if self.status != "active":
			frappe.throw("A revoked key stays revoked. Mint a new one.")
		if days <= 0:
			frappe.throw("Enter a positive number of days.")
		if not self.expires_at:
			return
		later = max(get_datetime(self.expires_at), now_datetime())
		self.db_set("expires_at", add_days(later, days), update_modified=False)
		forget_figures(self.team)


def all_keys(**query):
	"""Rows of both key doctypes, past permissions: for the sync and the landing."""
	return [row for doctype in KEY_DOCTYPES for row in frappe.get_all(doctype, **query)]


def add_key_indexes(doctype):
	"""The hash is what the gateways key on and what every lookup here uses: unique, so a
	collision, however unlikely at 192 random bits, refuses the insert rather than merging two
	keys into one, and indexed, so a lookup by hash does not scan the table."""
	frappe.db.add_unique(doctype, ["key_hash"], constraint_name="unique_key_hash")
	# A title is set once and used once per team, ever, revoked keys included: Press titles a trial
	# site's key by the site, and a site must never get a second. NULL titles do not collide.
	# Title leads: Frappe names a twin by the index's first column ("Title must be unique").
	frappe.db.add_unique(doctype, ["title", "team"], constraint_name="unique_title_team")


def revoke_expired():
	"""Hourly, over both key doctypes. One that fails is logged and left for the next hour, the
	rest still go."""
	for doctype in KEY_DOCTYPES:
		# `is set` first: a bare `<=` reads a NULL as year 1 and would take every Never key.
		due = frappe.get_all(
			doctype,
			filters=[
				["status", "=", "active"],
				["expires_at", "is", "set"],
				["expires_at", "<=", now_datetime()],
			],
			pluck="name",
		)
		for name in due:
			try:
				frappe.get_doc(doctype, name).revoke()
			except Exception:
				frappe.log_error(title=f"Expired key {name} could not be revoked")
