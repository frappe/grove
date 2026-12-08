# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""What every job type shares. Pure: frappe is patched and the job type is a fake; each real
type's own checks and steps are in its own test module."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from frappe.model.document import Document

from grove.infrastructure.doctype.grove_job import grove_job as module
from grove.infrastructure.doctype.grove_job.grove_job import GroveJob, get_job_class
from grove.infrastructure.jobs.registry import JOB_TYPES
from grove.infrastructure.jobs.server_resize import ServerResizeJob
from grove.infrastructure.runner import Status


class FakeRow(SimpleNamespace):
	def save(self):
		pass


class FakeJob(GroveJob):
	"""Notes down the order its hooks are called in."""

	def prepare(self):
		self.calls.append("prepare")

	def check_ready(self):
		self.calls.append("check_ready")

	def get_rows(self):
		self.calls.append("get_rows")
		return self.get_steps([self.first])

	def on_failure(self):
		self.calls.append("on_failure")

	def check_deletable(self):
		self.calls.append("check_deletable")

	def first(self, step):
		"""First"""


class ResumableJob(FakeJob):
	is_resumable = True


def job(job_class=FakeJob, **fields):
	doc = job_class.__new__(job_class)
	doc.__dict__.update(
		doctype="Grove Job",
		name="job-1",
		job_type="Fake",
		reference_doctype="Gateway Server",
		reference_name="gw1",
		arguments="{}",
		status=Status.Pending,
		steps=[],
		error=None,
		calls=[],
	)
	doc.__dict__.update(fields)
	doc.set = lambda field, rows: setattr(doc, field, [FakeRow(**row) for row in rows])
	doc.update = doc.__dict__.update
	doc.save = Mock()
	return doc


def refused():
	return patch.object(frappe, "throw", side_effect=frappe.ValidationError)


def database(other=None, calls=None):
	return patch.object(
		frappe,
		"db",
		SimpleNamespace(
			get_value=lambda *args, **kwargs: other,
			commit=lambda: calls.append("commit") if calls is not None else None,
		),
	)


class TestJobTypes(unittest.TestCase):
	def test_a_job_type_names_the_class_that_holds_its_steps(self):
		self.assertIs(get_job_class("Server Resize"), ServerResizeJob)
		self.assertIs(get_job_class("Reboot"), GroveJob)
		self.assertTrue(all(issubclass(job_class, GroveJob) for job_class in JOB_TYPES.values()))

	def test_a_job_loads_as_its_types_class(self):
		with patch.object(Document, "__init__", lambda self, fields: self.__dict__.update(fields)):
			self.assertIs(type(GroveJob({"job_type": "Server Resize"})), ServerResizeJob)
			self.assertIs(type(GroveJob({"job_type": None})), GroveJob)

	def test_a_button_makes_a_pending_job_on_its_doc_with_what_it_was_asked(self):
		made = []
		inserted = SimpleNamespace(insert=lambda: SimpleNamespace(name="job-1"))
		with patch.object(frappe, "get_doc", side_effect=lambda fields: made.append(fields) or inserted):
			name = GroveJob.create(
				SimpleNamespace(doctype="Gateway Server", name="gw1"),
				"Server Resize",
				instance_type="m7g.large",
			)
		self.assertEqual(name, "job-1")
		[fields] = made
		self.assertEqual(
			(fields["job_type"], fields["reference_doctype"], fields["reference_name"]),
			("Server Resize", "Gateway Server", "gw1"),
		)
		self.assertEqual(frappe.parse_json(fields["arguments"]), {"instance_type": "m7g.large"})

	def test_what_a_type_notes_down_is_kept_beside_what_it_was_asked(self):
		doc = job(arguments='{"instance_type": "m7g.large"}')
		doc.set_arguments(machine="gw1")
		self.assertEqual(doc.arguments_dict, {"instance_type": "m7g.large", "machine": "gw1"})


class TestInsert(unittest.TestCase):
	def test_the_type_prepares_checks_and_then_plans_its_rows(self):
		doc = job()
		with database():
			GroveJob.before_insert(doc)
		self.assertEqual(doc.calls, ["prepare", "check_ready", "get_rows"])
		self.assertEqual(
			[(row.step_name, row.method_name, row.status) for row in doc.steps],
			[("First", "first", Status.Pending)],
		)

	def test_a_type_that_is_not_registered_is_refused(self):
		with database(), refused(), self.assertRaises(frappe.ValidationError):
			GroveJob.before_insert(job(GroveJob, job_type="Reboot"))

	def test_one_job_at_a_time_on_a_doc_whatever_its_type(self):
		other = frappe._dict(name="job-0", job_type="Server Resize", status=Status.Pending)
		doc = job()
		with database(other), refused(), self.assertRaises(frappe.ValidationError):
			GroveJob.before_insert(doc)
		self.assertEqual(doc.calls, [])


class TestContinue(unittest.TestCase):
	def resume(self, doc):
		with refused(), patch.object(frappe, "enqueue_doc") as enqueue:
			GroveJob.resume(doc)
		return enqueue

	def test_a_type_that_runs_once_does_not_continue(self):
		with self.assertRaises(frappe.ValidationError):
			self.resume(job(status=Status.Failure))

	def test_a_resumable_type_runs_its_failed_step_again(self):
		failed = FakeRow(method_name="first", status=Status.Failure, output="boom")
		doc = job(ResumableJob, status=Status.Failure, steps=[failed], error="traceback")
		self.resume(doc).assert_called_once()
		self.assertEqual((doc.status, doc.error, failed.status), (Status.Running, None, Status.Pending))


class TestFailure(unittest.TestCase):
	def fail_step(self, was_reported):
		doc = job(steps=[FakeRow(method_name="first", status=Status.Failure, output="boom")])
		with (
			database(calls=doc.calls),
			patch.object(frappe, "get_traceback", return_value="traceback"),
			patch.object(frappe, "log_error"),
			patch.object(module, "failure") as failure,
		):
			failure.was_reported.return_value = was_reported
			GroveJob.handle_step_failure(doc)
		return doc, failure

	def test_it_is_reported_and_committed_before_the_type_undoes_anything(self):
		doc, failure = self.fail_step(was_reported=False)
		failure.report.assert_called_once_with("Grove Job", "job-1", "Fake of gw1 failed", "boom")
		self.assertEqual((doc.error, doc.calls), ("traceback", ["commit", "on_failure"]))

	def test_a_failed_play_that_already_reported_is_not_reported_twice(self):
		doc, failure = self.fail_step(was_reported=True)
		failure.report.assert_not_called()
		self.assertEqual(doc.calls, ["commit", "on_failure"])


class TestDelete(unittest.TestCase):
	def test_a_running_job_is_kept_and_the_type_decides_the_rest(self):
		with refused(), self.assertRaises(frappe.ValidationError):
			GroveJob.on_trash(job(status=Status.Running))
		doc = job(status=Status.Failure)
		GroveJob.on_trash(doc)
		self.assertEqual(doc.calls, ["check_deletable"])


if __name__ == "__main__":
	unittest.main()
