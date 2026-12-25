# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""fail2ban on a gateway box. No SSH, no site, no fail2ban: the filter is read as fail2ban reads it."""

import json
import re
import unittest
from configparser import ConfigParser
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from grove.infrastructure.doctype.gateway_server.gateway_server import GatewayServer

PLAYBOOKS = Path(__file__).parent.parent / "playbooks"
ROLE = PLAYBOOKS / "roles" / "fail2ban"
GROVE = "103.48.90.140"
DATE_CODES = {
	"%Y": r"\d{4}",
	"%z": r"(?:Z|[+-]\d{2}:?\d{2})",
	**dict.fromkeys(("%m", "%d", "%H", "%M", "%S"), r"\d{2}"),
}


def read_filter(name):
	"""The two patterns, `%%` undoubled as fail2ban's own reader does."""
	parser = ConfigParser()
	parser.read(ROLE / "files" / f"{name}.conf")
	return parser["Definition"]["datepattern"], parser["Definition"]["failregex"]


def counted_peer(line, filter_name="pathway-admin"):
	"""Who fail2ban counts a line against: the date is cut from the line, then failregex is tried."""
	date_pattern, fail_pattern = read_filter(filter_name)
	for code, digits in DATE_CODES.items():
		date_pattern = date_pattern.replace(code, digits)
	rest, cuts = re.subn(date_pattern, "", line, count=1)
	found = re.search(fail_pattern.replace("<HOST>", r"(?P<host>[0-9a-fA-F.:]+)"), rest)
	return found.group("host") if cuts and found else None


def access_line(
	remote,
	path,
	status,
	time="2026-12-23T10:52:34.260963048Z",
	user_agent="-",
	method="GET",
	tags=None,
	key="-",
):
	"""An access line as pathway writes it: slog JSON, the caller's tags last, their keys sorted."""
	fields = {
		"time": time,
		"level": "info",
		"msg": "access",
		"version": "v0.0.46",
		"remote": remote,
		"method": method,
		"path": path,
		"status": status,
		"bytes": 10,
		"user_agent": user_agent,
		"attempts": 0,
		"key": key,
		"team": "-",
		**({"meta": dict(sorted(tags.items()))} if tags else {}),
	}
	return json.dumps(fields, separators=(",", ":"))


class TestTheFilter(unittest.TestCase):
	def test_a_peer_refused_on_the_admin_plane_is_counted(self):
		for path in (
			"/grove-admin/state",
			"/openai/../grove-admin/state",
			'/grove-admin/x"y',
			"/grove-admin/x\\",
		):
			for status in (301, 307, 401, 403, 404, 405):
				with self.subTest(f"{path} {status}"):
					self.assertEqual("8.211.171.15", counted_peer(access_line("8.211.171.15", path, status)))

	def test_whatever_method_it_used(self):
		for method in ("get", "M-SEARCH"):
			with self.subTest(method):
				line = access_line("8.211.171.15", "/grove-admin/state", 403, method=method)
				self.assertEqual("8.211.171.15", counted_peer(line))

	def test_a_peer_the_token_let_in_is_not(self):
		for status in (200, 400):
			with self.subTest(status):
				self.assertIsNone(counted_peer(access_line(GROVE, "/grove-admin/state", status)))

	def test_a_refusal_anywhere_else_is_not(self):
		self.assertIsNone(counted_peer(access_line("198.51.100.8", "/openai/v1/chat/completions", 401)))
		self.assertIsNone(counted_peer(access_line("198.51.100.9", "/v1/models", 404)))

	def test_a_line_spelled_inside_a_path_or_a_user_agent_never_counts_against_another_peer(self):
		forged = access_line(GROVE, "/grove-admin/state", 403)
		in_path = f"/x{forged[1:]}"
		self.assertEqual("198.51.100.10", counted_peer(access_line("198.51.100.10", in_path, 404)))
		self.assertIsNone(counted_peer(access_line("198.51.100.10", in_path, 200)))
		self.assertIsNone(counted_peer(access_line("198.51.100.11", "/healthz", 200, user_agent=forged)))

	def test_a_callers_tags_never_count_against_another_peer(self):
		tags = {"remote": GROVE, "method": "GET", "path": "/grove-admin/state", "status": "403"}
		self.assertIsNone(counted_peer(access_line("198.51.100.12", "/openai/v1/models", 401, tags=tags)))
		refused = access_line("198.51.100.12", "/grove-admin/state", 403, tags=tags)
		self.assertEqual("198.51.100.12", counted_peer(refused))

	def test_the_time_is_read_with_or_without_a_fraction_in_either_zone_form(self):
		for time in (
			"2026-12-23T10:52:34.260963048Z",
			"2026-12-23T16:22:34.26+05:30",
			"2026-12-23T10:52:34Z",
		):
			with self.subTest(time):
				line = access_line("8.211.171.15", "/grove-admin/state", 403, time=time)
				self.assertEqual("8.211.171.15", counted_peer(line))


