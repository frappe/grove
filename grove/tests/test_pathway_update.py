# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""Pure: frappe is patched and servers and rows are fakes, so no site and no box."""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
import requests

from grove.infrastructure.doctype.pathway_update import pathway_update as module
from grove.infrastructure.doctype.pathway_update.pathway_update import PathwayUpdate
from grove.infrastructure.runner import Status, StepHandler


def setUpModule():
	patches = [
		patch.object(module, "now_datetime", side_effect=datetime.now),
		patch.object(module, "pathway_repo", return_value="someone/pathway"),
	]
	for patcher in patches:
		patcher.start()
		unittest.addModuleCleanup(patcher.stop)


class FakeRow(SimpleNamespace):
	def save(self):
		pass


def row(server_type, server, status=Status.Pending, **fields):
	return FakeRow(server_type=server_type, server=server, status=status, idx=0, **fields)


def update(**fields):
	doc = PathwayUpdate.__new__(PathwayUpdate)
	doc.__dict__.update(
		doctype="Pathway Update",
		name="u1",
		release="v0.0.4",
		repo="someone/pathway",
		status=Status.Pending,
		gateways=1,
		ingresses=1,
		run_migrations=0,
		servers=[],
		error=None,
		started_at=None,
		ended_at=None,
		maintenance_to_end=None,
	)
	doc.__dict__.update(fields)
	doc.db_set = lambda field, value, **kwargs: setattr(doc, field, value)
	doc.set = lambda field, rows: setattr(doc, field, list(rows))
	doc.append = lambda field, values: doc.servers.append(FakeRow(**values))
	doc.update = lambda values: doc.__dict__.update(values)
	doc.save = Mock()
	doc.enqueue_steps = Mock()
	return doc


def refused():
	return patch.object(frappe, "throw", side_effect=frappe.ValidationError)


class TestInsert(unittest.TestCase):
	def insert(self, doc, active):
		with patch.object(
			frappe, "get_all", side_effect=lambda doctype, **kwargs: active[doctype]
		) as get_all:
			PathwayUpdate.before_insert(doc)
		return get_all

	def test_the_release_stays_as_typed_and_the_repo_is_grove_settings(self):
		doc = update(release="v0.0.5", repo=None, gateways=0)
		self.insert(doc, {"Ingress Server": []})
		self.assertEqual(("v0.0.5", "someone/pathway"), (doc.release, doc.repo))

	def test_each_ticked_box_adds_its_active_servers_ingresses_first(self):
		doc = update()
		get_all = self.insert(doc, {"Ingress Server": ["ing1"], "Gateway Server": ["gw1", "gw2"]})
		get_all.assert_any_call(
			"Gateway Server", filters={"status": "Active"}, order_by="name asc", pluck="name"
		)
		self.assertEqual(
			[("Ingress Server", "ing1"), ("Gateway Server", "gw1"), ("Gateway Server", "gw2")],
			[(r.server_type, r.server) for r in doc.servers],
		)

	def test_an_unticked_box_adds_nothing(self):
		doc = update(ingresses=0)
		self.insert(doc, {"Gateway Server": ["gw1"]})
		self.assertEqual(["gw1"], [r.server for r in doc.servers])

	def test_a_duplicate_starts_from_the_servers_active_now(self):
		doc = update(ingresses=0, servers=[row("Gateway Server", "gw-old", Status.Success)])
		self.insert(doc, {"Gateway Server": ["gw1"]})
		self.assertEqual(["gw1"], [r.server for r in doc.servers])

	def test_neither_box_ticked_is_refused(self):
		with refused(), self.assertRaises(frappe.ValidationError):
			self.insert(update(gateways=0, ingresses=0), {})


