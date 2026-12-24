# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import base64
import binascii
from datetime import UTC, datetime

import frappe
from frappe.model.document import Document

from grove import failure
from grove.infrastructure.ansible import task_result
from grove.infrastructure.fleet import NamedHost

REDIS_PORT = 6379
RDB_MAGIC = b"REDIS"
# The password is read on the box from requirepass, so it never lands in argv or a log. A store set
# up before store-redis still runs the packaged redis, and has only its conf and log directory.
CONFS = "/etc/store-redis/redis.conf /etc/redis/redis.conf"
LOGS = ["/var/log/store-redis/*.log", "/var/log/redis/*.log"]
AUTH = f"REDISCLI_AUTH=\"$(cat {CONFS} 2>/dev/null | awk '/^requirepass/{{print $2; exit}}')\""
DUMP = f"{AUTH} redis-cli --rdb - 2>/dev/null | base64 -w0"
REPLICATION = f"{AUTH} redis-cli info replication 2>/dev/null"
LINK_UP = "master_link_status:up"
# The redis role's last task, as an Ansible Task records it.
VERSION_TASK = "redis : read the running redis version"


class GatewayStore(NamedHost, Document):
	"""The one Redis a Network's gateways share. One in-flight counter per replica is what caps a
	standalone box across those gateways; everything else they hold lives here with it."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		datum_token_expires_at: DF.Datetime | None
		former_redis_password: DF.Password | None
		frappe_public_key: DF.Code | None
		geography: DF.Link | None
		is_vector_setup: DF.Check
		last_backup_at: DF.Datetime | None
		last_backup_key: DF.Data | None
		last_synced_at: DF.Datetime | None
		machine: DF.Link
		network: DF.Link | None
		private_ip: DF.Data | None
		public_ip: DF.Data | None
		redis_password: DF.Password | None
		redis_version: DF.Data | None
		region: DF.Link | None
		replica_of: DF.Link | None
		ship_host_metrics: DF.Check
		status: DF.Literal["Pending", "Installing", "Active", "Broken", "Terminated"]
	# end: auto-generated types

	def validate(self):
		if self.replica_of:
			self.validate_replica_of()
		else:
			self.set_secret("redis_password")

	def validate_replica_of(self):
		"""A replica follows a store that follows no one, across its own VPC: 6379 opens to nothing else."""
		master = frappe.db.get_value(self.doctype, self.replica_of, ["replica_of", "machine"], as_dict=True)
		if master.replica_of:
			frappe.throw(f"{self.replica_of} is itself a replica of {master.replica_of} — follow that store.")
		network, master_network = (
			frappe.db.get_value("Machine", machine, "network") for machine in (self.machine, master.machine)
		)
		if network != master_network:
			frappe.throw(
				f"{self.replica_of} is in Network {master_network}, Machine {self.machine} in {network} — "
				"a replica runs in its store's Network."
			)

	@property
	def archive_blockers(self):
		blockers = []
		if gateways := gateways_on(self.name, status=("!=", "Terminated")):
			blockers.append(f"Gateways still run on this store: {', '.join(gateways)}.")
		if replicas := replicas_of(self.name):
			blockers.append(f"Replicas still follow this store: {', '.join(replicas)}.")
		return blockers

	@property
	def master(self):
		"""The store a replica copies; None on a store that follows no one."""
		return frappe.get_doc(self.doctype, self.replica_of) if self.replica_of else None

	@property
	def password(self):
		"""One secret per data set: a replica's is its master's. Resolve it inside a job."""
		return (self.master or self).get_password("redis_password")

	@property
	def former_password(self):
		"""What Redis still accepts beside `password`: set by a rotation, until the old one is removed."""
		return self.get_password("former_redis_password", raise_exception=False)

	@property
	def listen_ip(self):
		"""The Machine's private address, live: where Redis binds and the gateways dial."""
		private_ip = frappe.db.get_value("Machine", self.machine, "private_ip")
		if not private_ip:
			frappe.throw(
				f"Machine {self.machine} has no private IP — its gateways would have nothing to dial."
			)
		return private_ip

	@property
	def redis_variables(self):
		"""What a gateway on this store is given. Carries the password, so resolve it inside a job."""
		if self.replica_of:
			frappe.throw(f"{self.name} is a replica and takes no writes — gateways dial {self.replica_of}.")
		return {"redis_addr": f"{self.listen_ip}:{REDIS_PORT}", "redis_password": self.password}

	@property
	def play_variables(self):
		"""What store.yml is passed. Carries the password, so resolve it inside a job."""
		variables = {"redis_bind_ip": self.listen_ip, "redis_password": self.password}
		if self.replica_of:
			variables["redis_replica_of"] = self.master.listen_ip
		return variables

	@property
	def vector_variables(self):
		"""redis's log, and the exporter that rides along on the store's own password; vector.yml
		lays it on seeing one."""
		return {
			"vector_log_files": LOGS,
			"vector_unshipped_lines": [],
			"vector_redis_password": self.password,
		}

	@frappe.whitelist(methods=["POST"])
	def rotate_redis_password(self):
		"""Button: a new Redis password on this store, its replicas and every gateway on it."""
		self.queue_password_job("apply_new_redis_password", "Rotating the Redis password")

	@frappe.whitelist(methods=["POST"])
	def remove_old_redis_password(self):
		"""Button: Redis stops accepting the password it held before the last rotation."""
		if not self.former_password:
			frappe.throw(f"{self.name} accepts no old Redis password.")
		self.queue_password_job("forget_old_redis_password", "Removing the old Redis password")

	def queue_password_job(self, method, doing):
		if self.replica_of:
			frappe.throw(f"{self.name} takes its password from {self.replica_of} — change it there.")
		if self.status != "Active":
			frappe.throw(f"{self.name} is {self.status} — only an Active store's password is changed.")
		if not self.redis_version:
			frappe.throw(f"{self.name} runs the packaged Redis, which has no store-redis config to write.")
		frappe.enqueue_doc(
			self.doctype, self.name, method, queue="long", timeout=7200, enqueue_after_commit=True
		)
		frappe.msgprint(f"{doing} of {self.name} — watch its Ansible Plays.", alert=True)

	@failure.reports_failure(mark_broken=False)
	def apply_new_redis_password(self):
		"""Job: Redis accepts a new password beside the one in use, then each gateway restarts onto the
		new one, so none is ever locked out. Run again before the old one is removed, it mints nothing
		and carries on with the same password: that is the retry."""
		self.reload()  # the backup stamps this doc every five minutes
		if not self.former_password:
			self.former_redis_password = self.get_password("redis_password")
			self.redis_password = frappe.generate_hash(length=48)
			self.save()
			# Kept before the plays: a box may take the password even when its play fails.
			frappe.db.commit()  # nosemgrep
		for store in self.set_accepted_passwords(self.former_password):
			store.queue_vector()
		for name in gateways_on(self.name):
			gateway = frappe.get_doc("Gateway Server", name)
			play_name, rc = gateway._deploy_agent(reference_doctype=self.doctype, reference_docname=self.name)
			self.check_took_password(gateway, play_name, rc)

	@failure.reports_failure(mark_broken=False)
	def forget_old_redis_password(self):
		"""Job: Redis accepts the current password alone. A gateway that never took it is locked out
		at its next connect, which is why this is a button of its own and not the rotation's end."""
		self.set_accepted_passwords(former="")
		self.reload()
		self.former_redis_password = ""
		self.save()

	def set_accepted_passwords(self, former):
		"""password.yml on this store, then on each Active replica. → those stores."""
		replicas = [frappe.get_doc(self.doctype, name) for name in replicas_of(self.name, status="Active")]
		for store in (self, *replicas):
			variables = {**store.play_variables, "redis_former_password": former}
			self.check_took_password(store, *store.run_playbook("password.yml", extravars=variables))
		return (self, *replicas)

	def check_took_password(self, server, play_name, rc):
		if rc != 0:
			frappe.throw(f"{server.name} did not take the Redis password (Ansible Play {play_name}).")

	@failure.reports_failure(mark_broken=True)
	def provision(self):
		frappe.db.set_value(self.doctype, self.name, "status", "Installing")
		frappe.db.commit()
		play_name, rc = self.run_playbook("store.yml", extravars=self.play_variables)
		frappe.db.set_value(self.doctype, self.name, "status", "Active" if rc == 0 else "Broken")
		if rc == 0:
			self.record_redis_version(play_name)
			# Redis is up whatever Route53 says next: a DNS failure must not roll that back.
			frappe.db.commit()  # nosemgrep
			self.queue_vector()
			self.sync_dns_records()
		return play_name, rc

	def record_redis_version(self, play_name):
		"""What the box reports after Setup, not the role's `~=` setting: stores set up on
		different days take different patch releases."""
		version = task_result(play_name, VERSION_TASK).get("stdout", "").strip()
		frappe.db.set_value(self.doctype, self.name, "redis_version", version)

	def backup(self):
		"""A point-in-time RDB off the live Redis into its geography's backup bucket, and the doc points at it.
		run_command merges stderr and never raises, so the RDB magic is the check: NOAUTH, a dead
		box or a warning-only answer all fail here, loudly. → the object key."""
		output = frappe.get_doc("Machine", self.machine).run_command(["sh", "-c", DUMP], timeout=120)
		try:
			data = base64.b64decode(output.split()[-1]) if output else b""
		except binascii.Error:
			data = b""
		if not data.startswith(RDB_MAGIC):
			frappe.throw(f"{self.name}: no RDB came back: {output[-200:]!r}")
		# ponytail: the whole RDB rides base64 through one SSH read; stream to a file past ~100 MB.
		bucket, client = frappe.get_doc("Geography", self.geography).get_backup_bucket_and_client()
		key = backup_key(self.name)
		client.put_object(Bucket=bucket, Key=key, Body=data)
		frappe.db.set_value(
			self.doctype, self.name, {"last_backup_key": key, "last_backup_at": frappe.utils.now_datetime()}
		)
		return key

	def check_replication(self):
		"""No client reads a replica, so a dropped link to its master shows nowhere but here."""
		output = frappe.get_doc("Machine", self.machine).run_command(["sh", "-c", REPLICATION], timeout=30)
		if LINK_UP not in output:
			failure.report(
				self.doctype,
				self.name,
				"Replication down",
				f"Not following {self.replica_of}: {output[-200:]!r}",
			)


