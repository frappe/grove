# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""A geography moved under a new zone and endpoint with its gateways live. The endpoint it left stays a
row, answering with the same gateways and listed on the certificate, until it is removed; the boxes'
old names go as each box lands on its new one. Pure — boto3 is a fake and the docs are stubs, so no
site and no network."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import requests

from grove.infrastructure import fleet, tls
from grove.infrastructure.cloud_provider.dns import NO_ZONE, Route53Error, a_record, gateway_row
from grove.infrastructure.doctype.gateway_server.gateway_server import GatewayServer
from grove.infrastructure.doctype.geography.geography import Geography
from grove.infrastructure.fleet import FleetHost, NamedHost
from grove.tests.test_gateway_dns import FakeRoute53, client

OLD_ZONE = "staging.example.com"
OLD_HOST = OLD_ZONE
ZONE = "inference.example.com"
HOST = ZONE
GATEWAY = "gw1-ap-south-1"


def fake_route53(existing=(), zones=(OLD_ZONE, ZONE)):
	return FakeRoute53(
		zones=[
			{"Id": f"/hostedzone/Z-{zone}", "Name": f"{zone}.", "Config": {"PrivateZone": False}}
			for zone in zones
		],
		existing=list(existing),
	)


def listed(identifier, name=OLD_HOST, public_ip="203.0.113.7", **extra):
	"""A gateway's row as Route53 lists it back: the name with its trailing dot."""
	return {**gateway_row(f"{name}.", public_ip, identifier, "hc-1"), **extra}


def changes(batch):
	return [(change["Action"], change["ResourceRecordSet"]) for change in batch["ChangeBatch"]["Changes"]]


def route53(fake):
	"""Every Route53Client built inside talks to `fake`, on the DNS Provider's keys."""
	return (
		patch("boto3.client", return_value=fake),
		patch.object(tls, "dns_credentials", return_value=("key", "secret")),
	)


def endpoint_row(endpoint, hosted_zone, is_primary=0):
	return SimpleNamespace(endpoint=endpoint, hosted_zone=hosted_zone, is_primary=is_primary)


def geography(fleet_zone=OLD_ZONE, endpoint=OLD_HOST, rows=None, **fields):
	"""A Geography reduced to its names and its Endpoints table, carrying the real row methods."""
	rows = [endpoint_row(endpoint, fleet_zone, is_primary=1)] if rows is None else rows
	doc = SimpleNamespace(
		doctype="Geography",
		name="in",
		fleet_zone=fleet_zone,
		endpoint=endpoint,
		former_fleet_zone=None,
		endpoints=list(rows),
	)
	doc.__dict__.update(fields)

	def append(field, values):
		doc.endpoints.append(endpoint_row(None, None))
		return doc.endpoints[-1]

	doc.append = append
	doc.remove = doc.endpoints.remove
	for method in ("set_primary_row", "record_move", "check_movable", "check_new_names", "get_removable_row"):
		setattr(doc, method, getattr(Geography, method).__get__(doc))
	return doc


def moved():
	"""As Move Names leaves it: the new endpoint the primary, the old one a row."""
	return geography(ZONE, HOST, rows=[endpoint_row(OLD_HOST, OLD_ZONE), endpoint_row(HOST, ZONE, 1)])


def table(doc):
	return [(row.endpoint, row.hosted_zone, row.is_primary) for row in doc.endpoints]