class TestRowsAddedByHand(unittest.TestCase):
	def test_a_new_row_is_made_a_pending_deploy(self):
		added = row("Gateway Server", "gw3", status=None)
		doc = update(servers=[added])
		PathwayUpdate.validate(doc)
		self.assertEqual((Status.Pending, "deploy_server"), (added.status, added.method_name))

	def test_a_type_whose_box_is_unticked_is_refused(self):
		with refused(), self.assertRaises(frappe.ValidationError):
			PathwayUpdate.validate(update(ingresses=0, servers=[row("Ingress Server", "ing1")]))

	def test_a_server_waits_at_most_once(self):
		with refused(), self.assertRaises(frappe.ValidationError):
			PathwayUpdate.validate(
				update(servers=[row("Gateway Server", "gw1"), row("Gateway Server", "gw1")])
			)

	def test_a_failed_server_can_be_added_again_to_retry_it(self):
		PathwayUpdate.validate(
			update(servers=[row("Gateway Server", "gw1", Status.Failure), row("Gateway Server", "gw1")])
		)

	def test_nothing_is_checked_while_it_runs_or_stops(self):
		for fields in ({"status": Status.Running}, {"status": Status.Pending, "started_at": "then"}):
			PathwayUpdate.validate(update(ingresses=0, servers=[row("Ingress Server", "ing1")], **fields))


class TestStartAndContinue(unittest.TestCase):
	def run_it(self, method, doc, running=None, statuses=None, versions=None, published=200):
		statuses, versions = statuses or {}, versions or {}

		def get_value(doctype, name, field=None):
			if doctype == "Pathway Update":
				return running
			return versions.get(name) if field == "agent_version" else statuses.get(name, "Active")

		with (
			patch.object(frappe, "db", SimpleNamespace(get_value=get_value)),
			patch.object(requests, "head", return_value=SimpleNamespace(status_code=published)) as head,
		):
			method(doc)
		return head

	def ready(self, **fields):
		return update(servers=[row("Ingress Server", "ing1"), row("Gateway Server", "gw1")], **fields)

	def assert_refused(self, method, doc, **kwargs):
		with refused(), self.assertRaises(frappe.ValidationError):
			self.run_it(method, doc, **kwargs)
		doc.enqueue_steps.assert_not_called()

	def test_start_runs_a_pending_update(self):
		doc = self.ready()
		head = self.run_it(PathwayUpdate.start, doc)
		head.assert_called_once_with(
			"https://github.com/someone/pathway/releases/download/v0.0.4/sha256sums.txt",
			allow_redirects=True,
			timeout=10,
		)
		self.assertEqual(Status.Running, doc.status)
		self.assertIsNotNone(doc.started_at)
		doc.enqueue_steps.assert_called_once()

	def test_start_is_only_for_a_pending_update(self):
		self.assert_refused(PathwayUpdate.start, self.ready(status="Stopped"))

	def test_start_refuses_an_update_still_stopping(self):
		self.assert_refused(PathwayUpdate.start, self.ready(started_at="then"))

	def test_continue_carries_on_and_keeps_when_it_first_started(self):
		for status in ("Stopped", Status.Failure, Status.Success):
			doc = self.ready(status=status, started_at="then", ended_at="later", error="Traceback")
			with self.subTest(status):
				self.run_it(PathwayUpdate.resume, doc)
				self.assertEqual(
					(Status.Running, "then", None, None),
					(doc.status, doc.started_at, doc.ended_at, doc.error),
				)
				doc.enqueue_steps.assert_called_once()

	def test_continue_is_not_for_a_pending_or_running_update(self):
		for status in (Status.Pending, Status.Running):
			with self.subTest(status):
				self.assert_refused(PathwayUpdate.resume, self.ready(status=status))

	def test_nothing_pending_is_refused(self):
		self.assert_refused(
			PathwayUpdate.start, update(servers=[row("Gateway Server", "gw1", Status.Failure)])
		)

	def test_one_update_runs_at_a_time(self):
		self.assert_refused(PathwayUpdate.start, self.ready(), running="u0")

	def test_a_grove_settings_repo_that_moved_is_refused(self):
		self.assert_refused(PathwayUpdate.start, self.ready(repo="other/pathway"))

	def test_a_pending_server_no_longer_active_is_refused(self):
		self.assert_refused(PathwayUpdate.start, self.ready(), statuses={"gw1": "Broken"})

	def test_a_release_older_than_a_servers_is_refused(self):
		self.assert_refused(PathwayUpdate.start, self.ready(release="v0.0.5"), versions={"gw1": "v0.0.41"})

	def test_the_same_release_or_a_newer_one_starts(self):
		doc = self.ready(release="v0.0.41")
		self.run_it(PathwayUpdate.start, doc, versions={"gw1": "v0.0.41", "ing1": "v0.0.5"})
		doc.enqueue_steps.assert_called_once()

	def start_migrating(self, others):
		"""Start with Run Migrations, gw1 its one row, `others` the geography's other Active gateways."""

		def get_all(doctype, filters, pluck=None, fields=None):
			return ["eu"] if pluck else others

		doc = self.ready(run_migrations=1)
		with patch.object(frappe, "get_all", side_effect=get_all):
			self.run_it(PathwayUpdate.start, doc)
		return doc

	def test_run_migrations_refuses_a_geography_with_a_gateway_left_on_another_release(self):
		behind = [SimpleNamespace(name="gw2", agent_version="v0.0.3")]
		with refused(), self.assertRaises(frappe.ValidationError):
			self.start_migrating(behind)

	def test_run_migrations_starts_when_the_geographys_other_gateways_have_the_release(self):
		doc = self.start_migrating([SimpleNamespace(name="gw2", agent_version="v0.0.4")])
		doc.enqueue_steps.assert_called_once()

	def test_a_tag_that_is_not_a_release_number_is_not_compared(self):
		for release, running in (("spend-test", "v0.0.41"), ("v0.0.5", "spend-test"), ("v0.0.5", None)):
			doc = self.ready(release=release)
			with self.subTest(release=release, running=running):
				self.run_it(PathwayUpdate.start, doc, versions={"gw1": running})
				doc.enqueue_steps.assert_called_once()

	def test_an_unpublished_release_is_refused(self):
		self.assert_refused(PathwayUpdate.start, self.ready(), published=404)

	def test_an_unreachable_github_raises(self):
		with (
			self.assertRaises(requests.ConnectionError),
			patch.object(requests, "head", side_effect=requests.ConnectionError("down")),
		):
			module.check_release_is_published("someone/pathway", "v0.0.4")