def stores_in(network, **filters):
	"""The stores whose Machine is in `network`, membership read off the Machine live."""
	boxes = frappe.get_all("Machine", filters={"network": network}, pluck="name")
	if not boxes:
		return []
	return frappe.get_all("Gateway Store", filters={"machine": ("in", boxes), **filters}, pluck="name")


def gateways_on(store, **filters):
	"""The gateways running on `store` — Active ones unless `filters` says otherwise."""
	return frappe.get_all(
		"Gateway Server",
		filters={"gateway_store": store, "status": "Active", **filters},
		order_by="name asc",
		pluck="name",
	)


def replicas_of(store, **filters):
	"""The replicas still following `store`, whatever their state short of Terminated unless
	`filters` says otherwise."""
	return frappe.get_all(
		"Gateway Store",
		filters={"replica_of": store, "status": ("!=", "Terminated"), **filters},
		pluck="name",
	)


def backup_key(store, at=None):
	"""Per store, UTC-stamped in the drain-id format, so a listing sorts by time and a drain id
	compares against it as a string."""
	stamp = (at or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
	return f"gateway-store/{store}/{stamp}.rdb"


def backup_all():
	"""Every 5 minutes: each Active store's RDB to its geography's bucket, one after another. A replica
	holds the same data, so only the store it follows is backed up."""
	geographies = frappe.get_all("Geography", filters={"backup_bucket": ("is", "set")}, pluck="name")
	if not geographies:
		return
	stores = frappe.get_all(
		"Gateway Store",
		filters={"status": "Active", "geography": ("in", geographies), "replica_of": ("is", "not set")},
		pluck="name",
	)
	for name in stores:
		try:
			frappe.get_doc("Gateway Store", name).backup()
			frappe.db.commit()
		except Exception as error:
			frappe.db.rollback()
			frappe.log_error(f"Gateway Store backup failed: {name}")
			failure.report("Gateway Store", name, "Backup failed", str(error))


def check_replicas():
	"""Every 5 minutes: each Active replica is asked whether it still follows its master."""
	replicas = frappe.get_all(
		"Gateway Store", filters={"status": "Active", "replica_of": ("is", "set")}, pluck="name"
	)
	for name in replicas:
		frappe.get_doc("Gateway Store", name).check_replication()
