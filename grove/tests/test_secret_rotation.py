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


def gateway(calls, name="gw1", rc=0):
	"""A gateway that records what was done to it in `calls`, shared with the other boxes."""
	box = FakeGateway(name=name, doctype="Gateway Server", status="Active")

	def deploy_agent(**reference):
		calls.append(f"{name} deploy")
		return "play-1", rc

	box.save = lambda: calls.append(f"{name} save {box.admin_token}")
	box._deploy_agent = deploy_agent
	return box


class FakeStore(SimpleNamespace):
	rotate_redis_password = GatewayStore.rotate_redis_password
	remove_old_redis_password = GatewayStore.remove_old_redis_password
	queue_password_job = GatewayStore.queue_password_job
	apply_new_redis_password = GatewayStore.apply_new_redis_password
	forget_old_redis_password = GatewayStore.forget_old_redis_password
	set_accepted_passwords = GatewayStore.set_accepted_passwords
	check_took_password = GatewayStore.check_took_password
	former_password = GatewayStore.former_password

	def get_password(self, field, raise_exception=True):
		return getattr(self, field)


def store(calls, name="store1", rc=0, **fields):
	"""A store holding "old" that records each play with the passwords it was told Redis accepts."""
	box = FakeStore(name=name, doctype="Gateway Store", status="Active", replica_of=None)
	box.redis_version, box.redis_password, box.former_redis_password = "8.12.2", "old", ""
	box.__dict__.update(fields)

	def run_playbook(playbook, extravars):
		calls.append(f"{name} {playbook} {extravars}")
		return "play-2", rc

	box.reload = lambda: None
	box.save = lambda: calls.append(f"{name} save {box.redis_password} {box.former_redis_password}")
	box.run_playbook = run_playbook
	box.queue_vector = lambda: calls.append(f"{name} vector")
	return box


def accepting(name, former):
	return f"{name} password.yml {{'redis_password': 'new', 'redis_former_password': '{former}'}}"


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
	def run_job(self, job_method, box, gateways, calls, replicas=(), raises=None):
		docs = {doc.name: doc for doc in (*gateways, *replicas)}
		for doc in (box, *replicas):
			doc.play_variables = {"redis_password": "new"}
		with (
			job(calls),
			patch.object(frappe, "get_doc", side_effect=lambda doctype, name: docs[name]),
			patch.object(module, "gateways_on", return_value=[doc.name for doc in gateways]),
			patch.object(module, "replicas_of", return_value=[doc.name for doc in replicas]),
		):
			if raises:
				with self.assertRaises(raises):
					job_method(box)
			else:
				job_method(box)

	def rotate(self, *args, **kwargs):
		self.run_job(FakeStore.apply_new_redis_password, *args, **kwargs)

	def remove_old(self, *args, **kwargs):
		self.run_job(FakeStore.forget_old_redis_password, *args, **kwargs)

	def test_redis_accepts_both_passwords_before_any_gateway_takes_the_new_one(self):
		calls = []
		gateways = [gateway(calls, "gw1"), gateway(calls, "gw2")]
		self.rotate(store(calls), gateways, calls, replicas=[store(calls, "store2")])
		self.assertEqual(
			calls,
			[
				"store1 save new old",
				"commit",
				accepting("store1", "old"),
				accepting("store2", "old"),
				"store1 vector",
				"store2 vector",
				"gw1 deploy",
				"gw2 deploy",
			],
		)

	def test_rotating_again_before_the_old_one_is_removed_mints_nothing(self):
		calls = []
		box = store(calls, redis_password="new", former_redis_password="old")
		self.rotate(box, [gateway(calls)], calls)
		self.assertEqual(calls, [accepting("store1", "old"), "store1 vector", "gw1 deploy"])

	def test_a_store_that_does_not_take_the_new_password_reaches_no_gateway(self):
		calls = []
		self.rotate(store(calls, rc=2), [gateway(calls)], calls, raises=frappe.ValidationError)
		self.assertEqual(calls, ["store1 save new old", "commit", accepting("store1", "old")])

	def test_a_gateway_that_fails_its_deploy_stops_the_rotation_with_the_old_password_kept(self):
		calls = []
		box = store(calls)
		gateways = [gateway(calls, "gw1", rc=2), gateway(calls, "gw2")]
		self.rotate(box, gateways, calls, raises=frappe.ValidationError)
		self.assertNotIn("gw2 deploy", calls)
		self.assertEqual(box.former_redis_password, "old")

	def test_the_old_password_is_forgotten_once_redis_has_stopped_accepting_it(self):
		calls = []
		box = store(calls, redis_password="new", former_redis_password="old")
		self.remove_old(box, [gateway(calls)], calls, replicas=[store(calls, "store2")])
		self.assertEqual(calls, [accepting("store1", ""), accepting("store2", ""), "store1 save new "])

	def test_a_redis_that_keeps_the_old_password_leaves_it_to_remove_again(self):
		calls = []
		box = store(calls, rc=2, redis_password="new", former_redis_password="old")
		self.remove_old(box, [], calls, raises=frappe.ValidationError)
		self.assertEqual(box.former_redis_password, "old")

	def test_there_is_nothing_to_remove_before_a_rotation(self):
		refused_at_the_button(self, FakeStore.remove_old_redis_password, store([]))

	def test_a_store_the_play_cannot_run_on_is_refused(self):
		"""A replica, a store that is not Active, and one on the packaged Redis: no redis_version."""
		for fields in (
			{"replica_of": "store1"},
			{"status": "Installing"},
			{"status": "Broken"},
			{"redis_version": None},
		):
			box = store([], "store2", former_redis_password="old", **fields)
			for button in (FakeStore.rotate_redis_password, FakeStore.remove_old_redis_password):
				refused_at_the_button(self, button, box)