class TestStop(unittest.TestCase):
	def test_stop_puts_it_back_to_pending_for_the_running_job_to_see(self):
		db = SimpleNamespace(set_value=Mock())
		with patch.object(frappe, "db", db):
			PathwayUpdate.stop(update(status=Status.Running))
		db.set_value.assert_called_once_with(
			"Pathway Update", "u1", "status", Status.Pending, update_modified=False
		)

	def test_only_a_running_update_stops(self):
		with refused(), self.assertRaises(frappe.ValidationError):
			PathwayUpdate.stop(update(status="Stopped"))

	def execute(self, doc):
		with (
			patch.object(StepHandler, "_execute_steps") as runner,
			patch.object(frappe, "db", SimpleNamespace(commit=Mock())),
		):
			PathwayUpdate._execute_steps(doc, doc.servers, commit=True)
		return runner

	def test_the_next_server_does_not_start_after_a_stop(self):
		doc = update(
			status=Status.Pending,
			started_at="then",
			servers=[row("Gateway Server", "gw1", Status.Success), row("Gateway Server", "gw2")],
		)
		self.execute(doc).assert_not_called()
		self.assertEqual("Stopped", doc.status)
		self.assertIsNotNone(doc.ended_at)

	def test_a_stop_after_the_last_server_still_finishes_the_update(self):
		doc = update(
			status=Status.Pending, started_at="then", servers=[row("Gateway Server", "gw1", Status.Success)]
		)
		self.execute(doc).assert_called_once()