class TestReplacingAnEndpointsRows(unittest.TestCase):
	"""One change batch, so the endpoint never resolves to nothing in between."""

	def replace(self, existing, rows):
		fake = fake_route53(existing)
		client(fake).replace_gateway_rows(OLD_ZONE, OLD_HOST, rows)
		return fake

	def test_a_row_under_a_name_since_renamed_goes_in_the_batch_that_writes_the_new(self):
		stale = listed(f"{GATEWAY}.{OLD_ZONE}")
		wanted = gateway_row(OLD_HOST, "203.0.113.7", f"{GATEWAY}.{ZONE}", "hc-1")
		[batch] = self.replace([stale], [wanted]).batches
		self.assertEqual(changes(batch), [("DELETE", stale), ("UPSERT", wanted)])
		self.assertEqual(batch["HostedZoneId"], f"Z-{OLD_ZONE}")

	def test_a_row_still_wanted_is_only_written_over(self):
		wanted = gateway_row(OLD_HOST, "203.0.113.9", GATEWAY, "hc-1")
		[batch] = self.replace([listed(GATEWAY)], [wanted]).batches
		self.assertEqual(changes(batch), [("UPSERT", wanted)])

	def test_a_row_under_another_routing_policy_is_deleted_first(self):
		"""Route53 will not UPSERT one policy into another."""
		latency = listed(GATEWAY, Region="ap-south-1")
		latency.pop("MultiValueAnswer")
		wanted = gateway_row(OLD_HOST, "203.0.113.7", GATEWAY, "hc-1")
		[batch] = self.replace([latency], [wanted]).batches
		self.assertEqual(changes(batch), [("DELETE", latency), ("UPSERT", wanted)])

	def test_with_no_gateway_left_the_set_is_emptied(self):
		[batch] = self.replace([listed(GATEWAY)], []).batches
		self.assertEqual(changes(batch), [("DELETE", listed(GATEWAY))])

	def test_another_names_records_and_other_types_stay(self):
		elsewhere = listed(GATEWAY, name=f"api.{OLD_ZONE}")
		text = {"Name": f"{OLD_HOST}.", "Type": "TXT", "TTL": 300, "ResourceRecords": [{"Value": '"v"'}]}
		self.assertEqual(self.replace([elsewhere, text], []).batches, [])


class TestDeletingWhatIsListed(unittest.TestCase):
	"""A DELETE has to repeat the record exactly, and a record written under an old doc name or an old
	address is not one this code can rebuild — so what Route53 lists is what is sent back."""

	def test_every_a_set_at_the_names_goes_as_listed(self):
		own = {**a_record(f"{GATEWAY}.{OLD_ZONE}.", "203.0.113.7")}
		rows = [listed(f"{GATEWAY}.{OLD_ZONE}"), listed("gw2", public_ip="203.0.113.8")]
		fake = fake_route53([own, *rows])
		client(fake).delete_records_at(OLD_ZONE, [f"{GATEWAY}.{OLD_ZONE}", OLD_HOST])
		[batch] = fake.batches
		self.assertEqual(changes(batch), [("DELETE", own), *[("DELETE", row) for row in rows]])

	def test_other_names_and_other_types_stay(self):
		other = a_record(f"inf1-ap-south-1.{OLD_ZONE}.", "203.0.113.20")
		nameservers = {"Name": f"{OLD_HOST}.", "Type": "NS", "TTL": 172800, "ResourceRecords": []}
		fake = fake_route53([other, nameservers])
		client(fake).delete_records_at(OLD_ZONE, [OLD_HOST])
		self.assertEqual(fake.batches, [])


