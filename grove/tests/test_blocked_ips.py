# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""The Blocked IP list on a box, and what puts it there. No SSH, no site, no nft: the firewall file
is read as text."""

import unittest
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from grove.infrastructure.doctype.gateway_server.gateway_server import GatewayServer
from grove.infrastructure.doctype.geography.geography import Geography
from grove.infrastructure.doctype.ingress_server.ingress_server import IngressServer
from grove.infrastructure.fleet import PathwayHost

PLAYBOOKS = Path(__file__).parent.parent / "playbooks"
ROLE = PLAYBOOKS / "roles" / "blocked_ips"
GROVE = "103.48.90.140"
LIST = {"blocked_ipv4": ["198.51.100.0/24", "203.0.113.7/32"], "blocked_ipv6": ["2001:db8::/32"]}


def firewall(control_plane=GROVE, **variables):
	"""The file as Ansible renders it: the role's own defaults under whatever the play passes."""
	defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
	environment = Environment(
		loader=FileSystemLoader(ROLE / "templates"), undefined=StrictUndefined, trim_blocks=True
	)
	session = SimpleNamespace(stdout=f"{control_plane} 51234 22")
	template = environment.get_template("blocked_ips.nft.j2")
	return template.render(**{**defaults, "blocked_ips_control_plane": session, **variables})


def role_tasks():
	return yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())


def refuse(message, *args, **kwargs):
	raise frappe.ValidationError(message)


class TestTheFirewallFile(unittest.TestCase):
	def test_every_listed_source_is_dropped_whatever_the_port(self):
		text = firewall(**LIST)
		self.assertIn("elements = { 198.51.100.0/24, 203.0.113.7/32 }", text)
		self.assertIn("elements = { 2001:db8::/32 }", text)
		self.assertIn("ip saddr @v4 counter drop", text)
		self.assertIn("ip6 saddr @v6 counter drop", text)

	def test_both_sets_hold_ranges_and_merge_the_ones_that_overlap(self):
		text = firewall(**LIST)
		self.assertEqual((2, 2), (text.count("flags interval"), text.count("auto-merge")))

	def test_an_empty_list_is_a_table_that_drops_nobody(self):
		# nft refuses `elements = { }`, and a box set up before any entry exists must still load.
		self.assertNotIn("elements", firewall())

	def test_the_control_plane_is_let_through_ahead_of_the_list(self):
		rules = [line.strip() for line in firewall(**LIST).splitlines()]
		self.assertLess(rules.index(f"ip saddr {GROVE} accept"), rules.index("ip saddr @v4 counter drop"))
		self.assertIn("ip6 saddr 2001:db8::55 accept", firewall(control_plane="2001:db8::55"))

	def test_loading_it_replaces_the_table_whole(self):
		# Declared so the delete never fails on a first run, deleted, then laid again: one transaction.
		lines = [
			line for line in firewall(**LIST).splitlines() if "grove_blocked_ips" in line and "#" not in line
		]
		self.assertEqual(
			[
				"table inet grove_blocked_ips",
				"delete table inet grove_blocked_ips",
				"table inet grove_blocked_ips {",
			],
			lines,
		)


class TestTheRole(unittest.TestCase):
	def test_the_control_plane_is_read_off_the_ssh_session_not_sudos(self):
		task = role_tasks()[0]
		self.assertEqual("printenv SSH_CLIENT", task["ansible.builtin.command"])
		self.assertIs(False, task["become"])

	def test_a_file_nft_would_refuse_never_replaces_the_last_one(self):
		template = next(
			task["ansible.builtin.template"] for task in role_tasks() if "ansible.builtin.template" in task
		)
		self.assertEqual("/usr/sbin/nft -c -f %s", template["validate"])

	def test_the_unit_loads_the_file_the_play_lays_now_and_at_boot(self):
		tasks = role_tasks()
		template = next(
			task["ansible.builtin.template"] for task in tasks if "ansible.builtin.template" in task
		)
		unit = (ROLE / "files" / "grove-blocked-ips.service").read_text()
		self.assertIn(f"ExecStart=/usr/sbin/nft -f {template['dest']}", unit)
		service = tasks[-1]["ansible.builtin.systemd"]
		self.assertEqual(
			("grove-blocked-ips", True, "restarted"), (service["name"], service["enabled"], service["state"])
		)


class FakeHost(SimpleNamespace):
	queue_blocked_ips = PathwayHost.queue_blocked_ips
	sync_blocked_ips = PathwayHost.sync_blocked_ips


def fake_host(rc=0, doctype="Ingress Server"):
	return FakeHost(doctype=doctype, name="in-1", run_playbook=Mock(return_value=("play-1", rc)))


