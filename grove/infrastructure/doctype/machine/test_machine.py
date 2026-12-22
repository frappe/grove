# Copyright (c) 2026, Frappe and contributors
# See license.txt

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from grove.infrastructure.cloud_provider.aws import (
	AWSError,
	EC2Client,
	build_ip_permission,
	cloud_config,
	machine_status,
	parse_gpus,
	parse_instance_store,
	root_volume_id,
)
from grove.infrastructure.doctype.geography.test_geography import make_test_geography
from grove.infrastructure.doctype.inference_server.inference_server import InferenceServer
from grove.infrastructure.doctype.machine.machine import (
	SCAN_TASK,
	TOPO_TASK,
	Machine,
	_scan_message,
	parse_gpu_memory,
	parse_interconnect,
	parse_nvidia_smi,
	scan_machine_gpus,
)
from grove.utils import vram_gb_from_mib

# describe_instance_types for a g6.12xlarge, trimmed to the two keys Grove reads.
G6_12XLARGE = {
	"InstanceType": "g6.12xlarge",
	"GpuInfo": {
		"Gpus": [{"Name": "L4", "Manufacturer": "NVIDIA", "Count": 4, "MemoryInfo": {"SizeInMiB": 23040}}],
		"TotalGpuMemoryInMiB": 92160,
	},
	"InstanceStorageInfo": {"Disks": [{"SizeInGB": 940, "Count": 2, "Type": "ssd"}], "TotalSizeInGB": 1880},
}


class TestParseNvidiaSmi(unittest.TestCase):
	def test_multi_gpu_box(self):
		stdout = (
			"0, NVIDIA RTX PRO 6000 Blackwell Workstation Edition, 97887, GPU-11111111-2222-3333-4444-555555555555\n"
			"1, NVIDIA RTX PRO 6000 Blackwell Workstation Edition, 97887, GPU-66666666-7777-8888-9999-000000000000"
		)
		gpus = parse_nvidia_smi(stdout)
		self.assertEqual(len(gpus), 2)
		self.assertEqual(gpus[0]["gpu_index"], 0)
		self.assertEqual(gpus[0]["gpu_model"], "NVIDIA RTX PRO 6000 Blackwell Workstation Edition")
		self.assertEqual(gpus[0]["vram_gb"], 96)
		self.assertTrue(gpus[1]["device_id"].startswith("GPU-6666"))

	def test_vram_rounds_not_truncates(self):
		self.assertEqual(parse_nvidia_smi("0, NVIDIA A100-SXM4-80GB, 81559, GPU-x")[0]["vram_gb"], 80)
		self.assertEqual(parse_nvidia_smi("0, Tesla T4, 15360, GPU-x")[0]["vram_gb"], 15)

	def test_skips_warnings_and_blank_lines(self):
		stdout = "\nWARNING: infoROM is corrupted\n0, Tesla T4, 15360, GPU-x\n\n"
		gpus = parse_nvidia_smi(stdout)
		self.assertEqual(len(gpus), 1)
		self.assertEqual(gpus[0]["gpu_model"], "Tesla T4")

	def test_missing_uuid_falls_back_to_the_index(self):
		gpus = parse_nvidia_smi("0, Tesla T4, 15360")
		self.assertEqual(gpus[0]["device_id"], "0")

	def test_unreadable_memory_does_not_crash(self):
		self.assertEqual(parse_nvidia_smi("0, Tesla T4, [N/A], GPU-x")[0]["vram_gb"], 0)

	def test_empty_output(self):
		self.assertEqual(parse_nvidia_smi(""), [])
		self.assertEqual(parse_nvidia_smi(None), [])

	def test_driver_mismatch_yields_no_gpus(self):
		"""Real rc=18 output: nvidia-smi writes the error to stdout, not stderr."""
		stdout = "Failed to initialize NVML: Driver/library version mismatch\nNVML library version: 580.173"
		self.assertEqual(parse_nvidia_smi(stdout), [])


class TestParseGpuMemory(unittest.TestCase):
	"""The live half of the same CSV — index, name, total, uuid, used, free."""

	def test_used_and_free_come_off_the_last_two_columns(self):
		stdout = "0, Tesla T4, 15360, GPU-a, 14000, 1360\n1, Tesla T4, 15360, GPU-b, 0, 15360"
		rows = parse_gpu_memory(stdout)
		self.assertEqual(len(rows), 2)
		self.assertEqual(
			rows[0],
			{
				"gpu_index": 0,
				"gpu_model": "Tesla T4",
				"total_mib": 15360,
				"used_mib": 14000,
				"free_mib": 1360,
			},
		)
		self.assertEqual(rows[1]["free_mib"], 15360)

	def test_a_scan_without_the_memory_columns_is_not_reported_as_idle(self):
		self.assertEqual(parse_gpu_memory("0, Tesla T4, 15360, GPU-a"), [])

	def test_unreadable_figures_are_skipped(self):
		self.assertEqual(parse_gpu_memory("0, Tesla T4, 15360, GPU-a, [N/A], [N/A]"), [])

	def test_warnings_and_empty_output(self):
		stdout = "WARNING: infoROM is corrupted\n0, Tesla T4, 15360, GPU-a, 100, 15260\n"
		self.assertEqual(len(parse_gpu_memory(stdout)), 1)
		self.assertEqual(parse_gpu_memory(""), [])
		self.assertEqual(parse_gpu_memory(None), [])