class TestOtherEndpointsFollowTheGateways(unittest.TestCase):
	def sync(self, doc, gateways=(), exclude=None, fake=None):
		fake = fake or fake_route53()
		doc.get_gateway_rows = lambda endpoint, exclude=None: [
			gateway_row(endpoint, ip, name, "hc-1") for name, ip in gateways if name != exclude
		]
		boto, credentials = route53(fake)
		with boto, credentials:
			Geography.sync_other_endpoints(doc, exclude=exclude)
		return fake

	def test_each_one_answers_with_the_live_gateways_and_the_primary_is_left_alone(self):
		fake = self.sync(moved(), gateways=[("gw1", "203.0.113.7"), ("gw2", "203.0.113.8")])
		[batch] = fake.batches
		self.assertEqual(batch["HostedZoneId"], f"Z-{OLD_ZONE}")
		self.assertEqual(
			changes(batch),
			[
				("UPSERT", gateway_row(OLD_HOST, "203.0.113.7", "gw1", "hc-1")),
				("UPSERT", gateway_row(OLD_HOST, "203.0.113.8", "gw2", "hc-1")),
			],
		)

	def test_a_gateway_on_its_way_out_is_dropped(self):
		fake = self.sync(
			moved(), gateways=[("gw1", "203.0.113.7")], exclude="gw1", fake=fake_route53([listed("gw1")])
		)
		self.assertEqual(changes(fake.batches[0]), [("DELETE", listed("gw1"))])

	def test_a_geography_that_never_moved_asks_route53_nothing(self):
		with patch("boto3.client", side_effect=AssertionError("no client is built")):
			Geography.sync_other_endpoints(geography())
			Geography.sync_other_endpoints(geography(rows=[]))

	def test_a_gateway_is_in_dns_once_it_holds_its_health_check(self):
		asked = {}

		def get_all(doctype, filters, fields):
			asked.update(filters)
			return [frappe._dict(name="gw1", public_ip="203.0.113.7", health_check_id="hc-9")]

		with patch.object(frappe, "get_all", side_effect=get_all):
			rows = Geography.get_gateway_rows(moved(), OLD_HOST, exclude="gw2")
		self.assertEqual(rows, [gateway_row(OLD_HOST, "203.0.113.7", "gw1", "hc-9")])
		self.assertEqual(asked["geography"], "in")
		self.assertEqual(asked["status"], ("!=", "Terminated"))
		self.assertEqual(asked["health_check_id"], ("is", "set"))
		self.assertEqual(asked["name"], ("!=", "gw2"))


class TestAGatewayLeavingAMovedGeography(unittest.TestCase):
	def test_its_row_at_the_old_endpoint_goes_before_the_health_check_it_names(self):
		"""Route53 refuses to delete a check a record still names, in any zone."""
		fake = fake_route53([listed(GATEWAY)])
		home = moved()
		home.get_gateway_rows = lambda endpoint, exclude=None: []
		home.sync_other_endpoints = lambda exclude=None: Geography.sync_other_endpoints(home, exclude)
		doc = SimpleNamespace(
			name=GATEWAY,
			geography="in",
			fleet_zone=ZONE,
			hostname=f"{GATEWAY}.{ZONE}",
			public_ip="203.0.113.7",
			health_check_id="hc-1",
			has_dns_records=True,
			dns_client=lambda: client(fake),
			db_set=lambda field, value: None,
		)
		doc.sync_other_endpoints = lambda exclude=None: GatewayServer.sync_other_endpoints(doc, exclude)
		doc.delete_health_check = lambda c: GatewayServer.delete_health_check(doc, c)
		boto, credentials = route53(fake)
		with (
			boto,
			credentials,
			patch.object(frappe, "db", SimpleNamespace(get_value=lambda *key: HOST)),
			patch.object(frappe, "get_doc", return_value=home),
		):
			GatewayServer.remove_dns_records(doc)
		self.assertEqual(
			fake.calls, ["change_resource_record_sets", "change_resource_record_sets", "delete_health_check"]
		)
		self.assertEqual(fake.batches[1]["HostedZoneId"], f"Z-{OLD_ZONE}")
		self.assertEqual(changes(fake.batches[1]), [("DELETE", listed(GATEWAY))])