class TestDeployingAServer(unittest.TestCase):
	def deploy(self, deploy_agent, raises=None, **fields):
		"""The row after deploy_server ran against a server whose _deploy_agent is `deploy_agent`."""
		step = row("Gateway Server", "gw1")
		with (
			patch.object(frappe, "get_doc", return_value=SimpleNamespace(_deploy_agent=deploy_agent)),
			patch.object(frappe, "db", SimpleNamespace(commit=Mock())),
			refused(),
		):
			if raises:
				with self.assertRaises(raises):
					PathwayUpdate.deploy_server(update(**fields), step)
			else:
				PathwayUpdate.deploy_server(update(**fields), step)
		return step

	def test_a_deploy_that_worked_names_its_play_and_times(self):
		deploy_agent = Mock(return_value=("play-1", 0))
		step = self.deploy(deploy_agent)
		deploy_agent.assert_called_once_with(
			release="v0.0.4", reference_doctype="Pathway Update", reference_docname="u1"
		)
		self.assertEqual((Status.Success, "Ansible Play", "play-1"), (step.status, step.job_type, step.job))
		self.assertLessEqual(step.started_at, step.ended_at)

	def test_a_failed_play_marks_the_row_and_stops_the_update(self):
		step = self.deploy(Mock(return_value=("play-1", 1)), raises=frappe.ValidationError)
		self.assertEqual((Status.Failure, "play-1"), (step.status, step.job))
		self.assertIsNotNone(step.ended_at)

	def test_a_deploy_that_raises_still_records_when_it_ended(self):
		step = self.deploy(Mock(side_effect=RuntimeError("no Pathway Repo")), raises=RuntimeError)
		self.assertIsNotNone(step.ended_at)

	def test_a_repo_moved_mid_update_deploys_nothing(self):
		deploy_agent = Mock()
		step = self.deploy(deploy_agent, raises=frappe.ValidationError, repo="other/pathway")
		deploy_agent.assert_not_called()
		self.assertIsNotNone(step.ended_at)


class FakeGeography(SimpleNamespace):
	"""eu: its switch, and the gateways whose boxes read it."""

	def db_set(self, field, value):
		setattr(self, field, value)
		self.calls.append(f"eu maintenance {value}")

	@property
	def active_gateways(self):
		return sorted(self.gateways)


class FakeGateway(SimpleNamespace):
	"""A gateway of eu that records what was done to it in the calls list it shares. Its box
	refuses requests once config.json was written with its own switch or its geography's on."""

	def db_set(self, field, value):
		setattr(self, field, value)

	def apply_config(self, **reference):
		self.refusing = bool(self.is_in_maintenance or self.geography_doc.is_in_maintenance)
		self.calls.append(f"{self.name} config")

	def get_in_flight(self):
		return {"maintenance": self.refusing, "in_flight": self.in_flight}

	def _deploy_agent(self, release, **reference):
		self.agent_version = release
		self.calls.append(f"{self.name} deploy")
		return "play-1", 0


class FakeLog(SimpleNamespace):
	def insert(self):
		pass

	def db_set(self, values):
		values.pop("ended_at")
		self.__dict__.update(values)


