# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""Pure: a gateway's admin token and a store's Redis password rotated, with the boxes as fakes."""

import contextlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from grove.infrastructure.doctype.gateway_store import gateway_store as module
from grove.infrastructure.doctype.gateway_store.gateway_store import GatewayStore
from grove.infrastructure.fleet import PathwayHost


@contextlib.contextmanager
def job(calls):
	"""frappe as a job sees it: the next secret is "new", a commit is recorded, a throw raises."""
	with (
		patch.object(frappe, "generate_hash", return_value="new"),
		patch.object(frappe, "db", SimpleNamespace(commit=lambda: calls.append("commit"))),
		patch.object(frappe, "throw", side_effect=frappe.ValidationError),
		patch("grove.failure.report"),
		patch("time.sleep"),
	):
		yield


def refused_at_the_button(test, method, box):
	with (
		patch.object(frappe, "throw", side_effect=frappe.ValidationError),
		patch.object(frappe, "enqueue_doc") as enqueue,
		test.assertRaises(frappe.ValidationError),
	):
		method(box)
	enqueue.assert_not_called()


class FakeGateway(SimpleNamespace):
	rotate_admin_token = PathwayHost.rotate_admin_token
	apply_new_admin_token = PathwayHost.apply_new_admin_token
	drain = PathwayHost.drain
	end_maintenance = PathwayHost.end_maintenance


def gateway(calls, name="gw1", in_maintenance=0, in_flight=0, rc=0):
	"""A gateway that records what was done to it in `calls`, shared with the other boxes."""
	box = FakeGateway(name=name, doctype="Gateway Server", status="Active", is_in_maintenance=in_maintenance)

	def db_set(field, value):
		setattr(box, field, value)
		calls.append(f"{name} maintenance {value}")

	def deploy_agent(**reference):
		calls.append(f"{name} deploy")
		return "play-1", rc

	box.db_set = db_set
	box.apply_config = lambda **reference: None
	box.get_in_flight = lambda: {"maintenance": True, "in_flight": in_flight}
	box.save = lambda: calls.append(f"{name} save {box.admin_token}")
	box._deploy_agent = deploy_agent
	return box


class FakeStore(SimpleNamespace):
	install_redis = GatewayStore.install_redis
	rotate_redis_password = GatewayStore.rotate_redis_password
	apply_new_redis_password = GatewayStore.apply_new_redis_password
	drain_gateways = GatewayStore.drain_gateways
	check_took_password = GatewayStore.check_took_password


def store(calls, name="store1", rc=0, **fields):
	box = FakeStore(name=name, doctype="Gateway Store", status="Active", replica_of=None, **fields)
	box.redis_version, box.play_variables = "8.12.2", {}

	def run_playbook(playbook, extravars):
		calls.append(f"{name} {playbook}")
		return "play-2", rc

	box.reload = lambda: None
	box.save = lambda: calls.append(f"{name} save {box.redis_password}")
	box.run_playbook = run_playbook
	box.record_redis_version = lambda play_name: None
	box.queue_vector = lambda: calls.append(f"{name} vector")
	box.sync_dns_records = lambda: calls.append(f"{name} dns")
	return box


class TestRotatingAnAdminToken(unittest.TestCase):
	def test_the_new_token_is_kept_before_the_box_is_given_it(self):
		calls = []
		with job(calls):
			FakeGateway.apply_new_admin_token(gateway(calls))
		self.assertEqual(calls, ["gw1 save new", "commit", "gw1 deploy"])

	def test_a_failed_deploy_fails_the_rotation(self):
		calls = []
		with job(calls), self.assertRaises(frappe.ValidationError):
			FakeGateway.apply_new_admin_token(gateway(calls, rc=2))

	def test_only_an_active_server_is_rotated(self):
		box = gateway([])
		box.status = "Broken"
		refused_at_the_button(self, FakeGateway.rotate_admin_token, box)


class TestRotatingARedisPassword(unittest.TestCase):
	def rotate(self, box, gateways, calls, replicas=(), raises=None):
		docs = {doc.name: doc for doc in (*gateways, *replicas)}
		with (
			job(calls),
			patch.object(frappe, "get_doc", side_effect=lambda doctype, name: docs[name]),
			patch.object(module, "gateways_on", return_value=[doc.name for doc in gateways]),
			patch.object(module, "replicas_of", return_value=[doc.name for doc in replicas]),
		):
			if raises:
				with self.assertRaises(raises):
					FakeStore.apply_new_redis_password(box)
			else:
				FakeStore.apply_new_redis_password(box)

	def test_every_gateway_is_idle_before_the_password_changes_and_serves_after(self):
		calls = []
		gateways = [gateway(calls, "gw1"), gateway(calls, "gw2")]
		self.rotate(store(calls), gateways, calls, replicas=[store(calls, "store2")])
		self.assertEqual(
			calls,
			[
				"gw1 maintenance 1",
				"gw2 maintenance 1",
				"store1 save new",
				"commit",
				"store1 store.yml",
				"store1 vector",
				"store2 store.yml",
				"store2 vector",
				"gw1 deploy",
				"gw2 deploy",
				"gw1 maintenance 0",
				"gw2 maintenance 0",
			],
		)

	def test_a_gateway_already_in_maintenance_takes_the_password_and_stays_in_it(self):
		calls = []
		self.rotate(store(calls), [gateway(calls, in_maintenance=1)], calls)
		self.assertEqual(
			calls, ["store1 save new", "commit", "store1 store.yml", "store1 vector", "gw1 deploy"]
		)

	def test_a_gateway_that_never_goes_idle_changes_nothing_and_all_serve_again(self):
		calls = []
		gateways = [gateway(calls, "gw1"), gateway(calls, "gw2", in_flight=3), gateway(calls, "gw3")]
		self.rotate(store(calls), gateways, calls, raises=frappe.ValidationError)
		self.assertEqual(
			calls, ["gw1 maintenance 1", "gw2 maintenance 1", "gw1 maintenance 0", "gw2 maintenance 0"]
		)

	def test_a_store_whose_play_fails_leaves_its_gateways_refusing(self):
		calls = []
		self.rotate(store(calls, rc=2), [gateway(calls)], calls, raises=frappe.ValidationError)
		self.assertEqual(calls, ["gw1 maintenance 1", "store1 save new", "commit", "store1 store.yml"])

	def test_the_rotation_never_waits_on_dns(self):
		calls = []
		self.rotate(store(calls), [gateway(calls)], calls, replicas=[store(calls, "store2")])
		self.assertFalse([call for call in calls if call.endswith("dns")])

	def test_a_gateway_that_fails_its_deploy_stays_in_maintenance(self):
		calls = []
		self.rotate(store(calls), [gateway(calls, rc=2)], calls, raises=frappe.ValidationError)
		self.assertNotIn("gw1 maintenance 0", calls)

	def test_a_store_the_play_cannot_run_on_is_refused(self):
		"""A replica, a store that is not Active, and one on the packaged Redis: no redis_version."""
		for fields in (
			{"replica_of": "store1"},
			{"status": "Installing"},
			{"status": "Broken"},
			{"redis_version": None},
		):
			box = store([], "store2")
			box.__dict__.update(fields)
			refused_at_the_button(self, FakeStore.rotate_redis_password, box)
