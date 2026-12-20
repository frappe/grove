# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt


import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure.doctype.gpu.gpu import cards_on
from grove.infrastructure.fleet import FleetHost


class InferenceServer(FleetHost, Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		data_path: DF.Data
		geography: DF.Link | None
		ingress: DF.Link | None
		is_provisioned: DF.Check
		is_standalone: DF.Check
		is_static_ip: DF.Check
		machine: DF.Link
		machine_ip: DF.Data | None
		monitoring_agent: DF.Link | None
		network: DF.Link | None
		private_ip: DF.Data | None
		region: DF.Link | None
		status: DF.Literal["Pending", "Installing", "Active", "Broken", "Terminated"]
		use_instance_store_for_hf_cache: DF.Check
	# end: auto-generated types

	dns_fields = ("machine_ip",)

	def validate(self):
		if self.is_standalone and self.ingress:
			frappe.throw("A Standalone box takes no Ingress Server — clear one of the two.")
		self.validate_standalone_is_fixed()
		self.validate_ingress_network()
		self.validate_instance_store()

	def validate_standalone_is_fixed(self):
		"""A set-up box keeps its choice: its replicas' URLs and DNS record depend on the flag."""
		before = self.get_doc_before_save()
		if before and before.is_provisioned and before.is_standalone != self.is_standalone:
			frappe.throw(f"Standalone is fixed once {self.name} is set up.")

	def on_update(self):
		"""The DNS record follows the flag, so a replica never derives a name nothing resolves. Routes
		need no hook: moving a box between ingresses moves both tables' hashes for the next tick."""
		before = self.get_doc_before_save()
		was_standalone = bool(before and before.is_standalone)
		if self.is_standalone and not was_standalone and self.machine_ip:
			self.sync_dns_records()
		terminated = self.has_value_changed("status") and self.status == "Terminated"
		if was_standalone and (terminated or not self.is_standalone):
			self.remove_dns_records()
		if terminated:
			self.terminate_replicas()

	def terminate_replicas(self):
		"""The box is gone and its containers with it: nothing to tear down, only rows that would
		keep a route and their cards. Terminated by `db.set_value`, so the cards are released here."""
		from grove.grove.doctype.model.model import sync_published

		replicas = frappe.get_all(
			"Model Replica",
			filters={"inference_server": self.name, "status": ("!=", "Terminated")},
			fields=["name", "model"],
		)
		if not replicas:
			return
		names = [replica.name for replica in replicas]
		frappe.db.set_value("GPU", {"held_by": ("in", names)}, "held_by", None)
		frappe.db.set_value(
			"Model Replica", {"name": ("in", names)}, {"status": "Terminated", "engine_port": 0}
		)
		for model in sorted({replica.model for replica in replicas}):
			sync_published(model)

	def on_trash(self):
		if self.is_standalone:
			self.remove_dns_records()

	def validate_instance_store(self):
		"""The checkbox is only honest on a box that has the hardware."""
		if not self.use_instance_store_for_hf_cache or not self.machine:
			return
		disks = frappe.db.get_value("Machine", self.machine, "instance_store_disks")
		if not disks:
			frappe.throw(
				f"Machine {self.machine} has no instance-store NVMe (run Sync Instance Type "
				"on it if that looks wrong) — untick Use Instance Store For HF Cache."
			)

	def validate_ingress_network(self):
		"""An ingress can only reach this box privately if the two share a VPC. Checked here
		because nothing downstream can say so: a mismatch produces an ingress with an empty table
		and a model that reads unavailable, days later, with nothing pointing back here."""
		if not self.ingress:
			return
		ingress_network = frappe.db.get_value("Ingress Server", self.ingress, "network")
		box_network = frappe.db.get_value("Machine", self.machine, "network") if self.machine else None
		if ingress_network != box_network:
			frappe.throw(
				f"Ingress Server {self.ingress} is in Network {ingress_network or 'none'}, but "
				f"{self.name} is in {box_network or 'none'}. An ingress reaches only the boxes "
				f"inside its own VPC."
			)

	def before_insert(self):
		self.default_to_network_singletons()

	def before_rename(self, old, new, merge=False):
		"""A standalone box's name is its DNS record and every replica's Engine URL, which only a
		Geography Endpoint Move carries along with it."""
		if not self.is_standalone:
			return
		if not (self.geography and frappe.get_doc("Geography", self.geography).is_being_moved):
			frappe.throw(
				f"{old} is Standalone: its name is its DNS record and every replica's Engine URL — "
				"only a Geography Endpoint Move renames it."
			)

	def sync_engine_urls(self):
		"""Every live replica here that holds an Engine URL given the one this box derives now: a
		Geography Endpoint Move changed the fleet name it is built on."""
		replicas = frappe.get_all(
			"Model Replica",
			filters={
				"inference_server": self.name,
				"engine_url": ("is", "set"),
				"status": ("!=", "Terminated"),
			},
			pluck="name",
		)
		for name in replicas:
			engine_url = frappe.get_doc("Model Replica", name).derived_engine_url
			frappe.db.set_value("Model Replica", name, "engine_url", engine_url)

	def move_records(self, former_zone, **play_reference):
		"""Standalone, it has a record and serves the fleet certificate, and both follow its name.
		Behind an ingress it is reached by address and has neither."""
		if self.is_standalone:
			return super().move_records(former_zone, **play_reference)
		return None

	def answer_at_hostname(self, **play_reference):
		"""The certificate for the new name onto this box's nginx. Gateways do not verify it, so
		nothing dials the name after. → the play."""
		play_name, rc = self.deploy_tls(**play_reference)
		if rc != 0:
			frappe.throw(f"deploy_tls.yml failed on {self.name} (Ansible Play {play_name}).")
		return play_name

	def default_to_network_singletons(self):
		"""A Network with exactly one ingress, or one monitoring agent, leaves no choice to make,
		so a new server takes it. Two or more stay an operator's pick; a Terminated one is not a
		candidate. Reads the Machine's Network live, like validate_ingress_network."""
		network = self.machine and frappe.db.get_value("Machine", self.machine, "network")
		if not network:
			return
		boxes = frappe.get_all("Machine", filters={"network": network}, pluck="name")
		for field, doctype in (("ingress", "Ingress Server"), ("monitoring_agent", "Monitoring Agent")):
			if self.get(field) or (field == "ingress" and self.is_standalone):
				continue
			names = frappe.get_all(
				doctype,
				filters={"machine": ("in", boxes), "status": ("!=", "Terminated")},
				pluck="name",
			)
			if len(names) == 1:
				self.set(field, names[0])

	@property
	def archive_blockers(self):
		"""A replica that is not Terminated still owns cards, a port and a route on this box."""
		replicas = frappe.get_all(
			"Model Replica",
			filters={"inference_server": self.name, "status": ("!=", "Terminated")},
			pluck="name",
		)
		if not replicas:
			return []
		return [f"Replicas still placed here: {', '.join(replicas)}. Tear them down first."]

	@property
	def hf_home(self):
		if self.use_instance_store_for_hf_cache:
			return "/mnt/instance/hf"
		return f"{self.data_path}/hf"

	@property
	def machine_doc(self):
		if not self.machine:
			frappe.throw(f"Inference Server {self.name} has no Machine to reach.")
		return frappe.get_doc("Machine", self.machine)

	@property
	def gpus(self):
		"""The cards on this box, in CUDA index order."""
		if not self.machine:
			return []
		return cards_on([self.machine])

	def run_command(self, command, timeout=60):
		return self.machine_doc.run_command(command, timeout=timeout)

	def stream_command(self, command):
		return self.machine_doc.stream_command(command)

	@frappe.whitelist()
	def get_gpu_allocation(self):
		"""The holder is a column on the card, so this panel and the placement that refuses a taken
		card read the same row. A blank `held_by` is genuinely free — a stopped replica released its
		cards on purpose."""
		gpus = self.gpus
		holders = [gpu.held_by for gpu in gpus if gpu.held_by]
		replicas = {}
		if holders:
			rows = frappe.get_list(
				"Model Replica", filters={"name": ("in", holders)}, fields=["name", "model"]
			)
			replicas = {row.name: row for row in rows}
		for gpu in gpus:
			replica = replicas.get(gpu.held_by)
			gpu.deployments = [replica] if replica else []
			gpu.status = "Allocated" if gpu.held_by else "Free"
		return gpus

	@frappe.whitelist()
	def update_scrape_auth(self):
		"""Button: rewrite this box's metrics htpasswd from the current scrape hash, re-running the
		exporters with it (and DCGM if cards have appeared since Setup). Setup installs all of that
		already; this is the path after a Scrape Password rotation, which no box learns of by itself."""
		if not self.machine:
			frappe.throw("Set a Machine before updating its scrape auth.")
		frappe.enqueue_doc(self.doctype, self.name, "provision_exporters", queue="long", timeout=1800)
		frappe.msgprint(f"Updating scrape auth on {self.name} — watch its Ansible Plays.", alert=True)

	@failure.reports_failure(mark_broken=False)
	def provision_exporters(self):
		"""Job: exporters.yml, DCGM included when the Machine has GPU rows. The exporters only LISTEN;
		nothing installed here is told which agent scrapes them."""
		machine = frappe.get_doc("Machine", self.machine)
		if not machine.public_ip:
			frappe.throw(f"Machine {machine.name} has no public IP — nothing to connect to.")
		return self.run_playbook(
			"exporters.yml",
			project="Monitoring Agent",
			extravars={
				"monitoring_has_gpu": bool(machine.gpus),
				**frappe.get_single("Grove Settings").scrape_auth_variables,
			},
		)

	@frappe.whitelist()
	def setup(self):
		"""Run once per box before deploying models onto it — Model Deployment.setup gates on
		is_provisioned."""
		if not self.machine:
			frappe.throw("Set a Machine before provisioning.")
		if not (self.ingress or self.is_standalone):
			frappe.throw(
				"Pick the Ingress Server that fronts this box, or tick Standalone to have the "
				"gateways dial it directly — Setup installs a different front for each."
			)
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"provision",
			queue="long",
			# Has to outlast the driver reboot, which is half an hour on a bare metal box.
			timeout=5400,
		)
		frappe.msgprint(f"Provisioning {self.name} — watch its Ansible Plays.", alert=True)

	@failure.reports_failure(mark_broken=True)
	def provision(self):
		"""NVIDIA driver + data volume + Docker (the gpu_host role), then its metrics exporters
		(node_exporter, dcgm_exporter if the Machine has GPUs) — all in the one provision.yml play,
		so Setup is a single Ansible run."""
		frappe.db.set_value("Inference Server", self.name, "status", "Installing")
		frappe.db.commit()

		is_bare_metal = frappe.db.get_value("Machine", self.machine, "is_bare_metal")
		play_name, rc = self.run_playbook(
			"provision.yml",
			extravars={
				"gpu_data_mount": self.data_path,
				"gpu_instance_store_hf_cache": bool(self.use_instance_store_for_hf_cache),
				"monitoring_has_gpu": bool(self.gpus),
				"gpu_reboot_timeout": 1800 if is_bare_metal else 600,
				**frappe.get_single("Grove Settings").scrape_auth_variables,
				**self.tls_variables,
			},
		)

		ok = rc == 0
		frappe.db.set_value(
			"Inference Server",
			self.name,
			{"status": "Active" if ok else "Broken", "is_provisioned": 1 if ok else 0},
		)
		if ok and self.is_standalone:
			self.sync_dns_records()
		return play_name, rc

	@property
	def front_url(self):
		"""Where the gateways dial this box: its fleet name when standalone and the fleet publishes
		names (what dns_client needs), its public IP otherwise."""
		if self.is_standalone and self.has_fleet_name:
			return f"https://{self.hostname}"
		if not self.machine_ip:
			frappe.throw(
				f"Inference Server {self.name} has no machine IP (set its Machine's public IP) — "
				"nothing to dial."
			)
		return f"https://{self.machine_ip}"

	@property
	def tls_variables(self):
		"""A standalone box's nginx serves the fleet wildcard once one is issued; any other box keeps
		grove_https's self-signed box.crt. Carries the key, so resolve it inside the job."""
		variables = FleetHost.tls_variables.fget(self)
		if not (self.is_standalone and variables["fleet_tls_cert"]):
			return {}
		return {
			**variables,
			# nginx's master reads it as root, and the inference plays create no frappe user.
			"fleet_tls_key_owner": "root",
			"grove_tls_cert": "{{ fleet_tls_cert_path }}",
			"grove_tls_key": "{{ fleet_tls_key_path }}",
			"grove_tls_selfsigned": False,
		}

	@frappe.whitelist()
	def deploy_tls(self, **play_reference):
		"""Button + renewal push: rewrite the fleet certificate and reload nginx onto it."""
		return self.run_playbook("deploy_tls.yml", extravars=self.tls_variables, **play_reference)