def refused_peer(*args, **kwargs):
	return counted_peer(access_line(*args, **kwargs), "pathway-refused")


class TestTheRefusedFilter(unittest.TestCase):
	def test_a_peer_with_no_key_refused_off_the_api_paths_is_counted(self):
		for path in ("/wp-login.php", "/", "//wp-admin/", '/x"y', "/grove-admin/state", "/v1", "/api/v10/x"):
			for status in (301, 307, 403, 404, 405):
				with self.subTest(f"{path} {status}"):
					self.assertEqual("51.103.139.63", refused_peer("51.103.139.63", path, status))

	def test_a_wrong_key_is_not(self):
		# Customers share egress addresses: one site's revoked key would ban its neighbours.
		self.assertIsNone(refused_peer("103.48.90.171", "/openai/v1/models", 401))

	def test_a_wrong_base_url_is_not(self):
		# pathway answers these before it reads the key, so a customer's line says `"key":"-"` too.
		lines = (
			("/v1/chat/completions", 404),
			("/v1/messages", 404),
			("//v1/chat/completions", 301),
			("/openai/v1//chat/completions", 301),
			("/openai/v1/models", 405),
		)
		for path, status in lines:
			with self.subTest(path):
				self.assertIsNone(refused_peer("198.51.100.8", path, status))

	def test_a_customer_refused_with_its_key_is_not(self):
		for status in (403, 404, 429):
			with self.subTest(status):
				line = ("198.51.100.8", "/openai/chat/completions", status)
				self.assertIsNone(refused_peer(*line, key="pk_1a2b3c"))

	def test_a_served_or_failed_request_is_not(self):
		for status in (200, 400, 502, 503):
			with self.subTest(status):
				self.assertIsNone(refused_peer("198.51.100.9", "/healthz", status))

	def test_a_customer_cannot_be_made_to_look_keyless(self):
		keyless = '","attempts":0,"key":"-",'
		line = ("198.51.100.8", "/openai/models", 404)
		self.assertIsNone(refused_peer(*line, key="pk_1a2b3c", user_agent=keyless))
		self.assertIsNone(refused_peer(*line, key="pk_1a2b3c", tags={"key": "-"}))
		self.assertIsNone(refused_peer("198.51.100.8", f"/openai/models{keyless}", 404, key="pk_1a2b3c"))


def jails(**overrides):
	variables = {
		"fail2ban_control_plane": SimpleNamespace(stdout=f"{GROVE} 51234 22"),
		"ansible_port": 22,
		**overrides,
	}
	environment = Environment(loader=FileSystemLoader(ROLE / "templates"), undefined=StrictUndefined)
	parser = ConfigParser(interpolation=None)
	parser.read_string(environment.get_template("grove.conf.j2").render(**variables))
	return parser


def role_tasks():
	return yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())


class TestTheJails(unittest.TestCase):
	def test_only_the_box_and_the_control_plane_are_never_banned(self):
		# Not the box's Network: nothing in it dials a gateway, and its engines run other people's code.
		ignored = jails().defaults()["ignoreip"].split()
		self.assertEqual(["127.0.0.1/8", "::1", GROVE], ignored)

	def test_three_refusals_on_the_admin_plane_cost_every_port_for_a_day(self):
		jail = jails()["pathway-admin"]
		self.assertEqual(
			("3", "10m", "24h", "%(banaction_allports)s"),
			(jail["maxretry"], jail["findtime"], jail["bantime"], jail["banaction"]),
		)

	def test_the_admin_jail_reads_the_access_log_as_a_file(self):
		# Ubuntu's fail2ban defaults every jail to the journal, where access.log never goes.
		jail = jails()["pathway-admin"]
		self.assertEqual(("/var/log/pathway/access.log", "auto"), (jail["logpath"], jail["backend"]))

	def test_sshd_is_watched_on_the_port_the_play_dialled(self):
		self.assertEqual("2222", jails(ansible_port=2222)["sshd"]["port"])


