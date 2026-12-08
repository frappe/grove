# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""A box the fleet names. Gateway Server and Ingress Server both stand on a Machine, answer to
`<name>.<fleet zone>`, run the same Go agent and are reached at their own admin URL. A standalone
Inference Server takes the name and the certificate, not the agent. What differs — the playbook, the
DNS records, what the agent is given — stays on the doctype. Deliberately a mixin rather than one
doctype with a role flag: a doctype with no tenant fields cannot be talked into being pushed keys."""

import time

import frappe
import requests
from frappe.utils import escape_html

from grove import failure
from grove.infrastructure import datum
from grove.infrastructure.cloud_provider.dns import Route53Client, Route53Error
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob
from grove.infrastructure.server import Server
from grove.infrastructure.tls import dns_credentials
from grove.naming import rezone
from grove.pathway.run import Target

INSTANCE_TYPES_TTL_SEC = 6 * 3600


def instance_size(info):
	return f"{info['vcpus']} vCPU · {info['memory_mb'] / 1024:g} GiB"


def pathway_repo():
	"""The GitHub owner/name every box downloads pathway from. No default, so blank is refused."""
	repo = frappe.db.get_single_value("Grove Settings", "pathway_repo")
	if not repo:
		frappe.throw(
			"Set Pathway Repo in Grove Settings — it names the GitHub repo each box downloads pathway from."
		)
	return repo


def agent_release(version):
	"""Extra-vars naming the release a box installs: the tag and the repo it is published in.
	Blank is refused: an empty tag 404s a play twenty minutes in."""
	if not version:
		frappe.throw("No Pathway Version to install — set it on the server before Provision.")
	return {"agent_version": version, "agent_repo": pathway_repo()}


def check_release_is_published(repo, release):
	"""The asset every install checks its download against, so a typo fails before any box is touched."""
	url = f"https://github.com/{repo}/releases/download/{release}/sha256sums.txt"
	response = requests.head(url, allow_redirects=True, timeout=10)
	if response.status_code != 200:
		frappe.throw(f"{repo} has no published release {release}: {url} answered {response.status_code}.")


class NamedHost(Server):
	"""A box with its own A record at <short name>.<fleet zone>, and nothing else from the fleet.
	A Gateway Store stops here: operators SSH to it by name, but nothing dials it over HTTP.
	Every named box ships its logs and host metrics with Vector, so that lives here too."""

	dns_fields = ("public_ip",)

	def set_secret(self, field):
		"""Generate the Password `field` unless a value stands behind it. Checked through get_password:
		a saved Password reads back as asterisks even when its __Auth row is gone. Clearing the field
		and saving rotates it; the box holds the old value until its next deploy."""
		if not self.get_password(field, raise_exception=False):
			setattr(self, field, frappe.generate_hash(length=48))

	@property
	def hostname(self):
		"""<short name>.<its geography's zone>, covered by that geography's wildcard — the doc name
		itself for a box named with its domain. Blank with no zone, and then the box has no name at
		all — it is reached by IP over plain HTTP. The short name is a DNS-legal label:
		validate_label_name allows letters, digits and '-' only, on insert."""
		zone = self.fleet_zone
		return f"{self.short_name}.{zone}" if zone else ""

	@property
	def has_fleet_name(self):
		"""Whether this box is published in DNS: its geography has a zone, and the fleet a DNS
		Provider to write it with."""
		return bool(self.fleet_zone and frappe.db.get_single_value("Grove Settings", "dns_provider"))

	@property
	def has_dns_records(self):
		"""Whether this box ever got far enough to have records worth removing. The removal paths
		ask first: dns_client throws when a record's ingredients are missing, and a server that never
		reached a public IP has nothing in DNS — refusing to delete it strands the doc and, through
		the link, the Machine underneath it."""
		return all(self.get(field) for field in self.dns_fields)

	def dns_client(self):
		if not self.has_fleet_name:
			return None
		missing = [self.meta.get_label(field) for field in self.dns_fields if not self.get(field)]
		if missing:
			frappe.throw(f"{self.doctype} {self.name} needs {' and '.join(missing)} before its DNS records.")
		return Route53Client(*dns_credentials())

	@frappe.whitelist()
	def sync_dns_records(self):
		"""Button + provision step: point this box's name at its address. UPSERT, so a box back on a
		new address is corrected by running it again. One record, no shared name."""
		client = self.dns_client()
		if not client:
			return None
		return client.upsert_ingress_records(
			self.fleet_zone, self.hostname, self.get(self.dns_fields[0]), self.name
		)

	def remove_dns_records(self):
		"""This box's record, on the way out. One already gone is not worth blocking a deletion
		over, and only InvalidChangeBatch is tolerated."""
		if not self.has_dns_records:
			return None
		client = self.dns_client()
		if not client:
			return None
		try:
			return client.delete_ingress_records(
				self.fleet_zone, self.hostname, self.get(self.dns_fields[0]), self.name
			)
		except Route53Error as e:
			if e.code != "InvalidChangeBatch":
				raise
			return None

	def rename_to_zone(self, former_zone):
		"""A Geography Endpoint Move's first half for this box: Machine and server off `former_zone`
		and onto the Geography's; a one-label name stays. rename_doc carries every Link to them.
		→ the server doc as it is now named."""
		zone = self.fleet_zone
		for doctype, name in (("Machine", self.machine), (self.doctype, self.name)):
			if (renamed := rezone(name, former_zone, zone)) != name:
				frappe.rename_doc(doctype, name, renamed)
		return frappe.get_doc(self.doctype, rezone(self.name, former_zone, zone))

	def move_records(self, former_zone, **play_reference):
		"""The second half, once renamed: its records written under the new name, the box answering
		there, its record under `former_zone` deleted, Vector re-rendered for the new labels. Safe
		to repeat. → the play that deployed its certificate, if one ran."""
		self.sync_dns_records()
		play_name = self.answer_at_hostname(**play_reference)
		self.delete_former_record(former_zone)
		# Committed before another worker looks the doc up by its new name.
		frappe.db.commit()
		if self.is_vector_setup:
			self.queue_vector()
		return play_name

	def answer_at_hostname(self, **play_reference):
		"""What a box needs past its record before it is dialled at a new name. Nothing here: a
		Gateway Store is never dialled by name."""

	def delete_former_record(self, former_zone):
		"""The A record this box answered at under `former_zone`. A gateway's rows at an endpoint its
		Geography moved off are not here: the Geography keeps those in step until it is removed."""
		client = self.dns_client()
		if client and former_zone and former_zone != self.fleet_zone:
			client.delete_records_at(former_zone, [f"{self.short_name}.{former_zone}"])

	def on_update(self):
		if self.has_value_changed("status") and self.status == "Terminated":
			self.remove_dns_records()

	def on_trash(self):
		self.remove_dns_records()

	@frappe.whitelist()
	def setup(self):
		"""Button: run this doctype's provision play on the box."""
		frappe.enqueue_doc(self.doctype, self.name, "provision", queue="long", timeout=1800)
		frappe.msgprint(f"Provisioning {self.name} — watch its Ansible Plays.", alert=True)

	@frappe.whitelist()
	def resize_options(self):
		"""What the Resize Server prompt shows: this box's type, and the types it can move to — no GPUs
		(a gateway or store has no use for one). The list is cached six hours: 400-odd types over
		several pages, changing slower than a form opens. The insert check still has the last word."""
		machine = frappe.get_doc("Machine", self.machine)
		machine.require_instance()
		client = machine.cloud_client
		network = machine.network_doc
		zone = network.availability_zone if network else ""
		key = (
			f"instance_types:{machine.cloud_provider}:{machine.region_code}:{machine.cpu_architecture}:{zone}"
		)
		options = frappe.cache.get_value(key, expires=True)
		if options is None:
			options = client.list_instance_types(machine.cpu_architecture, zone)
			frappe.cache.set_value(key, options, expires_in_sec=INSTANCE_TYPES_TTL_SEC)
		current = client.get_instance_type_info(machine.instance_type)
		return {
			"current": {**current, "size": instance_size(current)},
			"options": [
				{**t, "size": instance_size(t)}
				for t in options
				if not t["gpus"] and t["instance_type"] != machine.instance_type
			],
		}

	@frappe.whitelist()
	def resize(self, instance_type: str):
		"""Button: a Server Resize for this box, a Grove Job ready to Start from its form. Gateway
		Server and Gateway Store."""
		name = GroveJob.create(self, "Server Resize", instance_type=instance_type)
		frappe.msgprint(f"Grove Job {name} is ready — Start it there.", alert=True)
		return name

	@frappe.whitelist()
	def install_vector(self):
		"""Button: put Vector on this box, pushing its logs — and host metrics when ticked — to its
		Region's datum. Run again to re-render the config; the hourly tick does the same for a
		token about to run out."""
		if self.status != "Active":
			frappe.throw(f"{self.name} is {self.status} — set it up before installing Vector.")
		self.check_vector_ready()
		self.queue_vector()
		frappe.msgprint(f"Installing Vector on {self.name} — watch its Ansible Plays.", alert=True)

	def check_vector_ready(self):
		problems = frappe.get_doc("Region", self.region).vector_problems + datum.credential_problems()
		if problems:
			frappe.throw("<br>".join(problems), title=f"{self.name} is not ready for Vector")

	def queue_vector(self):
		"""Vector as its own job — after Setup too, so a datum problem never marks a freshly set-up
		box Broken."""
		frappe.enqueue_doc(self.doctype, self.name, "provision_vector", queue="long", timeout=1200)

	@property
	def vector_variables(self):
		"""What this kind of box asks Vector to read and keep: its log files, the lines that stay on
		the box, an exporter beside it. Each box type declares its own; the play refuses a box with
		no log files."""
		return {}

	@failure.reports_failure(mark_broken=False)
	def provision_vector(self):
		"""The token is minted inside the job only, so it never sits in a Redis payload. Status is
		left alone: a box that cannot ship its logs still serves. Readiness is checked here too:
		queued after Setup, this is the first thing that looks."""
		self.check_vector_ready()
		region = frappe.get_doc("Region", self.region)
		token, expires_at = datum.mint_token(region.central_region, f"grove:{self.machine}")
		extravars = {
			"vector_metrics_url": region.metrics_url or "",
			"vector_logs_url": region.logs_url or "",
			"vector_token": token,
			"vector_ship_host_metrics": bool(self.ship_host_metrics),
			"vector_server": self.name,
			"vector_machine": self.machine,
			"vector_region": self.region,
			**self.vector_variables,
		}
		play_name, rc = self.run_playbook("vector.yml", project="Monitoring Agent", extravars=extravars)
		if rc != 0:
			frappe.throw(f"vector.yml failed on {self.name} (Ansible Play {play_name}).")
		self.db_set({"is_vector_setup": 1, "datum_token_expires_at": expires_at})
		return play_name, rc


