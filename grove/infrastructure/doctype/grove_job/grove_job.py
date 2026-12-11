# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from grove import failure
from grove.infrastructure.runner import Status, StepHandler


def get_job_class(job_type):
	"""The class that holds `job_type`'s steps; GroveJob itself for a type that is not registered."""
	# Imported here: every job module imports GroveJob.
	from grove.infrastructure.jobs.registry import JOB_TYPES

	return JOB_TYPES.get(job_type, GroveJob)


class GroveJob(StepHandler, Document):
	"""One run of a job type on one doc, a step per background job. This holds what every type
	shares: Start, Continue, the failure report. The type's class in grove/infrastructure/jobs holds
	its checks, its rows and one method per step."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.infrastructure.doctype.grove_job_step.grove_job_step import GroveJobStep

		arguments: DF.Code | None
		ended_at: DF.Datetime | None
		error: DF.Code | None
		job_type: DF.Data
		reference_doctype: DF.Link
		reference_name: DF.DynamicLink
		started_at: DF.Datetime | None
		status: DF.Literal["Pending", "Running", "Success", "Failure"]
		steps: DF.Table[GroveJobStep]
	# end: auto-generated types

	# What a type says for itself: the warning on a Pending job's form, and whether Continue may run
	# its failed step again.
	intro = ""
	is_resumable = False

	@property
	def start_message(self):
		"""What Start asks before it runs; a type names what changes, from what to what."""
		return f"Start {self.job_type} on {self.reference_name}?"

	def __init__(self, *args, **kwargs):
		"""Every Grove Job loads as its type's class, so a step's method is found on the doc."""
		super().__init__(*args, **kwargs)
		self.__class__ = get_job_class(self.get("job_type"))

	@classmethod
	def create(cls, reference, job_type, **arguments):
		"""A Pending job of `job_type` on `reference`: what a button makes. Start runs it. → its name."""
		return (
			frappe.get_doc(
				{
					"doctype": "Grove Job",
					"job_type": job_type,
					"reference_doctype": reference.doctype,
					"reference_name": reference.name,
					"arguments": frappe.as_json(arguments),
				}
			)
			.insert()
			.name
		)

	@property
	def arguments_dict(self):
		return frappe.parse_json(self.arguments or "{}")

	def set_arguments(self, **values):
		"""For `prepare`: what a type notes down beside what it was asked for. Fixed after the insert."""
		self.arguments = frappe.as_json({**self.arguments_dict, **values})

	@property
	def reference_doc(self):
		return frappe.get_doc(self.reference_doctype, self.reference_name)

	@property
	def play_reference(self):
		"""For a play a step runs: its failure is reported on this job."""
		return {"reference_doctype": self.doctype, "reference_docname": self.name}

	def onload(self):
		self.set_onload("intro", self.intro)
		self.set_onload("start_message", self.start_message)
		self.set_onload("is_resumable", self.is_resumable)

	def before_insert(self):
		"""Everything checkable before anything is touched, then the rows."""
		if type(self) is GroveJob:
			frappe.throw(f"'{self.job_type}' is not a job type.")
		self.check_reference_is_free()
		self.prepare()
		self.check_ready()
		self.set("steps", self.get_rows())

	def check_reference_is_free(self):
		"""One job at a time on a doc, whatever its type."""
		other = frappe.db.get_value(
			self.doctype,
			{
				"reference_doctype": self.reference_doctype,
				"reference_name": self.reference_name,
				"status": ("in", (Status.Pending, Status.Running)),
			},
			["name", "job_type", "status"],
			as_dict=True,
		)
		if other:
			frappe.throw(f"{other.job_type} {other.name} is {other.status} on {self.reference_name}.")

	def prepare(self):
		"""Type hook, at the insert: what it notes down in `arguments`, and what it refuses."""

	def check_ready(self):
		"""Type hook, at the insert and again at Start: what can change in between."""

	def get_rows(self):
		"""Type hook: the step rows, in order."""
		raise NotImplementedError

	def on_failure(self):
		"""Type hook, once a failed step is reported: what it undoes."""

	def check_deletable(self):
		"""Type hook: what it refuses to lose."""

	@frappe.whitelist()
	def start(self):
		"""Button: run the steps, one job each. The rows are built again, since what they are built
		from may have changed since the insert."""
		if self.status != Status.Pending:
			frappe.throw(f"{self.name} is {self.status} — only a Pending job starts.")
		self.check_ready()
		self.set("steps", self.get_rows())
		self.run(started_at=now_datetime())

	@frappe.whitelist()
	def resume(self):
		"""Button: run the failed step again, then the rest. Only for a type whose steps are all
		safe to repeat."""
		if not self.is_resumable:
			frappe.throw(f"A {self.job_type} runs once — make a new one.")
		if self.status != Status.Failure:
			frappe.throw(f"{self.name} is {self.status} — only a failed job continues.")
		for row in self.steps:
			if row.status == Status.Failure:
				row.status, row.output = Status.Pending, None
		self.run(error=None, ended_at=None)

	def run(self, **fields):
		self.update({"status": Status.Running, **fields})
		self.save()
		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"_execute_steps",
			steps=self.steps,
			commit=True,
			queue="long",
			timeout=18000,
			enqueue_after_commit=True,
		)

	def succeed(self, success_status=Status.Success):
		self.ended_at = now_datetime()
		super().succeed(success_status)

	def fail(self, failure_status=Status.Failure):
		self.ended_at = now_datetime()
		super().fail(failure_status)

	def handle_step_failure(self):
		"""The traceback on the doc and in the Error Log, announced unless a failed play already was;
		then the type's own recovery."""
		super().handle_step_failure()
		title = f"{self.job_type} of {self.reference_name} failed"
		frappe.log_error(
			title=title, message=self.error, reference_doctype=self.doctype, reference_name=self.name
		)
		failed = [row for row in self.steps if row.status == Status.Failure][-1]
		if not failure.was_reported():
			failure.report(self.doctype, self.name, title, failed.output)
		# Committed first: on_failure can raise, and the rollback must not take the failure record.
		frappe.db.commit()  # nosemgrep
		self.on_failure()

	def on_trash(self):
		if self.status == Status.Running:
			frappe.throw(f"{self.name} is Running.")
		self.check_deletable()
