# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure.cloud_provider.dns import Route53Error
from grove.infrastructure.doctype.blocked_ip.blocked_ip import BlockedIP
from grove.infrastructure.doctype.gateway_store.gateway_store import stores_in
from grove.infrastructure.fleet import PathwayHost, agent_release
from grove.pathway import projection


class GatewayServer(PathwayHost, Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		admin_token: DF.Password | None
		admin_url: DF.Data | None
		agent_version: DF.Data | None
		datum_token_expires_at: DF.Datetime | None
		frappe_public_key: DF.Code | None
		gateway_store: DF.Link | None
		geography: DF.Link | None
		health_check_id: DF.Data | None
		is_fail2ban_setup: DF.Check
		is_in_maintenance: DF.Check
		is_static_ip: DF.Check
		is_store_writer: DF.Check
		is_vector_setup: DF.Check
		isolate_caches: DF.Check
		last_synced_at: DF.Datetime | None
		machine: DF.Link
		memory_limit_mb: DF.Int
		network: DF.Link | None
		private_ip: DF.Data | None
		public_ip: DF.Data | None
		region: DF.Link | None
		ship_host_metrics: DF.Check
		status: DF.Literal["Pending", "Installing", "Active", "Broken", "Terminated"]
	# end: auto-generated types

	dns_fields = ("public_ip", "geography")

	def validate(self):
		self.validate_agent_version()
		self.set_admin_url()
		self.set_secret("admin_token")
		if self.is_store_writer and not self.gateway_store:
			frappe.throw(
				f"{self.name} is not on a Gateway Store yet — only a gateway deployed onto one can be its writer."
			)

	@frappe.whitelist()
	def set_isolate_caches(self, on: int):
		"""Button: give every team its own prompt-cache partition on this box, or share one again.
		Applied as maintenance is: config.json rewritten and the box signalled."""
		self.db_set("isolate_caches", on)
		frappe.enqueue_doc(self.doctype, self.name, "apply_config", queue="short", timeout=600)
		frappe.msgprint(f"{'Isolating' if on else 'Sharing'} caches on {self.name}.", alert=True)

	@property
	def archive_blockers(self):
		"""The last gateway of a region is what serves its boxes; with a sibling left, or nothing
		left to serve, it can go."""
		if not self.region or frappe.get_doc("Region", self.region).gateways(exclude=self.name):
			return []
		served = [
			doctype
			for doctype in ("Ingress Server", "Inference Server")
			if frappe.db.exists(doctype, {"region": self.region, "status": ("!=", "Terminated")})
		]
		if not served:
			return []
		return [f"Last gateway in {self.region}, which still has a live {' and '.join(served)}."]

	@property
	def is_maintenance_on(self):
		"""Its own switch or its Geography's: either keeps the box refusing new requests."""
		return bool(
			self.is_in_maintenance
			or (self.geography and frappe.db.get_value("Geography", self.geography, "is_in_maintenance"))
		)

	@property
	def network_store(self):
		"""The Active store of this box's Network, the Network read off the Machine live."""
		network = frappe.db.get_value("Machine", self.machine, "network")
		if not network:
			frappe.throw(f"Machine {self.machine} is in no Network — a gateway runs on its Network's store.")
		stores = stores_in(network, status="Active", replica_of=("is", "not set"))
		if not stores:
			frappe.throw(f"Network {network} has no Active Gateway Store — set one up before {self.name}.")
		return stores[0]

	def record_store(self, rc, store):
		"""Which store the agent now runs on, on the runs that wrote agent.env. A writer stays one
		while its store is unchanged, and a store with no Active writer takes this gateway. db.set_value,
		like record_agent_version, so it fires no on_update."""
		if rc != 0:
			return
		before = frappe.db.get_value(
			self.doctype, self.name, ["gateway_store", "is_store_writer"], as_dict=True
		)
		stays_writer = before.gateway_store == store and before.is_store_writer
		has_writer = frappe.db.exists(
			self.doctype, {"gateway_store": store, "is_store_writer": 1, "status": "Active"}
		)
		is_writer = bool(stays_writer or not has_writer)
		frappe.db.set_value(
			self.doctype, self.name, {"gateway_store": store, "is_store_writer": int(is_writer)}
		)

	@frappe.whitelist()
	def check_state(self):
		"""Button: which sections a tick would push, pushing nothing."""
		result = projection.check_state("Gateway Server", self.name)
		if result["in_sync"]:
			frappe.msgprint(f"{self.name} holds the current desired state.", alert=True)
		else:
			frappe.msgprint(
				f"Drift on {self.name}: {', '.join(result['drift'])} — "
				"the next tick (or Full Sync) will push it."
			)
		return result

	@frappe.whitelist()
	def full_sync(self):
		"""Button: push the COMPLETE key set + routing table to this proxy now
		(logged on a Pathway Sync doc)."""
		frappe.enqueue(
			"grove.pathway.projection.full_sync",
			queue="short",
			proxies=[self.name],
			trigger="Manual",
		)
		frappe.msgprint(f"Full sync queued for {self.name}.", alert=True)

	@frappe.whitelist()
	def pull_usage(self):
		"""Button: drain this box's store now instead of at the next hourly pull (logged on a
		Pathway Sync doc)."""
		frappe.enqueue(
			"grove.pathway.usage.pull_all", queue="short", gateways=[self.name], trigger="Manual", wait=60
		)
		frappe.msgprint(f"Usage pull queued for {self.name}.", alert=True)

	@property
	def caller_reference(self):
		"""Idempotency token for the health check. The creation stamp is in it so a name reused
		after a terminate cannot collide with the old box's check."""
		# The short name: Route53 caps a caller reference at 64 characters.
		return f"grove-{self.short_name}-{frappe.utils.get_datetime(self.creation):%Y%m%d%H%M%S}"

	def ensure_health_check(self, client):
		"""Created once, then kept on this box's address. It is what drops this box alone out of the
		multivalue answer when its /healthz stops answering 200."""
		if self.health_check_id:
			client.update_health_check_ip(self.health_check_id, self.public_ip)
			return self.health_check_id
		self.db_set(
			"health_check_id",
			client.create_endpoint_health_check(self.public_ip, self.hostname, self.caller_reference),
		)
		return self.health_check_id

	@frappe.whitelist()
	def sync_dns_records(self):
		"""Button + provision step: point this box's name at it and put it in the shared multivalue set
		behind its health check. UPSERT, so a box back on a new address is corrected by running it
		again."""
		client = self.dns_client()
		if not client:
			return None
		health_check_id = self.ensure_health_check(client)
		return client.upsert_gateway_records(
			self.fleet_zone,
			self.hostname,
			frappe.db.get_value("Geography", self.geography, "endpoint"),
			self.public_ip,
			self.name,
			health_check_id,
		)

	def delete_health_check(self, client):
		"""Only ever after its row has let go: Route53 refuses to delete a check a record still names."""
		if self.health_check_id:
			client.delete_health_check(self.health_check_id)
			self.db_set("health_check_id", "")

	def remove_dns_records(self):
		"""Two records, then the health check. A record already gone is not worth blocking a deletion
		over, and only InvalidChangeBatch is tolerated."""
		if not self.has_dns_records:
			return None
		client = self.dns_client()
		if not client:
			return None
		change = None
		try:
			change = client.delete_gateway_records(
				self.fleet_zone,
				self.hostname,
				frappe.db.get_value("Geography", self.geography, "endpoint"),
				self.public_ip,
				self.name,
				self.health_check_id,
			)
		except Route53Error as e:
			if e.code != "InvalidChangeBatch":
				raise
		self.delete_health_check(client)
		return change

	@failure.reports_failure(mark_broken=False)
	def _deploy_agent(self, agent_binary="", release="", reference_doctype=None, reference_docname=None):
		"""Install `release` — a Pathway Update's; blank is the one this box already runs — or, for a
		dev deploy, the build `agent_binary` names on the control plane, and rewrite agent.env and
		config.json. The reference names the doc the play is run for, e.g. a Pathway Update.

		Both are written whole from the same extra-vars provision passes, so a config-only run never
		blanks the admin token. Stays on the Redis it is on: moving a live gateway onto a store
		drains it first, which a deploy does not."""
		store = self.gateway_store
		release = release or self.agent_version
		play_name, rc = self.run_playbook(
			"deploy_agent.yml",
			extravars=self.get_agent_extravars(store, agent_binary, release),
			reference_doctype=reference_doctype,
			reference_docname=reference_docname,
		)
		self.record_agent_version(rc, release)
		self.record_store(rc, store)
		return play_name, rc

	def get_agent_extravars(self, store, agent_binary="", release=""):
		"""Everything agent.env and config.json render, onto `store`'s Redis. Resolved inside the job,
		so the secrets never sit in a job payload. The fleet key stays out: agent.env names only the
		certificate's path, and deploy_tls owns writing the material."""
		if not store:
			frappe.throw(f"{self.name} is on no Gateway Store — Setup it first.")
		tls_variables = self.tls_variables
		tls_variables.pop("fleet_tls_key", None)
		return {
			**agent_release(release or self.agent_version),
			"agent_binary": agent_binary,
			**self.admin_variables,
			"gateway_id": self.short_name,
			"gateway_region": self.region or "",
			"gateway_geography": self.geography or "",
			"gateway_host": frappe.db.get_value("Geography", self.geography, "endpoint")
			if self.geography
			else "",
			"proxy_hostname": self.hostname,
			**frappe.get_doc("Gateway Store", store).redis_variables,
			**tls_variables,
			**self.config_variables,
		}

	@failure.reports_failure(mark_broken=True)
	def provision(self, agent_binary=""):
		"""`agent_binary`: a dev deploy — a build on the control plane ships instead of the box's
		Pathway Version (see roles/install_gateway_agent)."""
		frappe.db.set_value("Gateway Server", self.name, "status", "Installing")
		frappe.db.commit()

		store = self.network_store
		play_name, rc = self.run_playbook(
			"gateway.yml",
			extravars={
				**self.get_agent_extravars(store, agent_binary),
				**self.tls_variables,
				**self.memory_variables,
			},
		)

		# Derived at validate, so a zone set after the last save leaves it naming the old address.
		self.set_admin_url()
		frappe.db.set_value(
			"Gateway Server",
			self.name,
			{"status": "Active" if rc == 0 else "Broken", "admin_url": self.admin_url},
		)
		self.record_store(rc, store)
		frappe.db.commit()

		if rc == 0:
			self.queue_vector()
			self.queue_fail2ban()
			self.queue_blocked_ips()
			self.sync_dns_records()
		return play_name, rc

	@frappe.whitelist()
	def setup_fail2ban(self):
		"""Button: fail2ban on this box — a peer that fails SSH logins or is refused on /grove-admin
		is banned. Run again to re-render the jails."""
		if self.status != "Active":
			frappe.throw(f"{self.name} is {self.status} — set it up before setting up fail2ban.")
		self.queue_fail2ban()
		frappe.msgprint(f"Setting up fail2ban on {self.name} — watch its Ansible Plays.", alert=True)

	def queue_fail2ban(self):
		"""Its own job — after Setup too, so a failed install never marks a serving box Broken. Queued
		at once, as Vector is: the job reads nothing its caller has yet to commit, and held for the
		commit it would be dropped when a later step of Setup fails."""
		frappe.enqueue_doc(  # nosemgrep: frappe-enqueue-without-after-commit
			self.doctype, self.name, "provision_fail2ban", queue="long", timeout=1200
		)

	@failure.reports_failure(mark_broken=False)
	def provision_fail2ban(self):
		play_name, rc = self.run_playbook("fail2ban.yml")
		if rc != 0:
			frappe.throw(f"fail2ban.yml failed on {self.name} (Ansible Play {play_name}).")
		self.db_set("is_fail2ban_setup", 1)
		return play_name, rc

	def queue_blocked_ips(self):
		"""The Blocked IP list as its own job, queued at once for the reasons queue_fail2ban gives."""
		frappe.enqueue_doc(  # nosemgrep: frappe-enqueue-without-after-commit
			self.doctype, self.name, "sync_blocked_ips", queue="long", timeout=1200
		)

	@failure.reports_failure(mark_broken=False)
	def sync_blocked_ips(self):
		"""Job: the whole list onto this box's firewall. The play replaces the table, so an entry
		deleted in Grove is gone from the box."""
		play_name, rc = self.run_playbook("blocked_ips.yml", extravars=BlockedIP.get_firewall_variables())
		if rc != 0:
			frappe.throw(f"blocked_ips.yml failed on {self.name} (Ansible Play {play_name}).")
		return play_name, rc