class TestTheJob(unittest.TestCase):
	def setUp(self):
		for target in (patch("frappe.throw", side_effect=refuse), patch("grove.failure.report")):
			target.start()
			self.addCleanup(target.stop)

	def test_it_lays_the_whole_list_with_the_play_both_box_types_share(self):
		host = fake_host()
		with patch("grove.infrastructure.fleet.BlockedIP.get_firewall_variables", return_value=LIST):
			host.sync_blocked_ips()
		host.run_playbook.assert_called_once_with("blocked_ips.yml", project="Gateway Server", extravars=LIST)

	def test_a_failed_play_is_an_error(self):
		host = fake_host(rc=2)
		with (
			patch("grove.infrastructure.fleet.BlockedIP.get_firewall_variables", return_value=LIST),
			self.assertRaises(frappe.ValidationError),
		):
			host.sync_blocked_ips()

	def test_it_is_queued_at_once_not_run(self):
		host = fake_host()
		with patch("frappe.enqueue_doc") as enqueue:
			host.queue_blocked_ips()
		self.assertEqual(("Ingress Server", "in-1", "sync_blocked_ips"), enqueue.call_args.args)
		# Held for the commit, a later step of Setup failing would drop it.
		self.assertNotIn("enqueue_after_commit", enqueue.call_args.kwargs)
		host.run_playbook.assert_not_called()


class TestSetup(unittest.TestCase):
	"""A new box gets the list as it stands, with no Geography button pressed."""

	def provisioned(self, provision, rc, **fields):
		doc = SimpleNamespace(
			name="box-1",
			run_playbook=Mock(return_value=("play-1", rc)),
			set_admin_url=Mock(),
			admin_url="",
			queue_vector=Mock(),
			queue_blocked_ips=Mock(),
			sync_dns_records=Mock(),
			**fields,
		)
		with patch("frappe.db"), patch("grove.failure.report"), suppress(RuntimeError):
			provision(doc)
		return doc

	def gateway(self, rc):
		return self.provisioned(
			GatewayServer.provision,
			rc,
			network_store="store-1",
			get_agent_extravars=Mock(return_value={}),
			tls_variables={},
			memory_variables={},
			record_store=Mock(),
			queue_fail2ban=Mock(),
		)

	def ingress(self, rc):
		return self.provisioned(IngressServer.provision, rc, provision_variables={})

	def test_a_gateway_and_an_ingress_server_both_get_it(self):
		self.gateway(rc=0).queue_blocked_ips.assert_called_once_with()
		self.ingress(rc=0).queue_blocked_ips.assert_called_once_with()

	def test_a_failed_setup_queues_nothing(self):
		self.gateway(rc=2).queue_blocked_ips.assert_not_called()
		self.ingress(rc=2).queue_blocked_ips.assert_not_called()


class FakeGeography(SimpleNamespace):
	sync_blocked_ips = Geography.sync_blocked_ips


class TestTheGeographyButton(unittest.TestCase):
	def pressed(self, servers):
		"""`servers`: {doctype: [name]} of the Active boxes here. Returns the docs it was given."""
		docs = {}

		def get_doc(doctype, name):
			return docs.setdefault((doctype, name), SimpleNamespace(name=name, queue_blocked_ips=Mock()))

		with (
			patch(
				"frappe.get_list", side_effect=lambda doctype, **query: servers.get(doctype, [])
			) as get_list,
			patch("frappe.get_doc", side_effect=get_doc),
			patch("frappe.throw", side_effect=refuse),
			patch("frappe.msgprint"),
		):
			FakeGeography(name="in").sync_blocked_ips()
		self.queries = [call.kwargs for call in get_list.call_args_list]
		return docs

	def test_every_active_gateway_and_ingress_server_here_gets_a_job(self):
		docs = self.pressed({"Gateway Server": ["gw-1", "gw-2"], "Ingress Server": ["in-1"]})
		self.assertEqual(
			{("Gateway Server", "gw-1"), ("Gateway Server", "gw-2"), ("Ingress Server", "in-1")}, set(docs)
		)
		for doc in docs.values():
			doc.queue_blocked_ips.assert_called_once_with()

	def test_only_this_geographys_active_boxes_are_asked_for(self):
		self.pressed({"Gateway Server": ["gw-1"]})
		for query in self.queries:
			self.assertEqual(
				({"geography": "in", "status": "Active"}, "name"), (query["filters"], query["pluck"])
			)

	def test_a_geography_with_no_active_box_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "no Active gateway or ingress server"):
			self.pressed({})