class TestParseInterconnect(unittest.TestCase):
	"""`nvidia-smi topo -m`, as the driver prints it: tab-separated, a padded X on the diagonal,
	NIC rows, affinity columns and a legend — none of which is a GPU-to-GPU cell."""

	LEGEND = (
		"\n\nLegend:\n\n"
		"  X    = Self\n"
		"  SYS  = Connection traversing PCIe as well as the SMP interconnect between NUMA nodes (e.g., QPI/UPI)\n"
		"  PHB  = Connection traversing PCIe as well as a PCIe Host Bridge (typically the CPU)\n"
		"  NV#  = Connection traversing a bonded set of # NVLinks\n"
	)

	def test_every_pair_linked_is_nvlink(self):
		stdout = (
			"\tGPU0\tGPU1\tGPU2\tGPU3\tNIC0\tNIC1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
			"GPU0\t X \tNV12\tNV12\tNV12\tPXB\tSYS\t0-23,48-71\t0\t\tN/A\n"
			"GPU1\tNV12\t X \tNV12\tNV12\tPXB\tSYS\t0-23,48-71\t0\t\tN/A\n"
			"GPU2\tNV12\tNV12\t X \tNV12\tSYS\tPXB\t24-47,72-95\t1\t\tN/A\n"
			"GPU3\tNV12\tNV12\tNV12\t X \tSYS\tPXB\t24-47,72-95\t1\t\tN/A\n"
			"NIC0\tPXB\tPXB\tSYS\tSYS\t X \tSYS\n"
			"NIC1\tSYS\tSYS\tPXB\tPXB\tSYS\t X \n" + self.LEGEND
		)
		self.assertEqual(parse_interconnect(stdout), "NVLink")

	def test_no_link_is_pcie(self):
		stdout = (
			"\tGPU0\tGPU1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
			"GPU0\t X \tPHB\t0-15\t0\t\tN/A\n"
			"GPU1\tPHB\t X \t0-15\t0\t\tN/A\n" + self.LEGEND
		)
		self.assertEqual(parse_interconnect(stdout), "PCIe")

	def test_bridged_pairs_are_mixed(self):
		stdout = (
			"\tGPU0\tGPU1\tGPU2\tGPU3\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
			"GPU0\t X \tNV4\tSYS\tSYS\t0-15\t0\t\tN/A\n"
			"GPU1\tNV4\t X \tSYS\tSYS\t0-15\t0\t\tN/A\n"
			"GPU2\tSYS\tSYS\t X \tNV4\t16-31\t1\t\tN/A\n"
			"GPU3\tSYS\tSYS\tNV4\t X \t16-31\t1\t\tN/A\n"
		)
		self.assertEqual(parse_interconnect(stdout), "Mixed")

	def test_one_card_has_no_interconnect(self):
		stdout = "\tGPU0\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\nGPU0\t X \t0-31\t0\t\tN/A\n"
		self.assertEqual(parse_interconnect(stdout), "")

	def test_garbage_is_blank(self):
		self.assertEqual(parse_interconnect(""), "")
		self.assertEqual(parse_interconnect(None), "")
		self.assertEqual(parse_interconnect("Failed to initialize NVML: Driver/library version mismatch"), "")


class TestScanWritesTheInterconnect(unittest.TestCase):
	"""The scan job writes Machine.gpu_interconnect off the topo task, beside the cards it
	reconciles — one job, one writer."""

	def scan(self, topo=None):
		outputs = {
			SCAN_TASK: {"stdout": "0, Tesla T4, 15360, GPU-a\n1, Tesla T4, 15360, GPU-b"},
			TOPO_TASK: {} if topo is None else {"stdout": topo},
		}
		written = []
		db = SimpleNamespace(set_value=lambda *args: written.append(args), commit=lambda: None)
		machine = SimpleNamespace(name="mc-1", run_playbook=lambda playbook: ("PLAY-1", 0))
		module = "grove.infrastructure.doctype.machine.machine"
		with (
			patch("frappe.get_doc", return_value=machine),
			patch.object(frappe, "db", db),
			patch(f"{module}._scan_result", side_effect=lambda play, task_name=SCAN_TASK: outputs[task_name]),
			patch(f"{module}.reconcile_gpus"),
		):
			scan_machine_gpus("mc-1")
		return written

	def test_the_verdict_comes_off_the_topo_task(self):
		topo = "\tGPU0\tGPU1\nGPU0\t X \tNV4\nGPU1\tNV4\t X \n"
		self.assertEqual(self.scan(topo), [("Machine", "mc-1", "gpu_interconnect", "NVLink")])

	def test_a_topo_task_that_never_answered_blanks_it(self):
		self.assertEqual(self.scan(), [("Machine", "mc-1", "gpu_interconnect", "")])


class TestScanMessage(unittest.TestCase):
	def test_driver_mismatch_explains_the_cause(self):
		message = _scan_message({"stdout": "Failed to initialize NVML: Driver/library version mismatch"})
		self.assertIn("Failed to initialize NVML", message)
		self.assertIn("reboot", message)

	def test_falls_back_through_stderr_then_msg(self):
		self.assertEqual(_scan_message({"stderr": "nvidia-smi: not found"}), "nvidia-smi: not found")
		self.assertEqual(_scan_message({"msg": "non-zero return code"}), "non-zero return code")
		self.assertEqual(_scan_message({}), "nothing at all")


