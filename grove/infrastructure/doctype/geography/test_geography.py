# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""A Geography's endpoint is a name the fleet certificate covers, and one DNS set names it. Pure — the
docs are stubs, so no site."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from grove.grove.doctype.model_provider.model_provider import ModelProvider
from grove.infrastructure.doctype.geography.geography import Geography
from grove.infrastructure.doctype.machine.machine import Machine
from grove.infrastructure.doctype.region.region import Region
from grove.infrastructure.server import Server

ZONE = "grove.example.com"


def make_test_geography(name="test"):
	"""The Geography site-backed tests put their regions and vendors in."""
	if not frappe.db.exists("Geography", name):
		geography = {
			"doctype": "Geography",
			"__newname": name,
			"fleet_zone": f"{name}.grove.localhost",
			"endpoint": f"api.{name}.grove.localhost",
		}
		frappe.get_doc(geography).insert(ignore_permissions=True)
	# A Grove API Key needs a geography; on a site with no default, the test one is it.
	default = frappe.db.get_value("Geography", {"is_default": 1})
	if not default:
		frappe.db.set_value("Geography", name, "is_default", 1)
	# The catalog seeds the default blank, and a key is minted only where it has an endpoint.
	elif not frappe.db.get_value("Geography", default, "endpoint"):
		frappe.db.set_value("Geography", default, "endpoint", f"api.{default.lower()}.grove.localhost")
	return name


def validate(endpoint, zone=ZONE, before=None, gateways=(), is_being_moved=False):
	"""Run both name checks on a stub; `before` is the saved doc, as get_doc_before_save returns it."""
	doc = SimpleNamespace(
		endpoint=endpoint,
		fleet_zone=zone,
		is_being_moved=is_being_moved,
		get_doc_before_save=lambda: before,
		gateways=lambda: list(gateways),
	)
	doc.get = lambda field: getattr(doc, field)
	doc.set = lambda field, value: setattr(doc, field, value)
	with patch("frappe.throw", side_effect=frappe.ValidationError):
		Geography.validate_names(doc)
		Geography.validate_fixed_names(doc)
	return doc


def saved(endpoint="eu.grove.example.com", zone=ZONE):
	return frappe._dict(endpoint=endpoint, fleet_zone=zone)


class TestItsNames(unittest.TestCase):
	def test_one_label_under_its_zone_passes(self):
		doc = validate(" eu.grove.example.com ", zone=" grove.example.com ")
		self.assertEqual((doc.endpoint, doc.fleet_zone), ("eu.grove.example.com", "grove.example.com"))

	def test_a_url_is_not_a_hostname(self):
		for endpoint in (
			"https://eu.grove.example.com",
			"eu.grove.example.com/v1",
			"eu.grove.example.com:443",
		):
			with self.subTest(endpoint), self.assertRaises(frappe.ValidationError):
				validate(endpoint)
		with self.assertRaises(frappe.ValidationError):
			validate("eu.grove.example.com", zone="https://grove.example.com")

	def test_the_zone_apex_and_a_blank_endpoint_pass(self):
		"""Only the shape is checked: the catalog seeds a geography blank, and the certificate covers the apex."""
		validate("grove.example.com")
		validate("")

	def test_with_no_zone_any_hostname_passes(self):
		validate("api.eu.grove.example.com", zone="")

	def test_neither_moves_while_a_gateway_answers_at_it(self):
		live = ["gw1-eu-central-1"]
		for before, endpoint, zone in (
			(saved(), "eu2.grove.example.com", ZONE),
			(saved(endpoint="eu.old.example.com", zone="old.example.com"), "eu.grove.example.com", ZONE),
		):
			with self.subTest(before), self.assertRaises(frappe.ValidationError):
				validate(endpoint, zone=zone, before=before, gateways=live)
		validate("eu2.grove.example.com", before=saved())

	def test_a_first_zone_is_how_a_live_geography_moves_to_tls(self):
		validate("eu.grove.example.com", before=saved(zone=None), gateways=["gw1-eu-central-1"])

	def test_a_running_move_naming_the_new_values_changes_them_with_a_gateway_live(self):
		before = saved(endpoint="old.example.com", zone="old.example.com")
		validate(ZONE, before=before, gateways=["gw1"], is_being_moved=True)

	def being_moved(self, move):
		"""`move` is the Grove Job the lookup finds; → the answer and what was looked up."""
		asked = []
		doc = SimpleNamespace(doctype="Geography", name="in", fleet_zone=ZONE, endpoint=f"api.{ZONE}")
		doc.get_move = lambda *statuses: Geography.get_move(doc, *statuses)
		database = SimpleNamespace(get_value=lambda *args, **kwargs: asked.append(args) or move)
		with patch.object(frappe, "db", database):
			return Geography.is_being_moved.fget(doc), asked

	def test_a_move_is_one_that_is_running_on_this_geography_to_these_names(self):
		arguments = frappe.as_json({"fleet_zone": ZONE, "endpoint": f"api.{ZONE}"})
		is_moving, asked = self.being_moved(frappe._dict(name="job-1", arguments=arguments))
		self.assertTrue(is_moving)
		self.assertEqual(
			asked[0][:2],
			(
				"Grove Job",
				{
					"job_type": "Geography Endpoint Move",
					"reference_doctype": "Geography",
					"reference_name": "in",
					"status": ("in", ("Running",)),
				},
			),
		)

	def test_no_move_or_one_to_other_names_is_not_this_move(self):
		elsewhere = frappe.as_json({"fleet_zone": ZONE, "endpoint": f"llm.{ZONE}"})
		for move in (None, frappe._dict(name="job-1", arguments=elsewhere)):
			self.assertFalse(self.being_moved(move)[0])