class TestCheckingAMove(unittest.TestCase):
	def check(self, doc=None, fleet_zone=ZONE, endpoint=HOST, unsettled=(), taken=False, zones=None):
		doc = doc or geography()
		doc.get_live_boxes = lambda doctype, **filters: list(unsettled)
		boto, credentials = route53(fake_route53(zones=zones or (OLD_ZONE, ZONE)))
		with (
			boto,
			credentials,
			patch("frappe.throw", side_effect=frappe.ValidationError),
			patch.object(frappe, "db", SimpleNamespace(exists=lambda doctype, filters: taken)),
		):
			Geography.check_move(doc, fleet_zone, endpoint)

	def test_a_new_zone_this_account_holds_with_an_endpoint_in_it_passes(self):
		self.check()
		self.check(endpoint=f"api.{ZONE}")

	def test_a_move_inside_the_same_zone_passes(self):
		self.check(
			geography("example.com", "api.example.com"),
			"example.com",
			"llm.example.com",
			zones=["example.com"],
		)

	def test_what_is_refused_before_anything_is_touched(self):
		refused = {
			"nothing to move from": {"doc": geography(endpoint="", rows=[])},
			"a move still unfinished": {"doc": geography(former_fleet_zone="older.example.com")},
			"a url": {"endpoint": f"https://{HOST}"},
			"an endpoint outside the zone": {"endpoint": "api.elsewhere.example.com"},
			"an endpoint deeper than the wildcard": {"endpoint": f"api.eu.{ZONE}"},
			"a new zone under the same endpoint": {"doc": geography(OLD_ZONE, HOST)},
			"another geography's endpoint": {"taken": True},
			"a box mid-provision": {"unsettled": [GATEWAY]},
			"a zone this account does not hold": {"zones": [OLD_ZONE]},
		}
		for reason, arguments in refused.items():
			with self.subTest(reason), self.assertRaises(frappe.ValidationError):
				self.check(**arguments)


class TestTakingTheNames(unittest.TestCase):
	def take(self, doc, fleet_zone=ZONE, endpoint=HOST, certbot=None):
		"""→ what happened, in order. `save` runs set_primary_row, as validate does."""
		events = []

		def obtain(geography_name, zone, names):
			events.append(("certificate", zone, names, doc.fleet_zone, doc.endpoint))
			if certbot:
				raise certbot

		def save():
			doc.set_primary_row()
			events.append("save")

		doc.check_move = lambda fleet_zone, endpoint: events.append("check")
		doc.reload = lambda: events.append("reload")
		doc.save = save
		with (
			patch.object(tls, "obtain_certificate", side_effect=obtain),
			patch.object(tls, "store_certificate", side_effect=lambda *a: events.append("store")),
			patch.object(frappe, "db", SimpleNamespace(commit=lambda: events.append("commit"))),
		):
			Geography.take_names(doc, fleet_zone, endpoint)
		return events

	def test_the_certificate_is_held_before_the_doc_changes(self):
		events = self.take(geography())
		names = [ZONE, f"*.{ZONE}", OLD_HOST]
		self.assertEqual(
			events,
			["check", ("certificate", ZONE, names, OLD_ZONE, OLD_HOST), "reload", "save", "store", "commit"],
		)

	def test_the_old_endpoint_stays_a_row_and_the_new_one_is_the_primary(self):
		doc = geography()
		self.take(doc)
		self.assertEqual((doc.fleet_zone, doc.endpoint, doc.former_fleet_zone), (ZONE, HOST, OLD_ZONE))
		self.assertEqual(table(doc), [(OLD_HOST, OLD_ZONE, 0), (HOST, ZONE, 1)])

	def test_a_geography_saved_before_the_table_keeps_its_old_endpoint_too(self):
		doc = geography(rows=[])
		events = self.take(doc)
		self.assertEqual(events[1][2], [ZONE, f"*.{ZONE}", OLD_HOST])
		self.assertEqual(table(doc), [(OLD_HOST, OLD_ZONE, 0), (HOST, ZONE, 1)])

	def test_a_refused_certificate_changes_nothing(self):
		doc = geography()
		with self.assertRaises(frappe.ValidationError):
			self.take(doc, certbot=frappe.ValidationError("certbot exited 1"))
		self.assertEqual((doc.fleet_zone, doc.endpoint, doc.former_fleet_zone), (OLD_ZONE, OLD_HOST, None))
		self.assertEqual(table(doc), [(OLD_HOST, OLD_ZONE, 1)])

	def test_a_move_inside_the_zone_leaves_no_zone_to_finish(self):
		doc = geography("example.com", "api.example.com")
		events = self.take(doc, "example.com", "llm.example.com")
		self.assertEqual(events[1][2], ["example.com", "*.example.com"])
		self.assertIsNone(doc.former_fleet_zone)
		self.assertEqual(
			table(doc), [("api.example.com", "example.com", 0), ("llm.example.com", "example.com", 1)]
		)


