# Copyright (c) 2026, Frappe and contributors
# See license.txt

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from grove.infrastructure.cloud_provider import atlas
from grove.infrastructure.cloud_provider.atlas import (
	AtlasClient,
	AtlasError,
	build_firewall,
	format_shape,
	parse_shape,
	tenant_network,
)
from grove.infrastructure.cloud_provider.base import InstanceNotFound
from grove.infrastructure.doctype.network.network import INFERENCE_BASE_INGRESS_RULES, PROXY_INGRESS_RULES

VM_ID = "vm-42-0007"
MESH = "fdaa:1:0:2a::7"
TENANT_NETWORK = "fdaa:1:0:2a::/64"
SSH_RULE = {"protocol": "tcp", "ports": "22", "cidrs": ["0.0.0.0/0"]}
TENANT_RULE = {"protocol": "any", "cidrs": [TENANT_NETWORK]}


def vm(state="running", public_ip="203.0.113.7", inbound=(SSH_RULE,), disk_gb=40, **fields):
	"""GET /virtual-machines/{id}, trimmed to the keys Grove reads."""
	return {
		"id": VM_ID,
		"current_state": state,
		"error": None,
		"image_id": "img-1",
		"is_termination_protected": True,
		"compute": {"cpu_millicores": 2000, "memory_mib": 4096},
		"disk": {"size_mib": disk_gb * 1024},
		"network": {
			"public_ipv4": public_ip,
			"mesh_ipv6": MESH,
			"firewall": {"enabled": True, "inbound": list(inbound), "outbound": []},
		},
		**fields,
	}


class FakeAtlas(AtlasClient):
	"""Answers each request with the next queued response, and the last one from then on."""

	def __init__(self, *responses):
		super().__init__("https://atlas.test/", "token", 42)
		self.calls = []
		self.responses = list(responses) or [{}]

	def _request(self, method, path, json_body=None):
		self.calls.append((method, path, json_body))
		response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
		if isinstance(response, Exception):
			raise response
		return response


def launch(client, **overrides):
	return client.run_instance(
		**{
			"name": "store1-blr",
			"instance_type": "2vcpu-4gb",
			"image_id": "img-1",
			"subnet_id": "",
			"security_group_ids": [],
			"root_volume_gb": 40,
			"ssh_public_keys": "ssh-ed25519 AAAA one\n\nssh-ed25519 BBBB two\n",
			"termination_protection": True,
			"ingress_rules": INFERENCE_BASE_INGRESS_RULES,
			**overrides,
		}
	)


class TestShape(unittest.TestCase):
	def test_a_shape_is_vcpus_and_memory(self):
		self.assertEqual(parse_shape("2vcpu-4gb"), (2000, 4096))
		self.assertEqual(parse_shape("0.5vcpu-1gb"), (500, 1024))

	def test_what_atlas_reports_reads_back_as_the_same_shape(self):
		for shape in ("2vcpu-4gb", "0.5vcpu-0.5gb", "32vcpu-128gb"):
			with self.subTest(shape):
				self.assertEqual(format_shape(*parse_shape(shape)), shape)

	def test_anything_else_is_refused(self):
		for junk in ("t3.medium", "", None, "2vcpu", "2vcpu-4gb-ssd", "64vcpu-8gb", "0vcpu-1gb"):
			with self.subTest(junk), self.assertRaises(AtlasError):
				parse_shape(junk)


class TestFirewall(unittest.TestCase):
	def test_groves_rules_become_atlas_rules_with_everything_allowed_out(self):
		self.assertEqual(
			build_firewall(PROXY_INGRESS_RULES),
			{
				"enabled": True,
				"inbound": [
					SSH_RULE,
					{"protocol": "tcp", "ports": "80", "cidrs": ["0.0.0.0/0"]},
					{"protocol": "tcp", "ports": "443", "cidrs": ["0.0.0.0/0"]},
				],
				"outbound": [{"protocol": "any", "cidrs": ["0.0.0.0/0", "::/0"]}],
			},
		)

	def test_a_port_range_is_one_rule(self):
		rule = {"protocol": "tcp", "from_port": 8000, "to_port": 8100, "cidr": "10.0.0.0/8"}
		self.assertEqual(build_firewall([rule])["inbound"][0]["ports"], "8000-8100")

	def test_a_box_with_no_rules_is_refused_rather_than_left_open_or_locked(self):
		with self.assertRaises(AtlasError):
			build_firewall([])

	def test_the_tenant_network_is_the_64_around_a_mesh_address(self):
		self.assertEqual(tenant_network(MESH), TENANT_NETWORK)


