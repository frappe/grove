# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""A Geography moved under a new zone and endpoint, one step per job. Pure: frappe and boto3 are
patched and the Geography, its boxes and the rows are fakes."""

import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe

from grove.infrastructure.doctype.grove_job import grove_job
from grove.infrastructure.jobs import geography_endpoint_move as module
from grove.infrastructure.jobs.geography_endpoint_move import GeographyEndpointMoveJob
from grove.infrastructure.runner import Status
from grove.tests.test_zone_move import HOST, OLD_HOST, OLD_ZONE, ZONE, fake_route53, route53

BOXES = {"Gateway Server": ["gw1", "gw2"], "Gateway Store": ["store1"]}


class FakeRow(SimpleNamespace):
	def save(self):
		pass

	def reload(self):
		return self


def row(method_name, status=Status.Pending, **fields):
	return FakeRow(
		method_name=method_name,
		status=status,
		**{"server_type": None, "server": None, "output": None, **fields},
	)


def move(from_fleet_zone=OLD_ZONE, from_endpoint=OLD_HOST, fleet_zone=ZONE, endpoint=HOST, **fields):
	"""A Grove Job of this type; the four names are its arguments."""
	doc = GeographyEndpointMoveJob.__new__(GeographyEndpointMoveJob)
	doc.__dict__.update(
		doctype="Grove Job",
		name="move-1",
		job_type="Geography Endpoint Move",
		reference_doctype="Geography",
		reference_name="in",
		arguments=frappe.as_json(
			{
				"from_fleet_zone": from_fleet_zone,
				"from_endpoint": from_endpoint,
				"fleet_zone": fleet_zone,
				"endpoint": endpoint,
			}
		),
		status=Status.Pending,
		started_at=None,
		ended_at=None,
		steps=[],
		error=None,
	)
	doc.__dict__.update(fields)

	def set_field(field, value):
		setattr(doc, field, [row(**values) for values in value] if field == "steps" else value)

	doc.set = set_field
	doc.update = doc.__dict__.update
	doc.save = Mock()
	doc.reload = Mock()
	return doc


def geography(fleet_zone=OLD_ZONE, endpoint=OLD_HOST, unsettled=(), boxes=BOXES):
	"""`boxes` lists a standalone Inference Server under "Standalone". `asked_active` is each kind
	the move asked to be Active."""
	doc = SimpleNamespace(
		name="in",
		fleet_zone=fleet_zone,
		endpoint=endpoint,
		endpoints=[SimpleNamespace(endpoint=endpoint)],
		set_names=Mock(),
		gateways=lambda: boxes.get("Gateway Server", []),
		asked_active=[],
	)

	def get_live_boxes(doctype, status=None, is_standalone=None):
		if status:
			doc.asked_active.append((doctype, is_standalone))
			return list(unsettled)
		return boxes.get("Standalone" if is_standalone else doctype, [])

	doc.get_live_boxes = get_live_boxes
	return doc


@contextmanager
def site(
	geo=None,
	servers=None,
	zones=(OLD_ZONE, ZONE),
	other_move=None,
	taken=False,
	vector=None,
	sync_status="Success",
):
	"""Everything a move reads, faked. `vector` is a box's (machine, is_vector_setup) where it is not
	(its own name, 1). → the jobs it queued."""
	geo, queued = geo or geography(), []

	def get_value(doctype, name, field=None, **keywords):
		if doctype == "Grove Job":
			return other_move
		if doctype == "Pathway Sync":
			return sync_status
		machine, is_vector_setup = (vector or {}).get(name, (name, 1))
		return machine if field == "machine" else is_vector_setup

	database = SimpleNamespace(
		exists=lambda doctype, filters: taken, get_value=get_value, commit=lambda: None
	)
	boto, credentials = route53(fake_route53(zones=zones))
	with (
		boto,
		credentials,
		patch("frappe.throw", side_effect=frappe.ValidationError),
		patch.object(
			frappe,
			"get_doc",
			side_effect=lambda doctype, name: geo if doctype == "Geography" else servers[name],
		),
		patch.object(frappe, "db", database),
		patch.object(frappe, "enqueue_doc", side_effect=lambda *arguments, **job: queued.append(job)),
		patch.object(grove_job, "now_datetime", return_value="now"),
	):
		yield queued


def planned(doc):
	return [(step.method_name, step.server_type, step.server) for step in doc.steps]


class TestMakingAMove(unittest.TestCase):
	def insert(self, doc=None, **faked):
		doc = doc or move(from_fleet_zone=None, from_endpoint=None)
		with site(**faked):
			GeographyEndpointMoveJob.before_insert(doc)
		return doc

	def test_where_it_moves_from_is_copied_off_the_geography(self):
		doc = self.insert(
			move(from_fleet_zone=None, from_endpoint=None, fleet_zone=f" {ZONE} ", endpoint=f"{HOST}\n")
		)
		self.assertEqual((doc.from_fleet_zone, doc.from_endpoint), (OLD_ZONE, OLD_HOST))
		self.assertEqual((doc.fleet_zone, doc.endpoint), (ZONE, HOST))

	def test_the_certificate_then_the_geography_then_gateways_before_stores(self):
		"""Gateways first: the new endpoint has no rows until the first one lands."""
		doc = self.insert()
		self.assertEqual(
			planned(doc),
			[
				("obtain_certificate", None, None),
				("switch_geography", None, None),
				("move_server", "Gateway Server", "gw1"),
				("move_server", "Gateway Server", "gw2"),
				("move_server", "Gateway Store", "store1"),
			],
		)
		self.assertEqual(
			[step.step_name for step in doc.steps],
			["Obtain certificate", "Switch Geography", "Move gw1", "Move gw2", "Move store1"],
		)

	def test_vector_is_updated_last_and_only_on_a_box_the_move_renames(self):
		"""Its labels carry the server's name and the Machine's; a box with neither changing, or with
		no Vector, has nothing to update."""
		named = {
			"Gateway Server": ["gw1", "gw2", f"gw3.{OLD_ZONE}"],
			"Gateway Store": [f"store1.{OLD_ZONE}", f"store2.{OLD_ZONE}"],
		}
		vector = {"gw2": (f"gw2-box.{OLD_ZONE}", 1), f"store2.{OLD_ZONE}": (f"store2.{OLD_ZONE}", 0)}
		doc = self.insert(geo=geography(boxes=named), vector=vector)
		self.assertEqual(
			planned(doc)[-4:],
			[
				("move_server", "Gateway Store", f"store2.{OLD_ZONE}"),
				("update_vector", "Gateway Server", "gw2"),
				("update_vector", "Gateway Server", f"gw3.{OLD_ZONE}"),
				("update_vector", "Gateway Store", f"store1.{OLD_ZONE}"),
			],
		)
		self.assertEqual(doc.steps[-1].step_name, f"Update Vector on store1.{OLD_ZONE}")

	def test_every_other_box_follows_the_stores_behind_a_push_of_the_routes(self):
		"""What a gateway's routes name is in the new zone before the Geography switches, and the
		gateways hold the new names before the first of those boxes loses its old record. A box
		reached by address moves only when its name carries the zone."""
		fleet = {
			**BOXES,
			"Ingress Server": ["ing1"],
			"Standalone": ["inf1"],
			"Inference Server": [f"inf2.{OLD_ZONE}", "inf3"],
			"Monitoring Agent": [f"mon1.{OLD_ZONE}"],
		}
		doc = self.insert(geo=geography(boxes=fleet))
		self.assertEqual(
			planned(doc),
			[
				("obtain_certificate", None, None),
				("publish_records", None, None),
				("switch_geography", None, None),
				("move_server", "Gateway Server", "gw1"),
				("move_server", "Gateway Server", "gw2"),
				("move_server", "Gateway Store", "store1"),
				("push_routes", None, None),
				("move_server", "Ingress Server", "ing1"),
				("move_server", "Inference Server", "inf1"),
				("move_server", "Inference Server", f"inf2.{OLD_ZONE}"),
				("move_server", "Monitoring Agent", f"mon1.{OLD_ZONE}"),
			],
		)
		self.assertEqual(
			[doc.steps[1].step_name, doc.steps[6].step_name],
			["Publish records under the new zone", "Push routes"],
		)

	def test_a_move_inside_the_zone_publishes_and_pushes_nothing(self):
		"""No box changes its name, so the routes name what they did."""
		fleet = {**BOXES, "Ingress Server": ["ing1"], "Monitoring Agent": [f"mon1.{OLD_ZONE}"]}
		doc = self.insert(move(fleet_zone=OLD_ZONE, endpoint=f"api.{OLD_ZONE}"), geo=geography(boxes=fleet))
		self.assertEqual(
			planned(doc)[2:],
			[
				("move_server", "Gateway Server", "gw1"),
				("move_server", "Gateway Server", "gw2"),
				("move_server", "Gateway Store", "store1"),
				("move_server", "Ingress Server", "ing1"),
			],
		)

	def test_vector_is_updated_on_a_renamed_ingress_and_never_on_a_kind_without_it(self):
		fleet = {
			**BOXES,
			"Ingress Server": [f"ing1.{OLD_ZONE}"],
			"Standalone": [f"inf1.{OLD_ZONE}"],
			"Monitoring Agent": [f"mon1.{OLD_ZONE}"],
		}
		doc = self.insert(geo=geography(boxes=fleet))
		self.assertEqual(
			[step for step in planned(doc) if step[0] == "update_vector"],
			[("update_vector", "Ingress Server", f"ing1.{OLD_ZONE}")],
		)

	def test_only_a_box_the_move_dials_has_to_be_active(self):
		geo = geography()
		self.insert(geo=geo)
		self.assertEqual(
			geo.asked_active,
			[
				("Gateway Server", None),
				("Gateway Store", None),
				("Ingress Server", None),
				("Inference Server", 1),
			],
		)

	def test_a_move_inside_the_zone_updates_no_vector(self):
		named = {"Gateway Server": [f"gw1.{OLD_ZONE}"], "Gateway Store": [f"store1.{OLD_ZONE}"]}
		doc = self.insert(move(fleet_zone=OLD_ZONE, endpoint=f"api.{OLD_ZONE}"), geo=geography(boxes=named))
		self.assertEqual([step.method_name for step in doc.steps][2:], ["move_server", "move_server"])

	def test_an_endpoint_one_label_under_the_zone_or_a_move_inside_the_zone_is_taken(self):
		self.insert(move(endpoint=f"api.{ZONE}"))
		inside = move(fleet_zone="example.com", endpoint="llm.example.com")
		self.insert(inside, geo=geography("example.com", "api.example.com"), zones=["example.com"])

	def test_what_is_refused_before_anything_is_touched(self):
		refused = {
			"nothing to move from": {"geo": geography(endpoint="")},
			"a url": {"doc": move(endpoint=f"https://{HOST}")},
			"an endpoint outside the zone": {"doc": move(endpoint="api.elsewhere.example.com")},
			"an endpoint deeper than the wildcard": {"doc": move(endpoint=f"api.eu.{ZONE}")},
			"the endpoint it already has": {"geo": geography(OLD_ZONE, HOST)},
			"another geography's endpoint": {"taken": True},
			"another move not finished": {
				"other_move": frappe._dict(
					name="move-0", job_type="Geography Endpoint Move", status=Status.Failure
				)
			},
			"a box mid-provision": {"geo": geography(unsettled=["gw1"])},
			"a zone this account does not hold": {"zones": [OLD_ZONE]},
		}
		for reason, faked in refused.items():
			with self.subTest(reason), self.assertRaises(frappe.ValidationError):
				self.insert(**faked)


class TestStartingAndContinuing(unittest.TestCase):
	def test_start_builds_the_rows_again_and_queues_the_first_job(self):
		"""A gateway added since the insert is moved too."""
		doc = move(steps=[row("obtain_certificate")])
		with site() as queued:
			GeographyEndpointMoveJob.start(doc)
		self.assertEqual((doc.status, doc.started_at), (Status.Running, "now"))
		self.assertEqual(len(doc.steps), 5)
		[job] = queued
		self.assertIs(job["steps"], doc.steps)
		self.assertEqual((job["commit"], job["queue"]), (True, "long"))

	def test_only_a_pending_move_starts(self):
		for status in (Status.Running, Status.Success, Status.Failure):
			with self.subTest(status), site(), self.assertRaises(frappe.ValidationError):
				GeographyEndpointMoveJob.start(move(status=status))

	def test_a_geography_that_changed_since_the_insert_is_not_started(self):
		with site(geo=geography(ZONE, HOST)), self.assertRaises(frappe.ValidationError):
			GeographyEndpointMoveJob.start(move())

	def test_continue_runs_the_failed_step_again_and_keeps_what_passed(self):
		steps = [
			row("obtain_certificate", Status.Success),
			row("switch_geography", Status.Failure, output="certbot exited 1"),
			row("move_server"),
		]
		doc = move(status=Status.Failure, steps=steps, error="traceback", ended_at="then")
		with site() as queued:
			GeographyEndpointMoveJob.resume(doc)
		self.assertEqual([step.status for step in steps], [Status.Success, Status.Pending, Status.Pending])
		self.assertEqual(
			(doc.status, doc.error, doc.ended_at, steps[1].output), (Status.Running, None, None, None)
		)
		self.assertEqual(len(queued), 1)

	def test_only_a_failed_move_continues(self):
		for status in (Status.Pending, Status.Running, Status.Success):
			with self.subTest(status), site(), self.assertRaises(frappe.ValidationError):
				GeographyEndpointMoveJob.resume(move(status=status))


class TestTheStepsOnTheGeography(unittest.TestCase):
	def test_the_certificate_lists_the_new_names_and_every_endpoint_kept(self):
		asked, step = [], row("obtain_certificate")
		with site(), patch.object(module.tls, "obtain_certificate", side_effect=lambda *a: asked.append(a)):
			GeographyEndpointMoveJob.obtain_certificate(move(), step)
		self.assertEqual(asked, [("in", ZONE, [ZONE, f"*.{ZONE}", OLD_HOST])])
		self.assertEqual(step.status, Status.Success)

	def test_a_refused_certificate_leaves_the_geography_as_it_was(self):
		geo, step = geography(), row("obtain_certificate")
		refused = patch.object(module.tls, "obtain_certificate", side_effect=RuntimeError("certbot exited 1"))
		with site(geo=geo), refused, self.assertRaises(RuntimeError):
			GeographyEndpointMoveJob.obtain_certificate(move(), step)
		geo.set_names.assert_not_called()
		self.assertEqual(step.status, Status.Pending)

	def switch(self, geo):
		stored, step = [], row("switch_geography")
		with (
			site(geo=geo),
			patch.object(module.tls, "store_certificate", side_effect=lambda *a: stored.append(a)),
		):
			GeographyEndpointMoveJob.switch_geography(move(), step)
		return stored, step

	def test_the_geography_takes_the_names_and_the_certificate_is_stored_on_it(self):
		geo = geography()
		stored, step = self.switch(geo)
		geo.set_names.assert_called_once_with(ZONE, HOST)
		self.assertEqual(stored, [("in", ZONE)])
		self.assertEqual(step.status, Status.Success)

	def test_run_again_on_a_geography_already_switched_it_only_stores_the_certificate(self):
		geo = geography(ZONE, HOST)
		stored, _step = self.switch(geo)
		geo.set_names.assert_not_called()
		self.assertEqual(stored, [("in", ZONE)])


ROUTED = {**BOXES, "Ingress Server": ["ing1"], "Standalone": ["inf1"]}


class TestWhatAGatewaysRoutesName(unittest.TestCase):
	def boxes(self):
		return {name: Mock() for name in ("ing1", "inf1")}

	def test_each_is_given_its_record_under_the_new_zone_before_the_switch(self):
		boxes, step = self.boxes(), row("publish_records")
		with site(geo=geography(boxes=ROUTED), servers=boxes):
			GeographyEndpointMoveJob.publish_records(move(), step)
		for box in boxes.values():
			box.sync_record_in.assert_called_once_with(ZONE)
		self.assertEqual(step.status, Status.Success)

	def push(self, sync="SYNC-1", skipped=None, sync_status="Success", owed=("routes",)):
		"""`projection` stands in for the run a move pushes its routes with; `owed` is the sections
		gw1 lacked before it, None when its hashes could not be read."""
		deltas = {"gw1": None if owed is None else dict.fromkeys(owed)}
		run = SimpleNamespace(run=lambda: sync, skipped=skipped, deltas=deltas)
		self.projection = Mock(return_value=run)
		self.servers, self.step = self.boxes(), row("push_routes")
		with (
			site(geo=geography(boxes=ROUTED), servers=self.servers, sync_status=sync_status),
			patch.object(module, "Projection", self.projection),
		):
			GeographyEndpointMoveJob.push_routes(move(), self.step)
		return self.step

	def test_engine_urls_are_derived_again_then_every_gateway_is_pushed_its_routes(self):
		step = self.push()
		self.servers["inf1"].sync_engine_urls.assert_called_once_with()
		self.servers["ing1"].sync_engine_urls.assert_not_called()
		self.projection.assert_called_once_with("Manual", proxies=["gw1", "gw2"], ingresses=[], wait=60)
		self.assertEqual((step.status, step.job_type, step.job), (Status.Success, "Pathway Sync", "SYNC-1"))

	def test_gateways_already_holding_the_routes_leave_no_sync(self):
		step = self.push(sync=None)
		self.assertEqual(step.status, Status.Success)
		self.assertFalse(hasattr(step, "job"))

	def test_a_gateway_left_without_the_routes_fails_the_step_with_its_sync_linked(self):
		"""The boxes after it would lose their old records while that gateway still dials them. A
		gateway whose hashes could not be read is taken to lack them."""
		for sync_status, owed in (
			("Partial", ("routes",)),
			("Failed", ("routes", "teams")),
			("Failed", None),
		):
			with self.subTest(sync_status, owed=owed), self.assertRaises(frappe.ValidationError):
				self.push(sync_status=sync_status, owed=owed)
			self.assertEqual((self.step.status, self.step.job), (Status.Pending, "SYNC-1"))

	def test_another_section_a_gateway_refused_does_not_hold_the_move(self):
		"""Its routes were already current; the failed sync stays linked on the row."""
		step = self.push(sync_status="Failed", owed=("teams",))
		self.assertEqual((step.status, step.job), (Status.Success, "SYNC-1"))

	def test_a_sync_already_running_is_waited_out_by_continue(self):
		with self.assertRaises(frappe.ValidationError):
			self.push(sync=None, skipped="locked")
		self.assertEqual(self.step.status, Status.Pending)


def server(name, play_name=None, status="Active", fails=None):
	"""A box whose rename lands it, and its Machine, under `ZONE`. `calls` is what it and its
	Machine were asked, in order."""
	calls = []

	def move_records(former_zone, **reference):
		calls.append(("move_records", former_zone, reference))
		if fails:
			raise fails
		return play_name

	machine = SimpleNamespace(sync_instance_name=lambda: calls.append("sync_instance_name"))
	renamed = SimpleNamespace(name=f"{name}.{ZONE}", machine=f"{name}-box.{ZONE}", move_records=move_records)
	doc = SimpleNamespace(name=f"{name}.{OLD_ZONE}", status=status, calls=calls, machine_doc=machine)
	doc.rename_to_zone = lambda former_zone: calls.append(("rename_to_zone", former_zone)) or renamed
	return doc


class TestMovingABox(unittest.TestCase):
	def run_step(self, box, name="gw1"):
		step = row("move_server", server_type="Gateway Server", server=f"{name}.{OLD_ZONE}")
		with site(servers={step.server: box, f"{name}-box.{ZONE}": box.machine_doc}):
			try:
				GeographyEndpointMoveJob.move_server(move(), step)
			finally:
				self.step = step
		return step

	def test_it_is_renamed_here_and_at_its_cloud_provider_then_moved_off_the_old_zone(self):
		box = server("gw1", play_name="play-1")
		step = self.run_step(box)
		reference = {"reference_doctype": "Grove Job", "reference_docname": "move-1"}
		self.assertEqual(
			box.calls,
			[("rename_to_zone", OLD_ZONE), "sync_instance_name", ("move_records", OLD_ZONE, reference)],
		)
		self.assertEqual((step.status, step.server), (Status.Success, f"gw1.{ZONE}"))
		self.assertEqual((step.job_type, step.job), ("Ansible Play", "play-1"))

	def test_a_store_runs_no_play(self):
		step = self.run_step(server("store1"), name="store1")
		self.assertEqual(step.status, Status.Success)
		self.assertFalse(hasattr(step, "job"))

	def test_a_box_that_fails_after_its_rename_is_found_under_its_new_name_at_the_retry(self):
		with self.assertRaises(RuntimeError):
			self.run_step(server("gw1", fails=RuntimeError("deploy_tls.yml failed")))
		self.assertEqual(self.step.server, f"gw1.{ZONE}")

	def test_a_box_terminated_since_the_start_is_passed_over(self):
		"""Its records are gone; a sync would write them back for a box that is not there."""
		box = server("gw1", status="Terminated")
		self.assertEqual(self.run_step(box).status, Status.Skipped)
		self.assertEqual(box.calls, [])


class TestUpdatingVector(unittest.TestCase):
	def run_step(self, box, row_names=f"store1.{OLD_ZONE}"):
		step = row("update_vector", server_type="Gateway Store", server=row_names)
		with site(servers={f"store1.{ZONE}": box}):
			try:
				GeographyEndpointMoveJob.update_vector(move(), step)
			finally:
				self.step = step
		return step

	def store(self, status="Active", provision_vector=None):
		provision_vector = provision_vector or Mock(return_value=("play-9", 0))
		return SimpleNamespace(name=f"store1.{ZONE}", status=status, provision_vector=provision_vector)

	def test_the_box_is_found_under_its_new_name_whichever_the_row_carries(self):
		for row_names in (f"store1.{OLD_ZONE}", f"store1.{ZONE}"):
			with self.subTest(row_names):
				box = self.store()
				step = self.run_step(box, row_names)
				box.provision_vector.assert_called_once_with()
				self.assertEqual((step.status, step.server), (Status.Success, f"store1.{ZONE}"))
				self.assertEqual((step.job_type, step.job), ("Ansible Play", "play-9"))

	def test_a_vector_that_cannot_be_updated_fails_the_step(self):
		"""Central not answering for the token, or the play: Continue runs it again."""
		box = self.store(provision_vector=Mock(side_effect=RuntimeError("Central refused a datum token")))
		with self.assertRaises(RuntimeError):
			self.run_step(box)
		self.assertEqual(self.step.status, Status.Pending)

	def test_a_box_terminated_since_the_start_is_passed_over(self):
		box = self.store(status="Terminated")
		self.assertEqual(self.run_step(box).status, Status.Skipped)
		box.provision_vector.assert_not_called()


class TestRunningTheSteps(unittest.TestCase):
	def execute(self, doc, certbot=None):
		with (
			site() as queued,
			patch.object(grove_job, "failure") as failure,
			patch.object(frappe, "log_error"),
			patch.object(frappe, "get_traceback", return_value="traceback"),
			patch.multiple(module.tls, obtain_certificate=certbot),
		):
			failure.was_reported.return_value = False
			GeographyEndpointMoveJob._execute_steps(doc, doc.steps, commit=True)
		return queued, failure

	def test_a_step_that_passes_queues_the_next_job(self):
		doc = move(steps=[row("obtain_certificate"), row("switch_geography")])
		queued, _failure = self.execute(doc, certbot=Mock())
		self.assertEqual([step.status for step in doc.steps], [Status.Success, Status.Pending])
		self.assertEqual(len(queued), 1)

	def test_a_step_that_fails_stops_the_move_and_says_so(self):
		doc = move(steps=[row("obtain_certificate"), row("switch_geography")])
		queued, failure = self.execute(doc, certbot=Mock(side_effect=RuntimeError("certbot exited 1")))
		self.assertEqual((doc.status, doc.ended_at, doc.error), (Status.Failure, "now", "traceback"))
		self.assertEqual((doc.steps[0].status, doc.steps[0].output), (Status.Failure, "certbot exited 1"))
		self.assertEqual(queued, [])
		failure.report.assert_called_once_with(
			"Grove Job", "move-1", "Geography Endpoint Move of in failed", "certbot exited 1"
		)

	def test_with_no_step_left_the_move_is_done(self):
		doc = move(steps=[row("obtain_certificate", Status.Success), row("move_server", Status.Skipped)])
		queued, _failure = self.execute(doc)
		self.assertEqual((doc.status, doc.ended_at), (Status.Success, "now"))
		self.assertEqual(queued, [])


class TestDeletingAMove(unittest.TestCase):
	"""Once the Geography has switched, the move is the only record of the zone its boxes are in."""

	def trash(self, status, switch):
		doc = move(
			status=status, steps=[row("obtain_certificate", Status.Success), row("switch_geography", switch)]
		)
		with patch("frappe.throw", side_effect=frappe.ValidationError):
			GeographyEndpointMoveJob.on_trash(doc)

	def test_a_move_that_changed_nothing_or_finished_can_go(self):
		for status, switch in (
			(Status.Pending, Status.Pending),
			(Status.Failure, Status.Pending),
			(Status.Success, Status.Success),
		):
			with self.subTest(status=status, switch=switch):
				self.trash(status, switch)

	def test_one_part_way_is_kept(self):
		for status, switch in (
			(Status.Running, Status.Pending),
			(Status.Failure, Status.Failure),
			(Status.Failure, Status.Success),
		):
			with self.subTest(status=status, switch=switch), self.assertRaises(frappe.ValidationError):
				self.trash(status, switch)


if __name__ == "__main__":
	unittest.main()
