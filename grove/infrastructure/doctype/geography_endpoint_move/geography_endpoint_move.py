# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from grove import failure
from grove.infrastructure import tls
from grove.infrastructure.cloud_provider.dns import Route53Client, Route53Error
from grove.infrastructure.runner import Status, StepHandler
from grove.naming import rezone
from grove.utils import is_hostname

# Gateways first, so the new endpoint resolves seconds after the Geography starts handing it out.
SERVER_TYPES = ("Gateway Server", "Gateway Store")
UNFINISHED = (Status.Pending, Status.Running, Status.Failure)


class GeographyEndpointMove(StepHandler, Document):
	"""Moves a Geography under a new zone and endpoint with its gateways live: the certificate for
	the new names, then the Geography, then each Gateway Server and Gateway Store, then Vector on
	each box it renamed — one step per background job, pathway never restarted. The endpoint it
	leaves stays a row on the Geography, answering, until it is removed there. Every step is safe
	to repeat, so Continue runs the failed one again."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.infrastructure.doctype.geography_endpoint_move_step.geography_endpoint_move_step import (
			GeographyEndpointMoveStep,
		)

		ended_at: DF.Datetime | None
		endpoint: DF.Data
		error: DF.Code | None
		fleet_zone: DF.Data
		from_endpoint: DF.Data | None
		from_fleet_zone: DF.Data | None
		geography: DF.Link
		started_at: DF.Datetime | None
		status: DF.Literal["Pending", "Running", "Success", "Failure"]
		steps: DF.Table[GeographyEndpointMoveStep]
	# end: auto-generated types

	def before_insert(self):
		"""Where it moves from is copied here, the one record of it once the Geography has switched.
		Then everything checkable before anything is touched, and the rows."""
		geography = self.geography_doc
		self.fleet_zone, self.endpoint = self.fleet_zone.strip(), self.endpoint.strip()
		self.from_fleet_zone, self.from_endpoint = geography.fleet_zone, geography.endpoint
		self.check_names()
		self.check_no_other_move()
		self.check_ready()
		self.set("steps", self.get_rows())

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

	def check_no_other_move(self):
		"""One at a time, and a failed one is finished first: its From Fleet Zone is where the boxes
		it did not reach still are."""
		other = frappe.db.get_value(
			self.doctype,
			{"geography": self.geography, "status": ("in", UNFINISHED), "name": ("!=", self.name)},
			["name", "status"],
		)
		if other:
			frappe.throw(f"Geography Endpoint Move {other[0]} is {other[1]} — finish or delete it first.")

	def check_ready(self):
		"""What can change between the insert and Start: the Geography's names, its boxes, the zone."""
		geography = self.geography_doc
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
		geography = self.geography_doc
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

	@frappe.whitelist()
	def start(self):
		"""Button: run the steps, one job each. The rows are built again, so a box added since the
		insert is moved too."""
		if self.status != Status.Pending:
			frappe.throw(f"{self.name} is {self.status} — only a Pending move starts.")
		self.check_ready()
		self.set("steps", self.get_rows())
		self.run(started_at=now_datetime())

	@frappe.whitelist()
	def resume(self):
		"""Button: run the failed step again, then the rest."""
		if self.status != Status.Failure:
			frappe.throw(f"{self.name} is {self.status} — only a failed move continues.")
		for row in self.steps:
			if row.status == Status.Failure:
				row.status, row.output = Status.Pending, None
		self.run(error=None, ended_at=None)

	def run(self, **fields):
		self.update({"status": Status.Running, **fields})
		self.save()
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"_execute_steps",
			steps=self.steps,
			commit=True,
			queue="long",
			timeout=18000,
			enqueue_after_commit=True,
		)

	@property
	def geography_doc(self):
		return frappe.get_doc("Geography", self.geography)

	def obtain_certificate(self, step):
		"""Obtain certificate"""
		geography = self.geography_doc
		kept = [geography.endpoint, *[row.endpoint for row in geography.endpoints]]
		names = tls.get_certificate_names(self.fleet_zone, [self.endpoint, *kept])
		tls.obtain_certificate(self.geography, self.fleet_zone, names)
		step.status = Status.Success
		step.save()

	def switch_geography(self, step):
		"""Switch Geography"""
		geography = self.geography_doc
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
		play_name = server.move_records(
			self.from_fleet_zone, reference_doctype=self.doctype, reference_docname=self.name
		)
		if play_name:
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

	def succeed(self, success_status=Status.Success):
		self.ended_at = now_datetime()
		super().succeed(success_status)

	def fail(self, failure_status=Status.Failure):
		self.ended_at = now_datetime()
		super().fail(failure_status)

	def handle_step_failure(self):
		"""The traceback on the doc and in the Error Log, announced unless a failed play already was.
		Nothing is undone: Continue carries on from the failed step."""
		super().handle_step_failure()
		frappe.log_error(
			title=f"Geography Endpoint Move {self.name} failed",
			message=self.error,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)
		failed = [row for row in self.steps if row.status == Status.Failure][-1]
		if not failure.was_reported():
			failure.report(self.doctype, self.name, f"Move of {self.geography} failed", failed.output)

	def on_trash(self):
		"""Once the Geography has switched, From Fleet Zone here is the only record of where the
		boxes not yet moved still are."""
		switched = any(
			row.method_name == "switch_geography" and row.status != Status.Pending for row in self.steps
		)
		if self.status == Status.Running or (self.status == Status.Failure and switched):
			frappe.throw(f"{self.name} has moved {self.geography} part-way — Continue it instead.")