class TestRunningMigrations(unittest.TestCase):
	"""Run Migrations: the geography idle in maintenance, each gateway takes the release, the last
	runs the patches each store's log lacks, and the geography serves again."""

	def setUp(self):
		self.calls, self.logs, self.ran = [], [], set()
		self.geography = FakeGeography(name="eu", is_in_maintenance=0, calls=self.calls, gateways={})
		for name in ("gw1", "gw2"):
			self.gateway(name)
		self.answers = [{"version": "v0.0.4", "patches": ["one", "two"]}]
		self.refusal = None

	def gateway(self, name, **fields):
		values = {
			"geography": "eu",
			"gateway_store": "store1",
			"is_in_maintenance": 0,
			"refusing": False,
			"in_flight": 0,
			"agent_version": "v0.0.3",
		}
		gateway = FakeGateway(
			name=name, calls=self.calls, geography_doc=self.geography, **{**values, **fields}
		)
		self.geography.gateways[name] = gateway
		return gateway

	def get_doc(self, doctype, name):
		return self.geography if doctype == "Geography" else self.geography.gateways[name]

	def get(self, path):
		self.calls.append(path)
		answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
		if isinstance(answer, Exception):
			raise answer
		return answer

	def post(self, path, body, timeout):
		self.calls.append(f"{path} {body['patch']}")
		if self.refusal:
			raise self.refusal
		return {"patch": body["patch"], "did": f"{body['patch']} done"}

	def new_log(self, doctype, **fields):
		self.logs.append(FakeLog(doctype=doctype, **fields))
		return self.logs[-1]

	def deploy(self, doc, server="gw1", server_type="Gateway Server", raises=None):
		step = row(server_type, server, status=Status.Running, output=None)
		database = self.database = SimpleNamespace(
			commit=Mock(),
			set_value=Mock(),
			exists=lambda doctype, filters: (filters["gateway_store"], filters["patch"]) in self.ran,
		)
		with (
			patch.object(frappe, "get_doc", side_effect=self.get_doc),
			patch.object(frappe, "db", database),
			patch.object(frappe, "new_doc", self.new_log),
			patch.object(module, "Target", Mock(of=Mock(return_value=Mock(get=self.get, post=self.post)))),
			patch.object(module.time, "sleep"),
			refused(),
		):
			if raises:
				with self.assertRaises(raises):
					PathwayUpdate.deploy_server(doc, step)
			else:
				PathwayUpdate.deploy_server(doc, step)
		return step

	def last_gateway(self, **fields):
		"""gw2's row, gw1 already updated: the geography in maintenance by this update."""
		self.geography.is_in_maintenance = 1
		for gateway in self.geography.gateways.values():
			gateway.refusing = True
		self.geography.gateways["gw1"].agent_version = "v0.0.4"
		servers = [row("Gateway Server", "gw1", Status.Success)]
		return update(run_migrations=1, servers=servers, maintenance_to_end="eu", **fields)

	def test_the_whole_geography_goes_idle_before_its_first_gateway_takes_the_release(self):
		doc = update(run_migrations=1, servers=[row("Gateway Server", "gw2")])
		step = self.deploy(doc)
		self.assertEqual(self.calls, ["eu maintenance 1", "gw1 config", "gw2 config", "gw1 deploy"])
		self.assertEqual(doc.maintenance_to_end, "eu")
		self.assertEqual((step.status, self.logs), (Status.Success, []))
		self.assertIn("until the geography's last gateway", step.output)

	def test_a_gateways_own_switch_is_never_touched(self):
		self.deploy(update(run_migrations=1, servers=[row("Gateway Server", "gw2")]))
		self.deploy(self.last_gateway(), "gw2")
		self.assertEqual([gateway.is_in_maintenance for gateway in self.geography.gateways.values()], [0, 0])

	def test_the_last_gateway_runs_the_patches_and_the_geography_serves_again(self):
		doc = self.last_gateway()
		step = self.deploy(doc, "gw2")
		self.assertEqual(
			self.calls,
			[
				"gw2 deploy",
				"patches",
				"migrate one",
				"migrate two",
				"eu maintenance 0",
				"gw1 config",
				"gw2 config",
			],
		)
		self.assertEqual((doc.maintenance_to_end, step.status, step.output), ("", Status.Success, None))
		self.assertEqual([gateway.refusing for gateway in self.geography.gateways.values()], [False, False])

	def test_each_run_is_logged_against_the_store_with_what_the_box_said(self):
		self.deploy(self.last_gateway(), "gw2")
		run = {
			"doctype": "Store Migration Log",
			"gateway_store": "store1",
			"release": "v0.0.4",
			"gateway_server": "gw1",
			"pathway_update": "u1",
			"status": Status.Success,
		}
		self.assertEqual(
			[log.__dict__ for log in self.logs],
			[
				{**run, "patch": "one", "migration": "one done"},
				{**run, "patch": "two", "migration": "two done"},
			],
		)

	def test_each_store_of_the_geography_is_patched_once(self):
		self.gateway("gw3", gateway_store="store2", agent_version="v0.0.4", refusing=True)
		self.deploy(self.last_gateway(), "gw2")
		self.assertEqual(
			[(log.gateway_store, log.gateway_server, log.patch) for log in self.logs],
			[
				("store1", "gw1", "one"),
				("store1", "gw1", "two"),
				("store2", "gw3", "one"),
				("store2", "gw3", "two"),
			],
		)

	def test_a_patch_the_stores_log_holds_as_a_success_is_not_run_again(self):
		self.ran = {("store1", "one")}
		self.deploy(self.last_gateway(), "gw2")
		self.assertEqual([log.patch for log in self.logs], ["two"])
		self.assertNotIn("migrate one", self.calls)

	def test_a_run_left_running_is_marked_a_failure_before_the_patches_run(self):
		self.deploy(self.last_gateway(), "gw2")
		self.database.set_value.assert_called_once()
		doctype, stale, values = self.database.set_value.call_args.args
		self.assertEqual(
			(doctype, stale), ("Store Migration Log", {"gateway_store": "store1", "status": Status.Running})
		)
		self.assertEqual(values["status"], Status.Failure)

	def test_the_box_is_asked_until_the_release_it_took_answers(self):
		stale = {"version": "v0.0.3", "patches": ["old"]}
		self.answers = [requests.ConnectionError("refused"), stale, *self.answers]
		self.deploy(self.last_gateway(), "gw2")
		self.assertEqual(self.calls.count("patches"), 3)
		self.assertEqual([log.patch for log in self.logs], ["one", "two"])

	def test_a_box_that_never_answers_as_the_release_runs_nothing_and_keeps_the_maintenance(self):
		self.answers = [{"version": "v0.0.3", "patches": ["old"]}]
		doc = self.last_gateway()
		self.deploy(doc, "gw2", raises=frappe.ValidationError)
		self.assertEqual((self.logs, doc.maintenance_to_end, self.geography.is_in_maintenance), ([], "eu", 1))

	def test_a_patch_that_fails_is_logged_with_the_boxes_answer_and_keeps_the_maintenance(self):
		self.refusal = requests.HTTPError(
			"500", response=SimpleNamespace(text="patch one failed: store gone")
		)
		doc = self.last_gateway()
		self.deploy(doc, "gw2", raises=frappe.ValidationError)
		self.assertEqual(
			[(log.patch, log.status, log.error) for log in self.logs],
			[("one", Status.Failure, "patch one failed: store gone")],
		)
		self.assertEqual((doc.maintenance_to_end, self.geography.is_in_maintenance), ("eu", 1))

	def test_a_geography_in_maintenance_before_the_update_is_left_in_it(self):
		doc = self.last_gateway()
		doc.maintenance_to_end = None
		step = self.deploy(doc, "gw2")
		self.assertEqual(self.geography.is_in_maintenance, 1)
		self.assertEqual([log.patch for log in self.logs], ["one", "two"])
		self.assertIn("eu stays in maintenance", step.output)

	def test_a_gateway_whose_own_switch_is_on_keeps_refusing_after_the_geography_serves(self):
		self.geography.gateways["gw1"].is_in_maintenance = 1
		self.deploy(self.last_gateway(), "gw2")
		self.assertEqual([gateway.refusing for gateway in self.geography.gateways.values()], [True, False])

	def test_a_gateway_left_on_another_release_is_held_by_its_own_switch(self):
		doc = self.last_gateway()
		self.gateway("gw3", refusing=True)
		self.deploy(doc, "gw2")
		behind = self.geography.gateways["gw3"]
		self.assertEqual(
			(behind.is_in_maintenance, behind.refusing, self.geography.is_in_maintenance), (1, True, 0)
		)
		self.assertEqual({log.gateway_server for log in self.logs}, {"gw1"})

	def test_a_gateway_the_switch_never_reached_is_written_again(self):
		doc = self.last_gateway()
		self.geography.gateways["gw1"].refusing = False
		self.deploy(doc, "gw2")
		self.assertEqual(self.calls[:2], ["gw1 config", "gw2 deploy"])

	def test_a_geography_that_never_goes_idle_is_not_deployed(self):
		self.geography.gateways["gw2"].in_flight = 3
		doc = update(run_migrations=1, servers=[])
		self.deploy(doc, raises=frappe.ValidationError)
		self.assertNotIn("gw1 deploy", self.calls)
		self.assertEqual(doc.maintenance_to_end, "eu")

	def test_an_ingress_is_deployed_as_ever(self):
		self.gateway("ing1")
		self.deploy(update(run_migrations=1), "ing1", server_type="Ingress Server")
		self.assertEqual((self.calls, self.logs), (["ing1 deploy"], []))