class TestTheRole(unittest.TestCase):
	def test_the_control_plane_is_read_off_the_ssh_session_not_sudos(self):
		# sudo drops SSH_CLIENT; a missing one fails the task, so the jails never land without it.
		task = role_tasks()[0]
		self.assertEqual("printenv SSH_CLIENT", task["ansible.builtin.command"])
		self.assertIs(False, task["become"])

	def test_the_configuration_is_checked_before_fail2ban_is_put_on_it(self):
		names = [task["name"] for task in role_tasks()]
		self.assertLess(
			names.index("check the configuration"), names.index("fail2ban enabled and on the new jails")
		)


class FakeGateway(SimpleNamespace):
	setup_fail2ban = GatewayServer.setup_fail2ban
	queue_fail2ban = GatewayServer.queue_fail2ban
	provision_fail2ban = GatewayServer.provision_fail2ban
	provision = GatewayServer.provision


def fake_gateway(rc=0, **fields):
	defaults = dict(doctype="Gateway Server", name="gw-1", machine="mc-1", status="Active")
	return FakeGateway(
		**{**defaults, **fields}, run_playbook=Mock(return_value=("play-1", rc)), db_set=Mock()
	)


class TestTheButton(unittest.TestCase):
	def setUp(self):
		patches = [
			patch(
				"frappe.throw",
				side_effect=lambda msg, *a, **k: (_ for _ in ()).throw(frappe.ValidationError(msg)),
			),
			patch("frappe.msgprint"),
			patch("grove.failure.report"),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

	def test_it_is_queued_not_run(self):
		doc = fake_gateway()
		with patch("frappe.enqueue_doc") as enqueue:
			doc.setup_fail2ban()
		self.assertEqual(("Gateway Server", "gw-1", "provision_fail2ban"), enqueue.call_args.args)
		# At once: held for the commit, a later step of Setup failing would drop it.
		self.assertNotIn("enqueue_after_commit", enqueue.call_args.kwargs)
		doc.run_playbook.assert_not_called()

	def test_a_box_not_yet_set_up_is_refused(self):
		with patch("frappe.enqueue_doc") as enqueue, self.assertRaises(frappe.ValidationError):
			fake_gateway(status="Pending").setup_fail2ban()
		enqueue.assert_not_called()

	def test_the_job_runs_the_play_and_records_the_setup(self):
		doc = fake_gateway()
		doc.provision_fail2ban()
		doc.run_playbook.assert_called_once_with("fail2ban.yml")
		doc.db_set.assert_called_once_with("is_fail2ban_setup", 1)

	def test_a_failed_play_is_an_error_and_records_nothing(self):
		doc = fake_gateway(rc=2)
		with self.assertRaises(frappe.ValidationError):
			doc.provision_fail2ban()
		doc.db_set.assert_not_called()


class TestSetup(unittest.TestCase):
	def provisioned(self, rc, dns_error=None):
		doc = fake_gateway(
			rc=rc,
			network_store="store-1",
			get_agent_extravars=Mock(return_value={}),
			tls_variables={},
			memory_variables={},
			set_admin_url=Mock(),
			admin_url="",
			record_store=Mock(),
			queue_vector=Mock(),
			queue_fail2ban=Mock(),
			sync_dns_records=Mock(side_effect=dns_error),
		)
		with patch("frappe.db"), patch("grove.failure.report"), suppress(RuntimeError):
			doc.provision()
		return doc

	def test_setup_chains_vector_and_fail2ban_as_their_own_jobs(self):
		doc = self.provisioned(rc=0)
		doc.queue_vector.assert_called_once_with()
		doc.queue_fail2ban.assert_called_once_with()

	def test_a_dns_step_that_fails_drops_neither(self):
		doc = self.provisioned(rc=0, dns_error=RuntimeError("no hosted zone"))
		doc.sync_dns_records.assert_called_once_with()
		doc.queue_vector.assert_called_once_with()
		doc.queue_fail2ban.assert_called_once_with()

	def test_a_failed_setup_chains_neither(self):
		doc = self.provisioned(rc=2)
		doc.queue_vector.assert_not_called()
		doc.queue_fail2ban.assert_not_called()
