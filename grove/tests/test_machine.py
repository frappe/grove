# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""What a Machine reads off its instance type and its AMI, and when it calls a box ready. Pure —
boto3 is replaced by a fake that answers from canned responses, so no site and no network. A bare
metal instance reports `running` with a public IP about a minute into a boot that takes another ten
to twenty, so a poll that trusts the state hands Ansible a box that refuses the connection, and a
reboot on Ansible's default timeout fails the play midway through provisioning."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from grove.infrastructure.cloud_provider.aws import (
	AWSError,
	EC2Client,
	normalize_architecture,
	parse_architecture,
)
from grove.infrastructure.doctype.machine.machine import Machine

GPU_HOST_ROLE = Path(__file__).parent.parent / "playbooks/inference_server/roles/gpu_host"


class FakeEC2:
	"""Stands in for the boto3 client. Each describe_* answers from a queue, so a test can say
	"initializing, then initializing, then ok" and assert what the poll did in between."""

	def __init__(
		self, instances=None, statuses=None, types=None, images=None, type_pages=None, offerings=None
	):
		self.instances = list(instances or [])
		self.statuses = list(statuses or [])
		self.types = types or {}
		self.images = images or {}
		self.type_pages = list(type_pages or [])
		self.offerings = list(offerings or [])
		self.status_calls = 0
		self.volume_calls = 0
		self.type_calls = []

	def _next(self, queue):
		return queue.pop(0) if len(queue) > 1 else queue[0]

	def describe_instances(self, **kwargs):
		return {"Reservations": [{"Instances": [self._next(self.instances)]}]}

	def describe_instance_status(self, **kwargs):
		self.status_calls += 1
		self.last_status_kwargs = kwargs
		return {"InstanceStatuses": self._next(self.statuses)}

	def describe_instance_types(self, **kwargs):
		self.type_calls.append(kwargs)
		if self.type_pages:
			return self.type_pages.pop(0)
		return {"InstanceTypes": [self.types]} if self.types else {"InstanceTypes": []}

	def describe_instance_type_offerings(self, **kwargs):
		self.offering_kwargs = kwargs
		return {"InstanceTypeOfferings": [{"InstanceType": t} for t in self.offerings]}

	def describe_images(self, **kwargs):
		return {"Images": [self.images]} if self.images else {"Images": []}

	def describe_volumes(self, **kwargs):
		self.volume_calls += 1
		return {"Volumes": [{"Size": 100}]}

	def create_tags(self, **kwargs):
		self.tagged = kwargs


def client(**fake_kwargs):
	"""An EC2Client wired to a FakeEC2, without boto3 or credentials."""
	ec2 = EC2Client.__new__(EC2Client)
	ec2.region = "ap-south-1"
	ec2.ec2 = FakeEC2(**fake_kwargs)
	return ec2


def instance(state="running", public_ip="1.2.3.4"):
	return {
		"InstanceId": "i-1",
		"State": {"Name": state},
		"PublicIpAddress": public_ip,
		"PrivateIpAddress": "10.0.0.5",
		"InstanceType": "g4dn.metal",
		"ImageId": "ami-1",
		"RootDeviceName": "/dev/sda1",
		"BlockDeviceMappings": [],
	}


def status(system="ok", box="ok"):
	return [{"SystemStatus": {"Status": system}, "InstanceStatus": {"Status": box}}]


def size(instance_type, vcpus, memory_mib):
	return {
		"InstanceType": instance_type,
		"VCpuInfo": {"DefaultVCpus": vcpus},
		"MemoryInfo": {"SizeInMiB": memory_mib},
	}


class TestNamingAnInstance(unittest.TestCase):
	"""A Machine renamed by a Geography Endpoint Move carries its name to the cloud provider."""

	def test_the_name_tag_is_written_over(self):
		ec2 = client()
		ec2.set_instance_name("i-1", "gw1.inference.example.com")
		self.assertEqual(
			ec2.ec2.tagged,
			{"Resources": ["i-1"], "Tags": [{"Key": "Name", "Value": "gw1.inference.example.com"}]},
		)

	def named(self, **fields):
		calls = []
		box = SimpleNamespace(
			name="gw1.inference.example.com",
			cloud_provider="AWS",
			instance_id="i-1",
			cloud_client=SimpleNamespace(set_instance_name=lambda *arguments: calls.append(arguments)),
		)
		box.__dict__.update(fields)
		Machine.sync_instance_name(box)
		return calls

	def test_a_machine_names_its_instance_after_itself(self):
		self.assertEqual(self.named(), [("i-1", "gw1.inference.example.com")])

	def test_a_box_grove_did_not_launch_is_left_alone(self):
		self.assertEqual(self.named(cloud_provider=""), [])
		self.assertEqual(self.named(instance_id=""), [])