class FleetHost(NamedHost):
	"""Everything a named fleet box does the same way past its name: admin URL and certificate."""

	@property
	def tls_variables(self):
		"""The zone and wildcard this box fronts itself with, off its Geography. Carries the key, so
		resolve it inside the job."""
		if not self.geography:
			return {"fleet_zone": "", "fleet_tls_cert": "", "fleet_tls_key": ""}
		return frappe.get_doc("Geography", self.geography).tls_variables

	def set_admin_url(self):
		"""Derived, never typed: it has to name ONE box, and the shared names deliberately name
		several at once. Once it is https on a name the fleet certificate covers, `requests` verifies
		it by default."""
		if self.hostname:
			self.admin_url = f"https://{self.hostname}/grove-admin"
		elif self.public_ip:
			self.admin_url = f"http://{self.public_ip}/grove-admin"

	@property
	def health_url(self):
		return (self.admin_url or "").removesuffix("/grove-admin") + "/healthz"

	def answer_at_hostname(self, **play_reference):
		"""The certificate for the new name onto the box, the Admin URL onto that name, then a GET
		that has to verify, asked again while the record and the certificate settle. Any status is
		an answer; a failed lookup or handshake is not. → the play."""
		play_name, rc = self.deploy_tls(**play_reference)
		if rc != 0:
			frappe.throw(f"deploy_tls.yml failed on {self.name} (Ansible Play {play_name}).")
		self.set_admin_url()
		frappe.db.set_value(self.doctype, self.name, "admin_url", self.admin_url)
		error = None
		for _ in range(30):
			try:
				requests.get(self.health_url, timeout=5)
				return play_name
			except requests.RequestException as e:
				error = e
				time.sleep(2)
		frappe.throw(f"{self.name} does not answer at {self.health_url}: {error}")

	@frappe.whitelist()
	def ping(self):
		"""Button: GET /healthz from the control plane. A 503 is still reachable; its body says why."""
		if not self.admin_url:
			frappe.throw(f"{self.doctype} {self.name} has no Admin URL yet — nothing to ping.")
		response = requests.get(self.health_url, timeout=5)
		milliseconds = round(response.elapsed.total_seconds() * 1000)
		frappe.msgprint(
			f"{self.health_url} answered {response.status_code} in {milliseconds} ms: "
			f"{escape_html(response.text.strip()[:200])}",
			indicator="green" if response.ok else "orange",
		)
		return response.status_code

	def validate_agent_version(self):
		"""Typed while Pending; after that only a deploy moves it, so it names what the box runs."""
		if self.is_new() or self.status == "Pending" or not self.has_value_changed("agent_version"):
			return
		frappe.throw(
			f"{self.name} is {self.status} — its Pathway Version is moved by a Pathway Update, not typed."
		)

	def check_agent_version(self):
		"""Before Provision, so a blank or mistyped version fails before the box is touched."""
		if not self.agent_version:
			frappe.throw(f"Set Pathway Version on {self.name} — it names the release Provision installs.")
		check_release_is_published(pathway_repo(), self.agent_version)

	def record_agent_version(self, rc, version):
		"""Which agent release this box actually took: a finished play is the only moment that knows
		the answer. Written with db.set_value, like the statuses around it, so recording a version
		never fires on_update and re-syncs the fleet."""
		if rc == 0:
			frappe.db.set_value(self.doctype, self.name, "agent_version", version)

	@frappe.whitelist()
	def deploy_tls(self, **play_reference):
		return self.run_playbook(
			"deploy_tls.yml",
			project="Gateway Server",
			extravars=self.tls_variables,
			**play_reference,
		)


