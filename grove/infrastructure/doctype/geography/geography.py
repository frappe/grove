# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure import tls
from grove.utils import is_hostname


class Geography(Document):
	"""A residency boundary. Traffic entering `endpoint` is served only by the boxes, pods and vendors
	in this geography, and a user pinned elsewhere is refused there. Its boxes are named under its own
	zone and serve its own wildcard certificate."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		backup_access_key_id: DF.Data | None
		backup_bucket: DF.Data | None
		backup_region: DF.Data | None
		backup_secret_access_key: DF.Password | None
		endpoint: DF.Data
		fleet_tls_cert: DF.SmallText | None
		fleet_tls_expires_on: DF.Datetime | None
		fleet_tls_key: DF.Password | None
		fleet_tls_last_output: DF.Code | None
		fleet_tls_last_run: DF.Datetime | None
		fleet_zone: DF.Data
		is_default: DF.Check
		label: DF.Data | None
	# end: auto-generated types

	@property
	def backup_environment(self):
		if not (self.backup_bucket and self.backup_access_key_id):
			return {}
		return {
			"AWS_ACCESS_KEY_ID": self.backup_access_key_id,
			"AWS_SECRET_ACCESS_KEY": self.get_password("backup_secret_access_key", raise_exception=False)
			or "",
			"AWS_DEFAULT_REGION": self.backup_region or "",
		}

	def get_backup_bucket_and_client(self):
		from grove.grove.doctype.compile_cache.compile_cache import s3_client

		env = self.backup_environment
		if not env:
			frappe.throw(f"Set the Store Backups bucket and keys on Geography {self.name} first.")
		return self.backup_bucket.removeprefix("s3://").strip("/"), s3_client(env)

	def validate(self):
		self.validate_names()
		self.validate_fixed_names()

	def on_update(self):
		"""One default: this one ticked unticks every other."""
		if self.is_default:
			frappe.db.set_value("Geography", {"is_default": 1, "name": ("!=", self.name)}, "is_default", 0)

	def validate_names(self):
		for field in ("fleet_zone", "endpoint"):
			value = (self.get(field) or "").strip()
			self.set(field, value)
			if value and not is_hostname(value):
				frappe.throw(
					f"{field} '{value}' is not a hostname: labels joined by dots, no scheme, path or port."
				)

	def validate_fixed_names(self):
		"""The gateways' DNS rows and names sit in the old values. Setting a zone for the first time is
		how a geography moves to TLS, so only changing one that was set is refused."""
		before = self.get_doc_before_save()
		moved = [
			field
			for field in ("endpoint", "fleet_zone")
			if before and before.get(field) and before.get(field) != self.get(field)
		]
		if moved and (gateways := self.gateways()):
			frappe.throw(
				f"{', '.join(gateways)} still answer at the old {' and '.join(moved)} — terminate them first."
			)

	def gateways(self):
		return frappe.get_all(
			"Gateway Server", filters={"geography": self.name, "status": ("!=", "Terminated")}, pluck="name"
		)

	@property
	def active_gateways(self):
		return frappe.get_list(
			"Gateway Server",
			filters={"geography": self.name, "status": "Active"},
			order_by="name asc",
			pluck="name",
		)

	@frappe.whitelist(methods=["POST"])
	def set_maintenance(self, on: int):
		"""Button: every Active gateway here refuses new requests while running ones finish, or
		serves again unless its own switch is on. The switch is this doc's; a job a box writes it
		to config.json."""
		self.db_set("is_in_maintenance", int(on))
		names = self.active_gateways
		for name in names:
			frappe.enqueue_doc(
				"Gateway Server", name, "apply_config", queue="short", timeout=600, enqueue_after_commit=True
			)
		frappe.msgprint(
			f"{'Starting' if int(on) else 'Ending'} maintenance on {', '.join(names) or 'no gateway'}"
			" — watch their Ansible Plays.",
			alert=True,
		)

	@property
	def tls_variables(self):
		"""Ansible vars a box here needs to front itself with TLS: the zone and its wildcard. Blank zone
		renders a box that serves :80 in the clear."""
		return {
			"fleet_zone": self.fleet_zone or "",
			"fleet_tls_cert": self.fleet_tls_cert or "",
			"fleet_tls_key": self.get_password("fleet_tls_key", raise_exception=False) or "",
		}

	@frappe.whitelist()
	def issue_fleet_certificate(self):
		"""Button: get this zone's wildcard from Let's Encrypt over DNS-01 and store it here. Does not
		ship it — provision and the daily renewal do that."""
		frappe.enqueue_doc(self.doctype, self.name, "_issue_fleet_certificate", queue="long", timeout=900)
		frappe.msgprint(
			f"Requesting a certificate for *.{self.fleet_zone} — this takes a minute.", alert=True
		)

	@failure.reports_failure()
	def _issue_fleet_certificate(self):
		tls.issue_fleet_certificate(self.name)

	@frappe.whitelist(methods=["POST"])
	def sync_blocked_ips(self):
		"""Button: the Blocked IP list onto every Active gateway here, a job a box. Nothing else puts
		a changed list on a serving box."""
		names = frappe.get_list(
			"Gateway Server", filters={"geography": self.name, "status": "Active"}, pluck="name"
		)
		if not names:
			frappe.throw(f"{self.name} has no Active gateway to sync.")
		for name in names:
			frappe.get_doc("Gateway Server", name).queue_blocked_ips()
		frappe.msgprint(f"Syncing Blocked IPs to {', '.join(names)} — watch their Ansible Plays.", alert=True)


def default_geography():
	"""The one Geography marked default, or None."""
	return frappe.db.get_value("Geography", {"is_default": 1})