class TestTheEnd(unittest.TestCase):
	def finish(self, method, *rows):
		doc = update(status=Status.Running, servers=list(rows))
		with patch.object(frappe, "db", SimpleNamespace(commit=Mock())):
			method(doc)
		return doc

	def test_every_server_deployed_is_a_success(self):
		doc = self.finish(PathwayUpdate.finish, row("Gateway Server", "gw1", Status.Success))
		self.assertEqual(Status.Success, doc.status)
		self.assertIsNotNone(doc.ended_at)

	def test_a_server_passed_over_after_failing_fails_the_update(self):
		doc = self.finish(
			PathwayUpdate.finish,
			row("Gateway Server", "gw1", Status.Failure),
			row("Gateway Server", "gw2", Status.Success),
		)
		self.assertEqual(Status.Failure, doc.status)

	def test_a_failure_records_when_it_ended(self):
		doc = self.finish(PathwayUpdate.fail)
		self.assertEqual(Status.Failure, doc.status)
		self.assertIsNotNone(doc.ended_at)

	def handle(self, already_reported=False, failed_type="Gateway Server", in_flight_answers=True):
		doc = update(
			status=Status.Failure,
			servers=[
				row("Gateway Server", "gw1", Status.Failure, output="earlier failure"),
				row(failed_type, "box2", Status.Failure, output="deploy_agent.yml failed"),
			],
		)
		order = []
		server = SimpleNamespace(set_maintenance=Mock(side_effect=lambda on: order.append("maintenance")))
		if not in_flight_answers:
			server.set_maintenance.side_effect = requests.HTTPError("404")
		with (
			patch.object(frappe, "get_traceback", return_value="Traceback"),
			patch.object(frappe, "log_error") as log_error,
			patch.object(module.failure, "report") as report,
			patch.object(frappe, "local", SimpleNamespace(grove_failure_reported=already_reported)),
			patch.object(frappe, "db", SimpleNamespace(commit=lambda: order.append("commit"))),
			patch.object(frappe, "get_doc", return_value=server) as get_doc,
		):
			PathwayUpdate.handle_step_failure(doc)
		return doc, log_error, report, get_doc, server, order

	def test_a_failure_is_on_the_doc_and_in_the_error_log(self):
		doc, log_error, report, *_ = self.handle()
		self.assertEqual("Traceback", doc.error)
		log_error.assert_called_once_with(
			title="Pathway Update u1 failed",
			message="Traceback",
			reference_doctype="Pathway Update",
			reference_name="u1",
		)
		report.assert_called_once_with(
			"Pathway Update", "u1", "Pathway update failed", "deploy_agent.yml failed"
		)

	def test_the_failed_server_goes_into_maintenance_after_the_failure_is_committed(self):
		_, _, _, get_doc, server, order = self.handle()
		get_doc.assert_called_once_with("Gateway Server", "box2")
		server.set_maintenance.assert_called_once_with(1)
		self.assertEqual(["commit", "maintenance"], order)

	def test_a_failed_ingress_goes_into_maintenance_too(self):
		_, _, _, get_doc, server, _ = self.handle(failed_type="Ingress Server")
		get_doc.assert_called_once_with("Ingress Server", "box2")
		server.set_maintenance.assert_called_once_with(1)

	def test_a_server_that_cannot_take_maintenance_raises_after_the_record_is_kept(self):
		with self.assertRaises(requests.HTTPError):
			self.handle(in_flight_answers=False)

	def test_a_failed_play_that_already_announced_itself_is_not_announced_twice(self):
		_, log_error, report, *_ = self.handle(already_reported=True)
		log_error.assert_called_once()
		report.assert_not_called()
