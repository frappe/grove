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
# A patch walks every record of a store: far longer than an admin call's ten seconds.
PATCH_TIMEOUT = 1800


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
	takes effect between servers. With Run Migrations a Geography is in maintenance until its last
	gateway has the release and the patches its stores' Store Migration Logs lack have run."""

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
		maintenance_to_end: DF.SmallText | None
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
		self.check_whole_geographies(pending)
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

	def check_whole_geographies(self, pending):
		"""With Run Migrations a geography's every gateway takes the release in this update: a
		store's patches run once, and a gateway left on an older binary would write the old shape
		again after them."""
		rows = [row.server for row in pending if row.server_type == "Gateway Server"]
		if not (self.run_migrations and rows):
			return
		geographies = frappe.get_all("Gateway Server", filters={"name": ("in", rows)}, pluck="geography")
		others = frappe.get_all(
			"Gateway Server",
			filters={"geography": ("in", geographies), "status": "Active", "name": ("not in", rows)},
			fields=["name", "agent_version"],
		)
		behind = [gateway.name for gateway in others if gateway.agent_version != self.release]
		if behind:
			frappe.throw(
				f"Run Migrations takes every gateway of a geography — add rows for {', '.join(behind)}."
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
			if migrates:
				self.drain(frappe.get_doc("Geography", server.geography))
			play_name, rc = server._deploy_agent(
				release=self.release, reference_doctype=self.doctype, reference_docname=self.name
			)
			step.job_type, step.job = "Ansible Play", play_name
			if migrates and rc == 0:
				self.migrate(server, step)
		finally:
			step.ended_at = now_datetime()
		step.status = Status.Success if rc == 0 else Status.Failure
		step.save()
		if rc != 0:
			frappe.throw(f"deploy_agent.yml failed on {step.server} (Ansible Play {play_name}).")

	@property
	def geographies_to_serve_again(self):
		"""The geographies this update put in maintenance and has yet to bring back."""
		return (self.maintenance_to_end or "").split()

	def keep_maintenance_to_end(self, geographies):
		# Not modified: the runner saves this doc again, and a newer timestamp would fail that save.
		self.db_set("maintenance_to_end", "\n".join(geographies), update_modified=False)
		frappe.db.commit()  # nosemgrep

	def apply_config(self, gateway):
		gateway.apply_config(reference_doctype=self.doctype, reference_docname=self.name)

	def drain(self, geography):
		"""The geography's maintenance on, then wait until every gateway there says no request is
		running: a patch runs once for a store, so nothing on it may still write the old shape."""
		if not geography.is_in_maintenance:
			geography.db_set("is_in_maintenance", 1)
			self.keep_maintenance_to_end([*self.geographies_to_serve_again, geography.name])
		gateways = [frappe.get_doc("Gateway Server", name) for name in geography.active_gateways]
		for gateway in gateways:
			# Not only on the first row: a gateway whose config an earlier try never reached.
			if not gateway.get_in_flight().get("maintenance"):
				self.apply_config(gateway)
		for _ in range(DRAIN_ATTEMPTS):
			busy = [gateway.name for gateway in gateways if not self.is_idle(gateway)]
			if not busy:
				return
			time.sleep(POLL_SECONDS)
		frappe.throw(
			f"{', '.join(busy)} still has requests running after {DRAIN_ATTEMPTS} polls in maintenance."
		)

	@staticmethod
	def is_idle(gateway):
		try:
			answer = gateway.get_in_flight()
		except requests.RequestException:
			return False  # a dropped connect: asked again
		return bool(answer.get("maintenance")) and answer.get("in_flight") == 0

	def migrate(self, gateway, step):
		"""Once the geography's last gateway has the release: run its stores' patches, then end
		the maintenance this update started. Until then its gateways wait in maintenance."""
		geography = frappe.get_doc("Geography", gateway.geography)
		waiting = {row.server for row in self.servers if row.status == Status.Pending}
		if waiting.intersection(geography.active_gateways):
			step.output = "In maintenance until the geography's last gateway has the release."
			return
		self.run_patches(geography)
		if not self.end_maintenance(geography):
			step.output = f"{geography.name} stays in maintenance: it was before this update."

	def run_patches(self, geography):
		"""Each store here, through its first gateway on this release: only that binary ships the
		release's patches. A gateway on another release is held by its own switch: once the
		geography serves, its binary would write the old shape again."""
		patched = set()
		for name in geography.active_gateways:
			gateway = frappe.get_doc("Gateway Server", name)
			if gateway.agent_version != self.release:
				gateway.db_set("is_in_maintenance", 1)
			elif gateway.gateway_store not in patched:
				patched.add(gateway.gateway_store)
				self.run_store_patches(gateway)

	def run_store_patches(self, gateway):
		"""Every patch the gateway's binary ships that the store's log does not hold as a Success.
		The log decides: a patch runs once for a store, whichever gateway ran it."""
		target, store = Target.of(gateway), gateway.gateway_store
		# One update runs, a row at a time: a log still Running is a run that was cut short.
		frappe.db.set_value(
			"Store Migration Log",
			{"gateway_store": store, "status": Status.Running},
			{"status": Status.Failure, "error": "Cut short: still Running when the next run began."},
		)
		for patch in self.get_patches(target, gateway):
			ran = {"gateway_store": store, "patch": patch, "status": Status.Success}
			if not frappe.db.exists("Store Migration Log", ran):
				self.run_patch(target, gateway, patch)

	def get_patches(self, target, gateway):
		"""What this release's binary ships, in the order to run them. Asked until that binary
		answers: just after the reload the one it replaced can still hold the port, and its list
		is not this release's."""
		answer = None
		for _ in range(MIGRATE_ATTEMPTS):
			try:
				answer = target.get("patches")
			except requests.RequestException as error:
				answer = error
			else:
				if answer.get("version") == self.release:
					return answer["patches"]
			time.sleep(POLL_SECONDS)
		frappe.throw(f"{gateway.name} did not list the patches of {self.release}: {answer}")

	def run_patch(self, target, gateway, patch):
		"""One run, in the store's log from before the box is asked: Running, then Success with
		what the box said it did, or Failure with why. A failure stops the update with the
		geography still in maintenance."""
		log = frappe.new_doc(
			"Store Migration Log",
			gateway_store=gateway.gateway_store,
			patch=patch,
			status=Status.Running,
			release=self.release,
			gateway_server=gateway.name,
			pathway_update=self.name,
		)
		log.insert()
		frappe.db.commit()  # nosemgrep
		try:
			did = target.post("migrate", {"patch": patch}, timeout=PATCH_TIMEOUT)["did"]
		except requests.RequestException as error:
			refusal = getattr(error.response, "text", None) or str(error)
			log.db_set({"status": Status.Failure, "error": refusal, "ended_at": now_datetime()})
			frappe.db.commit()  # nosemgrep
			frappe.throw(f"Patch {patch} failed on {gateway.gateway_store}: {refusal}")
		log.db_set({"status": Status.Success, "migration": did, "ended_at": now_datetime()})
		frappe.db.commit()  # nosemgrep

	def end_maintenance(self, geography):
		"""The geography's maintenance off again, when this update turned it on. A gateway whose
		own switch is on, as a failed one's is, stays in maintenance. → whether it ended it."""
		waiting = self.geographies_to_serve_again
		if geography.name not in waiting:
			return False
		geography.db_set("is_in_maintenance", 0)
		waiting.remove(geography.name)
		self.keep_maintenance_to_end(waiting)
		for name in geography.active_gateways:
			self.apply_config(frappe.get_doc("Gateway Server", name))
		return True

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
		frappe.db.commit()  # nosemgrep
		frappe.get_doc(failed.server_type, failed.server).set_maintenance(1)