class TestMovingTheBoxes(unittest.TestCase):
	def boxes(self, doc, failing=None):
		moved_boxes, cleared = [], []

		def get_doc(doctype, name):
			def move_names(former_zone):
				if name == failing:
					raise RuntimeError("deploy_tls.yml failed")
				moved_boxes.append((doctype, name, former_zone))

			return SimpleNamespace(move_names=move_names)

		doc.get_live_boxes = lambda doctype: {"Gateway Store": ["store1"], "Gateway Server": ["gw1", "gw2"]}[
			doctype
		]
		doc.db_set = lambda field, value: cleared.append((field, value))
		with patch.object(frappe, "get_doc", side_effect=get_doc):
			Geography.move_boxes(doc)
		return moved_boxes, cleared

	def test_gateways_then_stores_each_off_the_former_zone(self):
		"""Gateways first: the new endpoint has no rows until the first one lands."""
		moved_boxes, cleared = self.boxes(geography(ZONE, HOST, former_fleet_zone=OLD_ZONE))
		self.assertEqual(
			moved_boxes,
			[
				("Gateway Server", "gw1", OLD_ZONE),
				("Gateway Server", "gw2", OLD_ZONE),
				("Gateway Store", "store1", OLD_ZONE),
			],
		)
		self.assertEqual(cleared, [("former_fleet_zone", None)])

	def test_a_box_that_fails_leaves_the_former_zone_to_resume_from(self):
		doc = geography(ZONE, HOST, former_fleet_zone=OLD_ZONE)
		doc.db_set = None
		with self.assertRaises(RuntimeError):
			self.boxes(doc, failing="gw1")

	def run_move(self, doc, fleet_zone, endpoint):
		steps = []
		doc.take_names = lambda fleet_zone, endpoint: steps.append("take")
		doc.move_boxes = lambda: steps.append("boxes")
		Geography._move_names(doc, fleet_zone, endpoint)
		return steps

	def test_pressed_again_with_the_names_it_has_it_only_finishes_the_boxes(self):
		self.assertEqual(self.run_move(geography(ZONE, HOST), ZONE, HOST), ["boxes"])
		self.assertEqual(self.run_move(geography(), ZONE, HOST), ["take", "boxes"])

	def press(self, doc, fleet_zone, endpoint):
		queued = []
		with (
			patch("frappe.throw", side_effect=frappe.ValidationError),
			patch.object(frappe, "db", SimpleNamespace(exists=lambda doctype, filters: False)),
			patch.object(frappe, "enqueue_doc", side_effect=lambda *a, **job: queued.append(job)),
			patch.object(frappe, "msgprint"),
		):
			Geography.move_names(doc, fleet_zone, endpoint)
		return queued

	def test_the_button_queues_the_names_trimmed(self):
		[job] = self.press(geography(), f" {ZONE} ", f"{HOST}\n")
		self.assertEqual((job["fleet_zone"], job["endpoint"], job["queue"]), (ZONE, HOST, "long"))

	def test_the_button_refuses_bad_names_and_queues_nothing(self):
		with self.assertRaises(frappe.ValidationError):
			self.press(geography(), ZONE, "api.elsewhere.example.com")

	def test_a_resume_is_queued_while_the_first_move_is_unfinished(self):
		doc = geography(ZONE, HOST, former_fleet_zone=OLD_ZONE)
		self.assertEqual(len(self.press(doc, ZONE, HOST)), 1)