class TestListInstanceTypes(unittest.TestCase):
	def test_asks_in_aws_words_walks_every_page_and_sorts_smallest_first(self):
		ec2 = client(
			type_pages=[
				{"InstanceTypes": [size("m6i.xlarge", 4, 16384)], "NextToken": "page-2"},
				{"InstanceTypes": [size("t3.medium", 2, 4096)]},
			]
		)
		types = ec2.list_instance_types("amd64")
		self.assertEqual([t["instance_type"] for t in types], ["t3.medium", "m6i.xlarge"])
		first, second = ec2.ec2.type_calls
		self.assertIn(
			{"Name": "processor-info.supported-architecture", "Values": ["x86_64"]}, first["Filters"]
		)
		self.assertIn({"Name": "bare-metal", "Values": ["false"]}, first["Filters"])
		self.assertNotIn("NextToken", first)
		self.assertEqual(second["NextToken"], "page-2")

	def test_a_zone_keeps_only_the_types_offered_there(self):
		ec2 = client(
			type_pages=[{"InstanceTypes": [size("t4g.medium", 2, 4096), size("m7g.xlarge", 4, 16384)]}],
			offerings=["t4g.medium"],
		)
		types = ec2.list_instance_types("arm64", "ap-south-1a")
		self.assertEqual([t["instance_type"] for t in types], ["t4g.medium"])
		self.assertEqual(ec2.ec2.offering_kwargs["LocationType"], "availability-zone")
		self.assertEqual(
			ec2.ec2.offering_kwargs["Filters"], [{"Name": "location", "Values": ["ap-south-1a"]}]
		)
		self.assertIn(
			{"Name": "processor-info.supported-architecture", "Values": ["arm64"]},
			ec2.ec2.type_calls[0]["Filters"],
		)


