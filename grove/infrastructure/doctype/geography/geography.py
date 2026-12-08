# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure import tls
from grove.infrastructure.cloud_provider.dns import NO_ZONE, Route53Client, Route53Error, gateway_row
from grove.utils import is_hostname

# What Move Names renames and re-records, in order: gateways first, so the new endpoint resolves
# seconds after the Geography starts handing it out.
MOVED_DOCTYPES = ("Gateway Server", "Gateway Store")


class Geography(Document):
	"""A residency boundary. Traffic entering `endpoint` is served only by the boxes, pods and vendors
	in this geography, and a user pinned elsewhere is refused there. Its boxes are named under its own
	zone and serve its own wildcard certificate. `endpoints` lists every host its gateways answer on:
	the primary, which is `endpoint`, and the ones Move Names left behind."""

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
		endpoint: DF.Data
		endpoints: DF.Table[GeographyEndpoint]
		fleet_tls_cert: DF.SmallText | None
		fleet_tls_expires_on: DF.Datetime | None
		fleet_tls_key: DF.Password | None
		fleet_tls_last_output: DF.Code | None
		fleet_tls_last_run: DF.Datetime | None
		fleet_zone: DF.Data
		former_fleet_zone: DF.Data | None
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
		self.set_primary_row()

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
		"""The gateways' DNS rows and names sit in the old values, so with a gateway live neither is
		typed over: Move Names changes them. Setting a zone for the first time is how a geography
		moves to TLS, so only changing one that was set is refused."""
		before = self.get_doc_before_save()
		moved = [
			field
			for field in ("endpoint", "fleet_zone")
			if before
			and before.get(field)
			and before.get(field) != self.get(field)
			and not self.has_left(field, before.get(field))
		]
		if moved and (gateways := self.gateways()):
			frappe.throw(
				f"{', '.join(gateways)} still answer at the old {' and '.join(moved)} — use Move Names."
			)

	def has_left(self, field, value):
		"""Whether Move Names recorded leaving `value`: the old zone in Former Fleet Zone, the old
		endpoint as a row no longer the primary."""
		if field == "fleet_zone":
			return self.former_fleet_zone == value
		return any(row.endpoint == value and not row.is_primary for row in self.endpoints)

	def set_primary_row(self):
		"""Endpoint owns which row is the primary: the row equal to it is the only one ticked, and
		lives in the Fleet Zone. With no such row the ticked one is rewritten (a typed change, which
		passes only with no gateway live) or one is added (an existing Geography's first save)."""
		if not self.endpoint:
			return
		row = (
			next((row for row in self.endpoints if row.endpoint == self.endpoint), None)
			or next((row for row in self.endpoints if row.is_primary), None)
			or self.append("endpoints", {})
		)
		for other in self.endpoints:
			other.is_primary = int(other is row)
		row.endpoint, row.hosted_zone = self.endpoint, self.fleet_zone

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

	@frappe.whitelist()
	def move_names(self, fleet_zone: str, endpoint: str):
		"""Button: move this geography's boxes and its endpoint under new names. The old endpoint
		stays a row, answering, until it is removed. Pressed again with the names it already has, it
		finishes a move that stopped part-way."""
		fleet_zone, endpoint = fleet_zone.strip(), endpoint.strip()
		if (fleet_zone, endpoint) != (self.fleet_zone, self.endpoint):
			self.check_new_names(fleet_zone, endpoint)
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"_move_names",
			queue="long",
			timeout=3600,
			fleet_zone=fleet_zone,
			endpoint=endpoint,
		)
		frappe.msgprint(f"Moving {self.name} to {fleet_zone} — watch its Ansible Plays.", alert=True)

	@failure.reports_failure()
	def _move_names(self, fleet_zone, endpoint):
		if (fleet_zone, endpoint) != (self.fleet_zone, self.endpoint):
			self.take_names(fleet_zone, endpoint)
		self.move_boxes()

	def check_move(self, fleet_zone, endpoint):
		"""Everything a move needs, asked before anything is touched."""
		self.check_new_names(fleet_zone, endpoint)
		for doctype in MOVED_DOCTYPES:
			if unsettled := self.get_live_boxes(doctype, status=("not in", ("Active", "Terminated"))):
				frappe.throw(f"Not Active: {', '.join(unsettled)} — a move renames and dials every box.")
		try:
			Route53Client(*tls.dns_credentials()).get_hosted_zone_id(fleet_zone)
		except Route53Error as error:
			frappe.throw(str(error))

	def check_movable(self):
		if not (self.fleet_zone and self.endpoint):
			frappe.throw(f"Geography {self.name} has no zone or endpoint to move from — set them here.")
		if self.former_fleet_zone:
			frappe.throw(
				f"The move off {self.former_fleet_zone} is unfinished — press Move Names with "
				f"{self.fleet_zone} and {self.endpoint} to finish it first."
			)

	def check_new_names(self, fleet_zone, endpoint):
		"""What this doc and the names alone refuse, so the button answers at once. The boxes and
		Route53 are asked by the job."""
		self.check_movable()
		for value in (fleet_zone, endpoint):
			if not is_hostname(value):
				frappe.throw(f"'{value}' is not a hostname: labels joined by dots, no scheme, path or port.")
		if endpoint != fleet_zone and endpoint.partition(".")[2] != fleet_zone:
			frappe.throw(
				f"Endpoint {endpoint} must be {fleet_zone} or one label under it — its records live "
				"in that zone."
			)
		if fleet_zone != self.fleet_zone and endpoint == self.endpoint:
			frappe.throw(
				f"{endpoint} has its records in {self.fleet_zone} — a new zone needs a new endpoint."
			)
		if frappe.db.exists("Geography", {"endpoint": endpoint, "name": ("!=", self.name)}):
			frappe.throw(f"Another Geography already answers at {endpoint}.")

	def take_names(self, fleet_zone, endpoint):
		"""The certificate first, so a failed request changes nothing; then the doc. certbot's run is
		recorded on this doc as it goes, hence the reload."""
		self.check_move(fleet_zone, endpoint)
		kept = [self.endpoint, *[row.endpoint for row in self.endpoints]]
		names = tls.get_certificate_names(fleet_zone, [endpoint, *kept])
		tls.obtain_certificate(self.name, fleet_zone, names)
		self.reload()
		self.record_move(fleet_zone, endpoint)
		self.save()
		tls.store_certificate(self.name, fleet_zone)
		frappe.db.commit()

	def record_move(self, fleet_zone, endpoint):
		"""What it moved from stays on the doc: the old zone until its boxes have left it, the old
		endpoint as a row until it is removed. validate adds and ticks the new endpoint's row."""
		self.set_primary_row()
		if fleet_zone != self.fleet_zone:
			self.former_fleet_zone = self.fleet_zone
		for row in self.endpoints:
			row.is_primary = 0
		self.fleet_zone, self.endpoint = fleet_zone, endpoint

	def move_boxes(self):
		"""One box at a time, each committed as it lands, so a run that failed resumes at the box it
		failed on. The old zone is forgotten once every box has left it."""
		former_zone = self.former_fleet_zone
		for doctype in MOVED_DOCTYPES:
			for name in self.get_live_boxes(doctype):
				frappe.get_doc(doctype, name).move_names(former_zone)
		self.db_set("former_fleet_zone", None)

	@frappe.whitelist()
	def remove_endpoint(self, endpoint: str):
		"""Row button: stop answering at an endpoint this geography moved off."""
		self.get_removable_row(endpoint)
		frappe.enqueue_doc(
			self.doctype, self.name, "_remove_endpoint", queue="long", timeout=900, endpoint=endpoint
		)
		frappe.msgprint(f"Removing {endpoint} — this takes a minute.", alert=True)

	def get_removable_row(self, endpoint):
		row = next((row for row in self.endpoints if row.endpoint == endpoint), None)
		if not row:
			frappe.throw(f"Geography {self.name} has no endpoint {endpoint}.")
		if row.is_primary:
			frappe.throw(f"{endpoint} is the primary — Move Names to another first.")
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
		self.remove(row)
		self.save()
		frappe.db.commit()
		tls.issue_fleet_certificate(self.name)


def default_geography():
	"""The one Geography marked default, or None."""
	return frappe.db.get_value("Geography", {"is_default": 1})