class TestRemovingAnEndpoint(unittest.TestCase):
	def remove(self, doc, endpoint=OLD_HOST, fake=None):
		events = []
		fake = fake or fake_route53([listed(GATEWAY)])
		doc.save = lambda: events.append(("save", table(doc)))
		boto, credentials = route53(fake)
		with (
			boto,
			credentials,
			patch("frappe.throw", side_effect=frappe.ValidationError),
			patch.object(frappe, "db", SimpleNamespace(commit=lambda: None)),
			patch.object(tls, "issue_fleet_certificate", side_effect=lambda name: events.append("reissue")),
		):
			Geography._remove_endpoint.__wrapped__(doc, endpoint)
		return fake, events

	def test_its_records_then_its_row_then_a_certificate_without_it(self):
		fake, events = self.remove(moved())
		[batch] = fake.batches
		self.assertEqual(batch["HostedZoneId"], f"Z-{OLD_ZONE}")
		self.assertEqual(changes(batch), [("DELETE", listed(GATEWAY))])
		self.assertEqual(events, [("save", [(HOST, ZONE, 1)]), "reissue"])

	def test_the_primary_and_a_name_it_does_not_hold_are_refused(self):
		for endpoint in (HOST, "never.example.com"):
			with self.subTest(endpoint), self.assertRaises(frappe.ValidationError):
				self.remove(moved(), endpoint)

	def test_a_zone_deleted_before_its_row_does_not_strand_the_row(self):
		"""A name the certificate lists and nobody can prove any more fails every renewal."""
		fake, events = self.remove(moved(), fake=fake_route53(zones=[ZONE]))
		self.assertEqual(fake.batches, [])
		self.assertEqual(events, [("save", [(HOST, ZONE, 1)]), "reissue"])

	def test_any_other_route53_failure_keeps_the_row(self):
		fake = fake_route53([listed(GATEWAY)])
		fake.errors["change_resource_record_sets"] = Route53Error("denied", "AccessDenied")
		doc = moved()
		with self.assertRaises(Route53Error):
			self.remove(doc, fake=fake)
		self.assertEqual(len(doc.endpoints), 2)

	def test_no_zone_is_the_code_the_lookup_raises(self):
		with self.assertRaises(Route53Error) as raised:
			client(fake_route53(zones=[])).get_hosted_zone_id(OLD_ZONE)
		self.assertEqual(raised.exception.code, NO_ZONE)


def box(name, machine=None, **fields):
	"""A named box reduced to what a move reads. `steps` records what it was asked, in order."""
	steps = []
	doc = SimpleNamespace(
		doctype="Gateway Store",
		name=name,
		machine=machine or name,
		fleet_zone=ZONE,
		short_name=name.partition(".")[0],
		is_vector_setup=1,
		steps=steps,
	)
	for step in ("sync_dns_records", "answer_at_hostname", "queue_vector"):
		setattr(doc, step, lambda step=step: steps.append(step))
	doc.delete_former_record = lambda former_zone: steps.append(("delete_former_record", former_zone))
	doc.__dict__.update(fields)
	return doc