def endpoint_row(endpoint, hosted_zone=ZONE, is_primary=0):
	return SimpleNamespace(endpoint=endpoint, hosted_zone=hosted_zone, is_primary=is_primary)


def with_rows(endpoint, zone=ZONE, rows=()):
	"""A Geography reduced to its names and its Endpoints table, appending as a Document does."""
	doc = SimpleNamespace(endpoint=endpoint, fleet_zone=zone, endpoints=list(rows))

	def append(field, values):
		doc.endpoints.append(endpoint_row(None, None))
		return doc.endpoints[-1]

	doc.append = append
	Geography.set_primary_row(doc)
	return [(row.endpoint, row.hosted_zone, row.is_primary) for row in doc.endpoints]


class TestItsPrimaryRow(unittest.TestCase):
	"""Endpoint owns which row is ticked, so every reader of the field and the table agree."""

	def test_a_geography_saved_before_the_table_gets_its_row(self):
		self.assertEqual(with_rows("eu.grove.example.com"), [("eu.grove.example.com", ZONE, 1)])

	def test_the_row_equal_to_the_endpoint_is_the_only_one_ticked(self):
		rows = [endpoint_row("old.example.com", "old.example.com", is_primary=1), endpoint_row(ZONE, None)]
		self.assertEqual(
			with_rows(ZONE, rows=rows), [("old.example.com", "old.example.com", 0), (ZONE, ZONE, 1)]
		)

	def test_a_typed_change_rewrites_the_ticked_row(self):
		rows = [endpoint_row("eu.grove.example.com", is_primary=1)]
		self.assertEqual(with_rows("eu2.grove.example.com", rows=rows), [("eu2.grove.example.com", ZONE, 1)])

	def test_the_primary_lives_in_the_fleet_zone(self):
		rows = [endpoint_row("eu.grove.example.com", "stale.example.com", is_primary=1)]
		self.assertEqual(with_rows("eu.grove.example.com", rows=rows), [("eu.grove.example.com", ZONE, 1)])

	def test_a_blank_endpoint_has_no_row(self):
		self.assertEqual(with_rows(""), [])


class TestTlsVariables(unittest.TestCase):
	"""What every box here is handed. The key is read through get_password, not off the field: it is
	stored encrypted, and the raw column holds ciphertext nginx cannot load."""

	def variables(self, **fields):
		doc = SimpleNamespace(
			**{
				"fleet_zone": ZONE,
				"fleet_tls_cert": "cert-pem",
				"get_password": lambda field, raise_exception=True: "key-pem",
				**fields,
			}
		)
		return Geography.tls_variables.fget(doc)

	def test_it_carries_the_zone_and_the_certificate(self):
		self.assertEqual(
			self.variables(), {"fleet_zone": ZONE, "fleet_tls_cert": "cert-pem", "fleet_tls_key": "key-pem"}
		)

	def test_nothing_is_none(self):
		blank = self.variables(
			fleet_zone=None, fleet_tls_cert=None, get_password=lambda field, raise_exception=True: None
		)
		self.assertEqual(set(blank.values()), {""})