class PathwayHost(FleetHost):
	"""A fleet box that runs pathway — a Gateway or an Ingress Server. Its maintenance is a
	config.json key, owned by its `is_in_maintenance`."""

	@property
	def vector_variables(self):
		"""pathway's access, error and payload logs. Route53 probes /healthz from 16 checkers, 30
		lines a minute, nine in ten of access.log, so those lines stay on the box."""
		return {
			"vector_log_files": ["/var/log/pathway/*.log"],
			"vector_unshipped_lines": [{"source": "access.log", "key": "path", "values": ["/healthz"]}],
		}

	@property
	def config_variables(self):
		"""What config.json renders. Every play that writes the file passes the maintenance and
		cache isolation flags both, so a deploy never flips either."""
		return {
			**frappe.get_single("Grove Settings").gateway_variables,
			"gateway_maintenance": bool(self.is_in_maintenance),
			# A Gateway Server field; an ingress runs no transform and has none.
			"isolate_caches": bool(self.get("isolate_caches")),
		}

	@frappe.whitelist()
	def setup(self):
		"""Button: provision, once the Pathway Version it installs is known to be published."""
		self.check_agent_version()
		super().setup()

	@frappe.whitelist()
	def deploy_agent(self):
		"""Button: the release the box runs and both halves of its configuration, shipped again."""
		frappe.enqueue_doc(self.doctype, self.name, "_deploy_agent", queue="long", timeout=1200)
		frappe.msgprint(
			f"Deploying agent {self.agent_version} to {self.name} — watch its Ansible Plays.",
			alert=True,
		)

	@frappe.whitelist()
	def migrate_to_vector(self):
		"""Button: move a box set up before Vector onto it — vector.yml, then retire the node_exporter
		and scrape htpasswd its old play installed. A box set up since has neither."""
		if self.status != "Active":
			frappe.throw(f"{self.name} is {self.status} — set it up before migrating to Vector.")
		self.check_vector_ready()
		frappe.enqueue_doc(self.doctype, self.name, "migrate_vector", queue="long", timeout=1800)
		frappe.msgprint(f"Migrating {self.name} to Vector — watch its Ansible Plays.", alert=True)

	@failure.reports_failure(mark_broken=False)
	def migrate_vector(self):
		"""Job: Vector first, so the box is never unwatched; the exporter goes only once it has landed."""
		self.provision_vector()
		play_name, rc = self.run_playbook("retire_exporter.yml", project="Gateway Server")
		if rc != 0:
			frappe.throw(f"retire_exporter.yml failed on {self.name} (Ansible Play {play_name}).")
		return play_name, rc

	@frappe.whitelist()
	def set_maintenance(self, on: int, pause_projection: int | None = None):
		"""Button: refuse new requests while running ones finish, or serve again. The box is asked
		first — a pathway that predates the key refuses the whole file, even at its next start.
		`pause_projection`, when given, sets Grove Settings' Pause Projection with it."""
		self.get_in_flight()
		self.db_set("is_in_maintenance", on)
		if pause_projection is not None:
			frappe.db.set_single_value("Grove Settings", "pause_projection", int(pause_projection))
		frappe.enqueue_doc(self.doctype, self.name, "apply_config", queue="short", timeout=600)
		frappe.msgprint(f"{'Starting' if on else 'Ending'} maintenance on {self.name}.", alert=True)

	@failure.reports_failure(mark_broken=False)
	def apply_config(self, reference_doctype=None, reference_docname=None):
		"""Write config.json and SIGUSR1, then read the box back: a rejected reload keeps the old
		config and says so only in the journal. A read that does not connect is asked again — one
		dropped SYN must not fail the change the play already made."""
		play_name, rc = self.run_playbook(
			"config.yml",
			extravars=self.config_variables,
			reference_doctype=reference_doctype,
			reference_docname=reference_docname,
		)
		if rc != 0:
			frappe.throw(f"config.yml failed on {self.name} (Ansible Play {play_name}).")
		want, answered = bool(self.is_in_maintenance), None
		for _ in range(10):
			try:
				answered = self.get_in_flight()["maintenance"]
			except requests.RequestException:
				answered = None
			if answered == want:
				return play_name, rc
			time.sleep(1)
		if answered is None:
			frappe.throw(f"{self.name} did not answer after config.yml (Ansible Play {play_name}).")
		frappe.throw(
			f"{self.name} kept maintenance={not want}: pathway rejected config.json, see its journal."
		)

	@property
	def memory_variables(self):
		"""What the pathway_memory role reads. 0 is automatic: the box's RAM less the reserve."""
		return {"pathway_memory_limit_mb": self.memory_limit_mb or 0}

	@frappe.whitelist()
	def set_memory_limit(self, limit_mb: int):
		"""Button: cap pathway at `limit_mb` — 0 is automatic. The cap lands on the running process;
		the Go runtime's own limit, 90% of it, is read at pathway's next restart."""
		if limit_mb < 0:
			frappe.throw("Memory Limit cannot be negative. 0 is automatic.")
		frappe.enqueue_doc(
			self.doctype, self.name, "apply_memory_limit", queue="long", timeout=600, limit_mb=limit_mb
		)
		frappe.msgprint(f"Updating the memory limit on {self.name} — watch its Ansible Plays.", alert=True)

	@failure.reports_failure(mark_broken=False)
	def apply_memory_limit(self, limit_mb: int):
		"""Write the drop-in. The doc records the limit only once the box holds it."""
		self.memory_limit_mb = limit_mb
		play_name, rc = self.run_playbook(
			"memory.yml", project="Gateway Server", extravars=self.memory_variables
		)
		if rc != 0:
			frappe.throw(f"memory.yml failed on {self.name} (Ansible Play {play_name}).")
		self.db_set("memory_limit_mb", limit_mb)
		return play_name, rc

	def get_in_flight(self) -> dict:
		"""The box's own answer: {"maintenance": bool, "in_flight": requests still running}."""
		return Target.of(self).get("in-flight")