class TestABoxUnderItsNewName(unittest.TestCase):
	def rename(self, doc, former_zone=OLD_ZONE):
		renames = []
		with (
			patch.object(frappe, "rename_doc", side_effect=lambda *arguments: renames.append(arguments)),
			patch.object(frappe, "get_doc", side_effect=lambda doctype, name: (doctype, name)),
		):
			return renames, NamedHost.rename_to_zone(doc, former_zone)

	def test_machine_and_server_named_under_the_old_zone_are_renamed(self):
		old, new = f"store1-ap-south-1.{OLD_ZONE}", f"store1-ap-south-1.{ZONE}"
		renames, doc = self.rename(box(old))
		self.assertEqual(renames, [("Machine", old, new), ("Gateway Store", old, new)])
		self.assertEqual(doc, ("Gateway Store", new))

	def test_a_one_label_name_and_one_already_moved_stay(self):
		for name in (GATEWAY, f"{GATEWAY}.{ZONE}"):
			with self.subTest(name):
				self.assertEqual(self.rename(box(name)), ([], ("Gateway Store", name)))

	def test_a_server_named_apart_from_its_machine_is_renamed_on_its_own(self):
		renames, doc = self.rename(box(GATEWAY, machine=f"{GATEWAY}.{OLD_ZONE}"))
		self.assertEqual(renames, [("Machine", f"{GATEWAY}.{OLD_ZONE}", f"{GATEWAY}.{ZONE}")])
		self.assertEqual(doc, ("Gateway Store", GATEWAY))

	def move(self, **fields):
		renamed = box(f"store1.{ZONE}", **fields)
		old = SimpleNamespace(rename_to_zone=lambda former_zone: renamed)
		with patch.object(frappe, "db", SimpleNamespace(commit=lambda: renamed.steps.append("commit"))):
			self.assertIs(NamedHost.move_names(old, OLD_ZONE), renamed)
		return renamed.steps

	def test_the_old_record_goes_only_after_the_box_answers_at_the_new_one(self):
		self.assertEqual(
			self.move(),
			[
				"sync_dns_records",
				"answer_at_hostname",
				("delete_former_record", OLD_ZONE),
				"commit",
				"queue_vector",
			],
		)

	def test_a_box_that_never_had_vector_is_not_given_it(self):
		self.assertNotIn("queue_vector", self.move(is_vector_setup=0))

	def delete(self, former_zone, existing):
		fake = fake_route53(existing)
		doc = box(f"{GATEWAY}.{ZONE}", dns_client=lambda: client(fake))
		NamedHost.delete_former_record(doc, former_zone)
		return fake.batches

	def test_its_record_under_the_old_zone_is_deleted_as_listed(self):
		own = a_record(f"{GATEWAY}.{OLD_ZONE}.", "203.0.113.7")
		[batch] = self.delete(OLD_ZONE, [own, listed(GATEWAY)])
		self.assertEqual(batch["HostedZoneId"], f"Z-{OLD_ZONE}")
		self.assertEqual(changes(batch), [("DELETE", own)])

	def test_a_move_inside_the_zone_deletes_nothing(self):
		own = a_record(f"{GATEWAY}.{ZONE}.", "203.0.113.7")
		for former_zone in (ZONE, "", None):
			with self.subTest(former_zone):
				self.assertEqual(self.delete(former_zone, [own]), [])


class TestAGatewayAnsweringAtItsNewName(unittest.TestCase):
	def answer(self, rc=0, get=None, steps=None):
		steps = [] if steps is None else steps
		doc = SimpleNamespace(
			doctype="Gateway Server",
			name=GATEWAY,
			admin_url=f"https://{GATEWAY}.{OLD_ZONE}/grove-admin",
			deploy_tls=lambda: steps.append("certificate") or ("play-1", rc),
		)
		doc.health_url = f"https://{GATEWAY}.{ZONE}/healthz"

		def set_admin_url():
			doc.admin_url = f"https://{GATEWAY}.{ZONE}/grove-admin"

		doc.set_admin_url = set_admin_url
		database = SimpleNamespace(set_value=lambda *arguments: steps.append(arguments))
		with (
			patch("frappe.throw", side_effect=frappe.ValidationError),
			patch.object(frappe, "db", database),
			patch.object(fleet.time, "sleep"),
			patch.object(fleet.requests, "get", side_effect=get or (lambda url, timeout: steps.append(url))),
		):
			FleetHost.answer_at_hostname(doc)
		return steps

	def test_the_certificate_lands_before_grove_dials_the_new_name(self):
		admin_url = f"https://{GATEWAY}.{ZONE}/grove-admin"
		self.assertEqual(
			self.answer(),
			[
				"certificate",
				("Gateway Server", GATEWAY, "admin_url", admin_url),
				f"https://{GATEWAY}.{ZONE}/healthz",
			],
		)

	def test_a_failed_play_leaves_the_admin_url_where_it_was(self):
		steps = []
		with self.assertRaises(frappe.ValidationError):
			self.answer(rc=2, steps=steps)
		self.assertEqual(steps, ["certificate"])

	def test_a_name_that_never_answers_fails_the_move(self):
		def refused(url, timeout):
			raise requests.ConnectionError("certificate verify failed")

		with self.assertRaises(frappe.ValidationError):
			self.answer(get=refused)


if __name__ == "__main__":
	unittest.main()
