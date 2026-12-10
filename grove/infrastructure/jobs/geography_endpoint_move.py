# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe

from grove.infrastructure import tls
from grove.infrastructure.cloud_provider.dns import Route53Client, Route53Error
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob
from grove.infrastructure.runner import Status
from grove.naming import rezone
from grove.utils import is_hostname

# Gateways first, so the new endpoint resolves seconds after the Geography starts handing it out.
SERVER_TYPES = ("Gateway Server", "Gateway Store")


class GeographyEndpointMoveJob(GroveJob):
	"""Moves a Geography under a new zone and endpoint with its gateways live: the certificate for
	the new names, then the Geography, then each Gateway Server and Gateway Store, pathway never
	restarted, then Vector on each box it renamed. The endpoint it leaves stays a row on the
	Geography, answering, until it is removed there. Every step is safe to repeat.

	Reference: the Geography. Arguments: `fleet_zone` and `endpoint` to move to, and
	`from_fleet_zone` and `from_endpoint` noted at the insert."""

	is_resumable = True

	@property
	def intro(self):
		return (
			"Start gets the certificate for the new names, switches the Geography, moves each gateway "
			"and store, then updates Vector on the ones it renamed. Pathway is not restarted, and "
			f"{self.from_endpoint} keeps answering until its row on the Geography is removed."
		)

	@property
	def start_message(self):
		return f"Move {self.geography} from {self.from_endpoint} to {self.endpoint}?"

	@property
	def geography(self):
		return self.reference_name

	@property
	def fleet_zone(self):
		return self.arguments_dict.fleet_zone

	@property
	def endpoint(self):
		return self.arguments_dict.endpoint

	@property
	def from_fleet_zone(self):
		return self.arguments_dict.from_fleet_zone

	@property
	def from_endpoint(self):
		return self.arguments_dict.from_endpoint

	def prepare(self):
		"""Where it moves from is noted here, the one record of it once the Geography has switched."""
		geography = self.reference_doc
		self.set_arguments(
			fleet_zone=(self.fleet_zone or "").strip(),
			endpoint=(self.endpoint or "").strip(),
			from_fleet_zone=geography.fleet_zone,
			from_endpoint=geography.endpoint,
		)
		self.check_names()
		self.check_no_failed_move()

	def check_names(self):
		if not (self.from_fleet_zone and self.from_endpoint):
			frappe.throw(f"Geography {self.geography} has no zone or endpoint to move from — set them there.")
		for value in (self.fleet_zone, self.endpoint):
			if not is_hostname(value):
				frappe.throw(f"'{value}' is not a hostname: labels joined by dots, no scheme, path or port.")
		if self.endpoint != self.fleet_zone and self.endpoint.partition(".")[2] != self.fleet_zone:
			frappe.throw(
				f"Endpoint {self.endpoint} must be {self.fleet_zone} or one label under it — its "
				"records live in that zone."
			)
		if self.endpoint == self.from_endpoint:
			frappe.throw(
				f"{self.geography} already answers at {self.endpoint} — a move needs a new endpoint."
			)
		if frappe.db.exists("Geography", {"endpoint": self.endpoint, "name": ("!=", self.geography)}):
			frappe.throw(f"Another Geography already answers at {self.endpoint}.")

	def check_no_failed_move(self):
		"""A failed move is finished first: it holds the zone the boxes it did not reach are still
		in. One Pending or Running is refused for every job type."""
		failed = frappe.db.get_value(
			self.doctype,
			{
				"job_type": self.job_type,
				"reference_doctype": self.reference_doctype,
				"reference_name": self.reference_name,
				"status": Status.Failure,
			},
		)
		if failed:
			frappe.throw(f"Geography Endpoint Move {failed} failed — Continue it, or delete it first.")

	def check_ready(self):
		"""What can change between the insert and Start: the Geography's names, its boxes, the zone."""
		geography = self.reference_doc
		if (geography.fleet_zone, geography.endpoint) != (self.from_fleet_zone, self.from_endpoint):
			frappe.throw(
				f"Geography {self.geography} no longer has {self.from_fleet_zone} and "
				f"{self.from_endpoint} — make a new Geography Endpoint Move."
			)
		for doctype in SERVER_TYPES:
			if unsettled := geography.get_live_boxes(doctype, status=("not in", ("Active", "Terminated"))):
				frappe.throw(f"Not Active: {', '.join(unsettled)} — a move renames and dials every box.")
		try:
			Route53Client(*tls.dns_credentials()).get_hosted_zone_id(self.fleet_zone)
		except Route53Error as error:
			frappe.throw(str(error))

	def get_rows(self):
		"""The two steps on the Geography, one row per box that is not Terminated, then Vector on
		each box the move renames: last, so a datum or Central outage stops no box part-way."""
		geography = self.reference_doc
		[move] = self.get_steps([self.move_server])
		[vector] = self.get_steps([self.update_vector])
		boxes = [
			{"server_type": doctype, "server": server}
			for doctype in SERVER_TYPES
			for server in geography.get_live_boxes(doctype)
		]
		return [
			*self.get_steps([self.obtain_certificate, self.switch_geography]),
			*[{**move, **box, "step_name": f"Move {box['server']}"} for box in boxes],
			*[
				{**vector, **box, "step_name": f"Update Vector on {box['server']}"}
				for box in boxes
				if self.is_relabelled(**box)
			],
		]

	def is_relabelled(self, server_type, server):
		"""Whether Vector on this box ships under a name the move changes: its labels carry the
		server's and the Machine's, and its datum token is minted for the Machine's."""
		machine, is_vector_setup = frappe.db.get_value(server_type, server, ["machine", "is_vector_setup"])
		renamed = [rezone(name, self.from_fleet_zone, self.fleet_zone) != name for name in (server, machine)]
		return bool(is_vector_setup) and any(renamed)

	def obtain_certificate(self, step):
		"""Obtain certificate"""
		geography = self.reference_doc
		kept = [geography.endpoint, *[row.endpoint for row in geography.endpoints]]
		names = tls.get_certificate_names(self.fleet_zone, [self.endpoint, *kept])
		tls.obtain_certificate(self.geography, self.fleet_zone, names)
		step.status = Status.Success
		step.save()

	def switch_geography(self, step):
		"""Switch Geography"""
		geography = self.reference_doc
		if (geography.fleet_zone, geography.endpoint) != (self.fleet_zone, self.endpoint):
			geography.set_names(self.fleet_zone, self.endpoint)
		tls.store_certificate(self.geography, self.fleet_zone)
		step.status = Status.Success
		step.save()

	def move_server(self, step):
		"""Move"""
		server = frappe.get_doc(step.server_type, step.server)
		if server.status == "Terminated":
			step.status = Status.Skipped
			step.save()
			return
		server = server.rename_to_zone(self.from_fleet_zone)
		# Before anything below can fail: a retry looks the box up by this name.
		step.server = server.name
		if play_name := server.move_records(self.from_fleet_zone, **self.play_reference):
			step.job_type, step.job = "Ansible Play", play_name
		step.status = Status.Success
		step.save()

	def update_vector(self, step):
		"""Update Vector"""
		# Planned before the rename: the row may still carry the name the box had.
		server = frappe.get_doc(step.server_type, rezone(step.server, self.from_fleet_zone, self.fleet_zone))
		if server.status == "Terminated":
			step.status = Status.Skipped
			step.save()
			return
		step.server = server.name
		play_name, _rc = server.provision_vector()
		step.job_type, step.job = "Ansible Play", play_name
		step.status = Status.Success
		step.save()

	def check_deletable(self):
		"""Once the Geography has switched, `from_fleet_zone` here is the only record of where the
		boxes not yet moved still are."""
		switched = any(
			row.method_name == "switch_geography" and row.status != Status.Pending for row in self.steps
		)
		if self.status == Status.Failure and switched:
			frappe.throw(f"{self.name} has moved {self.geography} part-way — Continue it instead.")
