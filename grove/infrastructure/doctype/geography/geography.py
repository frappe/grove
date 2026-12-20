# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure import tls
from grove.infrastructure.cloud_provider.dns import NO_ZONE, Route53Client, Route53Error, gateway_row
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob
from grove.utils import is_hostname


class Geography(Document):
	"""A residency boundary. Traffic entering `endpoint` is served only by the boxes, pods and vendors
	in this geography, and a user pinned elsewhere is refused there. Its boxes are named under its own
	zone and serve its own wildcard certificate. `endpoints` lists every host its gateways answer on:
	the primary, whose row is its `endpoint` and `fleet_zone`, and the ones a Geography Endpoint Move
	left behind."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.infrastructure.doctype.geography_endpoint.geography_endpoint import GeographyEndpoint

		backup_access_key_id: DF.Data | None
		backup_bucket: DF.Data | None
		backup_region: DF.Data | None
		backup_secret_access_key: DF.Password | None
		endpoints: DF.Table[GeographyEndpoint]
		fleet_tls_cert: DF.SmallText | None
		fleet_tls_expires_on: DF.Datetime | None
		fleet_tls_key: DF.Password | None
		fleet_tls_last_output: DF.Code | None
		fleet_tls_last_run: DF.Datetime | None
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
		self.validate_kept_rows()
		self.set_primary_row()
		self.validate_fixed_names()

	def onload(self):
		"""The form lets the Endpoints table be typed in only while no gateway is live."""
		self.set_onload("has_gateways", bool(self.gateways()))

	@property
	def primary_row(self):
		return next((row for row in self.endpoints if row.is_primary), None)

	@property
	def endpoint(self):
		"""The public host handed to callers: the primary row's."""
		row = self.primary_row
		return row.endpoint if row else ""

	@property
	def fleet_zone(self):
		"""The hosted zone every box here is named under: the primary row's. Blank = no TLS."""
		row = self.primary_row
		return (row.hosted_zone or "") if row else ""

	def on_update(self):
		"""One default: this one ticked unticks every other."""
		if self.is_default:
			frappe.db.set_value("Geography", {"is_default": 1, "name": ("!=", self.name)}, "is_default", 0)

	def validate_names(self):
		for row in self.endpoints:
			for field in ("endpoint", "hosted_zone"):
				value = (getattr(row, field) or "").strip()
				setattr(row, field, value)
				if value and not is_hostname(value):
					frappe.throw(
						f"{field} '{value}' is not a hostname: labels joined by dots, no scheme, path or port."
					)

	def validate_fixed_names(self):
		"""The gateways' DNS rows and names sit in the old values, so with a gateway live the primary
		row is neither typed over nor swapped for another: a Geography Endpoint Move changes it.
		Setting a zone for the first time is how a geography moves to TLS, so only changing one
		that was set is refused."""
		before = self.get_doc_before_save()
		moved = [
			label
			for field, label in (("endpoint", "endpoint"), ("fleet_zone", "hosted zone"))
			if before and getattr(before, field) and getattr(before, field) != getattr(self, field)
		]
		if moved and not self.is_being_moved and (gateways := self.gateways()):
			frappe.throw(
				f"{', '.join(gateways)} still answer at the old {' and '.join(moved)} — make a "
				"Geography Endpoint Move."
			)

	def get_move(self, *statuses):
		"""This geography's Geography Endpoint Move, a Grove Job, in one of `statuses`: at most one
		is unfinished at a time. → its name and arguments, or None."""
		return frappe.db.get_value(
			"Grove Job",
			{
				"job_type": "Geography Endpoint Move",
				"reference_doctype": self.doctype,
				"reference_name": self.name,
				"status": ("in", statuses),
			},
			["name", "arguments"],
			as_dict=True,
		)

	@property
	def is_being_moved(self):
		"""Whether a running Geography Endpoint Move names the zone and endpoint this doc now has."""
		move = self.get_move("Running")
		if not move:
			return False
		names = frappe.parse_json(move.arguments)
		return (names.fleet_zone, names.endpoint) == (self.fleet_zone, self.endpoint)

	@property
	def unfinished_move(self):
		"""The Geography Endpoint Move that has started on this geography and not finished, if any."""
		move = self.get_move("Running", "Failure")
		return move.name if move else None

	@frappe.whitelist()
	def move_endpoint(self, fleet_zone: str, endpoint: str):
		"""Button: a Geography Endpoint Move for this geography, ready to Start from its form."""
		name = GroveJob.create(self, "Geography Endpoint Move", fleet_zone=fleet_zone, endpoint=endpoint)
		frappe.msgprint(f"Grove Job {name} is ready — Start it there.", alert=True)
		return name

	def validate_kept_rows(self):
		"""A row leaves only by its Remove, which deletes its DNS records and reissues the certificate
		without it. A row dropped by a save would leave both behind."""
		before = self.get_doc_before_save()
		kept = {row.name for row in self.endpoints}
		dropped = [
			row.endpoint
			for row in (before.endpoints if before else [])
			if row.name not in kept and row.endpoint != self.flags.removing_endpoint
		]
		if dropped:
			frappe.throw(f"{', '.join(dropped)} still answers — take it away with its row's Remove.")

	def set_primary_row(self):
		"""One row is the primary. A table typed by hand has its first row ticked."""
		ticked = [row.endpoint for row in self.endpoints if row.is_primary]
		if len(ticked) > 1:
			frappe.throw(f"One endpoint is the primary — {' and '.join(ticked)} are both ticked.")
		if self.endpoints and not ticked:
			self.endpoints[0].is_primary = 1

	def gateways(self):
		return self.get_live_boxes("Gateway Server")

	def get_live_boxes(self, doctype, **filters):
		"""Names of this geography's boxes of one kind that are not Terminated."""
		filters = {"geography": self.name, "status": ("!=", "Terminated"), **filters}
		return frappe.get_all(doctype, filters=filters, pluck="name")

	@property
	def certificate_names(self):
		"""What this geography's certificate lists: its zone, the wildcard, and each endpoint
		neither covers."""
		return tls.get_certificate_names(self.fleet_zone, [row.endpoint for row in self.endpoints])

	def get_gateway_rows(self, endpoint, exclude=None):
		"""One multivalue row at `endpoint` per gateway that is in DNS: not Terminated, and holding
		the health check its row at the primary names."""
		gateways = frappe.get_all(
			"Gateway Server",
			filters={
				"geography": self.name,
				"status": ("!=", "Terminated"),
				"health_check_id": ("is", "set"),
				"public_ip": ("is", "set"),
				"name": ("!=", exclude or ""),
			},
			fields=["name", "public_ip", "health_check_id"],
		)
		return [
			gateway_row(endpoint, gateway.public_ip, gateway.name, gateway.health_check_id)
			for gateway in gateways
		]

	def sync_other_endpoints(self, exclude=None):
		"""Every endpoint but the primary made to answer with the gateways in DNS, less `exclude`, a
		gateway on its way out. What keeps an address this geography moved off from pointing at a
		box that is gone. The primary is each gateway's own to write."""
		others = [row for row in self.endpoints if not row.is_primary]
		if not others:
			return
		client = Route53Client(*tls.dns_credentials())
		for row in others:
			client.replace_gateway_rows(
				row.hosted_zone, row.endpoint, self.get_gateway_rows(row.endpoint, exclude)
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

	def set_names(self, fleet_zone, endpoint):
		"""A Geography Endpoint Move's change: `endpoint`'s row, added unless this geography still
		holds it, is the primary and lives in `fleet_zone`. The endpoint it leaves stays a row."""
		row = next((row for row in self.endpoints if row.endpoint == endpoint), None)
		row = row or self.append("endpoints", {})
		for other in self.endpoints:
			other.is_primary = int(other is row)
		row.endpoint, row.hosted_zone = endpoint, fleet_zone
		self.save()

	@frappe.whitelist(methods=["POST"])
	def remove_endpoint(self, endpoint: str):
		"""Row button: stop answering at an endpoint this geography moved off."""
		self.get_removable_row(endpoint)
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"_remove_endpoint",
			queue="long",
			timeout=900,
			enqueue_after_commit=True,
			endpoint=endpoint,
		)
		frappe.msgprint(f"Removing {endpoint} — this takes a minute.", alert=True)

	def get_removable_row(self, endpoint):
		row = next((row for row in self.endpoints if row.endpoint == endpoint), None)
		if not row:
			frappe.throw(f"Geography {self.name} has no endpoint {endpoint}.")
		if row.is_primary:
			frappe.throw(f"{endpoint} is the primary — move to another endpoint first.")
		if move := self.unfinished_move:
			# A reissue now would push a certificate without the names the unmoved boxes are dialled at.
			frappe.throw(f"Geography Endpoint Move {move} (a Grove Job) is unfinished — finish it first.")
		return row

	@failure.reports_failure()
	def _remove_endpoint(self, endpoint):
		"""Its records, then the row, then a certificate that no longer lists it."""
		row = self.get_removable_row(endpoint)
		try:
			Route53Client(*tls.dns_credentials()).delete_records_at(row.hosted_zone, [endpoint])
		except Route53Error as error:
			# The zone deleted before its row: nothing is left to delete, and the row must still go.
			# Its name on the certificate can no longer be proven, which fails every renewal.
			if error.code != NO_ZONE:
				raise
		self.flags.removing_endpoint = endpoint
		self.remove(row)
		self.save()
		# Its records are gone: a failed reissue must not bring the row back.
		frappe.db.commit()  # nosemgrep
		tls.issue_fleet_certificate(self.name)


def get_endpoint(geography):
	"""A geography's public host, off its primary row without loading the doc. None when it has none."""
	return frappe.db.get_value("Geography Endpoint", {"parent": geography, "is_primary": 1}, "endpoint")


def get_fleet_zone(geography):
	"""The hosted zone a geography's boxes are named under, off its primary row. None = no TLS."""
	return frappe.db.get_value("Geography Endpoint", {"parent": geography, "is_primary": 1}, "hosted_zone")


def default_geography():
	"""The one Geography marked default, or None."""
	return frappe.db.get_value("Geography", {"is_default": 1})
