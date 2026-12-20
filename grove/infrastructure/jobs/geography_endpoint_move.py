# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe

from grove.infrastructure import tls
from grove.infrastructure.cloud_provider.dns import Route53Client, Route53Error
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob
from grove.infrastructure.runner import Status
from grove.naming import rezone
from grove.pathway.projection import Projection
from grove.utils import is_hostname

# Each kind of box with what narrows it, in the order its boxes move. Gateways first, so the new
# endpoint resolves seconds after the Geography starts handing it out.
NAMED_TYPES = {"Gateway Server": {}, "Gateway Store": {}}
# What a gateway's routes name: an ingress, and an inference box with none in front of it.
ROUTED_TYPES = {"Ingress Server": {}, "Inference Server": {"is_standalone": 1}}
# Reached by address, so only a name that carries the zone changes.
ADDRESSED_TYPES = {"Inference Server": {"is_standalone": 0}, "Monitoring Agent": {}}
VECTOR_TYPES = ("Gateway Server", "Gateway Store", "Ingress Server")


class GeographyEndpointMoveJob(GroveJob):
	"""Moves a Geography under a new zone and endpoint with its gateways live: the certificate for
	the new names, then the Geography, then each Gateway Server and Gateway Store, pathway never
	restarted, then every other box of the Geography, then Vector on each box it renamed. A box it
	renames is renamed at its cloud provider too. The endpoint it leaves stays a row on the
	Geography, answering, until it is removed there. Every step is safe to repeat.

	Reference: the Geography. Arguments: `fleet_zone` and `endpoint` to move to, and
	`from_fleet_zone` and `from_endpoint` noted at the insert."""

	is_resumable = True

	@property
	def intro(self):
		return (
			"Start gets the certificate for the new names, switches the Geography, moves each gateway "
			"and store, then every other box here, then updates Vector on the ones it renamed. A "
			"renamed box is renamed at its cloud provider too. Pathway is not restarted, and "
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
		if frappe.db.exists(
			"Geography Endpoint", {"endpoint": self.endpoint, "parent": ("!=", self.geography)}
		):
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
		for doctype, filters in {**NAMED_TYPES, **ROUTED_TYPES}.items():
			settled = {"status": ("not in", ("Active", "Terminated")), **filters}
			if unsettled := geography.get_live_boxes(doctype, **settled):
				frappe.throw(f"Not Active: {', '.join(unsettled)} — a move dials each of these boxes.")
		try:
			Route53Client(*tls.dns_credentials()).get_hosted_zone_id(self.fleet_zone)
		except Route53Error as error:
			frappe.throw(str(error))

	def get_rows(self):
		"""The certificate and the Geography's switch, one row per box that is not Terminated, then
		Vector on each box the move renames: last, so a datum or Central outage stops no box
		part-way. A zone that changes takes two more for what a gateway's routes name: its records
		before the switch, and the routes before the first of those boxes loses its old record."""
		geography = self.reference_doc
		named = self.get_boxes(geography, NAMED_TYPES)
		routed = self.get_boxes(geography, ROUTED_TYPES)
		addressed = [box for box in self.get_boxes(geography, ADDRESSED_TYPES) if self.is_renamed(**box)]
		is_staged = bool(routed) and self.fleet_zone != self.from_fleet_zone
		return [
			*self.get_steps([self.obtain_certificate]),
			*(self.get_steps([self.publish_records]) if is_staged else []),
			*self.get_steps([self.switch_geography]),
			*self.get_move_rows(named),
			*(self.get_steps([self.push_routes]) if is_staged else []),
			*self.get_move_rows(routed + addressed),
			*self.get_vector_rows(named + routed),
		]

	def get_boxes(self, geography, kinds):
		"""`geography`'s live boxes of `kinds`, in the order given."""
		return [
			{"server_type": doctype, "server": server}
			for doctype, filters in kinds.items()
			for server in geography.get_live_boxes(doctype, **filters)
		]

	def get_move_rows(self, boxes):
		[move] = self.get_steps([self.move_server])
		return [{**move, **box, "step_name": f"Move {box['server']}"} for box in boxes]

	def get_vector_rows(self, boxes):
		[vector] = self.get_steps([self.update_vector])
		return [
			{**vector, **box, "step_name": f"Update Vector on {box['server']}"}
			for box in boxes
			if self.is_relabelled(**box)
		]

	def is_renamed(self, server_type, server):
		"""Whether the move renames this box or its Machine: a name that carries the zone it leaves."""
		machine = frappe.db.get_value(server_type, server, "machine")
		names = (server, machine)
		return any(rezone(name, self.from_fleet_zone, self.fleet_zone) != name for name in names)

	def is_relabelled(self, server_type, server):
		"""Whether Vector on this box ships under a name the move changes: its labels carry the
		server's and the Machine's, and its datum token is minted for the Machine's."""
		if server_type not in VECTOR_TYPES:
			return False
		is_vector_setup = frappe.db.get_value(server_type, server, "is_vector_setup")
		return bool(is_vector_setup) and self.is_renamed(server_type, server)

	def obtain_certificate(self, step):
		"""Obtain certificate"""
		geography = self.reference_doc
		kept = [row.endpoint for row in geography.endpoints]
		names = tls.get_certificate_names(self.fleet_zone, [self.endpoint, *kept])
		tls.obtain_certificate(self.geography, self.fleet_zone, names)
		step.status = Status.Success
		step.save()

	def publish_records(self, step):
		"""Publish records under the new zone"""
		for box in self.get_boxes(self.reference_doc, ROUTED_TYPES):
			frappe.get_doc(box["server_type"], box["server"]).sync_record_in(self.fleet_zone)
		step.status = Status.Success
		step.save()

	def push_routes(self, step):
		"""Push routes"""
		geography = self.reference_doc
		for name in geography.get_live_boxes("Inference Server", is_standalone=1):
			frappe.get_doc("Inference Server", name).sync_engine_urls()
		# Hash-gated, so a gateway the tick already reached is sent nothing.
		run = Projection("Manual", proxies=geography.gateways(), ingresses=[], wait=60)
		sync = run.run()
		if run.skipped == "locked":
			frappe.throw(f"Another Pathway Sync is running — Continue {self.name} once it ends.")
		if sync:
			step.job_type, step.job = "Pathway Sync", sync
			# Only routes hold the move: any other section a gateway refused is the tick's to report.
			# A gateway that could not be read counts as owed them.
			owed = [d for d in run.deltas.values() if not isinstance(d, dict) or "routes" in d]
			if owed and frappe.db.get_value("Pathway Sync", sync, "status") != "Success":
				frappe.throw(
					f"Pathway Sync {sync} left a gateway without the new routes: it still dials the old names."
				)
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
		frappe.get_doc("Machine", server.machine).sync_instance_name()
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