class TestRunInstance(unittest.TestCase):
	def test_the_create_call_carries_the_shape_the_keys_and_the_firewall(self):
		client = FakeAtlas({"id": VM_ID})
		instance = launch(client)
		self.assertEqual(
			client.calls,
			[
				(
					"POST",
					"/virtual-machines",
					{
						"image_id": "img-1",
						"cpu_millicores": 2000,
						"memory_mib": 4096,
						"disk_mib": 40 * 1024,
						"ssh_keys": ["ssh-ed25519 AAAA one", "ssh-ed25519 BBBB two"],
						"hostname": "store1-blr",
						"tags": {"name": "store1-blr", "managed_by": "grove"},
						"ipv4_internet_access": True,
						"public_ipv4": "auto",
						"is_termination_protected": True,
						"firewall": build_firewall(INFERENCE_BASE_INGRESS_RULES),
					},
				)
			],
		)
		self.assertEqual(instance["instance_id"], VM_ID)
		self.assertEqual(instance["status"], "Pending")

	def test_an_answer_with_no_id_is_a_failure(self):
		with self.assertRaises(AtlasError):
			launch(FakeAtlas({}))

	def test_a_bad_shape_fails_before_atlas_is_asked(self):
		client = FakeAtlas({"id": VM_ID})
		with self.assertRaises(AtlasError):
			launch(client, instance_type="g6.xlarge")
		self.assertEqual(client.calls, [])


class TestGetInstance(unittest.TestCase):
	def test_the_vm_reads_in_groves_shape(self):
		self.assertEqual(
			FakeAtlas(vm()).get_instance(VM_ID),
			{
				"instance_id": VM_ID,
				"status": "Active",
				"public_ip": "203.0.113.7",
				"private_ip": MESH,
				"instance_type": "2vcpu-4gb",
				"image_id": "img-1",
				"root_volume_id": VM_ID,
			},
		)

	def test_states_map_to_groves_and_an_unknown_one_waits(self):
		for state, status in (
			("running", "Active"),
			("stopped", "Stopped"),
			("destroyed", "Terminated"),
			("pending", "Pending"),
			("paused", "Pending"),
			("migrating", "Pending"),
			("something-new", "Pending"),
		):
			with self.subTest(state):
				self.assertEqual(FakeAtlas(vm(state)).get_instance(VM_ID)["status"], status)

	def test_a_vm_atlas_no_longer_has_is_not_found(self):
		with self.assertRaises(InstanceNotFound):
			FakeAtlas(AtlasError("gone", 404)).get_instance(VM_ID)

	def test_any_other_failure_stays_a_failure(self):
		with self.assertRaises(AtlasError):
			FakeAtlas(AtlasError("down", 500)).get_instance(VM_ID)