class TestInstanceTypeFacts(unittest.TestCase):
	def test_bare_metal_and_architecture_come_off_the_type(self):
		info = client(
			types={"BareMetal": True, "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}
		).get_instance_type_info("g4dn.metal")
		self.assertTrue(info["is_bare_metal"])
		self.assertEqual(info["cpu_architecture"], "amd64")

	def test_ram_comes_off_the_type_and_a_type_without_it_reads_zero(self):
		self.assertEqual(
			client(types={"MemoryInfo": {"SizeInMiB": 16384}}).get_instance_type_info("m7g.xlarge")[
				"memory_mb"
			],
			16384,
		)
		self.assertEqual(client(types={"BareMetal": False}).get_instance_type_info("x")["memory_mb"], 0)

	def test_vcpus_come_off_the_type(self):
		self.assertEqual(
			client(types=size("m6i.xlarge", 4, 16384)).get_instance_type_info("m6i.xlarge")["vcpus"], 4
		)

	def test_a_virtualized_arm_type_reads_as_neither_metal_nor_amd64(self):
		info = client(types={"ProcessorInfo": {"SupportedArchitectures": ["arm64"]}}).get_instance_type_info(
			"g5g.xlarge"
		)
		self.assertFalse(info["is_bare_metal"])
		self.assertEqual(info["cpu_architecture"], "arm64")

	def test_an_unknown_architecture_passes_through_rather_than_becoming_amd64(self):
		self.assertEqual(normalize_architecture("riscv64"), "riscv64")
		self.assertEqual(normalize_architecture(None), "")
		self.assertEqual(parse_architecture({}), "")

	def test_a_type_that_also_boots_32_bit_is_still_read_as_64(self):
		info = {"ProcessorInfo": {"SupportedArchitectures": ["i386", "x86_64"]}}
		self.assertEqual(parse_architecture(info), "amd64")

	def test_the_list_order_is_not_trusted(self):
		for order in (["arm64", "i386"], ["i386", "arm64"]):
			with self.subTest(order):
				self.assertEqual(
					parse_architecture({"ProcessorInfo": {"SupportedArchitectures": order}}), "arm64"
				)

	def test_a_type_grove_cannot_run_still_reports_what_aws_said(self):
		info = {"ProcessorInfo": {"SupportedArchitectures": ["i386"]}}
		self.assertEqual(parse_architecture(info), "i386")

	def test_a_type_the_region_does_not_have_is_an_error_not_an_empty_answer(self):
		with self.assertRaises(AWSError):
			client(types={}).get_instance_type_info("p5.48xlarge")


class TestImageInfo(unittest.TestCase):
	def test_the_root_device_and_architecture_come_off_the_ami(self):
		info = client(images={"RootDeviceName": "/dev/xvda", "Architecture": "arm64"}).get_image_info("ami-1")
		self.assertEqual(info, {"root_device_name": "/dev/xvda", "cpu_architecture": "arm64"})

	def test_an_ami_without_a_root_device_falls_back_rather_than_launching_with_none(self):
		self.assertEqual(
			client(images={"Architecture": "x86_64"}).get_image_info("ami-1"),
			{"root_device_name": "/dev/sda1", "cpu_architecture": "amd64"},
		)


@patch("time.sleep")
class TestPollInstanceReady(unittest.TestCase):
	def test_running_with_an_ip_is_not_ready_while_a_status_check_is_initializing(self, _sleep):
		ec2 = client(instances=[instance()], statuses=[status(system="initializing")])
		with self.assertRaises(AWSError) as caught:
			ec2.poll_instance_ready("i-1", timeout_sec=1, poll_interval_sec=0)
		self.assertIn("not reachable", str(caught.exception))

	def test_the_instance_check_alone_holds_it_back_too(self, _sleep):
		ec2 = client(instances=[instance()], statuses=[status(box="initializing")])
		with self.assertRaises(AWSError):
			ec2.poll_instance_ready("i-1", timeout_sec=1, poll_interval_sec=0)

	def test_it_returns_once_both_checks_pass(self, _sleep):
		ec2 = client(
			instances=[instance()],
			statuses=[status(system="initializing"), status(box="initializing"), status()],
		)
		ready = ec2.poll_instance_ready("i-1", timeout_sec=60, poll_interval_sec=0)
		self.assertEqual(ready["public_ip"], "1.2.3.4")
		self.assertEqual(ready["status"], "Active")

	def test_a_pending_instance_is_not_probed_for_status(self, _sleep):
		ec2 = client(instances=[instance(state="pending", public_ip=None)], statuses=[status()])
		with self.assertRaises(AWSError):
			ec2.poll_instance_ready("i-1", timeout_sec=1, poll_interval_sec=0)
		self.assertEqual(ec2.ec2.status_calls, 0)

	def test_an_instance_that_dies_while_starting_fails_immediately(self, _sleep):
		ec2 = client(instances=[instance(state="terminated")], statuses=[status()])
		with self.assertRaises(AWSError) as caught:
			ec2.poll_instance_ready("i-1", timeout_sec=60, poll_interval_sec=0)
		self.assertIn("went terminated", str(caught.exception))

	def test_status_is_asked_for_all_instances(self, _sleep):
		ec2 = client(instances=[instance()], statuses=[status()])
		ec2.poll_instance_ready("i-1", timeout_sec=60, poll_interval_sec=0)
		self.assertTrue(ec2.ec2.last_status_kwargs["IncludeAllInstances"])

	def test_polling_never_asks_for_the_volume_size(self, _sleep):
		root = {"DeviceName": "/dev/sda1", "Ebs": {"VolumeId": "vol-1"}}
		ec2 = client(instances=[{**instance(), "BlockDeviceMappings": [root]}], statuses=[status()])
		ready = ec2.poll_instance_ready("i-1", timeout_sec=60, poll_interval_sec=0)
		self.assertEqual(ready["root_volume_id"], "vol-1")
		self.assertEqual(ec2.ec2.volume_calls, 0)
		self.assertEqual(ec2.get_volume_gb("vol-1"), 100)

	def test_an_empty_status_response_is_not_ready(self, _sleep):
		self.assertFalse(client(statuses=[[]]).is_instance_reachable("i-1"))


class TestRebootTimeoutIsWiredThrough(unittest.TestCase):
	"""Inference Server raises the driver reboot's timeout for a bare metal box by passing an
	extra-var. Read the role's own files: a rename on either side is silent otherwise — Ansible
	falls back to the default and the play dies ten minutes into a twenty-minute reboot."""

	def test_the_role_defines_the_default_the_task_interpolates(self):
		defaults = yaml.safe_load((GPU_HOST_ROLE / "defaults/main.yml").read_text())
		self.assertEqual(defaults["gpu_reboot_timeout"], 600)

		tasks = yaml.safe_load((GPU_HOST_ROLE / "tasks/main.yml").read_text())
		reboots = [
			task
			for task in tasks
			for task in ([task] + (task.get("block") or []))
			if "ansible.builtin.reboot" in task
		]
		self.assertTrue(reboots, "the gpu_host role no longer reboots — has the driver step moved?")
		for task in reboots:
			self.assertIn("gpu_reboot_timeout", str(task["ansible.builtin.reboot"]["reboot_timeout"]))

	def test_inference_server_sends_that_same_name(self):
		source = (
			Path(__file__).parent.parent / "infrastructure/doctype/inference_server/inference_server.py"
		).read_text()
		self.assertIn('"gpu_reboot_timeout"', source)


if __name__ == "__main__":
	unittest.main()
