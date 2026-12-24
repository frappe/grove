# Copyright (c) 2026, Frappe and contributors
# See license.txt

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from grove import failure
from grove.grove.doctype.pathway_sync.pathway_sync import FAILURE_STREAK, PathwaySync
from grove.pathway.run import finalize, new_run


class TestAFailureStreakIsReportedOnce(unittest.TestCase):
	"""Told at the run that makes it `FAILURE_STREAK` failed in a row, of whatever type, and not
	again while the streak goes on. Pure: the log is a list of statuses, newest first."""

	def reported(self, statuses, status="Failed"):
		row = SimpleNamespace
		doc = SimpleNamespace(
			doctype="Pathway Sync",
			name="run-1",
			status=status,
			results=[row(error="gw1 down"), row(error=None), row(error="gw1 down"), row(error="gw2 down")],
		)
		doc.report_failure_streak = lambda: PathwaySync.report_failure_streak(doc)
		with (
			patch.object(frappe, "get_all", return_value=statuses) as log,
			patch.object(failure, "report_to_operators") as report,
		):
			PathwaySync.after_insert(doc)
		self.asked = log.call_args
		return report

	def test_the_run_that_completes_the_streak_tells_the_operators(self):
		report = self.reported(["Failed"] * FAILURE_STREAK + ["Success"])
		report.assert_called_once_with(
			"Pathway Sync", "run-1", f"{FAILURE_STREAK} Pathway Syncs failed in a row", "gw1 down; gw2 down"
		)
		self.assertEqual(self.asked.kwargs["limit"], FAILURE_STREAK + 1)
		self.assertNotIn("filters", self.asked.kwargs)

	def test_a_log_no_older_than_the_streak_still_counts(self):
		self.reported(["Failed"] * FAILURE_STREAK).assert_called_once()

	def test_a_streak_going_on_is_not_reported_again(self):
		self.reported(["Failed"] * (FAILURE_STREAK + 1)).assert_not_called()

	def test_a_run_that_did_not_fail_breaks_the_streak(self):
		for other in ("Success", "Partial"):
			statuses = ["Failed"] * (FAILURE_STREAK - 1) + [other, "Failed"]
			self.reported(statuses).assert_not_called()
		self.reported(["Failed"] * (FAILURE_STREAK - 1)).assert_not_called()

	def test_a_run_that_did_not_fail_reads_nothing(self):
		self.reported([], status="Partial").assert_not_called()
		self.assertIsNone(self.asked)


class TestTheStreakIsReadOffTheLog(IntegrationTestCase):
	TYPES = ("Projection", "Usage", "Key Stats")

	def fail_runs(self, count):
		for index in range(count):
			finalize(new_run(self.TYPES[index % len(self.TYPES)], "Scheduled"), 1, 0)

	def test_failed_runs_of_any_type_tell_the_operators_once(self):
		finalize(new_run("Usage", "Scheduled"), 1, 1)
		with patch.object(failure, "report_to_operators") as report:
			self.fail_runs(FAILURE_STREAK - 1)
			report.assert_not_called()
			self.fail_runs(1)
			report.assert_called_once()
			self.fail_runs(2)
			report.assert_called_once()

	def test_a_system_manager_finds_it_in_their_notifications(self):
		operator = "streak-operator@grove.test"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": operator,
				"first_name": "Operator",
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}
		).insert(ignore_permissions=True)
		finalize(new_run("Usage", "Scheduled"), 1, 1)
		self.fail_runs(FAILURE_STREAK)
		[log] = frappe.get_all(
			"Notification Log",
			filters={"for_user": operator, "document_type": "Pathway Sync"},
			fields=["type", "subject"],
		)
		self.assertEqual("Alert", log.type)
		self.assertIn(f"{FAILURE_STREAK} Pathway Syncs failed in a row", log.subject)