class TestRequest(unittest.TestCase):
	def request(self, response):
		client = AtlasClient("https://atlas.test/", "token", 42)
		with patch.object(atlas.requests, "request", return_value=response) as sent:
			return client._request("GET", f"/virtual-machines/{VM_ID}"), sent

	def test_every_call_is_the_tenants_and_carries_the_token(self):
		body, sent = self.request(SimpleNamespace(ok=True, content=b"{}", json=lambda: {"id": VM_ID}))
		self.assertEqual(body, {"id": VM_ID})
		self.assertEqual(
			sent.call_args.args, ("GET", f"https://atlas.test/api/atlas/virtual-machines/{VM_ID}")
		)
		self.assertEqual(
			sent.call_args.kwargs["headers"], {"Authorization": "Bearer token", "X-Tenant-ID": "42"}
		)

	def test_an_empty_answer_is_an_empty_dict(self):
		body, _ = self.request(SimpleNamespace(ok=True, content=b""))
		self.assertEqual(body, {})

	def test_a_refusal_carries_atlas_own_words_and_its_status(self):
		error = {
			"error": {"message": "Invalid request", "fields": [{"name": "disk_mib", "message": "too small"}]}
		}
		response = SimpleNamespace(ok=False, status_code=400, text="...", json=lambda: error)
		with self.assertRaises(AtlasError) as raised:
			self.request(response)
		self.assertEqual(raised.exception.code, 400)
		self.assertIn("Invalid request (disk_mib: too small)", str(raised.exception))

	def test_a_refusal_that_is_not_json_carries_the_body(self):
		def not_json():
			raise ValueError("no json")

		response = SimpleNamespace(ok=False, status_code=502, text="Bad Gateway", json=not_json)
		with self.assertRaises(AtlasError) as raised:
			self.request(response)
		self.assertIn("Bad Gateway", str(raised.exception))


@patch("time.sleep")
class TestPollInstanceReady(unittest.TestCase):
	def poll(self, client, port_open=(True,), **kwargs):
		with patch.object(atlas, "is_port_open", side_effect=port_open) as probe:
			return client.poll_instance_ready(VM_ID, **kwargs), probe

	def test_a_box_is_ready_once_it_runs_and_ssh_answers(self, _sleep):
		client = FakeAtlas(vm("pending", public_ip=None), vm(), vm(), {})
		instance, probe = self.poll(client, port_open=(False, True))
		self.assertEqual(instance["status"], "Active")
		self.assertEqual(instance["public_ip"], "203.0.113.7")
		self.assertEqual(probe.call_count, 2)

	def test_the_tenant_network_is_admitted_beside_the_rules_it_has(self, _sleep):
		client = FakeAtlas(vm(), {})
		self.poll(client)
		self.assertEqual(
			client.calls[-1],
			(
				"PATCH",
				f"/virtual-machines/{VM_ID}/network",
				{"firewall": {"inbound": [SSH_RULE, TENANT_RULE]}},
			),
		)

	def test_a_box_that_already_admits_it_is_left_alone(self, _sleep):
		client = FakeAtlas(vm(inbound=(SSH_RULE, TENANT_RULE)))
		self.poll(client)
		self.assertEqual([method for method, _, _ in client.calls], ["GET"])

	def test_a_failed_vm_raises_with_atlas_reason(self, _sleep):
		client = FakeAtlas(vm("failed", error="no capacity on host"))
		with self.assertRaises(AtlasError) as raised:
			self.poll(client)
		self.assertIn("no capacity on host", str(raised.exception))

	def test_a_box_that_never_answers_times_out(self, _sleep):
		with self.assertRaises(AtlasError):
			self.poll(FakeAtlas(vm()), timeout_sec=0)


@patch("time.sleep")
class TestResize(unittest.TestCase):
	def test_a_new_shape_is_cpu_and_memory(self, _sleep):
		client = FakeAtlas()
		client.set_instance_type(VM_ID, "4vcpu-8gb")
		self.assertEqual(
			client.calls,
			[
				(
					"POST",
					f"/virtual-machines/{VM_ID}/actions/resize",
					{"cpu_millicores": 4000, "memory_mib": 8192},
				)
			],
		)

	def test_the_disk_is_grown_and_waited_for(self, _sleep):
		client = FakeAtlas({}, vm(disk_gb=40), vm(disk_gb=80))
		self.assertEqual(client.resize_root_volume(VM_ID, 80), 80)
		self.assertEqual(
			client.calls[0], ("PATCH", f"/virtual-machines/{VM_ID}/disk", {"disk_mib": 80 * 1024})
		)
		self.assertEqual(len(client.calls), 3)

	def test_a_disk_that_never_grows_times_out(self, _sleep):
		with self.assertRaises(AtlasError):
			FakeAtlas({}, vm(disk_gb=40)).resize_root_volume(VM_ID, 80, timeout_sec=0)

	def test_the_volume_is_the_vms_own_disk(self, _sleep):
		self.assertEqual(FakeAtlas(vm(disk_gb=40)).get_volume_gb(VM_ID), 40)

	def test_no_volume_is_zero_without_asking(self, _sleep):
		client = FakeAtlas()
		self.assertEqual(client.get_volume_gb(""), 0)
		self.assertEqual(client.calls, [])


