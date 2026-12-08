# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import time

import frappe
import requests

from grove.infrastructure.cloud_provider import reconcile
from grove.infrastructure.cloud_provider.base import CloudClientError
from grove.infrastructure.doctype.gateway_store.gateway_store import gateways_on
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob
from grove.infrastructure.runner import Status

# Polls of 5 s: a gateway in maintenance gets this long to finish what it had, and a started box to answer.
DRAIN_ATTEMPTS = 60
ANSWER_ATTEMPTS = 60


class ServerResizeJob(GroveJob):
	"""Moves a Gateway Server or Gateway Store onto another instance type: drain, stop, change the
	type at the provider, start, put the server back. Runs once: a failed step starts the box
	again on whatever type it has and lifts the maintenance this resize set.

	Reference: the server. Arguments: `instance_type` to move to, and `machine` and
	`from_instance_type` noted at the insert."""

	intro = (
		"Start stops the box for a few minutes — a gateway drains first, a store puts its gateways in "
		"maintenance."
	)

	@property
	def start_message(self):
		return f"Resize {self.server} from {self.arguments_dict.from_instance_type} to {self.instance_type}?"

	@property
	def server_type(self):
		return self.reference_doctype

	@property
	def server(self):
		return self.reference_name

	@property
	def machine(self):
		return self.arguments_dict.machine

	@property
	def instance_type(self):
		return self.arguments_dict.instance_type

	def prepare(self):
		"""Everything checkable before the box is touched."""
		server = self.reference_doc
		if server.status == "Terminated":
			frappe.throw(f"{self.server} is Terminated — its box is gone.")
		machine = frappe.get_doc("Machine", server.machine)
		self.check_machine(machine)
		self.check_instance_type(machine, server)
		self.set_arguments(machine=machine.name, from_instance_type=machine.instance_type)

	def check_machine(self, machine):
		machine.require_instance()
		if machine.status != "Active":
			frappe.throw(f"Machine {machine.name} is {machine.status} — only a running box is resized.")
		if machine.is_bare_metal:
			frappe.throw(f"Machine {machine.name} is bare metal — it cannot change type in place.")
		if self.instance_type == machine.instance_type:
			frappe.throw(f"{machine.name} already is a {machine.instance_type}.")

	def check_instance_type(self, machine, server):
		"""The image is fixed, so the type must keep the architecture; a gateway's memory cap must
		fit the new RAM or memory.yml refuses it after the box has already been resized."""
		info = machine.cloud_client.get_instance_type_info(self.instance_type)
		if info["cpu_architecture"] != machine.cpu_architecture:
			frappe.throw(
				f"{self.instance_type} is {info['cpu_architecture']}, but {machine.name} runs "
				f"{machine.cpu_architecture}: its image is fixed, so the type must keep the architecture."
			)
		if info["is_bare_metal"]:
			frappe.throw(f"{self.instance_type} is bare metal — pick a virtualised type.")
		limit = getattr(server, "memory_limit_mb", 0) or 0
		if limit and limit >= info["memory_mb"]:
			frappe.throw(
				f"{server.name} caps pathway at {limit} MB, but a {self.instance_type} has "
				f"{info['memory_mb']} MB — lower its Memory Limit first."
			)

	def get_rows(self):
		"""A gateway drains itself — its rows name no gateway, the job's reference is the one. A
		store drains every gateway on it, one row each naming its gateway, since each is its own
		play."""
		machine = [
			self.stop_machine,
			self.wait_for_machine_stopped,
			self.set_instance_type,
			self.start_machine,
			self.sync_server,
		]
		if self.server_type == "Gateway Server":
			return self.get_steps(
				[
					self.enter_maintenance,
					self.wait_for_drain,
					self.stop_pathway,
					*machine,
					self.wait_for_pathway,
					self.apply_memory_cap,
					self.leave_maintenance,
				]
			)
		gateways = gateways_on(self.server)
		return [
			*self.gateway_rows(gateways, self.enter_maintenance),
			*self.gateway_rows(gateways, self.wait_for_drain),
			*self.get_steps([self.stop_redis, *machine, self.check_redis]),
			*self.gateway_rows(gateways, self.leave_maintenance),
		]

	def gateway_rows(self, gateways, method):
		"""A store's rows for `method`, one per gateway, each naming its own."""
		return [
			{
				**row,
				"server_type": "Gateway Server",
				"server": gateway,
				"step_name": f"{row['step_name']} on {gateway}",
			}
			for gateway in gateways
			for row in self.get_steps([method])
		]

	@property
	def machine_doc(self):
		return frappe.get_doc("Machine", self.machine)

	def gateway_name(self, step):
		"""The gateway a row acts on: named on a store's per-gateway rows, the resized server itself
		otherwise."""
		return step.server or self.server

	def gateway(self, step):
		return frappe.get_doc("Gateway Server", self.gateway_name(step))

	def enter_maintenance(self, step):
		"""Enter maintenance"""
		gateway = self.gateway(step)
		if gateway.is_in_maintenance:
			# Someone else's: not this resize's to lift.
			step.status = Status.Skipped
		else:
			gateway.db_set("is_in_maintenance", 1)
			play_name, _rc = gateway.apply_config(**self.play_reference)
			step.job_type = "Ansible Play"
			step.job = play_name
			step.status = Status.Success
		step.save()

	def wait_for_drain(self, step):
		"""Wait for drain"""
		try:
			answer = self.gateway(step).get_in_flight()
		except requests.RequestException:
			answer = {}  # a dropped connect: asked again at the next poll
		drained = bool(answer.get("maintenance")) and answer.get("in_flight") == 0
		state = "no answer"
		if answer:
			maintenance = "on" if answer.get("maintenance") else "off"
			state = f"maintenance {maintenance}, {answer.get('in_flight')} in flight"
		self.poll(step, drained, f"{self.gateway_name(step)} to drain ({state})", max_attempts=DRAIN_ATTEMPTS)

	def stop_pathway(self, step):
		"""Stop pathway"""
		self.handle_ansible_play(step, self.reference_doc, "stop.yml")

	def stop_redis(self, step):
		"""Stop redis"""
		self.handle_ansible_play(step, self.reference_doc, "stop.yml")

	def stop_machine(self, step):
		"""Stop machine"""
		self.machine_doc.stop()
		step.status = Status.Success
		step.save()

	def wait_for_machine_stopped(self, step):
		"""Wait for machine to stop"""
		self.handle_machine_status(step, self.machine, "Stopped")

	def set_instance_type(self, step):
		"""Set instance type"""
		self.machine_doc.set_instance_type(self.instance_type)
		step.status = Status.Success
		step.save()

	def start_machine(self, step):
		"""Start machine"""
		self.machine_doc.resume()
		step.status = Status.Success
		step.save()

	def sync_server(self, step):
		"""Sync server"""
		self.reactivate_server()
		step.status = Status.Success
		step.save()

	def reactivate_server(self):
		"""The server back to Active on the Machine's addresses: the save refetches them, DNS and
		the health check follow, and a moved public IP goes into the security groups now rather
		than at the next tick."""
		server = self.reference_doc
		before = server.public_ip
		server.status = "Active"
		server.save()
		server.sync_dns_records()
		if server.public_ip != before:
			reconcile.sync_networks()

	def wait_for_pathway(self, step):
		"""Wait for pathway"""
		try:
			self.gateway(step).get_in_flight()
			answers = True
		except requests.RequestException:
			answers = False
		self.poll(step, answers, f"{self.gateway_name(step)} to answer", max_attempts=ANSWER_ATTEMPTS)

	def apply_memory_cap(self, step):
		"""Apply memory cap"""
		gateway = self.reference_doc
		self.handle_ansible_play(
			step,
			gateway,
			"memory.yml",
			extravars={**gateway.memory_variables, "pathway_memory_restart": True},
		)

	def check_redis(self, step):
		"""Check redis"""
		store = self.reference_doc
		self.handle_ansible_play(
			step, store, "ping.yml", extravars={"redis_password": store.get_password("redis_password")}
		)

	def leave_maintenance(self, step):
		"""Leave maintenance"""
		if self.entered(step.server).status == Status.Success:
			play_name = self.lift_maintenance(self.gateway_name(step))
			step.job_type = "Ansible Play"
			step.job = play_name
			step.status = Status.Success
		else:
			step.status = Status.Skipped
		step.save()

	def entered(self, gateway):
		"""This resize's Enter maintenance row for `gateway` (None on a gateway's own rows)."""
		row = next(
			(row for row in self.steps if row.method_name == "enter_maintenance" and row.server == gateway),
			None,
		)
		if row is None:
			frappe.throw(
				f"Server Resize {self.name} has no Enter maintenance step for {gateway or self.server}."
			)
		return row

	def lift_maintenance(self, gateway):
		doc = frappe.get_doc("Gateway Server", gateway)
		doc.db_set("is_in_maintenance", 0)
		play_name, _rc = doc.apply_config(**self.play_reference)
		return play_name

	def on_failure(self):
		"""The box is brought back and what this resize changed is undone: the box first, then its
		doc, then the gateways this resize put in maintenance. Each on its own: one that cannot be
		undone is written to `error`, not allowed to stop the next."""
		self.undo("starting the machine", self.restart_machine)
		if frappe.db.get_value("Machine", self.machine, "status") == "Active":
			self.undo("syncing the server", self.reactivate_server)
		for row in self.steps:
			# Failure set the flag too, before the play that applies it refused.
			if row.method_name == "enter_maintenance" and row.status in (Status.Success, Status.Failure):
				gateway = self.gateway_name(row)
				self.undo(f"lifting maintenance on {gateway}", self.lift_maintenance_when_up, gateway)
		for row in self.steps:
			if row.status == Status.Pending:
				row.status = Status.Skipped
		self.save()
		frappe.db.commit()

	def lift_maintenance_when_up(self, gateway):
		"""A box recovery resumed answers a minute or so after it reads Active: wait for pathway
		(capped) so the lift's play and its in-flight check land on a running process. One that never
		answers gets the play anyway — the file is what it boots from."""
		doc = frappe.get_doc("Gateway Server", gateway)
		for _ in range(ANSWER_ATTEMPTS):
			try:
				doc.get_in_flight()
				break
			except requests.RequestException:
				time.sleep(5)
		return self.lift_maintenance(gateway)

	def undo(self, what, action, *args):
		try:
			action(*args)
		except Exception as error:
			self.error = f"{self.error or ''}\n\nRecovery, {what}: {error}"

	def restart_machine(self):
		"""Start the box if it was left stopped; resume polls until it answers."""
		machine = self.machine_doc
		try:
			machine.sync()
		except CloudClientError:
			frappe.log_error(
				title=f"Server Resize {self.name}: syncing Machine {self.machine} failed",
				reference_doctype=self.doctype,
				reference_name=self.name,
			)
		if machine.status == "Stopped":
			machine.resume()
