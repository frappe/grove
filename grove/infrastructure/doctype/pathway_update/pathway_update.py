# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import time

import frappe
import requests
from frappe.model.document import Document
from frappe.utils import now_datetime
from semantic_version import Version

from grove import failure
from grove.infrastructure.fleet import check_release_is_published, pathway_repo
from grove.infrastructure.runner import Status, StepHandler
from grove.pathway.run import Target

# Order rows are added at insert. Ingresses first: they sit downstream of the gateways that call them.
SERVER_TYPES = (("ingresses", "Ingress Server"), ("gateways", "Gateway Server"))
STOPPED = "Stopped"
# Polls 5 seconds apart: five minutes for running requests to end, one for the new binary to answer.
DRAIN_ATTEMPTS = 60
MIGRATE_ATTEMPTS = 12
POLL_SECONDS = 5


def release_order(release):
	"""v0.0.41 as a semantic version, so releases compare by number: as text v0.0.5 would be the
	newer. None for a tag that is not one, such as a pre-release named after its branch."""
	try:
		return Version((release or "").removeprefix("v"))
	except ValueError:
		return None


class PathwayUpdate(StepHandler, Document):
	"""Installs the pathway release typed on it on the chosen gateways and ingresses, one server at a
	time. Started by hand; a failed deploy stops it, Continue passes over the failed row, and Stop
	takes effect between servers."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.infrastructure.doctype.pathway_update_server.pathway_update_server import (
			PathwayUpdateServer,
		)

		ended_at: DF.Datetime | None
		error: DF.Code | None
		gateways: DF.Check
		ingresses: DF.Check
		release: DF.Data
		repo: DF.Data | None
		run_migrations: DF.Check
		servers: DF.Table[PathwayUpdateServer]
		started_at: DF.Datetime | None
		status: DF.Literal["Pending", "Running", "Stopped", "Success", "Failure"]
	# end: auto-generated types

	def before_insert(self):
		"""The repo Grove Settings names now, and every Active server of each ticked type."""
		if not (self.ingresses or self.gateways):
			frappe.throw("Tick Gateways or Ingresses — the update needs servers to deploy to.")
		self.repo = pathway_repo()
		self.set("servers", [])
		for checkbox, doctype in SERVER_TYPES:
			if not self.get(checkbox):
				continue
			servers = frappe.get_all(doctype, filters={"status": "Active"}, order_by="name asc", pluck="name")
			for server in servers:
				self.append("servers", {"server_type": doctype, "server": server})

	def validate(self):
		"""Rows added by hand: only a ticked type, each server Pending at most once. Skipped while
		running, when the only saves are the runner's own."""
		if self.is_in_progress:
			return
		allowed = [doctype for checkbox, doctype in SERVER_TYPES if self.get(checkbox)]
		pending = set()
		for row in self.servers:
			row.status = row.status or Status.Pending
			if row.server_type not in allowed:
				frappe.throw(f"Row {row.idx}: this update deploys to {' and '.join(allowed)} only.")
			if row.status != Status.Pending:
				continue
			if row.server in pending:
				frappe.throw(f"Row {row.idx}: {row.server} is already waiting to be deployed.")
			pending.add(row.server)
			row.step_name, row.method_name = f"Deploy pathway to {row.server}", "deploy_server"

	@property
	def is_in_progress(self):
		"""Running, or back to Pending after a Stop while its current server finishes."""
		return self.status == Status.Running or (self.status == Status.Pending and bool(self.started_at))

	@frappe.whitelist()
	def start(self):
		if self.is_in_progress:
			frappe.throw(
				f"Pathway Update {self.name} is still deploying — wait until it is Stopped, then Continue."
			)
		if self.status != Status.Pending:
			frappe.throw(f"Pathway Update {self.name} is {self.status} — use Continue.")
		self.run(started_at=now_datetime())

	@frappe.whitelist()
	def resume(self):
		"""Button: carry on with the Pending rows. A failed row stays Failure and is passed over."""
		if self.status in (Status.Pending, Status.Running):
			frappe.throw(f"Pathway Update {self.name} is {self.status}.")
		self.run(error=None, ended_at=None)

	def run(self, **fields):
		self.check_can_run()
		self.update({"status": Status.Running, **fields})
		self.save()
		self.enqueue_steps()

	def check_can_run(self):
		pending = [row for row in self.servers if row.status == Status.Pending]
		if not pending:
			frappe.throw("No Pending servers — add a row for each server to update.")
		running = frappe.db.get_value(
			"Pathway Update",
			{
				"status": ("in", (Status.Running, Status.Pending)),
				"started_at": ("is", "set"),
				"name": ("!=", self.name),
			},
		)
		if running:
			frappe.throw(f"Pathway Update {running} is still running.")
		self.check_repo_unchanged()
		inactive = [
			row.server
			for row in pending
			if frappe.db.get_value(row.server_type, row.server, "status") != "Active"
		]
		if inactive:
			frappe.throw(f"Not Active: {', '.join(inactive)} — delete their rows first.")
		self.check_not_backward(pending)
		check_release_is_published(self.repo, self.release)

	def check_not_backward(self, pending):
		"""A server never goes back to an older release: what a newer one wrote in its store, an
		older one may misread. A tag on either side that is no semantic version cannot be ordered, and passes."""
		release = release_order(self.release)
		newer = []
		for row in pending:
			running = frappe.db.get_value(row.server_type, row.server, "agent_version")
			order = release_order(running)
			if release and order and order > release:
				newer.append(f"{row.server} ({running})")
		if newer:
			frappe.throw(
				f"{self.release} is older than the release on {', '.join(newer)} — delete their rows."
			)

	def check_repo_unchanged(self):
		"""A deploy downloads from whatever repo Grove Settings names at that moment, so it must still be this update's."""
		repo = pathway_repo()
		if repo != self.repo:
			frappe.throw(f"Grove Settings now names {repo}, not {self.repo} — create a new Pathway Update.")

	@frappe.whitelist()
	def stop(self):
		"""Button: stop once the server being deployed is done, never in the middle of one. Pending
		until then; the next job sees it and marks the update Stopped."""
		if self.status != Status.Running:
			frappe.throw(f"Pathway Update {self.name} is {self.status}.")
		# Not modified: the running job saves this doc again, and a newer timestamp would fail that save.
		frappe.db.set_value(self.doctype, self.name, "status", Status.Pending, update_modified=False)

	def enqueue_steps(self):
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"_execute_steps",
			steps=self.servers,
			commit=True,
			queue="long",
			timeout=18000,
			enqueue_after_commit=True,
		)

	def _execute_steps(self, steps, **kwargs):
		"""Each server runs in its own job, so a Stop is honoured here, before the next one starts."""
		if self.status == Status.Pending and self.next_step(self.servers):
			self.status, self.ended_at = STOPPED, now_datetime()
			self.save()
			frappe.db.commit()
			return
		super()._execute_steps(steps, **kwargs)

	def deploy_server(self, step):
		"""Deploy pathway"""
		step.status, step.started_at = Status.Running, now_datetime()
		step.save()
		frappe.db.commit()
		try:
			self.check_repo_unchanged()
			server = frappe.get_doc(step.server_type, step.server)
			migrates = bool(self.run_migrations) and step.server_type == "Gateway Server"
			lifts = migrates and self.drain(server)
			play_name, rc = server._deploy_agent(
				release=self.release, reference_doctype=self.doctype, reference_docname=self.name
			)
			step.job_type, step.job = "Ansible Play", play_name
			if migrates and rc == 0:
				self.migrate(server, step, lifts)
		finally:
			step.ended_at = now_datetime()
		step.status = Status.Success if rc == 0 else Status.Failure
		step.save()
		if rc != 0:
			frappe.throw(f"deploy_agent.yml failed on {step.server} (Ansible Play {play_name}).")

	def drain(self, gateway):
		"""Maintenance on, then wait until the box says no request is running, so nothing of the old
		binary is still writing its store. → whether this update turned it on, and so lifts it."""
		lifts = not gateway.is_in_maintenance
		if lifts:
			gateway.db_set("is_in_maintenance", 1)
			gateway.apply_config(reference_doctype=self.doctype, reference_docname=self.name)
		for _ in range(DRAIN_ATTEMPTS):
			try:
				answer = gateway.get_in_flight()
			except requests.RequestException:
				answer = {}  # a dropped connect: asked again
			if answer.get("maintenance") and answer.get("in_flight") == 0:
				return lifts
			time.sleep(POLL_SECONDS)
		frappe.throw(
			f"{gateway.name} still has requests running after {DRAIN_ATTEMPTS} polls in maintenance."
		)

	def migrate(self, gateway, step, lifts):
		"""Have the box run its release's one-off migrations, log what it says it did, then serve
		again. Asked until the new binary answers: just after the reload the old one, which may not
		know them, can still hold the port."""
		target, refusal = Target.of(gateway), None
		for _ in range(MIGRATE_ATTEMPTS):
			try:
				done = target.post("migrate", {})["migrations"]
				break
			except requests.RequestException as error:
				refusal = error
				time.sleep(POLL_SECONDS)
		else:
			frappe.throw(f"{gateway.name} did not run its migrations: {refusal}")
		self.record_migrations(gateway, done)
		if not lifts:
			step.output = "Still in maintenance: it was before this update."
			return
		gateway.db_set("is_in_maintenance", 0)
		gateway.apply_config(reference_doctype=self.doctype, reference_docname=self.name)

	def record_migrations(self, gateway, done):
		"""They change the store, not the gateway that ran them: a Store Migration Log for each."""
		for migration in done:
			frappe.new_doc(
				"Store Migration Log",
				gateway_store=gateway.gateway_store,
				migration=migration,
				release=self.release,
				gateway_server=gateway.name,
				pathway_update=self.name,
			).insert()

	def finish(self, success_status=Status.Success):
		"""A row that failed earlier and was passed over still fails the update."""
		if any(row.status == Status.Failure for row in self.servers):
			self.fail(Status.Failure)
		else:
			self.succeed(success_status)

	def succeed(self, success_status=Status.Success):
		self.ended_at = now_datetime()
		super().succeed(success_status)

	def fail(self, failure_status=Status.Failure):
		self.ended_at = now_datetime()
		super().fail(failure_status)

	def handle_step_failure(self):
		"""The traceback on the doc and in the Error Log, announced unless a failed play already was.
		The failed server goes into maintenance to be debugged."""
		super().handle_step_failure()
		frappe.log_error(
			title=f"Pathway Update {self.name} failed",
			message=self.error,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)
		failed = [row for row in self.servers if row.status == Status.Failure][-1]
		if not failure.was_reported():
			failure.report(self.doctype, self.name, "Pathway update failed", failed.output)
		# Committed first: set_maintenance can raise, and the rollback must not take the failure record.
		frappe.db.commit()
		frappe.get_doc(failed.server_type, failed.server).set_maintenance(1)