class TestInstanceTypes(unittest.TestCase):
	def test_a_shape_describes_itself(self):
		self.assertEqual(
			FakeAtlas().get_instance_type_info("2vcpu-4gb"),
			{
				"instance_type": "2vcpu-4gb",
				"instance_store": {"disks": 0, "total_gb": 0},
				"gpus": [],
				"is_bare_metal": False,
				"cpu_architecture": "amd64",
				"vcpus": 2,
				"memory_mb": 4096,
			},
		)

	def test_a_resize_is_offered_shapes_smallest_first(self):
		shapes = FakeAtlas().list_instance_types("amd64")
		self.assertEqual(shapes[0]["instance_type"], "1vcpu-2gb")
		self.assertEqual(shapes, sorted(shapes, key=lambda t: (t["vcpus"], t["memory_mb"])))
		self.assertIn("4vcpu-8gb", [shape["instance_type"] for shape in shapes])

	def test_arm_is_offered_nothing(self):
		self.assertEqual(FakeAtlas().list_instance_types("arm64"), [])


class TestImage(unittest.TestCase):
	def test_an_available_image_answers_with_its_architecture(self):
		client = FakeAtlas({"status": "available", "architecture": "amd64"})
		self.assertEqual(
			client.get_image_info("img-1"), {"root_device_name": "", "cpu_architecture": "amd64"}
		)
		self.assertEqual(client.calls, [("GET", "/images/img-1", None)])

	def test_an_image_atlas_cannot_boot_is_refused(self):
		for status in ("pending", "failed", "archived"):
			with self.subTest(status), self.assertRaises(AtlasError):
				FakeAtlas({"status": status}).get_image_info("img-1")


class TestLifecycle(unittest.TestCase):
	def test_each_action_is_one_call(self):
		for call, expected in (
			(lambda c: c.stop_instance(VM_ID), ("POST", f"/virtual-machines/{VM_ID}/actions/stop", None)),
			(lambda c: c.start_instance(VM_ID), ("POST", f"/virtual-machines/{VM_ID}/actions/start", None)),
			(lambda c: c.terminate_instance(VM_ID), ("DELETE", f"/virtual-machines/{VM_ID}", None)),
			(
				lambda c: c.set_termination_protection(VM_ID, 0),
				("PATCH", f"/virtual-machines/{VM_ID}/termination-protection", {"enabled": False}),
			),
		):
			with self.subTest(expected[1]):
				client = FakeAtlas()
				self.assertTrue(call(client))
				self.assertEqual(client.calls, [expected])

	def test_protection_is_read_off_the_vm(self):
		self.assertTrue(FakeAtlas(vm()).is_termination_protected(VM_ID))
		self.assertFalse(FakeAtlas(vm(is_termination_protected=False)).is_termination_protected(VM_ID))


class TestWhatAtlasHasNot(unittest.TestCase):
	def test_networks_security_groups_and_static_ips_are_refused_without_a_call(self):
		client = FakeAtlas()
		for call in (
			lambda: client.create_network("net", "10.0.0.0/16", "10.0.0.0/24"),
			lambda: client.create_security_group("sg", "description", "vpc-1"),
			lambda: client.authorize_ingress("sg-1", []),
			lambda: client.revoke_ingress("sg-1", []),
			lambda: client.sync_ingress("sg-1", 443, []),
			lambda: client.allocate_static_ip(VM_ID),
			lambda: client.release_static_ip("allocation-1"),
		):
			with self.assertRaises(AtlasError):
				call()
		self.assertEqual(client.calls, [])