class TestParseInstanceStore(unittest.TestCase):
	def test_counts_disks_and_total(self):
		self.assertEqual(parse_instance_store(G6_12XLARGE), {"disks": 2, "total_gb": 1880})

	def test_sums_several_disk_groups(self):
		info = {
			"InstanceStorageInfo": {
				"Disks": [{"SizeInGB": 3750, "Count": 8}, {"SizeInGB": 940, "Count": 1}],
				"TotalSizeInGB": 30940,
			}
		}
		self.assertEqual(parse_instance_store(info), {"disks": 9, "total_gb": 30940})

	def test_ebs_only_type_is_zeros_not_a_keyerror(self):
		self.assertEqual(parse_instance_store({"InstanceType": "m7i.large"}), {"disks": 0, "total_gb": 0})


class TestParseGpus(unittest.TestCase):
	def test_expands_count_into_rows(self):
		gpus = parse_gpus(G6_12XLARGE)
		self.assertEqual([gpu["gpu_index"] for gpu in gpus], [0, 1, 2, 3])
		self.assertEqual(gpus[0]["gpu_model"], "L4")
		self.assertEqual(gpus[0]["device_id"], "0")

	def test_indexes_run_across_several_entries(self):
		info = {
			"GpuInfo": {
				"Gpus": [
					{"Name": "A", "Count": 2, "MemoryInfo": {"SizeInMiB": 16384}},
					{"Name": "B", "Count": 1, "MemoryInfo": {"SizeInMiB": 16384}},
				]
			}
		}
		gpus = parse_gpus(info)
		self.assertEqual([gpu["gpu_index"] for gpu in gpus], [0, 1, 2])
		# The placeholder id IS the slot: a mismatched one takes a neighbour's identity on the first scan.
		self.assertEqual([gpu["device_id"] for gpu in gpus], [str(gpu["gpu_index"]) for gpu in gpus])

	def test_cpu_only_type_has_no_gpus(self):
		self.assertEqual(parse_gpus({"InstanceType": "m7i.large"}), [])


class TestVramGbFromMib(unittest.TestCase):
	def test_rounds_half_up_not_bankers(self):
		"""23040 MiB is exactly 22.5 GiB; Python's round() is banker's and would say 22."""
		self.assertEqual(vram_gb_from_mib(23040), 23)

	def test_agrees_with_the_nvidia_smi_readings(self):
		for mib, gb in ((97887, 96), (81559, 80), (15360, 15)):
			self.assertEqual(vram_gb_from_mib(mib), gb)
			self.assertEqual(parse_nvidia_smi(f"0, card, {mib}, GPU-x")[0]["vram_gb"], gb)


class TestMachineStatus(unittest.TestCase):
	def test_maps_every_ec2_state(self):
		self.assertEqual(machine_status("pending"), "Pending")
		self.assertEqual(machine_status("running"), "Active")
		self.assertEqual(machine_status("stopping"), "Pending")
		self.assertEqual(machine_status("shutting-down"), "Pending")
		self.assertEqual(machine_status("stopped"), "Stopped")
		self.assertEqual(machine_status("terminated"), "Terminated")

	def test_unknown_state_falls_back(self):
		self.assertEqual(machine_status("hibernating"), "Pending")
		self.assertEqual(machine_status(None), "Pending")


class TestBuildIpPermission(unittest.TestCase):
	def test_cidr_rule(self):
		permission = build_ip_permission(
			{"protocol": "tcp", "from_port": 22, "to_port": 22, "cidr": "0.0.0.0/0"}
		)
		self.assertEqual(
			permission,
			{
				"IpProtocol": "tcp",
				"FromPort": 22,
				"ToPort": 22,
				"IpRanges": [{"CidrIp": "0.0.0.0/0"}],
			},
		)

	def test_a_single_address_rule(self):
		permission = build_ip_permission(
			{"protocol": "tcp", "from_port": 443, "to_port": 443, "cidr": "54.251.169.42/32"}
		)
		self.assertEqual(
			permission,
			{
				"IpProtocol": "tcp",
				"FromPort": 443,
				"ToPort": 443,
				"IpRanges": [{"CidrIp": "54.251.169.42/32"}],
			},
		)

	def test_source_group_rule(self):
		permission = build_ip_permission(
			{"protocol": "tcp", "from_port": 443, "to_port": 443, "source_group_id": "sg-proxy"}
		)
		self.assertEqual(
			permission,
			{
				"IpProtocol": "tcp",
				"FromPort": 443,
				"ToPort": 443,
				"UserIdGroupPairs": [{"GroupId": "sg-proxy"}],
			},
		)


class TestRootVolumeId(unittest.TestCase):
	def test_matches_root_device_by_name(self):
		instance = {
			"RootDeviceName": "/dev/sda1",
			"BlockDeviceMappings": [
				{"DeviceName": "/dev/sdb", "Ebs": {"VolumeId": "vol-data"}},
				{"DeviceName": "/dev/sda1", "Ebs": {"VolumeId": "vol-root"}},
			],
		}
		self.assertEqual(root_volume_id(instance), "vol-root")

	def test_no_matching_mapping_is_none(self):
		instance = {"RootDeviceName": "/dev/sda1", "BlockDeviceMappings": []}
		self.assertIsNone(root_volume_id(instance))

	def test_missing_keys_is_none(self):
		self.assertIsNone(root_volume_id({}))


