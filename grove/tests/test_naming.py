# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""The name is not a label, it is infrastructure: a Gateway Server's and an Ingress Server's name IS
its record under the fleet zone, so it has to stay one DNS label."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from grove.infrastructure.doctype.machine.machine import NAME_PREFIX, Machine
from grove.naming import next_machine_name, next_replica_name, rezone, short_name
from grove.utils import is_label, slugify

ZONE = "grove.example.com"


class FakeSeries:
	"""Stands in for tabSeries: one climbing counter per key, which is the whole contract."""

	def __init__(self):
		self.current = {}

	def __call__(self, key, digits):
		self.current[key] = self.current.get(key, 0) + 1
		return ("%0" + str(digits) + "d") % self.current[key]


def name(series, region="ap-south-1", prefix="gw"):
	return next_machine_name(prefix, region, counter=series)


class TestServerNaming(unittest.TestCase):
	def setUp(self):
		self.series = FakeSeries()

	def test_the_first_server_in_a_region_is_one(self):
		self.assertEqual(name(self.series), "gw1-ap-south-1")

	def test_the_next_one_counts_up(self):
		self.assertEqual(
			[name(self.series) for _ in range(3)],
			["gw1-ap-south-1", "gw2-ap-south-1", "gw3-ap-south-1"],
		)

	def test_each_region_counts_on_its_own(self):
		self.assertEqual(name(self.series, region="ap-south-1"), "gw1-ap-south-1")
		self.assertEqual(name(self.series, region="us-east-1"), "gw1-us-east-1")
		self.assertEqual(name(self.series, region="ap-south-1"), "gw2-ap-south-1")
		self.assertEqual(name(self.series, region="us-east-1"), "gw2-us-east-1")

	def test_each_kind_of_server_counts_on_its_own(self):
		self.assertEqual(name(self.series, prefix="gw"), "gw1-ap-south-1")
		self.assertEqual(name(self.series, prefix="ing"), "ing1-ap-south-1")
		self.assertEqual(name(self.series, prefix="inf"), "inf1-ap-south-1")

	def test_a_box_with_no_region_gets_no_suffix(self):
		self.assertEqual(name(self.series, region=""), "gw1")
		self.assertEqual(name(self.series, region=""), "gw2")

	def test_a_regionless_name_counts_apart_from_a_region(self):
		self.assertEqual(name(self.series, region=""), "gw1")
		self.assertEqual(name(self.series), "gw1-ap-south-1")

	def test_the_number_is_asked_for_not_derived_from_what_exists(self):
		self.assertEqual(name(self.series), "gw1-ap-south-1")
		self.series.current["gw-ap-south-1-"] = 7
		self.assertEqual(name(self.series), "gw8-ap-south-1")

	def test_the_series_key_is_scoped_and_looks_like_frappes_own(self):
		name(self.series, prefix="ing", region="us-east-1")
		self.assertEqual(list(self.series.current), ["ing-us-east-1-"])

	def test_every_prefix_produces_a_usable_name(self):
		for prefix in NAME_PREFIX.values():
			with self.subTest(prefix):
				generated = name(FakeSeries(), prefix=prefix)
				self.assertTrue(generated.startswith(prefix))
				self.assertTrue(is_label(generated), generated)

	def test_a_region_that_is_not_a_label_is_slugged_into_one(self):
		self.assertEqual(name(self.series, region="AP South 1"), "gw1-ap-south-1")

	def test_a_box_in_a_zone_is_named_for_its_whole_hostname(self):
		self.assertEqual(
			next_machine_name("gw", "ap-south-1", ZONE, counter=self.series), f"gw1-ap-south-1.{ZONE}"
		)
		self.assertEqual(name(self.series), "gw2-ap-south-1")

	def test_the_short_name_is_the_first_label(self):
		self.assertEqual(short_name(f"gw1-ap-south-1.{ZONE}"), "gw1-ap-south-1")
		self.assertEqual(short_name("gw1-ap-south-1"), "gw1-ap-south-1")
		self.assertTrue(is_label(short_name(f"gw1-ap-south-1.{ZONE}")))


