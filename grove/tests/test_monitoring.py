# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""What a Monitoring Agent is told to scrape. Pure: the http_sd payload and the scrape config,
no site and no box.

The join that makes any of it useful is `engine` == the deployment's engine_url, VERBATIM. A
reformatted value still produces series, so nothing fails loudly — the metrics simply stop matching
the routes they describe.
"""

import json
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import parse_qs, quote, urlparse

import bcrypt
import frappe
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from grove import monitoring
from grove.grove.doctype.grove_settings.grove_settings import SD_TOKEN_PATTERN
from grove.infrastructure.doctype.inference_server.inference_server import InferenceServer
from grove.infrastructure.doctype.monitoring_agent.monitoring_agent import MonitoringAgent
from grove.monitoring import (
	BOX_HTTPS_PORT,
	DCGM_EXPORTER_PORT,
	GPU_METRICS_PATH,
	NODE_EXPORTER_PORT,
	NODE_METRICS_PATH,
	VMAGENT_PORT,
	build_host_targets,
	engine_entry,
)

PLAYBOOKS = Path(__file__).parent.parent / "playbooks"
AGENT = PLAYBOOKS / "monitoring_agent"
INFERENCE = PLAYBOOKS / "inference_server"
SHARED_ROLES = PLAYBOOKS / "roles"


def role_dir(name):
	"""The places Ansible itself looks. engine_proxy is inference-only, so it is not shared — but
	what it publishes is half of what the agent is told to scrape."""
	for candidate in (SHARED_ROLES / name, AGENT / "roles" / name, INFERENCE / "roles" / name):
		if candidate.is_dir():
			return candidate
	raise AssertionError(f"no role named {name}")


VMAGENT_ROLE = role_dir("vmagent")

TEMPLATES = Environment(
	loader=FileSystemLoader(VMAGENT_ROLE / "templates"),
	trim_blocks=True,
	keep_trailing_newline=True,
)


def box(
	name,
	ip="10.0.0.5",
	machine="MACHINE-1",
	region="ap-south-1",
	has_gpu=False,
	private_ip="",
	network="",
):
	return {
		"name": name,
		"ip": ip,
		"machine": machine,
		"region": region,
		"has_gpu": has_gpu,
		"private_ip": private_ip,
		"network": network,
	}


class TestHostTargets(unittest.TestCase):
	def test_every_box_exports_node_metrics(self):
		[entry] = build_host_targets([box("PROXY-1")])
		self.assertEqual(entry["targets"], ["10.0.0.5:443"])
		self.assertEqual(entry["labels"]["__metrics_path__"], NODE_METRICS_PATH)
		self.assertEqual(entry["labels"]["machine"], "MACHINE-1")
		self.assertEqual(entry["labels"]["region"], "ap-south-1")
		self.assertEqual(entry["labels"]["server"], "PROXY-1")

	def test_a_box_is_scraped_through_its_tls_front_not_the_exporter_port(self):
		[entry] = build_host_targets([box("PROXY-1")])
		self.assertEqual(entry["labels"]["__scheme__"], "https")
		self.assertNotIn(str(NODE_EXPORTER_PORT), entry["targets"][0])

	def test_a_gpu_box_also_exports_dcgm(self):
		entries = build_host_targets([box("INF-1", has_gpu=True)])
		self.assertEqual([e["targets"][0] for e in entries], ["10.0.0.5:443", "10.0.0.5:443"])
		self.assertEqual(
			[e["labels"]["__metrics_path__"] for e in entries], [NODE_METRICS_PATH, GPU_METRICS_PATH]
		)

	def test_each_exporter_on_a_box_keeps_its_own_instance(self):
		entries = build_host_targets([box("INF-1", has_gpu=True)])
		self.assertEqual([e["labels"]["instance"] for e in entries], ["10.0.0.5:9100", "10.0.0.5:9400"])

	def test_a_box_without_gpus_has_no_dcgm_target(self):
		entries = build_host_targets([box("PROXY-1")])
		self.assertEqual(len(entries), 1)

	def test_a_box_with_no_address_is_skipped(self):
		self.assertEqual(build_host_targets([box("INF-1", ip="")]), [])


class TestBoxesAreScrapedPrivatelyWhereTheyCanBe(unittest.TestCase):
	"""A collector is local to its region, so a public-IP scrape leaves the VPC and comes back
	billed. The private address is used when it ROUTES, which is a question about the Network and
	not the region: two boxes in one region but different Networks have no route between them."""

	SAME = box("INF-1", private_ip="172.31.0.9", network="NET-mumbai")

	def test_a_box_in_the_agents_network_is_scraped_privately(self):
		[entry] = build_host_targets([self.SAME], "NET-mumbai")
		self.assertEqual(entry["targets"], ["172.31.0.9:443"])

	def test_a_box_in_another_network_is_scraped_publicly(self):
		[entry] = build_host_targets([self.SAME], "NET-singapore")
		self.assertEqual(entry["targets"], ["10.0.0.5:443"])

	def test_a_box_with_no_private_address_is_scraped_publicly(self):
		colo = box("INF-colo", network="NET-mumbai")
		[entry] = build_host_targets([colo], "NET-mumbai")
		self.assertEqual(entry["targets"], ["10.0.0.5:443"])

	def test_an_agent_in_no_network_scrapes_everything_publicly(self):
		[entry] = build_host_targets([self.SAME], "")
		self.assertEqual(entry["targets"], ["10.0.0.5:443"])

	def test_the_address_moves_but_the_series_does_not(self):
		public = build_host_targets([self.SAME], "")
		private = build_host_targets([self.SAME], "NET-mumbai")
		self.assertNotEqual(public[0]["targets"], private[0]["targets"])
		self.assertEqual(public[0]["labels"], private[0]["labels"])
		self.assertEqual(private[0]["labels"]["instance"], "10.0.0.5:9100")

	def test_both_exporters_on_a_box_move_together(self):
		entries = build_host_targets(
			[box("INF-1", has_gpu=True, private_ip="172.31.0.9", network="NET-mumbai")], "NET-mumbai"
		)
		self.assertEqual([e["targets"][0] for e in entries], ["172.31.0.9:443", "172.31.0.9:443"])
		self.assertEqual([e["labels"]["instance"] for e in entries], ["10.0.0.5:9100", "10.0.0.5:9400"])

	def test_an_engine_on_a_private_box_keeps_its_public_identity(self):
		entry = engine_entry("https://10.0.0.5/e/md-00007", {"deployment": "MD-00007"}, address="172.31.0.9")
		self.assertEqual(entry["targets"], ["172.31.0.9:443"])
		self.assertEqual(entry["labels"]["engine"], "https://10.0.0.5/e/md-00007")
		self.assertEqual(entry["labels"]["instance"], "https://10.0.0.5/e/md-00007")
		self.assertEqual(entry["labels"]["__metrics_path__"], "/e/md-00007/metrics")

	def test_a_pod_is_never_scraped_privately(self):
		entry = engine_entry("http://1.2.3.4:8081", {"deployment": "POD-1"})
		self.assertEqual(entry["targets"], ["1.2.3.4:8081"])


class TestWhichBoxesAreScraped(unittest.TestCase):
	"""Which servers become host targets at all. A terminated box was still being scraped, and a
	target that can only ever be down reads like a box that just died."""

	def filters_for(self, boxes):
		captured = {}

		def get_all(doctype, filters=None, **kwargs):
			captured[doctype] = filters
			return []

		with unittest.mock.patch.object(frappe, "get_all", side_effect=get_all):
			boxes("MA-1")
		return captured

	def test_a_terminated_inference_server_is_not_a_target(self):
		filters = self.filters_for(monitoring.inference_boxes)["Inference Server"]
		self.assertEqual(filters["status"], ("!=", "Terminated"))

	def test_a_broken_box_is_still_scraped(self):
		filters = self.filters_for(monitoring.inference_boxes)["Inference Server"]
		self.assertNotIn("Active", str(filters["status"]))

	def test_a_gateway_or_ingress_server_is_never_a_host_target(self):
		"""Those ship their host metrics with Vector; a vmagent target for one could only ever be down."""
		captured = {}

		def get_all(doctype, filters=None, **kwargs):
			captured[doctype] = filters
			return []

		with (
			unittest.mock.patch.object(frappe, "get_all", side_effect=get_all),
			unittest.mock.patch.object(frappe, "db", unittest.mock.Mock(**{"get_value.return_value": None})),
		):
			self.assertEqual(monitoring.host_targets("MA-1"), [])
		self.assertIn("Inference Server", captured)
		self.assertNotIn("Gateway Server", captured)
		self.assertNotIn("Ingress Server", captured)


class TestEngineTargets(unittest.TestCase):
	LABELS: ClassVar[dict] = {
		"model": "qwen3-35b",
		"deployment": "MD-00007",
		"server": "INF-blackwell",
		"machine": "MACHINE-1",
		"region": "ap-south-1",
	}

	def test_a_deployment_is_scraped_through_its_boxs_engine_proxy(self):
		entry = engine_entry("https://10.0.0.9/e/md-00007", self.LABELS)
		self.assertEqual(entry["targets"], ["10.0.0.9:443"])
		self.assertEqual(entry["labels"]["__metrics_path__"], "/e/md-00007/metrics")
		self.assertEqual(entry["labels"]["engine"], "https://10.0.0.9/e/md-00007")
		self.assertEqual(entry["labels"]["deployment"], "MD-00007")

	def test_a_pod_is_still_scraped_on_its_own_port(self):
		entry = engine_entry("http://10.0.0.9:8081", self.LABELS)
		self.assertEqual(entry["targets"], ["10.0.0.9:8081"])
		self.assertEqual(entry["labels"]["__metrics_path__"], "/metrics")
		self.assertEqual(entry["labels"]["engine"], "http://10.0.0.9:8081")

	def test_every_engine_on_a_box_keeps_its_own_instance(self):
		first = engine_entry("https://10.0.0.9/e/md-00007", self.LABELS)
		second = engine_entry("https://10.0.0.9/e/md-00008", self.LABELS)
		self.assertEqual(first["targets"], second["targets"])
		self.assertNotEqual(first["labels"]["instance"], second["labels"]["instance"])

	def test_an_engine_without_a_url_is_not_a_target(self):
		self.assertIsNone(engine_entry("", self.LABELS))
		self.assertIsNone(engine_entry(None, self.LABELS))

	def test_the_scheme_travels_with_the_target(self):
		entry = engine_entry("https://pod.example.net/", {"model": "m", "deployment": "POD-1"})
		self.assertEqual(entry["targets"], ["pod.example.net:443"])
		self.assertEqual(entry["labels"]["__scheme__"], "https")
		# A trailing slash must not become //metrics: the path is concatenated.
		self.assertEqual(entry["labels"]["__metrics_path__"], "/metrics")

	def test_a_pod_carries_no_box_labels(self):
		entry = engine_entry("http://1.2.3.4:8080", {"model": "m", "deployment": "POD-1"})
		self.assertNotIn("machine", entry["labels"])
		self.assertNotIn("region", entry["labels"])

	def test_a_missing_label_is_empty_not_null(self):
		"""get_all hands back None for an unset Link, and vmagent rejects a non-string label."""
		entry = engine_entry("http://1.2.3.4:8080", {"model": None, "deployment": "POD-1"})
		self.assertEqual(entry["labels"]["model"], "")


class TestExporterPortsAgree(unittest.TestCase):
	"""The roles choose the ports and Grove hands the agent the same ones. Nothing at runtime
	notices a mismatch — the agent scrapes a closed port and reports the box down."""

	def role_default(self, role, key):
		return yaml.safe_load((role_dir(role) / "defaults/main.yml").read_text())[key]

	def test_the_gpu_exporter_is_scraped_where_it_listens(self):
		self.assertEqual(self.role_default("dcgm_exporter", "dcgm_exporter_port"), DCGM_EXPORTER_PORT)

	def test_the_node_exporter_is_scraped_where_it_listens(self):
		self.assertEqual(self.role_default("node_exporter", "node_exporter_port"), NODE_EXPORTER_PORT)

	def test_the_agent_is_scraped_where_it_listens(self):
		listen = self.role_default("vmagent", "vmagent_listen_address")
		self.assertEqual(int(listen.rsplit(":", 1)[1]), VMAGENT_PORT)

	def test_the_agent_box_installs_the_node_exporter_it_will_be_asked_to_scrape(self):
		play = yaml.safe_load((AGENT / "agent.yml").read_text())[0]
		self.assertIn("node_exporter", play["roles"])

	def test_the_exporters_are_republished_where_grove_says_they_are(self):
		self.assertEqual(
			self.role_default("engine_proxy", "engine_proxy_node_metrics_path"), NODE_METRICS_PATH
		)
		self.assertEqual(self.role_default("engine_proxy", "engine_proxy_gpu_metrics_path"), GPU_METRICS_PATH)

	def test_the_front_forwards_to_the_ports_the_exporters_listen_on(self):
		for key, port in (
			("engine_proxy_node_upstream", NODE_EXPORTER_PORT),
			("engine_proxy_gpu_upstream", DCGM_EXPORTER_PORT),
		):
			with self.subTest(key):
				self.assertEqual(self.role_default("engine_proxy", key), f"127.0.0.1:{port}")

	def test_the_front_listens_where_grove_addresses_the_box(self):
		self.assertEqual(self.role_default("engine_proxy", "engine_proxy_port"), BOX_HTTPS_PORT)

	def test_the_agent_authenticates_as_the_user_the_boxes_hash(self):
		self.assertEqual(
			self.role_default("grove_https", "scrape_username"),
			self.role_default("vmagent", "monitoring_scrape_username"),
		)


class TestServiceDiscoveryAuth(unittest.TestCase):
	"""`targets` is guest-whitelisted, so this token is the whole of what stands between the
	internet and the fleet's inventory.

	frappe.throw needs a bound site, so what is asserted is that the call does not RETURN: whatever
	it raises, it did not hand over the list."""

	def authenticate(self, supplied, configured, user="Guest", may_read=False):
		settings = unittest.mock.Mock()
		settings.get_password.return_value = configured
		session = unittest.mock.Mock()
		session.user = user
		with (
			unittest.mock.patch.object(frappe, "get_cached_doc", return_value=settings),
			unittest.mock.patch.object(frappe, "session", session),
			unittest.mock.patch.object(frappe, "has_permission", return_value=may_read),
		):
			monitoring.authenticate(supplied)

	def test_an_unknown_kind_is_refused_not_served_as_engine(self):
		with (
			unittest.mock.patch.object(monitoring, "authenticate"),
			unittest.mock.patch.object(monitoring, "engine_targets", return_value=[]) as engine,
			self.assertRaises(frappe.ValidationError),
		):
			monitoring.targets("agent", kind="hosts")
		engine.assert_not_called()

	def test_a_signed_in_reader_needs_no_token(self):
		self.authenticate("", None, user="Administrator", may_read=True)

	def test_a_signed_in_user_who_cannot_read_the_agent_still_needs_one(self):
		with self.assertRaises(Exception):
			self.authenticate("", "s3cr3t", user="someone@example.com", may_read=False)

	def test_the_matching_token_is_let_through(self):
		self.authenticate("s3cr3t", "s3cr3t")

	def test_a_wrong_token_is_refused(self):
		with self.assertRaises(Exception):
			self.authenticate("guess", "s3cr3t")

	def test_no_token_at_all_is_refused(self):
		with self.assertRaises(Exception):
			self.authenticate("", "s3cr3t")

	def test_the_accepted_token_charset_survives_a_url_unescaped(self):
		for token in ("0f3a-b21c_9d.e~4a7b", "A" * 16):
			with self.subTest(token):
				self.assertTrue(SD_TOKEN_PATTERN.match(token))
				self.assertEqual(quote(token, safe=""), token)
		for token in ("short", "has/slash/in/it!!", "has&ampersand&here", "has#hash#here123"):
			with self.subTest(token):
				self.assertIsNone(SD_TOKEN_PATTERN.match(token))

	def test_an_unset_token_refuses_everyone_rather_than_waving_them_through(self):
		for supplied in ("", "anything"):
			with self.subTest(supplied), self.assertRaises(Exception):
				self.authenticate(supplied, None)


class TestTheRotationButtonCarriesTheHash(unittest.TestCase):
	def test_update_scrape_auth_passes_the_hash_the_htpasswd_task_is_gated_on(self):
		"""grove_https writes the htpasswd only when the hash is passed; without it the button
		re-ran the play and rewrote nothing."""
		machine = SimpleNamespace(name="inf1", public_ip="203.0.113.7", gpus=[])
		settings = SimpleNamespace(scrape_auth_variables={"scrape_password_hash": "$2b$12$hash"})
		server = SimpleNamespace(machine="inf1", run_playbook=unittest.mock.Mock())
		with (
			unittest.mock.patch.object(frappe, "get_doc", return_value=machine),
			unittest.mock.patch.object(frappe, "get_single", return_value=settings),
		):
			InferenceServer.provision_exporters(server)
		extravars = server.run_playbook.call_args.kwargs["extravars"]
		self.assertEqual(extravars["scrape_password_hash"], "$2b$12$hash")
		tasks = yaml.safe_load((SHARED_ROLES / "grove_https/tasks/main.yml").read_text())
		[htpasswd] = [task for task in tasks if "htpasswd" in task["name"]]
		self.assertIn("scrape_password_hash", htpasswd["when"])


class TestScrapePasswordHash(unittest.TestCase):
	"""What each box's htpasswd file carries. Derived in the control plane so the password never
	reaches a box or an Ansible argv, which /proc and the Ansible Task doc both record."""

	def hash_for(self, password, stored=""):
		from grove.grove.doctype.grove_settings.grove_settings import GroveSettings

		settings = unittest.mock.Mock(spec=["get_password", "scrape_password_hash"])
		settings.get_password.return_value = password
		settings.scrape_password_hash = stored
		GroveSettings.set_scrape_password_hash(settings)
		return settings.scrape_password_hash

	def test_anything_reading_an_htpasswd_can_verify_what_grove_wrote(self):
		hashed = self.hash_for("sc4ape")
		self.assertTrue(bcrypt.checkpw(b"sc4ape", hashed.encode()))
		self.assertFalse(bcrypt.checkpw(b"guess", hashed.encode()))

	def test_the_hash_is_bcrypt_so_go_and_nginx_both_read_it(self):
		"""$2b$ is the prefix Go's bcrypt and nginx's crypt(3) both accept; $2y$ is not."""
		self.assertTrue(self.hash_for("sc4ape").startswith("$2b$"))

	def test_a_password_too_long_for_bcrypt_is_refused(self):
		with self.assertRaises(Exception):
			self.hash_for("x" * 73)

	def test_the_password_itself_is_never_in_it(self):
		self.assertNotIn("sc4ape", self.hash_for("sc4ape"))

	def test_an_unchanged_password_keeps_the_same_hash(self):
		first = self.hash_for("sc4ape")
		self.assertEqual(self.hash_for("sc4ape", stored=first), first)

	def test_a_changed_password_replaces_it(self):
		first = self.hash_for("sc4ape")
		self.assertNotEqual(self.hash_for("different", stored=first), first)

	def test_a_corrupt_hash_is_replaced_rather_than_raised_on(self):
		for stored in ("nonsense", "$5$rounds=535000$abc$def"):
			with self.subTest(stored):
				self.assertTrue(bcrypt.checkpw(b"sc4ape", self.hash_for("sc4ape", stored=stored).encode()))

	def test_clearing_the_password_clears_the_hash(self):
		self.assertEqual(self.hash_for("", stored=self.hash_for("sc4ape")), "")


class TestTheAgentPlayChecksBeforeItInstalls(unittest.TestCase):
	"""agent.yml installs node_exporter before vmagent. A requirement checked inside the vmagent
	role therefore fails with node_exporter already on the box — a half-built machine and a play
	log to read it out of. The checks belong ahead of every role."""

	PLAY = yaml.safe_load((AGENT / "agent.yml").read_text())[0]

	def test_every_setting_the_play_needs_is_asserted_before_any_role_runs(self):
		asserted = yaml.dump(self.PLAY["pre_tasks"])
		for variable in (
			"monitoring_remote_write_url",
			"monitoring_remote_write_token",
			"monitoring_sd_url",
			"monitoring_sd_token",
			"monitoring_agent",
			"monitoring_scrape_password",
		):
			with self.subTest(variable):
				self.assertIn(variable, asserted)

	def test_no_role_defers_a_check_until_after_something_is_installed(self):
		for role in self.PLAY["roles"]:
			for task_file in sorted((role_dir(role) / "tasks").glob("*.yml")):
				with self.subTest(f"{role}/{task_file.name}"):
					tasks = yaml.safe_load(task_file.read_text())
					self.assertNotIn("ansible.builtin.assert", {key for task in tasks for key in task})


class TestEveryTemplateVariableHasADefault(unittest.TestCase):
	"""A template variable no role defaults is an AnsibleUndefinedVariable at run time — on the
	box, mid-play, after the earlier tasks already changed it. Rendering each role's templates
	against its own defaults alone catches it here instead: the extra-vars Grove passes only ever
	override names `defaults/main.yml` already declares."""

	def test_each_role_defaults_every_variable_its_templates_use(self):
		roles = [*SHARED_ROLES.iterdir(), *(AGENT / "roles").iterdir(), INFERENCE / "roles/engine_proxy"]
		shared = {}
		for owner in ("grove_https", "openresty"):
			shared.update(yaml.safe_load((SHARED_ROLES / owner / "defaults/main.yml").read_text()) or {})
		# Not defaults but made by the play itself: a gathered fact, auditd's setuid scan, and the
		# address two roles read off the play's own session.
		shared.update(
			ansible_architecture="x86_64",
			auditd_privileged_binaries={"stdout_lines": []},
			fail2ban_control_plane={"stdout": "203.0.113.7 51234 22"},
			blocked_ips_control_plane={"stdout": "203.0.113.7 51234 22"},
		)
		for role in sorted(path.name for path in roles if (path / "templates").is_dir()):
			defaults_file = role_dir(role) / "defaults/main.yml"
			defaults = (yaml.safe_load(defaults_file.read_text()) or {}) if defaults_file.exists() else {}
			environment = Environment(
				loader=FileSystemLoader(role_dir(role) / "templates"), undefined=StrictUndefined
			)
			for template in environment.list_templates():
				with self.subTest(f"{role}/{template}"):
					environment.get_template(template).render(**{**shared, **defaults})


class TestScrapeConfig(unittest.TestCase):
	"""vmagent parses this file strictly, and it is the whole of what the agent knows."""

	BASE: ClassVar[dict] = {
		"monitoring_scrape_interval": "15s",
		"monitoring_engine_scrape_interval": "5s",
		"monitoring_sd_url": "https://grove.example/api/method/grove.monitoring.targets",
		"monitoring_sd_refresh_interval": "30s",
		"monitoring_agent": "MA-1",
		"monitoring_sd_token": "0f3a-b21c_9d.e~4a7b",
		"vmagent_config_dir": "/etc/vmagent",
		"monitoring_static_targets": False,
		"monitoring_scrape_username": "grove",
		"monitoring_scrape_password": "sc4ape",
	}

	def setUp(self):
		self.config = yaml.safe_load(TEMPLATES.get_template("scrape.yml.j2").render(**self.BASE))
		self.jobs = {job["job_name"]: job for job in self.config["scrape_configs"]}

	def test_every_target_is_reached_over_tls_it_cannot_verify(self):
		for job in self.jobs.values():
			self.assertTrue(job["tls_config"]["insecure_skip_verify"])

	def test_only_the_host_job_authenticates(self):
		self.assertEqual(self.jobs["grove-host"]["basic_auth"]["username"], "grove")
		self.assertNotIn("basic_auth", self.jobs["grove-engine"])

	def test_the_scrape_password_is_read_from_a_file_not_the_config(self):
		auth = self.jobs["grove-host"]["basic_auth"]
		self.assertEqual(auth["password_file"], "/etc/vmagent/scrape.password")
		self.assertNotIn("password", auth)
		self.assertNotIn(self.BASE["monitoring_scrape_password"], yaml.dump(self.config))

	def test_the_password_file_is_not_world_readable(self):
		tasks = yaml.safe_load((VMAGENT_ROLE / "tasks/config.yml").read_text())
		[write] = [
			task
			for task in tasks
			if task.get("ansible.builtin.copy", {}).get("dest", "").endswith("scrape.password")
		]
		self.assertEqual(write["ansible.builtin.copy"]["mode"], "0600")
		self.assertTrue(write["no_log"])

	def test_both_jobs_discover_from_grove_and_hold_no_targets(self):
		self.assertEqual(set(self.jobs), {"grove-host", "grove-engine"})
		for job in self.jobs.values():
			self.assertNotIn("static_configs", job)
			self.assertNotIn("file_sd_configs", job)
			self.assertIn("kind=", job["http_sd_configs"][0]["url"])

	def test_each_job_asks_for_its_own_agent(self):
		for job in self.jobs.values():
			self.assertIn("agent=MA-1", job["http_sd_configs"][0]["url"])

	def test_the_sd_blocks_hold_only_fields_vmagent_accepts(self):
		"""vmagent rejects a per-config refresh_interval: the interval is the -promscrape.httpSDCheckInterval flag."""
		for job in self.jobs.values():
			[sd] = job["http_sd_configs"]
			self.assertEqual(set(sd), {"url"})

	def test_the_refresh_interval_reaches_vmagent_as_a_flag(self):
		unit = TEMPLATES.get_template("vmagent.service.j2").render(
			**self.BASE,
			monitoring_extra_labels={},
			monitoring_remote_write_url="http://push.example/v1/write",
			vmagent_listen_address="127.0.0.1:8429",
			vmagent_buffer_path="/var/lib/vmagent",
			vmagent_max_disk_usage="4GiB",
		)
		self.assertIn(f"-promscrape.httpSDCheckInterval={self.BASE['monitoring_sd_refresh_interval']}", unit)

	def test_engines_are_scraped_on_the_tighter_interval(self):
		self.assertEqual(self.jobs["grove-engine"]["scrape_interval"], "5s")
		self.assertEqual(self.config["global"]["scrape_interval"], "15s")

	def test_the_token_travels_in_the_query_string(self):
		# Not an Authorization header: Frappe's validate_auth rejects one it cannot resolve to a
		# user before the endpoint runs, so a bare shared secret can only arrive this way.
		for job in self.jobs.values():
			self.assertIn(f"token={self.BASE['monitoring_sd_token']}", job["http_sd_configs"][0]["url"])
			self.assertNotIn("authorization", job["http_sd_configs"][0])

	def test_a_token_reaches_the_endpoint_byte_for_byte(self):
		"""Jinja's urlencode leaves '/' alone, so SD_TOKEN_PATTERN is what keeps the token URL-safe."""
		[url] = [job["http_sd_configs"][0]["url"] for job in [self.jobs["grove-host"]]]
		self.assertEqual(parse_qs(urlparse(url).query)["token"], [self.BASE["monitoring_sd_token"]])

	def test_the_file_holding_the_token_is_not_world_readable(self):
		tasks = yaml.safe_load((VMAGENT_ROLE / "tasks/targets.yml").read_text())
		[write] = [
			task for task in tasks if task.get("ansible.builtin.template", {}).get("src") == "scrape.yml.j2"
		]
		self.assertEqual(write["ansible.builtin.template"]["mode"], "0600")