class TestCloudConfig(unittest.TestCase):
	def test_grants_root_a_real_login_not_just_the_key(self):
		config = cloud_config("ssh-ed25519 AAAA one")
		self.assertIn("disable_root: false", config, "key present but root shell still blocked")

	def test_lists_every_key(self):
		config = cloud_config("ssh-ed25519 AAAA one\nssh-ed25519 AAAA two")
		self.assertIn("  - ssh-ed25519 AAAA one", config)
		self.assertIn("  - ssh-ed25519 AAAA two", config)

	def test_no_keys_is_empty(self):
		self.assertEqual(cloud_config(""), "")


class TestResizeRootVolume(unittest.TestCase):
	"""EBS reports `optimizing` once the new size is already usable, with rebalancing that can run
	for hours behind it — waiting for `completed` would block the job on work the filesystem does
	not need."""

	def client(self, states):
		"""An EC2Client whose volume modification reports `states` in order, one per poll."""
		reported = iter(states)
		client = EC2Client.__new__(EC2Client)
		client.region = "ap-south-1"
		client.calls = []
		client.ec2 = SimpleNamespace(
			describe_instances=lambda **kw: {
				"Reservations": [
					{
						"Instances": [
							{
								"RootDeviceName": "/dev/sda1",
								"BlockDeviceMappings": [
									{"DeviceName": "/dev/sda1", "Ebs": {"VolumeId": "vol-1"}}
								],
							}
						]
					}
				]
			},
			modify_volume=lambda **kw: client.calls.append(kw) or {},
			describe_volumes_modifications=lambda **kw: {
				"VolumesModifications": [dict(next(reported), VolumeId="vol-1")]
			},
		)
		return client

	def resize(self, client, size_gb=150):
		return client.resize_root_volume("i-1", size_gb, poll_interval_sec=0)

	def test_optimizing_is_done_enough(self):
		client = self.client([{"ModificationState": "modifying"}, {"ModificationState": "optimizing"}])
		self.assertEqual(self.resize(client), 150)
		self.assertEqual(client.calls, [{"VolumeId": "vol-1", "Size": 150}])

	def test_completed_ends_the_poll_too(self):
		self.assertEqual(self.resize(self.client([{"ModificationState": "completed"}])), 150)

	def test_a_failed_modification_raises_with_the_reason(self):
		client = self.client([{"ModificationState": "failed", "StatusMessage": "quota exceeded"}])
		with self.assertRaises(AWSError) as caught:
			self.resize(client)
		self.assertIn("quota exceeded", str(caught.exception))

	def test_it_gives_up_rather_than_polling_forever(self):
		client = self.client([{"ModificationState": "modifying"}] * 50)
		with self.assertRaises(AWSError):
			client.resize_root_volume("i-1", 150, timeout_sec=0, poll_interval_sec=0)

	def test_an_instance_with_no_ebs_root_is_refused(self):
		client = self.client([{"ModificationState": "completed"}])
		client.ec2.describe_instances = lambda **kw: {
			"Reservations": [
				{
					"Instances": [
						{
							"RootDeviceName": "/dev/sda1",
							"BlockDeviceMappings": [],
						}
					]
				}
			]
		}
		with self.assertRaises(AWSError):
			self.resize(client)
		self.assertEqual(client.calls, [], "nothing is modified when there is no root volume")


class TestStaticIp(unittest.TestCase):
	"""An Elastic IP is what makes an address survive a Stop — AWS re-issues a different one on
	every Start otherwise, stranding every route pointing at the old address. It is billed while
	allocated, and AWS refuses to release one that is still attached."""

	def client(self, addresses):
		"""An EC2Client whose describe_addresses reports `addresses`, recording every call."""
		client = EC2Client.__new__(EC2Client)
		client.region = "ap-south-1"
		client.calls = []

		def record(name):
			return lambda **kw: client.calls.append((name, kw)) or {}

		client.ec2 = SimpleNamespace(
			allocate_address=lambda **kw: client.calls.append(("allocate_address", kw))
			or {"PublicIp": "13.1.1.1", "AllocationId": "eipalloc-1"},
			associate_address=record("associate_address"),
			describe_addresses=lambda **kw: {"Addresses": addresses},
			disassociate_address=record("disassociate_address"),
			release_address=record("release_address"),
		)
		return client

	def test_allocate_puts_the_address_on_the_instance(self):
		client = self.client([])
		self.assertEqual(
			client.allocate_static_ip("i-1"),
			{"public_ip": "13.1.1.1", "allocation_id": "eipalloc-1"},
		)
		self.assertIn(
			("associate_address", {"AllocationId": "eipalloc-1", "InstanceId": "i-1"}), client.calls
		)

	def test_an_attached_address_is_detached_before_release(self):
		client = self.client([{"AllocationId": "eipalloc-1", "AssociationId": "eipassoc-1"}])
		client.release_static_ip("eipalloc-1")
		self.assertEqual([name for name, _ in client.calls], ["disassociate_address", "release_address"])

	def test_a_free_address_is_released_straight_away(self):
		client = self.client([{"AllocationId": "eipalloc-1"}])
		client.release_static_ip("eipalloc-1")
		self.assertEqual([name for name, _ in client.calls], ["release_address"])