class TestARegionsGeography(unittest.TestCase):
	def validate(self, is_new=False, changed=True, boxes=()):
		doc = SimpleNamespace(
			name="eu-central-1",
			is_new=lambda: is_new,
			has_value_changed=lambda field: changed,
			get=lambda field: None,
		)
		with (
			patch.object(frappe, "db", SimpleNamespace(exists=lambda doctype, filters: doctype in boxes)),
			patch("frappe.throw", side_effect=frappe.ValidationError),
		):
			Region.validate(doc)

	def test_it_is_fixed_once_a_box_is_in_the_region(self):
		for doctype in ("Network", "Machine"):
			with self.subTest(doctype), self.assertRaises(frappe.ValidationError):
				self.validate(boxes=[doctype])

	def test_an_empty_region_can_move(self):
		self.validate()
		self.validate(is_new=True, boxes=["Machine"])


class TestWhoCarriesAGeography(unittest.TestCase):
	def test_a_machine_takes_its_regions_after_the_network_sets_it(self):
		"""Link fetching runs before validate, so fetch_from would read the region from before the save."""
		values = {
			("Network", "net-1", "region"): "eu-central-1",
			("Region", "eu-central-1", "geography"): "eu",
		}
		doc = SimpleNamespace(network="net-1", region=None, geography=None)
		doc.set_region_from_network = lambda: Machine.set_region_from_network(doc)
		with patch.object(frappe, "db", SimpleNamespace(get_value=lambda *key: values[key])):
			Machine.validate(doc)
		self.assertEqual(("eu-central-1", "eu"), (doc.region, doc.geography))

	def test_a_vendor_must_name_where_it_processes(self):
		def validate(**fields):
			doc = SimpleNamespace(
				**{
					"name": "a1b2",
					"provider_name": "openai",
					"base_url": None,
					"anthropic_base_url": None,
					"geography": None,
					"is_self_hosted": 0,
					"validate_self_hosted": lambda: None,
					"validate_siblings": lambda: None,
					"validate_extra_headers": lambda: None,
					**fields,
				}
			)
			with patch("frappe.throw", side_effect=frappe.ValidationError):
				ModelProvider.validate(doc)

		with self.assertRaises(frappe.ValidationError):
			validate(anthropic_base_url="https://bedrock-runtime.eu-central-1.amazonaws.com/anthropic")
		with self.assertRaises(frappe.ValidationError):
			validate()
		validate(base_url="https://eu.api.openai.com/v1", geography="eu")
		validate(is_self_hosted=1)


class TestAServerNamedWithItsDomain(unittest.TestCase):
	"""Gated in autoname, after the name exists: frappe runs before_insert with a generated one
	still blank."""

	def insert(self, name=None, machine=None, zone=ZONE):
		doc = Server.__new__(type("Named", (Server,), {}))
		doc.__dict__.update(doctype="Gateway Server", geography="in", machine=machine, _chosen_name=name)
		with (
			patch.object(frappe, "db", SimpleNamespace(get_value=lambda *key: zone)),
			patch("frappe.throw", side_effect=frappe.ValidationError),
		):
			Server.autoname(doc)
		return doc.name

	def test_a_label_or_a_label_under_its_own_zone_is_accepted(self):
		self.insert("gw2-ap-south-1")
		self.insert(f"gw2-ap-south-1.{ZONE}")

	def test_any_other_domain_is_refused(self):
		for name, zone in (("gw2.other.example.com", ZONE), (f"gw2.{ZONE}", ""), (f"gw_2.{ZONE}", ZONE)):
			with self.subTest(name), self.assertRaises(frappe.ValidationError):
				self.insert(name, zone=zone)

	def test_a_name_generated_off_the_machine_is_gated_once_it_exists(self):
		self.assertEqual(self.insert(machine=f"store1-ap-south-1.{ZONE}"), f"store1-ap-south-1.{ZONE}")
		with self.assertRaises(frappe.ValidationError):
			self.insert(machine="store1.other.example.com")


if __name__ == "__main__":
	unittest.main()