class TestPushedTargets(unittest.TestCase):
	"""The file_sd half: Grove writes the lists instead of serving them, for a box that cannot
	reach Grove at all. Same entries either way — only how they arrive changes."""

	BASE: ClassVar[dict] = {**TestScrapeConfig.BASE, "monitoring_static_targets": True}

	def setUp(self):
		self.config = yaml.safe_load(TEMPLATES.get_template("scrape.yml.j2").render(**self.BASE))
		self.jobs = {job["job_name"]: job for job in self.config["scrape_configs"]}

	def test_both_jobs_read_files_and_never_ask_grove(self):
		self.assertEqual(set(self.jobs), {"grove-host", "grove-engine"})
		for job in self.jobs.values():
			self.assertNotIn("http_sd_configs", job)
			[sd] = job["file_sd_configs"]
			self.assertEqual(set(sd), {"files"})

	def test_each_job_reads_its_own_kind(self):
		self.assertEqual(
			self.jobs["grove-host"]["file_sd_configs"][0]["files"], ["/etc/vmagent/targets_host.json"]
		)
		self.assertEqual(
			self.jobs["grove-engine"]["file_sd_configs"][0]["files"], ["/etc/vmagent/targets_engine.json"]
		)

	def test_the_sd_token_never_reaches_a_box_that_cannot_use_it(self):
		self.assertNotIn(self.BASE["monitoring_sd_token"], yaml.dump(self.config))

	def test_the_intervals_are_the_same_either_way(self):
		self.assertEqual(self.jobs["grove-engine"]["scrape_interval"], "5s")
		self.assertEqual(self.config["global"]["scrape_interval"], "15s")

	def test_the_lists_are_written_before_the_config_that_reads_them(self):
		tasks = yaml.safe_load((VMAGENT_ROLE / "tasks/targets.yml").read_text())
		names = [task["name"] for task in tasks]
		self.assertLess(names.index("Write the pushed target lists"), names.index("Write the scrape config"))

	def test_the_lists_are_only_written_when_grove_is_pushing_them(self):
		[write] = [
			task
			for task in yaml.safe_load((VMAGENT_ROLE / "tasks/targets.yml").read_text())
			if task["name"] == "Write the pushed target lists"
		]
		self.assertIn("monitoring_static_targets", write["when"])

	def test_pushing_is_a_dev_site_fallback_and_nothing_else(self):
		from grove.infrastructure.doctype.monitoring_agent.monitoring_agent import is_pushing_targets

		with unittest.mock.patch.object(frappe, "conf", {"developer_mode": 1}):
			self.assertTrue(is_pushing_targets())
		for off in ({"developer_mode": 0}, {}):
			with unittest.mock.patch.object(frappe, "conf", off):
				self.assertFalse(is_pushing_targets())

	def test_a_pushed_list_is_the_same_payload_http_sd_would_have_served(self):
		entries = build_host_targets([box("INF-1", has_gpu=True)])
		written = json.loads(json.dumps(entries))
		self.assertEqual(written, entries)
		for entry in written:
			self.assertEqual(set(entry), {"targets", "labels"})