class TestSetInstanceType(unittest.TestCase):
	"""AWS changes a type only on a stopped instance, and the Machine's own facts about the type
	(architecture, bare metal, local disks) are read off the new one afterwards."""

	def client(self):
		client = EC2Client.__new__(EC2Client)
		client.region = "ap-south-1"
		client.calls = []
		client.ec2 = SimpleNamespace(
			modify_instance_attribute=lambda **kw: client.calls.append(("modify_instance_attribute", kw)),
		)
		return client

	def machine(self, status, client=None):
		doc = SimpleNamespace(
			name="gw1-ap-south-1",
			instance_id="i-1",
			status=status,
			cloud_client=client or self.client(),
			written={},
		)
		doc.require_instance = lambda: Machine.require_instance(doc)
		doc.db_set = lambda field, value, **kw: doc.written.update({field: value})
		doc.sync_instance_type = lambda c: doc.written.update({"synced_with": c})
		return doc

	def test_it_is_one_modify_call_on_the_instance(self):
		client = self.client()
		client.set_instance_type("i-1", "m7g.large")
		self.assertEqual(
			client.calls,
			[("modify_instance_attribute", {"InstanceId": "i-1", "InstanceType": {"Value": "m7g.large"}})],
		)

	def test_the_type_is_recorded_and_its_facts_re_read(self):
		doc = self.machine("Stopped")
		Machine.set_instance_type(doc, "m7g.large")
		self.assertEqual(doc.written, {"instance_type": "m7g.large", "synced_with": doc.cloud_client})
		self.assertEqual([name for name, _ in doc.cloud_client.calls], ["modify_instance_attribute"])

	def test_a_running_box_is_refused_before_aws_is_asked(self):
		doc = self.machine("Active")
		with (
			patch.object(frappe, "throw", side_effect=frappe.ValidationError),
			self.assertRaises(frappe.ValidationError),
		):
			Machine.set_instance_type(doc, "m7g.large")
		self.assertEqual(doc.cloud_client.calls, [])


class TestTerminationProtection(unittest.TestCase):
	"""AWS refuses to terminate a protected instance, but Grove releases the Elastic IP first, so
	the refusal has to come from Grove before anything is handed back."""

	def client(self, protected=False):
		client = EC2Client.__new__(EC2Client)
		client.region = "ap-south-1"
		client.calls = []
		client.ec2 = SimpleNamespace(
			describe_images=lambda **kw: {"Images": [{"RootDeviceName": "/dev/sda1"}]},
			run_instances=lambda **kw: client.calls.append(("run_instances", kw))
			or {"Instances": [{"InstanceId": "i-1"}]},
			modify_instance_attribute=lambda **kw: client.calls.append(("modify_instance_attribute", kw)),
			describe_instance_attribute=lambda **kw: {"DisableApiTermination": {"Value": protected}},
		)
		return client

	def test_a_launch_asks_for_it(self):
		client = self.client()
		client.run_instance("mc-1", "g6.xlarge", "ami-1", "", [], 100, termination_protection=1)
		_, body = client.calls[0]
		self.assertIs(body["DisableApiTermination"], True)

	def test_turning_it_off_sends_false(self):
		client = self.client()
		client.set_termination_protection("i-1", 0)
		self.assertEqual(
			client.calls,
			[("modify_instance_attribute", {"InstanceId": "i-1", "DisableApiTermination": {"Value": False}})],
		)

	def test_it_is_read_off_the_instance(self):
		self.assertTrue(self.client(protected=True).is_termination_protected("i-1"))
		self.assertFalse(self.client(protected=False).is_termination_protected("i-1"))

	def test_a_protected_box_keeps_its_ip_and_its_instance(self):
		calls = []
		client = SimpleNamespace(
			is_termination_protected=lambda instance_id: True,
			release_static_ip=lambda allocation_id: calls.append("release_static_ip"),
			terminate_instance=lambda instance_id: calls.append("terminate_instance"),
		)
		machine = SimpleNamespace(
			name="mc-1",
			instance_id="i-1",
			static_ip_allocation_id="eipalloc-1",
			cloud_client=client,
			require_instance=lambda: None,
		)
		with self.assertRaises(frappe.ValidationError):
			Machine.destroy_instance(machine)
		self.assertEqual(calls, [])


class TestLaunchResetsStatusOnFailure(IntegrationTestCase):
	"""A launch() failure must not strand a Machine at Pending forever — the UI offers no way
	out of that state once instance_id is blank but status says Pending."""

	def test_failure_before_instance_id_resets_to_draft(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-launch-failure",
				"machine_type": "Inference",
				"instance_type": "g6.12xlarge",
				"root_volume_gb": 100,
			}
		).insert(ignore_permissions=True)
		# launch() commits, ending the test's transaction, so the row outlives the rollback and
		# the cleanup delete has to be committed too.
		self.addCleanup(frappe.db.commit)
		self.addCleanup(machine.delete, ignore_permissions=True)

		self.assertEqual(machine.status, "Draft")
		with self.assertRaises(frappe.ValidationError):
			machine.launch()
		self.assertEqual(frappe.db.get_value("Machine", machine.name, "status"), "Draft")