class TestAMachineIsNamedByWhatItBacks(unittest.TestCase):
	def generated(self, zone="", **fields):
		"""What the Machine asks next_machine_name for: its prefix, region and its Geography's zone."""
		machine = SimpleNamespace(**{"machine_type": "Inference", "region": "ap-south-1", **fields})
		values = {("Region", "ap-south-1", "geography"): "in"}
		with (
			patch("grove.infrastructure.doctype.machine.machine.next_machine_name", lambda *args: args),
			patch("grove.infrastructure.doctype.machine.machine.get_fleet_zone", {"in": zone}.get),
			patch.object(frappe, "db", SimpleNamespace(get_value=lambda *key: values[key])),
			patch.object(frappe, "throw", side_effect=ValueError),
		):
			return Machine.get_generated_name(machine)

	def test_the_type_picks_the_prefix(self):
		self.assertEqual(self.generated()[0], "inf")

	def test_its_geographys_zone_is_its_domain(self):
		self.assertEqual(self.generated(zone=ZONE), ("inf", "ap-south-1", ZONE))

	def test_a_machine_with_no_type_cannot_be_named(self):
		with self.assertRaises(ValueError):
			self.generated(machine_type="")


class TestDeploymentNaming(unittest.TestCase):
	"""The name is what a list row reads as AND the engine's container name (`vllm-<name>`), so it
	has to say model, region and box, and stay one safe token."""

	def setUp(self):
		self.series = FakeSeries()

	def name(self, model="frappe/qwen3-8b", server="inf3-ap-south-1", region="ap-south-1"):
		return next_replica_name(model, server, region, counter=self.series)

	def test_the_name_says_what_where_and_which_box(self):
		self.assertEqual(self.name(), "qwen3-8b-ap-south-1-inf3-00001")

	def test_the_provider_prefix_is_not_repeated(self):
		self.assertEqual(self.name(model="acme/llama-3.1-8b"), "llama-3.1-8b-ap-south-1-inf3-00001")

	def test_the_box_keeps_only_its_own_part_of_its_name(self):
		self.assertEqual(
			self.name(server="inf12-us-east-1", region="us-east-1"), "qwen3-8b-us-east-1-inf12-00001"
		)

	def test_a_region_code_goes_in_as_the_provider_writes_it(self):
		for region in ("asia-south1", "southeastasia", "EU-RO-1"):
			with self.subTest(region):
				self.assertIn(slugify(region), self.name(region=region))

	def test_a_colo_box_in_no_region_simply_has_no_region_part(self):
		self.assertEqual(self.name(server="inf1", region=None), "qwen3-8b-inf1-00001")

	def test_the_number_is_what_keeps_two_of_the_same_apart(self):
		self.assertEqual(
			[self.name(), self.name()],
			["qwen3-8b-ap-south-1-inf3-00001", "qwen3-8b-ap-south-1-inf3-00002"],
		)

	def test_every_deployment_counts_on_the_old_md_series(self):
		self.name()
		self.name(model="frappe/llama-70b", server="inf9-us-east-1", region="us-east-1")
		self.assertEqual(list(self.series.current), ["MD-"])

	def test_the_name_is_safe_as_a_container_name(self):
		generated = self.name(model="acme/Qwen3.5 Coder")
		self.assertEqual(generated, "qwen3.5-coder-ap-south-1-inf3-00001")
		self.assertRegex(generated, r"^[a-z0-9._-]+$")


class TestANameUnderANewZone(unittest.TestCase):
	"""A geography that moves zones renames the docs named under the old one, and only those."""

	def test_a_name_under_the_former_zone_keeps_its_label(self):
		self.assertEqual(
			rezone(f"store2-ap-south-1.{ZONE}", ZONE, "new.example.com"),
			"store2-ap-south-1.new.example.com",
		)

	def test_a_label_and_a_name_under_another_zone_stay(self):
		for name in ("gw1-ap-south-1", "gw1-ap-south-1.new.example.com", "", None):
			with self.subTest(name):
				self.assertEqual(rezone(name, ZONE, "new.example.com"), name)

	def test_with_no_former_zone_nothing_is_renamed(self):
		for name in ("gw1-ap-south-1", f"gw1-ap-south-1.{ZONE}"):
			with self.subTest(name):
				self.assertEqual(rezone(name, "", "new.example.com"), name)


if __name__ == "__main__":
	unittest.main()