class TestTheAgentsOwnTuningReachesItsBox(unittest.TestCase):
	"""What the doc passes to Ansible, rendered the way Ansible resolves it — role defaults
	underneath, extra-vars on top. Push Targets re-renders scrape.yml, which carries the intervals as
	well as the target lists: handed the three target variables alone, every interval falls back to
	defaults/main.yml and the doc's value is silently written over on a box already running it."""

	VMAGENT_DEFAULTS = yaml.safe_load((VMAGENT_ROLE / "defaults/main.yml").read_text())

	def agent(self, **fields):
		"""A Monitoring Agent as ansible_variables reads one. The property is called unbound so
		this stays pure — it touches nothing but these attributes."""
		return SimpleNamespace(
			**{
				"name": "MA-1",
				"region_metrics_url": "https://ingest.example/api/v1/write",
				"get_password": lambda *args, **kwargs: "push-token",
				"target_variables": {
					"monitoring_static_targets": True,
					"monitoring_host_targets": [],
					"monitoring_engine_targets": [],
				},
				"scrape_interval": None,
				"engine_scrape_interval": None,
				"flush_interval": None,
				"max_disk_usage": None,
				**fields,
			}
		)

	def variables(self, **fields):
		settings = SimpleNamespace(
			monitoring_variables={
				"monitoring_extra_labels": {},
				"monitoring_sd_url": "https://grove.example/api/method/grove.monitoring.targets",
				"monitoring_sd_token": "tok",
				"monitoring_scrape_password": "sc4ape",
			}
		)
		with unittest.mock.patch.object(frappe, "get_single", return_value=settings):
			return MonitoringAgent.ansible_variables.fget(self.agent(**fields))

	def scrape_config(self, **fields):
		"""scrape.yml as the box receives it: the role's defaults, with the doc's extra-vars over
		them — the precedence Ansible applies, and the whole question here."""
		rendered = TEMPLATES.get_template("scrape.yml.j2").render(
			**{**self.VMAGENT_DEFAULTS, **self.variables(**fields)}
		)
		return yaml.safe_load(rendered)

	def test_the_docs_interval_beats_the_role_default(self):
		config = self.scrape_config(engine_scrape_interval="7s", scrape_interval="20s")
		[engine] = [j for j in config["scrape_configs"] if j["job_name"] == "grove-engine"]
		self.assertEqual(engine["scrape_interval"], "7s")
		self.assertEqual(config["global"]["scrape_interval"], "20s")

	def test_push_targets_carries_the_same_tuning_as_an_install(self):
		played = {}

		def run_playbook(playbook, extravars=None, **kwargs):
			played.update(playbook=playbook, extravars=extravars)
			return ("PLAY-1", 0)

		agent = self.agent(engine_scrape_interval="7s")
		agent.run_playbook = run_playbook
		agent.ansible_variables = self.variables(engine_scrape_interval="7s")
		MonitoringAgent.write_targets(agent)

		self.assertEqual(played["playbook"], "push_targets.yml")
		self.assertEqual(played["extravars"]["monitoring_engine_scrape_interval"], "7s")
		self.assertIn("monitoring_host_targets", played["extravars"])

	def test_a_blank_field_leaves_the_role_default_standing(self):
		config = self.scrape_config()
		[engine] = [j for j in config["scrape_configs"] if j["job_name"] == "grove-engine"]
		self.assertEqual(
			engine["scrape_interval"], self.VMAGENT_DEFAULTS["monitoring_engine_scrape_interval"]
		)

	def test_a_blank_field_is_never_passed_as_an_empty_extra_var(self):
		variables = self.variables()
		for key in (
			"monitoring_scrape_interval",
			"monitoring_engine_scrape_interval",
			"vmagent_flush_interval",
			"vmagent_max_disk_usage",
		):
			with self.subTest(key):
				self.assertNotIn(key, variables)
				self.assertIn(key, self.VMAGENT_DEFAULTS)

	def test_the_unit_takes_the_docs_buffer_settings(self):
		unit = TEMPLATES.get_template("vmagent.service.j2").render(
			**{**self.VMAGENT_DEFAULTS, **self.variables(flush_interval="2s", max_disk_usage="8GiB")}
		)
		self.assertIn("-remoteWrite.flushInterval=2s", unit)
		self.assertIn("-remoteWrite.maxDiskUsagePerURL=8GiB", unit)


if __name__ == "__main__":
	unittest.main()