class TestBaremetalMachine(IntegrationTestCase):
	"""Registering a box by hand must not get harder now that AWS fields exist."""

	def test_saves_with_no_cloud_provider(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-baremetal-01",
				"public_ip": "10.0.0.1",
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertFalse(machine.cloud_provider)
		self.assertIsNone(machine.network_doc, "no Network and no Cloud Provider default")

	def test_provision_throws_instead_of_reaching_boto3(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-baremetal-02",
				"public_ip": "10.0.0.2",
				"machine_type": "Inference",
				"instance_type": "g6.12xlarge",
				"root_volume_gb": 500,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			machine.provision()

	def test_dummy_network_does_not_wipe_manually_set_region(self):
		region = frappe.get_doc(
			{
				"doctype": "Region",
				"name": "test-baremetal-region",
				"label": "test-baremetal-region",
				"geography": make_test_geography(),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(region.delete, ignore_permissions=True)

		# Region is mandatory on Network now; a blank one is a row predating that.
		dummy_network = frappe.get_doc(
			{
				"doctype": "Network",
				"name": "test-baremetal-dummy-network",
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		self.addCleanup(dummy_network.delete, ignore_permissions=True)

		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-baremetal-03",
				"machine_type": "Inference",
				"region": region.name,
				"network": dummy_network.name,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.region, region.name, "a region-less Network must not clear it")


class TestLaunchLockedFields(IntegrationTestCase):
	"""A static IP is not locked at launch — it can be attached to a running box at any time, by
	button."""

	def machine(self, name, **fields):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": name,
				"machine_type": "Inference",
				**fields,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		return machine

	def test_static_ip_is_not_launch_locked(self):
		machine = self.machine("test-static-ip-unlocked", instance_id="i-456")
		machine.is_static_ip = 1
		machine.save(ignore_permissions=True)
		self.assertTrue(frappe.db.get_value("Machine", machine.name, "is_static_ip"))


class TestWhatTheServersMirrorFromTheirMachine(unittest.TestCase):
	"""Address and network are the Machine's. The server docs carry read-only copies, refreshed on
	their own save, which the Machine asks for whenever it is saved or its addresses move."""

	SERVERS = ("gateway_server", "ingress_server", "monitoring_agent", "inference_server", "gateway_store")

	def field(self, server, name):
		doc = json.loads((Path(__file__).resolve().parents[1] / server / f"{server}.json").read_text())
		return next(f for f in doc["fields"] if f["fieldname"] == name)

	def test_every_server_mirrors_the_private_ip_and_network(self):
		for server in self.SERVERS:
			for name in ("private_ip", "network"):
				with self.subTest(f"{server}.{name}"):
					field = self.field(server, name)
					self.assertEqual(f"machine.{name}", field["fetch_from"])
					self.assertEqual(1, field["read_only"])


class TestSyncDependentServers(IntegrationTestCase):
	"""A Machine going Terminated/Stopped/Pending must not leave its Proxy/Inference
	Server still claiming Active — that would be a lie about what's actually running."""

	def setUp(self):
		self.machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-sync-dependents",
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.machine.delete, ignore_permissions=True)

		self.inference_server = frappe.get_doc(
			{
				"doctype": "Inference Server",
				"name": "test-sync-dependents-inference",
				"machine": self.machine.name,
				"status": "Active",
				"data_path": "/opt/vllm",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.inference_server.delete, ignore_permissions=True)

		self.gateway_server = frappe.get_doc(
			{
				"doctype": "Gateway Server",
				"name": "test-sync-dependents-proxy",
				"machine": self.machine.name,
				"status": "Active",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.gateway_server.delete, ignore_permissions=True)

	def test_terminated_machine_breaks_active_servers(self):
		self.machine.status = "Terminated"
		self.machine.sync_dependent_servers()
		self.assertEqual(
			frappe.db.get_value("Inference Server", self.inference_server.name, "status"), "Terminated"
		)
		self.assertEqual(
			frappe.db.get_value("Gateway Server", self.gateway_server.name, "status"), "Terminated"
		)

	def test_stopped_machine_marks_servers_broken_not_terminated(self):
		"""Pending (stop() writes it)/Stopped: Start can still bring the box back — Broken,
		not Terminated."""
		self.machine.status = "Pending"
		self.machine.sync_dependent_servers()
		self.assertEqual(
			frappe.db.get_value("Inference Server", self.inference_server.name, "status"), "Broken"
		)

	def test_active_machine_leaves_servers_alone(self):
		self.machine.status = "Active"
		self.machine.sync_dependent_servers()
		self.assertEqual(
			frappe.db.get_value("Inference Server", self.inference_server.name, "status"), "Active"
		)

	def test_non_active_server_is_not_touched(self):
		"""Pending/Installing/Broken already say "not serving" — only Active can go stale."""
		frappe.db.set_value("Inference Server", self.inference_server.name, "status", "Pending")
		self.machine.status = "Terminated"
		self.machine.sync_dependent_servers()
		self.assertEqual(
			frappe.db.get_value("Inference Server", self.inference_server.name, "status"), "Pending"
		)


class TestServersFollowTheirMachine(IntegrationTestCase):
	"""A fetch runs only when the server is saved, so the Machine re-saves its servers."""

	def setUp(self):
		self.machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-servers-follow",
				"machine_type": "Inference",
				"public_ip": "203.0.113.7",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.machine.delete, ignore_permissions=True)
		self.server = frappe.get_doc(
			{
				"doctype": "Inference Server",
				"machine": self.machine.name,
				"status": "Active",
				"data_path": "/opt/vllm",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.server.delete, ignore_permissions=True)

	def mirrored(self, *fields):
		return frappe.db.get_value("Inference Server", self.server.name, fields)

	def test_a_saved_machine_reaches_its_server(self):
		self.machine.update({"public_ip": "203.0.113.8", "private_ip": "10.0.0.8", "is_static_ip": 1})
		self.machine.save(ignore_permissions=True)
		self.assertEqual(
			("203.0.113.8", "10.0.0.8", 1), self.mirrored("machine_ip", "private_ip", "is_static_ip")
		)

	def test_an_address_written_past_the_hooks_reaches_it_on_the_call(self):
		"""Start, Sync and a launch write with db_set, which fires no on_update."""
		self.machine.db_set("public_ip", "203.0.113.9")
		self.machine.sync_servers()
		self.assertEqual("203.0.113.9", self.mirrored("machine_ip"))

	def test_an_attached_static_ip_reaches_a_gateway(self):
		gateway = frappe.get_doc(
			{
				"doctype": "Gateway Server",
				"name": "test-servers-follow-gateway",
				"machine": self.machine.name,
				"status": "Active",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(gateway.delete, ignore_permissions=True)
		self.machine.db_set("instance_id", "i-1")
		address = {"public_ip": "198.51.100.4", "allocation_id": "eipalloc-1"}
		client = SimpleNamespace(allocate_static_ip=lambda instance_id: address)
		with patch.object(Machine, "cloud_client", client), patch.object(frappe.db, "commit"):
			self.machine.attach_static_ip()
		self.assertEqual(
			("198.51.100.4", 1),
			frappe.db.get_value("Gateway Server", gateway.name, ["public_ip", "is_static_ip"]),
		)

	def test_a_terminated_server_keeps_the_address_it_went_with(self):
		frappe.db.set_value("Inference Server", self.server.name, "status", "Terminated")
		self.machine.public_ip = ""
		self.machine.save(ignore_permissions=True)
		self.assertEqual("203.0.113.7", self.mirrored("machine_ip"))

	def test_a_start_ends_on_the_servers(self):
		calls = []
		ready = {"public_ip": "203.0.113.9", "private_ip": "10.0.0.9", "status": "Active"}
		machine = SimpleNamespace(
			instance_id="i-1",
			boot_timeout_sec=1,
			cloud_client=SimpleNamespace(
				start_instance=lambda instance_id: None,
				poll_instance_ready=lambda instance_id, timeout_sec: ready,
			),
			db_set=lambda values, commit=False: calls.append(values),
			sync_servers=lambda: calls.append("sync_servers"),
		)
		Machine.resume(machine)
		self.assertEqual([ready, "sync_servers"], calls)


class TestNetworkResolution(IntegrationTestCase):
	def setUp(self):
		self.region_a = frappe.get_doc(
			{
				"doctype": "Region",
				"name": "test-region-a",
				"label": "test-region-a",
				"geography": make_test_geography(),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.region_a.delete, ignore_permissions=True)

		self.region_b = frappe.get_doc(
			{
				"doctype": "Region",
				"name": "test-region-b",
				"label": "test-region-b",
				"geography": make_test_geography(),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.region_b.delete, ignore_permissions=True)

		self.provider = frappe.get_doc(
			{
				"doctype": "Cloud Provider",
				"name": "test-network-provider",
				"provider_type": "aws",
				"api_key": "dummy-secret",
				"access_key_id": "dummy-key",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.provider.delete, ignore_permissions=True)

		self.network = frappe.get_doc(
			{
				"doctype": "Network",
				"name": "test-network",
				"cloud_provider": self.provider.name,
				"region": self.region_b.name,
				"subnet_id": "subnet-x",
				"proxy_security_group_ids": "sg-proxy",
				"inference_security_group_ids": "sg-inference",
				"store_security_group_ids": "sg-store",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.network.delete, ignore_permissions=True)

	def test_network_doc_resolves_the_linked_network(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-link",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.network_doc.name, self.network.name)

	def test_region_derived_from_network(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-region",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"region": self.region_a.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.region, self.region_b.name, "Network's region wins over the typed one")

	def test_proxy_role_picks_proxy_security_groups(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-proxy",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Gateway",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.get_security_group_ids(machine.network_doc), ["sg-proxy"])

	def test_inference_role_picks_inference_security_groups(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-inference",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.get_security_group_ids(machine.network_doc), ["sg-inference"])

	def test_monitoring_agent_role_picks_inference_security_groups(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-agent",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Monitoring Agent",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.get_security_group_ids(machine.network_doc), ["sg-inference"])

	def test_gateway_store_role_picks_store_security_groups(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-store",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Gateway Store",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.get_security_group_ids(machine.network_doc), ["sg-store"])

	def test_no_role_set_throws_when_network_present(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-missing",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
			}
		)
		with self.assertRaises(frappe.ValidationError):
			machine.get_security_group_ids(machine.network_doc)

	def test_no_network_is_empty_list_regardless_of_role(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-role-no-network",
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.get_security_group_ids(None), [])

	def test_region_code_throws_when_no_region(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-no-region",
				"cloud_provider": self.provider.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			machine.region_code

	def test_resolved_machine_image_prefers_the_machines_own(self):
		self.network.db_set("machine_image", "ami-network-default")
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-image-own",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_image": "ami-machine-own",
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.resolved_machine_image, "ami-machine-own")

	def test_resolved_machine_image_falls_back_to_network(self):
		self.network.db_set("machine_image", "ami-network-default")
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-image-fallback",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		self.assertEqual(machine.resolved_machine_image, "ami-network-default")

	def test_resolved_machine_image_throws_when_neither_set(self):
		machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-net-image-missing",
				"cloud_provider": self.provider.name,
				"network": self.network.name,
				"machine_type": "Inference",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(machine.delete, ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			machine.resolved_machine_image


class TestTerminatingABareMetalBox(IntegrationTestCase):
	"""A box with no Cloud Provider has nothing to destroy, so Terminate only retires rows."""

	def setUp(self):
		self.machine = frappe.get_doc(
			{
				"doctype": "Machine",
				"name": "test-bare-metal-terminate",
				"machine_type": "Inference",
				"public_ip": "203.0.113.7",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.machine.delete, ignore_permissions=True)
		self.server = frappe.get_doc(
			{
				"doctype": "Inference Server",
				"machine": self.machine.name,
				"status": "Active",
				"data_path": "/opt/vllm",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(self.server.delete, ignore_permissions=True)

	def test_it_retires_the_box_and_its_server_without_a_provider(self):
		with patch.object(Machine, "cloud_client", side_effect=AssertionError("no provider to call")):
			self.machine.terminate()
		self.assertEqual(
			frappe.db.get_value("Machine", self.machine.name, ["status", "public_ip"]), ("Terminated", "")
		)
		self.assertEqual(frappe.db.get_value("Inference Server", self.server.name, "status"), "Terminated")

	def test_a_server_still_knows_its_address_when_it_drops_its_records(self):
		"""Cleared first, the address arrives blank and the DNS record is never deleted."""
		seen = []
		with patch.object(InferenceServer, "on_update", lambda server: seen.append(server.machine_ip)):
			self.machine.terminate()
		self.assertEqual(seen, ["203.0.113.7"])

	def test_a_cloud_box_never_launched_still_refuses(self):
		self.machine.cloud_provider = "aws"
		with self.assertRaises(frappe.ValidationError):
			self.machine.terminate()
		self.assertEqual(frappe.db.get_value("Machine", self.machine.name, "status"), self.machine.status)


if __name__ == "__main__":
	unittest.main()


class TestTerminatingABoxTakesItsServersWithIt(unittest.TestCase):
	"""The write has to go THROUGH the document: db.set_value skips validate and on_update, so a
	Terminated gateway never ran remove_dns_records, and terminating a box left a Route53 multivalue
	row pointing at an instance that no longer existed.
	"""

	def cascade(self, status="Terminated", dependents=None, failing=None):
		dependents = dependents or {"Gateway Server": ["gw-1"]}
		saved, logged, rollbacks = [], [], []

		class FakeDoc:
			def __init__(self, doctype, name):
				self.doctype, self.name, self.status = doctype, name, None

			def save(self, ignore_permissions=False):
				if (self.doctype, self.name) == failing:
					raise frappe.ValidationError("that box will not validate")
				saved.append((self.doctype, self.name, self.status, ignore_permissions))

		machine = SimpleNamespace(name="mc-1", status=status)
		machine.save_dependent = lambda dt, n, s: Machine.save_dependent(machine, dt, n, s)

		with (
			patch("frappe.get_all", side_effect=lambda dt, **kw: dependents.get(dt, [])),
			patch("frappe.get_doc", side_effect=FakeDoc),
			patch("frappe.log_error", side_effect=lambda title: logged.append(title)),
			patch.object(
				frappe,
				"db",
				SimpleNamespace(savepoint=lambda name: None, rollback=lambda **kw: rollbacks.append(kw)),
			),
		):
			Machine.sync_dependent_servers(machine)
		return saved, logged, rollbacks

	def test_it_saves_rather_than_writing_the_column(self):
		saved, _, _ = self.cascade()
		self.assertEqual([("Gateway Server", "gw-1", "Terminated", True)], saved)

	def test_an_ingress_is_not_forgotten(self):
		saved, _, _ = self.cascade(dependents={"Ingress Server": ["ing-1"]})
		self.assertEqual([("Ingress Server", "ing-1", "Terminated", True)], saved)

	def test_every_dependent_kind_is_covered(self):
		saved, _, _ = self.cascade(
			dependents={
				"Gateway Server": ["gw-1"],
				"Ingress Server": ["ing-1"],
				"Inference Server": ["inf-1"],
				"Monitoring Agent": ["ma-1"],
				"Gateway Store": ["store-1"],
			}
		)
		self.assertEqual(
			{"Gateway Server", "Ingress Server", "Inference Server", "Monitoring Agent", "Gateway Store"},
			{doctype for doctype, _, _, _ in saved},
		)

	def test_a_stopped_box_marks_its_servers_broken_not_terminated(self):
		saved, _, _ = self.cascade(status="Stopped")
		self.assertEqual("Broken", saved[0][2])

	def test_a_running_box_changes_nothing(self):
		saved, _, _ = self.cascade(status="Active")
		self.assertEqual([], saved)

	def test_one_dependent_that_will_not_save_does_not_take_the_rest_with_it(self):
		"""save() runs validate, so a dependent that fails validation for some unrelated reason
		would otherwise abort the termination halfway — leaving the machine gone and its siblings
		still claiming to be Active."""
		saved, logged, rollbacks = self.cascade(
			dependents={"Gateway Server": ["gw-bad", "gw-good"]},
			failing=("Gateway Server", "gw-bad"),
		)
		self.assertEqual([("Gateway Server", "gw-good", "Terminated", True)], saved)
		self.assertEqual(1, len(logged))
		self.assertIn("Gateway Server gw-bad", logged[0])
		self.assertEqual([{"save_point": "save_dependent"}], rollbacks)
